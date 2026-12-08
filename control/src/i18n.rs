//! Shared, bundled interface translations. The Python backend remains language-neutral.
use serde_json::Value;
use std::{collections::HashMap, path::PathBuf, sync::LazyLock};
const CODES: [&str; 8] = ["en", "de", "fr", "es", "it", "pt", "nl", "pl"];
static CATALOGS: LazyLock<HashMap<String, HashMap<String, String>>> = LazyLock::new(|| {
    serde_json::from_str(include_str!("translations.json")).expect("generated catalogs")
});
pub fn system_language(env: &HashMap<String, String>) -> String {
    let locale = ["LC_ALL", "LC_MESSAGES", "LANG"]
        .iter()
        .filter_map(|key| env.get(*key))
        .find(|s| !s.is_empty())
        .map(String::as_str)
        .unwrap_or("");
    let code = locale
        .split(['_', '.', '-', '@'])
        .next()
        .unwrap_or("")
        .to_lowercase();
    if CODES.contains(&code.as_str()) {
        code
    } else {
        "en".into()
    }
}
/// interface.json: the language, F12 and Corners settings the window and the applet share.
pub fn settings_path() -> PathBuf {
    let config = std::env::var_os("XDG_CONFIG_HOME")
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .unwrap_or_else(|| crate::home().join(".config"));
    config.join("maprisma-video-translator/interface.json")
}
/// Settings › F12 saves a screenshot (on unless `"screenshot_key": false`) and › Corners
/// (`"corners"`: "desktop", "slight", "rounded", "square"), set in the window, kept in the same
/// file as the language.
pub fn look_settings() -> (bool, String, String) {
    let saved = std::fs::read_to_string(settings_path())
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .unwrap_or(Value::Null);
    (
        saved.get("screenshot_key").and_then(Value::as_bool) != Some(false),
        saved.get("corners").and_then(Value::as_str).unwrap_or("").to_string(),
        saved.get("skin").and_then(Value::as_str).unwrap_or("").to_string(),
    )
}
/// The saved interface language as the window keeps it: "auto" (the system's) or a code.
pub fn saved_language() -> String {
    let saved = std::fs::read_to_string(settings_path())
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v["language"].as_str().map(str::to_owned))
        .unwrap_or_default();
    if CODES.contains(&saved.as_str()) { saved } else { "auto".into() }
}
/// The interface languages, code and own name (as the window lists them).
pub const LANGUAGE_NAMES: [(&str, &str); 8] = [
    ("en", "English"),
    ("de", "Deutsch"),
    ("fr", "Français"),
    ("es", "Español"),
    ("it", "Italiano"),
    ("pt", "Português"),
    ("nl", "Nederlands"),
    ("pl", "Polski"),
];
/// Saves one interface setting ("language", "screenshot_key", "corners"), keeping every other
/// key of the file the window writes too.
pub fn save_interface(key: &str, value: Value) -> std::io::Result<()> {
    let path = settings_path();
    let mut settings = std::fs::read_to_string(&path)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .filter(Value::is_object)
        .unwrap_or_else(|| Value::Object(Default::default()));
    if matches!((key, value.as_str()), ("skin", Some("native")) | ("corners", Some("desktop"))) {
        settings.as_object_mut().unwrap().remove(key);
    } else {
        settings[key] = value;
    }
    if let Some(folder) = path.parent() {
        std::fs::create_dir_all(folder)?;
    }
    crate::write_atomically(&path, settings.to_string().as_bytes())
}
/// The interface file's path and stamp (modification time, size, inode) when [language] last
/// read it, with its answer: every `tr` asks, the file is read again only when it changed.
type LanguageCache = Option<(PathBuf, Option<(std::time::SystemTime, u64, u64)>, String)>;
static LANGUAGE: std::sync::Mutex<LanguageCache> = std::sync::Mutex::new(None);
pub fn language() -> String {
    use std::os::unix::fs::MetadataExt;
    let file = settings_path();
    let stamp = std::fs::metadata(&file)
        .ok()
        .and_then(|m| Some((m.modified().ok()?, m.len(), m.ino())));
    let mut cache = LANGUAGE.lock().unwrap_or_else(|e| e.into_inner());
    if let Some((path, seen, code)) = cache.as_ref()
        && *path == file
        && *seen == stamp
    {
        return code.clone();
    }
    let selected = std::fs::read_to_string(&file)
        .ok()
        .and_then(|s| serde_json::from_str::<Value>(&s).ok())
        .and_then(|v| v["language"].as_str().map(str::to_owned))
        .unwrap_or_default();
    let code = if CODES.contains(&selected.as_str()) {
        selected
    } else {
        system_language(&std::env::vars().collect())
    };
    *cache = Some((file, stamp, code.clone()));
    code
}
pub fn tr(english: &str) -> String {
    let catalog = &CATALOGS[&language()];
    if let Some(text) = catalog.get(english) {
        return text.clone();
    }
    // Match backend templates without interpreting or translating captured data.
    let mut templates: Vec<_> = catalog.iter().collect();
    templates.sort_by_key(|(key, _)| std::cmp::Reverse(key.len()));
    for (key, translation) in templates {
        if !key.contains("{0}") {
            continue;
        }
        if let Some(mut values) = capture(key, english) {
            for (index, value) in values.iter_mut().enumerate() {
                if nested(key, index) {
                    *value = tr(value);
                }
            }
            return substitute(
                translation,
                &values.iter().map(String::as_str).collect::<Vec<_>>(),
            );
        }
    }
    english.into()
}
fn capture(template: &str, text: &str) -> Option<Vec<String>> {
    let mut remaining = text;
    let mut tail = template;
    let mut values = Vec::new();
    for index in 0.. {
        let marker = format!("{{{index}}}");
        let Some((prefix, after)) = tail.split_once(&marker) else {
            return (remaining == tail).then_some(values);
        };
        remaining = remaining.strip_prefix(prefix)?;
        let next = format!("{{{}}}", index + 1);
        let suffix = after.split_once(&next).map(|p| p.0).unwrap_or(after);
        let length = if after.contains(&next) {
            remaining.find(suffix)?
        } else {
            remaining.strip_suffix(suffix)?.len()
        };
        values.push(remaining[..length].into());
        remaining = &remaining[length..];
        tail = after;
    }
    unreachable!()
}
fn substitute(template: &str, values: &[&str]) -> String {
    let mut output = String::new();
    let mut tail = template;
    while let Some(start) = tail.find('{') {
        output.push_str(&tail[..start]);
        let Some(end) = tail[start..].find('}').map(|end| start + end) else {
            output.push_str(&tail[start..]);
            return output;
        };
        let slot = &tail[start..=end];
        let value = tail[start + 1..end]
            .parse::<usize>()
            .ok()
            .and_then(|index| values.get(index));
        output.push_str(value.copied().unwrap_or(slot));
        tail = &tail[end + 1..];
    }
    output.push_str(tail);
    output
}

