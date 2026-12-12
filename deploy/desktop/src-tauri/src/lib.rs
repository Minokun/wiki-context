mod sidecar;
mod tray;
mod watcher;

use serde::Serialize;
use sidecar::{spawn_watchdog, BootstrapConfig, SidecarState};
use std::sync::Arc;
use tauri::{Emitter, Manager, WebviewUrl, WebviewWindowBuilder, WindowEvent};
use tauri_plugin_autostart::MacosLauncher;

#[derive(Clone, Serialize)]
#[serde(rename_all = "camelCase")]
struct ImaAuthCredentialsEvent {
    client_id: String,
    api_key: String,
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

  function sendBack() {
    var cidInput = document.getElementById("wctx-ima-cid");
    var keyInput = document.getElementById("wctx-ima-key");
    var cid = (cidInput && cidInput.value ? cidInput.value : captured.clientId).trim();
    var key = (keyInput && keyInput.value ? keyInput.value : captured.apiKey).trim();
    if (!cid || !key) {
      alert("请先在页面中登录并生成 API Key，或将 Client ID 与 API Key 填入下方助手输入框。");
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
      bar.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;width:320px;background:#0f172a;color:#f8fafc;border:1px solid #334155;border-radius:12px;padding:12px;box-shadow:0 12px 32px rgba(0,0,0,.35);font:12px/1.4 -apple-system,BlinkMacSystemFont,sans-serif;";
      bar.innerHTML =
        '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;font-weight:700;">' +
        '<span>wiki-context ima 授权助手</span>' +
        '<span id="wctx-ima-status" style="font-size:11px;color:#38bdf8;">等待登录生成密钥</span>' +
        '</div>' +
        '<div style="display:flex;flex-direction:column;gap:6px;">' +
        '<input id="wctx-ima-cid" placeholder="Client ID（自动识别或手动粘贴）" style="width:100%;box-sizing:border-box;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#f8fafc;font-family:monospace;font-size:11px;" />' +
        '<input id="wctx-ima-key" type="password" placeholder="API Key（生成后自动识别或粘贴）" style="width:100%;box-sizing:border-box;padding:6px 8px;border-radius:6px;border:1px solid #475569;background:#1e293b;color:#f8fafc;font-family:monospace;font-size:11px;" />' +
        '<button id="wctx-ima-submit" type="button" style="padding:7px 10px;border:none;border-radius:8px;background:#2563eb;color:#fff;font-weight:600;cursor:pointer;">一键回传并保存到 wiki-context</button>' +
        '</div>';
      document.body.appendChild(bar);
      document.getElementById("wctx-ima-submit").addEventListener("click", sendBack);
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
fn open_ima_auth_window(app: tauri::AppHandle) -> Result<(), String> {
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
            true
        })
        .build()
        .map(|_| ())
        .map_err(|e| format!("无法打开 ima 授权窗口: {e}"))
}

#[tauri::command]
fn get_bootstrap_config(state: tauri::State<'_, Arc<SidecarState>>) -> Result<BootstrapConfig, String> {
    state.get_bootstrap()
}

#[tauri::command]
fn prepare_for_update(state: tauri::State<'_, Arc<SidecarState>>) {
    state.shutdown();
}

#[tauri::command]
fn open_citation_window(
    app: tauri::AppHandle,
    label: String,
    title: String,
    url: String,
) -> Result<(), String> {
    let clean_label = label.trim();
    if !clean_label.starts_with("citation-")
        || clean_label.len() > 64
        || !clean_label
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || c == '-' || c == '_')
    {
        return Err("无效的原文窗口标识".to_string());
    }
    let clean_url = url.trim();
    if !clean_url.starts_with("index.html?view=citation")
        || clean_url.contains("..")
        || clean_url.contains('\n')
        || clean_url.contains('\r')
    {
        return Err("无效的原文窗口路径".to_string());
    }
    if let Some(existing) = app.get_webview_window(clean_label) {
        let _ = existing.show();
        let _ = existing.unminimize();
        let _ = existing.set_focus();
        return Ok(());
    }
    let safe_title = if title.trim().is_empty() {
        "原文查看".to_string()
    } else {
        title.trim().chars().take(100).collect()
    };
    WebviewWindowBuilder::new(&app, clean_label, WebviewUrl::App(clean_url.into()))
        .title(&safe_title)
        .inner_size(960.0, 760.0)
        .min_inner_size(640.0, 480.0)
        .center()
        .resizable(true)
        .build()
        .map(|_| ())
        .map_err(|e| format!("无法打开原文窗口: {e}"))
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

pub fn run() {
    let sidecar = Arc::new(SidecarState::new());
    let sidecar_setup = Arc::clone(&sidecar);
    let sidecar_tray = Arc::clone(&sidecar);
    let sidecar_exit = Arc::clone(&sidecar);

    let app = tauri::Builder::default()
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
            open_citation_window,
            open_ima_auth_window,
            open_directory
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

    app.run(move |_app_handle, event| {
        if let tauri::RunEvent::ExitRequested { .. } | tauri::RunEvent::Exit = event {
            sidecar_exit.shutdown();
        }
    });
}
