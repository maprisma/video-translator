pub mod i18n;
pub use i18n::{tr, trf};
use serde_json::{Value, json};
use std::{path::{Path, PathBuf}, process::Stdio, time::Duration};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
const RESTART_DELAY: Duration = Duration::from_secs(5);
pub const LANGUAGES: [&str; 18] = [
    "German",
    "English",
    "French",
    "Spanish",
    "Italian",
    "Portuguese",
    "Dutch",
    "Polish",
    "Ukrainian",
    "Russian",
    "Japanese",
    "Chinese",
    "Korean",
    "Arabic",
    "Hindi",
    "Turkish",
    "Indonesian",
    "Vietnamese",
];
pub const INPUTS: [(&str, &str); 2] = [
    (
        "Audio output",
        "Audio output · what you hear (video, calls)",
    ),
    ("Microphone", "Microphone · speech in the room"),
];

pub fn home() -> PathBuf {
    std::env::var_os("HOME")
        .map(PathBuf::from)
        .unwrap_or_default()
}

pub fn data_home() -> PathBuf {
    std::env::var_os("XDG_DATA_HOME")
        .map(PathBuf::from)
        .unwrap_or_else(|| home().join(".local/share"))
}

// VIDEO_TRANSLATOR_BACKEND (development) or the installed copy.
pub fn bridge_script() -> PathBuf {
    std::env::var_os("VIDEO_TRANSLATOR_BACKEND")
        .map(PathBuf::from)
        .unwrap_or_else(|| data_home().join("maprisma-video-translator/backend"))
        .join("bridge.sh")
}

fn uid() -> u32 {
    // SAFETY: getuid cannot fail.
    unsafe { libc::getuid() }
}

// A folder no other account can change names in: ours or root's, not writable by group or
// others, or root's with the sticky bit (as /tmp). As core._closed_folder in the backend.
fn closed_folder(info: &std::fs::Metadata, me: u32) -> bool {
    use std::os::unix::fs::MetadataExt;
    let mode = info.mode();
    info.file_type().is_dir()
        && (info.uid() == 0 || info.uid() == me)
        && (mode & 0o022 == 0 || (info.uid() == 0 && mode & 0o1000 != 0))
}

// `root` when it is a real folder of this user that group and others cannot write, under
// folders (from / down) no other account can change; as core._private_runtime.
fn private_runtime(root: &std::ffi::OsStr, me: u32) -> Option<PathBuf> {
    use std::os::unix::fs::MetadataExt;
    use std::path::Component;
    let raw = std::path::Path::new(root);
    if !raw.is_absolute() {
        return None;
    }
    // Lexically normalised like os.path.normpath: "." and "//" dropped, ".." removes a name.
    let mut path = PathBuf::from("/");
    for part in raw.components() {
        match part {
            Component::Normal(name) => path.push(name),
            Component::ParentDir => {
                path.pop();
            }
            _ => {}
        }
    }
    let info = std::fs::symlink_metadata(&path).ok()?;
    if !info.file_type().is_dir() || info.uid() != me || info.mode() & 0o022 != 0 {
        return None;
    }
    let mut above = path.parent();
    while let Some(folder) = above {
        if !closed_folder(&std::fs::symlink_metadata(folder).ok()?, me) {
            return None;
        }
        above = folder.parent();
    }
    Some(path)
}

// The folder for the controller socket and the locks, the same one as core.runtime_dir() in
// the backend: $XDG_RUNTIME_DIR when it is private (see private_runtime), else
// <fallback_base>/video-trans-<uid>, made 0700 and checked to be a real folder of this user
// without group or other bits. Never shared /tmp itself.
pub fn runtime_dir_in(runtime: Option<&std::ffi::OsStr>, fallback_base: &std::path::Path) -> Result<PathBuf, String> {
    use std::os::unix::fs::{DirBuilderExt, MetadataExt};
    let me = uid();
    if let Some(checked) = runtime.filter(|r| !r.is_empty()).and_then(|r| private_runtime(r, me)) {
        return Ok(checked);
    }
    let fallback = fallback_base.join(format!("video-trans-{me}"));
    match std::fs::DirBuilder::new().mode(0o700).create(&fallback) {
        Ok(()) => {}
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(error) => return Err(error.to_string()),
    }
    let info = std::fs::symlink_metadata(&fallback).map_err(|e| e.to_string())?;
    if !info.file_type().is_dir() || info.uid() != me || info.mode() & 0o077 != 0 {
        return Err(format!(
            "{} is not a private folder of yours; set XDG_RUNTIME_DIR or remove it.",
            fallback.display()
        ));
    }
    Ok(fallback)
}

