"""Multi-organization RBAC definitions, password hashing, and permission checks for Sanjia."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
from typing import Any

SESSION_COOKIE_NAME = "sanjia_session"
DEFAULT_DEMO_PASSWORD = os.environ.get("SANJIA_DEMO_PASSWORD", "sanjia2026").strip() or "sanjia2026"

ENABLED_MODULES_DEFAULT: tuple[str, ...] = ("assessment",)

ROLE_SPECS: dict[str, dict[str, Any]] = {
    "dispatcher": {
        "role": "dispatcher",
        "role_label": "评估派单调度员",
        "stakeholder_view": "insurer_assessor",
        "default_view": "dispatch",
        "allowed_views": ["dispatch", "subjects"],
        "can_dispatch": True,
        "can_checkin_submit": False,
        "can_qc_review": False,
        "can_med_audit": False,
        "can_live_penetrate": False,
        "can_edit_beneficiary": True,
        "can_view_rebound_and_audit": False,
        "can_view_board": False,
        "can_export_pdf": False,
        "boundary_note": "负责建评估任务、派单给具体评估员、配置固定/便捷设备与登记失智豁免；无权审单或查看稽核结论。",
    },
    "assessor": {
        "role": "assessor",
        "role_label": "现场评估员",
        "stakeholder_view": "insurer_assessor",
        "default_view": "my_tasks",
        "allowed_views": ["my_tasks"],
        "can_dispatch": False,
        "can_checkin_submit": True,
        "can_qc_review": False,
        "can_med_audit": False,
        "can_live_penetrate": False,
        "can_edit_beneficiary": False,
        "can_view_rebound_and_audit": False,
        "can_view_board": False,
        "can_export_pdf": False,
        "boundary_note": "仅见本人名下评估任务；支持实名定位签到、设备采集与 5 项门禁绿灯回执；严禁查看走后演戏监测与稽核阈值。",
    },
    "qc_reviewer": {
        "role": "qc_reviewer",
        "role_label": "商保/机构质控初审员",
        "stakeholder_view": "insurer_assessor",
        "default_view": "home",
        "allowed_views": ["home", "orders"],
        "can_dispatch": False,
        "can_checkin_submit": False,
        "can_qc_review": True,
        "can_med_audit": False,
        "can_live_penetrate": False,
        "can_edit_beneficiary": False,
        "can_view_rebound_and_audit": True,
        "can_view_board": False,
        "can_export_pdf": True,
        "boundary_note": "负责评估上报医保前的一审质控：核查秒评/未查体/走后演戏预警，签发评估免责佐证上报或退回重评。",
    },
    "med_auditor": {
        "role": "med_auditor",
        "role_label": "医保基金稽核终审员",
        "stakeholder_view": "medical_insurance",
        "default_view": "home",
        "allowed_views": ["home", "orders", "live", "subjects"],
        "can_dispatch": True,
        "can_checkin_submit": False,
        "can_qc_review": False,
        "can_med_audit": True,
        "can_live_penetrate": True,
        "can_edit_beneficiary": True,
        "can_view_rebound_and_audit": True,
        "can_view_board": True,
        "can_export_pdf": True,
        "boundary_note": "拥有跨机构终审裁定、真机穿透督导、双盲复评发起与正式入卷 PDF 签发权；不可篡改原始确定性指纹。",
    },
    "executive": {
        "role": "executive",
        "role_label": "医保/经办管理层（只读）",
        "stakeholder_view": "medical_insurance",
        "default_view": "board",
        "allowed_views": ["board"],
        "can_dispatch": False,
        "can_checkin_submit": False,
        "can_qc_review": False,
        "can_med_audit": False,
        "can_live_penetrate": False,
        "can_edit_beneficiary": False,
        "can_view_rebound_and_audit": True,
        "can_view_board": True,
        "can_export_pdf": True,
        "boundary_note": "全局只读监管视角：登录后直达 16:9 监管汇报大屏，查看跨机构拦截态势与真机实况，无任何审批修改权限。",
    },
}

DEFAULT_USERS: list[dict[str, str]] = [
    {
        "username": "med_audit",
        "display_name": "周稽核（终审岗）",
        "role": "med_auditor",
        "org_code": "ORG-MED-CENTER",
        "org_name": "市医保长护险基金管理中心",
        "org_type": "medical_insurance",
        "staff_code": "MED-AUDIT-01",
    },
    {
        "username": "qc_hx",
        "display_name": "林质控（一审质控）",
        "role": "qc_reviewer",
        "org_code": "ORG-ASSESS-HX",
        "org_name": "商保经办与华信评估质控部",
        "org_type": "insurer_qc",
        "staff_code": "QC-SZ-01",
    },
    {
        "username": "dispatch_hx",
        "display_name": "张调度（评估派单）",
        "role": "dispatcher",
        "org_code": "ORG-ASSESS-HX",
        "org_name": "华信长护第三方失能评估中心",
        "org_type": "assessment_org",
        "staff_code": "DISP-01",
    },
    {
        "username": "assessor_hx",
        "display_name": "陈评估员（上门执行）",
        "role": "assessor",
        "org_code": "ORG-ASSESS-HX",
        "org_name": "华信长护第三方失能评估中心",
        "org_type": "assessment_org",
        "staff_code": "ASSESS-108",
    },
    {
        "username": "exec_leader",
        "display_name": "王主任（监管领导）",
        "role": "executive",
        "org_code": "ORG-MED-CENTER",
        "org_name": "市医保长护险基金管理中心",
        "org_type": "medical_insurance",
        "staff_code": "EXEC-01",
    },
]

WORKFLOW_STATE_LABELS: dict[str, str] = {
    "assigned": "待评估员上门",
    "in_progress": "已签到 · 采集中",
    "pending_qc": "待质控初审",
    "pending_med": "待医保终审",
    "approved": "已核准 · 签发免责",
    "rejected": "已驳回 · 假评估立案",
    "blind_reassess": "已发起异地双盲复评",
    "returned": "已退回重新上门",
}

ROLE_WORKFLOW_ACTIONS: dict[str, list[dict[str, str]]] = {
    "qc_reviewer": [
        {
            "action_code": "qc_approve_submit",
            "label": "初审通过 · 报医保终审",
            "next_workflow_state": "pending_med",
            "review_status": "approved",
            "style": "pass",
        },
        {
            "action_code": "qc_flag_blind",
            "label": "标记异常 · 提请医保盲评",
            "next_workflow_state": "pending_med",
            "review_status": "reassess",
            "style": "warn",
        },
        {
            "action_code": "qc_return_reassess",
            "label": "退回评估员重新上门",
            "next_workflow_state": "returned",
            "review_status": "recollect",
            "style": "fail",
        },
    ],
    "med_auditor": [
        {
            "action_code": "med_approve",
            "label": "终审核准失能待遇",
            "next_workflow_state": "approved",
            "review_status": "approved",
            "style": "pass",
        },
        {
            "action_code": "med_reject_audit",
            "label": "确认假评估 · 驳回立案",
            "next_workflow_state": "rejected",
            "review_status": "rejected",
            "style": "fail",
        },
        {
            "action_code": "med_blind_reassess",
            "label": "发起异地双盲复评",
            "next_workflow_state": "blind_reassess",
            "review_status": "reassess",
            "style": "warn",
        },
        {
            "action_code": "med_return_recollect",
            "label": "退回补采重新评估",
            "next_workflow_state": "returned",
            "review_status": "recollect",
            "style": "warn",
        },
    ],
}


def get_enabled_modules() -> list[str]:
    raw = os.environ.get("SANJIA_ENABLED_MODULES", "").strip()
    if not raw:
        return list(ENABLED_MODULES_DEFAULT)
    parts = [p.strip().lower() for p in raw.split(",") if p.strip()]
    valid = [p for p in parts if p in ("assessment", "disability", "service")]
    return valid or list(ENABLED_MODULES_DEFAULT)


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    salt = bytes.fromhex(salt_hex) if salt_hex else os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return f"pbkdf2_sha256${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    parts = str(stored_hash or "").split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        salt = bytes.fromhex(parts[1])
        expected = bytes.fromhex(parts[2])
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
    return hmac.compare_digest(actual, expected)


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def decorate_user_profile(user_row: dict[str, Any]) -> dict[str, Any]:
    role = str(user_row.get("role") or "assessor")
    spec = ROLE_SPECS.get(role, ROLE_SPECS["assessor"])
    return {
        "username": str(user_row["username"]),
        "display_name": str(user_row["display_name"]),
        "role": role,
        "role_label": spec["role_label"],
        "org_code": str(user_row["org_code"]),
        "org_name": str(user_row["org_name"]),
        "org_type": str(user_row["org_type"]),
        "staff_code": str(user_row["staff_code"]),
        "stakeholder_view": spec["stakeholder_view"],
        "default_view": spec["default_view"],
        "allowed_views": list(spec["allowed_views"]),
        "boundary_note": spec["boundary_note"],
        "permissions": {
            "can_dispatch": bool(spec["can_dispatch"]),
            "can_checkin_submit": bool(spec["can_checkin_submit"]),
            "can_qc_review": bool(spec["can_qc_review"]),
            "can_med_audit": bool(spec["can_med_audit"]),
            "can_live_penetrate": bool(spec["can_live_penetrate"]),
            "can_edit_beneficiary": bool(spec["can_edit_beneficiary"]),
            "can_view_rebound_and_audit": bool(spec["can_view_rebound_and_audit"]),
            "can_view_board": bool(spec["can_view_board"]),
            "can_export_pdf": bool(spec["can_export_pdf"]),
        },
        "enabled_modules": get_enabled_modules(),
    }


def list_demo_accounts_public() -> list[dict[str, Any]]:
    """Return safe public metadata of pre-seeded demo accounts (never exposes password hashes)."""
    out: list[dict[str, Any]] = []
    for u in DEFAULT_USERS:
        spec = ROLE_SPECS[u["role"]]
        out.append(
            {
                "username": u["username"],
                "display_name": u["display_name"],
                "role": u["role"],
                "role_label": spec["role_label"],
                "org_code": u["org_code"],
                "org_name": u["org_name"],
                "org_type": u["org_type"],
                "boundary_note": spec["boundary_note"],
            }
        )
    return out
