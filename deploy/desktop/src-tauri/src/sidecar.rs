use rand::RngCore;
use serde::Serialize;
use std::fs;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{SocketAddr, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};
use tauri::Manager;

#[cfg(target_os = "windows")]
use std::os::windows::process::CommandExt;

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct BootstrapConfig {
    pub base_url: String,
    pub admin_token: String,
    pub version: String,
    pub platform: String,
    pub attached: bool,
}

struct RunningChild {
    child: Child,
    _stdin: Option<ChildStdin>,
}

pub struct SidecarState {
    config: Mutex<Option<BootstrapConfig>>,
    child: Mutex<Option<RunningChild>>,
    shutting_down: AtomicBool,
    watchdog_running: AtomicBool,
    session_admin_token: String,
}

impl SidecarState {
    pub fn new() -> Self {
        let mut bytes = [0u8; 24];
        rand::thread_rng().fill_bytes(&mut bytes);
        let tok: String = bytes.iter().map(|b| format!("{:02x}", b)).collect();
        Self {
            config: Mutex::new(None),
            child: Mutex::new(None),
            shutting_down: AtomicBool::new(false),
            watchdog_running: AtomicBool::new(false),
            session_admin_token: format!("adm_{tok}"),
        }
    }

    pub fn get_bootstrap(&self) -> Result<BootstrapConfig, String> {
        let guard = self.config.lock().map_err(|e| e.to_string())?;
        guard
            .clone()
            .ok_or_else(|| "Sidecar is still initializing".to_string())
    }

    pub fn start_or_attach(&self, app: &tauri::AppHandle) -> Result<BootstrapConfig, String> {
        // 1. Check existing daemon.json first (CLI vs Desktop single-instance attach)
        if let Some(attached) = try_attach_existing_daemon() {
            if let Ok(mut g) = self.config.lock() {
                *g = Some(attached.clone());
            }
            return Ok(attached);
        }

        // 2. Locate bundled --onedir engine or dev fallback
        let (cmd, base_args, shim_target) = resolve_engine_binary(app);
        if let Some(ref exe_path) = shim_target {
            #[cfg(target_os = "windows")]
            {
                if let Some(bin_dir) = windows_shim_bin_dir() {
                    let _ = cleanup_stale_upgrade_gate_in(&bin_dir, is_windows_pid_alive);
                }
                cleanup_quarantine_dir(exe_path);
            }
            let _ = ensure_stable_shim(exe_path);
        }

        let cfg = self.spawn_once(&cmd, &base_args)?;
        if let Ok(mut g) = self.config.lock() {
            *g = Some(cfg.clone());
        }
        Ok(cfg)
    }

    fn spawn_once(&self, cmd: &str, base_args: &[String]) -> Result<BootstrapConfig, String> {
        let mut command = Command::new(cmd);
        command
            .args(base_args)
            .args(["ui", "--no-browser", "--port", "0", "--sidecar", "--watch-stdin-eof"])
            .env("WCTX_ADMIN_TOKEN", &self.session_admin_token)
            .env("WCTX_DESKTOP_WATCHER", "1")
            .env("PYTHONUTF8", "1")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit());

        #[cfg(target_os = "windows")]
        {
            const CREATE_NO_WINDOW: u32 = 0x0800_0000;
            command.creation_flags(CREATE_NO_WINDOW);
        }

        let mut child = command
            .spawn()
            .map_err(|e| format!("Failed to spawn wiki-context engine ({cmd}): {e}"))?;

        let stdin = child.stdin.take();
        let stdout = child
            .stdout
            .take()
            .ok_or_else(|| "Failed to capture engine stdout".to_string())?;

        let mut reader = BufReader::new(stdout);
        let deadline = Instant::now() + Duration::from_secs(15);
        let mut ready_port: Option<u16> = None;
        let mut ready_pid: Option<u32> = None;

        while Instant::now() < deadline {
            let mut line = String::new();
            match reader.read_line(&mut line) {
                Ok(0) => break,
                Ok(_) => {
                    let trimmed = line.trim();
                    if let Some(rest) = trimmed.strip_prefix("WCTX_READY ") {
                        let parts: Vec<&str> = rest.split_whitespace().collect();
                        if let Some(p_str) = parts.first() {
                            if let Ok(p) = p_str.parse::<u16>() {
                                ready_port = Some(p);
                                ready_pid = parts.get(1).and_then(|s| s.parse::<u32>().ok());
                                break;
                            }
                        }
                    }
                }
                Err(e) => return Err(format!("Error reading sidecar handshake: {e}")),
            }
        }

