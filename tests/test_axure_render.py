"""Unit, security, CLI, and Console endpoint tests for Axure RP visual rendering."""

from __future__ import annotations

import base64
import gzip
import json
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.axure_render import (  # noqa: E402
    export_rp_visuals,
    extract_rp_visual_ir,
    inspect_rp_file,
    render_rp_html,
    render_rp_page_svg,
    render_rp_page_svg_by_index,
)
from wiki_context.cli import main as cli_main  # noqa: E402
from wiki_context.console import ConsoleState, _classify_source_file_kind, create_console_server  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402

# Valid 1x1 red PNG
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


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


class _RichBdomBuilder:
    """BDOM writer supporting tag-4 byte blobs (images) and style PropLists."""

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
            if kind == "bytes":
                raw = bytes(val[1])
                return struct.pack("<II", 4, len(raw)) + raw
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


def _doa(prop_id: int, val):
    return ("map", [("DOAName", prop_id), ("Value", val)])


def _solid_fill(argb_u32: int):
    signed = argb_u32 - 0x100000000 if argb_u32 >= 0x80000000 else argb_u32
    return ("map", [("fill-type", "solid"), ("fill-color", signed)])


def _rtb(text: str, *, size_pt: float = 10.5, color_u32: int = 0xFF112233):
    signed_c = color_u32 - 0x100000000 if color_u32 >= 0x80000000 else color_u32
    return ("map", [
        ("attributed-string", ("map", [
            ("Paragraphs", ("list", [
                ("map", [
                    ("HorizontalAlignment", 0),
                    ("Inlines", ("list", [
                        ("map", [
                            ("Text", text),
                            ("Family", "Applied Font"),
                            ("Size", size_pt),
                            ("Weight", 600),
                            ("Style", 0),
                            ("Underline", False),
                            ("Strikethrough", False),
                            ("Color", signed_c),
                        ]),
                    ])),
                ]),
            ])),
        ])),
    ])


def _cp_pt(x: float, y: float, seg: bool = True):
    nan = float("nan")
    return ("map", [
        ("Path", ("map", [("X", x), ("Y", y)])),
        ("LowerHandle", ("map", [("X", nan), ("Y", nan)])),
        ("HigherHandle", ("map", [("X", nan), ("Y", nan)])),
        ("HigherSegmentExists", seg),
    ])


