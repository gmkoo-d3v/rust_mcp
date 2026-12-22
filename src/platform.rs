use crate::config::{ErrorCode, McpError, DEFAULT_BLENDER_EXECUTABLE};
use std::path::{Path, PathBuf};
use std::process::{Child, Command};

pub const BLENDER_VERSION_DIR: &str = "5.2";
pub const DEFAULT_MACOS_BLENDER_EXECUTABLE: &str =
    "/Applications/Blender.app/Contents/MacOS/Blender";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum HostOs {
    Windows,
    MacOs,
    Linux,
}

impl HostOs {
    pub fn current() -> Self {
        if cfg!(target_os = "windows") {
            Self::Windows
        } else if cfg!(target_os = "macos") {
            Self::MacOs
        } else {
            Self::Linux
        }
    }
}

fn non_empty(value: Option<String>) -> Option<String> {
    value.and_then(|s| {
        let trimmed = s.trim();
        if trimmed.is_empty() {
            None
        } else {
            Some(trimmed.to_string())
        }
    })
}

fn find_in_path<F>(
    path_env: Option<&str>,
    separator: char,
    file_name: &str,
    exists: &F,
) -> Option<PathBuf>
where
    F: Fn(&Path) -> bool,
{
    path_env
        .unwrap_or("")
        .split(separator)
        .map(|s| s.trim().trim_matches('"'))
        .filter(|s| !s.is_empty())
        .map(|dir| Path::new(dir).join(file_name))
        .find(|candidate| exists(candidate))
}

fn default_blender_executable_for_home<F>(
    os: HostOs,
    path_env: Option<&str>,
    home: Option<&Path>,
    exists: F,
) -> PathBuf
where
    F: Fn(&Path) -> bool,
{
    match os {
        HostOs::Windows => {
            let default = PathBuf::from(DEFAULT_BLENDER_EXECUTABLE);
            if exists(&default) {
                return default;
            }
            find_in_path(path_env, ';', "blender.exe", &exists).unwrap_or(default)
        }
        HostOs::MacOs => {
            let default = PathBuf::from(DEFAULT_MACOS_BLENDER_EXECUTABLE);
            if exists(&default) {
                return default;
            }
            if let Some(home) = home {
                let user_app = home
                    .join("Applications")
                    .join("Blender.app")
                    .join("Contents")
                    .join("MacOS")
                    .join("Blender");
                if exists(&user_app) {
                    return user_app;
                }
            }
            find_in_path(path_env, ':', "blender", &exists).unwrap_or(default)
        }
        HostOs::Linux => {
            if let Some(found) = find_in_path(path_env, ':', "blender", &exists) {
                return found;
            }
            for fixed in ["/usr/bin/blender", "/usr/local/bin/blender", "/snap/bin/blender"] {
                let candidate = PathBuf::from(fixed);
                if exists(&candidate) {
                    return candidate;
                }
            }
            PathBuf::from("blender")
        }
    }
}

pub fn default_blender_executable_for<F, L>(
    os: HostOs,
    path_env: Option<&str>,
    lookup: L,
    exists: F,
) -> PathBuf
where
    F: Fn(&Path) -> bool,
    L: Fn(&str) -> Option<String>,
{
    let home = non_empty(lookup("HOME")).map(PathBuf::from);
    default_blender_executable_for_home(os, path_env, home.as_deref(), exists)
}

pub fn default_instance_file_for<F>(os: HostOs, lookup: F, temp_dir: &Path) -> PathBuf
where
    F: Fn(&str) -> Option<String>,
{
    let base = match os {
        HostOs::Windows => non_empty(lookup("LOCALAPPDATA")).map(PathBuf::from),
        HostOs::MacOs => non_empty(lookup("HOME"))
            .map(|home| PathBuf::from(home).join("Library").join("Caches")),
        HostOs::Linux => non_empty(lookup("XDG_STATE_HOME"))
            .map(PathBuf::from)
            .or_else(|| {
                non_empty(lookup("HOME"))
                    .map(|home| PathBuf::from(home).join(".local").join("state"))
            })
            .or_else(|| non_empty(lookup("XDG_RUNTIME_DIR")).map(PathBuf::from)),
    }
    .unwrap_or_else(|| temp_dir.to_path_buf());
    base.join("rust-blender-mcp").join("instance.json")
}

