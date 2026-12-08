// Maprisma Video Translator: the subtitles icon in the panel. Left click opens the menu (again:
// closes it; Esc closes an open drop-down, then leaves the settings page, then closes the menu)
// (Start / Stop / Captions, what needs setting up, target language, input and the Maprisma Video
// Translator window; the gear at the header's right end opens the settings page: Language, F12,
// Corners, Follow new captions, caption size); right click starts or stops captions. An accent-coloured line under the icon
// while captions run.
//
// The caption controller (backend/gui.py, hidden) is reached through backend/bridge.sh like the
// GNOME extension did; the applet also keeps the caption window helper
// (maprisma-video-translator-captions) running, which draws the captions while the controller shows them.

use std::sync::LazyLock;
use std::time::Duration;

use cosmic::app::{Core, Task};
use cosmic::applet::cosmic_panel_config::PanelAnchor;
use cosmic::applet::{menu_button, padded_control};
use cosmic::iced::platform_specific::shell::wayland::commands::popup::destroy_popup;
use cosmic::iced::widget::{container as iced_container, svg as iced_svg, text as iced_text};
use cosmic::iced::{Alignment, Background, Border, Color, Length, Rectangle, Subscription, stream, window};
use cosmic::widget::rectangle_tracker::{RectangleTracker, RectangleUpdate, rectangle_tracker_subscription};
use cosmic::widget::{
    Id, autosize, button, tooltip, column, container, divider, icon, mouse_area, row, scrollable, slider, space, text, toggler,
};
use cosmic::{Element, theme};
use serde_json::{Value, json};
use maprisma_kit::{corners, look, update, update_ui};
use maprisma_video_translator_control::*;
mod skin;
mod shot;
use shot::{Shot, ShotMsg};
use skin::{skin_label, skin_style, SKINS, SKIN_KEY};

const APP_ID: &str = "io.github.ubruckhaus.CosmicMaprismaVideoTranslator";
const ICON: &str = "io.github.ubruckhaus.CosmicMaprismaVideoTranslator-symbolic";
/// The bar's outline subtitles while no captions run (as the tray shows it).
const ICON_OFF: &str = "io.github.ubruckhaus.CosmicMaprismaVideoTranslator-off-symbolic";
const POPUP_WIDTH: f32 = 360.0;
/// F12's folder in ~/Pictures and (as a slug) its file names (the window's too).
const SHOT_FOLDER: &str = "Maprisma Video Translator";
const FONT: (f32, f32) = (12.0, 64.0);
static AUTOSIZE_ID: LazyLock<Id> = LazyLock::new(|| Id::new("maprisma-video-translator-autosize"));

static UPDATE_APP: update::UpdateApp = update::UpdateApp::new(
    "video",
    Some("maprisma/video-translator"),
    "Maprisma-Video-Translator",
    env!("CARGO_PKG_VERSION"),
)
.with_tray(true);

struct UpdateState {
    status: update::Status,
    prefs: update::Prefs,
    labels: update_ui::UpdateLabels,
    menu_open: bool,
    progress: Option<update::Progress>,
    busy: bool,
}

impl Default for UpdateState {
    fn default() -> Self {
        Self {
            status: update::load_status(&UPDATE_APP),
            prefs: update::prefs(&UPDATE_APP),
            labels: update_ui::UpdateLabels::default(),
            menu_open: false,
            progress: None,
            busy: false,
        }
    }
}


fn main() -> cosmic::iced::Result {
    crate::look::keep_fonts();
    cosmic::applet::run::<Translator>(())
}

// ------------------------------------------------------------------------- paths

fn notify(text: &str) {
    // "--" before the texts, which are plain (no markup, no control characters, bounded); the
    // child is reaped (spawn_args), so the long-running applet collects no zombies.
    let (title, body) = (tr("Maprisma Video Translator"), plain_notice(&tr(text)));
    spawn_args(
        "notify-send".into(),
        &["--app-name=Maprisma Video Translator", "-i", ICON, "--", &title, &body],
    );
}

// ------------------------------------------------------------------------- widgets

fn dim_text(theme: &cosmic::Theme) -> iced_text::Style {
    let mut color = Color::from(theme.cosmic().on_bg_color());
    color.a = 0.6;
    iced_text::Style { color: Some(color), ..Default::default() }
}

/// The line under the panel icon while translating: the theme accent, as the icon.
// The running subtitles: the theme accent, as Hue's lit bulb and the tray's -active-symbolic icon.
fn lit_svg(skin: &str) -> theme::Svg {
    let accent = skin_style(skin).map(|st| st.accent);
    theme::Svg::custom(move |theme: &cosmic::Theme| iced_svg::Style {
        color: Some(accent.unwrap_or_else(|| theme.cosmic().accent_color().into()))
    })
}

fn running_line(radius: f32, skin: &str) -> theme::Container<'static> {
    let accent = skin_style(skin).map(|st| st.accent);
    theme::Container::custom(move |theme| iced_container::Style {
        background: Some(Background::Color(accent.unwrap_or_else(|| theme.cosmic().accent_color().into()))),
        border: Border { radius: radius.into(), ..Default::default() },
        ..Default::default()
    })
}

fn active_theme(skin: &str, corners_choice: &str) -> Option<cosmic::Theme> {
    if let Some(st) = skin_style(skin) {
        Some(look::theme_from(&st.palette(), Some(corners::radius(corners_choice, corners::desktop_radius()))))
    } else {
        corners::theme(corners_choice)
    }
}

fn with_alpha(mut color: Color, alpha: f32) -> Color { color.a = alpha; color }

