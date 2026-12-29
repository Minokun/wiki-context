"""Tests for NAS (Synology DSM / WebDAV) and SVN (mod_dav_svn) read-only sync engines and ConsoleState integration."""

from __future__ import annotations

import base64
import json
import os
import stat
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from wiki_context.config import VaultConfig
from wiki_context.console import ConsoleState
from wiki_context.scaffold import init_vault
from wiki_context.nas_sync import (
    NAS_SYNC_STATE_FILENAME,
    NasSyncError,
    SynologyFileStationClient,
    WebDavClient,
    create_nas_client,
    is_private_lan_host,
    normalize_nas_url,
    sync_nas_to_vault,
)
from wiki_context.svn_sync import (
    SVN_SYNC_STATE_FILENAME,
    SvnDavClient,
    SvnSyncError,
    normalize_svn_url,
    sync_svn_to_vault,
)


class _SynologyState:
    def __init__(self) -> None:
        self.login_count = 0
        self.logout_count = 0
        self.download_count = 0
        self.fail_path = ""
        self.tree: dict[str, list[dict[str, Any]]] = {
            "/": [
                {"name": "营销部", "path": "/营销部", "isdir": True},
                {"name": "@eaDir", "path": "/@eaDir", "isdir": True},
                {"name": "算法部", "path": "/算法部", "isdir": True},
            ],
            "/营销部": [
                {"name": "子目录", "path": "/营销部/子目录", "isdir": True},
                {"name": "#recycle", "path": "/营销部/#recycle", "isdir": True},
                {"name": "介绍.md", "path": "/营销部/介绍.md", "isdir": False, "size": 20, "mtime": 100},
                {"name": "备份.zip", "path": "/营销部/备份.zip", "isdir": False, "size": 999, "mtime": 100},
                {"name": ".env", "path": "/营销部/.env", "isdir": False, "size": 10, "mtime": 100},
                {"name": "超大.pdf", "path": "/营销部/超大.pdf", "isdir": False, "size": 60 * 1024 * 1024, "mtime": 100},
            ],
            "/营销部/子目录": [
                {"name": "报价说明.txt", "path": "/营销部/子目录/报价说明.txt", "isdir": False, "size": 18, "mtime": 200},
            ],
        }
        self.contents: dict[str, bytes] = {
            "/营销部/介绍.md": "# 营销部介绍\n\n内容 A\n".encode("utf-8"),
            "/营销部/子目录/报价说明.txt": "报价说明 V1\n".encode("utf-8"),
        }


