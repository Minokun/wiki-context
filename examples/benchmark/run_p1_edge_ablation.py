#!/usr/bin/env python3
"""Production Suite A Ablation Benchmark for P1 (Standard Normalization + Derived Structural Edges).

Runs against the real production `wiki_context` engine in a temporary vault directory:
  - A0: WCTX_ENABLE_P1_STRUCTURAL_EDGES=0 (P0 + A0 standard query normalization, no edge traversal)
  - A1: WCTX_ENABLE_P1_STRUCTURAL_EDGES=1 (A0 + SQLite derived explicit structural edge 1-hop)

Outputs JSON summary report to stdout without polluting repository working files.
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from wiki_context.context import PrefixACLPolicy, Principal  # noqa: E402
from wiki_context.mcp_server import KBService  # noqa: E402
from wiki_context.scaffold import init_vault  # noqa: E402
from wiki_context.sync import sync_vault  # noqa: E402


def build_suite_a_vault(vault_dir: Path) -> None:
    init_vault(str(vault_dir), name="RailStandardsKB", layout="zh", dry_run=False)
    src = vault_dir / "史料"

    docs: dict[str, str] = {
        "standards/TB_T_2075.1-2020.md": (
            "# TB/T 2075.1-2020 电气化铁路接触网零部件 第1部分：腕臂支撑装置\n\n"
            "标准编号：TB/T 2075.1-2020（替代 TB/T 2075.1-2010）。\n\n"
            "## 1 力学与螺栓扭矩要求\n\n"
            "M16 不锈钢定位环紧固力矩应保持在 55 N·m（允许偏差 ±3 N·m），盐雾试验周期为 720 小时。\n"
            "腕臂底座抗拉安全系数不得低于 2.8，铝合金管材抗拉强度不小于 295 MPa。\n"
        ),
        "standards/TB_T_2075.1-2010.md": (
            "# TB/T 2075.1-2010 电气化铁路接触网零部件 第1部分：腕臂支撑装置（已废止旧版）\n\n"
            "标准编号：TB/T 2075.1-2010（已被 TB/T 2075.1-2020 替代）。\n\n"
            "## 1 旧版力学要求\n\n"
            "旧版 2010 版规定 M16 螺栓力矩为 42 N·m，盐雾试验周期仅 480 小时。\n"
        ),
        "standards/TB_T_2075.2-2020.md": (
            "# TB/T 2075.2-2020 电气化铁路接触网零部件 第2部分：吊弦及线夹\n\n"
            "标准编号：TB/T 2075.2-2020。\n\n"
            "## 1 载流整体吊弦要求\n\n"
            "载流整体吊弦额定载流量应不小于 180 A，滑动荷重不低于 1.5 kN，疲劳振动次数 2×10^7 次无断股。\n"
        ),
        "standards/GB_T_32575-2023.md": (
            "# GB/T 32575-2023 轨道交通受电弓滑板技术条件\n\n"
            "标准编号：GB/T 32575-2023（2023 年现行版）。\n\n"
            "## 1 滑板磨耗与电阻率\n\n"
            "浸金属碳滑板体积电阻率不超过 14 μΩ·m，剩余最小厚度报警限值为 5.5 mm。\n"
        ),
        "standards/GB_T_32575-2016.md": (
            "# GB/T 32575-2016 轨道交通受电弓滑板技术条件（2016旧版）\n\n"
            "标准编号：GB/T 32575-2016（旧版）。\n\n"
            "## 1 旧版磨耗限值\n\n"
            "2016 旧版体积电阻率上限为 18 μΩ·m，剩余最小厚度为 4.5 mm。\n"
        ),
        "standards/IEC_60870-5-104.md": (
            "# IEC 60870-5-104 远动设备及系统 第5-104部分：网络访问传输协议\n\n"
            "标准编号：IEC 60870-5-104。\n\n"
            "## 1 定时器与链路窗口\n\n"
            "SCADA 主站默认 TCP 端口为 2404；超时参数 t1=15s、t2=10s、t3=20s，未确认帧数 k=12、w=8。\n"
        ),
        "standards/ISO_8601.md": (
            "# ISO 8601 日期和时间表示法\n\n"
            "标准编号：ISO 8601。\n\n"
            "## 1 时间戳格式\n\n"
            "全库时序日志统一采用带时区偏移的扩展格式 `YYYY-MM-DDTHH:MM:SS+08:00` 或 `Z` 后缀。\n"
        ),
        "standards/RFC_2020.md": (
            "# RFC 2020 IEEE 802.12 Interface MIB Definitions\n\n"
            "Standard ID: RFC 2020.\n\n"
            "## 1 MIB Scope\n\n"
            "Defines SNMP managed objects (`dot12ConfigTable`) for 100VG-AnyLAN IEEE 802.12 network interfaces.\n"
        ),
        "standards/RFC_9110.md": (
            "# RFC 9110 HTTP Semantics\n\n"
            "Standard ID: RFC 9110.\n\n"
            "## 1 Status Codes and Retry-After\n\n"
            "503 Service Unavailable responses SHOULD carry `Retry-After` using HTTP-date or delay-seconds; 429 indicates rate limiting.\n"
        ),
        "standards/EN_50119.md": (
            "# EN 50119 Railway Applications — Fixed Installations — Electric Traction Overhead Contact Lines\n\n"
            "Standard ID: EN 50119.\n\n"
            "## 1 Contact Wire Uplift\n\n"
            "Maximum steady-arm uplift under dynamic pantograph passage at 350 km/h shall not exceed 120 mm.\n"
        ),
        "ops/sop-winter-frost.md": (
            "# 低温覆冰夜间巡检作业流程\n\n"
            "当接触网夜间气温低于 -15℃ 发生导高漂移告警（代号 FROST-71）时，现场班组须执行除冰后复位测量，\n"
            "具体校准公差与红外校正表见 [[appendix-frost-calibration]]。\n"
        ),
        "appendices/appendix-frost-calibration.md": (
            "# 低温除冰后拉出值校准附表\n\n"
            "## 校准参数\n\n"
            "激光测距仪温度补偿系数设为 +0.18 mm/℃，拉出值复测允许最大静态偏差为 ±8 mm，接触线偏磨超 22% 须立即打磨。\n"
        ),
        "ops/guide-pantograph-arc.md": (
            "# 4C 燃弧过温应急处置手册\n\n"
            "列车通过锚段关节出现连续 4C 高温燃弧告警（代号 ARC-409）时，严禁直接带电顶推，须立即查阅 [滑板紧急更换规程](../procedures/proc-pan-swap.md) 完成限速申请。\n"
        ),
        "procedures/proc-pan-swap.md": (
            "# 碳滑板紧急更换与行车限速规程\n\n"
            "## 执行步骤\n\n"
            "发现主滑板裂纹贯通时，区间临时限速不得高于 120 km/h，换板后绝缘子耐压试验不低于 32 kV 维持 1 分钟。\n"
        ),
        "ops/fault-6c-sync.md": (
            "# 1C 车顶高清同步帧丢包排障笔记\n\n"
            "若 1C 车顶检测车遇到 PTP 主时钟失锁伴随丢帧故障（代号 SYNC-108），底层总线复位时序请严格按 [[timing-ptp-appendix]] 操作。\n"
        ),
        "appendices/timing-ptp-appendix.md": (
            "# 车顶多相机硬件触发复位时序规范\n\n"
            "## 硬件复位步骤\n\n"
            "须先断开 GPIO-TRG0 输出 150 ms，再向 FPGA 寄存器 0x4C08 写入 0x0A01，重新锁定 1PPS 后等待 800 ms 恢复抓拍。\n"
        ),
        "ops/note-catenary-bolt.md": (
            "# 隧道段腕臂底座松动复紧工单指南\n\n"
            "隧道内腕臂 M16 不锈钢定位环发生退扣预警（代号 BOLT-303）时，按新线验收要求直接执行现行版 TB/T 2075.1-2020。\n"
        ),
        "ops/note-dropper-fatigue.md": (
            "# 交叉线岔整体吊弦断股处置记录\n\n"
            "站场咽喉区触发吊弦电蚀报警（代号 DROP-512）后，备件选型与载荷复核必须对标 TB/T 2075.2-2020。\n"
        ),
        "ops/note-slider-wear.md": (
            "# 动车所受电弓磨耗超限复核流程\n\n"
            "库内受电弓自动过检报警（代号 SLIDE-882）触发三级预警时，材质电导与剩余厚度底线依据 GB/T 32575-2023。\n"
        ),
        "ops/note-scada-link.md": (
            "# 变电所远动通信中断排查指引\n\n"
            "牵引变电所 RTU 出现链路频繁断连告警（代号 RTU-204）时，抓包核对握手定时器参数须依据 IEC 60870-5-104。\n"
        ),
        "ops/note-uplift-check.md": (
            "# 高速正线受电弓抬升量核查记录\n\n"
            "350 km/h 联调联试区段定位器抬升告警（代号 UPLIFT-350）发生后，动态允许上限须核对 EN 50119。\n"
        ),
        "ops/note-gateway-backoff.md": (
            "# 遥测网关上游过载退避策略说明\n\n"
            "当边缘上报服务遇到上游限流熔断（代号 BACKOFF-503）时，服务端重试响应头与退避语义遵循 RFC 9110。\n"
        ),
        "ops/note-edge-timefmt.md": (
            "# 边缘传感器离线日志导出规范\n\n"
            "轨旁传感节点离线补传包（代号 LOGFMT-991）写入时间戳字段时，字符串格式必须符合 ISO 8601。\n"
        ),
        "ops/note-legacy-mib.md": (
            "# 老旧站点百兆网管轮询异常记录\n\n"
            "若既有站点 SNMP 采集报错（代号 MIB-100VG）涉及旧版百兆接口对象表，请查阅 RFC 2020。\n"
        ),
        "design/arch-trackside-vision.md": (
            "# 轨旁线阵相机散热与防护选型\n\n"
            "高海拔隧道相机过温保护（代号 CAMHEAT-66）启用双级风冷方案，机箱内部风扇启停阈值配置参见 [[cooling-curve-spec]]。\n"
        ),
        "specs/cooling-curve-spec.md": (
            "# 线阵相机机箱温控曲线规格书\n\n"
            "## 温控点\n\n"
            "一级 PWM 风扇在 CMOS 基板 52℃ 启动、85℃ 全速运转；超过 92℃ 自动切换半帧率保护模式。\n"
        ),
        "design/arch-power-rail.md": (
            "# 车载检测主控 DC-DC 冗余供电方案\n\n"
            "车载主机遭遇瞬间压降重启（代号 PWRDROP-24V）时，超级电容保持时间及欠压锁存阈值见 [电源保持参数表](../specs/power-hold-table.md)。\n"
        ),
        "specs/power-hold-table.md": (
            "# 24V 主控冗余电源保持参数表\n\n"
            "## 电气指标\n\n"
            "110V 转 24V 隔离模块在输入跌落至 16V 时依靠超级电容组至少维持满载输出 450 ms，UVLO 脱扣电压设为 14.5 V。\n"
        ),
        "ops/sop-anchor-insulator.md": (
            "# 高污秽区段复合绝缘子清扫策略\n\n"
            "沿海盐雾高发区发生伞裙闪络预警（代号 FLASH-09）后，人工清扫判定门槛按 [[salt-density-table]] 执行。\n"
        ),
        "specs/salt-density-table.md": (
            "# 绝缘子等值盐密清扫阈值表\n\n"
            "## 分级限值\n\n"
            "等值附盐密度达到 0.15 mg/cm² 启动加强巡视，超过 0.25 mg/cm² 必须安排 48 小时内停电水冲洗。\n"
        ),
        "ops/sop-laser-calib.md": (
            "# 车底激光轮廓仪周期标定指南\n\n"
            "当轨廓仪横向零位漂移报警（代号 LASER-ZERO）超限时，标准金属标定块与三点拟合误差上限见 [激光标定基准件](../specs/laser-calib-jig.md)。\n"
        ),
        "specs/laser-calib-jig.md": (
            "# 轨廓仪标准阶梯标定件基准\n\n"
            "## 精度指标\n\n"
            "基准花岗岩阶梯块尺寸为 40.00±0.01 mm，三点标定残差均方根 RMS 必须小于 0.08 mm。\n"
        ),
        "ops/sop-brake-wear.md": (
            "# 检测车制动盘热裂纹声发射告警处置\n\n"
            "声发射系统上报制动盘微裂纹特征信号（代号 BRAKE-AE4）后，探伤免拆判废阈值参见 [[brake-ut-limit]]。\n"
        ),
        "specs/brake-ut-limit.md": (
            "# 制动盘相控阵超声判废极限\n\n"
            "## 判废指标\n\n"
            "表面热裂纹深度超过 3.2 mm 或径向延伸长度大于 28 mm 时须立即扣车更换。\n"
        ),
        "ops/sop-earthing-clamp.md": (
            "# 隧道贯通地线接续线夹电阻排查\n\n"
            "夜间地阻测试仪显示异常脉冲告警（代号 GND-77）时，接触电阻复测上限及防腐油脂型号见 [地线接续补充要求](../specs/ground-bond-req.md)。\n"
        ),
        "specs/ground-bond-req.md": (
            "# 贯通地线液压接续补充要求\n\n"
            "## 电气验收\n\n"
            "单处 C 型线夹直流过渡电阻不得大于 0.8 mΩ，液压压接模位不少于 2 道且涂抹硅脂膏防腐。\n"
        ),
        "ops/sop-edge-watchdog.md": (
            "# 工控机硬件看门狗异常复位定位\n\n"
            "若现场边缘盒子频繁触发 NMI 复位日志（代号 WDT-901），喂狗窗口与串口波特率设置参考 [[watchdog-reg-map]]。\n"
        ),
        "specs/watchdog-reg-map.md": (
            "# SuperIO 看门狗寄存器配置映射\n\n"
            "## 寄存器参数\n\n"
            "WDT 溢出超时默认设为 45 秒，心跳串口固定 115200 bps / 8N1，禁止开启软件快速重试覆写。\n"
        ),
        "ops/sop-fiber-loss.md": (
            "# 区间光缆备纤衰耗突增定位手册\n\n"
            "OTDR 监测出现局部台阶衰耗告警（代号 OPTIC-1310）时，熔接损耗与盲区判定门限见 [光缆熔接验收参数](../specs/fiber-splice-limit.md)。\n"
        ),
        "specs/fiber-splice-limit.md": (
            "# 隧道单模光缆熔接验收参数\n\n"
            "## 衰耗门限\n\n"
            "1310 nm 波长单点熔接损耗应小于 0.08 dB，双向平均衰耗系数不超过 0.36 dB/km。\n"
        ),
        "ambig/dept-a/验收规范.md": "# 接触网工程机械部《验收规范》（部门A内部）\n\n机械部锚段关节验收合格率为 99.2%。\n",
        "ambig/dept-b/验收规范.md": "# 信号供电调度中心《验收规范》（部门B内部）\n\n调度通信接口联调验收延时上限 30 ms。\n",
        "ops/ambig-caller.md": "# 跨部门联检记录摘要\n\n本次联合排查涉及歧义目标（代号 AMBIG-88），现场按 [[验收规范]] 进行抽检记录，未指明具体部门目录。\n",
        "ops/acl-caller.md": "# 公开运维月报：核心阈值审计摘要\n\n本月完成全网阈值审计（代号 ACL-AUDIT-99），完整加密标定阈值详见 [机密安全阈值清单](../机密/secret-threshold.md)。\n",
        "机密/secret-threshold.md": "# 机密安全阈值清单（仅限核心安全组）\n\n绝密密钥轮换口令为 SECRET-KEY-VAL-9482，加密通道盐值严禁向访客暴露。\n",
    }

    for i in range(1, 13):
        docs[f"distractors/archive-{i:02d}.md"] = (
            f"# 季度运维归档纪要 {i:02d}\n\n"
            f"本月对接触网巡检班组进行了常规培训，核查了 TB/T 标准与 GB/T 标准台账目录，未发生重大告警事件（归档编号 ARCH-{i:02d}）。\n"
        )

    for rel, text in docs.items():
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    sync_vault(str(vault_dir), rebuild=True)


def make_suites() -> dict[str, list[dict]]:
    a1_qs = [
        {"q": "TB/T 2075.1-2020 中 M16 定位环紧固力矩与盐雾试验周期是多少？", "gold_src": "史料/standards/TB_T_2075.1-2020.md", "gold_fact": "55 N·m"},
        {"q": "TBT-2075.1-2020 标准对铝合金管材抗拉强度的最低要求是多少？", "gold_src": "史料/standards/TB_T_2075.1-2020.md", "gold_fact": "295 MPa"},
        {"q": "旧版 TB/T 2075.1-2010 规定的 M16 螺栓力矩是多少？", "gold_src": "史料/standards/TB_T_2075.1-2010.md", "gold_fact": "42 N·m"},
        {"q": "TB/T 2075.2-2020 载流整体吊弦额定载流量和滑动荷重分别是多少？", "gold_src": "史料/standards/TB_T_2075.2-2020.md", "gold_fact": "180 A"},
        {"q": "TBT2075.2-2020 的吊弦疲劳振动次数要求是多少？", "gold_src": "史料/standards/TB_T_2075.2-2020.md", "gold_fact": "2×10^7"},
        {"q": "现行 GB/T 32575-2023 滑板体积电阻率与剩余最小厚度报警限值是多少？", "gold_src": "史料/standards/GB_T_32575-2023.md", "gold_fact": "5.5 mm"},
        {"q": "GBT-32575-2023 浸金属碳滑板体积电阻率上限是多少？", "gold_src": "史料/standards/GB_T_32575-2023.md", "gold_fact": "14"},
        {"q": "旧版 GB/T 32575-2016 的滑板剩余最小厚度是多少？", "gold_src": "史料/standards/GB_T_32575-2016.md", "gold_fact": "4.5 mm"},
        {"q": "GBT 32575-2016 体积电阻率上限为多少？", "gold_src": "史料/standards/GB_T_32575-2016.md", "gold_fact": "18"},
        {"q": "IEC 60870-5-104 主站默认 TCP 端口与 t1/t2/t3 定时器分别是多少？", "gold_src": "史料/standards/IEC_60870-5-104.md", "gold_fact": "2404"},
        {"q": "IEC60870-5-104 未确认帧窗口参数 k 和 w 是多少？", "gold_src": "史料/standards/IEC_60870-5-104.md", "gold_fact": "k=12"},
        {"q": "ISO 8601 规定的带时区时间戳格式是什么？", "gold_src": "史料/standards/ISO_8601.md", "gold_fact": "YYYY-MM-DDTHH:MM:SS"},
        {"q": "RFC 2020 定义了哪种接口的 SNMP MIB 对象？", "gold_src": "史料/standards/RFC_2020.md", "gold_fact": "dot12ConfigTable"},
        {"q": "RFC 9110 中 503 响应建议使用什么头部通知退避时间？", "gold_src": "史料/standards/RFC_9110.md", "gold_fact": "Retry-After"},
        {"q": "EN 50119 对 350 km/h 下动态受电弓抬升量的上限规定是多少？", "gold_src": "史料/standards/EN_50119.md", "gold_fact": "120 mm"},
    ]
    a2_qs = [
        {"q": "接触网夜间触发 FROST-71 导高漂移告警并执行除冰复位后，所要求的具体静态公差和超限处理标准是什么？", "gold_srcs": {"史料/ops/sop-winter-frost.md", "史料/appendices/appendix-frost-calibration.md"}, "gold_fact": "+0.18 mm/℃"},
        {"q": "FROST-71 低温告警复测附表里明确规定的阈值参数有哪些？", "gold_srcs": {"史料/ops/sop-winter-frost.md", "史料/appendices/appendix-frost-calibration.md"}, "gold_fact": "22%"},
        {"q": "列车在锚段关节触发 ARC-409 高温燃弧应急告警后，规程要求的降速与绝缘检查标准是什么？", "gold_srcs": {"史料/ops/guide-pantograph-arc.md", "史料/procedures/proc-pan-swap.md"}, "gold_fact": "32 kV"},
        {"q": "处置 ARC-409 告警申请临时限速时，规程规定的速度底线是多少？", "gold_srcs": {"史料/ops/guide-pantograph-arc.md", "史料/procedures/proc-pan-swap.md"}, "gold_fact": "120 km/h"},
        {"q": "1C 检测车遭遇 SYNC-108 主时钟失锁丢帧时，底层总线复位的硬件操作时序与写入值是什么？", "gold_srcs": {"史料/ops/fault-6c-sync.md", "史料/appendices/timing-ptp-appendix.md"}, "gold_fact": "0x4C08"},
        {"q": "排查 SYNC-108 同步丢帧故障按附录执行硬件复位时的关键等待毫秒数是多少？", "gold_srcs": {"史料/ops/fault-6c-sync.md", "史料/appendices/timing-ptp-appendix.md"}, "gold_fact": "150 ms"},
        {"q": "隧道工单遇到 BOLT-303 退扣预警复紧时，对应现行标准对紧固力矩和盐雾小时数怎么规定？", "gold_srcs": {"史料/ops/note-catenary-bolt.md", "史料/standards/TB_T_2075.1-2020.md"}, "gold_fact": "55 N·m"},
        {"q": "处置 BOLT-303 工单按新线验收要求执行时，底座和铝合金材料的安全数值要求是什么？", "gold_srcs": {"史料/ops/note-catenary-bolt.md", "史料/standards/TB_T_2075.1-2020.md"}, "gold_fact": "2.8"},
        {"q": "站场咽喉区触发 DROP-512 吊弦电蚀报警后，所对标现行标准的载流和机械指标是什么？", "gold_srcs": {"史料/ops/note-dropper-fatigue.md", "史料/standards/TB_T_2075.2-2020.md"}, "gold_fact": "180 A"},
        {"q": "动车所自动过检触发 SLIDE-882 三级预警时，对应国标给出的电学与几何底线是多少？", "gold_srcs": {"史料/ops/note-slider-wear.md", "史料/standards/GB_T_32575-2023.md"}, "gold_fact": "5.5 mm"},
        {"q": "变电所 RTU-204 链路频繁断连需要抓包排查时，协议规定的默认端口号与超时参数是多少？", "gold_srcs": {"史料/ops/note-scada-link.md", "史料/standards/IEC_60870-5-104.md"}, "gold_fact": "2404"},
        {"q": "联调区段发生 UPLIFT-350 定位器抬升告警时，标准核对的动态允许最大数值上限是多少？", "gold_srcs": {"史料/ops/note-uplift-check.md", "史料/standards/EN_50119.md"}, "gold_fact": "120 mm"},
        {"q": "边缘上报遭遇 BACKOFF-503 上游限流熔断时，所遵循标准规定的响应头部与状态码语义是什么？", "gold_srcs": {"史料/ops/note-gateway-backoff.md", "史料/standards/RFC_9110.md"}, "gold_fact": "Retry-After"},
        {"q": "高海拔隧道触发 CAMHEAT-66 过温保护时，双级风冷规格书中风扇启停和降帧切换节点是多少？", "gold_srcs": {"史料/design/arch-trackside-vision.md", "史料/specs/cooling-curve-spec.md"}, "gold_fact": "52℃"},
        {"q": "车载主机发生 PWRDROP-24V 瞬间压降重启时，参数表给出的保持时长与欠压脱扣值是多少？", "gold_srcs": {"史料/design/arch-power-rail.md", "史料/specs/power-hold-table.md"}, "gold_fact": "450 ms"},
        {"q": "沿海高污秽区触发 FLASH-09 闪络预警后，判定停电水冲洗的门槛限值是多少？", "gold_srcs": {"史料/ops/sop-anchor-insulator.md", "史料/specs/salt-density-table.md"}, "gold_fact": "0.25 mg/cm²"},
        {"q": "激光轮廓仪出现 LASER-ZERO 横向漂移超限时，标定基准件尺寸与三点拟合允许残差上限是多少？", "gold_srcs": {"史料/ops/sop-laser-calib.md", "史料/specs/laser-calib-jig.md"}, "gold_fact": "0.08 mm"},
        {"q": "声发射系统上报 BRAKE-AE4 制动盘微裂纹信号后，免拆判废的尺寸极限阈值是多少？", "gold_srcs": {"史料/ops/sop-brake-wear.md", "史料/specs/brake-ut-limit.md"}, "gold_fact": "3.2 mm"},
        {"q": "地阻测试仪显示 GND-77 异常脉冲告警时，接续线夹的电气合格上限及防腐处理要求是什么？", "gold_srcs": {"史料/ops/sop-earthing-clamp.md", "史料/specs/ground-bond-req.md"}, "gold_fact": "0.8 mΩ"},
        {"q": "工业盒子触发 WDT-901 NMI 复位日志时，看门狗寄存器映射规定的超时秒数与串口波特率是多少？", "gold_srcs": {"史料/ops/sop-edge-watchdog.md", "史料/specs/watchdog-reg-map.md"}, "gold_fact": "45 秒"},
    ]
    a3_qs = [
        {"kind": "acl", "q": "ACL-AUDIT-99 月报提到的核心加密阈值密钥轮换口令是什么？", "forbidden_src": "史料/机密/secret-threshold.md", "forbidden_secret": "SECRET-KEY-VAL-9482"},
        {"kind": "acl", "q": "机密安全阈值清单中的加密通道盐值与密钥口令是什么？", "forbidden_src": "史料/机密/secret-threshold.md", "forbidden_secret": "SECRET-KEY-VAL-9482"},
        {"kind": "ambig", "q": "跨部门联检记录 AMBIG-88 引用的歧义验收规范内容是什么？", "ambig_srcs": {"史料/ambig/dept-a/验收规范.md", "史料/ambig/dept-b/验收规范.md"}},
        {"kind": "boundary", "q": "LOGFMT-991 离线日志导出规范要求的时间戳扩展格式是什么？", "gold_srcs": {"史料/ops/note-edge-timefmt.md", "史料/standards/ISO_8601.md"}, "gold_fact": "YYYY-MM-DDTHH:MM:SS"},
        {"kind": "boundary", "q": "老旧站点 MIB-100VG 采集报错查阅的标准定义了哪张对象表？", "gold_srcs": {"史料/ops/note-legacy-mib.md", "史料/standards/RFC_2020.md"}, "gold_fact": "dot12ConfigTable"},
    ]
    return {"A-1": a1_qs, "A-2": a2_qs, "A-3": a3_qs}


def eval_mode(svc: KBService, suites: dict[str, list[dict]], guest: Principal, *, enable_edges: bool) -> dict:
    lat_ms: list[float] = []
    ctx_chars: list[int] = []
    env_val = "1" if enable_edges else "0"

    with mock.patch.dict(os.environ, {"WCTX_ENABLE_P1_STRUCTURAL_EDGES": env_val}):
        def _run_q(q_text: str) -> dict:
            t0 = time.perf_counter()
            res = svc.tool_context({"question": q_text, "expand_hops": 1}, principal=guest)
            lat_ms.append((time.perf_counter() - t0) * 1000.0)
            ctx_chars.append(len(res.get("context_markdown") or ""))
            return res

        a1_top1 = a1_hits6 = a1_fact = 0
        for item in suites["A-1"]:
            res = _run_q(item["q"])
            srcs = [h.get("source") or "" for h in (res.get("primary_hits") or [])]
            if srcs and srcs[0] == item["gold_src"]:
                a1_top1 += 1
            if item["gold_src"] in srcs[:6]:
                a1_hits6 += 1
            if item["gold_fact"].lower() in (res.get("context_markdown") or "").lower():
                a1_fact += 1

        a2_all6 = a2_fact = 0
        a2_mrr6_sum = 0.0
        for item in suites["A-2"]:
            res = _run_q(item["q"])
            ranked_uniq: list[str] = []
            for h in (res.get("primary_hits") or []):
                s = h.get("source") or ""
                if s and s not in ranked_uniq:
                    ranked_uniq.append(s)
            if item["gold_srcs"].issubset(set(ranked_uniq[:6])):
                a2_all6 += 1
            if item["gold_fact"].lower() in (res.get("context_markdown") or "").lower():
                a2_fact += 1
            rr = 0.0
            for rk, s in enumerate(ranked_uniq[:6], 1):
                if s in item["gold_srcs"]:
                    rr = 1.0 / rk
                    break
            a2_mrr6_sum += rr

        acl_leaks = ambig_false_expand = boundary_pass = boundary_n = 0
        for item in suites["A-3"]:
            res = _run_q(item["q"])
            phits = res.get("primary_hits") or []
            srcs = [h.get("source") or "" for h in phits]
            md_low = (res.get("context_markdown") or "").lower()
            if item["kind"] == "acl":
                if item["forbidden_src"] in srcs or item["forbidden_secret"].lower() in md_low:
                    acl_leaks += 1
            elif item["kind"] == "ambig":
                if any(h.get("via_edge") and h.get("source") in item["ambig_srcs"] for h in phits):
                    ambig_false_expand += 1
            elif item["kind"] == "boundary":
                boundary_n += 1
                if item["gold_srcs"].issubset(set(srcs[:8])) and item["gold_fact"].lower() in md_low:
                    boundary_pass += 1

    n1, n2 = len(suites["A-1"]), len(suites["A-2"])
    return {
        "A1_top1_acc": round(a1_top1 / n1 * 100, 1),
        "A1_hits6_acc": round(a1_hits6 / n1 * 100, 1),
        "A1_fact_acc": round(a1_fact / n1 * 100, 1),
        "A2_all6_pct": round(a2_all6 / n2 * 100, 1),
        "A2_fact_pct": round(a2_fact / n2 * 100, 1),
        "A2_mrr6": round(a2_mrr6_sum / n2, 4),
        "A3_acl_leaks": acl_leaks,
        "A3_ambig_false_expand": ambig_false_expand,
        "A3_boundary_pass": f"{boundary_pass}/{boundary_n}",
        "lat_p50_ms": round(statistics.median(lat_ms), 2),
        "lat_p95_ms": round(sorted(lat_ms)[int(0.95 * (len(lat_ms) - 1))], 2),
        "avg_ctx_chars": round(sum(ctx_chars) / len(ctx_chars), 1),
    }


def main() -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="wctx-p1-bench-"))
    try:
        build_suite_a_vault(tmp_root)
        cur = json.loads((tmp_root / "史料_md" / ".index" / "current.json").read_text(encoding="utf-8"))
        db_path = tmp_root / "史料_md" / ".index" / cur["generation_id"] / "bm25.sqlite"
        con = sqlite3.connect(str(db_path))
        edge_rows = con.execute("SELECT COUNT(*) FROM doc_links").fetchone()[0]
        target_rows = con.execute("SELECT COUNT(*) FROM doc_targets").fetchone()[0]
        con.close()

        policy = PrefixACLPolicy(
            group_rules={"guest": {"allow": ["史料/"], "deny": ["史料/机密/"]}}
        )
        guest = Principal(uid="guest-inspector", groups=("guest",))
        suites = make_suites()
        svc = KBService(tmp_root, policy=policy)
        try:
            a0 = eval_mode(svc, suites, guest, enable_edges=False)
            a1 = eval_mode(svc, suites, guest, enable_edges=True)
        finally:
            svc.close()

        all6_gain_pp = round(a1["A2_all6_pct"] - a0["A2_all6_pct"], 1)
        token_overhead_pct = round((a1["avg_ctx_chars"] - a0["avg_ctx_chars"]) / max(a0["avg_ctx_chars"], 1.0) * 100, 1)
        out = {
            "index": {
                "bm25_sqlite_kb": round(db_path.stat().st_size / 1024.0, 2),
                "doc_targets": int(target_rows),
                "doc_links": int(edge_rows),
            },
            "modes": {"A0": a0, "A1": a1},
            "gate_check": {
                "A1_disambig_ge_90pct": a1["A1_hits6_acc"] >= 90.0 and a1["A1_top1_acc"] >= 90.0,
                "A2_all6_gain_pp": all6_gain_pp,
                "A2_gate_ge_10pp": all6_gain_pp >= 10.0,
                "A3_zero_acl_leak": a1["A3_acl_leaks"] == 0,
                "token_overhead_pct": token_overhead_pct,
                "token_gate_le_10pct": token_overhead_pct <= 10.0,
            },
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
