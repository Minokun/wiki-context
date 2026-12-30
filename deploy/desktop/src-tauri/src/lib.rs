mod sidecar;
mod tray;
mod watcher;

use serde::Serialize;
use sidecar::{spawn_watchdog, BootstrapConfig, SidecarState};
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use tauri::{Emitter, Manager, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_autostart::MacosLauncher;
use tauri_plugin_dialog::DialogExt;

const MAX_EXPORT_REPORT_BYTES: usize = 16 * 1024 * 1024;
const MAX_IMA_SCHEME_URL_LEN: usize = 4096;

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct ImaAuthCredentialsEvent {
    client_id: String,
    api_key: String,
}

fn validate_ima_scheme_url(url: &tauri::Url) -> Result<String, String> {
    if !url.scheme().eq_ignore_ascii_case("imacopilot") {
        return Err(format!("不支持的协议: {}", url.scheme()));
    }
    let raw = url.as_str();
    if raw.is_empty() || raw.len() > MAX_IMA_SCHEME_URL_LEN {
        return Err("ima 协议链接长度无效".to_string());
    }
    if raw.bytes().any(|b| b < 0x20 || b == 0x7f) {
        return Err("ima 协议链接包含非法控制字符".to_string());
    }
    Ok(raw.to_string())
}

fn open_external_ima_scheme(url: &tauri::Url) -> Result<(), String> {
    let raw = validate_ima_scheme_url(url)?;
    #[cfg(target_os = "macos")]
    let status = std::process::Command::new("open").arg(&raw).spawn();
    #[cfg(target_os = "windows")]
    let status = std::process::Command::new("rundll32.exe")
        .arg("url.dll,FileProtocolHandler")
        .arg(&raw)
        .spawn();
    #[cfg(all(unix, not(target_os = "macos")))]
    let status = std::process::Command::new("xdg-open").arg(&raw).spawn();

    status
        .map(|_| ())
        .map_err(|e| format!("无法唤起腾讯 ima 客户端: {e}"))
}

const IMA_AUTH_HELPER_SCRIPT: &str = r##"
(function() {
  if (window.__WCTX_IMA_HELPER_INIT__) return;
  window.__WCTX_IMA_HELPER_INIT__ = true;
  if (!/ima\.qq\.com$/i.test(window.location.hostname || "")) return;

  var captured = { clientId: "", apiKey: "" };
  var userEdited = { clientId: false, apiKey: false };
  var origWrite = navigator.clipboard && navigator.clipboard.writeText
    ? navigator.clipboard.writeText.bind(navigator.clipboard)
    : null;

  function looksLikeSecret(s) {
    return typeof s === "string" && /^[A-Za-z0-9_\-]{12,128}$/.test(s.trim());
  }

  function assignIfPlausible(val, hint) {
    var v = String(val || "").trim();
    if (!looksLikeSecret(v)) return;
    var h = String(hint || "").toLowerCase();
    if (h.indexOf("client") !== -1 || h.indexOf("appid") !== -1) {
      captured.clientId = v;
    } else if (h.indexOf("key") !== -1 || h.indexOf("secret") !== -1 || h.indexOf("token") !== -1) {
      captured.apiKey = v;
    } else if (!captured.clientId) {
      captured.clientId = v;
    } else if (v !== captured.clientId) {
      captured.apiKey = v;
    }
    renderBar();
  }

  if (origWrite) {
    try {
      navigator.clipboard.writeText = function(text) {
        try { assignIfPlausible(text, document.activeElement ? document.activeElement.textContent : ""); } catch (_) {}
        return origWrite(text);
      };
    } catch (_) {}
  }

  function scanDom() {
    try {
      var text = (document.body && document.body.innerText) || "";
      var cidMatch = text.match(/Client\s*ID\s*[:：]?\s*([A-Za-z0-9_\-]{10,80})/i);
      if (cidMatch && cidMatch[1] && !captured.clientId) {
        captured.clientId = cidMatch[1].trim();
      }
      var keyMatch = text.match(/API\s*Key\s*[:：]?\s*([A-Za-z0-9_\-]{16,128})/i);
      if (keyMatch && keyMatch[1] && !captured.apiKey) {
        captured.apiKey = keyMatch[1].trim();
      }
      var inputs = document.querySelectorAll("input, code, pre");
      for (var i = 0; i < inputs.length; i++) {
        var el = inputs[i];
        if (el.closest && el.closest("#wctx-ima-helper-bar")) continue;
        var val = (el.value || el.textContent || "").trim();
        if (!looksLikeSecret(val)) continue;
        var ctx = ((el.placeholder || "") + " " + (el.getAttribute("aria-label") || "") + " " + (el.parentElement ? el.parentElement.innerText : "")).slice(0, 120);
        if (/client\s*id/i.test(ctx) && !captured.clientId) captured.clientId = val;
        if (/api\s*key/i.test(ctx) && !captured.apiKey && val !== captured.clientId) captured.apiKey = val;
      }
      renderBar();
    } catch (_) {}
  }

  function parseLabeledCredentials(raw) {
    var text = String(raw || "");
    if (!text) return null;
    var cidMatch = text.match(/(?:Client\s*ID|ima-openapi-clientid)\s*[:：]\s*["']?([^\s"']{4,})["']?/i);
    var keyMatch = text.match(/(?:API\s*Key|ima-openapi-apikey)\s*[:：]\s*["']?([^\s"']{4,})["']?/i);
    if (!cidMatch && !keyMatch) return null;
    return {
      clientId: cidMatch && cidMatch[1] ? cidMatch[1].trim() : "",
      apiKey: keyMatch && keyMatch[1] ? keyMatch[1].trim() : ""
    };
  }

  function applyPastedCredentials(e) {
    var raw = e && e.clipboardData ? e.clipboardData.getData("text/plain") : "";
    var parsed = parseLabeledCredentials(raw);
    if (!parsed) return;
    if (e && e.preventDefault) e.preventDefault();
    var cidEl = document.getElementById("wctx-ima-cid");
    var keyEl = document.getElementById("wctx-ima-key");
    if (parsed.clientId) {
      captured.clientId = parsed.clientId;
      userEdited.clientId = true;
      if (cidEl) cidEl.value = parsed.clientId;
    }
    if (parsed.apiKey) {
      captured.apiKey = parsed.apiKey;
      userEdited.apiKey = true;
      if (keyEl) keyEl.value = parsed.apiKey;
    }
    renderBar();
  }

  function launchImaDesktopClient() {
    var target = "https://ima.qq.com/agent-interface?launchChannel=10000162";
    window.location.href = "imacopilot://open?url=" + target + "&opentab=" + encodeURIComponent(target) + "&launchChannel=10000162";
  }

  function sendBack() {
    var cidInput = document.getElementById("wctx-ima-cid");
    var keyInput = document.getElementById("wctx-ima-key");
    var cid = (cidInput && cidInput.value ? cidInput.value : captured.clientId).trim();
    var key = (keyInput && keyInput.value ? keyInput.value : captured.apiKey).trim();
    if (!cid || !key) {
      alert("请先在页面中点击「获取API Key」唤起腾讯 ima 客户端生成密钥，再将复制的凭证粘贴到下方助手输入框。");
      return;
    }
    window.location.href = "https://wctx-ima-callback.localhost/?client_id=" + encodeURIComponent(cid) + "&api_key=" + encodeURIComponent(key);
  }

  function renderBar() {
    if (!document.body) return;
    var bar = document.getElementById("wctx-ima-helper-bar");
    if (!bar) {
      bar = document.createElement("div");
      bar.id = "wctx-ima-helper-bar";
      bar.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;width:336px;background:#0f172a;color:#f8fafc;border:1px solid #334155;border-radius:12px;padding:12px;box-shadow:0 12px 32px rgba(0,0,0,.35);font:12px/1.4 -apple-system,BlinkMacSystemFont,sans-serif;";
      bar.innerHTML =
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-weight:700;">' +
        '<span>wiki-context ima 授权助手</span>' +
        '<span id="wctx-ima-status" style="font-size:11px;color:#38bdf8;">等待唤起 ima 生成密钥</span>' +
        '</div>' +
        '<div style="display:flex;flex-direction:column;gap:6px;">' +
        '<input id="wctx-ima-cid" placeholder="Client ID（可直接粘贴「一键复制」全文）" style="width:100%;box-sizing:border-box;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#f8fafc;font-family:monospace;font-size:11px;" />' +
        '<input id="wctx-ima-key" type="password" placeholder="API Key（粘贴后自动拆分两项）" style="width:100%;box-sizing:border-box;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#f8fafc;font-family:monospace;font-size:11px;" />' +
        '<button id="wctx-ima-submit" type="button" style="padding:7px 10px;border:none;border-radius:8px;background:#2563eb;color:#fff;font-weight:600;cursor:pointer;">一键回传并保存到 wiki-context</button>' +
        '<button id="wctx-ima-launch" type="button" style="padding:6px 10px;border:1px solid #475569;border-radius:8px;background:#1e293b;color:#e2e8f0;font-weight:500;cursor:pointer;">唤起腾讯 ima 客户端</button>' +
        '</div>';
      document.body.appendChild(bar);
      document.getElementById("wctx-ima-submit").addEventListener("click", sendBack);
      document.getElementById("wctx-ima-launch").addEventListener("click", launchImaDesktopClient);
      document.getElementById("wctx-ima-cid").addEventListener("paste", applyPastedCredentials);
      document.getElementById("wctx-ima-key").addEventListener("paste", applyPastedCredentials);
      document.getElementById("wctx-ima-cid").addEventListener("input", function() {
        userEdited.clientId = true;
        renderBar();
      });
      document.getElementById("wctx-ima-key").addEventListener("input", function() {
        userEdited.apiKey = true;
        renderBar();
      });
    }
    var cidEl = document.getElementById("wctx-ima-cid");
    var keyEl = document.getElementById("wctx-ima-key");
    var stEl = document.getElementById("wctx-ima-status");
    if (cidEl && captured.clientId && !cidEl.value && !userEdited.clientId) cidEl.value = captured.clientId;
    if (keyEl && captured.apiKey && !keyEl.value && !userEdited.apiKey) keyEl.value = captured.apiKey;
    if (stEl) {
      var hasCid = Boolean((cidEl && cidEl.value) || captured.clientId);
      var hasKey = Boolean((keyEl && keyEl.value) || captured.apiKey);
      if (hasCid && hasKey) {
        stEl.textContent = "已捕获凭证，可一键回传";
        stEl.style.color = "#4ade80";
      } else if (hasCid || hasKey) {
        stEl.textContent = "已捕获部分，请补充另一项";
        stEl.style.color = "#fbbf24";
      }
    }
  }

  window.addEventListener("DOMContentLoaded", function() {
    renderBar();
    scanDom();
  });
  setInterval(function() {
    renderBar();
    scanDom();
  }, 1500);
})();
"##;

#[tauri::command]
async fn open_ima_auth_window(app: tauri::AppHandle) -> Result<(), String> {
    tauri::async_runtime::spawn_blocking(move || {
        let label = "ima-auth";
        if let Some(existing) = app.get_webview_window(label) {
            let _ = existing.show();
            let _ = existing.unminimize();
            let _ = existing.set_focus();
            return Ok(());
        }
        let target_url = tauri::Url::parse("https://ima.qq.com/agent-interface")
            .map_err(|e| format!("无效的 ima 授权地址: {e}"))?;
        let app_handle = app.clone();
        WebviewWindowBuilder::new(&app, label, WebviewUrl::External(target_url))
            .title("登录腾讯 ima 获取 API 凭证")
            .inner_size(1080.0, 780.0)
            .min_inner_size(760.0, 560.0)
            .center()
            .resizable(true)
            .initialization_script(IMA_AUTH_HELPER_SCRIPT)
            .on_navigation(move |url| {
                if url.host_str() == Some("wctx-ima-callback.localhost") {
                    let mut client_id = String::new();
                    let mut api_key = String::new();
                    for (k, v) in url.query_pairs() {
                        if k == "client_id" {
                            client_id = v.trim().to_string();
                        } else if k == "api_key" {
                            api_key = v.trim().to_string();
                        }
                    }
                    if !client_id.is_empty() && !api_key.is_empty() {
                        let _ = app_handle.emit(
                            "ima-auth-credentials",
                            ImaAuthCredentialsEvent { client_id, api_key },
                        );
                        if let Some(win) = app_handle.get_webview_window("ima-auth") {
                            let _ = win.close();
                        }
                    }
                    return false;
                }
                if url.scheme().eq_ignore_ascii_case("imacopilot") {
                    if let Err(err) = open_external_ima_scheme(url) {
                        eprintln!("[wiki-context] failed to launch ima scheme: {err}");
                    }
                    return false;
                }
                true
            })
            .build()
            .map(|_| ())
            .map_err(|e| format!("无法打开 ima 授权窗口: {e}"))
    })
    .await
    .map_err(|e| format!("无法打开 ima 授权窗口: {e}"))?
}

#[tauri::command]
fn get_bootstrap_config(state: tauri::State<'_, Arc<SidecarState>>) -> Result<BootstrapConfig, String> {
    state.get_bootstrap()
}

#[tauri::command]
fn prepare_for_update(app: tauri::AppHandle, state: tauri::State<'_, Arc<SidecarState>>) {
    state.prepare_for_update(&app);
}

#[tauri::command]
fn cancel_update_preparation(app: tauri::AppHandle, state: tauri::State<'_, Arc<SidecarState>>) {
    SidecarState::cancel_update_preparation(state.inner(), &app);
}

#[tauri::command]
async fn open_citation_window(
    app: tauri::AppHandle,
    label: String,
    title: String,
    url: String,
) -> Result<(), String> {
    let clean_label = label.trim().to_string();
    if !clean_label.starts_with("citation-")
        || clean_label.len() > 64
        || !clean_label
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
    {
        return Err("无效的原文窗口标识".to_string());
    }
    let clean_url = url.trim().to_string();
    if !clean_url.starts_with("index.html?view=citation")
        || clean_url.contains("..")
        || clean_url.contains('\n')
        || clean_url.contains('\r')
    {
        return Err("无效的原文窗口路径".to_string());
    }
    let safe_title: String = if title.trim().is_empty() {
        "原文查看".to_string()
    } else {
        title.trim().chars().take(100).collect()
    };
    tauri::async_runtime::spawn_blocking(move || {
        if let Some(existing) = app.get_webview_window(&clean_label) {
            let _ = existing.show();
            let _ = existing.unminimize();
            let _ = existing.set_focus();
            return Ok(());
        }
        WebviewWindowBuilder::new(&app, clean_label, WebviewUrl::App(clean_url.into()))
            .title(&safe_title)
            .inner_size(960.0, 760.0)
            .min_inner_size(640.0, 480.0)
            .center()
            .resizable(true)
            .build()
            .map(|_| ())
            .map_err(|e| format!("无法打开原文窗口: {e}"))
    })
    .await
    .map_err(|e| format!("无法打开原文窗口: {e}"))?
}

#[tauri::command]
fn open_directory(path: String) -> Result<(), String> {
    let trimmed = path.trim();
    if trimmed.is_empty() {
        return Err("目录路径不能为空".to_string());
    }
    let dir = std::path::PathBuf::from(trimmed);
    if !dir.is_dir() {
        return Err(format!("目录不存在或不可访问: {}", dir.display()));
    }
    #[cfg(target_os = "macos")]
    let status = std::process::Command::new("open").arg(&dir).spawn();
    #[cfg(target_os = "windows")]
    let status = std::process::Command::new("explorer").arg(&dir).spawn();
    #[cfg(all(unix, not(target_os = "macos")))]
    let status = std::process::Command::new("xdg-open").arg(&dir).spawn();

    status
        .map(|_| ())
        .map_err(|e| format!("无法打开目录 {}: {e}", dir.display()))
}

fn hex_val(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn decode_utf8_percent(raw: &str) -> String {
    let bytes = raw.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let (Some(hi), Some(lo)) = (hex_val(bytes[i + 1]), hex_val(bytes[i + 2])) {
                out.push((hi << 4) | lo);
                i += 3;
                continue;
            }
        }
        out.push(bytes[i]);
        i += 1;
    }
    String::from_utf8_lossy(&out).into_owned()
}

