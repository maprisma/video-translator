mod model;
mod watcher;
use maprisma_video_translator_control::*;
use serde_json::{Value, json};
use std::{collections::HashMap, sync::Arc, time::Duration};
use tokio::sync::{Mutex, mpsc};
use zbus::{
    Connection,
    object_server::SignalEmitter,
    zvariant::{OwnedObjectPath, OwnedValue, Value as Variant},
};

type Props = HashMap<String, OwnedValue>;
type Layout = (i32, Props, Vec<OwnedValue>);
type Pixmaps = Vec<(i32, i32, Vec<u8>)>;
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
    busy: bool,
    revision: u32,
    language: String,
}
type Shared = Arc<Mutex<State>>;
#[derive(Clone)]
struct Menu {
    state: Shared,
    tx: mpsc::UnboundedSender<model::Action>,
}
fn owned<T: Into<Variant<'static>>>(value: T) -> OwnedValue {
    OwnedValue::try_from(value.into()).unwrap()
}
fn properties(item: &model::Item, names: &[String]) -> Props {
    let mut props = Props::new();
    props.insert("label".into(), owned(item.label.clone()));
    props.insert("enabled".into(), owned(item.enabled));
    props.insert("visible".into(), owned(true));
    if !item.children.is_empty() {
        props.insert("children-display".into(), owned("submenu"));
    }
    if let Some(selected) = item.selected {
        props.insert(
            "toggle-type".into(),
            owned(if item.id == 12 { "checkmark" } else { "radio" }),
        );
        props.insert("toggle-state".into(), owned(i32::from(selected)));
    }
    if !names.is_empty() {
        props.retain(|key, _| names.contains(key));
    }
    props
}
fn layout(item: &model::Item, depth: i32, names: &[String]) -> Layout {
    (
        item.id,
        properties(item, names),
        if depth == 0 {
            vec![]
        } else {
            item.children
                .iter()
                .map(|c| {
                    OwnedValue::try_from(Variant::new(layout(
                        c,
                        if depth < 0 { -1 } else { depth - 1 },
                        names,
                    )))
                    .unwrap()
                })
                .collect()
        },
    )
}
impl Menu {
    async fn dispatch(&self, id: i32, event: &str) -> bool {
        let s = self.state.lock().await;
        let menu = model::menu(&s.value, s.busy);
        let Some(item) = menu.find(id) else {
            return false;
        };
        if event == "opened" && id == 0 {
            REFRESH.notify_one();
        }
        if event == "closed" && id == 0 {
            let _ = self.tx.send(model::Action {
                requests: vec![json!({"action":"release"})],
                window: false,
                toggle: false,
            });
        }
        if event == "clicked" {
            if let Some(action) = menu.activate(item.id) {
                let _ = self.tx.send(action);
            }
        }
        true
    }
}
#[zbus::interface(name = "com.canonical.dbusmenu")]
impl Menu {
    #[zbus(property)]
    fn version(&self) -> u32 {
        3
    }
    #[zbus(property)]
    fn text_direction(&self) -> &str {
        "ltr"
    }
    #[zbus(property)]
    fn status(&self) -> &str {
        "normal"
    }
    #[zbus(property)]
    fn icon_theme_path(&self) -> Vec<String> {
        vec![]
    }
    async fn get_layout(
        &self,
        parent_id: i32,
        recursion_depth: i32,
        property_names: Vec<String>,
    ) -> zbus::fdo::Result<(u32, Layout)> {
        let s = self.state.lock().await;
        let menu = model::menu(&s.value, s.busy);
        let item = menu
            .find(parent_id)
            .ok_or_else(|| zbus::fdo::Error::InvalidArgs("Unknown menu ID".into()))?;
        Ok((s.revision, layout(item, recursion_depth, &property_names)))
    }
    async fn get_group_properties(
        &self,
        ids: Vec<i32>,
        property_names: Vec<String>,
    ) -> Vec<(i32, Props)> {
        let s = self.state.lock().await;
        let menu = model::menu(&s.value, s.busy);
        ids.iter()
            .filter_map(|id| {
                menu.find(*id)
                    .map(|i| (*id, properties(i, &property_names)))
            })
            .collect()
    }
    async fn get_property(&self, id: i32, name: String) -> zbus::fdo::Result<OwnedValue> {
        let s = self.state.lock().await;
        let menu = model::menu(&s.value, s.busy);
        menu.find(id)
            .and_then(|i| properties(i, &[]).remove(&name))
            .ok_or_else(|| zbus::fdo::Error::InvalidArgs("Unknown menu property".into()))
    }
    async fn event(&self, id: i32, event_id: String, _data: OwnedValue, _timestamp: u32) {
        self.dispatch(id, &event_id).await;
    }
    async fn event_group(&self, events: Vec<(i32, String, OwnedValue, u32)>) -> Vec<i32> {
        let mut errors = vec![];
        for (id, event, _, _) in events {
            if !self.dispatch(id, &event).await {
                errors.push(id);
            }
        }
        errors
    }
    async fn about_to_show(&self, _id: i32) -> bool {
        // The menu opens: its entries from the full state (LayoutUpdated follows when it differs).
        REFRESH.notify_one();
        false
    }
    async fn about_to_show_group(&self, ids: Vec<i32>) -> (Vec<i32>, Vec<i32>) {
        REFRESH.notify_one();
        let s = self.state.lock().await;
        let menu = model::menu(&s.value, s.busy);
        (
            vec![],
            ids.into_iter()
                .filter(|id| menu.find(*id).is_none())
                .collect(),
        )
    }
    #[zbus(signal)]
    async fn layout_updated(
        emitter: &SignalEmitter<'_>,
        revision: u32,
        parent: i32,
    ) -> zbus::Result<()>;
}
struct Tray {
    state: Shared,
    tx: mpsc::UnboundedSender<model::Action>,
}
#[zbus::interface(name = "org.kde.StatusNotifierItem")]
impl Tray {
    #[zbus(property)]
    fn category(&self) -> &str {
        "ApplicationStatus"
    }
    #[zbus(property)]
    fn id(&self) -> &str {
        "maprisma-video-translator"
    }
    #[zbus(property)]
    fn title(&self) -> String {
        tr("Maprisma Video Translator")
    }
    #[zbus(property)]
    async fn status(&self) -> &str {
        if flag(&self.state.lock().await.value, "running") {
            "NeedsAttention"
        } else {
            "Active"
        }
    }
    #[zbus(property)]
    fn window_id(&self) -> u32 {
        0
    }
    #[zbus(property)]
    async fn icon_name(&self) -> &str {
        icon_for(&self.state.lock().await.value)
    }
    #[zbus(property)]
    fn icon_pixmap(&self) -> Pixmaps {
        vec![]
    }
    #[zbus(property)]
    fn overlay_icon_name(&self) -> &str {
        ""
    }
    #[zbus(property)]
    fn overlay_icon_pixmap(&self) -> Pixmaps {
        vec![]
    }
    #[zbus(property)]
    fn attention_icon_name(&self) -> &str {
        ICON_ACTIVE
    }
    #[zbus(property)]
    fn attention_icon_pixmap(&self) -> Pixmaps {
        vec![]
    }
    #[zbus(property)]
    fn attention_movie_name(&self) -> &str {
        ""
    }
    #[zbus(property)]
    async fn tool_tip(&self) -> (String, Pixmaps, String, String) {
        (
            ICON.into(),
            vec![],
            tr("Maprisma Video Translator"),
            model::tooltip(&self.state.lock().await.value),
        )
    }
    #[zbus(property)]
    fn item_is_menu(&self) -> bool {
        false
    }
    #[zbus(property)]
    fn menu(&self) -> OwnedObjectPath {
        OwnedObjectPath::try_from("/MenuBar").unwrap()
    }
    fn activate(&self, _x: i32, _y: i32) {
        let _ = self.tx.send(model::Action {
            requests: vec![],
            window: true,
            toggle: true,
        });
    }
    async fn secondary_activate(&self, _x: i32, _y: i32) {
        let action = model::secondary_action(&self.state.lock().await.value);
        let _ = self.tx.send(action);
    }
    fn context_menu(&self, _x: i32, _y: i32) {} // The host displays the exported Menu.
    fn scroll(&self, _delta: i32, _orientation: String) {}
    #[zbus(signal)]
    async fn new_status(emitter: &SignalEmitter<'_>, status: &str) -> zbus::Result<()>;
    #[zbus(signal)]
    async fn new_tool_tip(emitter: &SignalEmitter<'_>) -> zbus::Result<()>;
    #[zbus(signal)]
    async fn new_icon(emitter: &SignalEmitter<'_>) -> zbus::Result<()>;
}
async fn publish(
    connection: &Connection,
    state: &Shared,
    value: Value,
    busy: bool,
) -> zbus::Result<()> {
    let mut s = state.lock().await;
    let before = model::menu(&s.value, s.busy);
    let before_tip = model::tooltip(&s.value);
    let old_status = flag(&s.value, "running");
    s.value = value;
    s.busy = busy;
    let language = i18n::language();
    let changed = s.language != language
        || before != model::menu(&s.value, s.busy)
        || before_tip != model::tooltip(&s.value);
    s.language = language;
    if changed {
        s.revision = s.revision.wrapping_add(1);
    }
    let revision = s.revision;
    let running = flag(&s.value, "running");
    drop(s);
    if changed {
        Menu::layout_updated(&SignalEmitter::new(connection, "/MenuBar")?, revision, 0).await?;
        Tray::new_tool_tip(&SignalEmitter::new(connection, "/StatusNotifierItem")?).await?;
    }
    if running != old_status {
        Tray::new_icon(&SignalEmitter::new(connection, "/StatusNotifierItem")?).await?;
        Tray::new_status(
            &SignalEmitter::new(connection, "/StatusNotifierItem")?,
            if running { "NeedsAttention" } else { "Active" },
        )
        .await?;
    }
    Ok(())
}
/// Ask for the full state now (the menu opens).
static REFRESH: std::sync::LazyLock<tokio::sync::Notify> = std::sync::LazyLock::new(tokio::sync::Notify::new);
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
    let state = Arc::new(Mutex::new(State {
        value: Value::Null,
        busy: false,
        revision: 1,
            language: i18n::language(),
    }));
    let (tx, mut rx) = mpsc::unbounded_channel();
    let connection = zbus::connection::Builder::session()?
        .serve_at(
            "/StatusNotifierItem",
            Tray {
                state: state.clone(),
                tx: tx.clone(),
            },
        )?
        .serve_at(
            "/MenuBar",
            Menu {
                state: state.clone(),
                tx,
            },
        )?
        .build()
        .await?;
    // One tray per session: a second one ends here (zbus would otherwise
    // queue the name request and keep running, with a second caption helper).
    if connection.request_name_with_flags("com.maprisma.VideoTranslator.Tray", zbus::fdo::RequestNameFlags::DoNotQueue.into()).await.is_err() {
        return Ok(());
    }
    let _captions = tokio::spawn(run_captions());
    // Registered now and whenever a StatusNotifierWatcher (re)appears (Plasma or the shell
    // restarted): the bus signals it, nothing is polled.
    tokio::spawn(watcher::keep_registered(connection.clone(), "com.maprisma.VideoTranslator.Tray".into()));
    // Every 1.5 s. While no controller runs and no setup does, nothing is started: the
    // controller's socket is looked at (as the applet does while its popup is closed) and the
    // files the offline state comes from are stat'ed; the full state is asked again when one of
    // them changed, the controller came or went, or the menu opens.
    tokio::spawn(follow_window(connection.clone()));
    let files = idle_files(std::env::var_os("XDG_CONFIG_HOME"), runtime_dir().ok());
    let mut last_idle: Option<Idle> = None;
    let mut poll = tokio::time::interval(Duration::from_millis(1500));
    loop {
        tokio::select! {
            _=poll.tick()=> {
                let now = idle_now(brief().await.is_some(), WINDOW_OPEN.load(std::sync::atomic::Ordering::Relaxed), &files);
                let current = state.lock().await.value.clone();
                if needs_full(&current, &now, last_idle.as_ref()) {
                    let value=request(json!({"action":"state"})).await;
                    if value.get("settings").is_some() {
                        last_idle = Some(now);
                        publish(&connection,&state,value,false).await?;
                    }
                } else if state.lock().await.language != i18n::language() {
                    // The interface language changed: the labels again, from the same state.
                    publish(&connection,&state,current,false).await?;
                }
            }
            _ = REFRESH.notified() => {
                let value=request(json!({"action":"state"})).await;
                if value.get("settings").is_some() {publish(&connection,&state,value,false).await?;}
                // whatever it showed: the next poll asks again
                last_idle = None;
            }
            Some(action)=rx.recv()=> {
                let value=state.lock().await.value.clone(); publish(&connection,&state,value,true).await?;
                for payload in action.requests {
                    let value=request(payload).await;
                    if let Some(error)=value["error"].as_str() {eprintln!("{error}");}
                    else if value.get("settings").is_some() {publish(&connection,&state,value,true).await?;}
                }
                if action.window {
                    let app = sibling("maprisma-video-translator");
                    if action.toggle {start(app, &["--toggle"]);} else {start(app, &[]);}
                }
                let value=state.lock().await.value.clone(); publish(&connection,&state,value,false).await?;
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
    fn dbus_layout_signature_and_depth() {
        let menu = model::menu(&json!({"settings":{},"steps":[]}), false);
        let tree = layout(&menu, -1, &[]);
        assert_eq!(Variant::new(tree).value_signature().to_string(), "(ia{sv}av)");
        assert!(layout(&menu, 0, &[]).2.is_empty());
        assert!(!layout(&menu, 1, &[]).2.is_empty());
        // The menu has no check items now; the property code still supports them.
        let mut check = menu.find(2).unwrap().clone();
        check.selected = Some(true);
        let filtered = properties(&check, &["toggle-state".into()]);
        assert_eq!(filtered.len(), 1);
        assert_eq!(i32::try_from(filtered["toggle-state"].try_clone().unwrap()).unwrap(), 1);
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

    #[tokio::test]
    async fn left_click_toggles_the_window_middle_click_captions() {
        let state = Arc::new(Mutex::new(State { value: Value::Null, busy: false, revision: 1, language: i18n::language() }));
        let (tx, mut rx) = mpsc::unbounded_channel();
        let tray = Tray { state: state.clone(), tx };
        tray.activate(0, 0);
        assert_eq!(rx.try_recv().unwrap(), model::Action { requests: vec![], window: true, toggle: true });
        // Before state/destination is loaded, middle click opens the window instead of starting blind.
        tray.secondary_activate(0, 0).await;
        assert_eq!(rx.try_recv().unwrap(), model::Action { requests: vec![], window: true, toggle: false });
        // Even after background polling loads a ready state, middle click opens the window so the
        // destination note is shown before starting.
        state.lock().await.value = json!({
            "settings": {"provider": "Ollama"},
            "steps": [{"id": "runtime", "ok": true}],
            "destination": {
                "provider": "Ollama",
                "host": "127.0.0.1",
                "address": "127.0.0.1:11434",
                "loopback": true,
                "encrypted": false,
                "problem": ""
            }
        });
        tray.secondary_activate(0, 0).await;
        assert_eq!(rx.try_recv().unwrap(), model::Action { requests: vec![], window: true, toggle: false });
        // While running, middle click stops captions.
        state.lock().await.value["running"] = json!(true);
        tray.secondary_activate(0, 0).await;
        assert_eq!(rx.try_recv().unwrap().requests, vec![json!({"action":"stop"})]);
    }

    #[tokio::test]
    async fn events_and_event_groups_without_bus() {
        let state = Arc::new(Mutex::new(State {
            value: json!({"settings":{},"steps":[{"id":"runtime","ok":true}]}),
            busy: false, revision: 1,
            language: i18n::language(),
        }));
        let (tx, mut rx) = mpsc::unbounded_channel();
        let menu = Menu { state, tx };
        menu.event(2, "clicked".into(), owned(0i32), 0).await;
        assert_eq!(rx.try_recv().unwrap().requests, vec![json!({"action":"start"})]);
        let errors = menu.event_group(vec![
            (15,"clicked".into(),owned(0i32),0),
            (-1,"clicked".into(),owned(0i32),0),
            (3,"clicked".into(),owned(0i32),0), // disabled
        ]).await;
        assert_eq!(errors, vec![-1]);
        assert!(rx.try_recv().unwrap().window);
        assert!(rx.try_recv().is_err());
        menu.event(0,"closed".into(),owned(0i32),0).await;
        assert_eq!(rx.try_recv().unwrap().requests,vec![json!({"action":"release"})]);
    }
}
