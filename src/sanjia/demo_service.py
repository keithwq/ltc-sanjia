"""Deterministic LTC tri-party verification service grounded in Anqiao's dual-SKU hardware capabilities."""

from __future__ import annotations

from datetime import datetime, timezone
import html
import json
import math
from pathlib import Path
from typing import Any

import numpy as np

from .auth import (
    ROLE_SPECS,
    ROLE_WORKFLOW_ACTIONS,
    WORKFLOW_STATE_LABELS,
    get_enabled_modules,
    list_demo_accounts_public,
)
from .core import (
    AnalyticsConfig,
    AnalyticsConfigStore,
    BedROI,
    DEFAULT_SCENARIO_BED,
    DatasetCatalog,
    ENGINE_VERSION,
    SCENARIO_META,
    SimPerson,
    auto_detect_bed_from_dataset,
    encode_spi_frame,
    evaluate_dataset_compliance,
    get_ml_runtime_status,
    materialize_scenario_dataset,
    render_compliance_report_html,
)
from .db import DEVICE_SKU_LABELS, ROLE_ACTIONS, ROLE_LABELS, SanjiaDB

VALID_ROLES = tuple(ROLE_LABELS.keys())
VALID_SKUS = tuple(DEVICE_SKU_LABELS.keys())

DEVICE_SKU_PROFILES: dict[str, dict[str, Any]] = {
    "fixed_dual_modal": {
        "sku": "fixed_dual_modal",
        "name": "固定标准款",
        "short_label": "固定标准款（红外+K6雷达）",
        "hardware": "ESP32-S3 + MI1602M6C (160×120 LWIR) + 希卡立 K-6011-M (岸达 ADT6101 60GHz 雷达)",
        "mount_spec": "床侧墙标准装法：距床面高 110cm · 偏心脏纵轴 75cm · 下俯 50°~55°（K6 有效胸距 ≤1.5m）",
        "summary": "24 小时卧室常驻，三假全功能闭环 + 夜间呼吸心率与跌倒安全守护（家属最易接受的常驻形态）。",
        "requires_bed_roi": True,
        "uses_radar": True,
        "supports_fall": True,
        "supports_anti_spoof": True,
        "pillars": {
            "fake_disability": {"supported": True, "level": "核心主力", "note": "24h 床链起身行走 + K6 心肺活体防电热毯/热水袋 + 跌倒临床豁免 + 国标 ADL 移动定级"},
            "fake_assessment": {"supported": True, "level": "全项通吃", "note": "核验评估员到场/近床查体，更靠常驻捕捉走后 5~30 分钟瞬间起身演戏反差"},
            "fake_service": {"supported": True, "level": "自动核验", "note": "护理员入室即自动计时核验共现时长、近床照护与四分段连续性"},
            "safety_guard": {"supported": True, "level": "标配增值", "note": "地面跌倒双源确认告警 + 夜间心率/呼吸/离床与厚被兜底守护"},
        },
        "disabled_notes": [],
    },
    "portable_ir_service": {
        "sku": "portable_ir_service",
        "name": "便捷款",
        "short_label": "便捷款（纯红外·零标定）",
        "hardware": "ESP32-S3 + 纯 MI1602M6C (160×120 LWIR，无毫米波雷达)",
        "mount_spec": "免打孔随用随走：临时摆放于床头柜 / 桌角 / 三脚架斜看床面，无需手画床区",
        "summary": "依靠轻量人床分离内核零标定即放即用，聚焦上门护理反假服务与评估师查体过程取证，纯 CPU 并发更高。",
        "requires_bed_roi": False,
        "uses_radar": False,
        "supports_fall": False,
        "supports_anti_spoof": False,
        "pillars": {
            "fake_disability": {"supported": False, "level": "单次不适用", "note": "单次上门不做假失能；仅在医保/商保临时留置 3~7 天飞行抽检时作纯红外初筛"},
            "fake_assessment": {"supported": True, "level": "过程核验", "note": "评估师随身摆放核验上门时长与近床查体占比，防范远程虚评/秒评/只填表"},
            "fake_service": {"supported": True, "level": "核心主力", "note": "零标定自动人床分离 + 多人拆框，严查代打卡、快进快出、门口挂机与摆拍"},
            "safety_guard": {"supported": False, "level": "不启用", "note": "便捷款关闭跌倒与雷达体征模块，避免无意义误报并大幅提升单核并发"},
        },
        "disabled_notes": [
            "本形态不含 K6 毫米波雷达：不展示心率/呼吸体征，不启用电热毯非活体热雷对账",
            "本形态聚焦反假服务与查体过程：默认关闭跌倒告警与单次假失能定性，免手工标定床区",
        ],
    },
    "combined_dual_unit": {
        "sku": "combined_dual_unit",
        "name": "双机组合部署",
        "short_label": "双机组合（固定+便捷协同）",
        "hardware": "卧室常驻固定标准款（红外+K6雷达） + 随身/补盲便捷款（纯红外零标定）",
        "mount_spec": "分层按需组合：初评便捷款留证 → 高风险户常驻固定款；服务补盲双路挂同一工单合并计时",
        "summary": "两款设备共用同一套底层轻量算法内核，通过分级投放、同户双机补盲与明暗交叉核验实现 1+1>2 闭环。",
        "requires_bed_roi": True,
        "uses_radar": True,
        "supports_fall": True,
        "supports_anti_spoof": True,
        "pillars": {
            "fake_disability": {"supported": True, "level": "固定款兜底", "note": "固定款长期掌握重度户日常 ADL 移动基线与 K6 心肺活体防伪"},
            "fake_assessment": {"supported": True, "level": "明暗交叉", "note": "评估员随身便捷款现场取证 + 室内固定款走后反弹与断电遮挡交叉核验"},
            "fake_service": {"supported": True, "level": "双机补盲", "note": "卧室固定款 + 客厅/轮椅区便捷款双路挂同一工单合并计时，防场景转移漏计"},
            "safety_guard": {"supported": True, "level": "全时守护", "note": "固定款持续提供夜间心肺体征、厚被在床兜底与地面跌倒告警"},
        },
        "disabled_notes": [],
    },
}

COMBINED_WORKFLOWS: list[dict[str, str]] = [
    {
        "code": "TIERED_RELAY",
        "title": "1. 分级投放 · 全周期接力（最省硬件成本）",
        "detail": "初评阶段由评估员携带便捷款上门留证（不给未入保户白装固定机）；入保后轻中度户用便捷款管死假服务，重度卧床/高风险户装固定款兜底假失能、复评演戏与夜间跌倒体征。",
    },
    {
        "code": "DUAL_COMPLEMENT",
        "title": "2. 同户双机补盲（防场景转移与视角遮挡）",
        "detail": "固定款锁定卧室床区；护理员在客厅擦洗、轮椅转移或背对固定机位时，随手摆放便捷款补盲，两路数据绑定同一服务工单合并计时，不冤枉真护理、也堵死逃避监管借口。",
    },
    {
        "code": "CROSS_AUDIT",
        "title": "3. 明暗交叉核验（专治评估串通与断电作弊）",
        "detail": "室内固定款掌握老人跨周期基线与评估后反弹；抽检/评估员自带便捷款现场取证，双路时间戳自动对齐，固定款若在评估前被人为拔电或遮挡立即暴露。",
    },
]

PHYSICAL_BOUNDARY_NOTES: list[str] = [
    "实名身份协同边界：160×120 热成像与 60GHz 雷达均不采集可见光人脸，无法单独完成人员实名认证；现场落地须与外部系统实名打卡（NFC / 定位）时间戳对齐，形成“实名 + 实景”完整闭环。",
    "非医用测温与诊断边界：MI1602 绝对辐射测温精度约 ±3.5°C，仅用于非接触行为/人床分离感知与相对热场分析，不可替代医用体温计或临床诊断设备。",
    "K6 雷达物理波束边界：希卡立 K-6011-M（岸达 ADT6101）有效心肺探测上限 ≤1.5 m（50°×50° 单人主瓣）；未完成测距校验或多人近床干扰时，系统自动屏蔽误报（RADAR_RANGE_UNVERIFIED），绝不冤判电热毯作弊。",
    "宁漏勿错裁定边界：硬件掉线、CRC 校验异常或观测时长不足时强制输出 INCONCLUSIVE（证据不足·暂不判定）；认知重度失智老人与真实地面跌倒人员均提供明确豁免通道，边缘灰区附无隐私纯人像交人工复核。",
]

ROLE_MISSIONS: dict[str, dict[str, Any]] = {
    "medical_insurance": {
        "title": "医保长护险中心 · 失能评估稽核与待遇审定",
        "subtitle": "聚焦“假评估”双维硬证据：既查评估师远程虚评、秒评与只填表不查体，也抓参保人当面装失能、走后秒恢复演戏，一键出具入卷裁定凭证。",
        "focus_tags": ["走后演戏反差拦截", "秒评/未查体硬拒付", "失智与跌倒防冤杀", "SHA-256 评估凭证入卷"],
    },
    "insurer_assessor": {
        "title": "商保经办与失能评估机构 · 上门质控与合规免责",
        "subtitle": "对照国家失能评估表 30 分移动核心分项（床椅转移+平地行走），为合规上门查体签发客观免责佐证，提前拦截争议复评风险。",
        "focus_tags": ["国标 ADL 30分移动对照", "便捷款初评上门留证", "固定款复评防演戏", "评估机构合规免责单"],
    },
    "service_provider": {
        "title": "定点护理服务机构 · 失能复评争议协查视角",
        "subtitle": "协同查看失能等级评估物理基线与真实跌倒豁免记录，防范评估失真引发的后续服务结算争议与拒付连带风险。",
        "focus_tags": ["复评基线协同查证", "真实跌倒高危转办", "失智豁免看护衔接", "三方同源 SHA-256 存证"],
    },
}

PILLAR_LABELS: dict[str, str] = {
    "fake_assessment": "反假评估（查评估师+查演戏）",
    "fake_disability": "失能基线对照（反假失能）",
    "fake_service": "上门过程核验",
    "fall_exempt": "真实跌倒临床豁免",
}

ORDER_TYPE_LABELS: dict[str, str] = {
    "assessment": "失能等级评估单",
    "monitoring": "评估前/后基线复核",
    "service": "上门过程协同核验",
}