fn is_windows_reserved_name(stem: &str) -> bool {
    let head = stem.split('.').next().unwrap_or(stem);
    let upper = head.to_ascii_uppercase();
    matches!(
        upper.as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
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
    )
}

fn is_supported_export_ext(ext: &str) -> bool {
    ext.eq_ignore_ascii_case("md")
        || ext.eq_ignore_ascii_case("docx")
        || ext.eq_ignore_ascii_case("xlsx")
        || ext.eq_ignore_ascii_case("pptx")
}

fn export_filter_label(ext: &str) -> &'static str {
    match ext {
        "docx" => "Word 文档",
        "xlsx" => "Excel 工作簿",
        "pptx" => "PowerPoint 演示文稿",
        _ => "Markdown 文档",
    }
}

fn sanitize_export_filename(raw_name: &str, ext: &str) -> String {
    let decoded = decode_utf8_percent(raw_name);
    let mut stem = decoded.trim().to_string();
    if let Some((base, tail)) = stem.rsplit_once('.') {
        if is_supported_export_ext(tail) || tail.eq_ignore_ascii_case(ext) {
            stem = base.to_string();
        }
    }

    let mut cleaned = String::with_capacity(stem.len());
    let mut prev_dash = false;
    for ch in stem.chars() {
        let is_bad = ch.is_control()
            || matches!(ch, '/' | '\\' | ':' | '*' | '?' | '"' | '<' | '>' | '|');
        let mapped = if is_bad { '-' } else { ch };
        if mapped == '-' {
            if !prev_dash {
                cleaned.push('-');
            }
            prev_dash = true;
        } else {
            cleaned.push(mapped);
            prev_dash = false;
        }
    }

    let trimmed = cleaned.trim_matches(|c: char| matches!(c, '.' | '-' | '_' | ' '));
    let prefixed = if !trimmed.is_empty() && is_windows_reserved_name(trimmed) {
        format!("report-{trimmed}")
    } else {
        trimmed.to_string()
    };
    let truncated: String = prefixed.chars().take(60).collect();
    let final_stem = truncated.trim_matches(|c: char| matches!(c, '.' | '-' | '_' | ' '));
    let base = if final_stem.is_empty() {
        "research-report"
    } else {
        final_stem
    };
    format!("{base}.{ext}")
}