pub fn runtime_dir() -> Result<PathBuf, String> {
    runtime_dir_in(
        std::env::var_os("XDG_RUNTIME_DIR").as_deref(),
        std::path::Path::new("/tmp"),
    )
}

// The controller's owner-only socket (bridge.socket_path() in the backend); None when there is
// no private folder for it.
pub fn socket_path() -> Option<PathBuf> {
    runtime_dir()
        .ok()
        .map(|dir| dir.join(format!("video-trans-{}.sock", uid())))
}

// Connect to the controller's socket, only when its other end runs as this user
// (SO_PEERCRED), checked before anything is sent.
pub async fn connect_controller(path: &std::path::Path) -> Option<tokio::net::UnixStream> {
    let stream = tokio::net::UnixStream::connect(path).await.ok()?;
    let peer = stream.peer_cred().ok()?;
    (peer.uid() == uid()).then_some(stream)
}

pub fn sibling(name: &str) -> PathBuf {
    std::env::current_exe()
        .ok()
        .and_then(|exe| exe.parent().map(|dir| dir.join(name)))
        .filter(|p| p.is_file())
        .unwrap_or_else(|| name.into())
}

/// Text for a desktop notification body: no markup characters (`<`, `>`, `&` are dropped, since
/// notification servers may read the body as markup), no control characters, at most 300 characters.
pub fn plain_notice(text: &str) -> String {
    text.chars()
        .filter(|c| !matches!(c, '<' | '>' | '&') && !c.is_control())
        .take(300)
        .collect()
}

/// Writes `bytes` to `path` through a fresh temporary file next to it, created exclusively
/// (`create_new`: never an existing file or link, never a name the window uses at the same
/// moment), then renamed into place.
pub fn write_atomically(path: &Path, bytes: &[u8]) -> std::io::Result<()> {
    use std::io::Write;
    static COUNTER: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let folder = path.parent().unwrap_or(Path::new("."));
    let name = path.file_name().and_then(|n| n.to_str()).unwrap_or("file");
    let mut attempt = 0;
    loop {
        let unique = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map(|d| d.as_nanos())
            .unwrap_or(0);
        let count = COUNTER.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let temporary = folder.join(format!(".{name}.{}-{unique}-{count}.tmp", std::process::id()));
        let mut file = match std::fs::OpenOptions::new().write(true).create_new(true).open(&temporary) {
            Ok(file) => file,
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists && attempt < 8 => {
                attempt += 1;
                continue;
            }
            Err(e) => return Err(e),
        };
        let written = file.write_all(bytes).and_then(|_| file.sync_all()).and_then(|_| std::fs::rename(&temporary, path));
        if written.is_err() {
            let _ = std::fs::remove_file(&temporary);
        }
        return written;
    }
}

pub fn spawn(program: PathBuf) {
    spawn_args(program, &[]);
}

pub fn spawn_args(program: PathBuf, args: &[&str]) {
    // Reaped when it ends (a `--toggle` ends at once): no zombies in the long-running tray.
    if let Ok(mut child) = std::process::Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
    {
        std::thread::spawn(move || child.wait());
    }
}

// ------------------------------------------------------------------------- controller

// One request through the bridge (one JSON line in, one out): the controller's state with the
// setup steps, or {error}. The bridge starts the controller only for actions that need it.
pub async fn request(payload: Value) -> Value {
    let run = async {
        let mut child = tokio::process::Command::new("bash")
            .arg(bridge_script())
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .map_err(|e| e.to_string())?;
        if let Some(mut stdin) = child.stdin.take() {
            stdin
                .write_all(format!("{payload}\n").as_bytes())
                .await
                .map_err(|e| e.to_string())?;
        }
        let out = child.wait_with_output().await.map_err(|e| e.to_string())?;
        let text = String::from_utf8_lossy(&out.stdout);
        serde_json::from_str::<Value>(text.trim().lines().last().unwrap_or("{}"))
            .map_err(|e| e.to_string())
    };
    match tokio::time::timeout(Duration::from_secs(60), run).await {
        Ok(Ok(state)) => state,
        Ok(Err(error)) => json!({ "error": trf("Maprisma Video Translator: {0}", &[&error]) }),
        Err(_) => {
            json!({ "error": tr("Maprisma Video Translator: the caption controller did not answer.") })
        }
    }
}

