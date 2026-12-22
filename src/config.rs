use crate::platform::{self, HostOs};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::path::{Component, Path, PathBuf};

pub const DEFAULT_BLENDER_EXECUTABLE: &str =
    r"C:\Program Files\Blender Foundation\Blender 5.2\blender.exe";
pub const DEFAULT_BLENDER_HOST: &str = "127.0.0.1";
pub const DEFAULT_BLENDER_PORT: u16 = 19876;
const DEFAULT_STARTUP_TIMEOUT_MS: u64 = 45_000;
const MIN_STARTUP_TIMEOUT_MS: u64 = 5_000;
const MAX_STARTUP_TIMEOUT_MS: u64 = 300_000;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum AutoLaunchMode {
    Gui,
    Headless,
    None,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PathAccess {
    Read,
    Write,
    InstallAddon,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorCode {
    InvalidParams,
    Unauthorized,
    NotFound,
    AlreadyExists,
    Conflict,
    Unsupported,
    ContextError,
    IoError,
    Timeout,
    BusyDesync,
    BusyJob,
    ExecutionError,
    InternalError,
}

impl ErrorCode {
    pub fn as_str(&self) -> &'static str {
        match self {
            Self::InvalidParams => "INVALID_PARAMS",
            Self::Unauthorized => "UNAUTHORIZED",
            Self::NotFound => "NOT_FOUND",
            Self::AlreadyExists => "ALREADY_EXISTS",
            Self::Conflict => "CONFLICT",
            Self::Unsupported => "UNSUPPORTED",
            Self::ContextError => "CONTEXT_ERROR",
            Self::IoError => "IO_ERROR",
            Self::Timeout => "TIMEOUT",
            Self::BusyDesync => "BUSY_DESYNC",
            Self::BusyJob => "BUSY_JOB",
            Self::ExecutionError => "EXECUTION_ERROR",
            Self::InternalError => "INTERNAL_ERROR",
        }
    }

    pub fn from_code(s: &str) -> Self {
        match s {
            "INVALID_PARAMS" => Self::InvalidParams,
            "UNAUTHORIZED" => Self::Unauthorized,
            "NOT_FOUND" => Self::NotFound,
            "ALREADY_EXISTS" => Self::AlreadyExists,
            "CONFLICT" => Self::Conflict,
            "UNSUPPORTED" => Self::Unsupported,
            "CONTEXT_ERROR" => Self::ContextError,
            "IO_ERROR" => Self::IoError,
            "TIMEOUT" => Self::Timeout,
            "BUSY_DESYNC" => Self::BusyDesync,
            "BUSY_JOB" => Self::BusyJob,
            "EXECUTION_ERROR" => Self::ExecutionError,
            _ => Self::InternalError,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct McpError {
    pub code: ErrorCode,
    pub message: String,
    pub details: Option<Value>,
}

impl McpError {
    pub fn new(code: ErrorCode, message: impl Into<String>) -> Self {
        Self {
            code,
            message: message.into(),
            details: None,
        }
    }

    pub fn with_details(code: ErrorCode, message: impl Into<String>, details: Value) -> Self {
        Self {
            code,
            message: message.into(),
            details: Some(details),
        }
    }
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
pub struct InstanceInfo {
    pub port: u16,
    pub token: String,
    pub pid: u32,
    pub started: u64,
}

impl InstanceInfo {
    pub fn from_json_str(s: &str) -> Result<Self, McpError> {
        serde_json::from_str::<Self>(s).map_err(|e| {
            McpError::new(
                ErrorCode::IoError,
                format!("Failed to parse instance.json: {}", e),
            )
        })
    }

    pub fn read_from_path(path: &Path) -> Result<Self, McpError> {
        let content = std::fs::read_to_string(path).map_err(|e| {
            McpError::new(
                ErrorCode::NotFound,
                format!("Failed to read {}: {}", path.display(), e),
            )
        })?;
        Self::from_json_str(&content)
    }
}

#[derive(Debug, Clone)]
pub struct Config {
    pub blender_executable: PathBuf,
    pub blender_launcher: Option<PathBuf>,
    pub host: String,
    pub port: u16,
    pub bridge_script: PathBuf,
    pub auto_launch: AutoLaunchMode,
    pub factory_startup: bool,
    pub token_override: Option<String>,
    pub instance_file: PathBuf,
    pub allowed_roots: Vec<PathBuf>,
    pub allow_exec_bpy: bool,
    pub default_render_dir: PathBuf,
    pub startup_timeout_ms: u64,
}

impl Config {
    pub fn from_env() -> Self {
        Self::from_lookup(|k| std::env::var(k).ok())
    }

    pub fn from_lookup<F>(lookup: F) -> Self
    where
        F: Fn(&str) -> Option<String>,
    {
        let env_value = |key: &str| {
            lookup(key).and_then(|s| {
                let trimmed = s.trim();
                if trimmed.is_empty() {
                    None
                } else {
                    Some(trimmed.to_string())
                }
            })
        };

        let blender_executable = env_value("BLENDER_EXECUTABLE")
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                let path_env = lookup("PATH");
                platform::default_blender_executable_for(
                    HostOs::current(),
                    path_env.as_deref(),
                    |k| lookup(k),
                    |p| p.exists(),
                )
            });

        let blender_launcher = env_value("BLENDER_LAUNCHER").map(PathBuf::from);

        let host = env_value("BLENDER_HOST")
            .unwrap_or_else(|| DEFAULT_BLENDER_HOST.to_string());

        let port = env_value("BLENDER_PORT")
            .and_then(|s| s.parse::<u16>().ok())
            .unwrap_or(DEFAULT_BLENDER_PORT);

        let bridge_script = env_value("BLENDER_BRIDGE_SCRIPT")
            .map(PathBuf::from)
            .unwrap_or_else(default_bridge_script_path);

        let auto_launch = match env_value("BLENDER_AUTO_LAUNCH")
            .unwrap_or_else(|| "headless".to_string())
            .to_ascii_lowercase()
            .as_str()
        {
            "gui" => AutoLaunchMode::Gui,
            "none" => AutoLaunchMode::None,
            _ => AutoLaunchMode::Headless,
        };

        let factory_startup = env_value("BLENDER_FACTORY_STARTUP")
            .map(|s| matches!(s.to_ascii_lowercase().as_str(), "1" | "true" | "yes"))
            .unwrap_or(false);

        let token_override = env_value("BLENDER_MCP_TOKEN");

        let instance_file = env_value("BLENDER_MCP_INSTANCE_FILE")
            .map(PathBuf::from)
            .unwrap_or_else(|| {
                platform::default_instance_file_for(
                    HostOs::current(),
                    |k| lookup(k),
                    &std::env::temp_dir(),
                )
            });

        let default_render_dir = std::env::temp_dir().join("blender_mcp_renders");

        let allowed_roots = match env_value("BLENDER_MCP_ROOTS") {
            Some(raw) => platform::split_roots_env(HostOs::current(), &raw),
            None => {
                let mut roots = Vec::new();
                if let Ok(cwd) = std::env::current_dir() {
                    roots.push(cwd);
                }
                roots.push(default_render_dir.clone());
                roots
            }
        };

        let allow_exec_bpy = env_value("BLENDER_ALLOW_EXEC_BPY")
            .map(|s| !matches!(s.to_ascii_lowercase().as_str(), "0" | "false" | "no"))
            .unwrap_or(true);

        let startup_timeout_ms = env_value("BLENDER_STARTUP_TIMEOUT_MS")
            .and_then(|s| s.parse::<u64>().ok())
            .unwrap_or(DEFAULT_STARTUP_TIMEOUT_MS)
            .clamp(MIN_STARTUP_TIMEOUT_MS, MAX_STARTUP_TIMEOUT_MS);

        Self {
            blender_executable,
            blender_launcher,
            host,
            port,
            bridge_script,
            auto_launch,
            factory_startup,
            token_override,
            instance_file,
            allowed_roots,
            allow_exec_bpy,
            default_render_dir,
            startup_timeout_ms,
        }
    }

    /// Directory used ONLY when an optional output_dir/output_path is omitted.
    /// Keeps generated defaults confined to BLENDER_MCP_ROOTS when the system temp
    /// render directory is not an allowed root.
    pub fn default_output_root(&self) -> PathBuf {
        if validate_path(&self.default_render_dir, &self.allowed_roots, PathAccess::Write).is_ok() {
            return self.default_render_dir.clone();
        }
        let pick = self
            .allowed_roots
            .iter()
            .find(|root| {
                !platform::is_system_font_dir(root)
                    && validate_path(
                        &root.join("blender_mcp_renders"),
                        &self.allowed_roots,
                        PathAccess::Write,
                    )
                    .is_ok()
                    && std::fs::metadata(root)
                        .map(|m| m.is_dir() && !m.permissions().readonly())
                        .unwrap_or(true)
            })
            .or_else(|| self.allowed_roots.first())
            .cloned();
        match pick {
            Some(root) => root.join("blender_mcp_renders"),
            None => self.default_render_dir.clone(),
        }
    }
}

fn resolve_bridge_script_path(
    exe: Option<&Path>,
    cwd: Option<&Path>,
    manifest_dir: Option<&Path>,
) -> PathBuf {
    if let Some(dir) = exe.and_then(Path::parent) {
        for ancestor in dir.ancestors().take(5) {
            let candidate = ancestor.join("python").join("blender_mcp_bridge.py");
            if candidate.exists() {
                return candidate;
            }
        }
    }
    if let Some(cwd) = cwd {
        for ancestor in cwd.ancestors().take(5) {
            let candidate = ancestor.join("python").join("blender_mcp_bridge.py");
            if candidate.exists() {
                return candidate;
            }
        }
    }
    if let Some(dir) = manifest_dir {
        let candidate = dir.join("python").join("blender_mcp_bridge.py");
        if candidate.exists() {
            return candidate;
        }
    }
    PathBuf::from("python").join("blender_mcp_bridge.py")
}

fn default_bridge_script_path() -> PathBuf {
    let exe = std::env::current_exe().ok();
    let cwd = std::env::current_dir().ok();
    let manifest = option_env!("CARGO_MANIFEST_DIR").map(Path::new);
    resolve_bridge_script_path(exe.as_deref(), cwd.as_deref(), manifest)
}

fn strip_verbatim_prefix(p: PathBuf) -> PathBuf {
    let s = p.to_string_lossy();
    if let Some(rest) = s.strip_prefix(r"\\?\UNC\") {
        PathBuf::from(format!(r"\\{}", rest))
    } else if let Some(rest) = s.strip_prefix(r"\\?\") {
        PathBuf::from(rest)
    } else {
        p
    }
}

pub fn is_loopback_host(host: &str) -> bool {
    let trimmed = host.trim();
    trimmed.eq_ignore_ascii_case("localhost") || trimmed == "127.0.0.1" || trimmed == "::1"
}

pub fn is_windows_reserved_device_name(component: &str) -> bool {
    let trimmed = trim_trailing_dot_space(component);
    let stem = trimmed.split('.').next().unwrap_or("");
    let upper = stem.to_ascii_uppercase();
    if matches!(
        upper.as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
            | "CONIN$"
            | "CONOUT$"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
    ) {
        return true;
    }
    if let Some(rest) = upper.strip_prefix("COM").or_else(|| upper.strip_prefix("LPT")) {
        if matches!(rest, "¹" | "²" | "³") {
            return true;
        }
    }
    false
}

#[cfg(windows)]
fn is_reparse_or_symlink(meta: &std::fs::Metadata) -> bool {
    use std::os::windows::fs::MetadataExt;
    const FILE_ATTRIBUTE_REPARSE_POINT: u32 = 0x0400;
    meta.file_type().is_symlink() || (meta.file_attributes() & FILE_ATTRIBUTE_REPARSE_POINT) != 0
}

#[cfg(not(windows))]
fn is_reparse_or_symlink(meta: &std::fs::Metadata) -> bool {
    meta.file_type().is_symlink()
}

fn normalize_lexical_components(path: &Path) -> Result<PathBuf, McpError> {
    let mut prefix: Option<std::ffi::OsString> = None;
    let mut has_root = false;
    let mut stack: Vec<std::ffi::OsString> = Vec::new();
    for comp in path.components() {
        match comp {
            Component::Prefix(p) => {
                if prefix.is_some() || has_root || !stack.is_empty() {
                    return Err(McpError::new(
                        ErrorCode::InvalidParams,
                        format!("Invalid path prefix position: {}", path.display()),
                    ));
                }
                prefix = Some(p.as_os_str().to_os_string());
            }
            Component::RootDir => {
                if has_root || !stack.is_empty() {
                    return Err(McpError::new(
                        ErrorCode::InvalidParams,
                        format!("Invalid path root position: {}", path.display()),
                    ));
                }
                has_root = true;
            }
            Component::CurDir => {}
            Component::Normal(name) => stack.push(name.to_os_string()),
            Component::ParentDir => {
                let absolute = has_root || prefix.is_some();
                match stack.last() {
                    Some(last) if !absolute && last == ".." => {
                        stack.push(std::ffi::OsString::from(".."))
                    }
                    Some(_) => {
                        stack.pop();
                    }
                    None if !absolute => stack.push(std::ffi::OsString::from("..")),
                    None => {}
                }
            }
        }
    }
    let mut out = PathBuf::new();
    if let Some(prefix) = prefix {
        out.push(prefix);
    }
    if has_root {
        out.push(std::path::MAIN_SEPARATOR.to_string());
    }
    for part in stack {
        out.push(part);
    }
    Ok(out)
}

fn canonicalize_preserving_nonexistent(path: &Path) -> Result<PathBuf, McpError> {
    let absolute = if path.is_relative() {
        std::env::current_dir()
            .map_err(|e| {
                McpError::new(
                    ErrorCode::IoError,
                    format!("Cannot resolve relative path '{}': {}", path.display(), e),
                )
            })?
            .join(path)
    } else {
        path.to_path_buf()
    };
    canonicalize_preserving_nonexistent_depth(&absolute, 0)
}

fn resolve_relative_symlink_redirect(
    parent: &Path,
    target: &Path,
    depth: usize,
) -> Result<PathBuf, McpError> {
    let base = if parent.as_os_str().is_empty() {
        PathBuf::new()
    } else {
        canonicalize_preserving_nonexistent_depth(parent, depth + 1)?
    };
    Ok(base.join(target))
}

fn canonicalize_preserving_nonexistent_depth(path: &Path, depth: usize) -> Result<PathBuf, McpError> {
    const MAX_LINK_DEPTH: usize = 16;
    if depth > MAX_LINK_DEPTH {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            format!("Symlink/junction depth exceeded limit for {}", path.display()),
        ));
    }
    if path.exists() {
        return std::fs::canonicalize(path)
            .map(strip_verbatim_prefix)
            .map_err(|e| {
                McpError::new(
                    ErrorCode::IoError,
                    format!("Path canonicalize error: {}", e),
                )
            });
    }

    let mut cur = path;
    let mut tail: Vec<std::ffi::OsString> = Vec::new();
    while !cur.exists() {
        if let Ok(meta) = std::fs::symlink_metadata(cur) {
            if is_reparse_or_symlink(&meta) {
                let raw_target = std::fs::read_link(cur).map_err(|e| {
                    McpError::new(
                        ErrorCode::Unauthorized,
                        format!(
                            "Refusing unreadable reparse point/symlink '{}': {}",
                            cur.display(),
                            e
                        ),
                    )
                })?;
                let target = strip_verbatim_prefix(raw_target);
                let mut redirected = if target.is_absolute() {
                    target
                } else {
                    resolve_relative_symlink_redirect(
                        cur.parent().unwrap_or_else(|| Path::new("")),
                        &target,
                        depth,
                    )?
                };
                for seg in tail.into_iter().rev() {
                    redirected.push(seg);
                }
                let redirected = normalize_lexical_components(&redirected)?;
                return canonicalize_preserving_nonexistent_depth(&redirected, depth + 1);
            }
        }
        if let Some(name) = cur.file_name() {
            tail.push(name.to_os_string());
        } else {
            break;
        }
        match cur.parent() {
            Some(parent) if !parent.as_os_str().is_empty() => cur = parent,
            _ => break,
        }
    }

    let mut base = if cur.exists() {
        std::fs::canonicalize(cur)
            .map(strip_verbatim_prefix)
            .map_err(|e| {
                McpError::new(
                    ErrorCode::IoError,
                    format!("Path canonicalize error: {}", e),
                )
            })?
    } else {
        cur.to_path_buf()
    };

    for seg in tail.into_iter().rev() {
        base.push(seg);
    }
    normalize_lexical_components(&base)
}

fn trim_trailing_dot_space(s: &str) -> &str {
    s.trim_end_matches(['.', ' '])
}

fn path_components(path: &Path, lowercase: bool) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut base_len = 0usize;
    for c in path.components() {
        match c {
            Component::Prefix(p) => {
                let raw = p.as_os_str().to_string_lossy();
                out.push(if lowercase {
                    raw.to_ascii_lowercase()
                } else {
                    raw.into_owned()
                });
                base_len = out.len();
            }
            Component::RootDir => {
                out.push("/".to_string());
                base_len = out.len();
            }
            Component::CurDir => {}
            Component::ParentDir => {
                if out.len() > base_len {
                    out.pop();
                }
            }
            Component::Normal(s) => {
                let raw = s.to_string_lossy();
                out.push(if lowercase {
                    trim_trailing_dot_space(&raw).to_ascii_lowercase()
                } else {
                    raw.into_owned()
                });
            }
        }
    }
    out
}