/// Resolves the final export destination path and reports whether the OS native
/// save dialog already confirmed overwriting an existing file at that exact path.
fn finalize_export_dest_path(
    mut dest_path: PathBuf,
    ext: &str,
) -> Result<(PathBuf, bool), String> {
    let has_matching_ext = dest_path
        .extension()
        .and_then(|s| s.to_str())
        .map(|s| s.eq_ignore_ascii_case(ext))
        .unwrap_or(false);
    if !has_matching_ext {
        let file_name = dest_path
            .file_name()
            .and_then(|s| s.to_str())
            .ok_or_else(|| "无效的保存文件名".to_string())?;
        dest_path.set_file_name(format!("{file_name}.{ext}"));
        if dest_path.exists() || dest_path.symlink_metadata().is_ok() {
            return Err(format!(
                "目标文件已存在，为避免静默覆盖请重新命名或选择其他路径: {}",
                dest_path.display()
            ));
        }
        return Ok((dest_path, false));
    }
    if dest_path.is_dir() {
        return Err(format!(
            "目标路径为目录，无法覆盖写入: {}",
            dest_path.display()
        ));
    }
    let os_confirmed_overwrite = dest_path.exists() || dest_path.symlink_metadata().is_ok();
    Ok((dest_path, os_confirmed_overwrite))
}