def _start_synology_mock(state: _SynologyState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _send_json(self, obj: dict[str, Any], code: int = 200) -> None:
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or "0")
            body = self.rfile.read(length).decode("utf-8")
            params = urllib.parse.parse_qs(body)
            if params.get("api") == ["SYNO.API.Auth"] and params.get("method") == ["login"]:
                state.login_count += 1
                if params.get("account") == ["tester"] and params.get("passwd") == ["secret\"123"]:
                    self._send_json({"success": True, "data": {"sid": "SID123"}})
                else:
                    self._send_json({"success": False, "error": {"code": 400}})
                return
            self._send_json({"success": False, "error": {"code": 101}}, code=400)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            api_name = (qs.get("api") or [""])[0]
            method = (qs.get("method") or [""])[0]

            if api_name == "SYNO.API.Info":
                self._send_json(
                    {
                        "success": True,
                        "data": {
                            "SYNO.API.Auth": {"path": "entry.cgi"},
                            "SYNO.FileStation.List": {"path": "entry.cgi"},
                            "SYNO.FileStation.Download": {"path": "entry.cgi"},
                        },
                    }
                )
                return

            if api_name == "SYNO.API.Auth" and method == "logout":
                state.logout_count += 1
                self._send_json({"success": True})
                return

            if (qs.get("_sid") or [""])[0] != "SID123":
                self._send_json({"success": False, "error": {"code": 119}})
                return

            if api_name == "SYNO.FileStation.List":
                offset = int((qs.get("offset") or ["0"])[0])
                limit = int((qs.get("limit") or ["500"])[0])
                if method == "list_share":
                    shares = state.tree.get("/", [])
                    batch = shares[offset : offset + limit]
                    self._send_json({"success": True, "data": {"total": len(shares), "shares": batch}})
                    return
                if method == "list":
                    fp = (qs.get("folder_path") or ["/"])[0]
                    if fp == state.fail_path:
                        self._send_json({"success": False, "error": {"code": 408}})
                        return
                    items = []
                    for row in state.tree.get(fp, []):
                        items.append(
                            {
                                "name": row["name"],
                                "path": row["path"],
                                "isdir": row["isdir"],
                                "additional": {
                                    "size": row.get("size", 0),
                                    "time": {"mtime": row.get("mtime", 0)},
                                },
                            }
                        )
                    # Force tiny pagination check if limit > 1
                    batch = items[offset : offset + min(limit, 2)]
                    self._send_json({"success": True, "data": {"total": len(items), "files": batch}})
                    return

            if api_name == "SYNO.FileStation.Download":
                fp = (qs.get("path") or [""])[0]
                if fp == state.fail_path:
                    self.send_response(500)
                    self.end_headers()
                    return
                content = state.contents.get(fp)
                if content is None:
                    self.send_response(404)
                    self.end_headers()
                    return
                state.download_count += 1
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
                return

            self.send_response(404)
            self.end_headers()

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def _build_dav_xml(rows: list[dict[str, Any]]) -> bytes:
    parts = ['<?xml version="1.0" encoding="utf-8"?><D:multistatus xmlns:D="DAV:">']
    for r in rows:
        href = urllib.parse.quote(r["href"], safe="/")
        rt = "<D:collection/>" if r["is_dir"] else ""
        ver = f"<D:version-name>{r['rev']}</D:version-name>" if r.get("rev") else ""
        cl = f"<D:getcontentlength>{r['size']}</D:getcontentlength>" if not r["is_dir"] else ""
        etag = f"<D:getetag>{r['etag']}</D:getetag>" if r.get("etag") else ""
        parts.append(
            f"<D:response><D:href>{href}</D:href><D:propstat><D:prop>"
            f"<D:resourcetype>{rt}</D:resourcetype>{cl}{etag}{ver}"
            f"<D:getlastmodified>Wed, 23 Dec 2026 09:15:00 GMT</D:getlastmodified>"
            f"</D:prop></D:propstat></D:response>"
        )
    parts.append("</D:multistatus>")
    return "".join(parts).encode("utf-8")


class _DavState:
    def __init__(self, prefix: str, expect_auth: str = "") -> None:
        self.prefix = prefix.rstrip("/")
        self.expect_auth = expect_auth
        self.propfind_paths: list[str] = []
        self.get_paths: list[str] = []
        self.fail_get_path = ""
        # Map dir_path (relative to prefix, "" for root) -> (rev, children)
        self.dirs: dict[str, tuple[str, list[dict[str, Any]]]] = {
            "": (
                "100",
                [
                    {"name": "项目A", "is_dir": True, "rev": "100"},
                    {"name": "项目B", "is_dir": True, "rev": "90"},
                    {"name": "总览.md", "is_dir": False, "rev": "50", "size": 12, "etag": '"e1"'},
                    {"name": "ignore.zip", "is_dir": False, "rev": "50", "size": 100, "etag": '"e2"'},
                ],
            ),
            "项目A": (
                "100",
                [{"name": "方案.md", "is_dir": False, "rev": "100", "size": 15, "etag": '"a1"'}],
            ),
            "项目B": (
                "90",
                [{"name": "纪要.txt", "is_dir": False, "rev": "90", "size": 15, "etag": '"b1"'}],
            ),
        }
        self.files: dict[str, bytes] = {
            "总览.md": b"# root doc\n",
            "项目A/方案.md": b"# plan A v1\n",
            "项目B/纪要.txt": b"notes B v1\n",
        }