# Assessment-focused standard drill library — kept strictly separate under source_type='simulation'
DEMO_CASES: list[dict[str, Any]] = [
    {
        "order_code": "WO-FA-01",
        "beneficiary": {
            "case_code": "ASSESS-2026-001",
            "masked_name": "王**（复评演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "申报重度失能（申请复评）",
            "device_id": "ASH01202",
            "region_tag": "姑苏试点片区 · 复评重点户",
            "cognitive_exempt": False,
        },
        "order_type": "assessment",
        "device_sku": "fixed_dual_modal",
        "scenario_tag": "查参保人 · 评估离场瞬间演戏反差",
        "primary_pillar": "fake_assessment",
        "title": "评估员在场时全程卧床不动，离场后瞬间起身满屋行走",
        "description": "固定标准款全程记录评估员床边查体期间卧床与离场后快速自主起身行走的反差，触发 FA_H3 确定性演戏违规。",
        "org_name": "华信长护第三方失能评估中心",
        "org_code": "ORG-ASSESS-HX",
        "staff_code": "ASSESS-108",
        "assessor_username": "assessor_hx",
        "workflow_state": "pending_med",
        "checkin_at": "2026-12-16T09:12:00+08:00",
        "checkin_location": "姑苏区平江街道（定位距离 12m）",
        "checkin_method": "实名定位 + NFC 打卡",
        "scheduled_window": "复评演练 · 固定标准款",
        "dataset_id": "samples/sim_ltc_fake_assessment_staged",
        "profile_id": "demo_quick",
        "audit_mode": "auto",
    },
    {
        "order_code": "WO-FA-02",
        "beneficiary": {
            "case_code": "ASSESS-2026-002",
            "masked_name": "陈**（初评演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "申报重度失能（初评上门）",
            "device_id": "PORT-IR-01",
            "region_tag": "工业园区片区 · 便捷初评户",
            "cognitive_exempt": False,
        },
        "order_type": "assessment",
        "device_sku": "portable_ir_service",
        "scenario_tag": "查评估师 · 走过场秒评 / 未近床查体",
        "primary_pillar": "fake_assessment",
        "title": "评估员仅在门口远端短暂停留 4.5 秒即离场，未做近身床边查体",
        "description": "评估师随身携带纯红外便捷款零标定取证，系统检测到共现时长与近床查体占比均击穿 FA_H1/FA_H2 硬红线。",
        "org_name": "华信长护第三方失能评估中心",
        "org_code": "ORG-ASSESS-HX",
        "staff_code": "ASSESS-204",
        "assessor_username": "assessor_hx",
        "workflow_state": "pending_qc",
        "checkin_at": "2026-12-16T10:05:00+08:00",
        "checkin_location": "工业园区湖西社区（定位距离 18m）",
        "checkin_method": "实名定位 + NFC 打卡",
        "scheduled_window": "初评演练 · 便捷纯红外款",
        "dataset_id": "samples/sim_ltc_fake_service_ghost",
        "profile_id": "demo_quick",
        "audit_mode": "assessment_order",
    },
    {
        "order_code": "WO-FA-03",
        "beneficiary": {
            "case_code": "ASSESS-2026-003",
            "masked_name": "李**（基线演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "申报重度失能（完全卧床）",
            "device_id": "ASH01201",
            "region_tag": "姑苏试点片区 · 常驻复核户",
            "cognitive_exempt": False,
        },
        "order_type": "monitoring",
        "device_sku": "fixed_dual_modal",
        "scenario_tag": "查参保人 · 国标 ADL 30 分移动能力矛盾",
        "primary_pillar": "fake_disability",
        "title": "评估表填报完全卧床（移动 0 分），常驻基线检出无陪护床链快走",
        "description": "固定标准款在复评前基线监测中抓到对象无陪护从标定床区自主起身并连续直立行走，与评估表填报存在铁证矛盾。",
        "org_name": "市医保长护险基金管理中心",
        "org_code": "ORG-MED-CENTER",
        "staff_code": "FIXED-BASE-01",
        "assessor_username": "",
        "workflow_state": "pending_med",
        "checkin_at": "",
        "checkin_location": "固定标准款 24h 常驻基线监测",
        "checkin_method": "常驻设备自动存证",
        "scheduled_window": "基线复核 · 固定标准款",
        "dataset_id": "samples/sim_ltc_fake_disability",
        "profile_id": "demo_quick",
        "audit_mode": "auto",
    },
    {
        "order_code": "WO-FA-04",
        "beneficiary": {
            "case_code": "ASSESS-2026-004",
            "masked_name": "赵**（初评演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "申报重度失能（初评达标）",
            "device_id": "PORT-IR-02",
            "region_tag": "高新区片区 · 便捷初评户",
            "cognitive_exempt": False,
        },
        "order_type": "assessment",
        "device_sku": "portable_ir_service",
        "scenario_tag": "初评合规 · 便捷款零标定查体免责留证",
        "primary_pillar": "fake_assessment",
        "title": "评估师随身便捷款零标定取证：近床查体时长与动作占比全部达标",
        "description": "纯红外便捷款免手画床区完成双人拆框与近床查体核验，5 项门禁全绿，自动签发《评估机构合规免责电子佐证》。",
        "org_name": "华信长护第三方失能评估中心",
        "org_code": "ORG-ASSESS-HX",
        "staff_code": "ASSESS-112",
        "assessor_username": "assessor_hx",
        "workflow_state": "approved",
        "checkin_at": "2026-12-15T14:20:00+08:00",
        "checkin_location": "高新区狮山街道（定位距离 8m）",
        "checkin_method": "实名定位 + NFC 打卡",
        "scheduled_window": "初评演练 · 便捷纯红外款",
        "dataset_id": "samples/sim_ltc_real_service",
        "profile_id": "demo_quick",
        "audit_mode": "assessment_order",
    },
    {
        "order_code": "WO-FA-05",
        "beneficiary": {
            "case_code": "ASSESS-2026-005",
            "masked_name": "林**（双机演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "重度失能（明暗双机复评户）",
            "device_id": "ASH01202+PORT01",
            "region_tag": "吴中试点片区 · 双机交叉核验户",
            "cognitive_exempt": False,
        },
        "order_type": "assessment",
        "device_sku": "combined_dual_unit",
        "scenario_tag": "明暗双机 · 固定防断电+便捷查体联合签发",
        "primary_pillar": "fake_assessment",
        "title": "卧室固定款校验基线与防拔电 + 评估员便捷款查体双路时间戳对齐",
        "description": "展示反串通双机组合方案：室内固定款确认无断电遮挡且无走后反弹，随身便捷款记录完整查体过程，合并签发合规凭证。",
        "org_name": "华信长护第三方失能评估中心",
        "org_code": "ORG-ASSESS-HX",
        "staff_code": "ASSESS-COMBO-05",
        "assessor_username": "assessor_hx",
        "workflow_state": "pending_qc",
        "checkin_at": "2026-12-16T11:30:00+08:00",
        "checkin_location": "吴中区长桥街道（定位距离 6m）",
        "checkin_method": "双机时间戳对齐 + NFC 打卡",
        "scheduled_window": "双机复评 · 明暗交叉核验",
        "dataset_id": "samples/sim_ltc_real_service",
        "profile_id": "demo_quick",
        "audit_mode": "assessment_order",
    },
    {
        "order_code": "WO-FA-06",
        "beneficiary": {
            "case_code": "ASSESS-2026-006",
            "masked_name": "周**（豁免演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "重度失能（高危跌倒复评）",
            "device_id": "ASH01202",
            "region_tag": "姑苏试点片区 · 重点看护户",
            "cognitive_exempt": False,
        },
        "order_type": "monitoring",
        "device_sku": "fixed_dual_modal",
        "scenario_tag": "临床豁免 · 真实地面跌倒（绝不误判假失能）",
        "primary_pillar": "fall_exempt",
        "title": "复评基线期老人移步至地面突发跌倒滞留（触发临床硬豁免）",
        "description": "固定标准款确认真实地面跌倒并滞留未起，按临床伦理红线立即豁免假失能指控并转高危防跌倒看护。",
        "org_name": "市医保长护险基金管理中心",
        "org_code": "ORG-MED-CENTER",
        "staff_code": "FIXED-BASE-06",
        "assessor_username": "",
        "workflow_state": "pending_med",
        "checkin_at": "",
        "checkin_location": "固定标准款 24h 跌倒安全守护",
        "checkin_method": "常驻设备自动存证",
        "scheduled_window": "复评基线 · 固定标准款",
        "dataset_id": "samples/sim_ltc_fall_emergency",
        "profile_id": "demo_quick",
        "audit_mode": "auto",
    },
    {
        "order_code": "WO-FA-07",
        "beneficiary": {
            "case_code": "ASSESS-2026-007",
            "masked_name": "孙**（防误杀演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "重度失能（防家属干扰复核）",
            "device_id": "ASH01203",
            "region_tag": "相城试点片区 · 独居复核户",
            "cognitive_exempt": False,
        },
        "order_type": "monitoring",
        "device_sku": "fixed_dual_modal",
        "scenario_tag": "防误杀线索 · 非床链单人走动转人工复核",
        "primary_pillar": "fake_disability",
        "title": "室内单人走动但未见从床起身（排除家属打扫干扰，不直接定违规）",
        "description": "确定性引擎严守物理边界，未观测到床链起身链路时不直接判假失能，仅输出 REVIEW_REQUIRED 交人工复核。",
        "org_name": "市医保长护险基金管理中心",
        "org_code": "ORG-MED-CENTER",
        "staff_code": "FIXED-BASE-07",
        "assessor_username": "",
        "workflow_state": "pending_med",
        "checkin_at": "",
        "checkin_location": "固定标准款 24h 基线复核",
        "checkin_method": "常驻设备自动存证",
        "scheduled_window": "复评复核 · 固定标准款",
        "dataset_id": "samples/sim_ltc_unlinked_family_walk",
        "profile_id": "demo_quick",
        "audit_mode": "auto",
    },
    {
        "order_code": "WO-FA-08",
        "beneficiary": {
            "case_code": "ASSESS-2026-008",
            "masked_name": "吴**（门禁演练）",
            "disability_level": "severe_bedridden",
            "disability_label": "重度失能（正式门槛拦截）",
            "device_id": "ASH01202",
            "region_tag": "吴江试点片区 · 弱网补采户",
            "cognitive_exempt": False,
        },
        "order_type": "assessment",
        "device_sku": "fixed_dual_modal",
        "scenario_tag": "门禁拦截 · 评估观测不足强制暂不判定",
        "primary_pillar": "fake_assessment",
        "title": "医保正式 300s 门槛下仅回传 28s 评估片段，门禁阻断草率拒付",
        "description": "农村 4G 断流导致评估录像残缺，G4 覆盖充分性门禁强制输出 INCONCLUSIVE，退回重新补采确保公平。",
        "org_name": "华信长护第三方失能评估中心",
        "org_code": "ORG-ASSESS-HX",
        "staff_code": "ASSESS-309",
        "assessor_username": "assessor_hx",
        "workflow_state": "returned",
        "checkin_at": "2026-12-15T16:40:00+08:00",
        "checkin_location": "吴江区松陵街道（弱网补采）",
        "checkin_method": "实名定位 + NFC 打卡",
        "scheduled_window": "正式门槛 · 门禁阻断演练",
        "dataset_id": "samples/sim_ltc_real_service",
        "profile_id": "production_ltc",
        "audit_mode": "assessment_order",
    },
    {
        "order_code": "WO-FA-09",
        "beneficiary": {
            "case_code": "ASSESS-2026-009",
            "masked_name": "钱**（待上门派单）",
            "disability_level": "severe_bedridden",
            "disability_label": "申报重度失能（复评上门任务）",
            "device_id": "ASH01202",
            "region_tag": "姑苏试点片区 · 跨机构流转演示户",
            "cognitive_exempt": False,
        },
        "order_type": "assessment",
        "device_sku": "fixed_dual_modal",
        "scenario_tag": "跨机构流转演示 · 待评估员上门执行",
        "primary_pillar": "fake_assessment",
        "title": "【待上门】复评上门评估任务（请用 assessor_hx 登录签到并提交）",
        "description": "调度员已派发给现场评估员（ASSESS-108）。评估员仅可见任务与 5 项门禁绿灯，无法看到走后演戏监测；提交后自动流转至质控初审与医保终审。",
        "org_name": "华信长护第三方失能评估中心",
        "org_code": "ORG-ASSESS-HX",
        "staff_code": "ASSESS-108",
        "assessor_username": "assessor_hx",
        "workflow_state": "assigned",
        "checkin_at": "",
        "checkin_location": "",
        "checkin_method": "",
        "scheduled_window": "今日预约 · 14:00 - 15:00",
        "dataset_id": "samples/sim_ltc_real_service",
        "profile_id": "demo_quick",
        "audit_mode": "assessment_order",
        "skip_initial_eval": True,
    },
]


