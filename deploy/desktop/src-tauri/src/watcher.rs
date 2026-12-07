use crate::sidecar::{http_request, wctx_config_dir, SidecarState};
use notify::{Event, RecommendedWatcher, RecursiveMode, Watcher};
use std::collections::{HashMap, HashSet};
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

fn extract_port(base_url: &str) -> Option<u16> {
    base_url.rsplit(':').next()?.parse::<u16>().ok()
}

fn expand_tilde(raw: &str) -> PathBuf {
    let trimmed = raw.trim();
    if trimmed == "~" || trimmed.starts_with("~/") || trimmed.starts_with("~\\") {
        let home = std::env::var_os("HOME").or_else(|| std::env::var_os("USERPROFILE"));
        if let Some(h) = home {
            let rest = trimmed.trim_start_matches('~').trim_start_matches(['/', '\\']);
            return if rest.is_empty() {
                PathBuf::from(h)
            } else {
                PathBuf::from(h).join(rest)
            };
        }
    }
    PathBuf::from(trimmed)
}

fn resolve_vault_path(root: &Path, raw: &str) -> PathBuf {
    let p = expand_tilde(raw);
    if p.is_absolute() {
        p
    } else {
        root.join(p)
    }
}

const WATCH_DEBOUNCE: Duration = Duration::from_secs(5);

#[derive(Debug, Clone, PartialEq, Eq)]
struct WatchedDir {
    path: PathBuf,
    is_source: bool,
}

fn collect_vault_watch_dirs(root: &Path, console_sources_path: Option<&str>) -> Vec<WatchedDir> {
    let mut dirs: Vec<WatchedDir> = Vec::new();
    let mut seen: HashMap<PathBuf, usize> = HashMap::new();
    let mut push_dir = |cand: PathBuf, is_source: bool| {
        if !cand.is_dir() {
            return;
        }
        if let Some(&idx) = seen.get(&cand) {
            if is_source {
                dirs[idx].is_source = true;
            }
            return;
        }
        let idx = dirs.len();
        seen.insert(cand.clone(), idx);
        dirs.push(WatchedDir {
            path: cand,
            is_source,
        });
    };

    let vault_json = ["vault.json", ".vault.json"]
        .iter()
        .find_map(|name| fs::read_to_string(root.join(name)).ok())
        .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok());

    let mut has_external_sources_path = false;
    if let Some(ref vcfg) = vault_json {
        if let Some(sp) = vcfg
            .get("sources_path")
            .and_then(|x| x.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            has_external_sources_path = true;
            push_dir(resolve_vault_path(root, sp), true);
        }

        if let Some(mounts) = vcfg.get("source_mounts").and_then(|x| x.as_object()) {
            for (_k, mv) in mounts {
                if let Some(mp) = mv.as_str().map(str::trim).filter(|s| !s.is_empty()) {
                    push_dir(resolve_vault_path(root, mp), true);
                }
            }
        }

        if let Some(wd) = vcfg
            .get("wiki_dir")
            .and_then(|x| x.as_str())
            .map(str::trim)
            .filter(|s| !s.is_empty())
        {
            push_dir(root.join(wd), false);
        }

        if !has_external_sources_path {
            if let Some(sd) = vcfg
                .get("sources_dir")
                .and_then(|x| x.as_str())
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                push_dir(root.join(sd), true);
            }
        }
    }

    if !has_external_sources_path {
        if let Some(sp) = console_sources_path.map(str::trim).filter(|s| !s.is_empty()) {
            has_external_sources_path = true;
            push_dir(resolve_vault_path(root, sp), true);
        }
    }

    if !has_external_sources_path {
        for sub in ["sources", "史料"] {
            push_dir(root.join(sub), true);
        }
    }
    for sub in ["wiki", "知识库"] {
        push_dir(root.join(sub), false);
    }
    dirs
}

