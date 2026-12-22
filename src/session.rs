use crate::bridge::BridgeClient;
use crate::config::{is_loopback_host, AutoLaunchMode, Config, ErrorCode, InstanceInfo, McpError};
use crate::platform::{self, HostOs, SpawnKind};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

fn copy_dir_all(src: &Path, dst: &Path) -> std::io::Result<()> {
    std::fs::create_dir_all(dst)?;
    for entry in std::fs::read_dir(src)? {
        let entry = entry?;
        let name = entry.file_name();
        let path = entry.path();
        if path.is_dir() {
            if name.to_string_lossy() == "__pycache__" {
                continue;
            }
            copy_dir_all(&path, &dst.join(&name))?;
        } else if path.extension().and_then(|e| e.to_str()) == Some("py") {
            std::fs::copy(&path, dst.join(&name))?;
        }
    }
    Ok(())
}

struct OwnedHeadless {
    child: Child,
    host: String,
    port: u16,
    token: Option<String>,
}

pub struct SessionManager {
    pub cfg: Config,
    pub client: BridgeClient,
    active_token: Option<String>,
    active_host: String,
    active_port: u16,
    owned_headless: Option<OwnedHeadless>,
    connected_pid: Option<u32>,
    connected_mode: Option<String>,
}

impl SessionManager {
    pub fn new(cfg: Config) -> Self {
        let host = cfg.host.clone();
        let port = cfg.port;
        Self {
            cfg,
            client: BridgeClient::new(),
            active_token: None,
            active_host: host,
            active_port: port,
            owned_headless: None,
            connected_pid: None,
            connected_mode: None,
        }
    }

    fn record_hello(&mut self, token: String, hello: &Value) {
        self.active_token = Some(token);
        self.connected_pid = hello.get("pid").and_then(|v| v.as_u64()).map(|n| n as u32);
        self.connected_mode = hello
            .get("mode")
            .and_then(|v| v.as_str())
            .map(|s| s.to_string());
    }

    fn reap_dead_owned_headless(&mut self) {
        if let Some(owned) = self.owned_headless.as_mut() {
            if let Ok(Some(_)) = owned.child.try_wait() {
                self.owned_headless = None;
            }
        }
    }