fn lower_components(path: &Path) -> Vec<String> {
    path_components(path, true)
}

fn root_prefix_components_for(os: HostOs, path: &Path) -> Vec<String> {
    match os {
        HostOs::Windows => path_components(path, true),
        HostOs::MacOs | HostOs::Linux => path_components(path, false),
    }
}

fn root_prefix_components(path: &Path) -> Vec<String> {
    root_prefix_components_for(HostOs::current(), path)
}

/// Rejects control characters (incl. NUL, which C-level path APIs treat as a
/// terminator) and NTFS alternate-data-stream colons. A single `X:` drive
/// prefix (optionally behind `\\?\` / `\\.\`) is the only allowed colon.
fn reject_unsafe_path_chars(path: &Path) -> Result<(), McpError> {
    let text = path.as_os_str().to_string_lossy();
    if text.chars().any(|c| c.is_control()) {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            "Path must not contain control characters",
        ));
    }
    let mut rest: &str = &text;
    for pfx in ["\\\\?\\", "\\\\.\\", "//?/", "//./"] {
        if let Some(r) = rest.strip_prefix(pfx) {
            rest = r;
            break;
        }
    }
    let b = rest.as_bytes();
    if b.len() >= 2 && b[0].is_ascii_alphabetic() && b[1] == b':' {
        rest = &rest[2..];
    }
    if rest.contains(':') {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            format!("Path must not contain ':' outside a drive prefix: {}", text),
        ));
    }
    Ok(())
}