def _start_dav_mock(state: _DavState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def _check_auth(self) -> bool:
            if not state.expect_auth:
                return True
            got = self.headers.get("Authorization") or ""
            if got == state.expect_auth:
                return True
            self.send_response(401)
            self.end_headers()
            return False

        def do_PROPFIND(self):
            if not self._check_auth():
                return
            decoded = urllib.parse.unquote(urllib.parse.urlparse(self.path).path).rstrip("/")
            if decoded == state.prefix:
                rel = ""
            elif decoded.startswith(state.prefix + "/"):
                rel = decoded[len(state.prefix) + 1 :]
            else:
                self.send_response(404)
                self.end_headers()
                return
            state.propfind_paths.append(rel)
            depth = self.headers.get("Depth") or "1"
            if rel not in state.dirs:
                self.send_response(404)
                self.end_headers()
                return
            dir_rev, children = state.dirs[rel]
            self_href = f"{state.prefix}/{rel}/" if rel else f"{state.prefix}/"
            rows = [{"href": self_href, "is_dir": True, "rev": dir_rev}]
            if depth != "0":
                for ch in children:
                    ch_rel = f"{rel}/{ch['name']}" if rel else ch["name"]
                    ch_href = f"{state.prefix}/{ch_rel}/" if ch["is_dir"] else f"{state.prefix}/{ch_rel}"
                    rows.append({**ch, "href": ch_href})
            xml_bytes = _build_dav_xml(rows)
            self.send_response(207)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(xml_bytes)))
            self.end_headers()
            self.wfile.write(xml_bytes)

        def do_GET(self):
            if not self._check_auth():
                return
            decoded = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
            rel = decoded[len(state.prefix) + 1 :] if decoded.startswith(state.prefix + "/") else decoded.lstrip("/")
            state.get_paths.append(rel)
            if rel == state.fail_get_path:
                self.send_response(500)
                self.end_headers()
                return
            data = state.files.get(rel)
            if data is None:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{srv.server_port}{state.prefix}"