    fn resolve_token_for(&self, host: &str, port: u16) -> Result<String, McpError> {
        // Never auto-load local secret tokens when connecting to a host different from configured local host.
        if !host.eq_ignore_ascii_case(&self.cfg.host) {
            return Err(McpError::new(
                ErrorCode::Unauthorized,
                format!(
                    "Explicit 'token' is required when connecting to host '{}' (configured local host is '{}')",
                    host, self.cfg.host
                ),
            ));
        }
        if let Some(tok) = &self.cfg.token_override {
            return Ok(tok.clone());
        }
        let info = InstanceInfo::read_from_path(&self.cfg.instance_file)?;
        if info.port == port {
            Ok(info.token)
        } else {
            Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "instance.json port {} does not match target port {}",
                    info.port, port
                ),
            ))
        }
    }

    pub fn resolve_addon_target(appdata: &Path) -> PathBuf {
        platform::resolve_addon_target_for(HostOs::current(), appdata)
    }

    fn resolve_token(&self) -> Result<String, McpError> {
        if let Some(tok) = &self.active_token {
            return Ok(tok.clone());
        }
        self.resolve_token_for(&self.active_host, self.active_port)
    }

    fn reset_ephemeral_port_if_configured(&mut self) {
        if self.cfg.port == 0 && self.active_host.eq_ignore_ascii_case(&self.cfg.host) {
            self.active_port = 0;
        }
    }

    fn ensure_ephemeral_host_allowed(&self) -> Result<(), McpError> {
        if self.active_port == 0 && !self.active_host.eq_ignore_ascii_case(&self.cfg.host) {
            return Err(McpError::new(
                ErrorCode::Unauthorized,
                format!(
                    "Refusing ephemeral port auto-discovery on host '{}' (configured local host is '{}')",
                    self.active_host, self.cfg.host
                ),
            ));
        }
        Ok(())
    }

    fn discover_ephemeral_instance(&mut self) -> Result<bool, McpError> {
        self.ensure_ephemeral_host_allowed()?;
        let info = match InstanceInfo::read_from_path(&self.cfg.instance_file) {
            Ok(info) => info,
            Err(e) if e.code == ErrorCode::NotFound => return Ok(false),
            Err(e) => return Err(e),
        };
        if info.port == 0 {
            return Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "instance.json advertises invalid port 0: {}",
                    self.cfg.instance_file.display()
                ),
            ));
        }
        let token = self
            .cfg
            .token_override
            .clone()
            .unwrap_or_else(|| info.token.clone());
        match BridgeClient::probe_hello(&self.active_host, info.port, &token, 800) {
            Ok(hello) => {
                self.active_port = info.port;
                self.record_hello(token, &hello);
                Ok(true)
            }
            Err(e) if e.code == ErrorCode::IoError || e.code == ErrorCode::Timeout => Ok(false),
            Err(e) => Err(e),
        }
    }

    pub fn try_reuse_existing_instance(&mut self) -> Result<bool, McpError> {
        if self.active_port == 0 {
            return self.discover_ephemeral_instance();
        }
        let stale_ephemeral = match self.resolve_token() {
            Ok(token) => match BridgeClient::probe_hello(
                &self.active_host,
                self.active_port,
                &token,
                800,
            ) {
                Ok(hello) => {
                    self.record_hello(token, &hello);
                    return Ok(true);
                }
                Err(e) if e.code == ErrorCode::IoError || e.code == ErrorCode::Timeout => {
                    self.cfg.port == 0 && self.active_host.eq_ignore_ascii_case(&self.cfg.host)
                }
                Err(e) => return Err(e),
            },
            Err(e) if e.code == ErrorCode::NotFound => {
                self.cfg.port == 0 && self.active_host.eq_ignore_ascii_case(&self.cfg.host)
            }
            Err(e) => return Err(e),
        };
        if !stale_ephemeral {
            return Ok(false);
        }
        self.active_token = None;
        self.reset_ephemeral_port_if_configured();
        self.discover_ephemeral_instance()
    }

    pub fn ensure_connected(&mut self) -> Result<(), McpError> {
        self.reap_dead_owned_headless();
        if self.active_token.is_some()
            && BridgeClient::probe_hello(
                &self.active_host,
                self.active_port,
                self.active_token.as_ref().unwrap(),
                1500,
            )
            .is_ok()
        {
            return Ok(());
        }

        self.active_token = None;
        self.reset_ephemeral_port_if_configured();
        if self.try_reuse_existing_instance()? {
            return Ok(());
        }

        match self.cfg.auto_launch {
            AutoLaunchMode::Gui => {
                self.launch_gui(self.cfg.factory_startup)?;
                Ok(())
            }
            AutoLaunchMode::Headless => {
                self.launch_headless(self.cfg.factory_startup)?;
                Ok(())
            }
            AutoLaunchMode::None => Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "No running Blender bridge at {}:{} and BLENDER_AUTO_LAUNCH=none",
                    self.active_host, self.active_port
                ),
            )),
        }
    }

    fn build_bridge_command(
        &self,
        exe: &Path,
        background: bool,
        factory_startup: bool,
        parent_pid: Option<u32>,
    ) -> Command {
        let mut cmd = Command::new(exe);
        if background {
            cmd.arg("--background");
        }
        if factory_startup {
            cmd.arg("--factory-startup");
        }
        cmd.arg("--python")
            .arg(&self.cfg.bridge_script)
            .arg("--")
            .arg("--host")
            .arg(&self.active_host)
            .arg("--port")
            .arg(self.active_port.to_string());
        if let Some(pid) = parent_pid {
            cmd.arg("--parent-pid").arg(pid.to_string());
        }
        cmd.stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null());
        self.apply_common_bridge_env(&mut cmd);
        cmd
    }

    fn apply_common_bridge_env(&self, cmd: &mut Command) {
        cmd.env("BLENDER_MCP_INSTANCE_FILE", &self.cfg.instance_file);
        let roots_str = platform::join_roots_env(HostOs::current(), &self.cfg.allowed_roots);
        if !roots_str.is_empty() {
            cmd.env("BLENDER_MCP_ROOTS", roots_str);
        }
        cmd.env(
            "BLENDER_ALLOW_EXEC_BPY",
            if self.cfg.allow_exec_bpy {
                "true"
            } else {
                "false"
            },
        );
        if let Some(tok) = &self.cfg.token_override {
            cmd.env("BLENDER_MCP_TOKEN", tok);
        }
    }

    fn poll_ready(
        &mut self,
        timeout: Duration,
        expected_pid: Option<u32>,
        mut watched_child: Option<&mut Child>,
    ) -> Result<Value, McpError> {
        self.ensure_ephemeral_host_allowed()?;
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            if let Some(child) = watched_child.as_deref_mut() {
                if let Ok(Some(status)) = child.try_wait() {
                    return Err(McpError::new(
                        ErrorCode::ExecutionError,
                        format!("Blender exited prematurely with status {}", status),
                    ));
                }
            }

            let info = InstanceInfo::read_from_path(&self.cfg.instance_file).ok();
            if self.active_port == 0 {
                if let Some(info) = &info {
                    if info.port == 0 {
                        return Err(McpError::new(
                            ErrorCode::NotFound,
                            format!(
                                "instance.json advertises invalid port 0: {}",
                                self.cfg.instance_file.display()
                            ),
                        ));
                    }
                }
            }
            let mut probe_port = self.active_port;
            let candidate_token = if self.active_port == 0 {
                match &info {
                    Some(info) if expected_pid.map(|p| p == info.pid).unwrap_or(true) => {
                        probe_port = info.port;
                        Some(
                            self.cfg
                                .token_override
                                .clone()
                                .unwrap_or_else(|| info.token.clone()),
                        )
                    }
                    _ => None,
                }
            } else if let Some(tok) = &self.cfg.token_override {
                Some(tok.clone())
            } else {
                match &info {
                    Some(info)
                        if info.port == self.active_port
                            && expected_pid.map(|p| p == info.pid).unwrap_or(true) =>
                    {
                        Some(info.token.clone())
                    }
                    _ => None,
                }
            };

            if let Some(tok) = candidate_token {
                if let Ok(hello) =
                    BridgeClient::probe_hello(&self.active_host, probe_port, &tok, 1000)
                {
                    let pid = hello.get("pid").and_then(|v| v.as_u64()).map(|n| n as u32);
                    if expected_pid.is_none() || pid == expected_pid {
                        self.active_port = probe_port;
                        self.record_hello(tok, &hello);
                        return Ok(hello);
                    }
                }
            }
            std::thread::sleep(Duration::from_millis(120));
        }
        Err(McpError::new(
            ErrorCode::Timeout,
            format!(
                "Timed out waiting for Blender bridge at {}:{}",
                self.active_host, self.active_port
            ),
        ))
    }

    pub fn launch_headless(&mut self, factory_startup: bool) -> Result<Value, McpError> {
        if self.try_reuse_existing_instance()? {
            return self.status_payload();
        }
        if !self.cfg.bridge_script.exists() {
            return Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "Bridge script not found: {}",
                    self.cfg.bridge_script.display()
                ),
            ));
        }

        let parent_pid = std::process::id();
        let mut cmd = self.build_bridge_command(
            &self.cfg.blender_executable,
            true,
            factory_startup,
            Some(parent_pid),
        );

        let mut child = platform::spawn_bridge_command(&mut cmd, SpawnKind::Headless).map_err(|e| {
            McpError::new(
                ErrorCode::IoError,
                format!(
                    "Failed launching headless Blender '{}': {}",
                    self.cfg.blender_executable.display(),
                    e
                ),
            )
        })?;
        let pid = child.id();

        let startup_timeout = Duration::from_millis(self.cfg.startup_timeout_ms);
        match self.poll_ready(startup_timeout, Some(pid), Some(&mut child)) {
            Ok(hello) => {
                self.owned_headless = Some(OwnedHeadless {
                    child,
                    host: self.active_host.clone(),
                    port: self.active_port,
                    token: self.active_token.clone(),
                });
                Ok(json!({
                    "connected": true,
                    "mode": "headless",
                    "pid": pid,
                    "bridge": hello
                }))
            }
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                Err(e)
            }
        }
    }

    pub fn launch_gui(&mut self, factory_startup: bool) -> Result<Value, McpError> {
        if self.try_reuse_existing_instance()? {
            return self.status_payload();
        }
        if !self.cfg.bridge_script.exists() {
            return Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "Bridge script not found: {}",
                    self.cfg.bridge_script.display()
                ),
            ));
        }

        let is_direct_exe = self.cfg.blender_launcher.is_none();
        let exe = self
            .cfg
            .blender_launcher
            .as_deref()
            .unwrap_or(&self.cfg.blender_executable);

        let mut cmd = self.build_bridge_command(exe, false, factory_startup, None);
        let mut child = platform::spawn_bridge_command(&mut cmd, SpawnKind::DetachedGui).map_err(
            |e| {
                McpError::new(
                    ErrorCode::IoError,
                    format!("Failed launching GUI Blender '{}': {}", exe.display(), e),
                )
            },
        )?;

        let startup_timeout = Duration::from_millis(self.cfg.startup_timeout_ms);
        let expected_pid = if is_direct_exe { Some(child.id()) } else { None };
        let watched = if is_direct_exe {
            Some(&mut child)
        } else {
            None
        };
        let hello = match self.poll_ready(startup_timeout, expected_pid, watched) {
            Ok(h) => h,
            Err(e) => {
                if is_direct_exe {
                    let _ = child.kill();
                    let _ = child.wait();
                }
                return Err(e);
            }
        };
        Ok(json!({
            "connected": true,
            "mode": hello.get("mode").cloned().unwrap_or(json!("gui")),
            "pid": hello.get("pid").cloned().unwrap_or(Value::Null),
            "bridge": hello
        }))
    }

    pub fn install_addon(&self) -> Result<Value, McpError> {
        let target =
            platform::default_addon_target_for(HostOs::current(), |k| std::env::var(k).ok())?;
        self.install_addon_to_target(&target)
    }

    pub fn install_addon_to(&self, appdata: &Path) -> Result<Value, McpError> {
        let target = Self::resolve_addon_target(appdata);
        self.install_addon_to_target(&target)
    }

    fn install_addon_to_target(&self, target: &Path) -> Result<Value, McpError> {
        if !self.cfg.bridge_script.exists() {
            return Err(McpError::new(
                ErrorCode::NotFound,
                format!(
                    "Bridge script not found: {}",
                    self.cfg.bridge_script.display()
                ),
            ));
        }
        if let Some(addon_dir) = target.parent() {
            std::fs::create_dir_all(addon_dir).map_err(|e| {
                McpError::new(
                    ErrorCode::IoError,
                    format!("Failed creating addon dir '{}': {}", addon_dir.display(), e),
                )
            })?;
            // Clean up legacy loose blender_mcp_bridge.py so Blender never sees duplicate addon names.
            // Never delete a top-level addons/bridge/ folder because it may belong to a third-party addon.
            if let Some(addons_root) = addon_dir.parent() {
                let legacy_file = addons_root.join("blender_mcp_bridge.py");
                if legacy_file.is_file() {
                    let _ = std::fs::remove_file(&legacy_file);
                }
            }
        }
        std::fs::copy(&self.cfg.bridge_script, target).map_err(|e| {
            McpError::new(
                ErrorCode::IoError,
                format!("Failed copying addon to '{}': {}", target.display(), e),
            )
        })?;
        if let Some(addon_dir) = target.parent() {
            let package_src = self
                .cfg
                .bridge_script
                .parent()
                .map(|dir| dir.join("bridge"));
            if let Some(package_src) = package_src.filter(|dir| dir.is_dir()) {
                let package_dst = addon_dir.join("bridge");
                if package_dst.exists() {
                    std::fs::remove_dir_all(&package_dst).map_err(|e| {
                        McpError::new(
                            ErrorCode::IoError,
                            format!(
                                "Failed replacing addon package '{}': {}",
                                package_dst.display(),
                                e
                            ),
                        )
                    })?;
                }
                copy_dir_all(&package_src, &package_dst).map_err(|e| {
                    McpError::new(
                        ErrorCode::IoError,
                        format!(
                            "Failed copying addon package to '{}': {}",
                            package_dst.display(),
                            e
                        ),
                    )
                })?;
            }
        }
        Ok(json!({
            "installed": true,
            "addon_path": target.to_string_lossy()
        }))
    }

    fn status_payload(&mut self) -> Result<Value, McpError> {
        if self.active_token.is_none() {
            let _ = self.try_reuse_existing_instance();
        }
        if let Some(tok) = self.active_token.clone() {
            match self.client.send_command(
                &self.active_host,
                self.active_port,
                &tok,
                "status",
                json!({}),
                2000,
            ) {
                Ok(st) => {
                    return Ok(json!({
                        "connected": true,
                        "host": self.active_host,
                        "port": self.active_port,
                        "pid": self.connected_pid,
                        "mode": self.connected_mode,
                        "desynced": self.client.is_desynced(),
                        "bridge_status": st
                    }));
                }
                Err(_) => {
                    self.active_token = None;
                    self.reset_ephemeral_port_if_configured();
                }
            }
        }
        Ok(json!({
            "connected": false,
            "host": self.active_host,
            "port": self.active_port,
            "desynced": self.client.is_desynced()
        }))
    }

    pub fn handle_session_tool(&mut self, params: &Value) -> Result<Value, McpError> {
        let action = params
            .get("action")
            .and_then(|v| v.as_str())
            .ok_or_else(|| McpError::new(ErrorCode::InvalidParams, "Missing action"))?;
        let factory = match params.get("factory_startup") {
            None => self.cfg.factory_startup,
            Some(v) => v.as_bool().ok_or_else(|| {
                McpError::new(
                    ErrorCode::InvalidParams,
                    "'factory_startup' must be a boolean",
                )
            })?,
        };

        match action {
            "status" => self.status_payload(),
            "connect" => {
                self.reap_dead_owned_headless();
                let cand_host = match params.get("host") {
                    None => self.active_host.clone(),
                    Some(v) => v.as_str().map(|s| s.to_string()).ok_or_else(|| {
                        McpError::new(ErrorCode::InvalidParams, "'host' must be a string")
                    })?,
                };
                if !is_loopback_host(&cand_host) {
                    return Err(McpError::new(
                        ErrorCode::Unauthorized,
                        format!(
                            "Refusing blender_session connect to non-loopback host '{}'; only 127.0.0.1, ::1, and localhost are permitted",
                            cand_host
                        ),
                    ));
                }
                let ephemeral_local_omitted = params.get("port").is_none()
                    && self.cfg.port == 0
                    && cand_host.eq_ignore_ascii_case(&self.cfg.host);
                let cand_port = match params.get("port") {
                    None => {
                        if self.active_port != 0 && !ephemeral_local_omitted {
                            self.active_port
                        } else {
                            if !cand_host.eq_ignore_ascii_case(&self.cfg.host) {
                                return Err(McpError::new(
                                    ErrorCode::Unauthorized,
                                    format!(
                                        "Explicit 'port' is required when connecting to host '{}' (configured local host is '{}')",
                                        cand_host, self.cfg.host
                                    ),
                                ));
                            }
                            let info = InstanceInfo::read_from_path(&self.cfg.instance_file)?;
                            if info.port == 0 {
                                return Err(McpError::new(
                                    ErrorCode::NotFound,
                                    format!(
                                        "instance.json advertises invalid port 0: {}",
                                        self.cfg.instance_file.display()
                                    ),
                                ));
                            }
                            info.port
                        }
                    }
                    Some(v) => v
                        .as_i64()
                        .and_then(|n| u16::try_from(n).ok())
                        .filter(|p| *p >= 1)
                        .ok_or_else(|| {
                            McpError::new(
                                ErrorCode::InvalidParams,
                                "'port' must be an integer in 1..=65535",
                            )
                        })?,
                };
                let cand_token = match params.get("token") {
                    None => self.resolve_token_for(&cand_host, cand_port)?,
                    Some(v) => v.as_str().map(|s| s.to_string()).ok_or_else(|| {
                        McpError::new(ErrorCode::InvalidParams, "'token' must be a string")
                    })?,
                };

                let hello = BridgeClient::probe_hello(&cand_host, cand_port, &cand_token, 2000)?;
                self.active_host = cand_host;
                self.active_port = cand_port;
                self.record_hello(cand_token, &hello);
                self.status_payload()
            }
            "launch_gui" => self.launch_gui(factory),
            "launch_headless" => self.launch_headless(factory),
            "install_addon" => self.install_addon(),
            "shutdown" => self.shutdown(),
            _ => Err(McpError::new(
                ErrorCode::InvalidParams,
                format!("Unknown session action '{}'", action),
            )),
        }
    }

    pub fn call_bridge(
        &mut self,
        command: &str,
        params: Value,
        timeout_ms: u64,
    ) -> Result<Value, McpError> {
        self.ensure_connected()?;
        let tok = self.resolve_token()?;
        self.client.send_command(
            &self.active_host,
            self.active_port,
            &tok,
            command,
            params,
            timeout_ms,
        )
    }

    pub fn sideband_info(&self) -> Option<(String, u16, String)> {
        self.active_token
            .clone()
            .or_else(|| self.cfg.token_override.clone())
            .or_else(|| {
                InstanceInfo::read_from_path(&self.cfg.instance_file)
                    .ok()
                    .filter(|i| i.port == self.active_port)
                    .map(|i| i.token)
            })
            .map(|tok| (self.active_host.clone(), self.active_port, tok))
    }

    /// Owner-qualified cancel of a job created by MCP request `owner_request_id` (K5).
    /// Uses its own connection so it never interferes with the main worker's exchange.
    pub fn sideband_job_cancel(
        host: &str,
        port: u16,
        token: &str,
        owner_request_id: &str,
        job_id: &str,
    ) -> Result<Value, McpError> {
        let mut c = BridgeClient::new();
        c.send_command(
            host,
            port,
            token,
            "render_capture",
            json!({
                "mode": "job_cancel",
                "owner_request_id": owner_request_id,
                "job_id": job_id
            }),
            2000,
        )
    }

    /// Cleanup when the MCP server exits. Only a headless Blender this process launched is stopped;
    /// a reused or GUI bridge belongs to the user and stays running for the next MCP session.
    pub fn cleanup_on_exit(&mut self) {
        self.reap_dead_owned_headless();
        if let Some(mut owned) = self.owned_headless.take() {
            if let Some(tok) = owned.token.as_deref() {
                let mut c = BridgeClient::new();
                let _ = c.send_command(&owned.host, owned.port, tok, "shutdown", json!({}), 2000);
            }
            Self::stop_child_bounded(&mut owned.child);
        }
    }

    fn stop_child_bounded(child: &mut Child) {
        let deadline = Instant::now() + Duration::from_secs(3);
        let mut exited = false;
        while Instant::now() < deadline {
            if let Ok(Some(_)) = child.try_wait() {
                exited = true;
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        if !exited {
            let _ = child.kill();
            let _ = child.wait();
        }
    }

    pub fn shutdown(&mut self) -> Result<Value, McpError> {
        self.shutdown_inner(true)
    }

    fn shutdown_inner(&mut self, discover_existing: bool) -> Result<Value, McpError> {
        let mut requested_bridge_stop = false;
        if discover_existing && self.active_token.is_none() {
            let _ = self.try_reuse_existing_instance();
        }
        if let Some(tok) = self.active_token.take() {
            requested_bridge_stop = self
                .client
                .send_command(
                    &self.active_host,
                    self.active_port,
                    &tok,
                    "shutdown",
                    json!({}),
                    2000,
                )
                .is_ok();
        }
        if let Some(mut owned) = self.owned_headless.take() {
            if owned.host != self.active_host || owned.port != self.active_port {
                if let Some(tok) = owned.token.as_deref() {
                    let mut c = BridgeClient::new();
                    let _ =
                        c.send_command(&owned.host, owned.port, tok, "shutdown", json!({}), 2000);
                }
            }
            Self::stop_child_bounded(&mut owned.child);
        }
        self.connected_pid = None;
        self.connected_mode = None;
        self.reset_ephemeral_port_if_configured();
        Ok(json!({
            "shutdown": true,
            "bridge_acknowledged": requested_bridge_stop
        }))
    }
}

impl Drop for SessionManager {
    fn drop(&mut self) {
        if let Some(mut owned) = self.owned_headless.take() {
            let _ = owned.child.kill();
            let _ = owned.child.wait();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_addon_install_target_resolves_host_blender_5_2_layout() {
        let base = Path::new("blender-mcp-base");
        let target = SessionManager::resolve_addon_target(base);
        let tail: &[&str] = match HostOs::current() {
            HostOs::Windows => &[
                "Blender Foundation",
                "Blender",
                "5.2",
                "scripts",
                "addons",
                "blender_mcp_bridge",
                "__init__.py",
            ],
            HostOs::MacOs => &[
                "Library",
                "Application Support",
                "Blender",
                "5.2",
                "scripts",
                "addons",
                "blender_mcp_bridge",
                "__init__.py",
            ],
            HostOs::Linux => &[
                "blender",
                "5.2",
                "scripts",
                "addons",
                "blender_mcp_bridge",
                "__init__.py",
            ],
        };
        let mut expected = base.to_path_buf();
        for part in tail {
            expected.push(part);
        }
        assert_eq!(target, expected);
    }

    #[test]
    fn test_poll_ready_adopts_ephemeral_port_from_instance_json() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let token = "tok_ephemeral_poll_0123456789abcdef";
        let srv = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let req: Value = serde_json::from_str(line.trim()).unwrap();
            assert_eq!(req["params"]["token"].as_str(), Some(token));
            writeln!(
                writer,
                "{}",
                json!({
                    "id": req["id"],
                    "ok": true,
                    "result": {
                        "protocol_version": 1,
                        "blender_version": "5.2.2",
                        "pid": 4242,
                        "mode": "headless",
                        "active_sync_cmd": null,
                        "last_completed_id": null,
                        "active_job": null
                    }
                })
            )
            .unwrap();
            writer.flush().unwrap();
        });

        let root = std::env::temp_dir().join(format!(
            "mcp_port0_poll_{}_{}",
            std::process::id(),
            port
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");
        std::fs::write(
            &inst,
            json!({"port": port, "token": token, "pid": 4242, "started": 1}).to_string(),
        )
        .unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst;
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        let hello = mgr
            .poll_ready(Duration::from_secs(2), None, None)
            .expect("poll_ready must adopt the ephemeral port from instance.json");
        assert_eq!(hello["pid"], 4242);
        assert_eq!(mgr.active_port, port);
        assert_eq!(mgr.active_token.as_deref(), Some(token));
        srv.join().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_try_reuse_existing_instance_adopts_ephemeral_port() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        listener.set_nonblocking(true).unwrap();
        let token = "tok_ephemeral_reuse_0123456789abcdef";
        let srv = std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(3);
            while Instant::now() < deadline {
                match listener.accept() {
                    Ok((stream, _)) => {
                        let mut reader = BufReader::new(stream.try_clone().unwrap());
                        let mut writer = stream;
                        let mut line = String::new();
                        reader.read_line(&mut line).unwrap();
                        let req: Value = serde_json::from_str(line.trim()).unwrap();
                        writeln!(
                            writer,
                            "{}",
                            json!({
                                "id": req["id"],
                                "ok": true,
                                "result": {
                                    "protocol_version": 1,
                                    "blender_version": "5.2.2",
                                    "pid": 4242,
                                    "mode": "headless",
                                    "active_sync_cmd": null,
                                    "last_completed_id": null,
                                    "active_job": null
                                }
                            })
                        )
                        .unwrap();
                        writer.flush().unwrap();
                        return;
                    }
                    Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    Err(_) => return,
                }
            }
        });

        let root = std::env::temp_dir().join(format!(
            "mcp_port0_reuse_{}_{}",
            std::process::id(),
            port
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");
        std::fs::write(
            &inst,
            json!({"port": port, "token": token, "pid": 4242, "started": 1}).to_string(),
        )
        .unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst;
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(
            mgr.try_reuse_existing_instance().unwrap(),
            "port 0 must reuse the bridge advertised in instance.json"
        );
        assert_eq!(mgr.active_port, port);
        assert_eq!(mgr.active_token.as_deref(), Some(token));
        srv.join().unwrap();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_ensure_connected_propagates_unauthorized_without_launching() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            let (stream, _) = listener.accept().unwrap();
            let mut reader = BufReader::new(stream.try_clone().unwrap());
            let mut writer = stream;
            let mut line = String::new();
            reader.read_line(&mut line).unwrap();
            let req: Value = serde_json::from_str(line.trim()).unwrap();
            writeln!(
                writer,
                "{}",
                json!({"id": req["id"], "ok": false, "error": {"code": "UNAUTHORIZED", "message": "token mismatch"}})
            )
            .unwrap();
        });

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = port;
        cfg.token_override = Some("wrong_tok".to_string());
        cfg.auto_launch = AutoLaunchMode::Headless;
        cfg.blender_executable = PathBuf::from("nonexistent_blender_should_not_spawn.exe");

        let mut mgr = SessionManager::new(cfg);
        let err = mgr.ensure_connected().unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
        handle.join().unwrap();
    }

    #[test]
    fn test_handle_session_tool_rejects_bad_port_and_factory_startup() {
        let mut cfg = Config::from_lookup(|_| None);
        cfg.token_override = Some("tok".to_string());
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        for port in [
            json!(0),
            json!(-1),
            json!(65536),
            json!(70000),
            json!(1.5),
            json!("19876"),
        ] {
            let err = mgr
                .handle_session_tool(&json!({"action": "connect", "port": port}))
                .unwrap_err();
            assert_eq!(err.code, ErrorCode::InvalidParams, "port {:?}", port);
        }
        let err = mgr
            .handle_session_tool(&json!({"action": "status", "factory_startup": "false"}))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        assert!(mgr
            .handle_session_tool(&json!({"action": "status", "factory_startup": true}))
            .is_ok());
    }

    #[test]
    fn test_install_addon_copies_bridge_py_files_and_skips_pycache() {
        let repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
        let src_python = repo.join("python");
        let root = std::env::temp_dir().join(format!("mcp_addon_install_{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        let src = root.join("python");
        std::fs::create_dir_all(src.join("bridge")).unwrap();
        std::fs::copy(
            src_python.join("blender_mcp_bridge.py"),
            src.join("blender_mcp_bridge.py"),
        )
        .unwrap();
        let mut expected: Vec<String> = std::fs::read_dir(src_python.join("bridge"))
            .unwrap()
            .filter_map(|e| e.ok())
            .filter(|e| {
                e.path().is_file()
                    && e.path().extension().and_then(|x| x.to_str()) == Some("py")
            })
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect();
        expected.sort();
        assert!(!expected.is_empty(), "expected bridge/*.py sources");
        for name in &expected {
            std::fs::copy(
                src_python.join("bridge").join(name),
                src.join("bridge").join(name),
            )
            .unwrap();
        }
        std::fs::create_dir_all(src.join("bridge").join("__pycache__")).unwrap();
        std::fs::write(src.join("bridge").join("__pycache__").join("junk.pyc"), b"x").unwrap();
        std::fs::write(src.join("bridge").join("junk.pyc"), b"x").unwrap();
        std::fs::write(src.join("bridge").join("stray.txt"), b"x").unwrap();

        let appdata = root.join("AppDataRoaming");
        let target = SessionManager::resolve_addon_target(&appdata);
        let addons_root = target
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .to_path_buf();
        let third_party_bridge = addons_root.join("bridge");
        std::fs::create_dir_all(&third_party_bridge).unwrap();
        std::fs::write(third_party_bridge.join("keep.txt"), b"third-party").unwrap();
        std::fs::write(addons_root.join("blender_mcp_bridge.py"), b"# legacy").unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.bridge_script = src.join("blender_mcp_bridge.py");
        let mgr = SessionManager::new(cfg);
        let res = mgr.install_addon_to(&appdata).expect("install_addon_to");
        assert_eq!(res["installed"], true);
        assert!(target.is_file(), "addon entrypoint not copied: {:?}", target);
        assert!(
            !addons_root.join("blender_mcp_bridge.py").exists(),
            "legacy loose blender_mcp_bridge.py must be removed on package install"
        );
        assert!(
            third_party_bridge.join("keep.txt").is_file(),
            "unrelated top-level addons/bridge/ must never be deleted"
        );
        let pkg = target.parent().unwrap().join("bridge");
        let mut got: Vec<String> = std::fs::read_dir(&pkg)
            .unwrap()
            .map(|e| e.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        got.sort();
        assert_eq!(got, expected, "bridge package should contain only source .py files");
        assert!(!pkg.join("__pycache__").exists(), "__pycache__ must not be copied");
        assert!(!pkg.join("junk.pyc").exists(), ".pyc must not be copied");
        assert!(!pkg.join("stray.txt").exists(), "non-.py must not be copied");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_shutdown_discovers_existing_instance_before_stopping() {
        use std::io::{BufRead, BufReader, Write};
        use std::net::TcpListener;
        use std::sync::{
            atomic::{AtomicBool, Ordering},
            Arc,
        };

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let token = "tok_gui_shutdown_discovery_0123456789abcdef";
        let got_shutdown = Arc::new(AtomicBool::new(false));
        let got_shutdown_srv = Arc::clone(&got_shutdown);

        let srv = std::thread::spawn(move || {
            for _ in 0..4 {
                let (mut stream, _) = listener.accept().unwrap();
                let mut reader = BufReader::new(stream.try_clone().unwrap());
                let mut saw_shutdown = false;
                loop {
                    let mut line = String::new();
                    if reader.read_line(&mut line).unwrap_or(0) == 0 {
                        break;
                    }
                    let req: Value = serde_json::from_str(&line).unwrap();
                    let cmd = req["command"].as_str().unwrap_or("");
                    let resp = if cmd == "hello" {
                        assert_eq!(
                            req["params"]["token"].as_str(),
                            Some(token),
                            "hello handshake must present token from instance.json"
                        );
                        json!({
                            "ok": true,
                            "result": { "mode": "gui", "pid": 4242, "port": port, "protocol_version": 1 }
                        })
                    } else if cmd == "shutdown" {
                        got_shutdown_srv.store(true, Ordering::SeqCst);
                        saw_shutdown = true;
                        json!({ "ok": true, "result": { "shutting_down": true } })
                    } else {
                        json!({ "ok": false, "error": { "code": "UNSUPPORTED", "message": cmd } })
                    };
                    let _ = writeln!(stream, "{}", resp);
                    let _ = stream.flush();
                    if saw_shutdown {
                        break;
                    }
                }
                if saw_shutdown {
                    break;
                }
            }
        });

        let root = std::env::temp_dir().join(format!(
            "mcp_shutdown_discover_{}_{}",
            std::process::id(),
            port
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst_path = root.join("instance.json");
        std::fs::write(
            &inst_path,
            json!({ "port": port, "token": token, "pid": 4242, "started": 1 }).to_string(),
        )
        .unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = port;
        cfg.instance_file = inst_path;
        let mut mgr = SessionManager::new(cfg);

        // Fresh SessionManager has active_token == None and has never called status/connect.
        let res = mgr
            .handle_session_tool(&json!({ "action": "shutdown" }))
            .expect("shutdown should succeed");
        assert_eq!(res["shutdown"], true);
        assert_eq!(
            res["bridge_acknowledged"], true,
            "fresh SessionManager must discover running bridge via instance.json before shutdown"
        );
        assert!(
            got_shutdown.load(Ordering::SeqCst),
            "running bridge must actually receive shutdown command"
        );
        let _ = srv.join();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_cleanup_on_exit_does_not_discover_unrelated_gui_bridge() {
        use std::net::TcpListener;
        use std::sync::{
            atomic::{AtomicBool, Ordering},
            Arc,
        };

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        listener.set_nonblocking(true).unwrap();
        let token = "tok_unrelated_gui_user_session_0123456789abcdef";
        let touched = Arc::new(AtomicBool::new(false));
        let touched_srv = Arc::clone(&touched);
        let stop_srv = Arc::new(AtomicBool::new(false));
        let stop_srv_flag = Arc::clone(&stop_srv);

        let srv = std::thread::spawn(move || {
            while !stop_srv_flag.load(Ordering::SeqCst) {
                if listener.accept().is_ok() {
                    touched_srv.store(true, Ordering::SeqCst);
                    break;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        });

        let root = std::env::temp_dir().join(format!(
            "mcp_cleanup_no_discover_{}_{}",
            std::process::id(),
            port
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst_path = root.join("instance.json");
        std::fs::write(
            &inst_path,
            json!({ "port": port, "token": token, "pid": 99999, "started": 1 }).to_string(),
        )
        .unwrap();

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = port;
        cfg.instance_file = inst_path;
        let mut mgr = SessionManager::new(cfg);
        // Simulate an owned headless child whose active_token was already cleared (e.g. crash/probe fail).
        let dummy_child = platform::spawn_noop_child();
        mgr.owned_headless = Some(OwnedHeadless {
            child: dummy_child,
            host: "127.0.0.1".to_string(),
            port: port.saturating_sub(1).max(1),
            token: None,
        });
        mgr.active_token = None;

        mgr.cleanup_on_exit();
        std::thread::sleep(Duration::from_millis(60));
        stop_srv.store(true, Ordering::SeqCst);
        let _ = srv.join();
        assert!(
            !touched.load(Ordering::SeqCst),
            "cleanup_on_exit must never probe or shut down an unrelated bridge from instance.json"
        );
        assert!(mgr.owned_headless.is_none());
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_p0_connect_rejects_non_loopback_and_blocks_cross_host_token_leak() {
        let mut cfg = Config::from_lookup(|_| None);
        cfg.host = "127.0.0.1".to_string();
        cfg.token_override = Some("SUPER_SECRET_LOCAL_TOKEN".to_string());
        let mut mgr = SessionManager::new(cfg);

        for bad_host in ["127.0.0.2", "192.168.1.5", "evil.example.com", "0.0.0.0"] {
            let err = mgr
                .handle_session_tool(&json!({
                    "action": "connect",
                    "host": bad_host,
                    "port": 19876
                }))
                .unwrap_err();
            assert_eq!(err.code, ErrorCode::Unauthorized, "host={bad_host}");
        }

        // Different loopback alias without explicit token must NOT auto-load local secret token
        let err = mgr
            .handle_session_tool(&json!({
                "action": "connect",
                "host": "localhost",
                "port": 19876
            }))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
    }

    #[test]
    fn test_p1_cleanup_on_exit_does_not_shutdown_switched_gui_bridge() {
        use std::net::TcpListener;
        use std::sync::{
            atomic::{AtomicBool, Ordering},
            Arc,
        };

        let gui_listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let gui_port = gui_listener.local_addr().unwrap().port();
        gui_listener.set_nonblocking(true).unwrap();
        let gui_touched = Arc::new(AtomicBool::new(false));
        let gui_touched_srv = Arc::clone(&gui_touched);
        let stop_srv = Arc::new(AtomicBool::new(false));
        let stop_srv_flag = Arc::clone(&stop_srv);

        let srv = std::thread::spawn(move || {
            while !stop_srv_flag.load(Ordering::SeqCst) {
                if gui_listener.accept().is_ok() {
                    gui_touched_srv.store(true, Ordering::SeqCst);
                    break;
                }
                std::thread::sleep(Duration::from_millis(10));
            }
        });

        let cfg = Config::from_lookup(|_| None);
        let mut mgr = SessionManager::new(cfg);
        let dummy_child = platform::spawn_noop_child();
        mgr.owned_headless = Some(OwnedHeadless {
            child: dummy_child,
            host: "127.0.0.1".to_string(),
            port: 1,
            token: None,
        });
        // Active session now points to the user's GUI bridge on gui_port!
        mgr.active_host = "127.0.0.1".to_string();
        mgr.active_port = gui_port;
        mgr.active_token = Some("gui_user_token".to_string());
        mgr.connected_mode = Some("gui".to_string());

        mgr.cleanup_on_exit();
        std::thread::sleep(Duration::from_millis(60));
        stop_srv.store(true, Ordering::SeqCst);
        let _ = srv.join();
        assert!(
            !gui_touched.load(Ordering::SeqCst),
            "cleanup_on_exit must never send shutdown to a switched user GUI bridge"
        );
    }

    struct MockBridge {
        port: u16,
        token: &'static str,
        stop: std::sync::Arc<std::sync::atomic::AtomicBool>,
        connections: std::sync::Arc<std::sync::atomic::AtomicUsize>,
        handle: Option<std::thread::JoinHandle<()>>,
    }

    impl MockBridge {
        fn start(pid: u32, mode: &'static str, token: &'static str) -> Self {
            use std::io::{BufRead, BufReader, Write};
            use std::net::TcpListener;
            use std::sync::{
                atomic::{AtomicBool, AtomicUsize, Ordering},
                Arc,
            };
            let listener = TcpListener::bind("127.0.0.1:0").unwrap();
            let port = listener.local_addr().unwrap().port();
            listener.set_nonblocking(true).unwrap();
            let stop = Arc::new(AtomicBool::new(false));
            let stop_srv = Arc::clone(&stop);
            let connections = Arc::new(AtomicUsize::new(0));
            let connections_srv = Arc::clone(&connections);
            let handle = std::thread::spawn(move || {
                let deadline = Instant::now() + Duration::from_secs(15);
                while !stop_srv.load(Ordering::SeqCst) && Instant::now() < deadline {
                    match listener.accept() {
                        Ok((mut stream, _)) => {
                            let _ = stream.set_nonblocking(false);
                            connections_srv.fetch_add(1, Ordering::SeqCst);
                            let mut reader = BufReader::new(stream.try_clone().unwrap());
                            loop {
                                let mut line = String::new();
                                match reader.read_line(&mut line) {
                                    Ok(0) | Err(_) => break,
                                    Ok(_) => {}
                                }
                                let req: Value = match serde_json::from_str(line.trim()) {
                                    Ok(v) => v,
                                    Err(_) => break,
                                };
                                let cmd = req["command"].as_str().unwrap_or("");
                                if cmd == "hello"
                                    && req["params"]["token"].as_str() != Some(token)
                                {
                                    let resp = json!({
                                        "id": req["id"],
                                        "ok": false,
                                        "error": {"code": "UNAUTHORIZED", "message": "Invalid token"}
                                    });
                                    let _ = writeln!(stream, "{}", resp);
                                    let _ = stream.flush();
                                    break;
                                }
                                let resp = match cmd {
                                    "hello" => json!({
                                        "id": req["id"],
                                        "ok": true,
                                        "result": {
                                            "protocol_version": 1,
                                            "blender_version": "5.2.2",
                                            "pid": pid,
                                            "mode": mode,
                                            "active_sync_cmd": null,
                                            "last_completed_id": null,
                                            "active_job": null
                                        }
                                    }),
                                    "status" => json!({
                                        "id": req["id"],
                                        "ok": true,
                                        "result": {"active_sync_cmd": null}
                                    }),
                                    "shutdown" => json!({
                                        "id": req["id"],
                                        "ok": true,
                                        "result": {"shutting_down": true}
                                    }),
                                    _ => json!({
                                        "id": req["id"],
                                        "ok": false,
                                        "error": {"code": "UNSUPPORTED", "message": cmd}
                                    }),
                                };
                                if writeln!(stream, "{}", resp).is_err() {
                                    break;
                                }
                                let _ = stream.flush();
                                if cmd == "shutdown" {
                                    break;
                                }
                            }
                        }
                        Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                            std::thread::sleep(Duration::from_millis(5));
                        }
                        Err(_) => break,
                    }
                }
            });
            Self {
                port,
                token,
                stop,
                connections,
                handle: Some(handle),
            }
        }

        fn connections(&self) -> usize {
            self.connections
                .load(std::sync::atomic::Ordering::SeqCst)
        }

        fn stop_and_join(&mut self) {
            self.stop
                .store(true, std::sync::atomic::Ordering::SeqCst);
            if let Some(handle) = self.handle.take() {
                let _ = handle.join();
            }
        }
    }

    impl Drop for MockBridge {
        fn drop(&mut self) {
            self.stop_and_join();
        }
    }

    fn write_instance_file(path: &Path, port: u16, token: &str, pid: u32) {
        std::fs::write(
            path,
            json!({"port": port, "token": token, "pid": pid, "started": 1}).to_string(),
        )
        .unwrap();
    }

    #[test]
    fn test_ephemeral_port_resets_on_shutdown_and_reconnect_adopts_new_port() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_shutdown_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");

        let mut b1 = MockBridge::start(424242, "headless", "tok_ephemeral_shutdown_1");
        write_instance_file(&inst, b1.port, b1.token, 424242);
        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b1.port);

        let res = mgr.shutdown().unwrap();
        assert_eq!(res["bridge_acknowledged"], true);
        assert_eq!(
            mgr.active_port, 0,
            "shutdown must reset ephemeral active_port to 0"
        );
        let cmd = mgr.build_bridge_command(Path::new("blender"), true, false, None);
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        let idx = args.iter().position(|a| a == "--port").expect("--port arg");
        assert_eq!(
            args[idx + 1],
            "0",
            "relaunch must pass --port 0, got args {:?}",
            args
        );

        let mut b2 = MockBridge::start(434343, "headless", "tok_ephemeral_shutdown_2");
        write_instance_file(&inst, b2.port, b2.token, 434343);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b2.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b2.token));
        b1.stop_and_join();
        b2.stop_and_join();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_ephemeral_port_resets_when_probe_fails_and_reconnect_adopts_new_port() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_reconnect_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");

        let mut b1 = MockBridge::start(424242, "headless", "tok_ephemeral_reconnect_1");
        write_instance_file(&inst, b1.port, b1.token, 424242);
        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b1.port);
        b1.stop_and_join();

        let mut b2 = MockBridge::start(434343, "headless", "tok_ephemeral_reconnect_2");
        write_instance_file(&inst, b2.port, b2.token, 434343);
        mgr.ensure_connected()
            .expect("ensure_connected must reset ephemeral port and adopt the new instance");
        assert_eq!(mgr.active_port, b2.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b2.token));
        b2.stop_and_join();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_ephemeral_port_resets_when_status_probe_fails() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_status_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");

        let mut b1 = MockBridge::start(424242, "headless", "tok_ephemeral_status_1");
        write_instance_file(&inst, b1.port, b1.token, 424242);
        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b1.port);
        b1.stop_and_join();

        let payload = mgr.status_payload().unwrap();
        assert_eq!(payload["connected"], false);
        assert_eq!(
            payload["port"], 0,
            "status failure must reset ephemeral active_port to 0"
        );
        assert_eq!(mgr.active_port, 0);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_ephemeral_port_reuse_and_poll_ready_reject_cross_host_without_local_token() {
        let mut b = MockBridge::start(424242, "headless", "tok_cross_host_local");
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_cross_host_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");
        write_instance_file(&inst, b.port, b.token, 424242);

        let mut cfg = Config::from_lookup(|_| None);
        cfg.host = "127.0.0.1".to_string();
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = Some("tok_cross_host_local".to_string());
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        mgr.active_host = "localhost".to_string();

        let err = mgr.try_reuse_existing_instance().unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
        let err = mgr
            .poll_ready(Duration::from_millis(250), None, None)
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
        assert_eq!(
            b.connections(),
            0,
            "cross-host ephemeral discovery must never probe or send the local token"
        );
        b.stop_and_join();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_ephemeral_port_rejects_zero_port_instance() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_zero_instance_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");
        write_instance_file(&inst, 0, "tok_zero_instance", 424242);

        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst;
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        let err = mgr.try_reuse_existing_instance().unwrap_err();
        assert_eq!(err.code, ErrorCode::NotFound);
        assert_eq!(mgr.active_port, 0);
        let err = mgr
            .poll_ready(Duration::from_millis(250), None, None)
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::NotFound);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_try_reuse_resets_dead_ephemeral_port_and_discovers_replacement_or_zero() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_dead_ephemeral_reuse_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");

        let mut b1 = MockBridge::start(424242, "headless", "tok_ephemeral_dead_reuse_1");
        write_instance_file(&inst, b1.port, b1.token, 424242);
        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b1.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b1.token));
        b1.stop_and_join();

        // Case A: dead P1 with a replacement bridge alive on P2 in instance.json.
        let mut b2 = MockBridge::start(434343, "headless", "tok_ephemeral_dead_reuse_2");
        write_instance_file(&inst, b2.port, b2.token, 434343);
        assert!(
            mgr.try_reuse_existing_instance().unwrap(),
            "dead ephemeral port must reset and adopt the replacement bridge on P2"
        );
        assert_eq!(mgr.active_port, b2.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b2.token));
        b2.stop_and_join();

        // Case B: dead ephemeral port with no replacement alive resets to port 0.
        let mut b3 = MockBridge::start(444444, "headless", "tok_ephemeral_dead_reuse_3");
        write_instance_file(&inst, b3.port, b3.token, 444444);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b3.port);
        b3.stop_and_join();
        assert!(
            !mgr.try_reuse_existing_instance().unwrap(),
            "dead ephemeral port with no live replacement must report no reuse"
        );
        assert!(
            mgr.active_token.is_none(),
            "dead ephemeral port must clear the stale active_token"
        );
        assert_eq!(
            mgr.active_port, 0,
            "dead ephemeral port must reset active_port to 0"
        );
        let cmd = mgr.build_bridge_command(Path::new("blender"), true, false, None);
        let args: Vec<String> = cmd
            .get_args()
            .map(|a| a.to_string_lossy().into_owned())
            .collect();
        let idx = args.iter().position(|a| a == "--port").expect("--port arg");
        assert_eq!(
            args[idx + 1],
            "0",
            "relaunch after a dead ephemeral port must pass --port 0, got args {:?}",
            args
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_connect_omitted_port_recovers_from_dead_ephemeral_port() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_connect_dead_ephemeral_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");

        let mut b1 = MockBridge::start(424242, "gui", "tok_connect_dead_ephemeral_1");
        write_instance_file(&inst, b1.port, b1.token, 424242);
        let mut cfg = Config::from_lookup(|_| None);
        cfg.host = "127.0.0.1".to_string();
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b1.port);
        b1.stop_and_join();

        let mut b2 = MockBridge::start(434343, "gui", "tok_connect_dead_ephemeral_2");
        write_instance_file(&inst, b2.port, b2.token, 434343);
        let res = mgr
            .handle_session_tool(&json!({"action": "connect"}))
            .expect("connect with omitted port must recover from a dead ephemeral port");
        assert_eq!(res["connected"], true);
        assert_eq!(res["port"], b2.port);
        assert_eq!(mgr.active_port, b2.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b2.token));
        b2.stop_and_join();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_connect_omitted_port_failure_preserves_live_ephemeral_session() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_connect_transactional_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");

        let mut b1 = MockBridge::start(424242, "headless", "tok_live_ephemeral_1");
        write_instance_file(&inst, b1.port, b1.token, 424242);
        let mut cfg = Config::from_lookup(|_| None);
        cfg.host = "127.0.0.1".to_string();
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        assert!(mgr.try_reuse_existing_instance().unwrap());
        assert_eq!(mgr.active_port, b1.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b1.token));

        let err = mgr
            .handle_session_tool(&json!({"action": "connect", "token": "wrong_token"}))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::Unauthorized);
        assert_eq!(mgr.active_port, b1.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b1.token));

        let err = mgr
            .handle_session_tool(&json!({"action": "connect", "token": 123}))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::InvalidParams);
        assert_eq!(mgr.active_port, b1.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b1.token));

        let mut b2 = MockBridge::start(434343, "gui", "tok_dead_ephemeral_2");
        let dead_p2 = b2.port;
        b2.stop_and_join();
        write_instance_file(&inst, dead_p2, "tok_dead_ephemeral_2", 434343);
        let err = mgr
            .handle_session_tool(&json!({"action": "connect"}))
            .unwrap_err();
        assert!(matches!(err.code, ErrorCode::IoError | ErrorCode::Timeout));
        assert_eq!(mgr.active_port, b1.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b1.token));

        std::fs::remove_file(&inst).unwrap();
        let err = mgr
            .handle_session_tool(&json!({"action": "connect"}))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::NotFound);
        assert_eq!(mgr.active_port, b1.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b1.token));

        let st = mgr.status_payload().unwrap();
        assert_eq!(st["connected"], true);
        assert_eq!(st["port"], b1.port);

        b1.stop_and_join();
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_connect_omitted_port_discovers_ephemeral_port_from_instance_json() {
        let root = std::env::temp_dir().join(format!(
            "mcp_port0_connect_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");
        let mut b = MockBridge::start(424242, "gui", "tok_connect_discover");
        write_instance_file(&inst, b.port, b.token, 424242);

        let mut cfg = Config::from_lookup(|_| None);
        cfg.host = "127.0.0.1".to_string();
        cfg.port = 0;
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::None;
        let mut mgr = SessionManager::new(cfg);
        let res = mgr
            .handle_session_tool(&json!({"action": "connect"}))
            .unwrap();
        assert_eq!(res["connected"], true);
        assert_eq!(res["port"], b.port);
        assert_eq!(mgr.active_port, b.port);
        assert_eq!(mgr.active_token.as_deref(), Some(b.token));
        b.stop_and_join();

        let mut cfg_missing = Config::from_lookup(|_| None);
        cfg_missing.port = 0;
        cfg_missing.instance_file = root.join("missing.json");
        cfg_missing.auto_launch = AutoLaunchMode::None;
        let mut mgr_missing = SessionManager::new(cfg_missing);
        let err = mgr_missing
            .handle_session_tool(&json!({"action": "connect"}))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::NotFound);

        let zero_inst = root.join("zero.json");
        write_instance_file(&zero_inst, 0, "tok_zero_connect", 424242);
        let mut cfg_zero = Config::from_lookup(|_| None);
        cfg_zero.port = 0;
        cfg_zero.instance_file = zero_inst;
        cfg_zero.auto_launch = AutoLaunchMode::None;
        let mut mgr_zero = SessionManager::new(cfg_zero);
        let err = mgr_zero
            .handle_session_tool(&json!({"action": "connect"}))
            .unwrap_err();
        assert_eq!(err.code, ErrorCode::NotFound);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn test_launch_gui_direct_exe_does_not_adopt_unrelated_bridge() {
        let mut b = MockBridge::start(424242, "gui", "tok_unrelated_gui");
        let root = std::env::temp_dir().join(format!(
            "mcp_gui_pid_filter_{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(&root).unwrap();
        let inst = root.join("instance.json");
        let fake = if cfg!(windows) {
            let path = root.join("fake_blender.cmd");
            std::fs::write(&path, "@echo off\r\nping -n 2 127.0.0.1 >nul\r\n").unwrap();
            path
        } else {
            let path = root.join("fake_blender.sh");
            std::fs::write(&path, "#!/bin/sh\nsleep 2\n").unwrap();
            #[cfg(unix)]
            {
                use std::os::unix::fs::PermissionsExt;
                let mut perms = std::fs::metadata(&path).unwrap().permissions();
                perms.set_mode(0o755);
                std::fs::set_permissions(&path, perms).unwrap();
            }
            path
        };
        let mut cfg = Config::from_lookup(|_| None);
        cfg.port = 0;
        cfg.host = "127.0.0.1".to_string();
        cfg.instance_file = inst.clone();
        cfg.token_override = None;
        cfg.auto_launch = AutoLaunchMode::Gui;
        cfg.startup_timeout_ms = 300;
        cfg.blender_executable = fake;
        cfg.blender_launcher = None;
        cfg.bridge_script = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .join("python")
            .join("blender_mcp_bridge.py");
        let mut mgr = SessionManager::new(cfg);
        let inst_for_thread = inst.clone();
        let port = b.port;
        let token = b.token.to_string();
        let writer = std::thread::spawn(move || {
            std::thread::sleep(Duration::from_millis(60));
            write_instance_file(&inst_for_thread, port, &token, 424242);
        });
        let err = mgr.launch_gui(false).unwrap_err();
        writer.join().unwrap();
        assert_eq!(
            err.code,
            ErrorCode::Timeout,
            "direct-exe launch_gui must only adopt its own child pid, got {:?}",
            err
        );
        assert_eq!(mgr.active_port, 0);
        assert_eq!(
            b.connections(),
            0,
            "launch_gui must not probe an unrelated bridge with mismatched pid"
        );
        b.stop_and_join();
        let _ = std::fs::remove_dir_all(&root);
    }
}