fn skin_card(skin: &str) -> theme::Container<'static> {
    let style = skin_style(skin);
    theme::Container::custom(move |theme| {
        let base = Color::from(theme.cosmic().on_bg_color());
        let (background, border, width) = match style {
            Some(st) => (with_alpha(st.bg_tint, 0.28), with_alpha(st.border_tint, 0.48), st.border_width),
            None => (with_alpha(base, 0.05), with_alpha(base, 0.1), 1.0),
        };
        iced_container::Style { background: Some(Background::Color(background)),
            border: Border { radius: corners::now().radius.into(), color: border, width }, ..Default::default() }
    })
}

// ------------------------------------------------------------------------- applet

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Section {
    Target,
    Input,
    /// Settings › Language and › Corners lists.
    Language,
    Corners,
    Skin,
}

#[derive(Default)]
struct Translator {
    core: Core,
    popup: Option<window::Id>,
    rectangle: Rectangle,
    tracker: Option<RectangleTracker<u32>>,
    state: Value, // the full state, while the menu is open
    running: bool,
    font: Option<f32>, // while the slider is being moved
    busy: usize,       // requests on their way
    expanded: Option<Section>,
    shot: Shot,
    corners: String, // Settings › Corners (corners.rs)
    skin: String,
    screenshot_key: bool,
    /// The settings page (Language, F12, Corners, captions) shows instead of the menu.
    settings_open: bool,
    setting_error: bool,
    update: UpdateState,
    /// interface.json's stamp at the last read (None: never read); the poll re-reads the
    /// file only when it changed.
    settings_stamp: Option<FileStamp>,
}

/// A file's identity and last change (device, inode, size, mtime in ns); `None` when it is
/// missing. A different stamp means the file was replaced or written since.
type FileStamp = Option<(u64, u64, u64, i128)>;

fn file_stamp(file: &std::path::Path) -> FileStamp {
    use std::os::unix::fs::MetadataExt;
    let m = std::fs::metadata(file).ok()?;
    Some((
        m.dev(),
        m.ino(),
        m.size(),
        i128::from(m.mtime()) * 1_000_000_000 + i128::from(m.mtime_nsec()),
    ))
}

#[derive(Debug, Clone)]
enum Message {
    Shot(ShotMsg),
    Poll,
    Brief(Option<Value>),
    State(Value),
    Answer(Value),
    Send(Value),
    Fix(usize),
    Expand(Section),
    TogglePopup,
    RightClick,
    CloseRequested(window::Id),
    Rectangle(RectangleUpdate<u32>),
    Font(f32),
    FontDone,
    OpenWindow,
    Released,
    ToggleSettings,
    Language(String),
    Corners(String),
    Skin(String),
    SetShotKey(bool),
    Update(update_ui::UpdateMsg),
    /// A background desktop-look refresh finished; the view reads the result itself.
    LookRefreshed,
}

/// What Esc in a surface of the applet does, innermost first: the screenshot note (shot.rs skips
/// it), an open drop-down (target language, input, Language, Corners), the settings page, then
/// the popup; elsewhere nothing.
#[derive(Debug, PartialEq)]
enum Escape {
    Note,
    Collapse,
    Back,
    ClosePopup,
    Nothing,
}

fn escape(id: window::Id, popup: Option<window::Id>, note: bool, expanded: bool, settings: bool) -> Escape {
    if note {
        Escape::Note
    } else if popup != Some(id) {
        Escape::Nothing
    } else if expanded {
        Escape::Collapse
    } else if settings {
        Escape::Back
    } else {
        Escape::ClosePopup
    }
}

/// What right-clicking the panel icon does: stops captions when running/shown, starts them only
/// when the popup's main page (showing the destination note) is open, idle, and ready (matching
/// the Start button's guards), and otherwise opens/returns to the popup's main page so the
/// destination address and forwarding warning are shown before anything is sent.
#[derive(Debug, PartialEq)]
enum RightClick {
    Stop,
    Start,
    OpenPopup,
}

fn right_click(running: bool, overlay: bool, main_page_visible: bool, idle: bool, state: &Value) -> RightClick {
    if running || overlay {
        RightClick::Stop
    } else if main_page_visible
        && idle
        && destination_ready(state)
        && is_ready(state)
        && !flag(state, "stopping")
        && !flag(state, "downloading")
        && !flag(state.get("setup").unwrap_or(&Value::Null), "busy")
    {
        RightClick::Start
    } else {
        RightClick::OpenPopup
    }
}

impl Translator {
    fn settings_font(&self) -> f32 {
        setting(&self.state, "font_size").and_then(Value::as_f64).unwrap_or(24.0).clamp(12.0, 64.0) as f32
    }

