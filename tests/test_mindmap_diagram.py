"""Unit & integration tests for native zero-dependency mind map and diagram extractors."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
import urllib.parse
import zipfile
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from wiki_context.extract import extract_document, supports_native  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.policy import source_skip_reason  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def _compress_drawio(xml_str: str) -> str:
    quoted = urllib.parse.quote(xml_str, safe="")
    c = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=-15)
    raw = c.compress(quoted.encode("utf-8")) + c.flush()
    return base64.b64encode(raw).decode("ascii")


class MindMapAndDiagramExtractorTest(unittest.TestCase):
    def test_policy_and_supports_native(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for ext in (".xmind", ".mm", ".opml", ".mmap", ".emmx", ".vsdx", ".drawio"):
                fp = root / f"sample{ext}"
                fp.write_bytes(b"placeholder")
                self.assertTrue(supports_native(fp), ext)
                self.assertIsNone(source_skip_reason(fp, f"docs/sample{ext}"), ext)

    def test_xmind_zen_json_and_embedded_media(self) -> None:
        content = [
            {
                "id": "s1",
                "title": "弓网检测架构",
                "rootTopic": {
                    "id": "r1",
                    "title": "4C检测平台",
                    "labels": ["核心", "V2"],
                    "notes": {"plain": {"content": "主线周期 15 天"}},
                    "children": {
                        "attached": [
                            {"id": "c1", "title": "线阵相机采集", "href": "https://example.com/cam"},
                            {"id": "c2", "title": "缺陷识别模型", "notes": {"realHTML": {"content": "<p>召回率 <b>96.5%</b></p>"}}},
                        ],
                        "callout": [{"id": "co1", "title": "注意防水 IP67"}],
                        "summary": [{"id": "su1", "title": "边缘端闭环"}],
                        "detached": [{"id": "d1", "title": "后续规划 6C"}],
                    },
                },
                "relationships": [
                    {"id": "rel1", "end1Id": "c1", "end2Id": "c2", "title": "图像流"},
                ],
            },
            {
                "id": "s2",
                "title": "部署清单",
                "rootTopic": {"id": "r2", "title": "成都地铁27号线部署节点"},
            },
        ]
        comments = [{"objectId": "c2", "author": "张三", "content": "须过独立盲测"}]
        fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 5000

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "arch.xmind"
            with zipfile.ZipFile(fp, "w") as zf:
                zf.writestr("content.json", json.dumps(content, ensure_ascii=False))
                zf.writestr("comments.json", json.dumps(comments, ensure_ascii=False))
                zf.writestr("resources/diagram.png", fake_png)

            doc = extract_document(fp)
            self.assertEqual(doc.method, "xmind")
            self.assertTrue(doc.usable)
            self.assertEqual(doc.page_count, 2)
            self.assertEqual(len(doc.embedded_media), 1)
            self.assertEqual(doc.embedded_media[0]["archive_member"], "resources/diagram.png")
            for expected in (
                "画布 1：弓网检测架构",
                "4C检测平台",
                "标签：核心, V2",
                "主线周期 15 天",
                "召回率 96.5%",
                "批注：张三: 须过独立盲测",
                "[标注] 注意防水 IP67",
                "[概要] 边缘端闭环",
                "[自由主题] 后续规划 6C",
                "线阵相机采集 --[图像流]--> 缺陷识别模型",
                "成都地铁27号线部署节点",
            ):
                self.assertIn(expected, doc.markdown)

    def test_xmind_legacy_xml(self) -> None:
        xml_content = """<?xml version="1.0" encoding="UTF-8"?>
        <xmap-content xmlns="urn:xmind:xmap:xmlns:content:2.0" xmlns:xlink="http://www.w3.org/1999/xlink">
          <sheet id="s1">
            <title>老版导图</title>
            <topic id="t1">
              <title>运维流程</title>
              <notes><plain>夜班停电天窗执行</plain></notes>
              <labels><label>安全</label></labels>
              <children>
                <topics type="attached">
                  <topic id="t2" xlink:href="https://example.org/doc"><title>绝缘子检查</title></topic>
                  <topic id="t3"><title>碳滑板测厚</title></topic>
                </topics>
              </children>
            </topic>
            <relationships>
              <relationship id="r1" end1="t2" end2="t3"><title>同步完成</title></relationship>
            </relationships>
          </sheet>
        </xmap-content>"""
        comments_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <comments xmlns="urn:xmind:xmap:xmlns:comments:2.0">
          <comment object-id="t3" author="李四"><content>剩余低于 5mm 更换</content></comment>
        </comments>"""

        with tempfile.TemporaryDirectory() as td:
            fp = Path(td) / "legacy.xmind"
            with zipfile.ZipFile(fp, "w") as zf:
                zf.writestr("content.xml", xml_content)
                zf.writestr("comments.xml", comments_xml)
            doc = extract_document(fp)
            self.assertEqual(doc.method, "xmind")
            self.assertTrue(doc.usable)
            self.assertIn("老版导图", doc.markdown)
            self.assertIn("夜班停电天窗执行", doc.markdown)
            self.assertIn("绝缘子检查 --[同步完成]--> 碳滑板测厚", doc.markdown)
            self.assertIn("批注：李四: 剩余低于 5mm 更换", doc.markdown)

    def test_freemind_and_opml(self) -> None:
        mm_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <map version="1.0.1">
          <node ID="n1" TEXT="牵引供电系统">
            <richcontent TYPE="NOTE"><html><body><p>直流额定 <b>1500V</b></p></body></html></richcontent>
            <attribute NAME="电压" VALUE="DC1500V"/>
            <node ID="n2" TEXT="接触网" LINK="https://example.com/ocs">
              <arrowlink DESTINATION="n3" TEXT="受流"/>
            </node>
            <node ID="n3" TEXT="受电弓"/>
          </node>
        </map>"""
        opml_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <opml version="2.0">
          <head><title>项目大纲</title></head>
          <body>
            <outline text="阶段一：调研" _note="完成现场踏勘">
              <outline text="接口协议评审" url="https://example.com/api"/>
            </outline>
          </body>
        </opml>"""

        with tempfile.TemporaryDirectory() as td:
            mm_fp = Path(td) / "supply.mm"
            opml_fp = Path(td) / "plan.opml"
            mm_fp.write_text(mm_xml, encoding="utf-8")
            opml_fp.write_text(opml_xml, encoding="utf-8")

            d_mm = extract_document(mm_fp)
            self.assertEqual(d_mm.method, "freemind")
            self.assertTrue(d_mm.usable)
            self.assertIn("直流额定 1500V", d_mm.markdown)
            self.assertIn("电压=DC1500V", d_mm.markdown)
            self.assertIn("接触网 --[受流]--> 受电弓", d_mm.markdown)

            d_opml = extract_document(opml_fp)
            self.assertEqual(d_opml.method, "opml")
            self.assertTrue(d_opml.usable)
            self.assertIn("项目大纲（OPML 大纲）", d_opml.markdown)
            self.assertIn("完成现场踏勘", d_opml.markdown)
            self.assertIn("https://example.com/api", d_opml.markdown)

    def test_mindmanager_mmap_and_edrawmind_emmx(self) -> None:
        mmap_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <ap:Map xmlns:ap="http://schemas.mindjet.com/MindManager/Application/2003">
          <ap:OneTopic>
            <ap:Topic OId="t1">
              <ap:Text PlainText="验收里程碑"/>
              <ap:NotesGroup><ap:NotesXhtmlData PlainText="终验前完成72小时烤机"/></ap:NotesGroup>
              <ap:SubTopics>
                <ap:Topic OId="t2">
                  <ap:Text PlainText="硬件测试"/>
                  <ap:Task TaskPercentage="80" DueDate="2027-01-15"/>
                </ap:Topic>
                <ap:Topic OId="t3"><ap:Text PlainText="软件回归"/></ap:Topic>
              </ap:SubTopics>
            </ap:Topic>
          </ap:OneTopic>
          <ap:Relationships>
            <ap:Relationship>
              <ap:ConnectionGroup><ap:Connection OIdRef="t2"/><ap:Connection OIdRef="t3"/></ap:ConnectionGroup>
              <ap:Label><ap:Text PlainText="前置依赖"/></ap:Label>
            </ap:Relationship>
          </ap:Relationships>
        </ap:Map>"""

        emmx_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <Document>
          <Topic ID="e1" Text="算法优化路线">
            <Note>季度重点目标</Note>
            <Topic ID="e2" Text="INT8 量化"><Tags><Tag Text="加速"/></Tags></Topic>
            <Topic ID="e3" Text="难例回流"/>
          </Topic>
          <Relationship From="e2" To="e3" Text="闭环"/>
        </Document>"""

        with tempfile.TemporaryDirectory() as td:
            mmap_fp = Path(td) / "mile.mmap"
            with zipfile.ZipFile(mmap_fp, "w") as zf:
                zf.writestr("Document.xml", mmap_xml)
            d_mmap = extract_document(mmap_fp)
            self.assertEqual(d_mmap.method, "mindmanager")
            self.assertTrue(d_mmap.usable)
            self.assertIn("终验前完成72小时烤机", d_mmap.markdown)
            self.assertIn("进度 80%", d_mmap.markdown)
            self.assertIn("硬件测试 --[前置依赖]--> 软件回归", d_mmap.markdown)

            bad_mmap = Path(td) / "corrupt.mmap"
            bad_mmap.write_bytes(b"not-a-zip")
            d_bad = extract_document(bad_mmap)
            self.assertFalse(d_bad.usable)

            emmx_fp = Path(td) / "road.emmx"
            with zipfile.ZipFile(emmx_fp, "w") as zf:
                zf.writestr("pages/page1.xml", emmx_xml)
            d_emmx = extract_document(emmx_fp)
            self.assertEqual(d_emmx.method, "edrawmind")
            self.assertTrue(d_emmx.usable)
            self.assertIn("INT8 量化", d_emmx.markdown)
            self.assertIn("季度重点目标", d_emmx.markdown)
            self.assertIn("标签：加速", d_emmx.markdown)
            self.assertIn("INT8 量化 --[闭环]--> 难例回流", d_emmx.markdown)

            empty_emmx = Path(td) / "empty.emmx"
            with zipfile.ZipFile(empty_emmx, "w") as zf:
                zf.writestr("meta.bin", b"\x00\x01\x02\x03")
            d_emp = extract_document(empty_emmx)
            self.assertFalse(d_emp.usable)

    def test_vsdx_and_drawio(self) -> None:
        pages_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <Pages xmlns="http://schemas.microsoft.com/office/visio/2012/main"
               xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
          <Page ID="0" Name="数据流转"><Rel r:id="rId1"/></Page>
        </Pages>"""
        rels_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
          <Relationship Id="rId1" Target="page1.xml"/>
        </Relationships>"""
        page1_xml = """<?xml version="1.0" encoding="UTF-8"?>
        <PageContents xmlns="http://schemas.microsoft.com/office/visio/2012/main">
          <Shapes>
            <Shape ID="1"><Text>车载终端</Text></Shape>
            <Shape ID="2"><Text>中心网关</Text></Shape>
            <Shape ID="3"><Text>HTTPS</Text></Shape>
          </Shapes>
          <Connects>
            <Connect FromSheet="3" FromCell="BeginX" ToSheet="1"/>
            <Connect FromSheet="3" FromCell="EndX" ToSheet="2"/>
          </Connects>
        </PageContents>"""

        uncomp_model = """<mxGraphModel><root>
          <mxCell id="0"/><mxCell id="1" parent="0"/>
          <UserObject id="u1" label="传感器采集" tooltip="42kHz 行频">
            <mxCell vertex="1" parent="1"/>
          </UserObject>
          <mxCell id="u2" value="边缘推理盒子" vertex="1" parent="1"/>
          <mxCell id="e1" value="千兆网" edge="1" source="u1" target="u2" parent="1"/>
        </root></mxGraphModel>"""
        comp_model = """<mxGraphModel><root>
          <mxCell id="0"/><mxCell id="1" parent="0"/>
          <mxCell id="a" value="故障告警" vertex="1" parent="1"/>
          <mxCell id="b" value="工单派发" vertex="1" parent="1"/>
          <mxCell id="c" value="自动推送" edge="1" source="a" target="b" parent="1"/>
        </root></mxGraphModel>"""
        drawio_xml = (
            f'<mxfile>'
            f'<diagram name="采集链路">{uncomp_model}</diagram>'
            f'<diagram name="告警闭环">{_compress_drawio(comp_model)}</diagram>'
            f'</mxfile>'
        )

        with tempfile.TemporaryDirectory() as td:
            vsdx_fp = Path(td) / "flow.vsdx"
            with zipfile.ZipFile(vsdx_fp, "w") as zf:
                zf.writestr("visio/pages/pages.xml", pages_xml)
                zf.writestr("visio/pages/_rels/pages.xml.rels", rels_xml)
                zf.writestr("visio/pages/page1.xml", page1_xml)
                zf.writestr("visio/media/image1.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 5000)

            d_vsdx = extract_document(vsdx_fp)
            self.assertEqual(d_vsdx.method, "visio-vsdx")
            self.assertTrue(d_vsdx.usable)
            self.assertEqual(len(d_vsdx.embedded_media), 1)
            self.assertIn("页面 1：数据流转", d_vsdx.markdown)
            self.assertIn("车载终端 --[HTTPS]--> 中心网关", d_vsdx.markdown)

            dio_fp = Path(td) / "sys.drawio"
            dio_fp.write_text(drawio_xml, encoding="utf-8")
            d_dio = extract_document(dio_fp)
            self.assertEqual(d_dio.method, "drawio")
            self.assertTrue(d_dio.usable)
            self.assertEqual(d_dio.page_count, 2)
            self.assertIn("传感器采集 --[千兆网]--> 边缘推理盒子", d_dio.markdown)
            self.assertIn("42kHz 行频", d_dio.markdown)
            self.assertIn("故障告警 --[自动推送]--> 工单派发", d_dio.markdown)

    def test_end_to_end_sync_and_search(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            v = Path(td) / "vault"
            init_vault(v, name="DiagramKB", layout="zh")
            src = v / "史料"
            (src / "设计").mkdir(parents=True, exist_ok=True)
            xmind_data = [
                {
                    "id": "s1",
                    "title": "供电架构",
                    "rootTopic": {
                        "id": "r1",
                        "title": "ZMX-880 冗余供电方案",
                        "children": {"attached": [{"id": "c1", "title": "切换延迟上限 18 毫秒"}]},
                    },
                }
            ]
            with zipfile.ZipFile(src / "设计" / "power_map.xmind", "w") as zf:
                zf.writestr("content.json", json.dumps(xmind_data, ensure_ascii=False))
            (src / "设计" / "pipeline.drawio").write_text(
                '<mxfile><diagram name="主流程"><mxGraphModel><root>'
                '<mxCell id="0"/><mxCell id="1" parent="0"/>'
                '<mxCell id="n1" value="激光轮廓扫描仪" vertex="1" parent="1"/>'
                '<mxCell id="n2" value="磨耗阈值 0.85mm" vertex="1" parent="1"/>'
                '<mxCell id="e1" value="校验" edge="1" source="n1" target="n2" parent="1"/>'
                '</root></mxGraphModel></diagram></mxfile>',
                encoding="utf-8",
            )
            sync_vault(v)
            svc = KBService(v)
            try:
                r1 = svc.tool_context({"question": "ZMX-880 切换延迟上限是多少"})
                self.assertIn("18 毫秒", r1["context_markdown"])
                self.assertTrue(any("power_map.xmind" in h["source"] for h in r1["primary_hits"]))

                r2 = svc.tool_context({"question": "激光轮廓扫描仪磨耗阈值"})
                self.assertIn("0.85mm", r2["context_markdown"])
                self.assertTrue(any("pipeline.drawio" in h["source"] for h in r2["primary_hits"]))
            finally:
                svc.close()


if __name__ == "__main__":
    unittest.main()
