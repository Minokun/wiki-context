"""Unit tests for native zero-dependency Axure RP (`.rp`) prototype extraction."""

from __future__ import annotations

import gzip
import json
import os
import struct
import sys
import tempfile
import unittest
import uuid
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.extract import extract_document, supports_native  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.policy import source_skip_reason  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _encode_varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _lz4_literal_only_block(raw: bytes) -> bytes:
    """Encode raw bytes as a valid LZ4 block containing literals only."""
    n = len(raw)
    if n < 15:
        return bytes([n << 4]) + raw
    out = bytearray([0xF0])
    rem = n - 15
    while rem >= 255:
        out.append(255)
        rem -= 255
    out.append(rem)
    out.extend(raw)
    return bytes(out)


class _BdomBuilder:
    """Minimal writer for Axure RP 9/10/11 binary DOM streams matching `axure_rp._parse_bdom`."""

    def __init__(self) -> None:
        self.strs: list[str] = []
        self.str_idx: dict[str, int] = {}
        self.guids: list[str] = []
        self.guid_idx: dict[str, int] = {}
        self.body = bytearray()

    def s(self, text: str) -> int:
        if text not in self.str_idx:
            self.strs.append(text)
            self.str_idx[text] = len(self.strs)
        return self.str_idx[text]

    def g(self, hex_id: str | None = None) -> tuple[str, int]:
        gid = (hex_id or uuid.uuid4().hex).replace("-", "").lower()
        if gid not in self.guid_idx:
            self.guids.append(gid)
            self.guid_idx[gid] = len(self.guids)
        return gid, self.guid_idx[gid]

    def _enc_val(self, val) -> bytes:
        if isinstance(val, tuple) and val:
            kind = val[0]
            if kind == "ref":
                return struct.pack("<II", 3, self.g(val[1])[1])
            if kind == "guid":
                return struct.pack("<II", 17, self.g(val[1])[1])
            if kind == "pair19":
                return struct.pack("<III", 19, self.s(val[1]), self.g(val[2])[1])
            if kind == "map":
                buf = bytearray(struct.pack("<II", 1, len(val[1])))
                for k, v in val[1]:
                    buf.extend(self._enc_val(k))
                    buf.extend(self._enc_val(v))
                return bytes(buf)
            if kind == "list":
                buf = bytearray(struct.pack("<II", 2, len(val[1])))
                for item in val[1]:
                    buf.extend(self._enc_val(item))
                return bytes(buf)
        if isinstance(val, bool):
            return struct.pack("<IB", 25, 1 if val else 0)
        if isinstance(val, int):
            return struct.pack("<Ii", 5, val)
        if isinstance(val, float):
            return struct.pack("<Id", 6, val)
        if isinstance(val, str):
            return struct.pack("<II", 8, self.s(val))
        raise TypeError(f"Unsupported bdom test value: {val!r}")

    def add_obj(self, obj_id: str, obj_type: str, props: list[tuple[str, object]]) -> str:
        gid, gidx = self.g(obj_id)
        tidx = self.s(obj_type)
        self.body.extend(struct.pack("<5I", 9, gidx, tidx, 1, len(props)))
        for k, v in props:
            self.body.extend(self._enc_val(k))
            self.body.extend(self._enc_val(v))
        return gid

    def build(self, root_id: str) -> bytes:
        _, ridx = self.g(root_id)
        hdr = struct.pack("<6I", 27, 9, 0, 1, 0, 50001)
        stbl = bytearray(struct.pack("<II", 31, len(self.strs)))
        for text in self.strs:
            enc = text.encode("utf-8")
            stbl.extend(struct.pack("<I", len(enc)))
            stbl.extend(enc)
        gtbl = bytearray(struct.pack("<II", 30, len(self.guids)))
        for gid in self.guids:
            gtbl.extend(uuid.UUID(hex=gid).bytes_le)
        graph = bytearray(struct.pack("<III", 26, 15, ridx))
        graph.extend(self.body)
        graph.extend(struct.pack("<I", 28))
        return hdr + bytes(stbl) + bytes(gtbl) + bytes(graph)