struct TempFileGuard {
    path: Option<PathBuf>,
}

impl TempFileGuard {
    fn new(path: PathBuf) -> Self {
        Self { path: Some(path) }
    }

    fn disarm(&mut self) {
        self.path = None;
    }
}

impl Drop for TempFileGuard {
    fn drop(&mut self) {
        if let Some(ref path) = self.path {
            let _ = std::fs::remove_file(path);
        }
    }
}

fn write_all_and_sync(
    file: &mut std::fs::File,
    bytes: &[u8],
    path: &Path,
) -> Result<(), String> {
    file.write_all(bytes)
        .map_err(|e| format!("写入导出文件失败 {}: {e}", path.display()))?;
    file.flush()
        .map_err(|e| format!("刷新导出文件失败 {}: {e}", path.display()))?;
    file.sync_all()
        .map_err(|e| format!("落盘导出文件失败 {}: {e}", path.display()))
}

fn write_export_bytes_no_overwrite(dest_path: &Path, bytes: &[u8]) -> Result<(), String> {
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(dest_path)
        .map_err(|e| format!("无法写入导出文件 {}: {e}", dest_path.display()))?;
    write_all_and_sync(&mut file, bytes, dest_path)
}

fn write_export_bytes_atomic_overwrite(
    dest_path: &Path,
    ext: &str,
    bytes: &[u8],
) -> Result<(), String> {
    let parent = dest_path
        .parent()
        .ok_or_else(|| format!("无效的导出目标目录: {}", dest_path.display()))?;
    let pid = std::process::id();
    let mut last_err = None;

    for _ in 0..8 {
        let token = rand::random::<u64>();
        let tmp_name = format!(".wctx-export-{pid}-{token:016x}.{ext}.tmp");
        let tmp_path = if parent.as_os_str().is_empty() {
            PathBuf::from(&tmp_name)
        } else {
            parent.join(&tmp_name)
        };

        match std::fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .open(&tmp_path)
        {
            Ok(mut file) => {
                let mut guard = TempFileGuard::new(tmp_path.clone());
                write_all_and_sync(&mut file, bytes, &tmp_path)?;
                // Drop handle before rename so Windows does not fail with sharing violation.
                drop(file);
                std::fs::rename(&tmp_path, dest_path).map_err(|e| {
                    format!("原子替换目标导出文件失败 {}: {e}", dest_path.display())
                })?;
                guard.disarm();
                return Ok(());
            }
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                last_err = Some(e);
            }
            Err(e) => {
                return Err(format!("无法创建临时导出文件 {}: {e}", tmp_path.display()));
            }
        }
    }

    Err(format!(
        "无法生成唯一临时导出文件 {}: {}",
        dest_path.display(),
        last_err
            .map(|e| e.to_string())
            .unwrap_or_else(|| "重试次数耗尽".to_string())
    ))
}