def normalize_role(role: str | None) -> str:
    clean = str(role or "").strip().lower()
    if clean in VALID_ROLES:
        return clean
    return "medical_insurance"


def normalize_sku(sku: str | None) -> str:
    clean = str(sku or "").strip().lower()
    if clean in VALID_SKUS:
        return clean
    return "fixed_dual_modal"


def build_adl_mobility_benchmark(
    report: dict[str, Any] | None,
    *,
    disability_level: str = "severe_bedridden",
    cognitive_exempt: bool = False,
    device_sku: str = "fixed_dual_modal",
) -> dict[str, Any]:
    """Map deterministic physical metrics to National LTC ADL 30-pt mobility sub-items (Transfer 15 + Walking 15)."""
    sku = normalize_sku(device_sku)
    if sku == "portable_ir_service":
        return {
            "applicable": False,
            "reason": "便捷款（纯红外）面向单次上门反假服务与查体过程取证，不输出跨周期国标 ADL 移动定级；如需失能等级核验请使用固定标准款或双机组合。",
            "transfer_score": None,
            "transfer_max": 15,
            "transfer_label": "未启用",
            "walking_score": None,
            "walking_max": 15,
            "walking_label": "未启用",
            "mobility_total": None,
            "mobility_max": 30,
            "reference_grade": "仅服务/查体过程核验",
            "declared_level": disability_level,
            "cognitive_exempt": bool(cognitive_exempt),
            "fall_exempt": False,
            "consistency_status": "NOT_APPLICABLE",
            "consistency_label": "便捷款免失能定级",
        }

    pillars = (report or {}).get("pillars") or {}
    fd = pillars.get("fake_disability") or {}
    metrics = fd.get("metrics") or {}
    adl_ref = fd.get("objective_adl_reference") or {}
    tier_code = str(adl_ref.get("tier_code") or "")
    fall_total = int(((report or {}).get("fall_summary") or {}).get("confirmed_falls_total", 0))

    bed_linked_s = float(metrics.get("bed_linked_upright_s") or metrics.get("solo_upright_s") or 0.0)
    unassisted_exits = int(metrics.get("unassisted_bed_exits") or 0)
    alone_room_exits = int(metrics.get("alone_room_exits") or 0)
    peak_speed = float(metrics.get("peak_speed_px_s") or 0.0)
    bed_occ = float(metrics.get("bed_occupancy_pct") or (float(metrics.get("bed_occupancy_ratio") or 0.0) * 100.0))
    mobility_index = float(metrics.get("adl_mobility_index") or metrics.get("mobility_index") or 0.0)

    # Estimate National Standard Transfer (0/5/10/15) & Flat Walking (0/5/10/15)
    if fall_total > 0 or tier_code == "HIGH_RISK_FALL_SEVERE":
        transfer_score, transfer_label = 5, "极大帮助 / 高跌倒风险"
        walking_score, walking_label = 0, "存在真实地面跌倒 · 高危失能"
        ref_grade = "高危跌倒失能特征（临床硬豁免）"
    elif (
        tier_code == "INDEPENDENT_AMBULATORY_REF_0_1"
        or (bed_linked_s >= 12.0 and unassisted_exits >= 1)
        or alone_room_exits >= 1
        or mobility_index >= 55.0
    ):
        transfer_score, transfer_label = 15, "完全独立（无陪护自主离床）"
        walking_score, walking_label = 15, "独立平地行走（床链直立连续步行）"
        ref_grade = "自主离床行走特征（参考 0~1 级轻度/正常）"
    elif (
        tier_code == "PARTIAL_MOBILITY_REF_2"
        or unassisted_exits >= 1
        or bed_linked_s >= 4.0
        or mobility_index >= 25.0
    ):
        transfer_score, transfer_label = 10, "部分自主转移（床边起坐/短距挪动）"
        walking_score, walking_label = 5, "需辅助/床周有限活动"
        ref_grade = "部分自主转移特征（参考 2 级中度）"
    else:
        transfer_score, transfer_label = 0, "完全卧床依赖（未见自主离床）"
        walking_score, walking_label = 0, "不能独立行走（高在床依赖）"
        ref_grade = "重度卧床依赖特征（参考 3~5 级重度）"

    mobility_total = transfer_score + walking_score
    fall_exempt = fall_total > 0

    if fall_exempt:
        consistency_status = "FALL_EXEMPT"
        consistency_label = "真实跌倒临床豁免 · 自动取消假失能指控，转高危防跌倒看护"
    elif cognitive_exempt:
        consistency_status = "COGNITIVE_EXEMPT"
        consistency_label = "认知重度失智豁免已生效 · 肢体可行走不作假失能指控，转为失智防走失/夜间游走守护"
    elif disability_level == "severe_bedridden" and mobility_total >= 25:
        consistency_status = "CONTRADICTION"
        consistency_label = "与申报「重度完全卧床（移动 0 分）」显著矛盾 · 建议启动稽核/第三方盲评"
    elif disability_level == "severe_bedridden" and mobility_total >= 10:
        consistency_status = "REVIEW"
        consistency_label = "存在部分自主转移线索 · 建议结合 7~14 天连续基线开展动态复评"
    else:
        consistency_status = "CONSISTENT"
        consistency_label = "客观移动表现与申报失能等级一致 · 可作为合规免责物理佐证"

    return {
        "applicable": True,
        "transfer_score": transfer_score,
        "transfer_max": 15,
        "transfer_label": transfer_label,
        "walking_score": walking_score,
        "walking_max": 15,
        "walking_label": walking_label,
        "mobility_total": mobility_total,
        "mobility_max": 30,
        "mobility_index": round(mobility_index, 1),
        "reference_grade": ref_grade,
        "declared_level": disability_level,
        "cognitive_exempt": bool(cognitive_exempt),
        "fall_exempt": fall_exempt,
        "consistency_status": consistency_status,
        "consistency_label": consistency_label,
        "observed_metrics": {
            "bed_linked_upright_s": round(bed_linked_s, 1),
            "unassisted_bed_exits": unassisted_exits,
            "alone_room_exits": alone_room_exits,
            "peak_speed_px_s": round(peak_speed, 1),
            "bed_occupancy_pct": round(bed_occ, 1),
        },
    }


