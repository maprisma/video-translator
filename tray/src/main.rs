mod model;
use maprisma_kit_tray::{Event, Kind, Look, MenuItem, Status, Tray};
use maprisma_video_translator_control::*;
use serde_json::{Value, json};
use std::time::Duration;
use zbus::Connection;

const BUS_NAME: &str = "com.maprisma.VideoTranslator.Tray";
const ICON: &str = "io.github.ubruckhaus.CosmicMaprismaVideoTranslator-symbolic";
/// The filled subtitles in the theme accent (ColorScheme-Highlight) while captions run.
const ICON_ACTIVE: &str = "io.github.ubruckhaus.CosmicMaprismaVideoTranslator-active-symbolic";
/// The outline subtitles while no captions run (data/icons/…-off-symbolic.svg).
const ICON_OFF: &str = "io.github.ubruckhaus.CosmicMaprismaVideoTranslator-off-symbolic";
/// The bar icon, as the applet draws it: green while captions run, else the outline.
fn icon_for(value: &Value) -> &'static str {
    if flag(value, "running") { ICON_ACTIVE } else { ICON_OFF }
}
struct State {
    value: Value,
    language: String,
}
/// The app's menu (with its actions) as the shared tray shows it: a `selected` entry is the
/// check box (id 12) or one of a group of choices (radio), as the old tray sent them.
fn menu_of(item: &model::Item) -> MenuItem {
    let kind = match item.selected {
        Some(on) if item.id == 12 => Kind::Check(on),
        Some(on) => Kind::Radio(on),
        None => Kind::Normal,
    };
    MenuItem::item(item.id, item.label.clone())
        .enabled(item.enabled)
        .kind(kind)
        .children(item.children.iter().map(menu_of).collect())
}
/// Everything the tray shows: while captions run `NeedsAttention` with the green icon.
fn look_of(value: &Value, busy: bool) -> Look {
    Look {
        id: "maprisma-video-translator".into(),
        title: tr("Maprisma Video Translator"),
        status: if flag(value, "running") { Status::NeedsAttention } else { Status::Active },
        icon_name: icon_for(value).into(),
        attention_icon_name: ICON_ACTIVE.into(),
        tooltip_icon: ICON.into(),
        tooltip_title: tr("Maprisma Video Translator"),
        tooltip_body: model::tooltip(value),
        menu: menu_of(&model::menu(value, busy)),
        ..Default::default()
    }
}
/// What a click, a menu entry or the menu closing does (the menu opening refreshes instead).
fn action_of(event: Event, value: &Value) -> Option<model::Action> {
    match event {
        Event::Activate { .. } => Some(model::Action { requests: vec![], window: true, toggle: true }),
        Event::SecondaryActivate { .. } => Some(model::secondary_action(value)),
        Event::Menu(id) => model::menu(value, false).activate(id),
        Event::MenuClosed(0) => Some(model::Action {
            requests: vec![json!({"action":"release"})],
            window: false,
            toggle: false,
        }),
        _ => None,
    }
}
async fn publish(tray: &Tray, s: &mut State, value: Value, busy: bool) -> zbus::Result<()> {
    s.value = value;
    s.language = i18n::language();
    let look = look_of(&s.value, busy);
    tray.update(|l| *l = look).await
}
/// After a [Event::MenuOpened]: the openings queued right behind it are the same one (one
/// refresh for a burst). Returns the first other queued event.
fn after_opened(mut next: impl FnMut() -> Option<Event>) -> Option<Event> {
    loop {
        match next()? {
            Event::MenuOpened(_) => continue,
            other => return Some(other),
        }
    }
}
/// The window's GApplication id: it owns this name on the session bus while it runs.
const WINDOW_NAME: &str = "com.maprisma.VideoTranslator";
/// The window runs (shown or hidden), told by the bus (NameOwnerChanged), not polled.
static WINDOW_OPEN: std::sync::atomic::AtomicBool = std::sync::atomic::AtomicBool::new(false);
/// Keeps [WINDOW_OPEN] up to date. Runs forever.
async fn follow_window(connection: Connection) {
    loop {
        let _ = watch_window(&connection).await;
        // Only when the bus itself failed us: count the window as open (the full poll, as
        // before) and start over in a while.
        WINDOW_OPEN.store(true, std::sync::atomic::Ordering::Relaxed);
        tokio::time::sleep(Duration::from_secs(5)).await;
    }
}
async fn watch_window(connection: &Connection) -> Option<()> {
    use futures_util::StreamExt;
    let dbus = zbus::fdo::DBusProxy::builder(connection)
        .cache_properties(zbus::proxy::CacheProperties::No)
        .build()
        .await
        .ok()?;
    // Listen first, so a window that starts during the first look is not missed.
    let mut changes = dbus.receive_name_owner_changed_with_args(&[(0, WINDOW_NAME)]).await.ok()?;
    let open = dbus.name_has_owner(WINDOW_NAME.try_into().ok()?).await.ok()?;
    WINDOW_OPEN.store(open, std::sync::atomic::Ordering::Relaxed);
    while let Some(signal) = changes.next().await {
        if let Ok(args) = signal.args() {
            WINDOW_OPEN.store(args.new_owner().is_some(), std::sync::atomic::Ordering::Relaxed);
        }
    }
    None
}
/// What the full state is made from while no caption controller runs (the bridge's offline
/// state): its settings and API keys (video-trans/settings.json, credentials.json) and the guided
/// setup's progress file; plus whether a controller runs and whether the window does.
type Stamp = Option<(std::time::SystemTime, u64, u64)>;
#[derive(Clone, Debug, PartialEq)]
struct Idle {
    controller: bool,
    window: bool,
    files: Vec<Stamp>,
}
fn stamp(path: &std::path::Path) -> Stamp {
    use std::os::unix::fs::MetadataExt;
    let meta = std::fs::metadata(path).ok()?;
    Some((meta.modified().ok()?, meta.len(), meta.ino()))
}
fn idle_files(config_home: Option<std::ffi::OsString>, runtime: Option<std::path::PathBuf>) -> Vec<std::path::PathBuf> {
    let config = config_home
        .filter(|c| !c.is_empty())
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| home().join(".config"))
        .join("video-trans");
    let mut files = vec![config.join("settings.json"), config.join("credentials.json")];
    if let Some(runtime) = runtime {
        let uid = std::fs::metadata("/proc/self").map(|m| std::os::unix::fs::MetadataExt::uid(&m)).unwrap_or(u32::MAX);
        files.push(runtime.join(format!("video-trans-setup-{uid}.json")));
    }
    files
}
fn idle_now(controller: bool, window: bool, files: &[std::path::PathBuf]) -> Idle {
    Idle { controller, window, files: files.iter().map(|f| stamp(f)).collect() }
}
/// The full state through the bridge (`bash bridge.sh`) every poll while it can move: the
/// caption controller runs, the window runs (it can start downloads or setup on its own), a
/// guided setup runs, or the state shown is a live one (running, starting, overlay, downloading,
/// stopping: until the bridge says otherwise, also when the controller is gone without a word).
/// Otherwise only when what it is made from changed since the last good answer.
fn needs_full(value: &Value, now: &Idle, last: Option<&Idle>) -> bool {
    let live = ["running", "starting", "overlay", "downloading", "stopping"].iter().any(|k| flag(value, k));
    now.controller || now.window || live || flag(&value["setup"], "busy") || last != Some(now)
}
/// Starts a program and reaps it when it ends (a `--toggle` ends at once), on the tray's one
/// thread.
fn start(program: std::path::PathBuf, args: &[&str]) {
    if let Ok(mut child) = tokio::process::Command::new(program)
        .args(args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
    {
        tokio::spawn(async move {
            let _ = child.wait().await;
        });
    }
}
#[tokio::main(flavor = "current_thread")]
async fn main() -> Result<(), Box<dyn std::error::Error>> {
    let mut state = State { value: Value::Null, language: i18n::language() };
    // One tray per session: a second one ends here (with no second caption helper). Registered
    // now and whenever a StatusNotifierWatcher (re)appears (Plasma or the shell restarted).
    let Some((tray, mut events)) = maprisma_kit_tray::start(BUS_NAME, look_of(&state.value, false)).await? else {
        return Ok(());
    };
    let _captions = tokio::spawn(run_captions());
    // Every 1.5 s. While no controller runs and no setup does, nothing is started: the
    // controller's socket is looked at (as the applet does while its popup is closed) and the
    // files the offline state comes from are stat'ed; the full state is asked again when one of
    // them changed, the controller came or went, or the menu opens.
    tokio::spawn(follow_window(tray.connection().clone()));
    let files = idle_files(std::env::var_os("XDG_CONFIG_HOME"), runtime_dir().ok());
    let mut last_idle: Option<Idle> = None;
    let mut poll = tokio::time::interval(Duration::from_millis(1500));
    loop {
        tokio::select! {
            _=poll.tick()=> {
                let now = idle_now(brief().await.is_some(), WINDOW_OPEN.load(std::sync::atomic::Ordering::Relaxed), &files);
                let current = state.value.clone();
                if needs_full(&current, &now, last_idle.as_ref()) {
                    let value=request(json!({"action":"state"})).await;
                    if value.get("settings").is_some() {
                        last_idle = Some(now);
                        publish(&tray,&mut state,value,false).await?;
                    }
                } else if state.language != i18n::language() {
                    // The interface language changed: the labels again, from the same state.
                    publish(&tray,&mut state,current,false).await?;
                }
            }
            Some(event)=events.recv()=> {
                let mut event = Some(event);
                if let Some(Event::MenuOpened(_)) = event {
                    // The menu opens: its entries from the full state (LayoutUpdated follows
                    // when it differs), once for openings queued together.
                    event = after_opened(|| events.try_recv().ok());
                    let value=request(json!({"action":"state"})).await;
                    if value.get("settings").is_some() {publish(&tray,&mut state,value,false).await?;}
                    // whatever it showed: the next poll asks again
                    last_idle = None;
                }
                let Some(action) = event.and_then(|event| action_of(event, &state.value)) else { continue };
                let value=state.value.clone(); publish(&tray,&mut state,value,true).await?;
                for payload in action.requests {
                    let value=request(payload).await;
                    if let Some(error)=value["error"].as_str() {eprintln!("{error}");}
                    else if value.get("settings").is_some() {publish(&tray,&mut state,value,true).await?;}
                }
                if action.window {
                    let app = sibling("maprisma-video-translator");
                    if action.toggle {start(app, &["--toggle"]);} else {start(app, &[]);}
                }
                let value=state.value.clone(); publish(&tray,&mut state,value,false).await?;
                // an action changes things: the next poll asks again
                last_idle = None;
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_shared_menu_mirrors_the_apps() {
        let state = json!({"settings":{},"steps":[{"id":"runtime","ok":true}]});
        let ours = model::menu(&state, false);
        let shown = look_of(&state, false).menu;
        assert_eq!((shown.id, shown.children.len()), (0, ours.children.len()));
        for (a, b) in shown.children.iter().zip(&ours.children) {
            assert_eq!((a.id, a.label.as_str(), a.enabled, &a.kind), (b.id, b.label.as_str(), b.enabled, &Kind::Normal));
        }
        // Busy: the controls are greyed out in the shared menu too.
        assert!(!look_of(&state, true).menu.find(2).unwrap().enabled);
        // The menu has no check items now; a selected entry keeps the old toggle type.
        let mut check = ours.find(2).unwrap().clone();
        check.selected = Some(true);
        assert_eq!(menu_of(&check).kind, Kind::Radio(true));
        check.id = 12;
        check.selected = Some(false);
        assert_eq!(menu_of(&check).kind, Kind::Check(false));
    }

    #[test]
    fn the_look_follows_the_captions() {
        let idle = look_of(&Value::Null, false);
        assert_eq!((idle.id.as_str(), idle.status, idle.icon_name.as_str()), ("maprisma-video-translator", Status::Active, ICON_OFF));
        assert_eq!((idle.attention_icon_name.as_str(), idle.tooltip_icon.as_str()), (ICON_ACTIVE, ICON));
        assert_eq!((idle.title.clone(), idle.tooltip_title.clone()), (tr("Maprisma Video Translator"), tr("Maprisma Video Translator")));
        assert_eq!(idle.tooltip_body, model::tooltip(&Value::Null));
        let running = look_of(&json!({"running":true}), false);
        assert_eq!((running.status, running.icon_name.as_str()), (Status::NeedsAttention, ICON_ACTIVE));
    }

    #[test]
    fn full_state_only_while_it_moves_or_its_files_changed() {
        let dir = std::env::temp_dir().join(format!("vt-tray-idle-{}", std::process::id()));
        std::fs::create_dir_all(dir.join("config/video-trans")).unwrap();
        let files = idle_files(Some(dir.join("config").into()), Some(dir.clone()));
        assert_eq!(files[0], dir.join("config/video-trans/settings.json"));
        assert_eq!(files.len(), 3);
        let off = json!({"settings":{},"running":false});
        let first = idle_now(false, false, &files);
        assert!(needs_full(&off, &first, None), "the first poll asks");
        assert!(!needs_full(&off, &idle_now(false, false, &files), Some(&first)), "nothing changed: no bridge");
        std::fs::write(&files[0], "{}").unwrap();
        let saved = idle_now(false, false, &files);
        assert!(needs_full(&off, &saved, Some(&first)), "settings saved");
        assert!(!needs_full(&off, &idle_now(false, false, &files), Some(&saved)));
        assert!(needs_full(&off, &idle_now(true, false, &files), Some(&saved)), "a controller runs");
        let gone = idle_now(false, false, &files);
        assert!(needs_full(&off, &gone, Some(&idle_now(true, false, &files))), "the controller went away");
        let setup = json!({"settings":{},"setup":{"busy":true}});
        assert!(needs_full(&setup, &gone, Some(&gone)), "a guided setup runs");
        std::fs::write(&files[2], "{\"busy\":true}").unwrap();
        assert!(needs_full(&off, &idle_now(false, false, &files), Some(&gone)), "a setup started");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn full_state_every_poll_while_the_window_runs() {
        let off = json!({"settings":{},"running":false});
        let open = idle_now(false, true, &[]);
        assert!(needs_full(&off, &open, Some(&open)), "the window can start work on its own");
        let closed = idle_now(false, false, &[]);
        assert!(needs_full(&off, &closed, Some(&open)), "the window closed: once more");
        assert!(!needs_full(&off, &closed, Some(&closed)));
    }

    #[test]
    fn a_live_state_is_asked_again_until_the_bridge_says_otherwise() {
        // A controller's snapshot published by a menu action or the menu opening, the
        // controller gone before the next poll: nothing else changed, still asked.
        let idle = idle_now(false, false, &[]);
        for key in ["running", "starting", "overlay", "downloading", "stopping"] {
            let live = json!({"settings":{}, key: true});
            assert!(needs_full(&live, &idle, Some(&idle)), "{key}");
        }
        assert!(!needs_full(&json!({"settings":{},"running":false}), &idle, Some(&idle)));
    }

    #[test]
    fn bar_icon_follows_the_captions() {
        assert_eq!(icon_for(&json!({"running":true})), ICON_ACTIVE);
        assert!(ICON_ACTIVE.ends_with("-active-symbolic"), "Maprisma Shell tints -active-symbolic icons");
        let svg = include_str!("../../data/icons/io.github.ubruckhaus.CosmicMaprismaVideoTranslator-active-symbolic.svg");
        assert!(svg.contains("ColorScheme-Highlight") && !svg.contains("ColorScheme-Text {"));
        assert_eq!(icon_for(&json!({"running":false,"overlay":true})), ICON_OFF);
        assert_eq!(icon_for(&Value::Null), ICON_OFF);
    }

    #[test]
    fn left_click_toggles_the_window_middle_click_captions() {
        assert_eq!(action_of(Event::Activate { x: 0, y: 0 }, &Value::Null), Some(model::Action { requests: vec![], window: true, toggle: true }));
        // Before state/destination is loaded, middle click opens the window instead of starting blind.
        assert_eq!(action_of(Event::SecondaryActivate { x: 0, y: 0 }, &Value::Null), Some(model::Action { requests: vec![], window: true, toggle: false }));
        // While running, middle click stops captions.
        let stop = action_of(Event::SecondaryActivate { x: 0, y: 0 }, &json!({"settings":{},"running":true})).unwrap();
        assert_eq!(stop.requests, vec![json!({"action":"stop"})]);
        assert_eq!(action_of(Event::Scroll { delta: 1, orientation: "vertical".into() }, &Value::Null), None);
    }

    #[test]
    fn menu_entries_and_the_menu_closing() {
        let state = json!({"settings":{},"steps":[{"id":"runtime","ok":true}]});
        assert_eq!(action_of(Event::Menu(2), &state).unwrap().requests, vec![json!({"action":"start"})]);
        assert!(action_of(Event::Menu(15), &state).unwrap().window);
        assert_eq!(action_of(Event::Menu(3), &state), None, "disabled");
        assert_eq!(action_of(Event::Menu(-1), &state), None);
        assert_eq!(action_of(Event::MenuClosed(0), &state).unwrap().requests, vec![json!({"action":"release"})]);
        assert_eq!(action_of(Event::MenuClosed(4), &state), None, "only the menu itself");
        // The menu opening refreshes in the loop, it is no action.
        assert_eq!(action_of(Event::MenuOpened(0), &state), None);
    }

    #[test]
    fn openings_queued_together_refresh_once() {
        let mut queue = vec![Event::MenuOpened(0), Event::MenuOpened(0), Event::Menu(2), Event::MenuOpened(0)].into_iter();
        // The burst is skipped up to the click, which still runs; the later opening stays queued.
        assert_eq!(after_opened(|| queue.next()), Some(Event::Menu(2)));
        assert_eq!(queue.next(), Some(Event::MenuOpened(0)));
        assert_eq!(after_opened(|| None), None);
    }
}