#[tauri::command]
async fn save_exported_report(
    app: tauri::AppHandle,
    window: tauri::WebviewWindow,
    request: tauri::ipc::Request<'_>,
) -> Result<Option<String>, String> {
    let ext = request
        .headers()
        .get("x-ext")
        .and_then(|v| v.to_str().ok())
        .map(|s| s.trim().to_ascii_lowercase())
        .unwrap_or_default();
    if !is_supported_export_ext(&ext) {
        return Err("不支持的导出格式（仅允许 md、docx、xlsx 或 pptx）".to_string());
    }

    let raw_bytes = match request.body() {
        tauri::ipc::InvokeBody::Raw(bytes) => bytes.clone(),
        _ => return Err("导出请求必须使用原始字节载荷".to_string()),
    };
    if raw_bytes.is_empty() || raw_bytes.len() > MAX_EXPORT_REPORT_BYTES {
        return Err(format!(
            "导出内容大小超出限制（1 B ~ {} MiB）",
            MAX_EXPORT_REPORT_BYTES / (1024 * 1024)
        ));
    }

    let raw_default_name = request
        .headers()
        .get("x-default-name")
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    let safe_name = sanitize_export_filename(raw_default_name, &ext);

    tauri::async_runtime::spawn_blocking(move || {
        let filter_label = export_filter_label(&ext);
        let picked = app
            .dialog()
            .file()
            .set_parent(&window)
            .set_file_name(&safe_name)
            .add_filter(filter_label, &[ext.as_str()])
            .blocking_save_file();

        let Some(file_path) = picked else {
            return Ok(None);
        };
        let path = file_path
            .into_path()
            .map_err(|e| format!("无法解析保存路径: {e}"))?;
        let (dest_path, os_confirmed_overwrite) = finalize_export_dest_path(path, &ext)?;
        if os_confirmed_overwrite {
            write_export_bytes_atomic_overwrite(&dest_path, &ext, &raw_bytes)?;
        } else {
            write_export_bytes_no_overwrite(&dest_path, &raw_bytes)?;
        }
        Ok(Some(dest_path.to_string_lossy().into_owned()))
    })
    .await
    .map_err(|e| format!("保存导出文件任务异常终止: {e}"))?
}