fn read_watched_vault_dirs() -> HashMap<String, Vec<WatchedDir>> {
    let mut map: HashMap<String, Vec<WatchedDir>> = HashMap::new();
    let Some(cfg_dir) = wctx_config_dir() else {
        return map;
    };
    let cfile = cfg_dir.join("console.json");
    let Ok(raw) = fs::read_to_string(cfile) else {
        return map;
    };
    let Ok(doc) = serde_json::from_str::<serde_json::Value>(&raw) else {
        return map;
    };

    let watched: HashSet<String> = doc
        .get("watched_vaults")
        .and_then(|v| v.as_array())
        .map(|arr| {
            arr.iter()
                .filter_map(|x| x.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default();

    if watched.is_empty() {
        return map;
    }

    if let Some(vaults) = doc.get("vaults").and_then(|v| v.as_array()) {
        for v in vaults {
            let vid = v.get("id").and_then(|x| x.as_str()).unwrap_or("");
            if !watched.contains(vid) || v.get("kind").and_then(|x| x.as_str()) == Some("remote") {
                continue;
            }
            if let Some(p_str) = v.get("path").and_then(|x| x.as_str()) {
                let root = expand_tilde(p_str);
                let console_sp = v.get("sources_path").and_then(|x| x.as_str());
                let dirs = collect_vault_watch_dirs(&root, console_sp);
                if !dirs.is_empty() {
                    map.insert(vid.to_string(), dirs);
                }
            }
        }
    }
    map
}

fn match_event_vaults(
    paths: &[PathBuf],
    dir_entries: &[(PathBuf, String, bool)],
) -> HashMap<String, bool> {
    let mut matched_vids: HashMap<String, bool> = HashMap::new();
    for p in paths {
        for (dir, vid, is_source) in dir_entries {
            if p.starts_with(dir) {
                let entry = matched_vids.entry(vid.clone()).or_insert(false);
                if *is_source {
                    *entry = true;
                }
            }
        }
    }
    matched_vids
}

fn record_dirty_events(
    dirty: &mut HashMap<String, (Instant, bool)>,
    matched: impl IntoIterator<Item = (String, bool)>,
    now: Instant,
) {
    for (vid, is_source) in matched {
        dirty
            .entry(vid)
            .and_modify(|(ts, has_source)| {
                *ts = now;
                *has_source |= is_source;
            })
            .or_insert((now, is_source));
    }
}

fn take_due_syncs(
    dirty: &mut HashMap<String, (Instant, bool)>,
    now: Instant,
    debounce: Duration,
) -> Vec<(String, bool)> {
    let mut due: Vec<(String, bool)> = Vec::new();
    dirty.retain(|vid, (ts, has_source)| {
        if now.duration_since(*ts) >= debounce {
            due.push((vid.clone(), *has_source));
            false
        } else {
            true
        }
    });
    due
}

fn build_sync_payload(vault_id: &str, has_source: bool) -> serde_json::Value {
    serde_json::json!({
        "vault_id": vault_id,
        "async": true,
        "trigger": "watcher",
        "changed_scope": if has_source { "source" } else { "wiki" }
    })
}

pub fn start_native_watcher(sidecar: Arc<SidecarState>) {
    std::thread::spawn(move || {
        let dirty: Arc<Mutex<HashMap<String, (Instant, bool)>>> =
            Arc::new(Mutex::new(HashMap::new()));
        let dir_to_vault: Arc<Mutex<Vec<(PathBuf, String, bool)>>> =
            Arc::new(Mutex::new(Vec::new()));
        let mut active_paths: HashSet<PathBuf> = HashSet::new();

        let dirty_cb = Arc::clone(&dirty);
        let map_cb = Arc::clone(&dir_to_vault);

        let mut watcher: Option<RecommendedWatcher> = notify::recommended_watcher(
            move |res: Result<Event, notify::Error>| {
                let Ok(ev) = res else { return };
                if ev.kind.is_access() {
                    return;
                }
                let Ok(map_guard) = map_cb.lock() else { return };
                let matched_vids = match_event_vaults(&ev.paths, &map_guard);
                drop(map_guard);
                if !matched_vids.is_empty() {
                    if let Ok(mut dguard) = dirty_cb.lock() {
                        record_dirty_events(&mut dguard, matched_vids, Instant::now());
                    }
                }
            },
        )
        .ok();

        let mut last_scan = Instant::now();
        loop {
            if sidecar.is_shutting_down() {
                break;
            }

            if last_scan.elapsed() >= Duration::from_secs(5) {
                last_scan = Instant::now();
                let desired = read_watched_vault_dirs();
                let mut next_pairs = Vec::new();
                let mut next_set = HashSet::new();
                for (vid, dirs) in desired {
                    for d in dirs {
                        next_set.insert(d.path.clone());
                        next_pairs.push((d.path, vid.clone(), d.is_source));
                    }
                }

                if let Some(ref mut w) = watcher {
                    for old in active_paths.difference(&next_set) {
                        let _ = w.unwatch(old);
                    }
                    for added in next_set.difference(&active_paths) {
                        let _ = w.watch(added, RecursiveMode::Recursive);
                    }
                }
                active_paths = next_set;
                if let Ok(mut mg) = dir_to_vault.lock() {
                    *mg = next_pairs;
                }
            }

            // Debounce 5s before triggering async sync so rapid editor saves coalesce
            let due = if let Ok(mut dg) = dirty.lock() {
                take_due_syncs(&mut dg, Instant::now(), WATCH_DEBOUNCE)
            } else {
                Vec::new()
            };

            if !due.is_empty() {
                if let Ok(boot) = sidecar.get_bootstrap() {
                    if let Some(port) = extract_port(&boot.base_url) {
                        for (vid, has_source) in due {
                            let body = build_sync_payload(&vid, has_source).to_string();
                            let _ = http_request(
                                port,
                                "POST",
                                "/api/vaults/sync",
                                Some(&boot.admin_token),
                                Some(&body),
                            );
                        }
                    }
                }
            }

            std::thread::sleep(Duration::from_millis(500));
        }
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn collects_external_sources_path_and_source_mounts() {
        let base = std::env::temp_dir().join(format!("wctx-watcher-test-{}", std::process::id()));
        let _ = fs::remove_dir_all(&base);
        let ws = base.join("ws");
        let ext_primary = base.join("user-docs");
        let ext_mount = base.join("extra-docs");
        fs::create_dir_all(ws.join("知识库")).unwrap();
        fs::create_dir_all(&ext_primary).unwrap();
        fs::create_dir_all(&ext_mount).unwrap();

        let vcfg = serde_json::json!({
            "name": "测试库",
            "layout": "zh",
            "sources_path": ext_primary.to_string_lossy(),
            "source_mounts": {
                "补充": ext_mount.to_string_lossy()
            }
        });
        fs::write(ws.join("vault.json"), vcfg.to_string()).unwrap();

        let dirs = collect_vault_watch_dirs(&ws, None);
        assert!(
            dirs.contains(&WatchedDir {
                path: ext_primary,
                is_source: true,
            }),
            "must watch external sources_path as source"
        );
        assert!(
            dirs.contains(&WatchedDir {
                path: ext_mount,
                is_source: true,
            }),
            "must watch source_mounts as source"
        );
        assert!(
            dirs.contains(&WatchedDir {
                path: ws.join("知识库"),
                is_source: false,
            }),
            "must watch wiki dir as non-source"
        );

        let _ = fs::remove_dir_all(&base);
    }

    #[test]
    fn tags_source_and_wiki_dirs_and_preserves_source_dirty_flag() {
        let base = std::env::temp_dir().join(format!(
            "wctx-watcher-tagging-test-{}",
            std::process::id()
        ));
        let _ = fs::remove_dir_all(&base);
        let ws_zh = base.join("ws-zh");
        let ws_en = base.join("ws-en");
        fs::create_dir_all(ws_zh.join("史料")).unwrap();
        fs::create_dir_all(ws_zh.join("知识库")).unwrap();
        fs::create_dir_all(ws_en.join("sources")).unwrap();
        fs::create_dir_all(ws_en.join("wiki")).unwrap();

        let dirs_zh = collect_vault_watch_dirs(&ws_zh, None);
        assert!(dirs_zh.contains(&WatchedDir {
            path: ws_zh.join("史料"),
            is_source: true,
        }));
        assert!(dirs_zh.contains(&WatchedDir {
            path: ws_zh.join("知识库"),
            is_source: false,
        }));

        let dirs_en = collect_vault_watch_dirs(&ws_en, None);
        assert!(dirs_en.contains(&WatchedDir {
            path: ws_en.join("sources"),
            is_source: true,
        }));
        assert!(dirs_en.contains(&WatchedDir {
            path: ws_en.join("wiki"),
            is_source: false,
        }));

        // Verify source dirty flag cannot be downgraded to false by a subsequent wiki event
        let mut dirty: HashMap<String, (Instant, bool)> = HashMap::new();
        let t0 = Instant::now();
        record_dirty_events(&mut dirty, [("v1".to_string(), true)], t0);
        let t1 = t0 + Duration::from_secs(2);
        record_dirty_events(&mut dirty, [("v1".to_string(), false)], t1);
        assert_eq!(dirty.get("v1"), Some(&(t1, true)));

        // Not due before 5s debounce elapses from t1
        assert!(take_due_syncs(&mut dirty, t1 + Duration::from_secs(4), WATCH_DEBOUNCE).is_empty());

        // Due after 5s debounce elapses, and preserves changed_scope = "source"
        let due = take_due_syncs(&mut dirty, t1 + Duration::from_secs(5), WATCH_DEBOUNCE);
        assert_eq!(due, vec![("v1".to_string(), true)]);
        assert_eq!(
            build_sync_payload("v1", true)["changed_scope"],
            serde_json::json!("source")
        );
        assert_eq!(
            build_sync_payload("v2", false)["changed_scope"],
            serde_json::json!("wiki")
        );

        let _ = fs::remove_dir_all(&base);
    }
}
