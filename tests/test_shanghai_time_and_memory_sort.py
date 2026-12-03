"""Tests for unified Asia/Shanghai (+08:00) timestamps and chronological memory sorting."""

from __future__ import annotations

import datetime as dt
import io
import json
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.cli import main as cli_main  # noqa: E402
from wiki_context.console import ConsoleState, create_console_server  # noqa: E402
from wiki_context.freshness import split_frontmatter  # noqa: E402
from wiki_context.gateway import normalize_expires_at  # noqa: E402
from wiki_context.indexer import rebuild_index  # noqa: E402
from wiki_context.memory import MemoryEngine  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402
from wiki_context.telemetry import TelemetryStore  # noqa: E402
from wiki_context.time_utils import (  # noqa: E402
    SHANGHAI_TZ,
    iso_shanghai,
    parse_iso_epoch,
    parse_iso_shanghai,
    to_shanghai_iso,
)


class TestShanghaiTimeAndMemorySort(unittest.TestCase):
    def test_time_utils_conversions_and_epochs(self) -> None:
        self.assertEqual(to_shanghai_iso("2026-12-03T09:35:55Z"), "2026-12-03T17:35:55+08:00")
        self.assertEqual(to_shanghai_iso("2026-12-03T17:35:55+08:00"), "2026-12-03T17:35:55+08:00")
        self.assertEqual(to_shanghai_iso("2026-12-03T17:35:55"), "2026-12-03T17:35:55+08:00")

        parsed_z = parse_iso_shanghai("2026-12-03T09:35:55Z")
        parsed_sh = parse_iso_shanghai("2026-12-03T17:35:55+08:00")
        assert parsed_z is not None and parsed_sh is not None
        self.assertEqual(parsed_z.tzinfo, SHANGHAI_TZ)
        self.assertEqual(parsed_z, parsed_sh)
        self.assertEqual(parse_iso_epoch("2026-12-03T09:35:55Z"), parse_iso_epoch("2026-12-03T17:35:55+08:00"))

        now_iso = iso_shanghai()
        self.assertTrue(now_iso.endswith("+08:00"))
        naive = dt.datetime(2026, 12, 3, 18, 0, 0)
        self.assertEqual(iso_shanghai(naive), "2026-12-03T18:00:00+08:00")

        self.assertEqual(normalize_expires_at("2026-12-31T00:00:00Z"), "2026-12-31T08:00:00+08:00")

    def test_backend_artifacts_emit_shanghai_timestamps(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vault_dir = root / "vault"
            init_vault(vault_dir, name="TimeVault", layout="en")
            (vault_dir / "sources" / "doc.md").write_text("# Doc\nhello world\n", encoding="utf-8")
            sync_vault(vault_dir)
            summary = rebuild_index(vault_dir)

            self.assertTrue(str(summary["generated_at"]).endswith("+08:00"))
            mirror_raw = (vault_dir / "mirrors" / "doc.md.md").read_text(encoding="utf-8")
            fm, _ = split_frontmatter(mirror_raw)
            self.assertRegex(fm, r'converted_at:\s*"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00"')

            mem_dir = root / "mem"
            eng = MemoryEngine(mem_dir, flat_layout=False)
            note, _ = eng.save(
                "始终使用上海时间",
                kind="rule",
                scope="global",
                expires_at="2099-01-01T00:00:00Z",
            )
            self.assertTrue(note.created_at.endswith("+08:00"))
            self.assertTrue(note.updated_at.endswith("+08:00"))
            self.assertEqual(note.expires_at, "2099-01-01T08:00:00+08:00")
            core_md = eng.read_core_markdown()
            self.assertRegex(core_md, r"Last updated:\s*\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+08:00")

            tel_db = root / "telemetry.sqlite"
            store = TelemetryStore(tel_db, async_writer=False)
            try:
                store.record({"client": "test", "vault_id": "v1", "tool": "wiki_context", "query": "hi"})
                store.record_ip_activity(ip="192.168.1.10", status="allowed", uid="u1", vault_id="v1")
                invs = store.list_invocations()["items"]
                self.assertEqual(len(invs), 1)
                self.assertTrue(invs[0]["ts"].endswith("+08:00"))
                ips = store.list_ip_clients()
                self.assertEqual(len(ips), 1)
                self.assertTrue(ips[0]["first_seen_ts"].endswith("+08:00"))
                self.assertTrue(ips[0]["last_seen_ts"].endswith("+08:00"))
            finally:
                store.close()

    def test_memory_sorting_mixed_timezones_engine_api_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg_dir = root / "cfg"
            home_dir = root / "home"
            home_dir.mkdir()
            mem_dir = cfg_dir / "memory" / "global"
            mem_dir.mkdir(parents=True)

            # Note A: pinned rule, oldest created, oldest updated (legacy Z: 2026-12-01T01:00:00Z = 09:00 +08:00)
            (mem_dir / "mem-20261201-010000-aaaaaa.md").write_text(
                "---\n"
                'id: "mem-20261201-010000-aaaaaa"\n'
                'kind: "rule"\n'
                'scope: "global"\n'
                'status: "active"\n'
                "pinned: true\n"
                "importance: 0.95\n"
                "trust_tier: 2\n"
                'author: "user"\n'
                'created_at: "2026-12-01T01:00:00Z"\n'
                'updated_at: "2026-12-01T01:00:00Z"\n'
                "---\n\n"
                "Note A pinned oldest\n",
                encoding="utf-8",
            )
            # Note B: unpinned fact, middle created (2026-12-02T02:00:00Z = 10:00 +08:00),
            # but newest updated (2026-12-03T18:00:00+08:00 = 10:00Z).
            (mem_dir / "mem-20261202-020000-bbbbbb.md").write_text(
                "---\n"
                'id: "mem-20261202-020000-bbbbbb"\n'
                'kind: "fact"\n'
                'scope: "global"\n'
                'status: "active"\n'
                "pinned: false\n"
                "importance: 0.5\n"
                "trust_tier: 2\n"
                'author: "user"\n'
                'created_at: "2026-12-02T02:00:00Z"\n'
                'updated_at: "2026-12-03T18:00:00+08:00"\n'
                "---\n\n"
                "Note B middle created newest updated\n",
                encoding="utf-8",
            )
            # Note C: unpinned fact, newest created (2026-12-03T08:00:00Z = 16:00 +08:00),
            # which is AFTER 10:00 +08:00 and BEFORE 18:00 +08:00.
            (mem_dir / "mem-20261203-160000-cccccc.md").write_text(
                "---\n"
                'id: "mem-20261203-160000-cccccc"\n'
                'kind: "fact"\n'
                'scope: "global"\n'
                'status: "active"\n'
                "pinned: false\n"
                "importance: 0.7\n"
                "trust_tier: 2\n"
                'author: "user"\n'
                'created_at: "2026-12-03T08:00:00Z"\n'
                'updated_at: "2026-12-03T16:00:00+08:00"\n'
                "---\n\n"
                "Note C newest created middle updated\n",
                encoding="utf-8",
            )

            id_a = "mem-20261201-010000-aaaaaa"
            id_b = "mem-20261202-020000-bbbbbb"
            id_c = "mem-20261203-160000-cccccc"

            eng = MemoryEngine(cfg_dir / "memory", flat_layout=False)
            self.assertEqual([n.note_id for n in eng.list_notes(sort="default")], [id_a, id_c, id_b])
            self.assertEqual([n.note_id for n in eng.list_notes(sort="updated_desc")], [id_b, id_c, id_a])
            self.assertEqual([n.note_id for n in eng.list_notes(sort="updated_asc")], [id_a, id_c, id_b])
            self.assertEqual([n.note_id for n in eng.list_notes(sort="created_desc")], [id_c, id_b, id_a])
            self.assertEqual([n.note_id for n in eng.list_notes(sort="created_asc")], [id_a, id_b, id_c])

            # Check serialized output converted legacy Z timestamps to +08:00
            d_a = next(n.to_dict() for n in eng.list_notes(sort="updated_desc") if n.note_id == id_a)
            self.assertEqual(d_a["created_at"], "2026-12-01T09:00:00+08:00")
            self.assertEqual(d_a["updated_at"], "2026-12-01T09:00:00+08:00")

            # Verify HTTP /api/memory/list?sort=... & ConsoleState.list_memories
            state = ConsoleState(config_dir=cfg_dir, client_home=home_dir, enable_watcher=False)
            srv = create_console_server(state, host="127.0.0.1", port=0)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as root_resp:
                    html = root_resp.read().decode("utf-8")
                m = re.search(r'"csrfToken":\s*"([^"]+)"', html)
                assert m is not None
                csrf = m.group(1)

                for mode, expected in (
                    ("updated_desc", [id_b, id_c, id_a]),
                    ("updated_asc", [id_a, id_c, id_b]),
                    ("created_desc", [id_c, id_b, id_a]),
                    ("created_asc", [id_a, id_b, id_c]),
                    ("default", [id_a, id_c, id_b]),
                ):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/memory/list?vault_id=__global__&status=active&sort={mode}",
                        headers={"X-WCTX-CSRF": csrf},
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        payload = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual([x["note_id"] for x in payload["items"]], expected)
                    for item in payload["items"]:
                        self.assertTrue(item["created_at"].endswith("+08:00"))
                        self.assertTrue(item["updated_at"].endswith("+08:00"))
            finally:
                srv.shutdown()
                srv.server_close()
                state.close()

            # Verify CLI `wctx memory list --sort ...`
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["memory", "list", "--config-dir", str(cfg_dir), "--sort", "created_asc"])
            self.assertEqual(rc, 0)
            cli_out = json.loads(buf.getvalue())
            self.assertEqual([x["note_id"] for x in cli_out["memories"]], [id_a, id_b, id_c])
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = cli_main(["memory", "list", "--config-dir", str(cfg_dir), "--sort", "updated_desc"])
            self.assertEqual(rc2, 0)
            cli_out2 = json.loads(buf2.getvalue())
            self.assertEqual([x["note_id"] for x in cli_out2["memories"]], [id_b, id_c, id_a])


if __name__ == "__main__":
    unittest.main()