    fn panel_content(&self) -> Element<'_, Message> {
        let size = self.core.applet.suggested_size(true).0;
        let subtitles = icon::from_name(if self.running { ICON } else { ICON_OFF }).size(size).symbolic(true).icon();
        let subtitles = if self.running { subtitles.class(lit_svg(&self.skin)) } else { subtitles };
        let line: Element<Message> = if self.running {
            container(space::horizontal())
                .width(Length::Fixed(size as f32))
                .height(Length::Fixed(2.0))
                .class(running_line(corners::now().small.min(1.0), &self.skin))
                .into()
        } else {
            space::vertical().height(Length::Fixed(2.0)).into()
        };
        // 2 px: the panel's icon slot (not a layout gap), as the Omarchy original.
        column![subtitles, line].spacing(2).align_x(Alignment::Center).into()
    }

    fn menu(&self) -> Element<'_, Message> {
        let state = &self.state;
        let loaded = state.get("settings").is_some();
        let steps: Vec<&Value> = state.get("steps").and_then(Value::as_array).map(|s| s.iter().collect()).unwrap_or_default();
        let step_ok = |step: &&Value| step.get("ok").and_then(Value::as_bool) == Some(true);
        let runtime_ready = loaded && !steps.iter().any(|s| string(s, "id") == "runtime" && !step_ok(s));
        let ready = loaded && !steps.is_empty() && steps.iter().all(step_ok);
        let setup = state.get("setup").unwrap_or(&Value::Null);
        let (starting, downloading, stopping) = (flag(state, "starting"), flag(state, "downloading"), flag(state, "stopping"));
        let locked = self.running || starting || downloading || stopping;
        let idle = self.busy == 0;

        // Status, with the setup message and failed startup checks.
        let setup_message = if flag(setup, "busy") || string(setup, "phase") == "error" { string(setup, "message") } else { "" };
        let mut status = vec![
            Some(setup_message)
                .filter(|m| !m.is_empty())
                .or(Some(string(state, "status")).filter(|s| !s.is_empty()))
                .unwrap_or("Maprisma Video Translator")
                .to_string(),
        ];
        if let Some(checks) = state.get("checks").and_then(Value::as_array) {
            for check in checks.iter().filter(|c| string(c, "status") == "error") {
                status.push(format!("✕ {}: {}", tr(string(check, "label")), check_detail(check, state)));
            }
        }
        // Settings at the header's right end, as in Maprisma Launcher.
        let mut header = row![
            icon::from_name(ICON).size(24).symbolic(true).icon(),
            text::body(status.iter().map(|s| tr(s)).collect::<Vec<_>>().join("\n")).width(Length::Fill),
        ]
        .spacing(12)
        .align_y(Alignment::Center);
        if let Some(badge) = update_ui::header_button(
            &self.update.status,
            self.update.menu_open,
            &self.update.labels,
            Message::Update,
        ) {
            header = header.push(badge);
        }
        let header = header.push(tooltip(
            button::icon(icon::from_name("emblem-system-symbolic").symbolic(true)).on_press(Message::ToggleSettings),
            text::body(tr("Settings")),
            tooltip::Position::Bottom,
        ));

        let control = |icon_name: &'static str, label: String, action: &'static str, enabled: bool| {
            button::standard(label)
                .leading_icon(icon::from_name(icon_name).size(16).symbolic(true))
                .width(Length::Fill)
                .on_press_maybe((enabled && idle).then(|| Message::Send(json!({ "action": action }))))
        };
        let controls = row![
            control(
                "media-playback-start-symbolic",
                tr("Start"),
                "start",
                ready && !self.running && !stopping && !downloading && !flag(setup, "busy")
            ),
            control("media-playback-stop-symbolic", tr("Stop"), "stop", (self.running || flag(state, "overlay")) && !stopping),
            control(ICON, tr("Captions"), "show", runtime_ready),
        ]
        .spacing(8);

        let mut top = column![header].spacing(12);
        if self.update.menu_open {
            top = top.push(update_ui::header_menu(
                &self.update.status,
                self.update.busy,
                &self.update.labels,
                Message::Update,
            ));
        }
        if let Some(ref p) = self.update.progress {
            top = top.push(update_ui::progress_view(p, &self.update.labels, Message::Update));
        }
        top = top.push(controls);
        let step = loaded.then(|| next_step(state)).flatten();
        let destination = destination_note(state);
        if !destination.is_empty() && step.as_ref().is_none_or(|(problem, _)| problem != &destination) {
            top = top.push(text::caption(destination).class(theme::Text::Custom(dim_text)));
        }
        if let Some((problem, fixes)) = step {
            let mut block = column![text::caption(problem).class(theme::Text::Custom(dim_text))].spacing(8);
            for (index, fix) in fixes.iter().enumerate() {
                let face = if index == 0 { button::suggested(fix.label.clone()) } else { button::standard(fix.label.clone()) };
                block = block.push(face.width(Length::Fill).on_press_maybe(idle.then_some(Message::Fix(index))));
            }
            top = top.push(block);
        }
        if downloading {
            top = top.push(
                button::standard(tr("Cancel download"))
                    .width(Length::Fill)
                    .on_press(Message::Send(json!({"action": "cancel-download"}))),
            );
        }

        let mut actions = column![divider::horizontal::default()];
        if loaded {
            let target = setting(state, "target").and_then(Value::as_str).unwrap_or("German");
            let input = setting(state, "audio_input").and_then(Value::as_str).unwrap_or("Audio output");
            actions = actions.push(self.expander(Section::Target, trf("Translate into · {0}", &[&tr(target)]), !locked));
            if self.expanded == Some(Section::Target) && !locked {
                let list = LANGUAGES.iter().fold(column![], |list, language| {
                    list.push(self.choice(
                        language,
                        *language == target,
                        json!({"action": "configure", "settings": {"target": language}}),
                    ))
                });
                actions = actions.push(scrollable(list).height(Length::Fixed(240.0)));
            }
            actions = actions.push(self.expander(Section::Input, trf("Listen to · {0}", &[&tr(input)]), runtime_ready && !locked));
            if self.expanded == Some(Section::Input) && runtime_ready && !locked {
                for (value, label) in INPUTS {
                    actions = actions.push(self.choice(
                        label,
                        value == input,
                        json!({"action": "configure", "settings": {"audio_input": value, "output": ""}}),
                    ));
                }
            }

            // Caption font size stays in the menu (Uwe, 2026-11-14): it is changed while watching.
            let font = self.font.unwrap_or_else(|| self.settings_font());
            actions = actions.push(padded_control(
                row![
                    icon::from_name("preferences-desktop-font-symbolic").size(16).symbolic(true),
                    slider(FONT.0..=FONT.1, font, Message::Font).step(1.0_f32).on_release(Message::FontDone),
                    text::body(trf("{0} pt", &[&format!("{font:.0}")])).width(Length::Fixed(48.0)),
                ]
                .spacing(12)
                .align_y(Alignment::Center),
            ));
            actions = actions.push(
                menu_button(text::body(tr("Clear captions")))
                    .on_press_maybe(runtime_ready.then(|| Message::Send(json!({"action": "clear"})))),
            );
        }
        actions = actions
            .push(divider::horizontal::default())
            .push(menu_button(text::body(tr("Open Maprisma Video Translator…"))).on_press(Message::OpenWindow));

        column![padded_control(top).padding([12, 16]), actions]
            .width(Length::Fixed(POPUP_WIDTH))
            .padding([0, 0, 8, 0])
            .into()
    }

    /// Settings (as Maprisma Launcher's page): ← Back and the title, then one row per setting,
    /// words at the left and the control at the right; a list opens under its row.
    fn settings_page(&self) -> Element<'_, Message> {
        let header = row![
            button::text(tr("Back")).leading_icon(icon::from_name("go-previous-symbolic").size(16)).on_press(Message::ToggleSettings),
            space::horizontal().width(Length::Fill),
            text::body(tr("Settings").to_uppercase()).class(theme::Text::Custom(dim_text)),
        ]
        .align_y(Alignment::Center);
        let choice = |label: String, section: Section| -> Element<'_, Message> {
            let open = self.expanded == Some(section);
            button::text(label)
                .trailing_icon(icon::from_name(if open { "pan-up-symbolic" } else { "pan-down-symbolic" }).size(16))
                .on_press(Message::Expand(section))
                .into()
        };
        let row_of = |label: String, control: Element<'static, Message>| {
            padded_control(row![text::body(label), space::horizontal().width(Length::Fill), control].spacing(12).align_y(Alignment::Center))
        };
        let mut page = column![padded_control(header), divider::horizontal::default()];
        if let Some(ref p) = self.update.progress {
            page = page.push(padded_control(update_ui::progress_view(p, &self.update.labels, Message::Update)));
        }

        let saved = i18n::saved_language();
        let system = i18n::system_language(&std::env::vars().collect());
        let system_name = i18n::LANGUAGE_NAMES.iter().find(|(c, _)| *c == system).map_or("English", |(_, n)| n);
        let languages: Vec<(String, String)> = std::iter::once(("auto".to_string(), trf("System ({0})", &[system_name])))
            .chain(i18n::LANGUAGE_NAMES.iter().map(|(c, n)| (c.to_string(), n.to_string())))
            .collect();
        let current = languages.iter().find(|(c, _)| *c == saved).map(|(_, l)| l.clone()).unwrap_or_default();
        page = page.push(row_of(tr("Language"), choice(current, Section::Language)));
        if self.expanded == Some(Section::Language) {
            for (code, label) in languages {
                let label = if code == saved { format!("✓ {label}") } else { label };
                page = page.push(menu_button(text::body(label)).on_press(Message::Language(code)));
            }
        }

        page = page.push(row_of(tr("F12 saves a screenshot"), toggler(self.screenshot_key).on_toggle(Message::SetShotKey).into()));

        let desktop = corners::desktop_radius().round().to_string();
        let corner_choices = [
            ("desktop", trf("Like the desktop ({0} px)", &[&desktop])),
            ("slight", trf("Slightly rounded ({0} px)", &["6"])),
            ("rounded", trf("Rounded ({0} px)", &["12"])),
            ("square", tr("Square")),
        ];
        let current = corner_choices.iter().find(|(c, _)| *c == self.corners).map(|(_, l)| l.clone()).unwrap_or_default();
        page = page.push(row_of(tr("Corners"), choice(current, Section::Corners)));
        if self.expanded == Some(Section::Corners) {
            for (code, label) in corner_choices {
                let label = if self.corners == code { format!("✓ {label}") } else { label };
                page = page.push(menu_button(text::body(label)).on_press(Message::Corners(code.into())));
            }
        }

        page = page.push(row_of(tr("App skin"), choice(skin_label(&self.skin), Section::Skin)));
        if self.expanded == Some(Section::Skin) {
            for skin in SKINS {
                let name = skin_label(skin);
                let label = if self.skin == skin { format!("✓ {name}") } else { name };
                let entry: Element<Message> = if let Some(st) = skin_style(skin) {
                    let dot = container(space::horizontal())
                        .width(Length::Fixed(10.0)).height(Length::Fixed(10.0))
                        .class(theme::Container::custom(move |_| iced_container::Style {
                            background: Some(Background::Color(st.accent)),
                            border: Border { radius: 5.0.into(), ..Default::default() }, ..Default::default()
                        }));
                    row![dot, text::body(label)].spacing(8).align_y(Alignment::Center).into()
                } else { text::body(label).into() };
                page = page.push(menu_button(entry).on_press(Message::Skin(skin.into())));
            }
        }

        // The captions' own settings (the controller keeps them), once its state is in.
        if self.state.get("settings").is_some() {
            let follow = setting(&self.state, "auto_scroll").and_then(Value::as_bool) != Some(false);
            page = page.push(row_of(
                tr("Follow new captions"),
                toggler(follow)
                    .on_toggle(|on| Message::Send(json!({"action": "configure", "settings": {"auto_scroll": on}})))
                    .into(),
            ));
        }

        page = page.push(divider::horizontal::default());
        page = page.push(padded_control(update_ui::settings_section(
            &self.update.status,
            &self.update.prefs,
            self.update.busy,
            &self.update.labels,
            Message::Update,
        )));

        if self.setting_error {
            page = page.push(padded_control(text::body(tr("Could not save the setting."))));
        }
        scrollable(page.width(Length::Fixed(POPUP_WIDTH)).padding([0, 0, 8, 0]))
            .height(Length::Shrink)
            .into()
    }

    fn save_interface(&mut self, key: &str, value: Value) {
        self.setting_error = i18n::save_interface(key, value).is_err();
    }

    fn expander(&self, section: Section, label: String, enabled: bool) -> Element<'_, Message> {
        let open = self.expanded == Some(section) && enabled;
        let arrow = if open { "go-up-symbolic" } else { "go-down-symbolic" };
        menu_button(
            row![text::body(label).width(Length::Fill), icon::from_name(arrow).size(16).symbolic(true)]
                .align_y(Alignment::Center),
        )
        .on_press_maybe(enabled.then_some(Message::Expand(section)))
        .into()
    }

    fn choice(&self, label: &str, selected: bool, payload: Value) -> Element<'_, Message> {
        let mark: Element<Message> = if selected {
            icon::from_name("object-select-symbolic").size(16).symbolic(true).into()
        } else {
            space::horizontal().width(Length::Fixed(16.0)).into()
        };
        menu_button(row![mark, text::body(tr(label))].spacing(8).padding([0, 0, 0, 12]).align_y(Alignment::Center))
            .on_press_maybe((!selected).then_some(Message::Send(payload)))
            .into()
    }

    fn read_look(&mut self) -> Task<Message> {
        let stamp = file_stamp(&i18n::settings_path());
        if self.settings_stamp != Some(stamp) {
            self.settings_stamp = Some(stamp);
            let (screenshot_key, corners, skin) = i18n::look_settings();
            self.screenshot_key = screenshot_key;
            self.corners = corners::normalize(&corners).to_string();
            self.skin = skin::normalize_skin(&skin).to_string();
            corners::set_current(&self.corners);
        }
        // The desktop's colours and corners (Maprisma Theme can change them any time); the
        // popup's view reads them (corners::apply, active_theme), this only re-reads them (at
        // most every 5 s) on a background thread. LookRefreshed then redraws.
        look::refresh_task(|_changed| Message::LookRefreshed)
    }

    fn close_popup(&mut self) -> Task<Message> {
        self.expanded = None;
        self.settings_open = false;
        self.update.menu_open = false;
        match self.popup.take() {
            Some(popup) => {
                self.shot.closed(popup);
                Task::batch([destroy_popup(popup), self.release()])
            }
            None => Task::none(),
        }
    }

    // Like closing the Omarchy popup: a controller without captions on screen exits.
    fn release(&self) -> Task<Message> {
        Task::perform(request(json!({"action": "release"})), |_| cosmic::Action::App(Message::Released))
    }

    fn send(&mut self, payload: Value) -> Task<Message> {
        self.busy += 1;
        Task::perform(request(payload), |state| cosmic::Action::App(Message::Answer(state)))
    }

    fn open_window(&mut self) -> Task<Message> {
        spawn(sibling("maprisma-video-translator"));
        self.close_popup()
    }
}