def _rtb(text: str):
    return ("map", [
        ("attributed-string", ("map", [
            ("Paragraphs", ("list", [
                ("map", [
                    ("Inlines", ("list", [
                        ("map", [("Text", text)]),
                    ])),
                ]),
            ])),
        ])),
    ])


def _style_xy(b: _BdomBuilder, x: float, y: float) -> str:
    sid = uuid.uuid4().hex
    b.add_obj(sid, "Axure:Style", [
        ("PropList", ("list", [
            ("map", [
                ("Value", ("map", [("X", x), ("Y", y)])),
            ]),
        ])),
    ])
    return sid


def _build_synthetic_rp9(path: Path) -> None:
    page1_id = uuid.uuid4().hex
    page2_id = uuid.uuid4().hex
    panel_state_id = uuid.uuid4().hex

    # Panel state package
    ps = _BdomBuilder()
    ps_root = uuid.uuid4().hex
    ps_diag = uuid.uuid4().hex
    ps_txt = uuid.uuid4().hex
    ps.add_obj(ps_txt, "Axure:DiagramObject:VectorShape", [
        ("MyStyle", ("ref", _style_xy(ps, 10.0, 20.0))),
        ("RichTextBlock", _rtb("阈值超限报警说明")),
        ("tooltip", "超过 15mm 触发二级告警"),
    ])
    ps.add_obj(ps_diag, "Axure:PanelDiagram", [
        ("Name", "告警详情"),
        ("diagram-objects", ("list", [("ref", ps_txt)])),
    ])
    ps.add_obj(ps_root, "Axure:PanelState", [("diagram", ("ref", ps_diag))])
    panel_state_bytes = ps.build(ps_root)

    # Page 1: nested Layer containing widgets + DynamicPanel + Annotation + Link to Page 2
    p1 = _BdomBuilder()
    p1_root = uuid.uuid4().hex
    p1_diag = uuid.uuid4().hex
    w_right = uuid.uuid4().hex
    w_left = uuid.uuid4().hex
    w_row2 = uuid.uuid4().hex
    layer_id = uuid.uuid4().hex
    dp_id = uuid.uuid4().hex
    ann_id = uuid.uuid4().hex
    link_id = uuid.uuid4().hex
    tgt_id = uuid.uuid4().hex

    p1.add_obj(w_right, "Axure:DiagramObject:VectorShape", [
        ("MyStyle", ("ref", _style_xy(p1, 220.0, 10.0))),
        ("RichTextBlock", _rtb("右侧状态")),
    ])
    p1.add_obj(w_left, "Axure:DiagramObject:VectorShape", [
        ("MyStyle", ("ref", _style_xy(p1, 20.0, 12.0))),
        ("RichTextBlock", _rtb("轨道巡检主控台")),
    ])
    p1.add_obj(w_row2, "Axure:DiagramObject:VectorShape", [
        ("MyStyle", ("ref", _style_xy(p1, 20.0, 60.0))),
        ("RichTextBlock", _rtb("TQI重复性统计")),
    ])
    p1.add_obj(dp_id, "Axure:DiagramObject:DynamicPanel", [
        ("name-block", ("map", [("text", "告警弹窗")])),
        ("panel-diagrams", ("list", [("pair19", "Axure:PanelState", panel_state_id)])),
    ])
    p1.add_obj(layer_id, "Axure:DiagramObject:Layer", [
        ("DiagramObjects", ("list", [("ref", w_right), ("ref", w_left), ("ref", dp_id)])),
    ])
    p1.add_obj(ann_id, "Axure:Annotation", [
        ("property-name-id-to-name-text", ("map", [("note1", "交互备注")])),
        ("property-name-id-to-value", ("map", [("note1", "点击列表行跳转至详情页")])),
    ])
    p1.add_obj(tgt_id, "Axure:InteractionTarget", [
        ("target-page-id", ("pair19", "Axure:Page", page2_id)),
    ])
    p1.add_obj(link_id, "Axure:InteractionLinkWindowAction", [
        ("target", ("ref", tgt_id)),
    ])
    p1.add_obj(p1_diag, "Axure:Diagram", [
        ("diagram-objects", ("list", [("ref", layer_id), ("ref", w_row2)])),
    ])
    p1.add_obj(p1_root, "Axure:Page", [("diagram", ("ref", p1_diag))])
    page1_bytes = p1.build(p1_root)

    # Page 2: simple child page
    p2 = _BdomBuilder()
    p2_root = uuid.uuid4().hex
    p2_diag = uuid.uuid4().hex
    p2_w = uuid.uuid4().hex
    p2.add_obj(p2_w, "Axure:DiagramObject:VectorShape", [
        ("MyStyle", ("ref", _style_xy(p2, 10.0, 10.0))),
        ("RichTextBlock", _rtb("缺陷明细与定位里程 K12+340")),
    ])
    p2.add_obj(p2_diag, "Axure:Diagram", [("diagram-objects", ("list", [("ref", p2_w)]))])
    p2.add_obj(p2_root, "Axure:Page", [("diagram", ("ref", p2_diag))])
    page2_bytes = p2.build(p2_root)

    # DesignDocument with hierarchical sitemap: Page 1 -> Page 2
    dd_fixed = _BdomBuilder()
    dd_root2 = uuid.uuid4().hex
    pi1b = dd_fixed.add_obj(uuid.uuid4().hex, "Axure:PackageInfo", [
        ("package-id", ("pair19", "Axure:Page", page1_id)),
        ("package-name", "巡检概览"),
    ])
    pi2b = dd_fixed.add_obj(uuid.uuid4().hex, "Axure:PackageInfo", [
        ("package-id", ("pair19", "Axure:Page", page2_id)),
        ("package-name", "缺陷详情"),
    ])
    n2 = dd_fixed.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", []))])
    n1 = dd_fixed.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", [("ref", n2)]))])
    tr = dd_fixed.add_obj(uuid.uuid4().hex, "Axure:Tree", [("children", ("list", [("ref", n1)]))])
    nt_buf = [
        (("ref", n1), ("pair19", "Axure:PackageInfo", page1_id)),
        (("ref", n2), ("pair19", "Axure:PackageInfo", page2_id)),
    ]
    smap_id = uuid.uuid4().hex
    smap_gid, smap_gidx = dd_fixed.g(smap_id)
    dd_fixed.body.extend(struct.pack("<5I", 9, smap_gidx, dd_fixed.s("Axure:SiteTreeMap"), 1, 2))
    dd_fixed.body.extend(dd_fixed._enc_val("node-table"))
    dd_fixed.body.extend(struct.pack("<II", 1, len(nt_buf)))
    for k, v in nt_buf:
        dd_fixed.body.extend(dd_fixed._enc_val(k))
        dd_fixed.body.extend(dd_fixed._enc_val(v))
    dd_fixed.body.extend(dd_fixed._enc_val("tree"))
    dd_fixed.body.extend(dd_fixed._enc_val(("ref", tr)))
    dd_fixed.add_obj(dd_root2, "Axure:DesignDocument", [
        ("PackageInfos", ("list", [("ref", pi1b), ("ref", pi2b)])),
        ("sitemap", ("ref", smap_id)),
    ])
    dd_bytes = dd_fixed.build(dd_root2)
    ver_bytes = b"<BreakingChanges><Change><Version>9.0.0.0</Version></Change></BreakingChanges>"

    # Pack parts store + LZ4-compressed JSON manifest
    store = bytearray()

    def _add_part(payload: bytes, *, gz: bool = True) -> int:
        off = len(store)
        body = gzip.compress(payload) if gz else payload
        store.extend(struct.pack("<II", 0, len(body)))
        store.extend(body)
        return off

    off_dd = _add_part(dd_bytes, gz=True)
    off_ver = _add_part(ver_bytes, gz=False)
    off_p1 = _add_part(page1_bytes, gz=True)
    off_ps = _add_part(panel_state_bytes, gz=True)
    off_p2 = _add_part(page2_bytes, gz=True)

    manifest = {
        "root": {
            "parts": {
                "DesignDocument": off_dd,
                "9.0.0.3746.version": off_ver,
            },
            "children": {
                page1_id: {
                    "parts": {"package": off_p1},
                    "children": {
                        panel_state_id: {"parts": {"package": off_ps}},
                    },
                },
                page2_id: {
                    "parts": {"package": off_p2},
                },
            },
        }
    }
    m_raw = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    m_lz4 = _lz4_literal_only_block(m_raw)
    m_sec = b"\x01" + _encode_varint(len(m_raw)) + _encode_varint(len(m_lz4)) + m_lz4
    header = b"\xac\xef\x09\x00" + struct.pack("<I", len(m_sec)) + m_sec
    path.write_bytes(header + bytes(store))