pub fn validate_path(
    path: &Path,
    roots: &[PathBuf],
    access: PathAccess,
) -> Result<PathBuf, McpError> {
    if path.as_os_str().is_empty() {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            "Path must not be empty",
        ));
    }
    reject_unsafe_path_chars(path)?;

    for comp in path.components() {
        match comp {
            Component::ParentDir => {
                return Err(McpError::new(
                    ErrorCode::InvalidParams,
                    format!("Path traversal '..' is forbidden: {}", path.display()),
                ));
            }
            Component::Normal(name) => {
                let text = name.to_string_lossy();
                if text.ends_with('.') || text.ends_with(' ') {
                    return Err(McpError::new(
                        ErrorCode::InvalidParams,
                        format!(
                            "Path components must not end with '.' or space: {}",
                            path.display()
                        ),
                    ));
                }
                if is_windows_reserved_device_name(&text) {
                    return Err(McpError::new(
                        ErrorCode::InvalidParams,
                        format!(
                            "Path must not contain Windows reserved device name '{}': {}",
                            text,
                            path.display()
                        ),
                    ));
                }
            }
            _ => {}
        }
    }

    let abs = if path.is_absolute() {
        path.to_path_buf()
    } else {
        let base = roots
            .first()
            .cloned()
            .or_else(|| std::env::current_dir().ok())
            .ok_or_else(|| {
                McpError::new(
                    ErrorCode::IoError,
                    "Cannot resolve relative path without root",
                )
            })?;
        base.join(path)
    };

    let resolved = canonicalize_preserving_nonexistent(&abs)?;

    for comp in resolved.components() {
        match comp {
            Component::ParentDir => {
                return Err(McpError::new(
                    ErrorCode::InvalidParams,
                    format!("Resolved path must not contain '..': {}", resolved.display()),
                ));
            }
            Component::Normal(name) => {
                let text = name.to_string_lossy();
                if is_windows_reserved_device_name(&text) {
                    return Err(McpError::new(
                        ErrorCode::InvalidParams,
                        format!(
                            "Resolved path must not contain Windows reserved device name '{}': {}",
                            text,
                            resolved.display()
                        ),
                    ));
                }
                #[cfg(windows)]
                if text.ends_with('.') || text.ends_with(' ') {
                    return Err(McpError::new(
                        ErrorCode::InvalidParams,
                        format!(
                            "Resolved path components must not end with '.' or space: {}",
                            resolved.display()
                        ),
                    ));
                }
            }
            _ => {}
        }
    }

    if access != PathAccess::InstallAddon {
        // Defense in depth: Windows ignores trailing dots/spaces, so normalize the
        // file name before checking the banned-extension and restricted-dir rules.
        let trimmed_name = resolved
            .file_name()
            .and_then(|n| n.to_str())
            .map(trim_trailing_dot_space)
            .unwrap_or("");
        let ext_trimmed = Path::new(trimmed_name)
            .extension()
            .and_then(|e| e.to_str())
            .map(|e| e.to_ascii_lowercase())
            .unwrap_or_default();
        if matches!(ext_trimmed.as_str(), "py" | "pyc" | "pyo" | "pyw" | "pth") {
            return Err(McpError::new(
                ErrorCode::InvalidParams,
                format!("Python script paths are forbidden: {}", resolved.display()),
            ));
        }

        let comps = lower_components(&resolved);
        for pair in comps.windows(2) {
            if pair[0] == "scripts" && (pair[1] == "addons" || pair[1] == "startup") {
                return Err(McpError::new(
                    ErrorCode::Unauthorized,
                    format!(
                        "Access to Blender scripts/{} is restricted outside install_addon: {}",
                        pair[1],
                        resolved.display()
                    ),
                ));
            }
        }
    }

    if roots.is_empty() {
        return Err(McpError::new(
            ErrorCode::Unauthorized,
            "No BLENDER_MCP_ROOTS configured",
        ));
    }

    let target_comps = root_prefix_components(&resolved);
    let mut allowed = false;
    for root in roots {
        let norm_root = canonicalize_preserving_nonexistent(root).unwrap_or_else(|_| root.clone());
        let root_comps = root_prefix_components(&norm_root);
        if !root_comps.is_empty()
            && target_comps.len() >= root_comps.len()
            && target_comps[..root_comps.len()] == root_comps[..]
        {
            allowed = true;
            break;
        }
    }

    if !allowed {
        return Err(McpError::new(
            ErrorCode::Unauthorized,
            format!(
                "Path '{}' is outside allowed BLENDER_MCP_ROOTS",
                resolved.display()
            ),
        ));
    }

    Ok(resolved)
}