impl cosmic::Application for Translator {
    type Executor = cosmic::SingleThreadExecutor;
    type Flags = ();
    type Message = Message;
    const APP_ID: &'static str = APP_ID;

    fn core(&self) -> &Core {
        &self.core
    }

    fn core_mut(&mut self) -> &mut Core {
        &mut self.core
    }

    fn init(core: Core, _flags: ()) -> (Self, Task<Message>) {
        let mut core = core;
        crate::look::solid(&mut core);
        let mut app = Self { core, shot: Shot::new(SHOT_FOLDER), ..Default::default() };
        // Debug builds only: start on the settings page (for screenshots).
        app.settings_open = cfg!(debug_assertions) && std::env::var("MAPRISMA_SHOT_PAGE").as_deref() == Ok("settings");
        let look = app.read_look();
        let update_check = Task::perform(update_ui::check_if_due(&UPDATE_APP, false), |res| match res {
            Some(st) => cosmic::Action::App(Message::Update(update_ui::UpdateMsg::CheckFinished(st))),
            None => cosmic::Action::None,
        });
        (app, Task::batch([look, Task::done(cosmic::Action::App(Message::Poll)), update_check]))
    }

    fn on_close_requested(&self, id: window::Id) -> Option<Message> {
        Some(Message::CloseRequested(id))
    }