def _build_rich_rp9(path: Path, *, include_xss: bool = False) -> tuple[str, str]:
    """Build a synthetic RP9 container exercising styles, gradients, images, Bezier, panels, layers, links."""
    page1_id = uuid.uuid4().hex
    page2_id = uuid.uuid4().hex
    state0_id = uuid.uuid4().hex
    state1_id = uuid.uuid4().hex
    dp_id = uuid.uuid4().hex
    base_canon_id = uuid.uuid4().hex
    base_alias_id = uuid.uuid4().hex

    # Panel state 0
    ps0 = _RichBdomBuilder()
    ps0_root = uuid.uuid4().hex
    ps0_diag = uuid.uuid4().hex
    ps0_pds = uuid.uuid4().hex
    ps0_st = ps0.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 10.0), ("Y", 10.0)])),
            _doa(-1073741719, ("map", [("Width", 180.0), ("Height", 40.0)])),
            _doa(-1073741817, _solid_fill(0xFFDBEAFE)),
        ])),
    ])
    ps0_w = ps0.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 0),
        ("MyStyle", ("ref", ps0_st)),
        ("RichTextBlock", _rtb("默认面板态文本")),
    ])
    ps0.add_obj(ps0_pds, "Axure:PanelDiagramStyle", [
        ("PropList", ("list", [_doa(-1073741817, _solid_fill(0xFF1E293B))])),
    ])
    ps0.add_obj(ps0_diag, "Axure:PanelDiagram", [
        ("Name", "收起"),
        ("PanelDiagramStyle", ("ref", ps0_pds)),
        ("diagram-objects", ("list", [("ref", ps0_w)])),
    ])
    ps0.add_obj(ps0_root, "Axure:PanelState", [("diagram", ("ref", ps0_diag))])

    # Panel state 1
    ps1 = _RichBdomBuilder()
    ps1_root = uuid.uuid4().hex
    ps1_diag = uuid.uuid4().hex
    ps1_st = ps1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 10.0), ("Y", 10.0)])),
            _doa(-1073741719, ("map", [("Width", 220.0), ("Height", 40.0)])),
            _doa(-1073741817, _solid_fill(0xFFDCFCE7)),
        ])),
    ])
    ps1_w = ps1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 0),
        ("MyStyle", ("ref", ps1_st)),
        ("RichTextBlock", _rtb("展开态专属内容")),
    ])
    ps1.add_obj(ps1_diag, "Axure:PanelDiagram", [
        ("Name", "展开"),
        ("diagram-objects", ("list", [("ref", ps1_w)])),
    ])
    ps1.add_obj(ps1_root, "Axure:PanelState", [("diagram", ("ref", ps1_diag))])

    # Page 1
    p1 = _RichBdomBuilder()
    p1_root = uuid.uuid4().hex
    p1_diag = uuid.uuid4().hex

    # Inherited popup card using alias -> canon style (white fill from DesignDocument StyleSheet)
    st_card = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741824, base_alias_id),
            _doa(-1073741723, ("map", [("X", 20.0), ("Y", 20.0)])),
            _doa(-1073741719, ("map", [("Width", 300.0), ("Height", 120.0)])),
            _doa(-1073741753, 8.0),
        ])),
    ])
    card_text = '<script>alert(1)</script>" onload="alert(1)' if include_xss else "接触网巡检看板"
    w_card = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 0),
        ("MyStyle", ("ref", st_card)),
        ("RichTextBlock", _rtb(card_text, size_pt=12.0)),
        ("tooltip", '<img src=x onerror=alert(1)>' if include_xss else "主卡片"),
    ])

    # Transparent shape (0x00FFFFFF) -> fill="none"
    st_trans = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 340.0), ("Y", 20.0)])),
            _doa(-1073741719, ("map", [("Width", 100.0), ("Height", 40.0)])),
            _doa(-1073741817, _solid_fill(0x00FFFFFF)),
            _doa(-1073741809, 0.0),
        ])),
    ])
    w_trans = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 0),
        ("MyStyle", ("ref", st_trans)),
        ("RichTextBlock", _rtb("透明标签")),
    ])

    # Linear-gradient clickable button linking to Page 2
    st_grad = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 20.0), ("Y", 160.0)])),
            _doa(-1073741719, ("map", [("Width", 160.0), ("Height", 44.0)])),
            _doa(-1073741817, ("map", [
                ("fill-type", "linear-gradient"),
                ("fill-center-point", ("map", [("X", 0.0), ("Y", 0.5)])),
                ("fill-axis1", ("map", [("X", 1.0), ("Y", 0.5)])),
                ("fill-offsets", ("list", [0.0, 1.0])),
                ("fill-colors", ("list", [-14321409, -14850842])),
            ])),
            _doa(-1073741753, 6.0),
        ])),
    ])
    imap_id = uuid.uuid4().hex
    ac_node = p1.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", []))])
    cs_node = p1.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", [("ref", ac_node)]))])
    ev_node = p1.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", [("ref", cs_node)]))])
    itree = p1.add_obj(uuid.uuid4().hex, "Axure:Tree", [("children", ("list", [("ref", ev_node)]))])
    ev_obj = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionEvent", [("event-type", 16)])
    cs_obj = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionCase", [("Description", "")])
    tgt_p2 = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionTarget", [
        ("target-page-id", ("pair19", "Axure:Page", page2_id)),
    ])
    ac_obj = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionLinkWindowAction", [("target", ("ref", tgt_p2))])
    p1.add_obj(imap_id, "Axure:InteractionTreeMap", [
        ("tree", ("ref", itree)),
        ("node-table", ("map", [
            (("ref", ev_node), ("ref", ev_obj)),
            (("ref", cs_node), ("ref", cs_obj)),
            (("ref", ac_node), ("ref", ac_obj)),
        ])),
    ])
    w_btn = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 0),
        ("MyStyle", ("ref", st_grad)),
        ("InteractionMap", ("ref", imap_id)),
        ("RichTextBlock", _rtb("进入详情页", color_u32=0xFFFFFFFF)),
    ])

    # Open horizontal line (Shape=29)
    st_line = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 20.0), ("Y", 220.0)])),
            _doa(-1073741719, ("map", [("Width", 400.0), ("Height", 2.0)])),
            _doa(-1073741816, _solid_fill(0xFF94A3B8)),
            _doa(-1073741809, 2.0),
            _doa(-1073741808, 3),
        ])),
    ])
    w_line = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 29),
        ("ControlPoints", ("list", [("list", [_cp_pt(0.0, 0.5, True), _cp_pt(1.0, 0.5, False)])])),
        ("MyStyle", ("ref", st_line)),
    ])

    # Custom closed Bezier triangle (Shape=300)
    st_poly = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 200.0), ("Y", 160.0)])),
            _doa(-1073741719, ("map", [("Width", 50.0), ("Height", 50.0)])),
            _doa(-1073741817, _solid_fill(0xFFF59E0B)),
        ])),
    ])
    w_poly = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 300),
        ("ControlPoints", ("list", [("list", [_cp_pt(0.5, 0.0, True), _cp_pt(1.0, 1.0, True), _cp_pt(0.0, 1.0, True)])])),
        ("MyStyle", ("ref", st_poly)),
    ])

    # Two widgets sharing the SAME PNG image (dedup by Hash) -> ImageBox + VectorShape
    img_blob = ("map", [("Stream", ("bytes", _TINY_PNG)), ("Extension", ""), ("Hash", "samehash==")])
    st_img1 = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 360.0), ("Y", 80.0)])),
            _doa(-1073741719, ("map", [("Width", 48.0), ("Height", 48.0)])),
            _doa(-1073741797, img_blob),
        ])),
    ])
    w_img1 = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:ImageBox", [("MyStyle", ("ref", st_img1))])
    st_img2 = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 420.0), ("Y", 80.0)])),
            _doa(-1073741719, ("map", [("Width", 48.0), ("Height", 48.0)])),
            _doa(-1073741797, img_blob),
        ])),
    ])
    w_img2 = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [("Shape", 0), ("MyStyle", ("ref", st_img2))])

    # Checkbox & RadioButton
    st_cb = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 20.0), ("Y", 240.0)])),
            _doa(-1073741719, ("map", [("Width", 120.0), ("Height", 24.0)])),
        ])),
    ])
    w_cb = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:Checkbox", [
        ("MyStyle", ("ref", st_cb)),
        ("Selected", True),
        ("RichTextBlock", _rtb("仅看告警")),
    ])
    st_rb = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 160.0), ("Y", 240.0)])),
            _doa(-1073741719, ("map", [("Width", 120.0), ("Height", 24.0)])),
        ])),
    ])
    w_rb = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:RadioButton", [
        ("MyStyle", ("ref", st_rb)),
        ("Selected", True),
        ("RichTextBlock", _rtb("实时模式")),
    ])

    # Layer with non-zero offset (must NOT shift children!)
    st_layer = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [_doa(-1073741723, ("map", [("X", 99.0), ("Y", 88.0)]))])),
    ])
    w_layer = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:Layer", [
        ("MyStyle", ("ref", st_layer)),
        ("DiagramObjects", ("list", [("ref", w_card)])),
    ])

    # DynamicPanel (2 states)
    st_dp = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 20.0), ("Y", 290.0)])),
            _doa(-1073741719, ("map", [("Width", 260.0), ("Height", 80.0)])),
            _doa(-1073741817, _solid_fill(0xFF0F172A)),
        ])),
    ])
    p1.add_obj(dp_id, "Axure:DiagramObject:DynamicPanel", [
        ("name-block", ("map", [("text", "详情面板")])),
        ("MyStyle", ("ref", st_dp)),
        ("fit-to-content", False),
        ("panel-diagrams", ("list", [
            ("pair19", "Axure:PanelState", state0_id),
            ("pair19", "Axure:PanelState", state1_id),
        ])),
    ])

    # Dangerous javascript: link (must be dropped!)
    if include_xss:
        js_imap = uuid.uuid4().hex
        jac = p1.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", []))])
        jcs = p1.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", [("ref", jac)]))])
        jev = p1.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", [("ref", jcs)]))])
        jtree = p1.add_obj(uuid.uuid4().hex, "Axure:Tree", [("children", ("list", [("ref", jev)]))])
        jev_o = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionEvent", [("event-type", 16)])
        jcs_o = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionCase", [("Description", "")])
        jlit = p1.add_obj(uuid.uuid4().hex, "Axure:Expr:StringLiteral", [("value", "javascript:alert(1)")])
        jtgt = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionTarget", [("target-literal", ("ref", jlit))])
        jac_o = p1.add_obj(uuid.uuid4().hex, "Axure:InteractionLinkWindowAction", [("target", ("ref", jtgt))])
        p1.add_obj(js_imap, "Axure:InteractionTreeMap", [
            ("tree", ("ref", jtree)),
            ("node-table", ("map", [
                (("ref", jev), ("ref", jev_o)),
                (("ref", jcs), ("ref", jcs_o)),
                (("ref", jac), ("ref", jac_o)),
            ])),
        ])
        st_js = p1.add_obj(uuid.uuid4().hex, "Axure:Style", [
            ("PropList", ("list", [
                _doa(-1073741723, ("map", [("X", 300.0), ("Y", 240.0)])),
                _doa(-1073741719, ("map", [("Width", 80.0), ("Height", 30.0)])),
            ])),
        ])
        w_js = p1.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
            ("Shape", 0),
            ("MyStyle", ("ref", st_js)),
            ("InteractionMap", ("ref", js_imap)),
            ("RichTextBlock", _rtb("恶意链接")),
        ])
    else:
        w_js = None

    ann_text = '<script>alert("ann")</script>' if include_xss else "点击按钮跳至详情页"
    p1.add_obj(uuid.uuid4().hex, "Axure:Annotation", [
        ("property-name-id-to-name-text", ("map", [("n1", "备注")])),
        ("property-name-id-to-value", ("map", [("n1", ann_text)])),
    ])

    diag_refs = [
        ("ref", w_layer), ("ref", w_card), ("ref", w_trans), ("ref", w_btn),
        ("ref", w_line), ("ref", w_poly), ("ref", w_img1), ("ref", w_img2),
        ("ref", w_cb), ("ref", w_rb), ("ref", dp_id),
    ]
    if w_js:
        diag_refs.append(("ref", w_js))
    p1.add_obj(p1_diag, "Axure:Diagram", [("diagram-objects", ("list", diag_refs))])

    # Page.StyleCache with Default style
    p1.add_obj(p1_root, "Axure:Page", [
        ("diagram", ("ref", p1_diag)),
        ("StyleCache", ("map", [("Styles", ("list", [
            ("map", [
                ("Info", ("map", [("Name", "Default"), ("Id", uuid.uuid4().hex)])),
                ("Props", ("list", [_doa(-1073741817, _solid_fill(0xFFF8FAFC))])),
            ]),
        ]))])),
    ])

    # Page 2
    p2 = _RichBdomBuilder()
    p2_root = uuid.uuid4().hex
    p2_diag = uuid.uuid4().hex
    st_p2 = p2.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("PropList", ("list", [
            _doa(-1073741723, ("map", [("X", 40.0), ("Y", 40.0)])),
            _doa(-1073741719, ("map", [("Width", 260.0), ("Height", 60.0)])),
            _doa(-1073741817, _solid_fill(0xFFFFFFFF)),
        ])),
    ])
    w_p2 = p2.add_obj(uuid.uuid4().hex, "Axure:DiagramObject:VectorShape", [
        ("Shape", 0),
        ("MyStyle", ("ref", st_p2)),
        ("RichTextBlock", _rtb("详情页内容 K12+340")),
    ])
    p2.add_obj(p2_diag, "Axure:Diagram", [("diagram-objects", ("list", [("ref", w_p2)]))])
    p2.add_obj(p2_root, "Axure:Page", [("diagram", ("ref", p2_diag))])

    # DesignDocument with StyleSheet + GuidToDuplicate
    dd = _RichBdomBuilder()
    dd_root = uuid.uuid4().hex
    st_canon = dd.add_obj(uuid.uuid4().hex, "Axure:Style", [
        ("Id", base_canon_id),
        ("style-name", "Box 1"),
        ("PropList", ("list", [
            _doa(-2147483641, _solid_fill(0xFFFFFFFF)),
            _doa(-2147483640, _solid_fill(0xFFCBD5E1)),
            _doa(-2147483633, 1.0),
        ])),
    ])
    dd.add_obj(uuid.uuid4().hex, "Axure:StyleSheet", [
        ("GuidToDuplicate", ("map", [(base_alias_id, base_canon_id)])),
        ("CustomStyles", ("list", [("ref", st_canon)])),
    ])
    p1_title = '<script>alert("t")</script>总览' if include_xss else "巡检总览"
    pi1 = dd.add_obj(uuid.uuid4().hex, "Axure:PackageInfo", [
        ("package-id", ("pair19", "Axure:Page", page1_id)),
        ("package-name", p1_title),
    ])
    pi2 = dd.add_obj(uuid.uuid4().hex, "Axure:PackageInfo", [
        ("package-id", ("pair19", "Axure:Page", page2_id)),
        ("package-name", "缺陷详情"),
    ])
    n2 = dd.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", []))])
    n1 = dd.add_obj(uuid.uuid4().hex, "Axure:Node", [("children", ("list", [("ref", n2)]))])
    tr = dd.add_obj(uuid.uuid4().hex, "Axure:Tree", [("children", ("list", [("ref", n1)]))])
    smap_id = uuid.uuid4().hex
    _, smap_gidx = dd.g(smap_id)
    dd.body.extend(struct.pack("<5I", 9, smap_gidx, dd.s("Axure:SiteTreeMap"), 1, 2))
    dd.body.extend(dd._enc_val("node-table"))
    dd.body.extend(struct.pack("<II", 1, 2))
    for k, v in [
        (("ref", n1), ("pair19", "Axure:PackageInfo", page1_id)),
        (("ref", n2), ("pair19", "Axure:PackageInfo", page2_id)),
    ]:
        dd.body.extend(dd._enc_val(k))
        dd.body.extend(dd._enc_val(v))
    dd.body.extend(dd._enc_val("tree"))
    dd.body.extend(dd._enc_val(("ref", tr)))
    dd.add_obj(dd_root, "Axure:DesignDocument", [
        ("PackageInfos", ("list", [("ref", pi1), ("ref", pi2)])),
        ("sitemap", ("ref", smap_id)),
    ])

    store = bytearray()

    def _add(payload: bytes, gz: bool = True) -> int:
        off = len(store)
        body = gzip.compress(payload) if gz else payload
        store.extend(struct.pack("<II", 0, len(body)))
        store.extend(body)
        return off

    manifest = {
        "root": {
            "parts": {
                "DesignDocument": _add(dd.build(dd_root)),
                "9.0.0.3746.version": _add(b"<Version>9.0.0.3746</Version>", gz=False),
            },
            "children": {
                page1_id: {
                    "parts": {"package": _add(p1.build(p1_root))},
                    "children": {
                        state0_id: {"parts": {"package": _add(ps0.build(ps0_root))}},
                        state1_id: {"parts": {"package": _add(ps1.build(ps1_root))}},
                    },
                },
                page2_id: {"parts": {"package": _add(p2.build(p2_root))}},
            },
        }
    }
    m_raw = json.dumps(manifest, ensure_ascii=False).encode("utf-8")
    m_lz4 = _lz4_literal_only_block(m_raw)
    m_sec = b"\x01" + _encode_varint(len(m_raw)) + _encode_varint(len(m_lz4)) + m_lz4
    path.write_bytes(b"\xac\xef\x09\x00" + struct.pack("<I", len(m_sec)) + m_sec + bytes(store))
    return page1_id, dp_id