// The light poll ({running, starting}) straight on the controller's socket, so nothing is
// started while Maprisma Video Translator is off. None when no controller runs.
pub async fn brief() -> Option<Value> {
    let path = socket_path()?;
    if !path.exists() {
        return None;
    }
    let ask = async {
        let mut stream = connect_controller(&path).await?;
        stream.write_all(b"{\"action\": \"brief\"}\n").await.ok()?;
        let mut line = String::new();
        BufReader::new(stream.take(65536))
            .read_line(&mut line)
            .await
            .ok()?;
        serde_json::from_str::<Value>(&line)
            .ok()
            .filter(|v| v.get("error").is_none())
    };
    tokio::time::timeout(Duration::from_secs(2), ask)
        .await
        .ok()
        .flatten()
}

pub fn flag(state: &Value, key: &str) -> bool {
    state.get(key).and_then(Value::as_bool) == Some(true)
}

pub fn string<'a>(state: &'a Value, key: &str) -> &'a str {
    state.get(key).and_then(Value::as_str).unwrap_or("")
}

pub fn setting<'a>(state: &'a Value, key: &str) -> Option<&'a Value> {
    state.get("settings").and_then(|s| s.get(key))
}

#[derive(Debug, Clone)]
pub struct Fix {
    pub label: String,
    pub requests: Vec<Value>,
    pub panel: bool,
}

// The requests a setup fix stands for ({label, action?, settings?, panel?} from readiness.steps()).
pub fn fix_requests(fix: &Value) -> Vec<Value> {
    let mut requests = Vec::new();
    if let Some(settings) = fix.get("settings").filter(|s| s.is_object()) {
        requests.push(json!({"action": "configure", "settings": settings}));
    }
    if let Some(action) = fix.get("action").and_then(Value::as_str) {
        requests.push(json!({ "action": action }));
    }
    if fix
        .get("settings")
        .and_then(|s| s.get("audio_input"))
        .is_some()
    {
        requests.push(json!({"action": "outputs"}));
    }
    requests
}

// What stands in the way of captions: the running setup, or the first failed setup step with
// the buttons that fix it. None when everything is ready.
pub fn next_step(state: &Value) -> Option<(String, Vec<Fix>)> {
    let setup = state.get("setup").unwrap_or(&Value::Null);
    if flag(setup, "busy") {
        let message = Some(string(setup, "message"))
            .filter(|m| !m.is_empty())
            .unwrap_or("Setting up…");
        return Some((tr(message), Vec::new()));
    }
    let failed = state
        .get("steps")
        .and_then(Value::as_array)?
        .iter()
        .find(|step| step.get("ok").and_then(Value::as_bool) != Some(true))?;
    let mut problem = string(failed, "problem").to_string();
    if string(setup, "phase") == "error" && string(failed, "id") == "runtime" {
        problem = format!("{} {}", tr(string(setup, "message")), tr(&problem));
    }
    let fixes = failed
        .get("fixes")
        .and_then(Value::as_array)
        .map(|fixes| {
            fixes
                .iter()
                .map(|fix| Fix {
                    label: tr(string(fix, "label")),
                    requests: fix_requests(fix),
                    // A fix with a panel ("provider") also opens the Maprisma Video Translator window.
                    panel: fix
                        .get("panel")
                        .is_some_and(|p| !p.is_null() && p != &Value::Bool(false)),
                })
                .collect()
        })
        .unwrap_or_default();
    Some((tr(&problem), fixes))
}

pub async fn run_captions() {
    loop {
        let child = tokio::process::Command::new(sibling("maprisma-video-translator-captions"))
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::inherit())
            .kill_on_drop(true)
            .spawn();
        if let Ok(mut child) = child {
            let _ = child.wait().await;
        }
        tokio::time::sleep(RESTART_DELAY).await;
    }
}

/// A check may carry a raw model identifier rather than a human-readable message.
pub fn check_detail(check: &Value, state: &Value) -> String {
    let detail = string(check, "detail");
    if ["model", "speech_model", "target"].iter().any(|key| setting(state, key).and_then(Value::as_str) == Some(detail)) {
        detail.into()
    } else {
        tr(detail)
    }
}

