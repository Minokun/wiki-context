"""Track B PR-3 tests: remote /v1/visual live egress meta, JSON fallback merge, two-point fence, UI flags."""

from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from wiki_context.assistant import CancelToken, select_turn_tool_schemas
from wiki_context.assistant_tools import AgentToolExecutor, EvidencePool
from wiki_context.console import (
    _fetch_remote_vaults_cancellable,
    _resolve_effective_visual_target_url,
    probe_remote_gateway,
)
from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server
from wiki_context.mcp_server import KBService
from wiki_context.remote_client import RemoteVaultClient, RemoteVaultRef
from wiki_context.sync import sync_vault

_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def _make_blank_pdf(path: Path, *, num_pages: int = 15) -> None:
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


class TestPR3RemoteVisual(unittest.TestCase):
    def _build_gateway(self, vdir: Path, *, llm_egress: str = "allow", sensitive: bool = False):
        (vdir / "sources").mkdir(parents=True, exist_ok=True)
        (vdir / "mirrors").mkdir(parents=True, exist_ok=True)
        (vdir / "wiki").mkdir(parents=True, exist_ok=True)
        (vdir / "vault.json").write_text(
            json.dumps({"name": "rem-kb", "layout": "en", "llm_egress": llm_egress, "sensitive": sensitive}),
            encoding="utf-8",
        )
        (vdir / "sources" / "fig.png").write_bytes(_TINY_PNG)
        (vdir / "sources" / "readme.md").write_text("# Readme\n\nRemote visual test vault.\n", encoding="utf-8")
        sync_vault(vdir, include_all_images=True, enrich_mode="none", rebuild=True)

        raw_tok = "test-secret-token"
        reg = TokenRegistry(env_tokens=f"alice:{raw_tok}")
        gw = MultiVaultGateway({"rem": vdir}, tokens=reg, enforce_sensitive_env=False)
        srv = create_http_server(gw, host="127.0.0.1", port=0)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return gw, srv, t, f"http://127.0.0.1:{port}", raw_tok

    def test_gateway_visual_emits_egress_meta_on_header_and_json_fallback_and_forbid_serves_caller(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gw, srv, t, base_url, tok = self._build_gateway(Path(td) / "v", llm_egress="forbid")
            try:
                # 1) image/* path carries live egress meta in X-WCTX-Visual-Meta
                client = RemoteVaultClient(Path(td) / "cfg")
                ref = RemoteVaultRef(vault_id="rem-local", gateway_url=base_url, remote_vault_id="rem")
                blocks, is_err = client.inspect_visual(ref, {"source": "sources/fig.png"}, token_override=tok)
                self.assertFalse(is_err)
                self.assertIsInstance(blocks, list)
                meta = json.loads(blocks[0]["text"])  # type: ignore[index]
                self.assertEqual(meta["vault_llm_egress"], "forbid")
                self.assertEqual(meta["llm_egress"], "forbid")
                self.assertTrue(meta["force_omit_query"])
                # is_service_private() returns True for forbid vaults in gateway.py
                self.assertTrue(meta["sensitive"])

                # 2) JSON fallback path (Accept: application/json) emits top-level AND content[0]["text"]
                req = urllib.request.Request(
                    f"{base_url}/v1/visual",
                    data=json.dumps({"vault": "rem", "source": "sources/fig.png"}).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {tok}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5.0) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(payload["vault_llm_egress"], "forbid")
                self.assertEqual(payload["llm_egress"], "forbid")
                self.assertTrue(payload["force_omit_query"])
                inner_meta = json.loads(payload["content"][0]["text"])
                self.assertEqual(inner_meta["vault_llm_egress"], "forbid")
                self.assertEqual(inner_meta["llm_egress"], "forbid")

                # 3) RemoteVaultClient JSON-fallback merges top-level egress keys into content[0]["text"]
                fake_json = json.dumps({
                    "content": [{"type": "image", "data": base64.b64encode(_TINY_PNG).decode("ascii"), "mimeType": "image/png"}],
                    "vault_llm_egress": "only_local",
                    "llm_egress": "only_local",
                    "force_omit_query": True,
                    "sensitive": True,
                }).encode("utf-8")
                with mock.patch.object(client, "_request_raw", return_value=(200, {"content-type": "application/json"}, fake_json)):
                    merged_blocks, merged_err = client.inspect_visual(ref, {"source": "sources/fig.png"}, token_override=tok)
                self.assertFalse(merged_err)
                merged_meta = json.loads(merged_blocks[0]["text"])  # type: ignore[index]
                self.assertEqual(merged_meta["vault_llm_egress"], "only_local")
                self.assertEqual(merged_meta["llm_egress"], "only_local")
                self.assertTrue(merged_meta["sensitive"])
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
                gw.close()

    def test_gateway_trims_verbose_keys_before_dropping_egress_in_header(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gw, srv, t, base_url, tok = self._build_gateway(Path(td) / "v", llm_egress="allow")
            try:
                huge_assets = [f"very-long-asset-name-{i:04d}.png" for i in range(250)]
                orig_fn = gw.services["rem"].tool_inspect_visual

                def _big_meta(args, **kw):
                    blks, err = orig_fn(args, **kw)
                    if not err and isinstance(blks, list) and blks:
                        m = json.loads(blks[0]["text"])
                        m["available_assets"] = huge_assets
                        blks[0]["text"] = json.dumps(m)
                    return blks, err

                with mock.patch.object(gw.services["rem"], "tool_inspect_visual", side_effect=_big_meta):
                    req = urllib.request.Request(
                        f"{base_url}/v1/visual",
                        data=json.dumps({"vault": "rem", "source": "sources/fig.png"}).encode("utf-8"),
                        headers={
                            "Authorization": f"Bearer {tok}",
                            "Content-Type": "application/json",
                            "Accept": "image/*",
                        },
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5.0) as resp:
                        hdr = resp.headers.get("X-WCTX-Visual-Meta")
                        self.assertIsNotNone(hdr)
                        parsed_hdr = json.loads(hdr or "{}")
                        self.assertEqual(parsed_hdr["vault_llm_egress"], "allow")
                        # env token has no explicit llm_egress_policy -> effective is undeclared
                        self.assertEqual(parsed_hdr["llm_egress"], "undeclared")
                        self.assertNotIn("available_assets", parsed_hdr)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
                gw.close()

    def test_two_point_remote_visual_egress_fence(self) -> None:
        pool = EvidencePool()
        vmeta = {
            "rem1": {
                "id": "rem1",
                "name": "Remote KB",
                "kind": "remote",
                "sensitive": False,
                "vault_llm_egress": "allow",
                "llm_egress": "allow",
                "undeclared_confirmed": True,
                "supports_visual": True,
                "remote_visual_allowed": True,
            }
        }
        img_blk = {"type": "image", "data": base64.b64encode(_TINY_PNG).decode("ascii"), "mimeType": "image/png"}

        # 1) Missing live egress meta -> fail closed 403
        ex_missing = AgentToolExecutor(
            pool=pool,
            vault_meta=vmeta,
            supports_vision=True,
            main_llm_base_url="https://api.openai.com/v1",
            remote_visual_fn=lambda *a: [{"type": "text", "text": json.dumps({"asset": "fig.png"})}, img_blk],
        )
        r_miss = ex_missing._prepare_kb_inspect_visual({"vault": "rem1", "source": "sources/fig.png"}, CancelToken())
        self.assertEqual(r_miss["direct_result"]["code"], 403)

        # 2) Mid-turn tightening (allow preflight -> forbid live) -> discard PNG, return 403 BEFORE VLM bypass
        vlm_called = []

        class _SpyVLM:
            base_url = "https://api.openai.com/v1"

            def caption_image(self, p):
                vlm_called.append(p)
                return "should not run"

        ex_tight = AgentToolExecutor(
            pool=pool,
            vault_meta=vmeta,
            supports_vision=False,
            vlm_ready=True,
            effective_vlm_base_url="https://api.openai.com/v1",
            vlm_provider=_SpyVLM(),
            remote_visual_fn=lambda *a: [
                {"type": "text", "text": json.dumps({"vault_llm_egress": "forbid", "llm_egress": "forbid", "sensitive": True})},
                img_blk,
            ],
        )
        r_tight = ex_tight._prepare_kb_inspect_visual({"vault": "rem1", "source": "sources/fig.png"}, CancelToken())
        self.assertEqual(r_tight["direct_result"]["code"], 403)
        self.assertEqual(vlm_called, [])
        self.assertNotIn("b64", r_tight)

        # 3) 429 VISUAL_BUSY degrades cleanly
        ex_busy = AgentToolExecutor(
            pool=pool,
            vault_meta=vmeta,
            supports_vision=True,
            main_llm_base_url="https://api.openai.com/v1",
            remote_visual_fn=lambda *a: {"error": "busy", "code": "VISUAL_BUSY"},
        )
        r_busy = ex_busy._prepare_kb_inspect_visual({"vault": "rem1", "source": "sources/fig.png"}, CancelToken())
        self.assertEqual(r_busy["direct_result"]["code"], 429)
        self.assertIn("VISUAL_BUSY", r_busy["direct_result"]["tool_text"])

        # 4) Remote allow succeeds with valid live egress meta
        ex_ok = AgentToolExecutor(
            pool=pool,
            vault_meta=vmeta,
            supports_vision=True,
            main_llm_base_url="https://api.openai.com/v1",
            remote_visual_fn=lambda *a: [
                {"type": "text", "text": json.dumps({"vault_llm_egress": "allow", "llm_egress": "allow", "sensitive": False})},
                img_blk,
            ],
        )
        r_ok = ex_ok._prepare_kb_inspect_visual({"vault": "rem1", "source": "sources/fig.png"}, CancelToken())
        self.assertEqual(r_ok["mode"], "multimodal")
        self.assertTrue(r_ok["b64"])

    def test_partial_asset_pdf_and_legacy_12p_page15_render(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vdir = Path(td) / "v"
            (vdir / "sources").mkdir(parents=True)
            (vdir / "mirrors").mkdir(parents=True)
            (vdir / "wiki").mkdir(parents=True)
            pdf = vdir / "sources" / "big.pdf"
            _make_blank_pdf(pdf, num_pages=15)
            sync_vault(vdir, enrich_mode="none", rebuild=True)

            # Simulate legacy partial-asset sidecar with page_count=12 and page-001.png pre-extracted
            sc_p = vdir / "mirrors" / "big.pdf.json"
            sc = json.loads(sc_p.read_text(encoding="utf-8"))
            sc["page_count"] = 12
            sc["metadata"] = {}
            sc["assets"] = [{"asset_id": "page-001.png", "name": "page-001.png", "page_num": 0, "mime": "image/png"}]
            sc_p.write_text(json.dumps(sc), encoding="utf-8")
            (vdir / "mirrors" / ".assets" / "big.pdf").mkdir(parents=True, exist_ok=True)
            (vdir / "mirrors" / ".assets" / "big.pdf" / "page-001.png").write_bytes(_TINY_PNG)

            svc = KBService(vdir)
            try:
                blks, is_err = svc.tool_inspect_visual({"source": "sources/big.pdf", "asset": "page-015.png"})
                self.assertFalse(is_err, msg=str(blks))
                self.assertTrue(any(b.get("type") == "image" for b in blks))  # type: ignore[union-attr]
            finally:
                svc.close()

    def test_console_preflight_probe_and_assistant_schema_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gw, srv, t, base_url, tok = self._build_gateway(Path(td) / "v", llm_egress="allow")
            try:
                fetched = _fetch_remote_vaults_cancellable(base_url, tok, cancel_token=CancelToken())
                self.assertTrue(fetched["rem"]["supports_visual"])
                self.assertEqual(fetched["rem"]["vault_llm_egress"], "allow")

                probed = probe_remote_gateway(base_url, tok)
                self.assertTrue(probed["vaults"][0]["supports_visual"])
                self.assertEqual(probed["vaults"][0]["vault_llm_egress"], "allow")
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
                gw.close()

        # Assistant tool selection honors has_visual_vault while preserving has_local_vault default
        tools_default_remote = select_turn_tool_schemas("请看这张架构图", visual_ready=True, has_local_vault=False)
        self.assertNotIn("kb_inspect_visual", [t["function"]["name"] for t in tools_default_remote])
        tools_remote_vis = select_turn_tool_schemas(
            "请看这张架构图",
            visual_ready=True,
            has_local_vault=False,
            has_visual_vault=True,
        )
        self.assertIn("kb_inspect_visual", [t["function"]["name"] for t in tools_remote_vis])

        # Shared target URL helper
        self.assertEqual(
            _resolve_effective_visual_target_url(
                {"supports_vision": False, "vlm_ready": True, "effective_vlm_base_url": "http://127.0.0.1:11434/v1", "base_url": "https://api.openai.com/v1"}
            ),
            "http://127.0.0.1:11434/v1",
        )
        self.assertEqual(
            _resolve_effective_visual_target_url(
                {"supports_vision": True, "vlm_ready": False, "effective_vlm_base_url": "", "base_url": "https://api.openai.com/v1"}
            ),
            "https://api.openai.com/v1",
        )


if __name__ == "__main__":
    unittest.main()