    fn subscription(&self) -> Subscription<Message> {
        Subscription::batch(vec![
            rectangle_tracker_subscription(0).map(|update| Message::Rectangle(update.1)),
            cosmic::iced::time::every(Duration::from_millis(1500)).map(|_| Message::Poll),
            Shot::subscription().map(Message::Shot),
            Subscription::run_with("maprisma-video-translator-captions", |_| {
                stream::channel(1, |_output: cosmic::iced::futures::channel::mpsc::Sender<Message>| async move {
                    run_captions().await;
                })
            }),
        ])
    }

    fn update(&mut self, message: Message) -> Task<Message> {
        match message {
            // Light poll for the icon; while the menu is open the full state instead.
            Message::Poll => {
                let look = self.read_look();
                if self.popup.is_some() {
                    if self.busy == 0 {
                        let state = Task::perform(request(json!({"action": "state"})), |s| {
                            cosmic::Action::App(Message::State(s))
                        });
                        return Task::batch([look, state]);
                    }
                } else {
                    let brief = Task::perform(brief(), |s| cosmic::Action::App(Message::Brief(s)));
                    return Task::batch([look, brief]);
                }
                return look;
            }
            Message::Shot(ShotMsg::Escape(id)) => {
                return match escape(
                    id,
                    self.popup,
                    self.shot.showing(id),
                    self.expanded.is_some() || self.update.menu_open,
                    self.settings_open,
                ) {
                    Escape::Note => self.shot.update(ShotMsg::Escape(id), self.screenshot_key, true, Message::Shot),
                    Escape::Collapse => {
                        self.expanded = None;
                        self.update.menu_open = false;
                        Task::none()
                    }
                    Escape::Back => {
                        self.settings_open = false;
                        Task::none()
                    }
                    Escape::ClosePopup => self.close_popup(),
                    Escape::Nothing => Task::none(),
                };
            }
            Message::Shot(message) => {
                // F12 takes the open popup, not the panel button.
                let ours = match &message {
                    ShotMsg::Key(id) => self.popup == Some(*id),
                    _ => true,
                };
                return self.shot.update(message, self.screenshot_key, ours, Message::Shot);
            }
            // The view reads the look itself (active_theme, corners); this message's redraw
            // is all a change needs, in the popup and on the panel icon.
            Message::LookRefreshed => {}
            Message::Brief(state) => self.running = state.is_some_and(|s| flag(&s, "running")),
            Message::State(state) => {
                if state.get("error").is_none() && state.get("settings").is_some() && self.busy == 0 {
                    self.running = flag(&state, "running");
                    self.state = state;
                }
            }
            Message::Answer(state) => {
                self.busy = self.busy.saturating_sub(1);
                if let Some(error) = state.get("error").and_then(Value::as_str) {
                    notify(error);
                } else if state.get("settings").is_some() {
                    self.running = flag(&state, "running");
                    self.state = state;
                }
            }
            Message::Send(payload) => {
                let settings = payload.get("settings");
                if settings.is_some_and(|s| s.get("target").is_some() || s.get("audio_input").is_some()) {
                    self.expanded = None;
                }
                let input = settings.and_then(|s| s.get("audio_input")).is_some();
                let task = self.send(payload);
                if input {
                    let outputs = self.send(json!({"action": "outputs"}));
                    return task.chain(outputs);
                }
                return task;
            }
            Message::Fix(index) => {
                if let Some((_, fixes)) = next_step(&self.state) {
                    if let Some(fix) = fixes.get(index).cloned() {
                        let mut tasks: Vec<Task<Message>> = fix.requests.into_iter().map(|r| self.send(r)).collect();
                        if fix.panel {
                            tasks.push(self.open_window());
                        }
                        return Task::batch(tasks);
                    }
                }
            }
            Message::Expand(section) => {
                self.expanded = if self.expanded == Some(section) { None } else { Some(section) };
            }
            Message::Font(size) => self.font = Some(size.round()),
            Message::FontDone => {
                if let Some(size) = self.font.take() {
                    if let Some(settings) = self.state.get_mut("settings").and_then(Value::as_object_mut) {
                        settings.insert("font_size".into(), json!(size as i64));
                    }
                    return self.send(json!({"action": "configure", "settings": {"font_size": size as i64}}));
                }
            }
            Message::OpenWindow => return self.open_window(),
            Message::Released => {}
            Message::ToggleSettings => {
                self.settings_open = !self.settings_open;
                self.expanded = None;
                self.update.menu_open = false;
            }
            Message::Language(code) => {
                self.expanded = None;
                self.save_interface("language", json!(code));
            }
            Message::Corners(choice) => {
                self.expanded = None;
                self.save_interface("corners", json!(choice));
                return self.read_look();
            }
            Message::Skin(choice) => {
                self.expanded = None;
                self.save_interface(SKIN_KEY, json!(skin::normalize_skin(&choice)));
                return self.read_look();
            }
            Message::SetShotKey(on) => {
                self.save_interface("screenshot_key", json!(on));
                return self.read_look();
            }
            Message::Rectangle(update) => match update {
                RectangleUpdate::Rectangle(r) => self.rectangle = r.1,
                RectangleUpdate::Init(tracker) => self.tracker = Some(tracker),
            },
            Message::CloseRequested(id) => {
                self.shot.closed(id);
                if self.popup == Some(id) {
                    self.popup = None;
                    self.expanded = None;
                    self.settings_open = false;
                    self.update.menu_open = false;
                    return self.release();
                }
            }
            Message::RightClick => {
                return match right_click(
                    self.running,
                    flag(&self.state, "overlay"),
                    self.popup.is_some() && !self.settings_open,
                    self.busy == 0,
                    &self.state,
                ) {
                    RightClick::Stop => self.send(json!({"action": "stop"})),
                    RightClick::Start => self.send(json!({"action": "start"})),
                    RightClick::OpenPopup => {
                        if self.popup.is_some() {
                            if self.settings_open {
                                self.settings_open = false;
                                self.expanded = None;
                            }
                            Task::none()
                        } else {
                            self.update(Message::TogglePopup)
                        }
                    }
                };
            }
            Message::TogglePopup => {
                if self.popup.is_some() {
                    return self.close_popup();
                }
                let refresh =
                    Task::perform(request(json!({"action": "state"})), |s| cosmic::Action::App(Message::State(s)));
                let open = cosmic::surface::surface_task(cosmic::surface::action::app_popup(
                    |_| Default::default(),
                    |app: &mut Self| {
                        let id = window::Id::unique();
                        app.popup = Some(id);
                        let mut settings =
                            app.core.applet.get_popup_settings(app.core.main_window_id().unwrap(), id, None, None, None);
                        let Rectangle { x, y, width, height } = app.rectangle;
                        settings.positioner.anchor_rect = Rectangle::<i32> {
                            x: x.max(1.0) as i32,
                            y: y.max(1.0) as i32,
                            width: width.max(1.0) as i32,
                            height: height.max(1.0) as i32,
                        };
                        settings.positioner.size = None;
                        settings
                    },
                    None,
                ));
                return Task::batch([open, refresh]);
            }
            Message::Update(msg) => match msg {
                update_ui::UpdateMsg::ToggleMenu => {
                    self.update.menu_open = !self.update.menu_open;
                }
                update_ui::UpdateMsg::Check => {
                    if !self.update.busy {
                        self.update.busy = true;
                        self.update.progress = Some(update::Progress::Checking);
                        return Task::perform(update_ui::check_if_due(&UPDATE_APP, true), |res| {
                            let st = res.unwrap_or_else(|| update::load_status(&UPDATE_APP));
                            cosmic::Action::App(Message::Update(update_ui::UpdateMsg::CheckFinished(st)))
                        });
                    }
                }
                update_ui::UpdateMsg::UpdateNow => {
                    if !self.update.busy {
                        self.update.busy = true;
                        self.update.menu_open = false;
                        self.update.progress = Some(update::Progress::Checking);
                        return update_ui::run_update_task(&UPDATE_APP, |m| {
                            cosmic::Action::App(Message::Update(m))
                        });
                    }
                }
                update_ui::UpdateMsg::UpdateViaSettings => {
                    self.update.menu_open = false;
                    if let Err(err) = update::launch_settings_update(UPDATE_APP.id) {
                        self.update.progress = Some(update::Progress::Failed(err.to_string()));
                    }
                }
                update_ui::UpdateMsg::OpenReleaseNotes => {
                    self.update.menu_open = false;
                    let url = self
                        .update
                        .status
                        .latest
                        .as_ref()
                        .map(|r| r.release_url.clone())
                        .or_else(|| {
                            UPDATE_APP
                                .validated_repo()
                                .map(|repo| format!("https://github.com/{repo}/releases"))
                        });
                    if let Some(url) = url
                        && let Err(err) = update::open_url(&url)
                    {
                        self.update.progress = Some(update::Progress::Failed(err.to_string()));
                    }
                }
                update_ui::UpdateMsg::OpenSettings => {
                    self.update.menu_open = false;
                    self.settings_open = true;
                    self.expanded = None;
                }
                update_ui::UpdateMsg::SetSchedule(schedule) => {
                    self.update.prefs.schedule = schedule;
                    if let Err(err) = update::set_prefs(&UPDATE_APP, self.update.prefs) {
                        self.update.progress = Some(update::Progress::Failed(err.to_string()));
                    }
                }
                update_ui::UpdateMsg::SetCompat(compat) => {
                    self.update.prefs.compat = compat;
                    if let Err(err) = update::set_prefs(&UPDATE_APP, self.update.prefs) {
                        self.update.progress = Some(update::Progress::Failed(err.to_string()));
                    } else {
                        self.update.status = update::load_status(&UPDATE_APP);
                    }
                }
                update_ui::UpdateMsg::CheckFinished(status) => {
                    self.update.busy = false;
                    if matches!(self.update.progress, Some(update::Progress::Checking)) {
                        self.update.progress = None;
                    }
                    self.update.status = status;
                }
                update_ui::UpdateMsg::Progress(p) => {
                    self.update.progress = Some(p);
                }
                update_ui::UpdateMsg::UpdateFinished(res) => {
                    self.update.busy = false;
                    match res {
                        Ok(restart) => {
                            self.update.progress = Some(update::Progress::Restarting);
                            if let Err(err) = update::relaunch(&restart) {
                                self.update.progress = Some(update::Progress::Failed(err.to_string()));
                            } else {
                                return cosmic::iced::exit();
                            }
                        }
                        Err(reason) => {
                            self.update.progress = Some(update::Progress::Failed(reason));
                        }
                    }
                }
                update_ui::UpdateMsg::DismissError => {
                    if matches!(self.update.progress, Some(update::Progress::Failed(_))) {
                        self.update.progress = None;
                    }
                }
            },
        }
        Task::none()
    }

