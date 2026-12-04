use maprisma_video_translator_control::*;
use serde_json::{Value, json};

#[derive(Clone, Debug, PartialEq)]
pub struct Action {
    pub requests: Vec<Value>,
    pub window: bool,
    /// The icon's click: close the window when it is in front, else show it (`--toggle`).
    pub toggle: bool,
}
#[derive(Clone, Debug, PartialEq)]
pub struct Item {
    pub id: i32,
    pub label: String,
    pub enabled: bool,
    pub selected: Option<bool>,
    pub children: Vec<Item>,
    pub action: Option<Action>,
}
impl Item {
    fn new(id: i32, label: impl Into<String>, enabled: bool, requests: Vec<Value>) -> Self {
        Self {
            id,
            label: label.into(),
            enabled,
            selected: None,
            children: vec![],
            action: (!requests.is_empty()).then_some(Action {
                requests,
                window: false,
                toggle: false,
            }),
        }
    }
    pub fn find(&self, id: i32) -> Option<&Item> {
        if self.id == id {
            Some(self)
        } else {
            self.children.iter().find_map(|c| c.find(id))
        }
    }
    pub fn activate(&self, id: i32) -> Option<Action> {
        self.find(id)
            .filter(|i| i.enabled)
            .and_then(|i| i.action.clone())
    }
}
pub fn status(state: &Value) -> String {
    let setup = &state["setup"];
    let mut text = if flag(setup, "busy") || string(setup, "phase") == "error" {
        string(setup, "message")
    } else {
        ""
    }
    .to_owned();
    if text.is_empty() {
        text = string(state, "status").to_owned();
    }
    if text.is_empty() {
        text = tr("Maprisma Video Translator");
    }
    text = tr(&text);
    if let Some(checks) = state["checks"].as_array() {
        for c in checks.iter().filter(|c| string(c, "status") == "error") {
            text.push_str(&format!(
                "\n✕ {}: {}",
                tr(string(c, "label")),
                check_detail(c, state)
            ));
        }
    }
    text
}
pub fn tooltip(state: &Value) -> String {
    let mut text = status(state);
    let note = destination_note(state);
    if !note.is_empty() {
        text.push_str("\n\n");
        text.push_str(&note);
    }
    text
}
/// Middle-click on the tray icon: stops captions when running/shown, starts them when the state
/// and destination are already loaded and ready (so the tooltip shows the destination), and
/// otherwise opens the Maprisma Video Translator window so nothing is sent blind.
pub fn secondary_action(state: &Value) -> Action {
    if flag(state, "running") || flag(state, "overlay") {
        Action {
            requests: vec![json!({"action": "stop"})],
            window: false,
            toggle: false,
        }
    } else if is_ready(state) && destination_ready(state) {
        Action {
            requests: vec![json!({"action": "toggle"})],
            window: false,
            toggle: false,
        }
    } else {
        Action {
            requests: vec![],
            window: true,
            toggle: false,
        }
    }
}
pub fn menu(state: &Value, busy: bool) -> Item {
    let loaded = state.get("settings").is_some();
    let steps = state["steps"].as_array().cloned().unwrap_or_default();
    let runtime = loaded
        && !steps
            .iter()
            .any(|s| string(s, "id") == "runtime" && !flag(s, "ok"));
    let ready = loaded && !steps.is_empty() && steps.iter().all(|s| flag(s, "ok"));
    let running = flag(state, "running");
    let step = loaded.then(|| next_step(state)).flatten();
    let destination = destination_note(state);
    let control = |id, label, action, enabled| {
        Item::new(id, label, enabled && !busy, vec![json!({"action":action})])
    };
    let mut items = vec![Item::new(1, status(state), false, vec![])];
    if !destination.is_empty() && step.as_ref().is_none_or(|(problem, _)| problem != &destination) {
        items.push(Item::new(7, destination, false, vec![]));
    }
    items.extend([
        control(
            2,
            tr("Start"),
            "start",
            ready
                && !running
                && !flag(state, "stopping")
                && !flag(state, "downloading")
                && !flag(&state["setup"], "busy"),
        ),
        control(
            3,
            tr("Stop"),
            "stop",
            (running || flag(state, "overlay")) && !flag(state, "stopping"),
        ),
        control(4, tr("Captions"), "show", runtime),
    ]);
    if let Some((problem, fixes)) = step {
        items.push(Item::new(5, problem, false, vec![]));
        for (i, fix) in fixes.into_iter().enumerate() {
            let mut item = Item::new(1000 + i as i32, fix.label, !busy, vec![]);
            item.action = Some(Action {
                requests: fix.requests,
                window: fix.panel,
                toggle: false,
            });
            items.push(item);
        }
    }
    if flag(state, "downloading") {
        items.push(control(6, tr("Cancel download"), "cancel-download", true));
    }
    // Language, input, following and font size live in the settings window.
    if loaded {
        items.push(control(14, tr("Clear captions"), "clear", runtime));
    }
    let mut open = Item::new(15, tr("Settings…"), true, vec![]);
    open.action = Some(Action {
        requests: vec![],
        window: true,
        toggle: false,
    });
    items.push(open);
    Item {
        id: 0,
        label: String::new(),
        enabled: true,
        selected: None,
        children: items,
        action: None,
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    fn ready() -> Value {
        json!({"settings":{},"steps":[{"id":"runtime","ok":true}]})
    }
    #[test]
    fn readiness_and_running() {
        assert!(menu(&Value::Null, false).activate(2).is_none());
        let mut state = ready();
        assert_eq!(
            menu(&state, false).activate(2).unwrap().requests,
            vec![json!({"action":"start"})]
        );
        state["running"] = json!(true);
        let m = menu(&state, false);
        assert!(m.activate(2).is_none());
        assert!(m.activate(3).is_some());
        assert!(menu(&ready(), true).activate(2).is_none());
    }
    #[test]
    fn settings_and_fixes() {
        let mut state = ready();
        let m = menu(&state, false);
        // Only the controls and Settings…: the options are in the window.
        let labels: Vec<_> = m.children.iter().map(|i| i.label.as_str()).collect();
        assert_eq!(
            labels[1..],
            ["Start", "Stop", "Captions", "Clear captions", "Settings…"]
        );
        for id in [10, 11, 12, 13, 101, 201, 332] {
            assert!(m.find(id).is_none());
        }
        assert!(m.activate(15).unwrap().window);
        assert!(m.activate(-1).is_none());
        state["steps"] = json!([{"id":"provider","ok":false,"problem":"Key needed","fixes":[{"label":"Enter key","panel":"provider","settings":{"provider":"Online"}}]}]);
        let a = menu(&state, false).activate(1000).unwrap();
        assert!(a.window);
        assert_eq!(a.requests[0]["settings"]["provider"], "Online");
    }
    #[test]
    fn destination_note_is_shown_before_start_and_in_tooltip() {
        let mut state = ready();
        state["status"] = json!("Ready");
        state["settings"] = json!({"provider": "Ollama"});
        state["destination"] = json!({
            "provider": "Ollama",
            "host": "127.0.0.1",
            "address": "127.0.0.1:11434",
            "loopback": true,
            "encrypted": false,
            "problem": ""
        });
        let m = menu(&state, false);
        let note_item = m.find(7).expect("destination note item");
        assert!(!note_item.enabled);
        assert!(note_item.label.contains("Ollama") && note_item.label.contains("127.0.0.1:11434"));
        assert!(note_item.label.contains("Maprisma Video Translator"));
        // Placed directly before Start (id 2).
        let ids: Vec<_> = m.children.iter().map(|i| i.id).collect();
        let pos_note = ids.iter().position(|&id| id == 7).unwrap();
        let pos_start = ids.iter().position(|&id| id == 2).unwrap();
        assert_eq!(pos_note + 1, pos_start);
        // Tooltip carries status + destination note.
        let tip = tooltip(&state);
        assert!(tip.contains("Ollama") && tip.contains("127.0.0.1:11434"));
    }
    #[test]
    fn middle_click_opens_window_unless_stopping_or_ready_with_destination() {
        // Unloaded or missing destination: open window, never blind-send toggle.
        assert_eq!(
            secondary_action(&Value::Null),
            Action { requests: vec![], window: true, toggle: false }
        );
        assert_eq!(
            secondary_action(&ready()),
            Action { requests: vec![], window: true, toggle: false }
        );
        // Running: stops immediately even without destination loaded.
        assert_eq!(
            secondary_action(&json!({"running": true})),
            Action { requests: vec![json!({"action": "stop"})], window: false, toggle: false }
        );
        // Ready with valid destination: toggles captions.
        let mut state = ready();
        state["destination"] = json!({
            "provider": "llama.cpp",
            "host": "127.0.0.1",
            "address": "127.0.0.1:8080",
            "loopback": true,
            "encrypted": false,
            "problem": ""
        });
        assert_eq!(
            secondary_action(&state),
            Action { requests: vec![json!({"action": "toggle"})], window: false, toggle: false }
        );
    }
}