pub fn trf(english: &str, values: &[&str]) -> String {
    substitute(&tr(english), values)
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn locale_precedence_and_fallback() {
        for (all, messages, lang, expected) in [
            ("", "", "de_DE.UTF-8", "de"),
            ("xx_YY", "fr_FR", "de", "en"),
            ("", "pl_PL", "de", "pl"),
            ("C", "fr", "de", "en"),
            ("", "", "", "en"),
        ] {
            let env = [("LC_ALL", all), ("LC_MESSAGES", messages), ("LANG", lang)]
                .into_iter()
                .map(|(k, v)| (k.into(), v.into()))
                .collect();
            assert_eq!(system_language(&env), expected);
        }
    }
    #[test]
    fn template_values_are_preserved() {
        assert_eq!(
            substitute("{0} {1}", &["device {1}", "value"]),
            "device {1} value"
        );
        assert_eq!(
            capture(
                "Enter the API key or bearer token for {0}.",
                "Enter the API key or bearer token for https://example.com/v1."
            ),
            Some(vec!["https://example.com/v1".into()])
        );
        assert_eq!(
            capture(
                "Download Whisper {0} ({1})",
                "Download Whisper small (480 MB)"
            ),
            Some(vec!["small".into(), "480 MB".into()])
        );
        let empty = "llama.cpp is running — no models in {0} yet.";
        assert_eq!(
            capture(empty, "llama.cpp is running — no models in ~/Models yet."),
            Some(vec!["~/Models".into()])
        );
        assert!(nested(empty, 0) && nested("llama.cpp has no models in {0} yet.", 0));
    }
}

fn nested(key: &str, index: usize) -> bool {
    matches!(
        key,
        "Maprisma Video Translator needs a one-time setup: {0}."
            | "{0} and {1}"
            | "{0} · worker stopped"
            | "Runtime setup failed: {0}"
            | "llama.cpp is running — no models in {0} yet."
            | "llama.cpp has no models in {0} yet."
    ) || (key == "{0} is not installed or has no user service. {1}" && index == 1)
        || key == "Enter the API key or bearer token for {0}."
}