fn should_focus_on_second_instance(args: &[String]) -> bool {
    !args.iter().skip(1).any(|arg| arg == "--minimized")
}

#[cfg(any(target_os = "macos", test))]
fn should_restore_main_on_reopen(
    has_visible_windows: bool,
    main_visible: bool,
    main_minimized: bool,
) -> bool {
    !has_visible_windows || !main_visible || main_minimized
}

pub fn run() {
    let sidecar = Arc::new(SidecarState::new());
    let sidecar_setup = Arc::clone(&sidecar);
    let sidecar_tray = Arc::clone(&sidecar);
    let sidecar_exit = Arc::clone(&sidecar);

    #[cfg(desktop)]
    let builder = tauri::Builder::default().plugin(tauri_plugin_single_instance::init(
        |app, args, _cwd| {
            if should_focus_on_second_instance(&args) {
                tray::show_main_window(app);
            }
        },
    ));
    #[cfg(not(desktop))]
    let builder = tauri::Builder::default();

    let app = builder
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_autostart::init(
            MacosLauncher::LaunchAgent,
            Some(vec!["--minimized"]),
        ))
        .plugin(tauri_plugin_process::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .manage(sidecar)
        .invoke_handler(tauri::generate_handler![
            get_bootstrap_config,
            prepare_for_update,
            cancel_update_preparation,
            open_citation_window,
            open_ima_auth_window,
            open_directory,
            save_exported_report
        ])
        .setup(move |app| {
            let handle = app.handle().clone();
            tray::setup_tray(&handle, sidecar_tray)?;
            // Start sidecar on a background thread so Cocoa/WKWebView main loop renders immediately
            let bg_handle = handle.clone();
            let bg_sidecar = Arc::clone(&sidecar_setup);
            std::thread::spawn(move || {
                if let Err(err) = bg_sidecar.start_or_attach(&bg_handle) {
                    eprintln!("[wiki-context] sidecar start error: {err}");
                }
                spawn_watchdog(Arc::clone(&bg_sidecar), bg_handle);
                watcher::start_native_watcher(bg_sidecar);
            });
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::CloseRequested { api, .. } = event {
                if window.label() == "main" {
                    // Hide main window to system tray instead of killing background gateway & watcher
                    api.prevent_close();
                    let _ = window.hide();
                }
            }
        })
        .build(tauri::generate_context!())
        .expect("error while building wiki-context desktop application");

    app.run(move |app_handle, event| match event {
        tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit => {
            sidecar_exit.shutdown();
        }
        #[cfg(target_os = "macos")]
        tauri::RunEvent::Reopen {
            has_visible_windows,
            ..
        } => {
            let (main_visible, main_minimized) = app_handle
                .get_webview_window("main")
                .map(|w| {
                    (
                        w.is_visible().unwrap_or(false),
                        w.is_minimized().unwrap_or(false),
                    )
                })
                .unwrap_or((false, false));
            if should_restore_main_on_reopen(has_visible_windows, main_visible, main_minimized) {
                tray::show_main_window(app_handle);
            }
        }
        _ => {}
    });
}

#[cfg(test)]
mod tests {
    use super::{
        decode_utf8_percent, export_filter_label, finalize_export_dest_path,
        is_supported_export_ext, sanitize_export_filename, should_focus_on_second_instance,
        should_restore_main_on_reopen, validate_ima_scheme_url,
        write_export_bytes_atomic_overwrite, write_export_bytes_no_overwrite, TempFileGuard,
        MAX_IMA_SCHEME_URL_LEN,
    };
    use std::path::PathBuf;
    use std::time::{SystemTime, UNIX_EPOCH};

    fn make_temp_test_dir(prefix: &str) -> PathBuf {
        let nanos = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .expect("clock")
            .as_nanos();
        let tid = format!("{:?}", std::thread::current().id());
        let clean_tid: String = tid.chars().filter(|c| c.is_ascii_alphanumeric()).collect();
        let dir = std::env::temp_dir().join(format!("{prefix}-{nanos}-{clean_tid}"));
        std::fs::create_dir_all(&dir).expect("mkdir");
        dir
    }