class TestAxureRender(unittest.TestCase):
    def test_visual_ir_svg_features_and_panel_switching(self):
        with tempfile.TemporaryDirectory() as td:
            rp_path = Path(td) / "rich.rp"
            _p1_id, dp_id = _build_rich_rp9(rp_path)

            meta = inspect_rp_file(rp_path)
            self.assertEqual(meta["page_count"], 2)
            self.assertEqual(meta["axure_version"], "9.0.0.3746")
            self.assertEqual(len(meta["pages"][0]["dynamic_panels"]), 1)
            self.assertEqual(len(meta["pages"][0]["link_hotspots"]), 1)
            self.assertEqual(meta["pages"][0]["link_hotspots"][0]["target_page_idx"], 1)

            ir = extract_rp_visual_ir(rp_path, include_images=True)
            # PNG shared across ImageBox + VectorShape must be deduplicated to 1 asset
            self.assertEqual(len(ir["assets"]), 1)
            only_asset = next(iter(ir["assets"].values()))
            self.assertEqual(only_asset["mime"], "image/png")

            # Layer child deduplicated and NOT shifted by Layer (99, 88)
            p0_widgets = ir["pages"][0]["widgets"]
            card = next(w for w in p0_widgets if w.get("plain_text") == "接触网巡检看板")
            self.assertEqual((card["x"], card["y"]), (20.0, 20.0))
            self.assertEqual(sum(1 for w in p0_widgets if w.get("plain_text") == "接触网巡检看板"), 1)
            # Inherited white fill resolved via GuidToDuplicate alias -> Box 1
            self.assertEqual(card["style"]["fill"]["color"], "#ffffff")

            # Transparent 0x00FFFFFF fill decoded to none
            trans = next(w for w in p0_widgets if w.get("plain_text") == "透明标签")
            self.assertEqual(trans["style"]["fill"]["type"], "none")

            # Default state SVG vs switched state SVG
            svg0 = render_rp_page_svg(ir, 0)
            ET.fromstring(svg0)
            self.assertIn("默认面板态文本", svg0)
            self.assertNotIn("展开态专属内容", svg0)
            self.assertIn("<linearGradient", svg0)
            self.assertIn("data:image/png;base64,", svg0)
            self.assertIn("#1e293b", svg0)  # PanelDiagramStyle background
            self.assertIn("stroke-dasharray", svg0)  # dashed line
            self.assertIn("仅看告警", svg0)
            self.assertIn("实时模式", svg0)
            self.assertIn('data-link-page-idx="1"', svg0)

            svg1 = render_rp_page_svg(ir, 0, panel_states={dp_id: 1})
            ET.fromstring(svg1)
            self.assertIn("展开态专属内容", svg1)
            self.assertNotIn("默认面板态文本", svg1)

            # Fast single-page path
            svg_fast, fast_meta = render_rp_page_svg_by_index(rp_path, 1)
            ET.fromstring(svg_fast)
            self.assertEqual(fast_meta["title"], "缺陷详情")
            self.assertIn("详情页内容 K12+340", svg_fast)

            # Offline HTML export contains single asset table + dp_frags + no raw </script> breakout
            html_out = render_rp_html(ir)
            self.assertIn('id="rpData"', html_out)
            self.assertIn("dp_frags", html_out)
            self.assertIn("展开态专属内容", html_out)
            self.assertEqual(html_out.count("data:image/png;base64,"), 1)

    def test_xss_escaping_and_javascript_url_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            rp_path = Path(td) / "xss.rp"
            _build_rich_rp9(rp_path, include_xss=True)
            ir = extract_rp_visual_ir(rp_path, include_images=True)
            svg = render_rp_page_svg(ir, 0)
            root = ET.fromstring(svg)
            self.assertNotIn("<script", svg.lower())
            self.assertNotIn('onload="alert', svg.lower())
            self.assertNotIn("javascript:", svg.lower())
            self.assertEqual(root.tag.endswith("svg"), True)

            html_out = render_rp_html(ir)
            self.assertNotIn("<script>alert(1)</script>", html_out)
            self.assertNotIn("<script>alert(\"t\")</script>", html_out)
            self.assertNotIn("javascript:alert(1)", html_out.lower())
            # Escaped inside JSON safely
            self.assertIn("<\\/script>", html_out)

    def test_legacy_zip_fallback_and_cli_export(self):
        with tempfile.TemporaryDirectory() as td:
            zip_rp = Path(td) / "old.rp"
            with zipfile.ZipFile(zip_rp, "w") as zf:
                zf.writestr("p1.xml", "<Page><Title>旧版原型页</Title><Text>弓网检测参数说明</Text></Page>")
            ir = extract_rp_visual_ir(zip_rp)
            self.assertEqual(ir["container"], "zip")
            self.assertEqual(ir["page_count"], 1)
            svg = render_rp_page_svg(ir, 0)
            ET.fromstring(svg)
            self.assertIn("旧版原型页", svg)

            rich_rp = Path(td) / "demo.rp"
            _build_rich_rp9(rich_rp)

            out_html = Path(td) / "out.html"
            self.assertEqual(cli_main(["rp-export", str(rich_rp), "-o", str(out_html), "--format", "html"]), 0)
            self.assertTrue(out_html.is_file())
            self.assertIn("巡检总览", out_html.read_text(encoding="utf-8"))

            out_svg = Path(td) / "p0.svg"
            self.assertEqual(cli_main(["rp-export", str(rich_rp), "-o", str(out_svg), "--format", "svg", "--page", "0"]), 0)
            ET.fromstring(out_svg.read_text(encoding="utf-8"))

            out_both = Path(td) / "both"
            self.assertEqual(cli_main(["rp-export", str(rich_rp), "-o", str(out_both), "--format", "both"]), 0)
            self.assertTrue((out_both / "index.html").is_file())
            self.assertEqual(len(list((out_both / "pages").glob("*.svg"))), 2)

            rep = export_rp_visuals(rich_rp, Path(td) / "svgs_dir", fmt="svg")
            self.assertEqual(len(rep["written"]), 2)

    def test_console_rp_endpoints_security_and_private_vault(self):
        self.assertEqual(_classify_source_file_kind(Path("foo.rp")), "axure")

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg_dir = base / "cfg"
            vault_dir = base / "kb"
            priv_dir = base / "priv_kb"
            init_vault(vault_dir, name="原型库", layout="zh")
            init_vault(priv_dir, name="敏感原型库", layout="zh")
            _p1, dp_id = _build_rich_rp9(vault_dir / "史料" / "demo.rp")
            (vault_dir / "史料" / "note.txt").write_text("hello", encoding="utf-8")
            _build_rich_rp9(priv_dir / "史料" / "secret.rp")
            sync_vault(vault_dir, rebuild=True)
            sync_vault(priv_dir, rebuild=True)

            # Mark priv_kb sensitive in vault.json
            pj = priv_dir / "vault.json"
            pdoc = json.loads(pj.read_text(encoding="utf-8"))
            pdoc["sensitive"] = True
            pj.write_text(json.dumps(pdoc, ensure_ascii=False), encoding="utf-8")

            state = ConsoleState(
                config_dir=cfg_dir,
                extra_vault_specs={"proto": vault_dir, "secret_proto": priv_dir},
                client_home=base / "home",
                enable_watcher=False,
            )
            try:
                cdata = state._load_console_data()
                asst = cdata.setdefault("assistant", {})
                asst["enabled"] = True
                asst["enabled_vaults"] = {"proto": {"mode": "enabled"}, "secret_proto": {"mode": "enabled"}}
                asst["llm"] = {
                    "mode": "custom",
                    "provider": "custom",
                    "base_url": "http://127.0.0.1:11434/v1",
                    "model": "local-test",
                }
                state._save_console_data(cdata)
                server = create_console_server(state, host="127.0.0.1", port=0)
                port = server.server_address[1]
                t = threading.Thread(target=server.serve_forever, daemon=True)
                t.start()
                try:
                    import re as _re

                    with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r_home:
                        home_html = r_home.read().decode("utf-8")
                    m_csrf = _re.search(r'"csrfToken":\s*"([^"]+)"', home_html)
                    self.assertIsNotNone(m_csrf)
                    csrf = m_csrf.group(1)

                    def _post(path: str, payload: dict) -> tuple[int, dict]:
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}{path}",
                            data=json.dumps(payload).encode("utf-8"),
                            headers={
                                "Content-Type": "application/json",
                                "X-WCTX-CSRF": csrf,
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                            method="POST",
                        )
                        try:
                            with urllib.request.urlopen(req, timeout=10) as r:
                                return r.status, json.loads(r.read().decode("utf-8"))
                        except urllib.error.HTTPError as e:
                            return e.code, json.loads(e.read().decode("utf-8"))

                    def _get(path: str) -> tuple[int, bytes, dict[str, str]]:
                        req = urllib.request.Request(
                            f"http://127.0.0.1:{port}{path}",
                            headers={
                                "X-WCTX-CSRF": csrf,
                                "Origin": f"http://127.0.0.1:{port}",
                            },
                            method="GET",
                        )
                        try:
                            with urllib.request.urlopen(req, timeout=10) as r:
                                return r.status, r.read(), {k.lower(): v for k, v in r.headers.items()}
                        except urllib.error.HTTPError as e:
                            return e.code, e.read(), {k.lower(): v for k, v in e.headers.items()}

                    # 1. rp-preview
                    st, body = _post("/api/assistant/rp-preview", {"vault_id": "proto", "source": "史料/demo.rp"})
                    self.assertEqual(st, 200)
                    self.assertEqual(body["kind"], "axure")
                    self.assertEqual(body["page_count"], 2)

                    # Non-.rp rejected with 400
                    st_bad, _ = _post("/api/assistant/rp-preview", {"vault_id": "proto", "source": "史料/note.txt"})
                    self.assertEqual(st_bad, 400)

                    # Path traversal blocked
                    st_trav, _ = _post("/api/assistant/rp-preview", {"vault_id": "proto", "source": "史料/../../etc/passwd"})
                    self.assertIn(st_trav, (400, 403, 404))

                    # 2. rp-page-svg with CSP & panel_states switching
                    qs_default = urllib.parse.urlencode({"vault_id": "proto", "source": "史料/demo.rp", "page_idx": "0"})
                    st_s0, data_s0, hdr_s0 = _get(f"/api/assistant/rp-page-svg?{qs_default}")
                    self.assertEqual(st_s0, 200)
                    self.assertIn("image/svg+xml", hdr_s0.get("content-type", ""))
                    self.assertEqual(hdr_s0.get("x-content-type-options"), "nosniff")
                    self.assertIn("default-src 'none'", hdr_s0.get("content-security-policy", ""))
                    ET.fromstring(data_s0)
                    self.assertIn("默认面板态文本", data_s0.decode("utf-8"))

                    qs_sw = urllib.parse.urlencode({
                        "vault_id": "proto",
                        "source": "史料/demo.rp",
                        "page_idx": "0",
                        "panel_states": json.dumps({dp_id: 1}),
                    })
                    st_s1, data_s1, _ = _get(f"/api/assistant/rp-page-svg?{qs_sw}")
                    self.assertEqual(st_s1, 200)
                    self.assertIn("展开态专属内容", data_s1.decode("utf-8"))

                    # Out-of-range page returns 404
                    qs_oor = urllib.parse.urlencode({"vault_id": "proto", "source": "史料/demo.rp", "page_idx": "99"})
                    st_oor, _, _ = _get(f"/api/assistant/rp-page-svg?{qs_oor}")
                    self.assertEqual(st_oor, 404)

                    # 3. rp-export (html & svg)
                    qs_ex_h = urllib.parse.urlencode({"vault_id": "proto", "source": "史料/demo.rp", "format": "html"})
                    st_eh, data_eh, hdr_eh = _get(f"/api/assistant/rp-export?{qs_ex_h}")
                    self.assertEqual(st_eh, 200)
                    self.assertIn("attachment", hdr_eh.get("content-disposition", ""))
                    self.assertEqual(hdr_eh.get("x-content-type-options"), "nosniff")
                    self.assertIn("rpData", data_eh.decode("utf-8"))

                    qs_ex_s = urllib.parse.urlencode({"vault_id": "proto", "source": "史料/demo.rp", "format": "svg", "page_idx": "1"})
                    st_es, data_es, hdr_es = _get(f"/api/assistant/rp-export?{qs_ex_s}")
                    self.assertEqual(st_es, 200)
                    self.assertIn("attachment", hdr_es.get("content-disposition", ""))
                    ET.fromstring(data_es)
                    self.assertIn("详情页内容", data_es.decode("utf-8"))

                    # 4. Private vault renders in-memory without creating disk preview files
                    previews_root = cfg_dir / "workspaces" / "src-preview" / "previews"
                    before_dirs = set(previews_root.iterdir()) if previews_root.is_dir() else set()
                    qs_priv = urllib.parse.urlencode({"vault_id": "secret_proto", "source": "史料/secret.rp", "page_idx": "0"})
                    st_pr, data_pr, _ = _get(f"/api/assistant/rp-page-svg?{qs_priv}")
                    self.assertEqual(st_pr, 200)
                    ET.fromstring(data_pr)
                    after_dirs = set(previews_root.iterdir()) if previews_root.is_dir() else set()
                    self.assertEqual(before_dirs, after_dirs)
                finally:
                    server.shutdown()
                    server.server_close()
            finally:
                state.close()