        let port = ready_port.ok_or_else(|| "Timed out waiting for WCTX_READY handshake".to_string())?;
        let spawned_pid = child.id();

        // Drain stdout in background so child never blocks on pipe buffer
        std::thread::spawn(move || {
            let mut sink = String::new();
            while reader.read_line(&mut sink).unwrap_or(0) > 0 {
                sink.clear();
            }
        });

        // If console.py attached to an already-running daemon on another PID, fetch its live csrfToken
        if let Some(rpid) = ready_pid {
            if rpid != spawned_pid {
                if let Some(attached_cfg) = fetch_daemon_bootstrap(port) {
                    return Ok(attached_cfg);
                }
            }
        }

        if let Ok(mut cg) = self.child.lock() {
            *cg = Some(RunningChild {
                child,
                _stdin: stdin,
            });
        }

        Ok(BootstrapConfig {
            base_url: format!("http://127.0.0.1:{port}"),
            admin_token: self.session_admin_token.clone(),
            version: env!("CARGO_PKG_VERSION").to_string(),
            platform: std::env::consts::OS.to_string(),
            attached: false,
        })
    }

    pub fn shutdown(&self) {
        self.shutting_down.store(true, Ordering::SeqCst);
        if let Ok(mut guard) = self.child.lock() {
            if let Some(mut rc) = guard.take() {
                // Dropping stdin closes the pipe -> Python --watch-stdin-eof exits cleanly in <300ms
                drop(rc._stdin.take());
                let deadline = Instant::now() + Duration::from_millis(900);
                while Instant::now() < deadline {
                    if let Ok(Some(_)) = rc.child.try_wait() {
                        return;
                    }
                    std::thread::sleep(Duration::from_millis(50));
                }
                let _ = rc.child.kill();
                let _ = rc.child.wait();
            }
        }
    }

    pub fn prepare_for_update(&self, app: &tauri::AppHandle) {
        #[cfg(target_os = "windows")]
        {
            let (_, _, shim_target) = resolve_engine_binary(app);
            if let Some(bin_dir) = windows_shim_bin_dir() {
                let _ = arm_upgrade_gate_in(
                    &bin_dir,
                    shim_target.as_deref(),
                    "launching",
                    std::process::id(),
                );
            }
            self.shutdown();
            stop_external_wctx_processes();
        }
        #[cfg(not(target_os = "windows"))]
        {
            let _ = app;
            self.shutdown();
        }
    }

    pub fn cancel_update_preparation(self: &Arc<Self>, app: &tauri::AppHandle) {
        #[cfg(target_os = "windows")]
        {
            if let Some(bin_dir) = windows_shim_bin_dir() {
                let _ = clear_upgrade_gate_in(&bin_dir);
            }
        }
        let was_down = self.shutting_down.swap(false, Ordering::SeqCst);
        let has_child = self
            .child
            .lock()
            .map(|g| g.is_some())
            .unwrap_or(false);
        if !has_child {
            let _ = self.start_or_attach(app);
        }
        if was_down {
            spawn_watchdog(Arc::clone(self), app.clone());
        }
    }

    pub fn is_shutting_down(&self) -> bool {
        self.shutting_down.load(Ordering::SeqCst)
    }
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn windows_shim_bin_dir_from(local_app: &Path) -> PathBuf {
    local_app.join("Programs").join("WikiContext").join("bin")
}