    #[test]
    fn decodes_utf8_percent_and_preserves_invalid_sequences() {
        assert_eq!(
            decode_utf8_percent("%E6%B7%B1%E5%BA%A6%E6%8A%A5%E5%91%8A%20v1.md"),
            "深度报告 v1.md"
        );
        assert_eq!(decode_utf8_percent("100%ZZ_ok"), "100%ZZ_ok");
    }

    #[test]
    fn supports_all_export_formats_and_sanitizes_filenames() {
        for ext in ["md", "docx", "xlsx", "pptx"] {
            assert!(is_supported_export_ext(ext));
            assert!(is_supported_export_ext(&ext.to_ascii_uppercase()));
            assert!(!export_filter_label(ext).is_empty());
        }
        for bad_ext in ["", "pdf", "html", "exe", "csv"] {
            assert!(!is_supported_export_ext(bad_ext));
        }

        assert_eq!(
            sanitize_export_filename("%E4%B8%AD%E6%96%87/\\:*?\"<>|\n报告.md", "md"),
            "中文-报告.md"
        );
        assert_eq!(
            sanitize_export_filename("report.md", "xlsx"),
            "report.xlsx"
        );
        assert_eq!(
            sanitize_export_filename("deck.PPTX", "pptx"),
            "deck.pptx"
        );
        assert_eq!(
            sanitize_export_filename("CON.docx", "docx"),
            "report-CON.docx"
        );
        assert_eq!(
            sanitize_export_filename("PRN.xlsx", "xlsx"),
            "report-PRN.xlsx"
        );
        assert_eq!(
            sanitize_export_filename("AUX.pptx", "pptx"),
            "report-AUX.pptx"
        );
        assert_eq!(sanitize_export_filename("nul", "md"), "report-nul.md");
        assert_eq!(
            sanitize_export_filename("LPT1.foo", "md"),
            "report-LPT1.foo.md"
        );
        assert_eq!(
            sanitize_export_filename("...___---...", "docx"),
            "research-report.docx"
        );

        let long_cn = "研".repeat(80);
        let out = sanitize_export_filename(&long_cn, "md");
        assert_eq!(out, format!("{}.md", "研".repeat(60)));
    }