/// `validate_path` plus the Phase 3 `.blend` rules (plan §2.5). Rules 1-3 are
/// applied to the canonicalized path so a junction/symlink cannot hide a
/// non-`.blend` target, `startup.blend`/`userpref.blend`, or a Blender `config` dir.
pub fn validate_blend_path(
    path: &Path,
    roots: &[PathBuf],
    access: PathAccess,
) -> Result<PathBuf, McpError> {
    if access == PathAccess::InstallAddon {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            ".blend paths cannot use install_addon access",
        ));
    }
    let resolved = validate_path(path, roots, access)?;

    let is_blend = resolved
        .extension()
        .and_then(|e| e.to_str())
        .map(|e| e.eq_ignore_ascii_case("blend"))
        .unwrap_or(false);
    if !is_blend {
        return Err(McpError::new(
            ErrorCode::InvalidParams,
            format!("Path must have a .blend extension: {}", resolved.display()),
        ));
    }

    if let Some(name) = resolved.file_name().and_then(|n| n.to_str()) {
        let lower = trim_trailing_dot_space(name).to_ascii_lowercase();
        if lower == "startup.blend" || lower == "userpref.blend" {
            return Err(McpError::new(
                ErrorCode::Unauthorized,
                format!(
                    "Blender startup/preferences files are protected: {}",
                    resolved.display()
                ),
            ));
        }
    }

    let comps = lower_components(&resolved);
    if platform::is_blender_config_dir(&comps) {
        return Err(McpError::new(
            ErrorCode::Unauthorized,
            format!(
                "Blender user config directory is protected: {}",
                resolved.display()
            ),
        ));
    }

    Ok(resolved)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[test]
    fn test_root_prefix_policy_is_case_sensitive_and_untrimmed_on_posix() {
        for os in [HostOs::Linux, HostOs::MacOs] {
            let upper =
                root_prefix_components_for(os, Path::new("/Volumes/Dev/Allowed/file.png"));
            let lower =
                root_prefix_components_for(os, Path::new("/Volumes/Dev/allowed/file.png"));
            assert_ne!(upper, lower, "{os:?}");
            let dotted =
                root_prefix_components_for(os, Path::new("/tmp/work/allowed./file.png"));
            let plain = root_prefix_components_for(os, Path::new("/tmp/work/allowed/file.png"));
            assert_ne!(dotted, plain, "{os:?}");
            let spaced =
                root_prefix_components_for(os, Path::new("/tmp/work/allowed /file.png"));
            assert_ne!(spaced, plain, "{os:?}");
        }
        let win_upper =
            root_prefix_components_for(HostOs::Windows, Path::new("/Work/Allowed/file.png"));
        let win_lower =
            root_prefix_components_for(HostOs::Windows, Path::new("/work/allowed/file.png"));
        assert_eq!(win_upper, win_lower);
        let win_dotted =
            root_prefix_components_for(HostOs::Windows, Path::new("/Work/allowed./file.png"));
        let win_plain =
            root_prefix_components_for(HostOs::Windows, Path::new("/Work/allowed/file.png"));
        assert_eq!(win_dotted, win_plain);
        let win_spaced =
            root_prefix_components_for(HostOs::Windows, Path::new("/Work/allowed /file.png"));
        assert_eq!(win_spaced, win_plain);
    }

    fn make_dir_link(link: &Path, target: &Path) {
        #[cfg(unix)]
        {
            std::os::unix::fs::symlink(target, link).expect("create symlink");
        }
        #[cfg(windows)]
        {
            let out = std::process::Command::new("cmd")
                .args([
                    "/C",
                    "mklink",
                    "/J",
                    &link.to_string_lossy(),
                    &target.to_string_lossy(),
                ])
                .output()
                .expect("run mklink /J");
            assert!(out.status.success(), "mklink /J failed: {:?}", out);
        }
    }

    #[test]
    fn test_relative_symlink_target_resolves_symlinked_parent_before_lexical_dotdot() {
        let base = std::env::temp_dir().join(format!(
            "mcp_cfg_symlink_parent_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&base);
        let allowed = base.join("allowed");
        let outside_sub = base.join("outside").join("sub");
        std::fs::create_dir_all(&allowed).unwrap();
        std::fs::create_dir_all(&outside_sub).unwrap();
        let dir_link = allowed.join("dir");
        make_dir_link(&dir_link, &outside_sub);

        let redirected =
            resolve_relative_symlink_redirect(&dir_link, Path::new("../evil_missing.png"), 0)
                .unwrap();
        let resolved = normalize_lexical_components(&redirected).unwrap();
        let canonical_base = strip_verbatim_prefix(std::fs::canonicalize(&base).unwrap());
        let canonical_allowed = strip_verbatim_prefix(std::fs::canonicalize(&allowed).unwrap());
        let expected = canonical_base.join("outside").join("evil_missing.png");
        assert_eq!(
            resolved, expected,
            "symlinked parent must resolve before lexical '..'"
        );
        assert!(
            !resolved.starts_with(&canonical_allowed),
            "resolved target escaped allowed root: {:?}",
            resolved
        );
        #[cfg(windows)]
        let _ = std::fs::remove_dir(&dir_link);
        #[cfg(unix)]
        let _ = std::fs::remove_file(&dir_link);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_normalize_lexical_components_resolves_dot_and_parent_segments() {
        let cases: &[(&str, &str)] = &[
            (
                "/tmp/root/nonexistent/../../outside/pwn.png",
                "/tmp/outside/pwn.png",
            ),
            ("/tmp/root/./a/../b.png", "/tmp/root/b.png"),
            ("/tmp/root/../../..", "/"),
            ("nonexistent/../../outside", "../outside"),
            ("./a/./b", "a/b"),
        ];
        for (input, expected) in cases {
            assert_eq!(
                normalize_lexical_components(Path::new(input)).unwrap(),
                PathBuf::from(expected),
                "{input}"
            );
        }
    }

    #[test]
    fn test_canonicalize_preserving_nonexistent_normalizes_parent_segments() {
        let base = std::env::temp_dir().join(format!(
            "mcp_cfg_norm_parent_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let input = base
            .join("nonexistent")
            .join("..")
            .join("..")
            .join("outside")
            .join("pwn.png");
        let resolved = canonicalize_preserving_nonexistent(&input).unwrap();
        assert!(
            !resolved
                .components()
                .any(|c| matches!(c, Component::ParentDir)),
            "resolved path must not contain '..': {:?}",
            resolved
        );
        let expected = strip_verbatim_prefix(std::fs::canonicalize(&base).unwrap())
            .parent()
            .unwrap()
            .join("outside")
            .join("pwn.png");
        assert_eq!(resolved, expected);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_path_allowlist_blocks_traversal_py_and_addons() {
        let base = std::env::temp_dir().join("mcp_cfg_test_root");
        let renders = std::env::temp_dir().join("blender_mcp_renders");
        std::fs::create_dir_all(&base).unwrap();
        std::fs::create_dir_all(&renders).unwrap();
        let roots = vec![base.clone(), renders.clone()];

        let ok = validate_path(&base.join("scene.blend"), &roots, PathAccess::Write);
        assert!(ok.is_ok(), "expected valid path under root, got {:?}", ok);

        let traversal = validate_path(Path::new("../secret.blend"), &roots, PathAccess::Read);
        assert_eq!(traversal.unwrap_err().code, ErrorCode::InvalidParams);

        let py_file = validate_path(&base.join("evil.PY"), &roots, PathAccess::Write);
        assert_eq!(py_file.unwrap_err().code, ErrorCode::InvalidParams);

        let addons = validate_path(
            &base.join("Blender/5.2/scripts/addons/payload.blend"),
            &roots,
            PathAccess::Write,
        );
        assert_eq!(addons.unwrap_err().code, ErrorCode::Unauthorized);

        let install_ok = validate_path(
            &base.join("Blender/5.2/scripts/addons/blender_mcp_bridge.py"),
            &roots,
            PathAccess::InstallAddon,
        );
        assert!(install_ok.is_ok());

        let outside = validate_path(
            &base.parent().unwrap().join("mcp_cfg_outside_calc.exe"),
            &roots,
            PathAccess::Read,
        );
        assert_eq!(outside.unwrap_err().code, ErrorCode::Unauthorized);
    }

    #[test]
    fn test_paths_with_embedded_nul_are_rejected() {
        let base = std::env::temp_dir().join("mcp_cfg_nul_test_root");
        std::fs::create_dir_all(&base).unwrap();
        let roots = vec![base.clone()];

        for access in [PathAccess::Read, PathAccess::Write] {
            for bad in [
                "startup.blend\0.blend",
                "evil.txt\0.blend",
                "a\u{1}b.blend",
                "a\x7f.blend",
            ] {
                let err = validate_blend_path(&base.join(bad), &roots, access).unwrap_err();
                assert_eq!(err.code, ErrorCode::InvalidParams, "{:?} {:?}", bad, access);
            }
        }
        let err =
            validate_path(&base.join("evil.py\0.png"), &roots, PathAccess::Write).unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);

        // NTFS alternate data stream colon.
        let err = validate_blend_path(&base.join("note.txt:.blend"), &roots, PathAccess::Write)
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        let err =
            validate_path(&base.join("a.blend:stream"), &roots, PathAccess::Read).unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);

        // Drive-letter prefixes (backslash and forward slash) still pass the colon check.
        let drive_ok = validate_path(&base.join("ok.blend"), &roots, PathAccess::Write);
        assert!(drive_ok.is_ok(), "{:?}", drive_ok);
        let fwd = base.to_string_lossy().replace('\\', "/");
        let fwd_ok = validate_path(
            Path::new(&format!("{}/ok2.blend", fwd)),
            &roots,
            PathAccess::Write,
        );
        assert!(fwd_ok.is_ok(), "{:?}", fwd_ok);
    }

    #[test]
    fn test_blend_path_requires_extension_and_blocks_startup_userpref_config() {
        let base = std::env::temp_dir().join("mcp_cfg_blend_test_root");
        std::fs::create_dir_all(&base).unwrap();
        let roots = vec![base.clone()];

        for access in [PathAccess::Read, PathAccess::Write] {
            assert!(validate_blend_path(&base.join("a.blend"), &roots, access).is_ok());
            assert!(validate_blend_path(&base.join("A.BLEND"), &roots, access).is_ok());
            for bad in ["a.txt", "a.blend1", "a.blend@", "a"] {
                let err = validate_blend_path(&base.join(bad), &roots, access).unwrap_err();
                assert_eq!(err.code, ErrorCode::InvalidParams, "{} {:?}", bad, access);
            }
            for hijack in ["startup.blend", "UserPref.blend", "STARTUP.BLEND"] {
                let err = validate_blend_path(&base.join(hijack), &roots, access).unwrap_err();
                assert_eq!(err.code, ErrorCode::Unauthorized, "{} {:?}", hijack, access);
            }
        }

        let cfg_dir = base
            .join("Blender Foundation")
            .join("Blender")
            .join("5.2")
            .join("config")
            .join("x.blend");
        assert_eq!(
            validate_blend_path(&cfg_dir, &roots, PathAccess::Write)
                .unwrap_err()
                .code,
            ErrorCode::Unauthorized
        );
        // "config" before "blender foundation" is not the Blender config dir.
        let reversed = base
            .join("config")
            .join("Blender Foundation")
            .join("x.blend");
        assert!(validate_blend_path(&reversed, &roots, PathAccess::Read).is_ok());

        for protected in [
            base.join("Library")
                .join("Application Support")
                .join("Blender")
                .join("5.2")
                .join("config")
                .join("x.blend"),
            base.join(".config")
                .join("blender")
                .join("5.2")
                .join("config")
                .join("x.blend"),
        ] {
            assert_eq!(
                validate_blend_path(&protected, &roots, PathAccess::Write)
                    .unwrap_err()
                    .code,
                ErrorCode::Unauthorized,
                "{:?}",
                protected
            );
        }

        assert_eq!(
            validate_blend_path(Path::new("../x.blend"), &roots, PathAccess::Read)
                .unwrap_err()
                .code,
            ErrorCode::InvalidParams
        );
        assert_eq!(
            validate_blend_path(
                &base.join("scripts").join("addons").join("x.blend"),
                &roots,
                PathAccess::Write
            )
            .unwrap_err()
            .code,
            ErrorCode::Unauthorized
        );
        assert_eq!(
            validate_blend_path(
                &base.parent().unwrap().join("mcp_cfg_outside_x.blend"),
                &roots,
                PathAccess::Read
            )
            .unwrap_err()
            .code,
            ErrorCode::Unauthorized
        );
        assert_eq!(
            validate_blend_path(&base.join("a.blend"), &roots, PathAccess::InstallAddon)
                .unwrap_err()
                .code,
            ErrorCode::InvalidParams
        );
    }

    #[test]
    fn test_startup_timeout_default_override_and_clamp() {
        let cfg = Config::from_lookup(|_| None);
        assert_eq!(cfg.startup_timeout_ms, 45_000);

        let cfg = Config::from_lookup(|k| {
            (k == "BLENDER_STARTUP_TIMEOUT_MS").then(|| "90000".to_string())
        });
        assert_eq!(cfg.startup_timeout_ms, 90_000);

        let low = Config::from_lookup(|k| {
            (k == "BLENDER_STARTUP_TIMEOUT_MS").then(|| "100".to_string())
        });
        assert_eq!(low.startup_timeout_ms, 5_000);

        let high = Config::from_lookup(|k| {
            (k == "BLENDER_STARTUP_TIMEOUT_MS").then(|| "999999".to_string())
        });
        assert_eq!(high.startup_timeout_ms, 300_000);

        let invalid = Config::from_lookup(|k| {
            (k == "BLENDER_STARTUP_TIMEOUT_MS").then(|| "not-a-number".to_string())
        });
        assert_eq!(invalid.startup_timeout_ms, 45_000);
    }

    #[test]
    fn test_default_bridge_script_path_is_portable() {
        let tmp = std::env::temp_dir().join(format!(
            "mcp_cfg_script_test_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&tmp);
        let nested = tmp.join("target").join("debug");
        std::fs::create_dir_all(&nested).unwrap();
        let exe = nested.join("blender-mcp.exe");

        let fallback = resolve_bridge_script_path(
            Some(&exe),
            Some(&tmp.join("elsewhere")),
            Some(&tmp.join("missing_manifest")),
        );
        assert_eq!(fallback, PathBuf::from("python").join("blender_mcp_bridge.py"));
        assert!(!fallback.to_string_lossy().contains("rust_mcp"));

        let repo = tmp.join("repo");
        std::fs::create_dir_all(repo.join("python")).unwrap();
        let script = repo.join("python").join("blender_mcp_bridge.py");
        std::fs::write(&script, b"# bridge").unwrap();
        let from_cwd = resolve_bridge_script_path(
            Some(&exe),
            Some(&repo.join("sub").join("dir")),
            None,
        );
        assert_eq!(from_cwd, script);

        let manifest_repo = tmp.join("manifest_repo");
        std::fs::create_dir_all(manifest_repo.join("python")).unwrap();
        let manifest_script = manifest_repo.join("python").join("blender_mcp_bridge.py");
        std::fs::write(&manifest_script, b"# bridge").unwrap();
        let from_manifest = resolve_bridge_script_path(
            None,
            Some(&tmp.join("empty_cwd")),
            Some(&manifest_repo),
        );
        assert_eq!(from_manifest, manifest_script);
        let _ = std::fs::remove_dir_all(&tmp);
    }

    #[test]
    fn test_instance_json_parse_and_defaults() {
        let cfg = Config::from_lookup(|_| None);
        assert_eq!(cfg.host, "127.0.0.1");
        assert_eq!(cfg.port, 19876);
        assert!(cfg.allow_exec_bpy);

        let parsed = InstanceInfo::from_json_str(
            r#"{"port":19876,"token":"abc123","pid":4242,"started":1700000000}"#,
        )
        .unwrap();
        assert_eq!(parsed.port, 19876);
        assert_eq!(parsed.token, "abc123");
        assert_eq!(parsed.pid, 4242);
    }
    #[test]
    fn test_wave4_trailing_dot_and_space_path_components_rejected() {
        let base = std::env::temp_dir().join(format!(
            "mcp_cfg_wave4_trailing_{}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();
        let roots = vec![base.clone()];

        for bad in [
            "scripts /addons./pwn.png",
            "scripts /addons./pwn.py.",
            "evil.py.",
            "evil.py ",
            "scripts /addons/pwn.png",
            "a.blend.",
        ] {
            let err = validate_path(&base.join(bad), &roots, PathAccess::Write).unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "{}: {:?}", bad, err);
        }
        let blend_err =
            validate_blend_path(&base.join("startup.blend."), &roots, PathAccess::Write).unwrap_err();
        assert_eq!(blend_err.code, ErrorCode::InvalidParams);

        assert!(!base.join("scripts").exists(), "no directory may be created");
        assert!(!base.join("evil.py").exists());
        assert!(!base.join("a.blend").exists());

        // Non-trailing scripts/addons still returns UNAUTHORIZED as before.
        let addons = validate_path(
            &base.join("scripts").join("addons").join("pwn.png"),
            &roots,
            PathAccess::Write,
        )
        .unwrap_err();
        assert_eq!(addons.code, ErrorCode::Unauthorized);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn test_relative_nonexistent_root_resolves_absolute_without_duplication() {
        let cwd = std::env::current_dir().unwrap();
        let rel = format!("mcp_cfg_rel_missing_{}", std::process::id());
        let _ = std::fs::remove_dir_all(cwd.join(&rel));
        let roots = vec![PathBuf::from(&rel)];
        let canonical_cwd = strip_verbatim_prefix(std::fs::canonicalize(&cwd).unwrap());
        let expected = canonical_cwd.join(&rel).join("file.png");

        let direct = canonicalize_preserving_nonexistent(Path::new(&rel)).unwrap();
        assert_eq!(direct, canonical_cwd.join(&rel));

        let absolute_target = cwd.join(&rel).join("file.png");
        let resolved = validate_path(&absolute_target, &roots, PathAccess::Write).unwrap();
        assert_eq!(resolved, expected);

        let relative_target = validate_path(
            &Path::new(&rel).join("file.png"),
            &roots,
            PathAccess::Write,
        )
        .unwrap();
        assert_eq!(
            relative_target,
            canonical_cwd.join(&rel).join(&rel).join("file.png")
        );
        let _ = std::fs::remove_dir_all(cwd.join(&rel));
    }

    #[test]
    fn test_default_output_root_stays_inside_configured_roots() {
        let base = std::env::temp_dir().join(format!(
            "mcp_cfg_default_output_root_{}",
            std::process::id()
        ));
        let fonts = PathBuf::from("/usr/share/fonts");
        let _ = std::fs::remove_dir_all(&base);
        std::fs::create_dir_all(&base).unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.default_render_dir = std::env::temp_dir().join(format!(
            "mcp_cfg_outside_default_renders_{}",
            std::process::id()
        ));
        cfg.allowed_roots = vec![fonts.clone(), base.clone()];

        let out = cfg.default_output_root();
        assert_eq!(out, base.join("blender_mcp_renders"), "{:?}", out);
        assert!(
            validate_path(&out, &cfg.allowed_roots, PathAccess::Write).is_ok(),
            "default output root must be allowed: {:?}",
            out
        );

        // When default_render_dir itself is allowed, it is used unchanged.
        cfg.allowed_roots.push(cfg.default_render_dir.clone());
        assert_eq!(cfg.default_output_root(), cfg.default_render_dir);

        // No roots at all falls back to the configured default_render_dir.
        cfg.allowed_roots.clear();
        assert_eq!(cfg.default_output_root(), cfg.default_render_dir);

        let _ = std::fs::remove_dir_all(&base);
    }

}