def materialize_unlinked_family_walk(
    samples_root: Path,
    *,
    config_store_path: Path | None = None,
) -> Path:
    """Create a 20s @ 5 FPS synthetic scenario of a single person walking strictly outside BedROI."""
    from .core.analytics.simulator import render_synthetic_temp_frame

    scenario_name = "sim_ltc_unlinked_family_walk"
    fps = 5
    duration_s = 20
    n_frames = fps * duration_s
    dt_ms = int(round(1000.0 / fps))
    rng = np.random.default_rng(202612)
    bed: BedROI = DEFAULT_SCENARIO_BED

    cfg = AnalyticsConfig(
        mount_mode="side_angled",
        bed_roi=bed,
        disability_level="severe_bedridden",
        service_min_duration_s=12.0,
        service_min_bedside_ratio=0.35,
        fake_disability_walk_s=6.0,
        assess_rebound_walk_s=3.5,
        fall_confirm_s=1.5,
    )

    out_dir = Path(samples_root) / scenario_name
    out_dir.mkdir(parents=True, exist_ok=True)
    for old in out_dir.glob("*.bin"):
        old.unlink()

    for idx in range(n_frames):
        t = idx / float(fps)
        persons: list[SimPerson] = []
        if t >= 2.4:
            phase = (t - 2.4) / 3.4
            cx = 122.0 + 16.0 * math.sin(phase * math.pi)
            persons.append(SimPerson(cx=cx, cy=72.0, posture="standing"))
        temp_img = render_synthetic_temp_frame(persons, bed_roi=bed, rng=rng)
        raw = encode_spi_frame(temp_img, frame_counter=idx + 1, timestamp_ms=(idx + 1) * dt_ms)
        sec = idx // fps
        hh = sec // 3600
        mm = (sec % 3600) // 60
        ss = sec % 60
        fname = f"{hh:02d}{mm:02d}{ss:02d}_{idx:05d}.bin"
        (out_dir / fname).write_bytes(raw)

    meta = {
        "scenario_name": scenario_name,
        "title": "【演练】防误杀分离：非床链单人室内活动",
        "description": "房间空床未见起卧，单人在床区外走动（如家属打扫），触发软线索人工复核而非硬性假失能定罪",
        "recommended_audit_mode": "auto",
        "fps": fps,
        "duration_s": duration_s,
        "frame_count": n_frames,
        "bed_roi": bed.to_dict(),
    }
    (out_dir / "scenario.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    if config_store_path is not None:
        store = AnalyticsConfigStore(config_store_path)
        store.set(f"samples/{scenario_name}", cfg)

    return out_dir


def _extract_key_finding(report: dict[str, Any] | None, *, cognitive_exempt: bool = False) -> str:
    if not report:
        return "待计算确定性结论"
    ov = report.get("overall_verdict")
    fall_total = int((report.get("fall_summary") or {}).get("confirmed_falls_total", 0))
    if fall_total > 0 and ov == "DETERMINISTIC_PASS":
        return f"确认地面跌倒 {fall_total} 次 · 已按临床红线豁免假失能"
    if cognitive_exempt:
        return "认知重度失智豁免已生效 · 离床活动已转为防走失/夜间游走守护"

    pillars = report.get("pillars") or {}
    for key in ("fake_disability", "fake_assessment", "fake_service"):
        p = pillars.get(key) or {}
        for cl in p.get("clauses") or []:
            if cl.get("status") == "FAIL":
                return f"{cl.get('clause_id')}: {cl.get('observed')}"
    for g in report.get("data_gates") or []:
        if g.get("status") == "FAIL":
            return f"{g.get('clause_id')}: {g.get('observed')}"
    for key in ("fake_disability", "fake_assessment", "fake_service"):
        p = pillars.get(key) or {}
        for cl in p.get("clauses") or []:
            if cl.get("status") == "WARN":
                return f"{cl.get('clause_id')}: {cl.get('observed')}"
    return "5 项数据门禁全绿 · 核验条款全部通过"


def extract_assessment_checks(report: dict[str, Any] | None, *, device_sku: str = "fixed_dual_modal") -> dict[str, Any]:
    """Extract dual-side Fake Assessment indicators: Assessor process (FA_H0/H1/H2) + Beneficiary rebound (FA_H3)."""
    pillars = (report or {}).get("pillars") or {}
    fa = pillars.get("fake_assessment") or {}
    fa_metrics = fa.get("metrics") or {}
    fa_clauses = {str(cl.get("clause_id") or ""): cl for cl in (fa.get("clauses") or [])}

    onsite_s = float(fa_metrics.get("multi_person_s") or fa_metrics.get("assessor_presence_s") or 0.0)
    exam_pct = float(fa_metrics.get("exam_ratio_pct") or fa_metrics.get("bedside_exam_ratio_pct") or 0.0)
    rebound_detected = bool(fa_metrics.get("staged_rebound_detected", False))

    h0 = fa_clauses.get("FA_H0_TAMPER") or {}
    h1 = fa_clauses.get("FA_H1_ONSITE_ASSESSOR_DURATION") or {}
    h2 = fa_clauses.get("FA_H2_BEDSIDE_PHYSICAL_EXAM") or {}
    h3 = fa_clauses.get("FA_H3_STAGED_REBOUND") or {}

    if h1.get("status") == "FAIL":
        assessor_summary = "评估师违规：" + str(h1.get("observed") or "到场时长不足/远程虚评")
        assessor_status = "FAIL"
    elif h2.get("status") == "FAIL":
        assessor_summary = "评估师违规：" + str(h2.get("observed") or "未近身床边查体")
        assessor_status = "FAIL"
    elif h0.get("status") == "FAIL":
        assessor_summary = "防作弊拦截：评估期间镜头异常遮挡"
        assessor_status = "FAIL"
    elif h1.get("status") == "WARN" or h2.get("status") == "WARN":
        assessor_summary = "评估过程存疑（时长或查体占比落入复核区）"
        assessor_status = "WARN"
    elif h1.get("status") == "PASS" or h2.get("status") == "PASS":
        assessor_summary = f"评估师上门过程达标（共现 {onsite_s:.1f}s · 近床查体 {exam_pct:.0f}%）"
        assessor_status = "PASS"
    else:
        assessor_summary = "非上门评估单（仅核验日常/复评基线）"
        assessor_status = "NEUTRAL"

    is_portable = normalize_sku(device_sku) == "portable_ir_service"
    if rebound_detected or h3.get("status") == "FAIL":
        rebound_status = "FAIL"
        rebound_summary = "检出评估员离场后瞬间自主下床行走（确定性演戏装失能）"
    elif is_portable:
        rebound_status = "NEUTRAL"
        rebound_summary = "便捷款随身带走，仅核验评估师在场过程（抓走后演戏需固定款常驻）"
    else:
        rebound_status = "PASS"
        rebound_summary = "未检出评估离场后异常起身演戏反差"

    return {
        "onsite_duration_s": round(onsite_s, 1),
        "bedside_exam_pct": round(exam_pct, 1),
        "staged_rebound_detected": rebound_detected or (h3.get("status") == "FAIL"),
        "assessor_status": assessor_status,
        "assessor_summary": assessor_summary,
        "rebound_status": rebound_status,
        "rebound_summary": rebound_summary,
        "fa_verdict": str(fa.get("verdict") or "NOT_EVALUATED"),
    }


def _sanitize_case_summary(row: dict[str, Any], role: str) -> dict[str, Any]:
    report = row.get("report") or {}
    has_report = bool(report)
    views = report.get("stakeholder_views") or {}
    role_view = views.get(role) or views.get("medical_insurance") or {}
    integ = report.get("integrity") or {}
    gates = report.get("data_gates") or []
    gates_passed = sum(1 for g in gates if g.get("status") == "PASS")
    device_sku = normalize_sku(row.get("device_sku"))
    cognitive_exempt = bool(row.get("cognitive_exempt"))
    wf_state = str(row.get("workflow_state") or "pending_med")

    adl_bench = (
        build_adl_mobility_benchmark(
            report,
            disability_level=str(row.get("disability_level") or "severe_bedridden"),
            cognitive_exempt=cognitive_exempt,
            device_sku=device_sku,
        )
        if has_report
        else {
            "applicable": False,
            "reason": "待现场评估员上门完成实名签到与数据采集后自动计算。",
            "consistency_status": "PENDING",
            "consistency_label": "待采集计算",
        }
    )
    assessment_checks = (
        extract_assessment_checks(report, device_sku=device_sku)
        if has_report
        else {
            "onsite_duration_s": 0.0,
            "bedside_exam_pct": 0.0,
            "staged_rebound_detected": False,
            "assessor_status": "NEUTRAL",
            "assessor_summary": "待现场评估员上门签到并启动设备采集",
            "rebound_status": "NEUTRAL",
            "rebound_summary": "待采集完成后由后台独立核验",
            "fa_verdict": "PENDING_CAPTURE",
        }
    )

    overall_verdict = str(row.get("overall_verdict") or ("PENDING_CAPTURE" if not has_report else "INCONCLUSIVE"))
    overall_label = str(
        row.get("overall_verdict_label")
        or ("待上门采集" if not has_report else "")
    )

    return {
        "order_code": row["order_code"],
        "case_code": row["case_code"],
        "masked_name": row["masked_name"],
        "disability_level": row["disability_level"],
        "disability_label": row["disability_label"],
        "device_id": row["device_id"],
        "device_sku": device_sku,
        "device_sku_label": DEVICE_SKU_LABELS.get(device_sku, device_sku),
        "cognitive_exempt": cognitive_exempt,
        "region_tag": row["region_tag"],
        "order_type": row["order_type"],
        "order_type_label": ORDER_TYPE_LABELS.get(row["order_type"], row["order_type"]),
        "scenario_tag": row["scenario_tag"],
        "primary_pillar": row["primary_pillar"],
        "primary_pillar_label": PILLAR_LABELS.get(row["primary_pillar"], row["primary_pillar"]),
        "title": row["title"],
        "description": row["description"],
        "org_name": row["org_name"],
        "org_code": str(row.get("org_code") or "ORG-ASSESS-HX"),
        "staff_code": row["staff_code"],
        "assessor_username": str(row.get("assessor_username") or ""),
        "workflow_state": wf_state,
        "workflow_state_label": WORKFLOW_STATE_LABELS.get(wf_state, wf_state),
        "checkin_at": str(row.get("checkin_at") or ""),
        "checkin_location": str(row.get("checkin_location") or ""),
        "checkin_method": str(row.get("checkin_method") or ""),
        "scheduled_window": row["scheduled_window"],
        "dataset_id": row["dataset_id"],
        "profile_id": row["profile_id"],
        "audit_mode": row["audit_mode"],
        "source_type": row.get("source_type") or "simulation",
        "source_type_label": "真机实测" if (row.get("source_type") == "real_device") else "假评估演练",
        "review_status": row["review_status"],
        "review_status_label": row["review_status_label"],
        "review_actions_count": int(row.get("review_actions_count") or 0),
        "engine_version": row.get("engine_version") or ENGINE_VERSION,
        "overall_verdict": overall_verdict,
        "overall_verdict_label": overall_label,
        "certificate_id": row.get("certificate_id") or "",
        "sha256": row.get("sha256") or "",
        "fall_confirmed": bool(row.get("fall_confirmed")),
        "evaluated_at": row.get("evaluated_at") or "",
        "elapsed_s": integ.get("elapsed_s", 0),
        "gates_passed": gates_passed,
        "gates_total": len(gates),
        "key_finding": _extract_key_finding(report if has_report else None, cognitive_exempt=cognitive_exempt),
        "adl_benchmark": adl_bench,
        "assessment_checks": assessment_checks,
        "stakeholder_view": role_view,
    }


def _extract_sanitized_capture_gates(report: dict[str, Any] | None) -> list[dict[str, str]]:
    """Safe 5-gate green/red capture receipt for field assessors (zero audit thresholds or verdicts)."""
    if not report:
        return []
    out: list[dict[str, str]] = []
    for g in report.get("data_gates") or []:
        st = str(g.get("status") or "PASS")
        out.append(
            {
                "clause_id": str(g.get("clause_id") or ""),
                "title": str(g.get("title") or ""),
                "status": "PASS" if st == "PASS" else "FAIL",
                "hint": "采集正常（绿灯）" if st == "PASS" else "采集质量未达标，请检查设备角度/网络并补采",
            }
        )
    return out


def sanitize_case_for_user(
    row: dict[str, Any],
    user: dict[str, Any],
    *,
    is_detail: bool = False,
) -> dict[str, Any]:
    """Apply strict RBAC data projection and anti-collusion redaction based on authenticated user role."""
    user_role = str(user.get("role") or "assessor")
    stakeholder = str(user.get("stakeholder_view") or "medical_insurance")
    device_sku = normalize_sku(row.get("device_sku"))
    sku_profile = DEVICE_SKU_PROFILES.get(device_sku, DEVICE_SKU_PROFILES["fixed_dual_modal"])
    wf_state = str(row.get("workflow_state") or "pending_med")

    if user_role == "assessor":
        report = row.get("report")
        capture_gates = _extract_sanitized_capture_gates(report)
        gates_passed = sum(1 for g in capture_gates if g["status"] == "PASS")
        base: dict[str, Any] = {
            "order_code": row["order_code"],
            "case_code": row["case_code"],
            "masked_name": row["masked_name"],
            "disability_level": row["disability_level"],
            "disability_label": row["disability_label"],
            "device_id": row["device_id"],
            "device_sku": device_sku,
            "device_sku_label": DEVICE_SKU_LABELS.get(device_sku, device_sku),
            "cognitive_exempt": bool(row.get("cognitive_exempt")),
            "region_tag": row["region_tag"],
            "order_type": row["order_type"],
            "order_type_label": ORDER_TYPE_LABELS.get(row["order_type"], row["order_type"]),
            "title": row["title"],
            "org_name": row["org_name"],
            "org_code": str(row.get("org_code") or "ORG-ASSESS-HX"),
            "staff_code": row["staff_code"],
            "assessor_username": str(row.get("assessor_username") or ""),
            "scheduled_window": row["scheduled_window"],
            "source_type": row.get("source_type") or "simulation",
            "source_type_label": "真机实测" if (row.get("source_type") == "real_device") else "评估任务",
            "workflow_state": wf_state,
            "workflow_state_label": WORKFLOW_STATE_LABELS.get(wf_state, wf_state),
            "checkin_at": str(row.get("checkin_at") or ""),
            "checkin_location": str(row.get("checkin_location") or ""),
            "checkin_method": str(row.get("checkin_method") or ""),
            "capture_gates": capture_gates,
            "gates_passed": gates_passed,
            "gates_total": len(capture_gates),
            "capture_ready": bool(capture_gates) and gates_passed == len(capture_gates),
            "redaction_notice": "防串通权限隔离：现场评估员仅可见本人任务、实名签到与 5 项采集门禁状态；系统严禁向前端返回走后演戏监测、失能反差及任何稽核裁定结论。",
        }
        if is_detail:
            base["sku_profile"] = {
                "sku": sku_profile["sku"],
                "name": sku_profile["name"],
                "short_label": sku_profile["short_label"],
                "mount_spec": sku_profile["mount_spec"],
            }
            base["available_actions"] = []
        return base

    if user_role == "dispatcher":
        base_disp: dict[str, Any] = {
            "order_code": row["order_code"],
            "case_code": row["case_code"],
            "masked_name": row["masked_name"],
            "disability_level": row["disability_level"],
            "disability_label": row["disability_label"],
            "device_id": row["device_id"],
            "device_sku": device_sku,
            "device_sku_label": DEVICE_SKU_LABELS.get(device_sku, device_sku),
            "cognitive_exempt": bool(row.get("cognitive_exempt")),
            "region_tag": row["region_tag"],
            "order_type": row["order_type"],
            "order_type_label": ORDER_TYPE_LABELS.get(row["order_type"], row["order_type"]),
            "title": row["title"],
            "org_name": row["org_name"],
            "org_code": str(row.get("org_code") or "ORG-ASSESS-HX"),
            "staff_code": row["staff_code"],
            "assessor_username": str(row.get("assessor_username") or ""),
            "scheduled_window": row["scheduled_window"],
            "source_type": row.get("source_type") or "simulation",
            "source_type_label": "真机实测" if (row.get("source_type") == "real_device") else "评估任务",
            "workflow_state": wf_state,
            "workflow_state_label": WORKFLOW_STATE_LABELS.get(wf_state, wf_state),
            "checkin_at": str(row.get("checkin_at") or ""),
            "checkin_location": str(row.get("checkin_location") or ""),
            "checkin_method": str(row.get("checkin_method") or ""),
            "redaction_notice": "派单调度视角：负责派单与设备/豁免配置，不可查看稽核明细或执行审单操作。",
        }
        if is_detail:
            base_disp["sku_profile"] = sku_profile
            base_disp["available_actions"] = []
        return base_disp

    # qc_reviewer / med_auditor / executive — full deterministic audit evidence
    summary = _sanitize_case_summary(row, stakeholder)
    if not is_detail:
        return summary
    report = row.get("report")
    views = (report or {}).get("stakeholder_views") or {}
    return {
        **summary,
        "sku_profile": sku_profile,
        "physical_boundaries": PHYSICAL_BOUNDARY_NOTES,
        "report": report,
        "all_stakeholder_views": views,
        "review_actions": row.get("review_actions") or [],
        "available_actions": list(ROLE_WORKFLOW_ACTIONS.get(user_role, [])),
    }


class DemoPlatformService:
    """Orchestrates real-device audit records, dual-SKU drill library, and tri-party verification views."""

    def __init__(self, data_root: Path) -> None:
        self.data_root = Path(data_root)
        self.data_root.mkdir(parents=True, exist_ok=True)
        self.samples_root = self.data_root / "samples"
        self.config_store_path = self.data_root / "analytics_configs.json"
        self.db = SanjiaDB(self.data_root / "sanjia.db")
        self.catalog = DatasetCatalog(self.data_root)
        self.config_store = AnalyticsConfigStore(self.config_store_path)

    def ensure_scenarios_materialized(self) -> None:
        for name in SCENARIO_META:
            ds_dir = self.samples_root / name
            if not ds_dir.is_dir() or not any(ds_dir.glob("*.bin")):
                materialize_scenario_dataset(
                    name,
                    self.samples_root,
                    config_store_path=self.config_store_path,
                )
        unlinked_dir = self.samples_root / "sim_ltc_unlinked_family_walk"
        if not unlinked_dir.is_dir() or not any(unlinked_dir.glob("*.bin")):
            materialize_unlinked_family_walk(
                self.samples_root,
                config_store_path=self.config_store_path,
            )
        self.config_store = AnalyticsConfigStore(self.config_store_path)
        self.catalog.scan()

    def sync_existing_real_datasets(self) -> int:
        """Auto-discover any non-simulation real device datasets on disk and ensure they have real_device work orders."""
        existing_ds_ids = {
            str(c.get("dataset_id") or "")
            for c in self.db.list_cases(source_type="real_device")
        }
        registered = 0
        for item in self.catalog.scan():
            ds_id = str(item.get("id") or "")
            name = str(item.get("name") or "")
            if not ds_id or name.startswith("sim_ltc_"):
                continue
            if int(item.get("frame_count") or 0) < 20:
                continue
            if ds_id in existing_ds_ids:
                continue
            try:
                self.evaluate_and_register_real_dataset(
                    ds_id,
                    device_id=str(item.get("device_id") or "ASH01202"),
                    device_sku="fixed_dual_modal",
                    disability_level="severe_bedridden",
                    order_type="monitoring",
                    profile_id="demo_quick",
                    audit_mode="auto",
                )
                registered += 1
            except Exception:
                continue
        return registered

    def ensure_seeded(self, *, force_recompute: bool = False, reset_profiles: bool = False) -> dict[str, Any]:
        self.ensure_scenarios_materialized()
        existing_map = {c["order_code"]: c for c in self.db.list_cases()}
        computed_count = 0

        # Clean up legacy V1/V2 simulation order codes so drill list stays clean and consistent
        valid_drill_codes = {item["order_code"] for item in DEMO_CASES}
        with self.db._lock:
            for code, row in list(existing_map.items()):
                if row.get("source_type") != "real_device" and code not in valid_drill_codes:
                    self.db._conn.execute("DELETE FROM work_orders WHERE order_code = ?", (code,))
            self.db._conn.commit()

        existing_map = {c["order_code"]: c for c in self.db.list_cases()}

        for item in DEMO_CASES:
            b = item["beneficiary"]
            ben_id = self.db.upsert_beneficiary(
                case_code=b["case_code"],
                masked_name=b["masked_name"],
                disability_level=b["disability_level"],
                disability_label=b["disability_label"],
                device_id=b["device_id"],
                region_tag=b["region_tag"],
                cognitive_exempt=bool(b.get("cognitive_exempt", False)),
            )
            sku = normalize_sku(item.get("device_sku"))
            self.db.upsert_work_order(
                order_code=item["order_code"],
                beneficiary_id=ben_id,
                order_type=item["order_type"],
                scenario_tag=item["scenario_tag"],
                primary_pillar=item["primary_pillar"],
                title=item["title"],
                description=item["description"],
                org_name=item["org_name"],
                org_code=item.get("org_code", "ORG-ASSESS-HX"),
                staff_code=item["staff_code"],
                assessor_username=item.get("assessor_username", ""),
                workflow_state=item.get("workflow_state", "pending_med"),
                checkin_at=item.get("checkin_at", ""),
                checkin_location=item.get("checkin_location", ""),
                checkin_method=item.get("checkin_method", ""),
                scheduled_window=item["scheduled_window"],
                dataset_id=item["dataset_id"],
                profile_id=item["profile_id"],
                audit_mode=item["audit_mode"],
                source_type="simulation",
                device_sku=sku,
                reset_profile=reset_profiles,
            )

            if item.get("skip_initial_eval"):
                if reset_profiles:
                    with self.db._lock:
                        self.db._conn.execute(
                            "DELETE FROM audit_records WHERE order_id = (SELECT id FROM work_orders WHERE order_code = ?)",
                            (item["order_code"],),
                        )
                        self.db._conn.commit()
                continue

            existing = existing_map.get(item["order_code"])
            needs_eval = force_recompute or (existing is None) or (existing.get("report") is None)
            if needs_eval:
                profile_to_use = item["profile_id"] if reset_profiles or existing is None else existing["profile_id"]
                mode_to_use = item["audit_mode"] if reset_profiles or existing is None else existing["audit_mode"]
                self._evaluate_and_store(
                    order_code=item["order_code"],
                    dataset_id=item["dataset_id"],
                    profile_id=profile_to_use,
                    audit_mode=mode_to_use,
                    device_sku=sku,
                )
                computed_count += 1

        real_registered = self.sync_existing_real_datasets()
        all_rows = self.db.list_cases()
        return {
            "total_cases": len(all_rows),
            "drill_cases": len(DEMO_CASES),
            "real_device_cases": sum(1 for r in all_rows if r.get("source_type") == "real_device"),
            "real_auto_registered": real_registered,
            "computed_count": computed_count,
        }

    def _evaluate_and_store(
        self,
        *,
        order_code: str,
        dataset_id: str,
        profile_id: str,
        audit_mode: str,
        device_sku: str = "fixed_dual_modal",
    ) -> dict[str, Any]:
        ds = self.catalog.get(dataset_id)
        if ds is None:
            self.catalog.scan()
            ds = self.catalog.get(dataset_id)
        if ds is None:
            raise FileNotFoundError(f"Dataset not found for evaluation: {dataset_id}")
        self.config_store = AnalyticsConfigStore(self.config_store_path)
        cfg = self.config_store.get(dataset_id)
        sku = normalize_sku(device_sku)
        if sku == "portable_ir_service":
            cfg = cfg.updated({
                "enabled": True,
                "perception_backend": "auto",
                "device_profile": "portable_ir_service",
                "fall_enabled": False,
            })
            if cfg.bed_roi is None and dataset_id.startswith("samples/sim_ltc_"):
                cfg = cfg.updated({"bed_roi": DEFAULT_SCENARIO_BED.to_dict()})
        else:
            if cfg.bed_roi is None:
                if dataset_id.startswith("samples/sim_ltc_"):
                    cfg = cfg.updated({"bed_roi": DEFAULT_SCENARIO_BED.to_dict()})
                else:
                    auto_res = auto_detect_bed_from_dataset(ds, cfg)
                    if auto_res.ok and auto_res.bed_roi is not None:
                        cfg = cfg.updated({"bed_roi": auto_res.bed_roi.to_dict()})
                        self.config_store.set(dataset_id, cfg)
            cfg = cfg.updated({
                "enabled": True,
                "perception_backend": "auto",
                "device_profile": "fixed_dual_modal",
                "mount_mode": "side_angled",
            })
        report = evaluate_dataset_compliance(
            ds,
            cfg,
            profile_id=profile_id,
            audit_mode=audit_mode,
            include_keyframes=True,
        )
        self.db.save_audit_record(order_code, report)
        return report

    def get_capabilities(self) -> dict[str, Any]:
        return {
            "engine_version": ENGINE_VERSION,
            "enabled_modules": get_enabled_modules(),
            "ml_runtime": get_ml_runtime_status(),
            "device_skus": DEVICE_SKU_PROFILES,
            "combined_workflows": COMBINED_WORKFLOWS,
            "physical_boundaries": PHYSICAL_BOUNDARY_NOTES,
            "demo_accounts": list_demo_accounts_public(),
        }

    def _scope_filters_for_user(self, user: dict[str, Any]) -> dict[str, str | None]:
        role = str(user.get("role") or "assessor")
        if role == "assessor":
            return {"org_code": None, "assessor_username": str(user["username"])}
        if role in ("dispatcher", "qc_reviewer"):
            return {"org_code": str(user["org_code"]), "assessor_username": None}
        return {"org_code": None, "assessor_username": None}

    def _assert_case_access(self, row: dict[str, Any], user: dict[str, Any]) -> None:
        role = str(user.get("role") or "assessor")
        if role == "assessor":
            if str(row.get("assessor_username") or "") != str(user.get("username") or ""):
                raise PermissionError("越权拦截：现场评估员仅可访问派发至本人名下的评估任务")
        elif role in ("dispatcher", "qc_reviewer"):
            if str(row.get("org_code") or "") != str(user.get("org_code") or ""):
                raise PermissionError("跨机构隔离拦截：当前账号仅可访问本机构所属评估工单")

    def get_overview_for_user(self, user: dict[str, Any], *, device_sku: str | None = None) -> dict[str, Any]:
        role = str(user.get("role") or "assessor")
        stakeholder = str(user.get("stakeholder_view") or "medical_insurance")
        norm_sku = normalize_sku(device_sku) if device_sku else "fixed_dual_modal"
        scope = self._scope_filters_for_user(user)
        all_rows = self.db.list_cases(
            org_code=scope["org_code"],
            assessor_username=scope["assessor_username"],
        )

        wf_counts = {k: 0 for k in WORKFLOW_STATE_LABELS}
        for r in all_rows:
            wf = str(r.get("workflow_state") or "pending_med")
            wf_counts[wf] = wf_counts.get(wf, 0) + 1

        if role in ("assessor", "dispatcher"):
            # Strictly never expose audit verdicts or rebound numbers to field assessors / dispatchers
            kpis = [
                {"id": "assigned", "label": "待上门任务", "value": wf_counts["assigned"], "sub": "已派单待评估员实名签到", "tone": "navy"},
                {"id": "in_progress", "label": "已签到 · 采集中", "value": wf_counts["in_progress"], "sub": "正在采集并等待 5 项门禁回执", "tone": "warn"},
                {"id": "submitted", "label": "已提交进入审核", "value": wf_counts["pending_qc"] + wf_counts["pending_med"] + wf_counts["approved"], "sub": "由质控与医保后台独立核验", "tone": "pass"},
                {"id": "returned", "label": "退回重新上门", "value": wf_counts["returned"], "sub": "弱网残缺或需补充近床查体", "tone": "fail"},
            ]
            return {
                "user": user,
                "role": role,
                "role_label": user.get("role_label") or role,
                "mission": {
                    "title": f"{user.get('org_name', '')} · {user.get('role_label', '')}",
                    "subtitle": user.get("boundary_note") or "",
                    "focus_tags": ["实名定位+NFC签到", "5项采集门禁绿灯", "防串通权限隔离"],
                },
                "active_sku": norm_sku,
                "active_sku_profile": DEVICE_SKU_PROFILES[norm_sku],
                "kpis": kpis,
                "workflow_counts": wf_counts,
                "counts": {"total": len(all_rows)},
                "org_rankings": [],
                "recent_review_actions": [],
            }

        real_rows = [r for r in all_rows if r.get("source_type") == "real_device"]
        drill_rows = [r for r in all_rows if r.get("source_type") != "real_device"]
        fail_n = sum(1 for r in all_rows if r.get("overall_verdict") == "DETERMINISTIC_FAIL")
        review_n = sum(1 for r in all_rows if r.get("overall_verdict") == "REVIEW_REQUIRED")
        pass_n = sum(1 for r in all_rows if r.get("overall_verdict") == "DETERMINISTIC_PASS")
        inc_n = sum(1 for r in all_rows if r.get("overall_verdict") == "INCONCLUSIVE")
        fall_n = sum(1 for r in all_rows if r.get("fall_confirmed"))
        reviewed_n = sum(1 for r in all_rows if r.get("review_status") != "pending")

        if role == "qc_reviewer":
            kpis = [
                {"id": "pending_qc", "label": "待本机构质控初审", "value": wf_counts["pending_qc"], "sub": "上报医保前最后一道拦截关", "tone": "navy"},
                {"id": "fail", "label": "异常秒评 / 演戏预警", "value": fail_n, "sub": "提前拦截防评估机构连带扣分", "tone": "fail"},
                {"id": "pass", "label": "已签发免责 / 达标单", "value": pass_n, "sub": "近床查体与 5 项门禁全绿", "tone": "pass"},
                {"id": "returned", "label": "退回重评 / 补采中", "value": wf_counts["returned"] + inc_n, "sub": "弱网断流或查体不足已打回", "tone": "warn"},
            ]
        else:
            kpis = [
                {"id": "pending_med", "label": "待医保终审裁定", "value": wf_counts["pending_med"], "sub": f"含联网真机实测 {len(real_rows)} 单", "tone": "navy"},
                {"id": "fail", "label": "假评估 / 演戏反差拦截", "value": fail_n, "sub": "秒评未查体 · 走后起身 · 能力矛盾", "tone": "fail"},
                {"id": "review", "label": "待复评 / 补采队列", "value": review_n + inc_n, "sub": "防家属误杀线索与弱网残缺单", "tone": "warn"},
                {"id": "pass", "label": "合规免责 / 跌倒豁免", "value": pass_n, "sub": f"含临床跌倒硬豁免 {fall_n} 单", "tone": "pass"},
            ]

        # Build cross-org compliance ranking for executive / med_auditor dashboard
        org_map: dict[str, dict[str, Any]] = {}
        for r in all_rows:
            oname = str(r.get("org_name") or "未命名机构")
            ocode = str(r.get("org_code") or "ORG")
            bucket = org_map.setdefault(
                oname,
                {"org_code": ocode, "org_name": oname, "total": 0, "pass": 0, "fail": 0, "pending": 0},
            )
            bucket["total"] += 1
            ov = str(r.get("overall_verdict") or "")
            if ov == "DETERMINISTIC_PASS":
                bucket["pass"] += 1
            elif ov == "DETERMINISTIC_FAIL":
                bucket["fail"] += 1
            if str(r.get("workflow_state") or "") in ("assigned", "in_progress", "pending_qc", "pending_med"):
                bucket["pending"] += 1
        org_rankings = []
        for b in org_map.values():
            denom = max(1, b["pass"] + b["fail"])
            b["compliance_rate_pct"] = round((b["pass"] / denom) * 100.0, 1)
            org_rankings.append(b)
        org_rankings.sort(key=lambda x: (-x["fail"], -x["total"]))

        pillar_counts = {
            "fake_disability": sum(1 for r in all_rows if r.get("primary_pillar") == "fake_disability"),
            "fake_assessment": sum(1 for r in all_rows if r.get("primary_pillar") == "fake_assessment"),
            "fake_service": sum(1 for r in all_rows if r.get("primary_pillar") == "fake_service"),
            "fall_exempt": sum(1 for r in all_rows if r.get("primary_pillar") == "fall_exempt"),
        }
        sku_counts = {
            sku: sum(1 for r in all_rows if r.get("device_sku") == sku)
            for sku in VALID_SKUS
        }

        return {
            "user": user,
            "role": role,
            "role_label": user.get("role_label") or role,
            "mission": ROLE_MISSIONS.get(stakeholder, ROLE_MISSIONS["medical_insurance"]),
            "active_sku": norm_sku,
            "active_sku_profile": DEVICE_SKU_PROFILES[norm_sku],
            "kpis": kpis,
            "workflow_counts": wf_counts,
            "counts": {
                "total": len(all_rows),
                "real_device": len(real_rows),
                "simulation": len(drill_rows),
                "deterministic_fail": fail_n,
                "review_required": review_n,
                "deterministic_pass": pass_n,
                "inconclusive": inc_n,
                "fall_exempt": fall_n,
                "reviewed": reviewed_n,
            },
            "pillar_counts": pillar_counts,
            "sku_counts": sku_counts,
            "org_rankings": org_rankings,
            "recent_review_actions": self.db.list_recent_review_actions(10),
        }

    def list_cases_for_user(
        self,
        user: dict[str, Any],
        *,
        verdict: str | None = None,
        pillar: str | None = None,
        order_type: str | None = None,
        source_type: str | None = None,
        device_sku: str | None = None,
        workflow_state: str | None = None,
    ) -> list[dict[str, Any]]:
        scope = self._scope_filters_for_user(user)
        # Field assessors & dispatchers cannot filter by hidden audit verdicts
        eff_verdict = verdict if user["permissions"].get("can_view_rebound_and_audit") else None
        rows = self.db.list_cases(
            verdict=eff_verdict,
            pillar=pillar,
            order_type=order_type,
            source_type=source_type,
            device_sku=device_sku,
            org_code=scope["org_code"],
            assessor_username=scope["assessor_username"],
            workflow_state=workflow_state,
        )
        return [sanitize_case_for_user(r, user, is_detail=False) for r in rows]

    def get_case_detail_for_user(self, order_code: str, user: dict[str, Any]) -> dict[str, Any] | None:
        row = self.db.get_case(order_code)
        if row is None:
            return None
        self._assert_case_access(row, user)
        return sanitize_case_for_user(row, user, is_detail=True)

    def dispatch_assessment_task(self, user: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
        if not user["permissions"].get("can_dispatch"):
            raise PermissionError("当前岗位无权新建或派发评估任务")
        masked_name = str(payload.get("masked_name") or "").strip() or "新派单参保人"
        dl = str(payload.get("disability_level") or "severe_bedridden").strip()
        dl_labels = {
            "severe_bedridden": "申报重度失能（完全卧床）",
            "moderate": "申报中度失能（部分自主活动）",
            "mild": "申报轻度失能（室内可自主行走）",
        }
        if dl not in dl_labels:
            dl = "severe_bedridden"
        device_id = str(payload.get("device_id") or "ASH01202").strip() or "ASH01202"
        sku = normalize_sku(payload.get("device_sku"))
        region_tag = str(payload.get("region_tag") or "姑苏试点片区 · 新建派单").strip() or "姑苏试点片区"
        cognitive_exempt = bool(payload.get("cognitive_exempt", False))
        assessor_username = str(payload.get("assessor_username") or "assessor_hx").strip() or "assessor_hx"
        scheduled_window = str(payload.get("scheduled_window") or "今日预约上门").strip() or "今日预约上门"

        assessor = self.db.get_user_by_username(assessor_username)
        if assessor is None or assessor.get("role") != "assessor":
            raise ValueError(f"指定的现场评估员账号不存在或非评估员岗位：{assessor_username}")

        sample_key = str(payload.get("scenario_sample") or "compliant").strip()
        sample_datasets = {
            "compliant": ("samples/sim_ltc_real_service", "assessment_order"),
            "staged_rebound": ("samples/sim_ltc_fake_assessment_staged", "auto"),
            "ghost_assessor": ("samples/sim_ltc_fake_service_ghost", "assessment_order"),
        }
        dataset_id, audit_mode = sample_datasets.get(sample_key, sample_datasets["compliant"])

        stamp = datetime.now(timezone.utc).strftime("%m%d%H%M%S")
        order_code = f"WO-FA-D{stamp}"
        case_code = f"ASSESS-2026-D{stamp}"
        ben_id = self.db.upsert_beneficiary(
            case_code=case_code,
            masked_name=masked_name,
            disability_level=dl,
            disability_label=dl_labels[dl],
            device_id=device_id,
            region_tag=region_tag,
            cognitive_exempt=cognitive_exempt,
        )
        sku_name = DEVICE_SKU_PROFILES[sku]["name"]
        self.db.upsert_work_order(
            order_code=order_code,
            beneficiary_id=ben_id,
            order_type="assessment",
            scenario_tag=f"新派上门评估 · {sku_name}",
            primary_pillar="fake_assessment",
            title=f"【已派单】{masked_name} 失能等级上门评估（{sku_name}）",
            description=f"由 {user['display_name']} 派发至 {assessor['display_name']}（{assessor['staff_code']}），配置设备 {device_id}（{sku_name}）。",
            org_name=assessor["org_name"],
            org_code=assessor["org_code"],
            staff_code=assessor["staff_code"],
            assessor_username=assessor["username"],
            workflow_state="assigned",
            scheduled_window=scheduled_window,
            dataset_id=dataset_id,
            profile_id="demo_quick",
            audit_mode=audit_mode,
            source_type="simulation",
            device_sku=sku,
            reset_profile=True,
        )
        self.db.add_dispatch_log(
            order_code,
            role=user["role"],
            operator_label=f"{user['display_name']} · {user['org_name']}",
            note=f"派发给 {assessor['display_name']}（{assessor['staff_code']}），设备 {device_id} / {sku_name}",
        )
        detail = self.get_case_detail_for_user(order_code, user)
        assert detail is not None
        return detail

    def assessor_checkin(
        self,
        order_code: str,
        user: dict[str, Any],
        *,
        location: str = "",
        method: str = "实名定位 + NFC 打卡",
    ) -> dict[str, Any]:
        if not user["permissions"].get("can_checkin_submit"):
            raise PermissionError("仅现场评估员岗位可执行实名定位签到")
        row = self.db.get_case(order_code)
        if row is None:
            raise KeyError(f"Unknown order_code: {order_code}")
        self._assert_case_access(row, user)
        updated = self.db.update_workflow_checkin(
            order_code,
            assessor_username=user["username"],
            location=location or f"{row['region_tag']}（实名定位距离 9m）",
            method=method or "实名定位 + NFC 打卡",
            operator_label=f"{user['display_name']} · {user['org_name']}",
        )
        return sanitize_case_for_user(updated, user, is_detail=True)

    def assessor_submit(
        self,
        order_code: str,
        user: dict[str, Any],
        *,
        note: str = "",
    ) -> dict[str, Any]:
        if not user["permissions"].get("can_checkin_submit"):
            raise PermissionError("仅现场评估员岗位可提交现场采集结果")
        row = self.db.get_case(order_code)
        if row is None:
            raise KeyError(f"Unknown order_code: {order_code}")
        self._assert_case_access(row, user)
        if str(row.get("workflow_state") or "") == "assigned":
            raise ValueError("请先完成实名定位/NFC 签到，再提交现场采集结果")
        self._evaluate_and_store(
            order_code=order_code,
            dataset_id=row["dataset_id"],
            profile_id=row["profile_id"],
            audit_mode=row["audit_mode"],
            device_sku=str(row.get("device_sku") or "fixed_dual_modal"),
        )
        updated = self.db.mark_assessor_submitted(
            order_code,
            operator_label=f"{user['display_name']} · {user['org_name']}",
            note=note,
        )
        return sanitize_case_for_user(updated, user, is_detail=True)

    def apply_workflow_action(
        self,
        order_code: str,
        *,
        user: dict[str, Any],
        action_code: str,
        note: str = "",
    ) -> dict[str, Any]:
        row = self.db.get_case(order_code)
        if row is None:
            raise KeyError(f"Unknown order_code: {order_code}")
        self._assert_case_access(row, user)
        action = self.db.apply_workflow_action(
            order_code,
            user=user,
            action_code=action_code,
            note=note,
        )
        detail = self.get_case_detail_for_user(order_code, user)
        assert detail is not None
        return {
            "action": action,
            "case": detail,
        }

    def get_overview(self, role: str | None, *, device_sku: str | None = None) -> dict[str, Any]:
        norm_role = normalize_role(role)
        norm_sku = normalize_sku(device_sku) if device_sku else "fixed_dual_modal"
        all_rows = self.db.list_cases()
        real_rows = [r for r in all_rows if r.get("source_type") == "real_device"]
        drill_rows = [r for r in all_rows if r.get("source_type") != "real_device"]

        total = len(all_rows)
        real_n = len(real_rows)
        sim_n = len(drill_rows)
        fail_n = sum(1 for r in all_rows if r.get("overall_verdict") == "DETERMINISTIC_FAIL")
        review_n = sum(1 for r in all_rows if r.get("overall_verdict") == "REVIEW_REQUIRED")
        pass_n = sum(1 for r in all_rows if r.get("overall_verdict") == "DETERMINISTIC_PASS")
        inc_n = sum(1 for r in all_rows if r.get("overall_verdict") == "INCONCLUSIVE")
        fall_n = sum(1 for r in all_rows if r.get("fall_confirmed"))
        reviewed_n = sum(1 for r in all_rows if r.get("review_status") != "pending")

        if norm_role == "medical_insurance":
            kpis = [
                {"id": "real", "label": "真机实测评估单", "value": real_n, "sub": f"另含 {sim_n} 份典型假评估演练单", "tone": "navy"},
                {"id": "fail", "label": "假评估 / 演戏反差拦截", "value": fail_n, "sub": "秒评未查体 · 走后起身 · 能力矛盾", "tone": "fail"},
                {"id": "review", "label": "待复评 / 补采队列", "value": review_n + inc_n, "sub": "防家属误杀线索与弱网残缺单", "tone": "warn"},
                {"id": "pass", "label": "合规免责 / 跌倒豁免", "value": pass_n, "sub": f"含临床跌倒硬豁免 {fall_n} 单", "tone": "pass"},
            ]
        elif norm_role == "insurer_assessor":
            kpis = [
                {"id": "real", "label": "真机上门评估样本", "value": real_n, "sub": f"覆盖便捷初评与固定复评", "tone": "navy"},
                {"id": "fail", "label": "异常评估 / 演戏预警", "value": fail_n, "sub": "提前拦截秒评与失能不符风险", "tone": "fail"},
                {"id": "pass", "label": "已签发评估免责凭证", "value": pass_n, "sub": "带国标 ADL 30分对照与 SHA-256", "tone": "pass"},
                {"id": "review", "label": "待人工复核 / 失智核查", "value": review_n + inc_n, "sub": "边界线索与补采重评", "tone": "warn"},
            ]
        else:
            kpis = [
                {"id": "real", "label": "关联失能评估基线单", "value": real_n, "sub": "与真机实测同源留档", "tone": "navy"},
                {"id": "pass", "label": "合规评估与高危看护", "value": pass_n, "sub": f"含真实跌倒重点看护 {fall_n} 户", "tone": "pass"},
                {"id": "fail", "label": "复评争议风险提示", "value": fail_n, "sub": "提前协同复核防连带拒付", "tone": "fail"},
                {"id": "review", "label": "待协同核查", "value": review_n + inc_n, "sub": "边界线索与补采单", "tone": "warn"},
            ]

        pillar_counts = {
            "fake_disability": sum(1 for r in all_rows if r.get("primary_pillar") == "fake_disability"),
            "fake_assessment": sum(1 for r in all_rows if r.get("primary_pillar") == "fake_assessment"),
            "fake_service": sum(1 for r in all_rows if r.get("primary_pillar") == "fake_service"),
            "fall_exempt": sum(1 for r in all_rows if r.get("primary_pillar") == "fall_exempt"),
        }
        sku_counts = {
            sku: sum(1 for r in all_rows if r.get("device_sku") == sku)
            for sku in VALID_SKUS
        }

        return {
            "role": norm_role,
            "role_label": ROLE_LABELS[norm_role],
            "mission": ROLE_MISSIONS[norm_role],
            "active_sku": norm_sku,
            "active_sku_profile": DEVICE_SKU_PROFILES[norm_sku],
            "kpis": kpis,
            "counts": {
                "total": total,
                "real_device": real_n,
                "simulation": sim_n,
                "deterministic_fail": fail_n,
                "review_required": review_n,
                "deterministic_pass": pass_n,
                "inconclusive": inc_n,
                "fall_exempt": fall_n,
                "reviewed": reviewed_n,
            },
            "pillar_counts": pillar_counts,
            "sku_counts": sku_counts,
            "recent_review_actions": self.db.list_recent_review_actions(10),
        }

    def list_cases(
        self,
        role: str | None,
        *,
        verdict: str | None = None,
        pillar: str | None = None,
        order_type: str | None = None,
        source_type: str | None = None,
        device_sku: str | None = None,
    ) -> list[dict[str, Any]]:
        norm_role = normalize_role(role)
        rows = self.db.list_cases(
            verdict=verdict,
            pillar=pillar,
            order_type=order_type,
            source_type=source_type,
            device_sku=device_sku,
        )
        return [_sanitize_case_summary(r, norm_role) for r in rows]

    def evaluate_and_register_real_dataset(
        self,
        dataset_id: str,
        *,
        role: str | None = None,
        device_id: str = "",
        device_sku: str = "fixed_dual_modal",
        disability_level: str = "severe_bedridden",
        cognitive_exempt: bool = False,
        order_type: str = "monitoring",
        profile_id: str = "demo_quick",
        audit_mode: str = "auto",
        label: str = "",
    ) -> dict[str, Any]:
        """Run deterministic compliance audit on a real device dataset and persist as a real_device work order."""
        ds = self.catalog.get(dataset_id)
        if ds is None:
            self.catalog.scan()
            ds = self.catalog.get(dataset_id)
        if ds is None:
            raise FileNotFoundError(f"Dataset not found: {dataset_id}")

        clean_dev = (device_id or ds.device_id or "ASH01202").strip() or "ASH01202"
        sku = normalize_sku(device_sku)
        dl = disability_level if disability_level in ("severe_bedridden", "moderate", "mild") else "severe_bedridden"
        dl_labels = {
            "severe_bedridden": "重度失能（申报完全卧床）",
            "moderate": "中度失能（部分自主活动）",
            "mild": "轻度失能（室内可自主行走）",
        }
        ot = order_type if order_type in ("monitoring", "assessment", "service") else "monitoring"
        pf = profile_id if profile_id in ("demo_quick", "production_ltc") else "demo_quick"
        am = audit_mode if audit_mode in ("auto", "service_order", "assessment_order") else "auto"
        if sku == "portable_ir_service" and am == "auto":
            am = "service_order"
            ot = "service"

        self.config_store = AnalyticsConfigStore(self.config_store_path)
        cfg = self.config_store.get(dataset_id)
        if sku == "portable_ir_service":
            cfg = cfg.updated({
                "enabled": True,
                "disability_level": dl,
                "perception_backend": "auto",
                "device_profile": "portable_ir_service",
                "fall_enabled": False,
            })
        else:
            if cfg.bed_roi is None:
                dev_cfg = self.config_store.get(f"device:{clean_dev}")
                if dev_cfg.bed_roi is not None:
                    cfg = cfg.updated({"bed_roi": dev_cfg.bed_roi.to_dict(), "mount_mode": dev_cfg.mount_mode})
                else:
                    auto_res = auto_detect_bed_from_dataset(ds, cfg)
                    if auto_res.ok and auto_res.bed_roi is not None:
                        cfg = cfg.updated({"bed_roi": auto_res.bed_roi.to_dict()})
                        self.config_store.set(dataset_id, cfg)
            cfg = cfg.updated({
                "enabled": True,
                "disability_level": dl,
                "perception_backend": "auto",
                "device_profile": "fixed_dual_modal",
                "mount_mode": "side_angled",
            })

        report = evaluate_dataset_compliance(
            ds,
            cfg,
            profile_id=pf,
            audit_mode=am,
            include_keyframes=True,
        )

        fall_total = int((report.get("fall_summary") or {}).get("confirmed_falls_total", 0))
        pillars = report.get("pillars") or {}
        if fall_total > 0 and sku != "portable_ir_service":
            primary_pillar = "fall_exempt"
        elif am == "service_order" or sku == "portable_ir_service" or (pillars.get("fake_service") or {}).get("verdict") == "DETERMINISTIC_FAIL":
            primary_pillar = "fake_service"
        elif am == "assessment_order" or (pillars.get("fake_assessment") or {}).get("verdict") == "DETERMINISTIC_FAIL":
            primary_pillar = "fake_assessment"
        else:
            primary_pillar = "fake_disability"

        if ds.first_hhmmss and ds.last_hhmmss:
            t0 = f"{ds.first_hhmmss[0:2]}:{ds.first_hhmmss[2:4]}:{ds.first_hhmmss[4:6]}"
            t1 = f"{ds.last_hhmmss[0:2]}:{ds.last_hhmmss[2:4]}:{ds.last_hhmmss[4:6]}"
            time_span = f"{ds.date_str or '实测'} {t0} - {t1}"
        else:
            time_span = ds.name

        slug = "".join(ch for ch in ds.name if ch.isalnum())[-10:].upper() or "LIVE"
        sku_short = {"fixed_dual_modal": "FX", "portable_ir_service": "PT", "combined_dual_unit": "CB"}[sku]
        order_code = f"WO-REAL-{clean_dev}-{sku_short}-{slug}"
        ben_id = self.db.upsert_beneficiary(
            case_code=f"LTC-DEV-{clean_dev}",
            masked_name=f"实机参保户({clean_dev})",
            disability_level=dl,
            disability_label=dl_labels[dl],
            device_id=clean_dev,
            region_tag=f"联网真机终端 · {clean_dev}",
            cognitive_exempt=cognitive_exempt,
        )
        sku_name = DEVICE_SKU_PROFILES[sku]["name"]
        tag_text = label.strip() or f"{sku_name} · {clean_dev} ({time_span})"
        self.db.upsert_work_order(
            order_code=order_code,
            beneficiary_id=ben_id,
            order_type=ot,
            scenario_tag=tag_text,
            primary_pillar=primary_pillar,
            title=f"真机 {clean_dev}（{sku_name}）确定性核验 · {time_span}",
            description=f"来源于真实终端 {clean_dev} 在线观测与云端安全存证，按「{sku_name}」设备能力边界完成 5 项门禁与三假规则确定性核验。",
            org_name="中科安樵联网设备监管点",
            org_code="ORG-MED-CENTER",
            staff_code=f"DEV-{clean_dev}",
            assessor_username="",
            workflow_state="pending_med",
            checkin_at="",
            checkin_location=f"联网真机终端 · {clean_dev}",
            checkin_method="联网真机自动存证",
            scheduled_window=time_span,
            dataset_id=dataset_id,
            profile_id=pf,
            audit_mode=am,
            source_type="real_device",
            device_sku=sku,
            reset_profile=True,
        )
        self.db.save_audit_record(order_code, report)
        detail = self.get_case_detail(order_code, role)
        assert detail is not None
        return detail

    def get_case_detail(self, order_code: str, role: str | None) -> dict[str, Any] | None:
        norm_role = normalize_role(role)
        row = self.db.get_case(order_code)
        if row is None:
            return None
        summary = _sanitize_case_summary(row, norm_role)
        report = row.get("report")
        views = (report or {}).get("stakeholder_views") or {}
        sku_profile = DEVICE_SKU_PROFILES.get(summary["device_sku"], DEVICE_SKU_PROFILES["fixed_dual_modal"])
        return {
            **summary,
            "sku_profile": sku_profile,
            "physical_boundaries": PHYSICAL_BOUNDARY_NOTES,
            "report": report,
            "all_stakeholder_views": views,
            "review_actions": row.get("review_actions") or [],
            "available_actions": ROLE_ACTIONS[norm_role],
        }

    def reevaluate_case(
        self,
        order_code: str,
        *,
        role: str | None = None,
        profile_id: str | None = None,
        audit_mode: str | None = None,
        cognitive_exempt: bool | None = None,
    ) -> dict[str, Any]:
        row = self.db.get_case(order_code)
        if row is None:
            raise KeyError(f"Unknown order_code: {order_code}")
        next_profile = profile_id if profile_id in ("demo_quick", "production_ltc") else row["profile_id"]
        next_mode = audit_mode if audit_mode in ("auto", "service_order", "assessment_order") else row["audit_mode"]
        self.db.update_work_order_eval_params(
            order_code,
            profile_id=next_profile,
            audit_mode=next_mode,
            cognitive_exempt=cognitive_exempt,
        )
        self._evaluate_and_store(
            order_code=order_code,
            dataset_id=row["dataset_id"],
            profile_id=next_profile,
            audit_mode=next_mode,
            device_sku=str(row.get("device_sku") or "fixed_dual_modal"),
        )
        detail = self.get_case_detail(order_code, role)
        assert detail is not None
        return detail

    def record_review_action(
        self,
        order_code: str,
        *,
        role: str | None,
        action_code: str,
        note: str = "",
        operator_label: str = "",
    ) -> dict[str, Any]:
        norm_role = normalize_role(role)
        action = self.db.add_review_action(
            order_code,
            role=norm_role,
            action_code=action_code,
            note=note,
            operator_label=operator_label,
        )
        detail = self.get_case_detail(order_code, norm_role)
        assert detail is not None
        return {
            "action": action,
            "case": detail,
        }

    def list_beneficiaries(self) -> list[dict[str, Any]]:
        return self.db.list_beneficiaries()

    def update_beneficiary_profile(
        self,
        case_code: str,
        *,
        disability_level: str | None = None,
        cognitive_exempt: bool | None = None,
    ) -> dict[str, Any] | None:
        dl_labels = {
            "severe_bedridden": "申报重度失能（完全卧床）",
            "moderate": "申报中度失能（部分自主活动）",
            "mild": "申报轻度失能（室内可自主行走）",
        }
        clean_dl = disability_level if disability_level in dl_labels else None
        clean_label = dl_labels[clean_dl] if clean_dl else None
        return self.db.update_beneficiary_profile(
            case_code,
            disability_level=clean_dl,
            disability_label=clean_label,
            cognitive_exempt=cognitive_exempt,
        )

    def reset_demo(self) -> dict[str, Any]:
        self.db.reset_review_state()
        seed_info = self.ensure_seeded(force_recompute=True, reset_profiles=True)
        return {
            "ok": True,
            **seed_info,
        }

    def render_case_report_html(self, order_code: str, role: str = "all") -> str:
        row = self.db.get_case(order_code)
        if row is None or not row.get("report"):
            raise KeyError(f"Report not available for order_code: {order_code}")
        hl_role = role if role in VALID_ROLES else "all"
        raw_html = render_compliance_report_html(row["report"], highlight_role=hl_role)
        cleaned = raw_html.replace('<a href="../../person-only" target="_blank">查看纯人像直出</a>', "")
        cleaned = cleaned.replace("返回主监管台", "返回三假评估平台")

        esc = html.escape
        sku = normalize_sku(row.get("device_sku"))
        sku_profile = DEVICE_SKU_PROFILES[sku]
        adl = build_adl_mobility_benchmark(
            row["report"],
            disability_level=str(row.get("disability_level") or "severe_bedridden"),
            cognitive_exempt=bool(row.get("cognitive_exempt")),
            device_sku=sku,
        )

        actions = row.get("review_actions") or []
        if actions:
            action_items = "".join(
                f"<li><strong>{esc(a['action_label'])}</strong>（{esc(a['role_label'])} · {esc(a['created_at'][:19].replace('T', ' '))}）"
                + (f" — {esc(a['note'])}" if a.get("note") else "")
                + "</li>"
                for a in actions[:6]
            )
            trail_html = f"<ul style='margin:6px 0 0;padding-left:18px'>{action_items}</ul>"
        else:
            trail_html = "<div class='muted' style='margin-top:4px'>暂无人工复核操作记录（当前为确定性引擎自动裁定归档）</div>"

        if adl.get("applicable"):
            adl_html = (
                "<div style='margin-top:10px;padding:10px 12px;background:#ffffff;border:1px solid #cbd5e1;border-radius:6px'>"
                "<div style='font-weight:700;font-size:12.5px;margin-bottom:6px;color:#0f2942'>"
                "国家长护险 ADL 移动能力核心分项对照（满分 30 分）</div>"
                "<div class='meta-grid' style='margin-bottom:6px'>"
                f"<div class='meta-item'><span>床椅转移（15分）</span><strong>{adl['transfer_score']} / 15 · {esc(adl['transfer_label'])}</strong></div>"
                f"<div class='meta-item'><span>平地行走（15分）</span><strong>{adl['walking_score']} / 15 · {esc(adl['walking_label'])}</strong></div>"
                f"<div class='meta-item'><span>客观移动参考定级</span><strong>{esc(adl['reference_grade'])}</strong></div>"
                f"<div class='meta-item'><span>一致性与豁免状态</span><strong>{esc(adl['consistency_label'])}</strong></div>"
                "</div></div>"
            )
        else:
            adl_html = (
                "<div style='margin-top:10px;padding:8px 12px;background:#ffffff;border:1px solid #cbd5e1;border-radius:6px;font-size:12px'>"
                f"<strong>设备形态能力说明：</strong>{esc(str(adl.get('reason') or ''))}</div>"
            )

        boundaries_li = "".join(f"<li>{esc(n)}</li>" for n in PHYSICAL_BOUNDARY_NOTES)
        boundaries_html = (
            "<section class='section' style='margin-top:14px;padding:12px 14px;background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;font-size:12px'>"
            "<strong style='color:#0f2942'>物理边界与合规使用声明（严格遵循硬件原生能力）</strong>"
            f"<ul style='margin:6px 0 0;padding-left:18px;line-height:1.65'>{boundaries_li}</ul>"
            "</section>"
        )

        source_badge = "真机实测存证" if row.get("source_type") == "real_device" else "标准场景演练"
        checkin_info = (
            f"{row['checkin_method']} · {row['checkin_location']} ({str(row['checkin_at'])[:19].replace('T', ' ')})"
            if row.get("checkin_at")
            else (f"{row.get('checkin_method') or '常驻设备自动存证'} · {row.get('checkin_location') or row['region_tag']}")
        )
        strip_html = (
            "<section class='section' style='margin-top:0;margin-bottom:16px;padding:12px 14px;"
            "background:#f8fafc;border:1px solid #cbd5e1;border-radius:8px;'>"
            "<div style='display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:8px;flex-wrap:wrap'>"
            f"<strong style='font-size:13.5px'>工单与设备形态核验档案（{esc(source_badge)}）</strong>"
            f"<span class='pill neutral'>流转状态：{esc(row.get('workflow_state_label') or row['review_status_label'])}</span>"
            "</div>"
            "<div class='meta-grid' style='margin-bottom:6px'>"
            f"<div class='meta-item'><span>工单编号</span><strong class='mono'>{esc(row['order_code'])}</strong></div>"
            f"<div class='meta-item'><span>参保人（已脱敏）</span><strong>{esc(row['case_code'])} · {esc(row['masked_name'])}</strong></div>"
            f"<div class='meta-item'><span>设备形态 / 硬件</span><strong>{esc(sku_profile['short_label'])}</strong></div>"
            f"<div class='meta-item'><span>申报失能 / 失智豁免</span><strong>{esc(row['disability_label'])}{' · 已启失智豁免' if row.get('cognitive_exempt') else ''}</strong></div>"
            f"<div class='meta-item'><span>执行机构 / 评估员</span><strong>{esc(row['org_name'])} · {esc(row['staff_code'])}</strong></div>"
            f"<div class='meta-item'><span>实名签到 / 存证来源</span><strong>{esc(checkin_info)}</strong></div>"
            "</div>"
            f"{adl_html}"
            f"<div style='font-size:12px;margin-top:8px'><strong>跨机构审批与操作留痕：</strong>{trail_html}</div>"
            "</section>"
        )
        anchor = "<section>\n        <div class=\"sec-head\"><h2>三方裁定视图"
        if anchor in cleaned:
            cleaned = cleaned.replace(anchor, strip_html + anchor, 1)
        else:
            cleaned = cleaned.replace("<section>", strip_html + "<section>", 1)

        if "</main>" in cleaned:
            cleaned = cleaned.replace("</main>", boundaries_html + "</main>", 1)
        elif "</body>" in cleaned:
            cleaned = cleaned.replace("</body>", boundaries_html + "</body>", 1)
        return cleaned
