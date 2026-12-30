"""Track B PR-2 tests: async enrichment queue, lock order, barrier safety, pluggable OCR, CLI."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

from wiki_context.config import VaultConfig
from wiki_context.console import ConsoleState, _clear_mirrors_for_redaction
from wiki_context.enrichment import (
    BACKOFF_SCHEDULE_SEC,
    ENRICH_LOCK_FILENAME,
    ENRICH_QUEUE_FILENAME,
    EnrichmentQueue,
    HttpOCRProvider,
    OCRPageResult,
    _commit_phase_a_batch,
    process_vault_enrichment_once,
    reconcile_vault_enrichment_queue,
    resolve_vault_enrichment_providers,
)
from wiki_context.indexer import INDEX_SCHEMA_VERSION, rebuild_index
from wiki_context.policy import OCR_CONVERTERS
from wiki_context.search import BM25Index
from wiki_context.state_lock import file_lock
from wiki_context.sync import sync_vault


def _make_blank_pdf(path: Path, *, num_pages: int = 2) -> None:
    """Write a minimal valid PDF with `num_pages` empty pages (pure-scan stub)."""
    objs: list[bytes] = []
    kids = " ".join(f"{3 + i * 2} 0 R" for i in range(num_pages))
    objs.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    objs.append(f"2 0 obj << /Type /Pages /Kids [{kids}] /Count {num_pages} >> endobj\n".encode("ascii"))
    for i in range(num_pages):
        p_id = 3 + i * 2
        c_id = 4 + i * 2
        objs.append(
            f"{p_id} 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {c_id} 0 R >> endobj\n".encode("ascii")
        )
        objs.append(f"{c_id} 0 obj << /Length 0 >> stream\n\nendstream endobj\n".encode("ascii"))
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(bytes(out))


class _SlowMockHttpOCR:
    name = "http-ocr"
    is_remote_egress = True
    base_url = "http://127.0.0.1:18999"

    def __init__(self, *, delay_sec: float = 0.0, text_prefix: str = "OCR content page") -> None:
        self.delay_sec = delay_sec
        self.text_prefix = text_prefix
        self.calls = 0

    def engine_signature(self) -> str:
        return "mock-http-sig-v1"

    def extract_pages(self, pdf_or_img: Path, pages: list[int], *, cancel_event=None) -> list[OCRPageResult]:
        self.calls += 1
        if self.delay_sec > 0:
            time.sleep(self.delay_sec)
        return [
            OCRPageResult(
                page_num=p,
                markdown=f"# Heading\n\n{self.text_prefix} {p + 1} alpha-beta-code-ZX99-{p + 1} detailed engineering specification.",
                engine="http-ocr",
                usable=True,
            )
            for p in pages
        ]


class _MockHttpResp:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _MockHttpResp:
        return self

    def __exit__(self, *args) -> None:
        return None


class _MockOpener:
    def __init__(self, side_effects: list) -> None:
        self._side_effects = list(side_effects)
        self.calls = 0

    def open(self, req, timeout=None):
        self.calls += 1
        eff = self._side_effects.pop(0)
        if isinstance(eff, Exception):
            raise eff
        return _MockHttpResp(eff)


class TestPR2AsyncEnrichmentQueue(unittest.TestCase):
    def _init_vault(self, root: Path, *, cfg_extra: dict | None = None) -> Path:
        (root / "sources").mkdir(parents=True, exist_ok=True)
        (root / "mirrors").mkdir(parents=True, exist_ok=True)
        (root / "wiki").mkdir(parents=True, exist_ok=True)
        vcfg = {"name": "pr2-test", "layout": "en", "llm_egress": "allow", "enrich_profile": "tiered_http"}
        if cfg_extra:
            vcfg.update(cfg_extra)
        (root / "vault.json").write_text(json.dumps(vcfg), encoding="utf-8")
        return root

    def test_schema_version_and_ocr_converter_parity(self) -> None:
        self.assertEqual(INDEX_SCHEMA_VERSION, 2)
        for name in ("native-pdf+http-ocr", "native-pdf+local-cpu", "native-pdf+vlm", "native-pdf+cmd-ocr"):
            self.assertIn(name, OCR_CONVERTERS)

    def test_async_sync_nonblocking_then_enrich_splices_sentinels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = self._init_vault(Path(td) / "vault")
            cfg_dir = Path(td) / "home"
            cfg_dir.mkdir()
            pdf = vdir / "sources" / "scan.pdf"
            _make_blank_pdf(pdf, num_pages=2)
            slow_prov = _SlowMockHttpOCR(delay_sec=0.05)

            t0 = time.monotonic()
            rep = sync_vault(
                vdir,
                config_dir=cfg_dir,
                enrich_mode="async",
                enrich_profile="tiered_http",
                ocr_provider=HttpOCRProvider("http://127.0.0.1:18999"),
            )
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 10.0)
            self.assertEqual(rep["converted"], 1)
            self.assertEqual(rep.get("enqueued"), 2)

            manifest = json.loads((vdir / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["scan.pdf"]["enrich_state"], "pending")
            self.assertEqual(manifest["scan.pdf"]["enrich_profile"], "tiered_http")
            self.assertTrue((vdir / "mirrors" / ENRICH_QUEUE_FILENAME).is_file())

            # Inject slow mock provider via resolve_vault_enrichment_providers monkeypatch
            from wiki_context import enrichment as enr_mod

            orig_resolve = enr_mod.resolve_vault_enrichment_providers

            def _fake_resolve(cfg, **kw):
                res = orig_resolve(cfg, **kw)
                res.http_ocr = slow_prov  # type: ignore[assignment]
                res.engine_sig = slow_prov.engine_signature()
                return res

            # Re-enqueue under fake sig or patch queue to use same sig via reconcile
            with mock.patch.object(enr_mod, "resolve_vault_enrichment_providers", side_effect=_fake_resolve):
                enr_rep = process_vault_enrichment_once(
                    vdir,
                    config_dir=cfg_dir,
                    drain=True,
                    force_rebuild=True,
                )
            self.assertTrue(enr_rep["ok"])
            self.assertEqual(enr_rep["committed"], 2)
            self.assertEqual(slow_prov.calls, 1)

            md_text = (vdir / "mirrors" / "scan.pdf.md").read_text(encoding="utf-8")
            self.assertIn("<!-- wctx-page:1:begin engine=http-ocr asset=page-001.png -->", md_text)
            self.assertIn("<!-- wctx-page:2:begin engine=http-ocr asset=page-002.png -->", md_text)
            self.assertIn("<!-- wctx-page:1:end -->", md_text)
            self.assertIn("ZX99-1", md_text)
            self.assertIn("### Heading", md_text)  # Demoted heading

            manifest_after = json.loads((vdir / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_after["scan.pdf"]["enrich_state"], "done")
            self.assertEqual(manifest_after["scan.pdf"]["converter"], "native-pdf+http-ocr")
            sidecar_after = json.loads((vdir / "mirrors" / "scan.pdf.json").read_text(encoding="utf-8"))
            self.assertEqual(sidecar_after["visual_pages"], [])
            self.assertEqual(sidecar_after["enrichment"]["1"]["status"], "done")

    def test_clear_mirrors_preserves_sync_lock_inode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mirrors = Path(td) / "mirrors"
            idx_root = mirrors / ".index"
            prev_dir = mirrors / ".previous"
            idx_root.mkdir(parents=True)
            prev_dir.mkdir(parents=True)
            sync_lock = mirrors / ".sync.lock"
            sync_lock.write_text("lock", encoding="utf-8")
            orig_ino = os.stat(sync_lock).st_ino
            (mirrors / "doc.md").write_text("secret", encoding="utf-8")
            (prev_dir / "old.md").write_text("old secret", encoding="utf-8")
            (idx_root / "current.json").write_text("{}", encoding="utf-8")

            _clear_mirrors_for_redaction(mirrors, preserve_dir=idx_root)
            self.assertTrue(sync_lock.is_file())
            self.assertEqual(os.stat(sync_lock).st_ino, orig_ino)
            self.assertFalse((mirrors / "doc.md").exists())
            self.assertFalse(prev_dir.exists())
            self.assertTrue((idx_root / "current.json").is_file())

    def test_redaction_barrier_busy_keeps_pending_and_unlinks_queue(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "console_home"
            vdir = self._init_vault(
                Path(td) / "vault",
                cfg_extra={"redaction_state": "pending", "redaction_epoch": 1, "sensitive": True, "llm_egress": "only_local"},
            )
            (vdir / "sources" / "a.txt").write_text("hello clean world", encoding="utf-8")
            sync_vault(vdir, config_dir=cfg_dir, enrich_mode="none", rebuild=True)
            # Create dummy WAL queue file
            q = EnrichmentQueue(vdir / "mirrors")
            q.set_active_meta("tiered_http", "sig1")
            self.assertTrue(q.db_path.is_file())

            state = ConsoleState(config_dir=cfg_dir, enable_watcher=False, defer_vault_hydration=False)
            try:
                state._mutate_state(
                    lambda tx: tx.console["vaults"].append({"id": "v1", "path": str(vdir), "storage_mode": "in_place"})
                )
                # Hold mirrors/.sync.lock externally -> barrier must return REDACTION_IN_PROGRESS keeping "pending"
                with file_lock(vdir / "mirrors" / ".sync.lock", blocking=True):
                    res_busy = state._execute_redaction_barrier(
                        "v1",
                        vdir,
                        expected_epoch=1,
                        new_eff_egress="only_local",
                        lock_timeout_sec=0.25,
                    )
                self.assertFalse(res_busy["ok"])
                self.assertTrue(res_busy.get("busy"))
                self.assertEqual(res_busy["code"], "REDACTION_IN_PROGRESS")
                self.assertEqual(res_busy["redaction_state"], "pending")
                cfg_after_busy = VaultConfig.load(vdir, strict=True)
                self.assertEqual(cfg_after_busy.redaction_state, "pending")
                self.assertTrue(q.db_path.is_file())

                # Hold index/.enrich.lock externally -> also keeps "pending"
                with file_lock(vdir / "mirrors" / ".index" / ENRICH_LOCK_FILENAME, blocking=True):
                    res_busy2 = state._execute_redaction_barrier(
                        "v1",
                        vdir,
                        expected_epoch=1,
                        new_eff_egress="only_local",
                        lock_timeout_sec=0.25,
                    )
                self.assertTrue(res_busy2.get("busy"))
                self.assertEqual(VaultConfig.load(vdir, strict=True).redaction_state, "pending")

                # Release locks -> barrier completes, preserves .sync.lock inode, unlinks queue files
                sync_lock_p = vdir / "mirrors" / ".sync.lock"
                orig_ino = os.stat(sync_lock_p).st_ino
                with mock.patch("wiki_context.console.redact_vault_dingtalk_files", return_value={"ok": True}):
                    res_ok = state._execute_redaction_barrier(
                        "v1",
                        vdir,
                        expected_epoch=1,
                        new_eff_egress="only_local",
                        lock_timeout_sec=2.0,
                    )
                self.assertTrue(res_ok["ok"])
                self.assertEqual(res_ok["redaction_state"], "complete")
                self.assertTrue(sync_lock_p.is_file())
                self.assertEqual(os.stat(sync_lock_p).st_ino, orig_ino)
                self.assertFalse((vdir / "mirrors" / ENRICH_QUEUE_FILENAME).exists())
            finally:
                state.close()

    def test_orphan_pending_reconcile_self_heals(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = self._init_vault(Path(td) / "vault")
            cfg_dir = Path(td) / "home"
            cfg_dir.mkdir()
            pdf = vdir / "sources" / "orphan.pdf"
            _make_blank_pdf(pdf, num_pages=2)
            # Simulate crash between sync commit and enqueue: none mode then mark pending in manifest
            sync_vault(vdir, config_dir=cfg_dir, enrich_mode="none", rebuild=False)
            mf_p = vdir / "mirrors" / ".manifest.json"
            mf = json.loads(mf_p.read_text(encoding="utf-8"))
            mf["orphan.pdf"]["enrich_state"] = "pending"
            mf_p.write_text(json.dumps(mf), encoding="utf-8")
            self.assertFalse((vdir / "mirrors" / ENRICH_QUEUE_FILENAME).exists())

            cfg = VaultConfig.load(vdir, strict=True)
            prov_res = resolve_vault_enrichment_providers(
                cfg,
                config_dir=cfg_dir,
                ocr_provider=HttpOCRProvider("http://127.0.0.1:18999"),
            )
            q = EnrichmentQueue(cfg.mirrors_root)
            with file_lock(cfg.index_root / ENRICH_LOCK_FILENAME, blocking=True):
                enq = reconcile_vault_enrichment_queue(cfg, prov_res, q)
            self.assertEqual(enq, 2)
            self.assertTrue(q.has_active_or_done_job("orphan.pdf", mf["orphan.pdf"]["hash"], 1, prov_res.profile, prov_res.engine_sig))

    def test_stale_epoch_sig_hash_and_lease_commits_dropped(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = self._init_vault(Path(td) / "vault")
            cfg_dir = Path(td) / "home"
            cfg_dir.mkdir()
            pdf = vdir / "sources" / "fence.pdf"
            _make_blank_pdf(pdf, num_pages=1)
            sync_vault(vdir, config_dir=cfg_dir, enrich_mode="none", rebuild=False)
            cfg = VaultConfig.load(vdir, strict=True)
            mf = json.loads((vdir / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
            src_hash = mf["fence.pdf"]["hash"]
            prov_res = resolve_vault_enrichment_providers(
                cfg,
                config_dir=cfg_dir,
                ocr_provider=HttpOCRProvider("http://127.0.0.1:18999"),
            )
            q = EnrichmentQueue(cfg.mirrors_root)
            orig_md = (vdir / "mirrors" / "fence.pdf.md").read_text(encoding="utf-8")

            # Stale epoch
            q.enqueue_pages("fence.pdf", src_hash, [1], enrich_profile=prov_res.profile, engine_sig=prov_res.engine_sig, redaction_epoch=99)
            rows = q.claim_batch(lease_owner="w1", active_profile=prov_res.profile, active_engine_sig=prov_res.engine_sig)
            self.assertEqual(len(rows), 1)
            res = {1: OCRPageResult(page_num=0, markdown="stale text", engine="http-ocr", usable=True)}
            st = _commit_phase_a_batch(cfg, prov_res, q, rows, res, prov_res.http_ocr, vault_id="v1", config_dir=cfg_dir)  # type: ignore[arg-type]
            self.assertEqual(st["superseded"], 1)
            self.assertEqual(st["committed"], 0)
            self.assertEqual((vdir / "mirrors" / "fence.pdf.md").read_text(encoding="utf-8"), orig_md)

            # Stale source_hash
            q.enqueue_pages("fence.pdf", "deadbeef", [1], enrich_profile=prov_res.profile, engine_sig=prov_res.engine_sig, redaction_epoch=0)
            rows2 = q.claim_batch(lease_owner="w1", active_profile=prov_res.profile, active_engine_sig=prov_res.engine_sig)
            st2 = _commit_phase_a_batch(cfg, prov_res, q, rows2, res, prov_res.http_ocr, vault_id="v1", config_dir=cfg_dir)  # type: ignore[arg-type]
            self.assertEqual(st2["superseded"], 1)
            self.assertEqual((vdir / "mirrors" / "fence.pdf.md").read_text(encoding="utf-8"), orig_md)

    def test_near_dup_ocr_preserves_dup_group_suppression(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = self._init_vault(Path(td) / "vault")
            shared_body = (
                "# Spec\n\n"
                + ("Railway pantograph catenary maintenance procedure and wear limit checklist. " * 20)
                + "\n"
            )
            (vdir / "sources" / "doc_a.md").write_text(shared_body, encoding="utf-8")
            (vdir / "sources" / "doc_b.md").write_text(shared_body, encoding="utf-8")
            sync_vault(vdir, enrich_mode="none", rebuild=True)
            cfg = VaultConfig.load(vdir, strict=True)
            cur = json.loads((cfg.index_root / "current.json").read_text(encoding="utf-8"))
            gen_dir = cfg.index_root / cur["generation_id"]
            docs_map = {}
            for ln in (gen_dir / "docs.jsonl").read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    d = json.loads(ln)
                    if str(d.get("source") or "").startswith("sources/doc_"):
                        docs_map[d["source"]] = d
            self.assertEqual(len(docs_map), 2)
            self.assertEqual(docs_map["sources/doc_a.md"].get("duplicates"), ["sources/doc_b.md"])
            self.assertEqual(docs_map["sources/doc_b.md"].get("duplicate_of"), "sources/doc_a.md")
            sec_sources = [
                json.loads(ln).get("source")
                for ln in (gen_dir / "sections.jsonl").read_text(encoding="utf-8").splitlines()
                if ln.strip()
            ]
            # Duplicate doc's chunks remain suppressed cleanly (canonical only)
            self.assertEqual(sec_sources, ["sources/doc_a.md"])
            idx = BM25Index(vdir)
            try:
                hits = idx.search("pantograph catenary wear limit", k=5)
                self.assertTrue(hits)
                self.assertEqual(hits[0]["source"], "sources/doc_a.md")
            finally:
                idx.close()

    def test_http_ocr_circuit_breaker_and_backoff_and_ssrf(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            img = Path(td) / "p.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

            # SSRF blocks metadata IP and credentials
            with self.assertRaises(ValueError):
                HttpOCRProvider("http://169.254.169.254:80")
            with self.assertRaises(ValueError):
                HttpOCRProvider("http://user:pass@127.0.0.1:8000")

            # Circuit breaker opens after 5 consecutive 5xx failures
            err_500 = urllib.error.HTTPError("http://127.0.0.1:18000/v1/parse", 500, "err", {}, io.BytesIO(b""))
            opener = _MockOpener([err_500] * 6)
            prov = HttpOCRProvider("http://127.0.0.1:18000", breaker_threshold=5, breaker_cooldown_sec=60.0)
            with mock.patch("wiki_context.enrichment.build_safe_opener", return_value=(opener, "127.0.0.1")):
                for _ in range(5):
                    r = prov.extract_pages(img, [0])
                    self.assertEqual(r[0].error_code, "http_5xx")
                self.assertEqual(opener.calls, 5)
                r6 = prov.extract_pages(img, [0])
                self.assertEqual(r6[0].error_code, "http_5xx")
                self.assertIn("circuit_open", r6[0].warnings[0])
                self.assertEqual(opener.calls, 5)  # Skipped HTTP call while circuit open

            # Redirect blocked cleanly as terminal
            opener_red = _MockOpener([RuntimeError("Redirect blocked by SSRF policy (HTTP 302)")])
            prov2 = HttpOCRProvider("http://127.0.0.1:18000")
            with mock.patch("wiki_context.enrichment.build_safe_opener", return_value=(opener_red, "127.0.0.1")):
                r_red = prov2.extract_pages(img, [0])
                self.assertEqual(r_red[0].error_code, "redirect_blocked")

            # Backoff schedule honors 15 -> 60 -> 300 and Retry-After
            q = EnrichmentQueue(Path(td) / "mirrors")
            q.enqueue_pages("a.pdf", "h1", [1], enrich_profile="tiered_http", engine_sig="s1", redaction_epoch=0, max_attempts=3)
            c1 = q.claim_batch(lease_owner="w", active_profile="tiered_http", active_engine_sig="s1")[0]
            t_before = time.time()
            st = q.mark_retry(c1, "http_429", retry_after_sec=45.0)
            self.assertEqual(st, "pending")
            self.assertEqual(BACKOFF_SCHEDULE_SEC, (15.0, 60.0, 300.0))
            conn = q._connect()
            try:
                nr = float(conn.execute("SELECT next_retry_at FROM jobs").fetchone()["next_retry_at"])
                self.assertGreaterEqual(nr - t_before, 44.0)
            finally:
                conn.close()

    def test_cli_sync_enrich_async_and_enrich_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = self._init_vault(Path(td) / "vault")
            (vdir / "sources" / "note.md").write_text("# Note\n\nPlain text note for CLI test.\n", encoding="utf-8")
            env = dict(os.environ)
            env["WCTX_HOME"] = str(Path(td) / "home")
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            p1 = subprocess.run(
                [sys.executable, "-m", "wiki_context.cli", "sync", "--vault", str(vdir), "--enrich", "async"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(p1.returncode, 0, msg=p1.stderr)
            out1 = json.loads(p1.stdout)
            self.assertEqual(out1["converted"], 1)

            p2 = subprocess.run(
                [sys.executable, "-m", "wiki_context.cli", "enrich", "--vault", str(vdir), "--once"],
                capture_output=True,
                text=True,
                env=env,
                timeout=30,
                check=False,
            )
            self.assertEqual(p2.returncode, 0, msg=p2.stderr)
            out2 = json.loads(p2.stdout)
            self.assertTrue(out2["ok"])

    def test_first_time_onboard_and_managed_vault_enqueue_async_immediately(self) -> None:
        from wiki_context.scaffold import create_managed_vault, onboard_folder

        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "home"
            cfg_dir.mkdir()
            (cfg_dir / "console.json").write_text(
                json.dumps({"llm_compiler": {"ocr_http_url": "http://127.0.0.1:18999"}}),
                encoding="utf-8",
            )
            src_dir = Path(td) / "raw_docs"
            src_dir.mkdir()
            _make_blank_pdf(src_dir / "scan_managed.pdf", num_pages=2)
            ws_dir = Path(td) / "ws_managed"
            create_managed_vault(
                ws_dir,
                source_dir=src_dir,
                config_dir=cfg_dir,
                vault_id="vm1",
                enrich_mode="async",
            )
            mf_m = json.loads((ws_dir / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(mf_m["scan_managed.pdf"]["enrich_state"], "pending")
            self.assertTrue((ws_dir / "mirrors" / ENRICH_QUEUE_FILENAME).is_file())

            inplace_dir = Path(td) / "raw_inplace"
            inplace_dir.mkdir()
            _make_blank_pdf(inplace_dir / "scan_inplace.pdf", num_pages=1)
            onboard_folder(
                inplace_dir,
                config_dir=cfg_dir,
                vault_id="vi1",
                enrich_mode="async",
            )
            mf_i = json.loads((inplace_dir / "mirrors" / ".manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(mf_i["scan_inplace.pdf"]["enrich_state"], "pending")
            self.assertTrue((inplace_dir / "mirrors" / ENRICH_QUEUE_FILENAME).is_file())

    def test_plan_compilation_skips_pending_and_invalidates_after_enrichment(self) -> None:
        from wiki_context.compiler import plan_compilation
        from wiki_context.time_utils import iso_shanghai

        with tempfile.TemporaryDirectory() as td:
            vdir = self._init_vault(Path(td) / "vault")
            cfg_dir = Path(td) / "home"
            cfg_dir.mkdir()
            pdf = vdir / "sources" / "scan_comp.pdf"
            _make_blank_pdf(pdf, num_pages=1)
            sync_vault(vdir, config_dir=cfg_dir, enrich_mode="none", rebuild=False)
            # Write rich enough mirror body so _is_stub_mirror is False
            mirror_p = vdir / "mirrors" / "scan_comp.pdf.md"
            mirror_p.write_text(
                "---\nsource: \"sources/scan_comp.pdf\"\n---\n\n# Scan Doc\n\n" + ("Detailed extracted spec body. " * 12) + "\n",
                encoding="utf-8",
            )
            mf_p = vdir / "mirrors" / ".manifest.json"
            mf = json.loads(mf_p.read_text(encoding="utf-8"))
            src_hash = mf["scan_comp.pdf"]["hash"]

            # While pending, plan_compilation must skip it
            mf["scan_comp.pdf"]["enrich_state"] = "pending"
            mf_p.write_text(json.dumps(mf), encoding="utf-8")
            p_pending = plan_compilation(vdir)
            self.assertNotIn("sources/scan_comp.pdf", p_pending["uncompiled_sources"])

            # Once done, plan_compilation includes it
            mf["scan_comp.pdf"]["enrich_state"] = "done"
            mf_p.write_text(json.dumps(mf), encoding="utf-8")
            p_done = plan_compilation(vdir)
            self.assertIn("sources/scan_comp.pdf", p_done["uncompiled_sources"])

            # Write a compiled Wiki page referencing it with older mtime
            wp = vdir / "wiki" / "scan_summary.md"
            wp.write_text(
                "---\ntitle: \"Scan Summary\"\ntype: topic\nstatus: draft\nsources:\n  - sources/scan_comp.pdf\nsource_hashes:\n  \"sources/scan_comp.pdf\": \"" + src_hash + "\"\n---\n\n# Scan Summary\n\nInitial shell.\n",
                encoding="utf-8",
            )
            old_ts = time.time() - 120.0
            os.utime(wp, (old_ts, old_ts))
            mf["scan_comp.pdf"]["enriched_at"] = iso_shanghai()
            mf_p.write_text(json.dumps(mf), encoding="utf-8")
            p_stale = plan_compilation(vdir)
            self.assertIn("scan_summary.md", p_stale["stale_pages"])

    def test_console_llm_status_persists_ocr_http_url_and_ocr_ready(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg_dir = Path(td) / "console_home"
            state = ConsoleState(config_dir=cfg_dir, enable_watcher=False, defer_vault_hydration=False)
            try:
                saved = state.save_llm_compiler_config({"ocr_http_url": "http://127.0.0.1:18000"})
                self.assertEqual(saved["ocr_http_url"], "http://127.0.0.1:18000")
                self.assertTrue(saved["ocr_ready"])
                status = state.get_llm_compiler_status()
                self.assertEqual(status["ocr_http_url"], "http://127.0.0.1:18000")
                self.assertTrue(status["ocr_ready"])
            finally:
                state.close()


if __name__ == "__main__":
    unittest.main()