pub fn default_addon_target_for<F>(os: HostOs, lookup: F) -> Result<PathBuf, McpError>
where
    F: Fn(&str) -> Option<String>,
{
    if let Some(user_scripts) = non_empty(lookup("BLENDER_USER_SCRIPTS")) {
        return Ok(PathBuf::from(user_scripts)
            .join("addons")
            .join("blender_mcp_bridge")
            .join("__init__.py"));
    }
    let base = match os {
        HostOs::Windows => non_empty(lookup("APPDATA"))
            .map(PathBuf::from)
            .ok_or_else(|| McpError::new(ErrorCode::IoError, "APPDATA env var is missing"))?,
        HostOs::MacOs => non_empty(lookup("HOME"))
            .map(PathBuf::from)
            .ok_or_else(|| McpError::new(ErrorCode::IoError, "HOME env var is missing"))?,
        HostOs::Linux => non_empty(lookup("XDG_CONFIG_HOME"))
            .map(PathBuf::from)
            .or_else(|| {
                non_empty(lookup("HOME"))
                    .map(|home| PathBuf::from(home).join(".config"))
            })
            .ok_or_else(|| {
                McpError::new(
                    ErrorCode::IoError,
                    "HOME or XDG_CONFIG_HOME env var is missing",
                )
            })?,
    };
    Ok(resolve_addon_target_for(os, &base))
}

pub fn resolve_addon_target_for(os: HostOs, base: &Path) -> PathBuf {
    let blender_root = match os {
        HostOs::Windows => base.join("Blender Foundation").join("Blender"),
        HostOs::MacOs => base
            .join("Library")
            .join("Application Support")
            .join("Blender"),
        HostOs::Linux => base.join("blender"),
    };
    blender_root
        .join(BLENDER_VERSION_DIR)
        .join("scripts")
        .join("addons")
        .join("blender_mcp_bridge")
        .join("__init__.py")
}

pub fn split_roots_env(os: HostOs, raw: &str) -> Vec<PathBuf> {
    let delimiter = match os {
        HostOs::Windows => ';',
        HostOs::MacOs | HostOs::Linux => ':',
    };
    raw.split(delimiter)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(PathBuf::from)
        .collect()
}

pub fn join_roots_env(os: HostOs, roots: &[PathBuf]) -> String {
    let delimiter = match os {
        HostOs::Windows => ";",
        HostOs::MacOs | HostOs::Linux => ":",
    };
    roots
        .iter()
        .map(|p| p.to_string_lossy().into_owned())
        .collect::<Vec<_>>()
        .join(delimiter)
}

fn is_version_component(component: &str) -> bool {
    let mut parts = component.split('.');
    let Some(major) = parts.next() else {
        return false;
    };
    let Some(minor) = parts.next() else {
        return false;
    };
    if parts.next().is_some() {
        return false;
    }
    !major.is_empty()
        && !minor.is_empty()
        && major.chars().all(|c| c.is_ascii_digit())
        && minor.chars().all(|c| c.is_ascii_digit())
}

pub fn is_blender_config_dir(lower_comps: &[String]) -> bool {
    let has_after = |start: usize, needle: &str| {
        lower_comps
            .get(start..)
            .is_some_and(|tail| tail.iter().any(|c| c == needle))
    };
    for (i, comp) in lower_comps.iter().enumerate() {
        if comp == "blender foundation" && has_after(i + 1, "config") {
            return true;
        }
        if comp == "application support" || comp == ".config" {
            if let Some(offset) = lower_comps[i + 1..].iter().position(|c| c == "blender") {
                let blender_idx = i + 1 + offset;
                if has_after(blender_idx + 1, "config") {
                    return true;
                }
            }
        }
    }
    lower_comps
        .windows(3)
        .any(|w| w[0] == "blender" && is_version_component(&w[1]) && w[2] == "config")
}