#[cfg(target_os = "windows")]
fn windows_shim_bin_dir() -> Option<PathBuf> {
    std::env::var_os("LOCALAPPDATA")
        .map(PathBuf::from)
        .or_else(|| user_home_dir().map(|h| h.join("AppData").join("Local")))
        .map(|local_app| windows_shim_bin_dir_from(&local_app))
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn upgrade_gate_path_in(bin_dir: &Path) -> PathBuf {
    bin_dir.join(".upgrading")
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn render_windows_shim(engine_exe: &Path) -> String {
    let lines = [
        "@echo off".to_string(),
        "rem wctx-shim-v2".to_string(),
        r#"if exist "%~dp0.upgrading" call :wctx_wait_upgrade"#.to_string(),
        format!("\"{}\" %*", engine_exe.display()),
        "exit /b %ERRORLEVEL%".to_string(),
        "".to_string(),
        ":wctx_wait_upgrade".to_string(),
        "setlocal EnableExtensions EnableDelayedExpansion".to_string(),
        r#"set "WCTX_GATE=%~dp0.upgrading""#.to_string(),
        "set /a WCTX_WAIT=0".to_string(),
        "set /a WCTX_STALE=0".to_string(),
        ":wctx_wait_loop".to_string(),
        r#"if not exist "!WCTX_GATE!" goto :wctx_wait_done"#.to_string(),
        "set /a WCTX_WAIT+=1".to_string(),
        "if !WCTX_WAIT! GTR 90 goto :wctx_wait_done".to_string(),
        r#"set "WCTX_PHASE=""#.to_string(),
        r#"set "WCTX_PID=""#.to_string(),
        "(".to_string(),
        r#"  for /f "usebackq tokens=1,* delims==" %%A in ("!WCTX_GATE!") do ("#.to_string(),
        r#"    if /i "%%A"=="PHASE" set "WCTX_PHASE=%%B""#.to_string(),
        r#"    if /i "%%A"=="PID" set "WCTX_PID=%%B""#.to_string(),
        "  )".to_string(),
        ") 2>nul".to_string(),
        r#"if not exist "!WCTX_GATE!" goto :wctx_wait_done"#.to_string(),
        r#"if /i "!WCTX_PHASE!"=="launching" ("#.to_string(),
        "  if !WCTX_WAIT! GEQ 20 (".to_string(),
        r#"    del /f /q "!WCTX_GATE!" <nul >nul 2>&1"#.to_string(),
        "    goto :wctx_wait_done".to_string(),
        "  )".to_string(),
        ") else if defined WCTX_PID (".to_string(),
        r#"  if exist "%SystemRoot%\System32\tasklist.exe" ("#.to_string(),
        "    set /a WCTX_MOD=WCTX_WAIT %% 3".to_string(),
        "    if !WCTX_STALE! GEQ 1 set /a WCTX_MOD=1".to_string(),
        "    if !WCTX_MOD! EQU 1 (".to_string(),
        r#"      set "WCTX_ALIVE=""#.to_string(),
        r#"      for /f "tokens=2 delims=," %%P in ('"%SystemRoot%\System32\tasklist.exe" /FI "PID eq !WCTX_PID!" /NH /FO CSV ^<nul 2^>nul') do ("#.to_string(),
        r#"        if "%%~P"=="!WCTX_PID!" set "WCTX_ALIVE=1""#.to_string(),
        "      )".to_string(),
        "      if not defined WCTX_ALIVE (".to_string(),
        "        set /a WCTX_STALE+=1".to_string(),
        "        if !WCTX_STALE! GEQ 2 (".to_string(),
        r#"          del /f /q "!WCTX_GATE!" <nul >nul 2>&1"#.to_string(),
        "          goto :wctx_wait_done".to_string(),
        "        )".to_string(),
        "      ) else (".to_string(),
        "        set /a WCTX_STALE=0".to_string(),
        "      )".to_string(),
        "    )".to_string(),
        "  )".to_string(),
        ")".to_string(),
        r#""%SystemRoot%\System32\PING.EXE" -n 2 127.0.0.1 <nul >nul 2>&1"#.to_string(),
        "goto :wctx_wait_loop".to_string(),
        ":wctx_wait_done".to_string(),
        "endlocal".to_string(),
        "exit /b 0".to_string(),
    ];
    format!("{}\r\n", lines.join("\r\n"))
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn parse_upgrade_gate(content: &str) -> (Option<String>, Option<u32>) {
    let mut phase = None;
    let mut pid = None;
    for raw in content.lines() {
        let line = raw.trim();
        if let Some((k, v)) = line.split_once('=') {
            let key = k.trim();
            let val = v.trim();
            if key.eq_ignore_ascii_case("PHASE") && !val.is_empty() {
                phase = Some(val.to_string());
            } else if key.eq_ignore_ascii_case("PID") && !val.is_empty() {
                pid = val.parse::<u32>().ok();
            }
        }
    }
    (phase, pid)
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn write_shim_if_changed(shim_path: &Path, content: &str) -> std::io::Result<bool> {
    if let Ok(existing) = fs::read_to_string(shim_path) {
        if existing == content {
            return Ok(false);
        }
    }
    if let Some(parent) = shim_path.parent() {
        fs::create_dir_all(parent)?;
    }
    fs::write(shim_path, content)?;
    Ok(true)
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn arm_upgrade_gate_in(
    bin_dir: &Path,
    engine_exe: Option<&Path>,
    phase: &str,
    pid: u32,
) -> std::io::Result<()> {
    fs::create_dir_all(bin_dir)?;
    if let Some(exe) = engine_exe {
        let shim_path = bin_dir.join("wctx.cmd");
        let shim_content = render_windows_shim(exe);
        let _ = write_shim_if_changed(&shim_path, &shim_content)?;
    }
    let gate = upgrade_gate_path_in(bin_dir);
    let body = format!("PHASE={phase}\r\nPID={pid}\r\n");
    fs::write(&gate, body)
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn clear_upgrade_gate_in(bin_dir: &Path) -> std::io::Result<()> {
    let gate = upgrade_gate_path_in(bin_dir);
    match fs::remove_file(&gate) {
        Ok(()) => Ok(()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e),
    }
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn cleanup_stale_upgrade_gate_in(
    bin_dir: &Path,
    is_pid_alive: impl Fn(u32) -> bool,
) -> std::io::Result<bool> {
    let gate = upgrade_gate_path_in(bin_dir);
    let raw = match fs::read_to_string(&gate) {
        Ok(s) => s,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(_) => {
            clear_upgrade_gate_in(bin_dir)?;
            return Ok(true);
        }
    };
    let (phase, pid) = parse_upgrade_gate(&raw);
    let is_stale = match phase.as_deref() {
        None => true,
        Some(p) if p.eq_ignore_ascii_case("launching") => true,
        Some(_) => match pid {
            Some(id) if id > 0 => !is_pid_alive(id),
            _ => true,
        },
    };
    if is_stale {
        clear_upgrade_gate_in(bin_dir)?;
        return Ok(true);
    }
    Ok(false)
}

#[cfg(any(target_os = "windows", test))]
pub(crate) fn cleanup_quarantine_dir(engine_exe: &Path) {
    let Some(engine_dir) = engine_exe.parent() else {
        return;
    };
    let inst_dir = match engine_dir.parent() {
        Some(p) if p.file_name().and_then(|n| n.to_str()).map(|s| s.eq_ignore_ascii_case("resources")).unwrap_or(false) => {
            p.parent().unwrap_or(p)
        }
        Some(p) => p,
        None => engine_dir,
    };
    let qdir = inst_dir.join(".upgrade-quarantine");
    if !qdir.is_dir() {
        return;
    }
    if let Ok(entries) = fs::read_dir(&qdir) {
        for entry in entries.flatten() {
            let p = entry.path();
            if p.is_dir() {
                let _ = fs::remove_dir_all(&p);
            } else {
                let _ = fs::remove_file(&p);
            }
        }
    }
    let _ = fs::remove_dir(&qdir);
}

#[cfg(target_os = "windows")]
fn is_windows_pid_alive(pid: u32) -> bool {
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let mut cmd = Command::new("tasklist.exe");
    cmd.args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
        .stdin(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW);
    let Ok(out) = cmd.output() else {
        return false;
    };
    if !out.status.success() {
        return false;
    }
    let text = String::from_utf8_lossy(&out.stdout);
    let needle = format!("\"{pid}\"");
    text.lines().any(|line| {
        let mut fields = line.split(',');
        let _ = fields.next();
        fields.next().map(|f| f.trim() == needle).unwrap_or(false)
    })
}

#[cfg(target_os = "windows")]
fn stop_external_wctx_processes() {
    const CREATE_NO_WINDOW: u32 = 0x0800_0000;
    let _ = Command::new("taskkill.exe")
        .args(["/F", "/T", "/IM", "wctx.exe"])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .creation_flags(CREATE_NO_WINDOW)
        .status();
}

pub fn user_home_dir() -> Option<PathBuf> {
    #[cfg(target_os = "windows")]
    {
        std::env::var_os("USERPROFILE").map(PathBuf::from)
    }
    #[cfg(not(target_os = "windows"))]
    {
        std::env::var_os("HOME").map(PathBuf::from)
    }
}

pub fn wctx_config_dir() -> Option<PathBuf> {
    if let Ok(over) = std::env::var("WCTX_HOME") {
        if !over.trim().is_empty() {
            return Some(PathBuf::from(over.trim()));
        }
    }
    user_home_dir().map(|h| h.join(".wiki-context"))
}

fn fetch_daemon_bootstrap(port: u16) -> Option<BootstrapConfig> {
    if port == 0 {
        return None;
    }
    let body = http_request(port, "GET", "/api/bootstrap", None, None).ok()?;
    let boot: serde_json::Value = serde_json::from_str(&body).ok()?;
    let csrf = boot.get("csrfToken")?.as_str()?.to_string();
    let ver = boot
        .get("version")
        .and_then(|x| x.as_str())
        .unwrap_or(env!("CARGO_PKG_VERSION"))
        .to_string();

    Some(BootstrapConfig {
        base_url: format!("http://127.0.0.1:{port}"),
        admin_token: csrf,
        version: ver,
        platform: std::env::consts::OS.to_string(),
        attached: true,
    })
}

fn try_attach_existing_daemon() -> Option<BootstrapConfig> {
    let cfg_dir = wctx_config_dir()?;
    let dfile = cfg_dir.join("daemon.json");
    let raw = fs::read_to_string(&dfile).ok()?;
    let v: serde_json::Value = serde_json::from_str(&raw).ok()?;
    let port = v.get("port")?.as_u64()? as u16;
    fetch_daemon_bootstrap(port)
}

fn normalize_local_path(p: PathBuf) -> PathBuf {
    #[cfg(target_os = "windows")]
    {
        let s = p.to_string_lossy();
        if let Some(unc) = s.strip_prefix(r"\\?\UNC\") {
            return PathBuf::from(format!(r"\\{unc}"));
        }
        if let Some(stripped) = s.strip_prefix(r"\\?\") {
            return PathBuf::from(stripped);
        }
    }
    p
}

fn resolve_engine_binary(app: &tauri::AppHandle) -> (String, Vec<String>, Option<PathBuf>) {
    let exe_name = if cfg!(target_os = "windows") {
        "wctx.exe"
    } else {
        "wctx"
    };

    if let Ok(res_dir) = app.path().resource_dir() {
        for cand in [
            res_dir.join("resources").join("engine").join(exe_name),
            res_dir.join("engine").join(exe_name),
        ] {
            if cand.is_file() {
                let clean = normalize_local_path(cand);
                return (clean.to_string_lossy().to_string(), vec![], Some(clean));
            }
        }
    }

    // Dev fallback: look for `wctx` in PATH or standard Homebrew paths, then python3 -m wiki_context
    for cand in ["/opt/homebrew/bin/wctx", "/usr/local/bin/wctx"] {
        let p = Path::new(cand);
        if p.is_file() {
            return (cand.to_string(), vec![], None);
        }
    }
    if cfg!(target_os = "windows") {
        return ("python".to_string(), vec!["-m".into(), "wiki_context".into()], None);
    }
    ("python3".to_string(), vec!["-m".into(), "wiki_context".into()], None)
}

fn ensure_stable_shim(engine_exe: &Path) -> std::io::Result<()> {
    #[cfg(target_os = "windows")]
    {
        let bin_dir = windows_shim_bin_dir()
            .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::NotFound, "LOCALAPPDATA"))?;
        fs::create_dir_all(&bin_dir)?;
        let shim = bin_dir.join("wctx.cmd");
        let content = render_windows_shim(engine_exe);
        let _ = write_shim_if_changed(&shim, &content)?;
        Ok(())
    }
    #[cfg(not(target_os = "windows"))]
    {
        use std::os::unix::fs::PermissionsExt;
        let home = user_home_dir()
            .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::NotFound, "HOME"))?;
        let bin_dir = home.join(".local").join("bin");
        fs::create_dir_all(&bin_dir)?;
        let shim = bin_dir.join("wctx");
        let escaped = engine_exe.display().to_string().replace('\'', "'\\''");
        let content = format!("#!/bin/sh\nexec '{}' \"$@\"\n", escaped);
        fs::write(&shim, content)?;
        fs::set_permissions(&shim, fs::Permissions::from_mode(0o755))?;
        Ok(())
    }
}

pub fn http_request(
    port: u16,
    method: &str,
    path: &str,
    token: Option<&str>,
    json_body: Option<&str>,
) -> Result<String, String> {
    let addr: SocketAddr = format!("127.0.0.1:{port}").parse().map_err(|e| format!("{e}"))?;
    let mut stream =
        TcpStream::connect_timeout(&addr, Duration::from_secs(2)).map_err(|e| format!("{e}"))?;
    let _ = stream.set_read_timeout(Some(Duration::from_secs(3)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(2)));

    let body_bytes = json_body.unwrap_or("").as_bytes();
    let mut req = format!(
        "{method} {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n"
    );
    if let Some(tok) = token {
        if tok.starts_with("adm_") {
            req.push_str(&format!("X-WCTX-Admin-Token: {tok}\r\n"));
        } else {
            req.push_str(&format!("X-WCTX-CSRF: {tok}\r\n"));
        }
    }
    if json_body.is_some() {
        req.push_str("Content-Type: application/json\r\n");
        req.push_str(&format!("Content-Length: {}\r\n", body_bytes.len()));
    }
    req.push_str("\r\n");

    stream.write_all(req.as_bytes()).map_err(|e| format!("{e}"))?;
    if !body_bytes.is_empty() {
        stream.write_all(body_bytes).map_err(|e| format!("{e}"))?;
    }
    stream.flush().map_err(|e| format!("{e}"))?;

    let mut raw = String::new();
    stream.read_to_string(&mut raw).map_err(|e| format!("{e}"))?;
    if let Some((_hdr, body)) = raw.split_once("\r\n\r\n") {
        Ok(body.to_string())
    } else {
        Ok(raw)
    }
}

pub fn spawn_watchdog(state: Arc<SidecarState>, app: tauri::AppHandle) {
    if state
        .watchdog_running
        .compare_exchange(false, true, Ordering::SeqCst, Ordering::SeqCst)
        .is_err()
    {
        return;
    }
    std::thread::spawn(move || {
        let mut restarts = 0u32;
        loop {
            std::thread::sleep(Duration::from_secs(2));
            if state.is_shutting_down() {
                break;
            }
            let exited = {
                if let Ok(mut guard) = state.child.lock() {
                    if let Some(ref mut rc) = *guard {
                        matches!(rc.child.try_wait(), Ok(Some(_)))
                    } else {
                        false
                    }
                } else {
                    false
                }
            };
            if exited && !state.is_shutting_down() && restarts < 3 {
                restarts += 1;
                std::thread::sleep(Duration::from_millis(400 * u64::from(restarts)));
                let _ = state.start_or_attach(&app);
            }
        }
        state.watchdog_running.store(false, Ordering::SeqCst);
    });
}

#[cfg(test)]
mod tests {
    use super::{
        arm_upgrade_gate_in, cleanup_quarantine_dir, cleanup_stale_upgrade_gate_in,
        clear_upgrade_gate_in, parse_upgrade_gate, render_windows_shim, upgrade_gate_path_in,
        windows_shim_bin_dir_from, write_shim_if_changed,
    };
    use std::fs;
    use std::path::{Path, PathBuf};
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_dir(prefix: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let tid = format!("{:?}", std::thread::current().id());
        let clean_tid: String = tid.chars().filter(|c| c.is_ascii_alphanumeric()).collect();
        let dir = std::env::temp_dir().join(format!("{prefix}-{nanos}-{clean_tid}"));
        fs::create_dir_all(&dir).expect("mkdir");
        dir
    }

    #[test]
    fn windows_shim_template_enforces_batch_invariants() {
        let exe = Path::new(r"C:\Users\Alice\AppData\Local\wiki-context\resources\engine\wctx.exe");
        let shim = render_windows_shim(exe);
        assert!(shim.contains("\r\n"));
        assert!(shim.ends_with("\r\n"));
        for line in shim.split("\r\n") {
            assert!(!line.contains('\n') && !line.contains('\r'));
        }
        assert!(shim.starts_with("@echo off\r\nrem wctx-shim-v2\r\n"));

        let args_pos = shim.find("\"%*\"").or_else(|| shim.find(" %*")).expect("%* line");
        let delayed_pos = shim.find("EnableDelayedExpansion").expect("delayed expansion");
        assert!(args_pos < delayed_pos, "%* must appear outside EnableDelayedExpansion");

        let lower = shim.to_ascii_lowercase();
        assert!(!lower.contains("timeout "));
        assert!(!lower.contains("timeout.exe"));
        assert!(lower.contains(r#"tasklist.exe" /fi "pid eq !wctx_pid!" /nh /fo csv ^<nul 2^>nul"#));
        assert!(lower.contains(r#"ping.exe" -n 2 127.0.0.1 <nul >nul 2>&1"#));
    }

    #[test]
    fn write_shim_if_changed_is_idempotent() {
        let dir = make_temp_dir("wctx-shim-idem");
        let shim_path = dir.join("wctx.cmd");
        let content = render_windows_shim(Path::new(r"C:\App\resources\engine\wctx.exe"));
        assert!(write_shim_if_changed(&shim_path, &content).expect("first write"));
        assert!(!write_shim_if_changed(&shim_path, &content).expect("second write"));
        assert!(write_shim_if_changed(&shim_path, "changed\r\n").expect("update write"));
        let _ = fs::remove_dir_all(&dir);
    }

    #[test]
    fn upgrade_gate_arm_parse_and_clear_roundtrip() {
        let local_app = make_temp_dir("wctx-gate-rt");
        let bin_dir = windows_shim_bin_dir_from(&local_app);
        let exe = Path::new(r"C:\App\resources\engine\wctx.exe");
        arm_upgrade_gate_in(&bin_dir, Some(exe), "installing", 4321).expect("arm");
        assert!(bin_dir.join("wctx.cmd").is_file());
        let gate_path = upgrade_gate_path_in(&bin_dir);
        let raw = fs::read_to_string(&gate_path).expect("read gate");
        let (phase, pid) = parse_upgrade_gate(&raw);
        assert_eq!(phase.as_deref(), Some("installing"));
        assert_eq!(pid, Some(4321));

        clear_upgrade_gate_in(&bin_dir).expect("clear");
        assert!(!gate_path.exists());
        clear_upgrade_gate_in(&bin_dir).expect("double clear ok");
        let _ = fs::remove_dir_all(&local_app);
    }

    #[test]
    fn cleanup_stale_upgrade_gate_handles_all_states() {
        let bin_dir = make_temp_dir("wctx-gate-stale");
        let gate = upgrade_gate_path_in(&bin_dir);

        // launching phase is always stale on desktop start
        arm_upgrade_gate_in(&bin_dir, None, "launching", 100).expect("arm launching");
        assert!(cleanup_stale_upgrade_gate_in(&bin_dir, |_| true).expect("clean launching"));
        assert!(!gate.exists());

        // installing with dead PID is stale
        arm_upgrade_gate_in(&bin_dir, None, "installing", 200).expect("arm dead");
        assert!(cleanup_stale_upgrade_gate_in(&bin_dir, |_| false).expect("clean dead"));
        assert!(!gate.exists());

        // installing with live PID is preserved
        arm_upgrade_gate_in(&bin_dir, None, "installing", 300).expect("arm live");
        assert!(!cleanup_stale_upgrade_gate_in(&bin_dir, |p| p == 300).expect("keep live"));
        assert!(gate.exists());

        // malformed gate is cleaned up
        fs::write(&gate, "garbage\r\n").expect("write bad");
        assert!(cleanup_stale_upgrade_gate_in(&bin_dir, |_| true).expect("clean bad"));
        assert!(!gate.exists());

        let _ = fs::remove_dir_all(&bin_dir);
    }

    #[test]
    fn cleanup_quarantine_dir_leaves_engine_untouched() {
        let inst_dir = make_temp_dir("wctx-quarantine");
        let engine_dir = inst_dir.join("resources").join("engine");
        let qdir = inst_dir.join(".upgrade-quarantine");
        fs::create_dir_all(&engine_dir).expect("mkdir engine");
        fs::create_dir_all(&qdir).expect("mkdir quarantine");
        let engine_exe = engine_dir.join("wctx.exe");
        fs::write(&engine_exe, b"exe").expect("write exe");
        fs::write(qdir.join("VCRUNTIME140.dll.123.1.old"), b"old").expect("write old dll");

        cleanup_quarantine_dir(&engine_exe);
        assert!(!qdir.exists());
        assert!(engine_exe.is_file());
        let _ = fs::remove_dir_all(&inst_dir);
    }
}