class TestAxureMcpVisual(unittest.TestCase):
    def test_mcp_inspect_visual_png_thumb_svg_html_and_size_guard(self):
        from unittest import mock
        from wiki_context.mcp_server import KBService

        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "kb"
            init_vault(vault, name="原型库", layout="zh")
            _build_rich_rp9(vault / "史料" / "demo.rp")
            sync_vault(vault, rebuild=True)

            svc = KBService(vault)
            try:
                # 1. Default PNG via mocked rasterizer -> [text, image]
                with mock.patch(
                    "wiki_context.axure_render.rasterize_svg_to_png",
                    return_value=(_TINY_PNG, "chrome", False),
                ):
                    res, is_err = svc.tool_inspect_visual({"source": "史料/demo.rp"})
                    self.assertFalse(is_err)
                    self.assertEqual(len(res), 2)
                    meta = json.loads(res[0]["text"])
                    self.assertEqual(meta["asset"], "page-001.png")
                    self.assertEqual(meta["page_num"], 0)
                    self.assertEqual(meta["page_count"], 2)
                    self.assertEqual(meta["render_mode"], "chrome")
                    self.assertEqual(res[1]["type"], "image")
                    self.assertEqual(res[1]["mimeType"], "image/png")

                    # Title match for page 2
                    res_t, is_err_t = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "缺陷详情.png"})
                    self.assertFalse(is_err_t)
                    meta_t = json.loads(res_t[0]["text"])
                    self.assertEqual(meta_t["page_num"], 1)

                # 2. Fallback to Axure embedded thumbnail when rasterizer unavailable
                fake_jpg = b"\xff\xd8\xff\xe0" + b"0" * 32
                with mock.patch(
                    "wiki_context.axure_render.rasterize_svg_to_png",
                    return_value=(None, "", False),
                ), mock.patch(
                    "wiki_context.axure_render.extract_rp_page_thumbnail",
                    return_value=(fake_jpg, "image/jpeg"),
                ):
                    res_th, is_err_th = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "page-001.png"})
                    self.assertFalse(is_err_th)
                    meta_th = json.loads(res_th[0]["text"])
                    self.assertEqual(meta_th["render_mode"], "axure_thumbnail")
                    self.assertEqual(res_th[1]["mimeType"], "image/jpeg")

                # 3. Fallback to SVG markup when neither rasterizer nor thumbnail available
                with mock.patch(
                    "wiki_context.axure_render.rasterize_svg_to_png",
                    return_value=(None, "", False),
                ), mock.patch(
                    "wiki_context.axure_render.extract_rp_page_thumbnail",
                    return_value=None,
                ):
                    res_fb, is_err_fb = svc.tool_inspect_visual({"source": "史料/demo.rp"})
                    self.assertFalse(is_err_fb)
                    meta_fb = json.loads(res_fb[0]["text"])
                    self.assertEqual(meta_fb["render_mode"], "svg_fallback")
                    ET.fromstring(res_fb[1]["text"])

                # 4. Explicit SVG by page number and by title
                res_s1, is_err_s1 = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "page-001.svg"})
                self.assertFalse(is_err_s1)
                self.assertEqual(json.loads(res_s1[0]["text"])["format"], "svg")
                ET.fromstring(res_s1[1]["text"])

                res_s2, is_err_s2 = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "缺陷详情.svg"})
                self.assertFalse(is_err_s2)
                self.assertIn("详情页内容 K12+340", res_s2[1]["text"])

                # 5. Offline interactive HTML (full prototype & single page)
                res_h, is_err_h = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "prototype.html"})
                self.assertFalse(is_err_h)
                self.assertEqual(json.loads(res_h[0]["text"])["asset"], "prototype.html")
                self.assertIn("rpData", res_h[1]["text"])

                res_h1, is_err_h1 = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "page-001.html"})
                self.assertFalse(is_err_h1)
                self.assertEqual(json.loads(res_h1[0]["text"])["asset"], "page-001.html")
                self.assertIn("rpData", res_h1[1]["text"])

                # 6. Invalid asset returns helpful error + available_assets
                res_bad, is_err_bad = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "no-such-page.png"})
                self.assertTrue(is_err_bad)
                self.assertIn("available_assets", res_bad)

                # 7. Size guard strips embedded images and adds cli_export_hint
                with mock.patch("wiki_context.mcp_server.MAX_RP_MCP_TEXT_BYTES", 500):
                    res_sg, is_err_sg = svc.tool_inspect_visual({"source": "史料/demo.rp", "asset": "page-001.svg"})
                    self.assertFalse(is_err_sg)
                    meta_sg = json.loads(res_sg[0]["text"])
                    self.assertTrue(meta_sg["images_omitted_for_size"])
                    self.assertIn("cli_export_hint", meta_sg)
                    self.assertNotIn("data:image/png;base64,", res_sg[1]["text"])
            finally:
                svc.close()

    def test_gateway_v1_visual_and_remote_client_roundtrip_for_rp(self):
        from unittest import mock
        from wiki_context.gateway import MultiVaultGateway, TokenRegistry, create_http_server
        from wiki_context.kb_hub import VaultRegistryEntry
        from wiki_context.remote_client import RemoteVaultClient

        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            vault = base / "kb"
            cfg_dir = base / "cfg"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            init_vault(vault, name="原型库", layout="zh")
            _build_rich_rp9(vault / "史料" / "demo.rp")
            sync_vault(vault, rebuild=True)

            tok_file = base / "tokens.json"
            tok_file.write_text(json.dumps({
                "tokens": [{
                    "token": "wctx_test_rp_token_12345",
                    "uid": "pm-user",
                    "groups": ["product"],
                    "vaults": ["proto"],
                }]
            }), encoding="utf-8")

            reg = TokenRegistry(token_file=tok_file)
            gw = MultiVaultGateway({"proto": vault}, tokens=reg)
            try:
                srv = create_http_server(gw, host="127.0.0.1", port=0)
                port = srv.server_address[1]
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                try:
                    entry = VaultRegistryEntry(
                        vault_id="proto",
                        name="原型库",
                        kind="remote",
                        gateway_url=f"http://127.0.0.1:{port}",
                        remote_vault_id="proto",
                    )
                    client = RemoteVaultClient(cfg_dir)
                    with mock.patch.object(client, "_get_token", return_value="wctx_test_rp_token_12345"):
                        # PNG binary streaming with X-WCTX-Visual-Meta header <= 4096 bytes
                        with mock.patch(
                            "wiki_context.axure_render.rasterize_svg_to_png",
                            return_value=(_TINY_PNG, "chrome", False),
                        ):
                            res_img, is_err_img = client.inspect_visual(entry, {"source": "史料/demo.rp", "asset": "page-001.png"})
                            self.assertFalse(is_err_img)
                            self.assertEqual(res_img[1]["type"], "image")
                            self.assertEqual(res_img[1]["mimeType"], "image/png")
                            self.assertLessEqual(len(res_img[0]["text"].encode("utf-8")), 4096)

                        # SVG JSON blocks round-trip
                        res_svg, is_err_svg = client.inspect_visual(entry, {"source": "史料/demo.rp", "asset": "page-001.svg"})
                        self.assertFalse(is_err_svg)
                        self.assertEqual(res_svg[0]["type"], "text")
                        ET.fromstring(res_svg[1]["text"])

                        # HTML JSON blocks round-trip
                        res_html, is_err_html = client.inspect_visual(entry, {"source": "史料/demo.rp", "asset": "prototype.html"})
                        self.assertFalse(is_err_html)
                        self.assertIn("rpData", res_html[1]["text"])
                finally:
                    srv.shutdown()
                    srv.server_close()
            finally:
                gw.close()


if __name__ == "__main__":
    unittest.main()