class TestAxureRpExtraction(unittest.TestCase):
    def test_synthetic_rp9_extracts_hierarchy_layers_panels_annotations_and_links(self):
        with tempfile.TemporaryDirectory() as td:
            rp_path = Path(td) / "轨巡原型.rp"
            _build_synthetic_rp9(rp_path)
            self.assertTrue(supports_native(rp_path))

            doc = extract_document(rp_path)
            self.assertEqual(doc.method, "axure-rp")
            self.assertTrue(doc.usable)
            self.assertEqual(doc.page_count, 2)
            self.assertEqual(doc.metadata["axure_version"], "9.0.0.3746")
            self.assertEqual(doc.warnings, [])

            md = doc.markdown
            self.assertIn("# 轨巡原型（Axure RP 原型）", md)
            self.assertIn("## 页面结构（Sitemap）", md)
            self.assertIn("  - 缺陷详情", md)
            # Visual left-to-right row ordering inside nested Layer
            self.assertIn("轨道巡检主控台 | 右侧状态", md)
            self.assertIn("TQI重复性统计", md)
            # Dynamic panel expanded from child package with tooltip
            self.assertIn("### 动态面板：告警弹窗 / 告警详情", md)
            self.assertIn("阈值超限报警说明 (超过 15mm 触发二级告警)", md)
            # Annotation & link target
            self.assertIn("交互备注：点击列表行跳转至详情页", md)
            self.assertIn("交互跳转：缺陷详情", md)
            # Child page
            self.assertIn("## 页面 2：巡检概览 / 缺陷详情", md)
            self.assertIn("缺陷明细与定位里程 K12+340", md)

    def test_legacy_zip_rp_and_corrupted_rp(self):
        with tempfile.TemporaryDirectory() as td:
            zip_rp = Path(td) / "legacy.rp"
            with zipfile.ZipFile(zip_rp, "w") as zf:
                zf.writestr("page_1.xml", "<Page><Title>接触网状态监测原型</Title><Text>弓网接触力曲线与告警阈值说明</Text></Page>")
            doc_zip = extract_document(zip_rp)
            self.assertEqual(doc_zip.method, "axure-rp-zip")
            self.assertTrue(doc_zip.usable)
            self.assertIn("接触网状态监测原型", doc_zip.markdown)

            bad_rp = Path(td) / "corrupted.rp"
            bad_rp.write_bytes(b"NOT-AN-AXURE-RP-FILE")
            doc_bad = extract_document(bad_rp)
            self.assertEqual(doc_bad.method, "axure-rp")
            self.assertFalse(doc_bad.usable)
            self.assertTrue(doc_bad.warnings)

    def test_policy_admits_large_rp_up_to_50mb(self):
        with tempfile.TemporaryDirectory() as td:
            rp_path = Path(td) / "demo.rp"
            rp_path.write_bytes(b"x")
            fake_stat = os.stat_result((0o100644, 0, 0, 1, 0, 0, 25 * 1024 * 1024, 0, 0, 0))
            with mock.patch.object(Path, "stat", return_value=fake_stat):
                self.assertIsNone(source_skip_reason(rp_path, "demo.rp"))

    def test_end_to_end_sync_and_mcp_context_search(self):
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "kb"
            init_vault(vault, name="产品原型库", layout="zh")
            _build_synthetic_rp9(vault / "史料" / "轨巡原型.rp")

            rep = sync_vault(vault, rebuild=True)
            self.assertEqual(rep["converted"], 1)
            self.assertEqual(rep["failed"], 0)
            self.assertTrue((vault / "史料_md" / "轨巡原型.rp.md").is_file())

            svc = KBService(vault)
            try:
                res = svc.tool_context({"question": "TQI重复性统计 阈值超限报警说明"})
                self.assertIn("轨巡原型.rp", res["context_markdown"])
                self.assertIn("超过 15mm 触发二级告警", res["context_markdown"])
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