class TestNasSvnSync(unittest.TestCase):
    def test_helpers_and_url_validation(self):
        assert is_private_lan_host("192.168.1.10") is True
        assert is_private_lan_host("https://192.168.1.2:5001/foo") is True
        assert is_private_lan_host("localhost") is True
        assert is_private_lan_host("example.com") is False
        assert normalize_nas_url("192.168.1.10") == "http://192.168.1.10:5000"
        assert normalize_svn_url("https://192.168.1.20:8443/svn/研发部/文档库/").startswith("https://192.168.1.20:8443/svn/")
        with self.assertRaises(SvnSyncError):
            normalize_svn_url("svn://192.168.1.20/repo")

    def test_synology_sync_pagination_filtering_incremental_and_deletion_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            st = _SynologyState()
            srv, url = _start_synology_mock(st)
            try:
                vdir = tmp_path / "vault"
                init_vault(vdir, layout="zh", name="营销部")
                proto, cli = create_nas_client("auto", url, "tester", 'secret"123')
                assert proto == "synology"
                try:
                    shares = cli.list_dir("/")
                    assert [s["name"] for s in shares] == ["算法部", "营销部"]

                    r1 = sync_nas_to_vault(
                        cli,
                        connection_id="nas-1",
                        remote_path="/营销部",
                        vault_name="营销部",
                        vault_dir=vdir,
                    )
                    assert r1["complete"] is True
                    assert r1["downloaded"] == 2
                    assert r1["unchanged"] == 0
                    assert r1["skipped_non_doc"] == 2  # .zip, .env
                    assert r1["skipped_oversize"] == 1  # 60MB pdf
                    cfg = VaultConfig.load(vdir)
                    assert (cfg.sources_root / "介绍.md").is_file()
                    assert (cfg.sources_root / "子目录" / "报价说明.txt").is_file()
                    assert not (cfg.sources_root / ".env").exists()
                    assert not (cfg.sources_root / "备份.zip").exists()

                    # Credentials must NEVER appear in sync state file
                    state_raw = (vdir / NAS_SYNC_STATE_FILENAME).read_text(encoding="utf-8")
                    assert 'secret"123' not in state_raw

                    # 2nd incremental run: 0 downloads
                    r2 = sync_nas_to_vault(
                        cli,
                        connection_id="nas-1",
                        remote_path="/营销部",
                        vault_name="营销部",
                        vault_dir=vdir,
                    )
                    assert r2["downloaded"] == 0
                    assert r2["unchanged"] == 2

                    # Partial error must NOT delete existing mirrored files
                    st.tree["/营销部"] = [x for x in st.tree["/营销部"] if x["name"] != "介绍.md"]
                    st.fail_path = "/营销部/子目录"
                    r3 = sync_nas_to_vault(
                        cli,
                        connection_id="nas-1",
                        remote_path="/营销部",
                        vault_name="营销部",
                        vault_dir=vdir,
                    )
                    assert r3["complete"] is False
                    assert r3["error_count"] == 1
                    assert r3["removed"] == 0
                    assert (cfg.sources_root / "介绍.md").is_file()

                    # Once error clears, stale file IS deleted
                    st.fail_path = ""
                    r4 = sync_nas_to_vault(
                        cli,
                        connection_id="nas-1",
                        remote_path="/营销部",
                        vault_name="营销部",
                        vault_dir=vdir,
                    )
                    assert r4["complete"] is True
                    assert r4["removed"] == 1
                    assert not (cfg.sources_root / "介绍.md").exists()
                finally:
                    cli.close()
                assert st.login_count == 1
                assert st.logout_count == 1
            finally:
                srv.shutdown()

    def test_generic_webdav_sync(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            auth = "Basic " + base64.b64encode(b"u:p").decode()
            st = _DavState("/dav", expect_auth=auth)
            srv, url = _start_dav_mock(st)
            try:
                vdir = tmp_path / "webdav_vault"
                init_vault(vdir, layout="zh", name="WebDAV")
                cli = WebDavClient(url, "u", "p")
                assert cli.test_connection()["ok"] is True
                r1 = sync_nas_to_vault(
                    cli,
                    connection_id="nas-dav",
                    remote_path="/",
                    vault_name="WebDAV",
                    vault_dir=vdir,
                )
                assert r1["complete"] is True
                assert r1["downloaded"] == 3
                assert r1["skipped_non_doc"] == 1

                r2 = sync_nas_to_vault(
                    cli,
                    connection_id="nas-dav",
                    remote_path="/",
                    vault_name="WebDAV",
                    vault_dir=vdir,
                )
                assert r2["downloaded"] == 0
                assert r2["unchanged"] == 3
            finally:
                srv.shutdown()

    def test_svn_subtree_revision_short_circuit_and_deletion_guard(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            auth = "Basic " + base64.b64encode(b"alice:pw").decode()
            st = _DavState("/svn/研发部/文档库", expect_auth=auth)
            srv, url = _start_dav_mock(st)
            try:
                vdir = tmp_path / "svn_vault"
                init_vault(vdir, layout="zh", name="过程库")
                cli = SvnDavClient(url, "alice", "pw")

                # Initial full sync
                r1 = sync_svn_to_vault(cli, connection_id="svn-1", remote_path="", vault_name="过程库", vault_dir=vdir)
                assert r1["complete"] is True
                assert r1["revision"] == "100"
                assert r1["downloaded"] == 3
                assert r1["skipped_non_doc"] == 1
                assert "项目A" in st.propfind_paths
                assert "项目B" in st.propfind_paths
                assert "pw" not in (vdir / SVN_SYNC_STATE_FILENAME).read_text(encoding="utf-8")

                # 2nd sync with unchanged root revision: full-root short-circuit (0 GETs, no child PROPFINDs)
                st.propfind_paths.clear()
                st.get_paths.clear()
                r2 = sync_svn_to_vault(cli, connection_id="svn-1", remote_path="", vault_name="过程库", vault_dir=vdir)
                assert r2["downloaded"] == 0
                assert r2["unchanged"] == 3
                assert r2["short_circuited_dirs"] >= 1
                assert st.get_paths == []
                assert st.propfind_paths == [""]

                # Bump ONLY 项目A revision from 100 -> 101; 项目B stays 90 -> MUST be short-circuited!
                st.propfind_paths.clear()
                st.get_paths.clear()
                st.dirs[""] = (
                    "101",
                    [
                        {"name": "项目A", "is_dir": True, "rev": "101"},
                        {"name": "项目B", "is_dir": True, "rev": "90"},
                        {"name": "总览.md", "is_dir": False, "rev": "50", "size": 12, "etag": '"e1"'},
                    ],
                )
                st.dirs["项目A"] = (
                    "101",
                    [{"name": "方案.md", "is_dir": False, "rev": "101", "size": 15, "etag": '"a2"'}],
                )
                st.files["项目A/方案.md"] = b"# plan A v2\n"

                r3 = sync_svn_to_vault(cli, connection_id="svn-1", remote_path="", vault_name="过程库", vault_dir=vdir)
                assert r3["complete"] is True
                assert r3["revision"] == "101"
                assert r3["downloaded"] == 1
                assert r3["unchanged"] == 2
                assert r3["short_circuited_dirs"] == 1
                assert "项目B" not in st.propfind_paths  # Crucial proof of subtree short-circuit!
                assert st.get_paths == ["项目A/方案.md"]

                # Auth failure maps cleanly
                bad = SvnDavClient(url, "alice", "wrong")
                with self.assertRaises(SvnSyncError) as exc_info:
                    bad.test_connection()
                assert exc_info.exception.category == "auth"
            finally:
                srv.shutdown()

    def test_console_multi_connection_crud_masking_and_guards(self):
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            cfg_dir = tmp_path / "cfg"
            cs = ConsoleState(config_dir=cfg_dir, client_home=tmp_path / "home", enable_watcher=False)
            try:
                syno_st = _SynologyState()
                syno_srv, syno_url = _start_synology_mock(syno_st)
                dav_st = _DavState("/svn/pm")
                dav_srv, dav_url = _start_dav_mock(dav_st)
                try:
                    # Save TWO NAS servers simultaneously
                    res94 = cs.save_nas_connection(
                        name="NAS服务器A",
                        base_url=syno_url,
                        protocol="auto",
                        username="tester",
                        password='secret"123',
                        insecure_tls=True,
                    )
                    res95 = cs.save_nas_connection(
                        name="NAS服务器B",
                        base_url=syno_url,
                        protocol="synology",
                        username="tester",
                        password='secret"123',
                        insecure_tls=True,
                    )
                    assert res94["protocol"] == "synology"
                    assert res94["connection_id"] != res95["connection_id"]

                    # File permissions must be 0600 on Unix
                    nas_file = cfg_dir / "nas_connections.json"
                    if os.name != "nt":
                        assert stat.S_IMODE(os.stat(nas_file).st_mode) == 0o600

                    # Public status masks passwords
                    pub = cs.get_nas_status()
                    assert len(pub["connections"]) == 2
                    assert 'secret"123' not in json.dumps(pub)
                    assert all(c["has_password"] and c["password_masked"] == "••••" for c in pub["connections"])

                    # Connect NAS folder & sync
                    conn_res = cs.connect_nas_folder(
                        connection_id=res94["connection_id"],
                        remote_path="/营销部",
                        vault_name="NAS-共享目录",
                        sync_now=True,
                        async_sync=False,
                    )
                    assert conn_res["created"] is True
                    vid = conn_res["vault_id"]
                    assert conn_res["sync_result"]["downloaded"] == 2

                    # Must block deleting connection while still bound
                    with self.assertRaisesRegex(ValueError, "仍绑定知识库"):
                        cs.delete_nas_connection(res94["connection_id"])

                    # Read-only guard rejects URL/raw content import
                    with self.assertRaises(ValueError):
                        cs.import_vault_content(vault_id=vid, content="<p>hi</p>", title="t")

                    # Edit connection without password preserves existing password
                    cs.save_nas_connection(
                        connection_id=res94["connection_id"],
                        name="NAS服务器A-改名",
                        base_url=syno_url,
                        protocol="synology",
                        username="tester",
                        password="",
                        insecure_tls=True,
                    )
                    assert cs._get_nas_connection(res94["connection_id"])["password"] == 'secret"123'

                    # Disconnect vault, then delete succeeds
                    cs.disconnect_nas_vault(vault_id=vid)
                    cs.delete_nas_connection(res94["connection_id"])
                    assert len(cs.get_nas_status()["connections"]) == 1

                    # SVN multi-connection CRUD + connect + overview fields
                    svn_res = cs.save_svn_connection(
                        name="过程库",
                        repo_url=dav_url,
                        username="",
                        password="",
                        insecure_tls=True,
                    )
                    assert svn_res["revision"] == "100"
                    svn_conn = cs.connect_svn_path(
                        connection_id=svn_res["connection_id"],
                        remote_path="项目A",
                        vault_name="SVN项目A",
                        sync_now=True,
                        async_sync=False,
                    )
                    assert svn_conn["sync_result"]["downloaded"] == 1
                    ov = cs.list_vaults_detailed()
                    svn_entry = next(v for v in ov if v["id"] == svn_conn["vault_id"])
                    assert svn_entry["source_type"] == "svn"
                    assert svn_entry["svn_revision"] == "100"
                    assert svn_entry["svn_last_synced_at"]
                    with self.assertRaisesRegex(ValueError, "仍绑定知识库"):
                        cs.delete_svn_connection(svn_res["connection_id"])
                finally:
                    syno_srv.shutdown()
                    dav_srv.shutdown()
            finally:
                cs.close()