    // COSMIC Settings' corner radius (and mode/accent) changes: refresh the cached desktop corners.
    fn system_theme_update(
        &mut self,
        _keys: &[&'static str],
        new_theme: &cosmic::cosmic_theme::Theme,
    ) -> cosmic::app::Task<Message> {
        corners::system_theme_update(&self.corners, new_theme, false)
    }

    fn view(&self) -> Element<'_, Message> {
        crate::look::keep_fonts();
        let horizontal = matches!(self.core.applet.anchor, PanelAnchor::Top | PanelAnchor::Bottom);
        let padding = self.core.applet.suggested_padding(true).0;
        let button = button::custom(self.panel_content())
            .padding(if horizontal { [0, padding] } else { [padding, 0] })
            .on_press_down(Message::TogglePopup)
            .class(theme::Button::AppletIcon);
        // Right click stops captions when running, or opens the menu so the destination is shown first.
        let button = mouse_area(button).on_right_press(Message::RightClick);
        let content: Element<Message> = match self.tracker.as_ref() {
            Some(tracker) => tracker.container(0, button).ignore_bounds(true).into(),
            None => button.into(),
        };
        autosize::autosize(content, AUTOSIZE_ID.clone()).into()
    }

    fn view_window(&self, id: window::Id) -> Element<'_, Message> {
        crate::look::keep_fonts();
        let page = if self.settings_open { self.settings_page() } else { self.menu() };
        let content = match self.shot.card(id, Message::Shot) {
            Some(card) => column![card, page].width(Length::Fixed(POPUP_WIDTH)).into(),
            None => page,
        };
        let content: Element<Message> = if skin_style(&self.skin).is_some() {
            container(content).class(skin_card(&self.skin)).into()
        } else {
            content
        };
        match active_theme(&self.skin, &self.corners) {
            Some(theme) => cosmic::iced::widget::themer(Some(theme), self.core.applet.popup_container(content)).into(),
            None => self.core.applet.popup_container(content).into(),
        }
    }

    fn style(&self) -> Option<cosmic::iced::theme::Style> {
        Some(cosmic::applet::style())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn steps_and_fixes() {
        let state = json!({
            "settings": {},
            "setup": {"busy": false, "phase": "", "message": ""},
            "steps": [
                {"id": "runtime", "ok": true},
                {"id": "device", "ok": false, "problem": "Choose a device.", "fixes": [
                    {"label": "Use Speakers", "settings": {"output": "speakers"}},
                    {"label": "Capture microphone instead", "settings": {"audio_input": "Microphone", "output": ""}},
                    {"label": "Enter API key…", "panel": "provider"}
                ]}
            ]
        });
        let (problem, fixes) = next_step(&state).unwrap();
        assert_eq!(problem, "Choose a device.");
        assert_eq!(fixes.len(), 3);
        assert_eq!(fixes[0].requests, vec![json!({"action": "configure", "settings": {"output": "speakers"}})]);
        assert_eq!(fixes[1].requests.len(), 2);
        assert_eq!(fixes[1].requests[1], json!({"action": "outputs"}));
        assert!(fixes[2].panel && fixes[2].requests.is_empty());
    }

    #[test]
    fn busy_setup_and_ready() {
        let busy = json!({"setup": {"busy": true, "message": "Installing…"}, "steps": []});
        assert_eq!(next_step(&busy).unwrap().0, "Installing…");
        let ready = json!({"setup": {}, "steps": [{"id": "runtime", "ok": true}]});
        assert!(next_step(&ready).is_none());
        let failed = json!({"setup": {"phase": "error", "message": "uv failed."},
                            "steps": [{"id": "runtime", "ok": false, "problem": "Needs setup.", "fixes": [{"label": "Set up now", "action": "setup"}]}]});
        let (problem, fixes) = next_step(&failed).unwrap();
        assert_eq!(problem, "uv failed. Needs setup.");
        assert_eq!(fixes[0].requests, vec![json!({"action": "setup"})]);
    }

    #[test]
    fn escape_goes_from_the_innermost_outwards() {
        let popup = window::Id::unique();
        let other = window::Id::unique();
        assert_eq!(escape(popup, Some(popup), true, true, true), Escape::Note);
        assert_eq!(escape(popup, Some(popup), false, true, true), Escape::Collapse);
        assert_eq!(escape(popup, Some(popup), false, false, true), Escape::Back);
        assert_eq!(escape(popup, Some(popup), false, false, false), Escape::ClosePopup);
        assert_eq!(escape(other, Some(popup), false, true, true), Escape::Nothing);
        assert_eq!(escape(popup, None, false, false, false), Escape::Nothing);
    }

    #[test]
    fn right_click_never_starts_blind_without_showing_destination() {
        let ready = json!({
            "settings": {"provider": "llama.cpp"},
            "steps": [{"id": "runtime", "ok": true}],
            "destination": {
                "provider": "llama.cpp",
                "host": "127.0.0.1",
                "address": "127.0.0.1:8080",
                "loopback": true,
                "encrypted": false,
                "problem": ""
            }
        });
        // Stopping always works immediately, even with the popup closed and unloaded state.
        assert_eq!(right_click(true, false, false, true, &Value::Null), RightClick::Stop);
        assert_eq!(right_click(false, true, false, true, &Value::Null), RightClick::Stop);
        // With popup closed, on the settings page (main_page_visible = false), or state/destination missing,
        // right-click opens/returns to the popup main page first.
        assert_eq!(right_click(false, false, false, true, &Value::Null), RightClick::OpenPopup);
        assert_eq!(right_click(false, false, false, true, &ready), RightClick::OpenPopup);
        assert_eq!(right_click(false, false, true, true, &Value::Null), RightClick::OpenPopup);
        let no_dest = json!({"settings": {}, "steps": [{"id": "runtime", "ok": true}]});
        assert_eq!(right_click(false, false, true, true, &no_dest), RightClick::OpenPopup);
        // Mirrors the Start button's guards: never starts while busy, stopping, downloading, or setting up.
        assert_eq!(right_click(false, false, true, false, &ready), RightClick::OpenPopup);
        let mut stopping = ready.clone();
        stopping["stopping"] = json!(true);
        assert_eq!(right_click(false, false, true, true, &stopping), RightClick::OpenPopup);
        let mut downloading = ready.clone();
        downloading["downloading"] = json!(true);
        assert_eq!(right_click(false, false, true, true, &downloading), RightClick::OpenPopup);
        let mut setting_up = ready.clone();
        setting_up["setup"] = json!({"busy": true});
        assert_eq!(right_click(false, false, true, true, &setting_up), RightClick::OpenPopup);
        // Once the popup's main page is open, idle, and showing a ready destination, right-click can start.
        assert_eq!(right_click(false, false, true, true, &ready), RightClick::Start);
    }
}