    #[test]
    fn appends_extension_and_refuses_silent_overwrite_for_all_formats() {
        let tmp_dir = make_temp_test_dir("wctx-export-no-overwrite");

        for ext in ["md", "docx", "xlsx", "pptx"] {
            let stem = format!("report-{ext}");
            let candidate = tmp_dir.join(&stem);
            let (resolved, os_confirmed) =
                finalize_export_dest_path(candidate, ext).expect("new path");
            assert_eq!(resolved, tmp_dir.join(format!("{stem}.{ext}")));
            assert!(!os_confirmed);

            write_export_bytes_no_overwrite(&resolved, b"hello").expect("write");
            let dup_err = finalize_export_dest_path(tmp_dir.join(&stem), ext)
                .expect_err("must reject existing auto-completed path");
            assert!(dup_err.contains("已存在"));

            let write_err = write_export_bytes_no_overwrite(&resolved, b"overwrite")
                .expect_err("create_new must refuse overwrite");
            assert!(write_err.contains("无法写入导出文件"));
            assert_eq!(std::fs::read(&resolved).expect("read"), b"hello");
        }

        // Different extension is not treated as matching; appending target ext must also refuse overwrite.
        let cross_existing = tmp_dir.join("sheet.md.xlsx");
        write_export_bytes_no_overwrite(&cross_existing, b"old-xlsx").expect("write cross");
        let cross_err = finalize_export_dest_path(tmp_dir.join("sheet.md"), "xlsx")
            .expect_err("must reject existing path after appending .xlsx");
        assert!(cross_err.contains("已存在"));

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn allows_atomic_overwrite_only_when_os_confirmed_matching_extension() {
        let tmp_dir = make_temp_test_dir("wctx-export-atomic-overwrite");

        for (ext, picked_ext) in [
            ("md", "md"),
            ("docx", "DOCX"),
            ("xlsx", "xlsx"),
            ("pptx", "PPTX"),
        ] {
            let exact_path = tmp_dir.join(format!("confirmed.{picked_ext}"));
            let (new_path, new_confirmed) =
                finalize_export_dest_path(exact_path.clone(), ext).expect("new matching ext");
            assert_eq!(new_path, exact_path);
            assert!(!new_confirmed);

            write_export_bytes_no_overwrite(&exact_path, b"v1-bytes").expect("initial write");

            let (overwrite_path, os_confirmed) =
                finalize_export_dest_path(exact_path.clone(), ext)
                    .expect("existing matching ext should signal OS-confirmed overwrite");
            assert_eq!(overwrite_path, exact_path);
            assert!(os_confirmed);

            write_export_bytes_atomic_overwrite(&overwrite_path, ext, b"v2-atomic-bytes")
                .expect("atomic overwrite");
            assert_eq!(
                std::fs::read(&overwrite_path).expect("read overwritten"),
                b"v2-atomic-bytes"
            );
        }

        // Verify no leftover temporary files remain in the target directory.
        let leftover_temps: Vec<_> = std::fs::read_dir(&tmp_dir)
            .expect("readdir")
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().contains(".wctx-export-"))
            .collect();
        assert!(
            leftover_temps.is_empty(),
            "unexpected leftover temp files: {leftover_temps:?}"
        );

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn temp_file_guard_cleans_up_on_drop_and_failed_rename() {
        let tmp_dir = make_temp_test_dir("wctx-export-guard");

        // Direct TempFileGuard drop test
        let orphan = tmp_dir.join(".wctx-export-test.md.tmp");
        std::fs::write(&orphan, b"partial").expect("write orphan");
        assert!(orphan.exists());
        {
            let _guard = TempFileGuard::new(orphan.clone());
        }
        assert!(!orphan.exists(), "TempFileGuard must delete temp file on drop");

        // Failed rename (target is a non-empty directory) must not leak temp files
        let blocker_dir = tmp_dir.join("blocked.xlsx");
        std::fs::create_dir_all(&blocker_dir).expect("mkdir blocker");
        std::fs::write(blocker_dir.join("inner.txt"), b"keep").expect("write inner");

        let dir_err = finalize_export_dest_path(blocker_dir.clone(), "xlsx")
            .expect_err("finalize must reject directory");
        assert!(dir_err.contains("目录"));

        let rename_err = write_export_bytes_atomic_overwrite(&blocker_dir, "xlsx", b"payload")
            .expect_err("rename over directory must fail");
        assert!(rename_err.contains("原子替换目标导出文件失败"));

        let leftover_temps: Vec<_> = std::fs::read_dir(&tmp_dir)
            .expect("readdir")
            .filter_map(|e| e.ok())
            .filter(|e| e.file_name().to_string_lossy().contains(".wctx-export-"))
            .collect();
        assert!(
            leftover_temps.is_empty(),
            "temp file leaked after failed rename: {leftover_temps:?}"
        );

        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn validates_imacopilot_scheme_urls_strictly() {
        let valid = tauri::Url::parse(
            "imacopilot://open?url=https://ima.qq.com/agent-interface?launchChannel=10000162&opentab=https%3A%2F%2Fima.qq.com%2Fagent-interface%3FlaunchChannel%3D10000162&launchChannel=10000162",
        )
        .expect("valid url");
        assert!(validate_ima_scheme_url(&valid).is_ok());

        let upper = tauri::Url::parse("IMACOPILOT://open").expect("upper scheme");
        assert!(validate_ima_scheme_url(&upper).is_ok());

        for bad in [
            "https://ima.qq.com/agent-interface",
            "file:///etc/passwd",
            "javascript:alert(1)",
        ] {
            let parsed = tauri::Url::parse(bad).expect("parseable non-ima url");
            assert!(validate_ima_scheme_url(&parsed).is_err(), "must reject {bad}");
        }

        let oversized = format!(
            "imacopilot://open?url={}",
            "a".repeat(MAX_IMA_SCHEME_URL_LEN + 1)
        );
        let parsed_oversized = tauri::Url::parse(&oversized).expect("oversized url");
        assert!(validate_ima_scheme_url(&parsed_oversized).is_err());
    }

    #[test]
    fn focuses_window_on_second_instance_unless_minimized_flag_passed() {
        assert!(should_focus_on_second_instance(&[]));
        assert!(should_focus_on_second_instance(&[
            r"C:\Program Files\wiki-context\wiki-context.exe".to_string()
        ]));
        assert!(should_focus_on_second_instance(&[
            "wiki-context".to_string(),
            "--some-flag".to_string(),
        ]));
        assert!(!should_focus_on_second_instance(&[
            "wiki-context".to_string(),
            "--minimized".to_string(),
        ]));
        assert!(!should_focus_on_second_instance(&[
            "wiki-context".to_string(),
            "--other".to_string(),
            "--minimized".to_string(),
        ]));
        assert!(should_focus_on_second_instance(&["--minimized".to_string()]));
    }

    #[test]
    fn restores_main_window_on_reopen_when_hidden_or_minimized() {
        // All windows hidden to tray
        assert!(should_restore_main_on_reopen(false, false, false));
        // Secondary window (e.g. citation / ima-auth) still visible while main is hidden
        assert!(should_restore_main_on_reopen(true, false, false));
        // Main window minimized
        assert!(should_restore_main_on_reopen(true, true, true));
        // Main window already visible and unminimized
        assert!(!should_restore_main_on_reopen(true, true, false));
    }
}