/// True when `state` has loaded settings and every reported setup step passed.
pub fn is_ready(state: &Value) -> bool {
    if state.get("settings").is_none() {
        return false;
    }
    let Some(steps) = state.get("steps").and_then(Value::as_array) else {
        return false;
    };
    !steps.is_empty() && steps.iter().all(|step| flag(step, "ok"))
}

/// True when `state["destination"]` carries a usable destination (no problem, non-empty
/// address/host, loopback or encrypted HTTPS) so its destination note can be shown before sending.
pub fn destination_ready(state: &Value) -> bool {
    let Some(destination) = state.get("destination").filter(|d| d.is_object()) else {
        return false;
    };
    if !string(destination, "problem").is_empty() {
        return false;
    }
    let address = Some(string(destination, "address"))
        .filter(|a| !a.is_empty())
        .unwrap_or_else(|| string(destination, "host"));
    !address.is_empty() && (flag(destination, "loopback") || flag(destination, "encrypted"))
}

/// Where recognised text goes, from `state["destination"]` (`core.endpoint_destination`):
/// names the configured provider and `host:port` (over HTTPS for any remote server), plus the
/// always-visible forwarding warning; returns the translated problem when nothing may be sent
/// there, or empty when the state has no destination.
pub fn destination_note(state: &Value) -> String {
    let Some(destination) = state.get("destination").filter(|d| d.is_object()) else {
        return String::new();
    };
    let problem = string(destination, "problem");
    if !problem.is_empty() {
        return tr(problem);
    }
    let host = string(destination, "host");
    let address = Some(string(destination, "address"))
        .filter(|a| !a.is_empty())
        .unwrap_or(host);
    if address.is_empty() {
        return String::new();
    }
    let provider = Some(string(destination, "provider"))
        .filter(|p| !p.is_empty())
        .or_else(|| {
            setting(state, "provider")
                .and_then(Value::as_str)
                .filter(|p| !p.is_empty())
        })
        .unwrap_or("");
    let where_text = if flag(destination, "loopback") {
        if provider.is_empty() {
            trf("Recognised text goes to {0}.", &[address])
        } else {
            trf("Recognised text goes to {0} at {1}.", &[provider, address])
        }
    } else if flag(destination, "encrypted") {
        if provider.is_empty() {
            trf("Recognised text is sent to {0} (encrypted, HTTPS).", &[address])
        } else {
            trf(
                "Recognised text is sent to {0} at {1} (encrypted, HTTPS).",
                &[provider, address],
            )
        }
    } else {
        return String::new();
    };
    format!(
        "{where_text} {}",
        tr("The server there may pass it on to other services (for example a cloud model); Maprisma Video Translator cannot check this.")
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{MetadataExt, PermissionsExt};

    // A fresh folder of this test under the system temp folder (root's, sticky), mode 0700.
    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("vt-control-test-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir(&dir).unwrap();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700)).unwrap();
        dir
    }

    #[test]
    fn atomic_writes_use_fresh_names_and_replace_the_file() {
        let folder = std::env::temp_dir().join(format!("vt-atomic-{}", std::process::id()));
        std::fs::create_dir_all(&folder).unwrap();
        let path = folder.join("interface.json");
        // A fixed name someone else left (or links) is neither used nor followed.
        std::fs::write(folder.join("interface.json.tmp"), "other").unwrap();
        write_atomically(&path, b"{\"a\":1}").unwrap();
        write_atomically(&path, b"{\"a\":2}").unwrap();
        assert_eq!(std::fs::read_to_string(&path).unwrap(), "{\"a\":2}");
        assert_eq!(std::fs::read_to_string(folder.join("interface.json.tmp")).unwrap(), "other");
        let names: Vec<_> = std::fs::read_dir(&folder).unwrap().filter_map(|e| e.ok()).map(|e| e.file_name()).collect();
        assert_eq!(names.len(), 2, "no temporary file left: {names:?}");
        std::fs::remove_dir_all(&folder).unwrap();
    }

    #[test]
    fn notices_are_plain_and_bounded() {
        assert_eq!(plain_notice("<b>Port</b> 8080 & co\n-x"), "bPort/b 8080  co-x");
        assert_eq!(plain_notice(&"a".repeat(1000)).chars().count(), 300);
    }

    #[test]
    fn private_xdg_runtime_dir_is_used() {
        let base = scratch("private");
        let runtime = base.join("run");
        std::fs::create_dir(&runtime).unwrap();
        std::fs::set_permissions(&runtime, std::fs::Permissions::from_mode(0o700)).unwrap();
        let spelled = format!("{}/./x/../run/", base.display());
        let got = runtime_dir_in(Some(std::ffi::OsStr::new(&spelled)), &base).unwrap();
        assert_eq!(got, runtime);
        assert!(!base.join(format!("video-trans-{}", uid())).exists());
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn open_link_or_relative_runtime_falls_back_to_a_private_folder() {
        let base = scratch("fallback");
        let open = base.join("open");
        std::fs::create_dir(&open).unwrap();
        std::fs::set_permissions(&open, std::fs::Permissions::from_mode(0o777)).unwrap();
        let private = base.join("private");
        std::fs::create_dir(&private).unwrap();
        std::fs::set_permissions(&private, std::fs::Permissions::from_mode(0o700)).unwrap();
        let link = base.join("link");
        std::os::unix::fs::symlink(&private, &link).unwrap();
        let fallback = base.join(format!("video-trans-{}", uid()));
        for runtime in [Some(open.as_os_str()), Some(link.as_os_str()), Some(std::ffi::OsStr::new("run/user")),
                        Some(std::ffi::OsStr::new("")), None] {
            assert_eq!(runtime_dir_in(runtime, &base).unwrap(), fallback, "{runtime:?}");
        }
        let info = std::fs::symlink_metadata(&fallback).unwrap();
        assert!(info.is_dir());
        assert_eq!(info.mode() & 0o777, 0o700);
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn an_open_or_linked_fallback_is_refused() {
        let base = scratch("refused");
        let fallback = base.join(format!("video-trans-{}", uid()));
        std::fs::create_dir(&fallback).unwrap();
        std::fs::set_permissions(&fallback, std::fs::Permissions::from_mode(0o755)).unwrap();
        assert!(runtime_dir_in(None, &base).unwrap_err().contains("not a private folder"));
        std::fs::remove_dir(&fallback).unwrap();
        let target = base.join("elsewhere");
        std::fs::create_dir(&target).unwrap();
        std::fs::set_permissions(&target, std::fs::Permissions::from_mode(0o700)).unwrap();
        std::os::unix::fs::symlink(&target, &fallback).unwrap();
        assert!(runtime_dir_in(None, &base).is_err());
        std::fs::remove_dir_all(base).unwrap();
    }

    #[test]
    fn socket_path_lives_in_the_runtime_dir() {
        if let (Some(path), Ok(dir)) = (socket_path(), runtime_dir()) {
            assert_eq!(path, dir.join(format!("video-trans-{}.sock", uid())));
        }
    }

    #[test]
    fn destination_note_names_provider_address_and_forwarding_warning() {
        let loopback = json!({
            "settings": {"provider": "Ollama"},
            "destination": {
                "provider": "Ollama",
                "host": "127.0.0.1",
                "address": "127.0.0.1:11434",
                "loopback": true,
                "encrypted": false,
                "problem": ""
            }
        });
        assert!(destination_ready(&loopback));
        let note = destination_note(&loopback);
        assert!(note.contains("Ollama") && note.contains("127.0.0.1:11434"), "{note}");
        assert!(note.contains("Maprisma Video Translator"), "{note}");

        // Falls back to settings.provider when destination omits provider.
        let encrypted = json!({
            "settings": {"provider": "Online"},
            "destination": {
                "host": "api.openai.com",
                "address": "api.openai.com:443",
                "loopback": false,
                "encrypted": true,
                "problem": ""
            }
        });
        assert!(destination_ready(&encrypted));
        let note = destination_note(&encrypted);
        assert!(note.contains("Online") && note.contains("api.openai.com:443") && note.contains("HTTPS"), "{note}");

        // Problem is returned directly and destination_ready is false.
        let refused = json!({
            "destination": {
                "provider": "Ollama",
                "host": "192.168.1.5",
                "address": "192.168.1.5:11434",
                "loopback": false,
                "encrypted": false,
                "problem": "The server address is not a valid URL."
            }
        });
        assert!(!destination_ready(&refused));
        assert!(!destination_note(&refused).is_empty());

        // Missing or empty destination produces empty note and is not ready.
        assert!(!destination_ready(&Value::Null));
        assert_eq!(destination_note(&Value::Null), "");
        let empty_addr = json!({"destination": {"provider": "llama.cpp", "host": "", "address": "", "loopback": true, "encrypted": false, "problem": ""}});
        assert!(!destination_ready(&empty_addr));
        assert_eq!(destination_note(&empty_addr), "");
    }
}