fn has_component_prefix(components: &[&str], prefix: &[&str]) -> bool {
    components.len() >= prefix.len() && &components[..prefix.len()] == prefix
}

pub fn is_system_font_dir(path: &Path) -> bool {
    let normalized = path.to_string_lossy().replace('\\', "/").to_ascii_lowercase();
    let components: Vec<&str> = normalized
        .split('/')
        .filter(|component| !component.is_empty())
        .collect();
    let components = match components.as_slice() {
        ["?", rest @ ..] | [".", rest @ ..] => rest,
        _ => &components[..],
    };
    if has_component_prefix(components, &["system", "library", "fonts"])
        || has_component_prefix(components, &["library", "fonts"])
        || has_component_prefix(components, &["usr", "share", "fonts"])
        || has_component_prefix(components, &["usr", "local", "share", "fonts"])
        || has_component_prefix(components, &["windows", "fonts"])
    {
        return true;
    }
    let is_drive_prefix = components.first().is_some_and(|component| {
        component.len() == 2
            && component.ends_with(':')
            && component.as_bytes()[0].is_ascii_alphabetic()
    });
    is_drive_prefix && has_component_prefix(&components[1..], &["windows", "fonts"])
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SpawnKind {
    Headless,
    DetachedGui,
}

#[cfg(windows)]
const DETACHED_PROCESS: u32 = 0x0000_0008;
#[cfg(windows)]
const CREATE_NEW_PROCESS_GROUP: u32 = 0x0000_0200;
#[cfg(windows)]
const CREATE_BREAKAWAY_FROM_JOB: u32 = 0x0100_0000;
#[cfg(windows)]
const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[cfg(windows)]
pub fn spawn_bridge_command(cmd: &mut Command, kind: SpawnKind) -> std::io::Result<Child> {
    use std::os::windows::process::CommandExt;
    match kind {
        SpawnKind::Headless => {
            cmd.creation_flags(CREATE_NO_WINDOW);
            cmd.spawn()
        }
        SpawnKind::DetachedGui => {
            cmd.creation_flags(
                DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP | CREATE_BREAKAWAY_FROM_JOB,
            );
            match cmd.spawn() {
                Err(e) if e.raw_os_error() == Some(5) => {
                    cmd.creation_flags(DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP);
                    cmd.spawn()
                }
                other => other,
            }
        }
    }
}

#[cfg(unix)]
pub fn spawn_bridge_command(cmd: &mut Command, kind: SpawnKind) -> std::io::Result<Child> {
    use std::os::unix::process::CommandExt;
    match kind {
        SpawnKind::Headless => cmd.spawn(),
        SpawnKind::DetachedGui => {
            cmd.process_group(0);
            cmd.spawn()
        }
    }
}

#[cfg(test)]
pub fn spawn_noop_child() -> Child {
    #[cfg(windows)]
    {
        let mut cmd = Command::new("cmd");
        cmd.args(["/C", "exit", "0"])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        spawn_bridge_command(&mut cmd, SpawnKind::Headless).expect("spawn noop child")
    }
    #[cfg(unix)]
    {
        let mut cmd = Command::new("sh");
        cmd.args(["-c", "exit 0"])
            .stdin(std::process::Stdio::null())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::null());
        cmd.spawn().expect("spawn noop child")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lower(parts: &[&str]) -> Vec<String> {
        parts.iter().map(|s| s.to_string()).collect()
    }

    #[test]
    fn test_blender_executable_policies_per_os() {
        let default_win = PathBuf::from(DEFAULT_BLENDER_EXECUTABLE);
        let found = default_blender_executable_for_home(
            HostOs::Windows,
            Some(r"C:\Tools;C:\Program Files\Blender"),
            None,
            |p| p == default_win || p == Path::new(r"C:\Program Files\Blender\blender.exe"),
        );
        assert_eq!(found, default_win);

        let from_path_expected = Path::new(r"C:\Blender").join("blender.exe");
        let from_path = default_blender_executable_for_home(
            HostOs::Windows,
            Some(r"C:\Tools;C:\Blender"),
            None,
            |p| p == from_path_expected,
        );
        assert_eq!(from_path, from_path_expected);

        let win_fallback = default_blender_executable_for_home(
            HostOs::Windows,
            Some(r"C:\Tools"),
            None,
            |_| false,
        );
        assert_eq!(win_fallback, default_win);

        let mac_default = PathBuf::from(DEFAULT_MACOS_BLENDER_EXECUTABLE);
        let mac = default_blender_executable_for_home(HostOs::MacOs, None, None, |p| {
            p == mac_default
        });
        assert_eq!(mac, mac_default);

        let user_app = Path::new("/Users/alice/Applications/Blender.app/Contents/MacOS/Blender");
        let mac_user = default_blender_executable_for_home(
            HostOs::MacOs,
            None,
            Some(Path::new("/Users/alice")),
            |p| p == user_app,
        );
        assert_eq!(mac_user, user_app);

        let mac_path = default_blender_executable_for_home(
            HostOs::MacOs,
            Some("/opt/homebrew/bin:/usr/local/bin"),
            Some(Path::new("/Users/alice")),
            |p| p == Path::new("/opt/homebrew/bin/blender"),
        );
        assert_eq!(mac_path, PathBuf::from("/opt/homebrew/bin/blender"));

        let mac_fallback =
            default_blender_executable_for_home(HostOs::MacOs, Some("/none"), None, |_| false);
        assert_eq!(mac_fallback, mac_default);

        let linux_path = default_blender_executable_for_home(
            HostOs::Linux,
            Some("/home/alice/bin:/usr/bin"),
            None,
            |p| p == Path::new("/home/alice/bin/blender"),
        );
        assert_eq!(linux_path, PathBuf::from("/home/alice/bin/blender"));

        let linux_fixed = default_blender_executable_for_home(
            HostOs::Linux,
            Some("/none"),
            None,
            |p| p == Path::new("/snap/bin/blender"),
        );
        assert_eq!(linux_fixed, PathBuf::from("/snap/bin/blender"));

        let linux_fallback =
            default_blender_executable_for_home(HostOs::Linux, Some("/none"), None, |_| false);
        assert_eq!(linux_fallback, PathBuf::from("blender"));
    }

    #[test]
    fn test_instance_file_paths_per_os() {
        let temp = Path::new("/tmp/fallback");
        let env_map = |pairs: &[(&str, &str)]| -> std::collections::HashMap<String, String> {
            pairs
                .iter()
                .map(|(k, v)| (k.to_string(), v.to_string()))
                .collect()
        };
        let instance_file = |os: HostOs, map: &std::collections::HashMap<String, String>| {
            default_instance_file_for(os, |key| map.get(key).cloned(), temp)
        };

        let win = instance_file(
            HostOs::Windows,
            &env_map(&[("LOCALAPPDATA", r"C:\Users\alice\AppData\Local")]),
        );
        assert_eq!(
            win,
            PathBuf::from(r"C:\Users\alice\AppData\Local")
                .join("rust-blender-mcp")
                .join("instance.json")
        );
        assert_eq!(
            instance_file(HostOs::Windows, &env_map(&[])),
            temp.join("rust-blender-mcp").join("instance.json")
        );

        let mac = instance_file(HostOs::MacOs, &env_map(&[("HOME", "/Users/alice")]));
        assert_eq!(
            mac,
            PathBuf::from("/Users/alice/Library/Caches")
                .join("rust-blender-mcp")
                .join("instance.json")
        );
        assert_eq!(
            instance_file(HostOs::MacOs, &env_map(&[])),
            temp.join("rust-blender-mcp").join("instance.json")
        );

        let linux_state = instance_file(
            HostOs::Linux,
            &env_map(&[("XDG_STATE_HOME", "/state"), ("HOME", "/home/alice")]),
        );
        assert_eq!(
            linux_state,
            PathBuf::from("/state/rust-blender-mcp/instance.json")
        );
        let linux_home = instance_file(HostOs::Linux, &env_map(&[("HOME", "/home/alice")]));
        assert_eq!(
            linux_home,
            PathBuf::from("/home/alice/.local/state/rust-blender-mcp/instance.json")
        );
        let linux_runtime = instance_file(
            HostOs::Linux,
            &env_map(&[("XDG_RUNTIME_DIR", "/run/user/1000")]),
        );
        assert_eq!(
            linux_runtime,
            PathBuf::from("/run/user/1000/rust-blender-mcp/instance.json")
        );
        assert_eq!(
            instance_file(HostOs::Linux, &env_map(&[])),
            temp.join("rust-blender-mcp").join("instance.json")
        );
    }

    #[test]
    fn test_addon_target_paths_per_os() {
        let lookup = |key: &str| match key {
            "APPDATA" => Some(r"C:\Users\alice\AppData\Roaming".to_string()),
            "HOME" => Some("/Users/alice".to_string()),
            "XDG_CONFIG_HOME" => Some("/home/alice/.config".to_string()),
            _ => None,
        };
        let win = default_addon_target_for(HostOs::Windows, lookup).unwrap();
        assert_eq!(
            win,
            resolve_addon_target_for(HostOs::Windows, Path::new(r"C:\Users\alice\AppData\Roaming"))
        );
        assert!(win.ends_with(
            Path::new("Blender Foundation")
                .join("Blender")
                .join("5.2")
                .join("scripts")
                .join("addons")
                .join("blender_mcp_bridge")
                .join("__init__.py")
        ));

        let mac = default_addon_target_for(HostOs::MacOs, lookup).unwrap();
        assert_eq!(
            mac,
            PathBuf::from("/Users/alice/Library/Application Support/Blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py")
        );

        let linux = default_addon_target_for(HostOs::Linux, lookup).unwrap();
        assert_eq!(
            linux,
            PathBuf::from("/home/alice/.config/blender/5.2/scripts/addons/blender_mcp_bridge/__init__.py")
        );

        let user_scripts = default_addon_target_for(HostOs::Linux, |key| {
            (key == "BLENDER_USER_SCRIPTS").then(|| "/custom/scripts".to_string())
        })
        .unwrap();
        assert_eq!(
            user_scripts,
            PathBuf::from("/custom/scripts/addons/blender_mcp_bridge/__init__.py")
        );

        assert_eq!(
            default_addon_target_for(HostOs::Windows, |_| None)
                .unwrap_err()
                .code,
            ErrorCode::IoError
        );
        assert_eq!(
            default_addon_target_for(HostOs::Linux, |_| None)
                .unwrap_err()
                .code,
            ErrorCode::IoError
        );
    }

    #[test]
    fn test_split_and_join_roots_env_platform_delimiters() {
        let win = split_roots_env(HostOs::Windows, r"C:\work;C:\out; ");
        assert_eq!(
            win,
            vec![PathBuf::from(r"C:\work"), PathBuf::from(r"C:\out")]
        );
        assert_eq!(join_roots_env(HostOs::Windows, &win), r"C:\work;C:\out");

        let posix = split_roots_env(HostOs::Linux, "/work:/out;/legacy");
        assert_eq!(
            posix,
            vec![PathBuf::from("/work"), PathBuf::from("/out;/legacy")]
        );
        assert_eq!(
            join_roots_env(HostOs::Linux, &posix),
            "/work:/out;/legacy"
        );
        assert_eq!(
            split_roots_env(HostOs::MacOs, "/Users/alice:/opt/blender"),
            vec![
                PathBuf::from("/Users/alice"),
                PathBuf::from("/opt/blender")
            ]
        );
        assert_eq!(
            split_roots_env(HostOs::MacOs, "/Users/alice/My;Projects:/opt/blender"),
            vec![
                PathBuf::from("/Users/alice/My;Projects"),
                PathBuf::from("/opt/blender")
            ]
        );
    }

    #[test]
    fn test_blender_config_dir_blocks_all_platforms() {
        assert!(is_blender_config_dir(&lower(&[
            "users",
            "alice",
            "appdata",
            "roaming",
            "blender foundation",
            "blender",
            "5.2",
            "config",
        ])));
        assert!(is_blender_config_dir(&lower(&[
            "users",
            "alice",
            "library",
            "application support",
            "blender",
            "5.2",
            "config",
        ])));
        assert!(is_blender_config_dir(&lower(&[
            "home",
            "alice",
            ".config",
            "blender",
            "5.2",
            "config",
        ])));
        assert!(is_blender_config_dir(&lower(&[
            "home",
            "alice",
            "blender",
            "5.2",
            "config",
        ])));
        assert!(is_blender_config_dir(&lower(&[
            "library",
            "application support",
            "blender",
            "config",
        ])));
        assert!(is_blender_config_dir(&lower(&[
            ".config",
            "blender",
            "custom",
            "config",
        ])));
        assert!(!is_blender_config_dir(&lower(&[
            "users",
            "alice",
            "config",
            "blender foundation",
            "project",
        ])));
        assert!(!is_blender_config_dir(&lower(&[
            "home",
            "alice",
            "config",
            "blender",
            "5.2",
            "project",
        ])));
        assert!(!is_blender_config_dir(&lower(&[
            "home",
            "alice",
            "blender",
            "5.2",
            "scripts",
        ])));
    }

    #[test]
    fn test_system_font_dirs_are_recognized() {
        for font_dir in [
            r"C:\Windows\Fonts",
            r"C:\Windows\Fonts\malgun.ttf",
            r"\\?\C:\Windows\Fonts",
            "/System/Library/Fonts",
            "/System/Library/Fonts/Supplemental",
            "/Library/Fonts",
            "/usr/share/fonts/truetype/dejavu",
            "/usr/local/share/fonts/noto",
        ] {
            assert!(is_system_font_dir(Path::new(font_dir)), "{font_dir}");
        }
        for dir in [
            "/tmp/renders",
            "/home/alice/fonts",
            r"C:\Users\alice\Fonts",
            "/usr/share/fonts_project",
            r"C:\Windows\Fonts_Backup",
            "/Library/FontsBackup",
            "/System/Library/FontsOld",
        ] {
            assert!(!is_system_font_dir(Path::new(dir)), "{dir}");
        }
    }

    #[test]
    fn test_system_font_dirs_accept_win32_device_prefixes() {
        for font_dir in [
            r"\\.\C:\Windows\Fonts",
            "//./C:/Windows/Fonts",
            r"\\?\C:\Windows\Fonts",
            "//?/C:/Windows/Fonts",
        ] {
            assert!(is_system_font_dir(Path::new(font_dir)), "{font_dir}");
        }
    }

    #[test]
    fn test_non_empty_trims_whitespace() {
        assert_eq!(non_empty(Some("  /x  ".to_string())), Some("/x".to_string()));
        assert_eq!(non_empty(Some("   ".to_string())), None);
        assert_eq!(non_empty(None), None);
    }

    #[test]
    fn test_default_blender_executable_for_uses_lookup_home() {
        let user_app = Path::new("/Users/alice/Applications/Blender.app/Contents/MacOS/Blender");
        let found = default_blender_executable_for(
            HostOs::MacOs,
            None,
            |key| (key == "HOME").then(|| "  /Users/alice  ".to_string()),
            |p| p == user_app,
        );
        assert_eq!(found, user_app);
        let fallback = default_blender_executable_for(
            HostOs::MacOs,
            None,
            |_| None,
            |p| p == user_app,
        );
        assert_eq!(fallback, PathBuf::from(DEFAULT_MACOS_BLENDER_EXECUTABLE));
    }

    #[test]
    fn test_spawn_noop_child_exits_cleanly() {
        let mut child = spawn_noop_child();
        let status = child.wait().expect("wait noop child");
        assert!(status.success());
    }
}
