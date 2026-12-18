"""SQLite persistence layer for beneficiaries, work orders, deterministic audits, and review actions."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from .auth import (
    DEFAULT_DEMO_PASSWORD,
    DEFAULT_USERS,
    ROLE_SPECS,
    ROLE_WORKFLOW_ACTIONS,
    WORKFLOW_STATE_LABELS,
    decorate_user_profile,
    generate_session_token,
    hash_password,
    verify_password,
)

_MOBILE_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")

ROLE_LABELS: dict[str, str] = {
    "medical_insurance": "医保长护险中心",
    "insurer_assessor": "商保与评估机构",
    "service_provider": "第三方护理服务机构",
}

ROLE_ACTIONS: dict[str, list[dict[str, str]]] = {
    "medical_insurance": [
        {
            "action_code": "approve_settlement",
            "label": "核准基金结算",
            "review_status": "approved",
            "style": "pass",
        },
        {
            "action_code": "reject_and_audit",
            "label": "确认拒付并立案",
            "review_status": "rejected",
            "style": "fail",
        },
        {
            "action_code": "return_recollect",
            "label": "退回补采/复查",
            "review_status": "recollect",
            "style": "warn",
        },
    ],
    "insurer_assessor": [
        {
            "action_code": "verify_compliant",
            "label": "确认评估合规免责",
            "review_status": "approved",
            "style": "pass",
        },
        {
            "action_code": "request_reassessment",
            "label": "发起第三方复评",
            "review_status": "reassess",
            "style": "fail",
        },
        {
            "action_code": "flag_underwriting",
            "label": "标记核保复核",
            "review_status": "reassess",
            "style": "warn",
        },
    ],
    "service_provider": [
        {
            "action_code": "issue_certificate",
            "label": "签发防拒付凭证",
            "review_status": "approved",
            "style": "pass",
        },
        {
            "action_code": "internal_rectify",
            "label": "提交内部整改拦截",
            "review_status": "rectified",
            "style": "fail",
        },
        {
            "action_code": "attach_explanation",
            "label": "补充服务项目说明",
            "review_status": "rectified",
            "style": "warn",
        },
    ],
}

DEVICE_SKU_LABELS: dict[str, str] = {
    "fixed_dual_modal": "固定标准款（红外+K6雷达）",
    "portable_ir_service": "便捷款（纯红外·零标定）",
    "combined_dual_unit": "双机组合（固定+便捷协同）",
}

REVIEW_STATUS_LABELS: dict[str, str] = {
    "pending": "待处理",
    "approved": "已核准/已签发",
    "rejected": "已确认拒付",
    "recollect": "已退回补采",
    "reassess": "已发起复评",
    "rectified": "已内部整改",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _reject_pii(value: str, field_name: str = "field") -> str:
    text = str(value or "").strip()
    if _MOBILE_PHONE_RE.search(text):
        raise ValueError(f"PII violation: mobile phone pattern rejected in {field_name}")
    return text


class SanjiaDB:
    """Thread-safe SQLite store for LTC tri-party verification work orders and audit records."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=15.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS beneficiaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_code TEXT NOT NULL UNIQUE,
                masked_name TEXT NOT NULL,
                disability_level TEXT NOT NULL,
                disability_label TEXT NOT NULL,
                device_id TEXT NOT NULL,
                region_tag TEXT NOT NULL,
                cognitive_exempt INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS work_orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_code TEXT NOT NULL UNIQUE,
                beneficiary_id INTEGER NOT NULL REFERENCES beneficiaries(id) ON DELETE CASCADE,
                order_type TEXT NOT NULL,
                scenario_tag TEXT NOT NULL,
                primary_pillar TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL,
                org_name TEXT NOT NULL,
                staff_code TEXT NOT NULL,
                scheduled_window TEXT NOT NULL,
                dataset_id TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                audit_mode TEXT NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'simulation',
                device_sku TEXT NOT NULL DEFAULT 'fixed_dual_modal',
                review_status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL UNIQUE REFERENCES work_orders(id) ON DELETE CASCADE,
                engine_version TEXT NOT NULL,
                profile_id TEXT NOT NULL,
                audit_mode TEXT NOT NULL,
                overall_verdict TEXT NOT NULL,
                overall_verdict_label TEXT NOT NULL,
                certificate_id TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                fall_confirmed INTEGER NOT NULL DEFAULT 0,
                summary_json TEXT NOT NULL,
                evaluated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS review_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL REFERENCES work_orders(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                action_code TEXT NOT NULL,
                action_label TEXT NOT NULL,
                note TEXT NOT NULL,
                operator_label TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL,
                role TEXT NOT NULL,
                org_code TEXT NOT NULL,
                org_name TEXT NOT NULL,
                org_type TEXT NOT NULL,
                staff_code TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS user_sessions (
                token TEXT PRIMARY KEY,
                username TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
                created_at TEXT NOT NULL,
                expires_at TEXT NOT NULL
            );
            """
        )
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(work_orders)").fetchall()
        }
        migrations = (
            ("source_type", "TEXT NOT NULL DEFAULT 'simulation'"),
            ("device_sku", "TEXT NOT NULL DEFAULT 'fixed_dual_modal'"),
            ("org_code", "TEXT NOT NULL DEFAULT 'ORG-ASSESS-HX'"),
            ("assessor_username", "TEXT NOT NULL DEFAULT ''"),
            ("workflow_state", "TEXT NOT NULL DEFAULT 'pending_med'"),
            ("checkin_at", "TEXT NOT NULL DEFAULT ''"),
            ("checkin_location", "TEXT NOT NULL DEFAULT ''"),
            ("checkin_method", "TEXT NOT NULL DEFAULT ''"),
        )
        for col_name, col_def in migrations:
            if col_name not in cols:
                self._conn.execute(f"ALTER TABLE work_orders ADD COLUMN {col_name} {col_def}")
        ben_cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(beneficiaries)").fetchall()
        }
        if "cognitive_exempt" not in ben_cols:
            self._conn.execute(
                "ALTER TABLE beneficiaries ADD COLUMN cognitive_exempt INTEGER NOT NULL DEFAULT 0"
            )
        self._conn.commit()
        self.ensure_default_users()

    def ensure_default_users(self) -> None:
        now = _utc_now_iso()
        with self._lock:
            for u in DEFAULT_USERS:
                existing = self._conn.execute(
                    "SELECT id FROM users WHERE username = ?",
                    (u["username"],),
                ).fetchone()
                if existing is None:
                    self._conn.execute(
                        """
                        INSERT INTO users (
                            username, password_hash, display_name, role,
                            org_code, org_name, org_type, staff_code, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            u["username"],
                            hash_password(DEFAULT_DEMO_PASSWORD),
                            u["display_name"],
                            u["role"],
                            u["org_code"],
                            u["org_name"],
                            u["org_type"],
                            u["staff_code"],
                            now,
                        ),
                    )
                else:
                    self._conn.execute(
                        """
                        UPDATE users
                        SET display_name = ?, role = ?, org_code = ?, org_name = ?, org_type = ?, staff_code = ?
                        WHERE username = ?
                        """,
                        (
                            u["display_name"],
                            u["role"],
                            u["org_code"],
                            u["org_name"],
                            u["org_type"],
                            u["staff_code"],
                            u["username"],
                        ),
                    )
            self._conn.commit()

    def authenticate_user(self, username: str, password: str) -> dict[str, Any] | None:
        uname = str(username or "").strip()
        if not uname or not password:
            return None
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE username = ?", (uname,)).fetchone()
        if row is None:
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None
        return decorate_user_profile(dict(row))

    def create_session(self, username: str, *, ttl_hours: int = 24) -> str:
        token = generate_session_token()
        now_dt = datetime.now(timezone.utc)
        exp_dt = now_dt + timedelta(hours=ttl_hours)
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_sessions (token, username, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, username, now_dt.isoformat(), exp_dt.isoformat()),
            )
            self._conn.commit()
        return token

    def get_session_user(self, token: str | None) -> dict[str, Any] | None:
        tok = str(token or "").strip()
        if not tok:
            return None
        now_iso = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                """
                SELECT u.*
                FROM user_sessions s
                JOIN users u ON u.username = s.username
                WHERE s.token = ? AND s.expires_at > ?
                """,
                (tok, now_iso),
            ).fetchone()
        if row is None:
            return None
        return decorate_user_profile(dict(row))

    def delete_session(self, token: str | None) -> None:
        tok = str(token or "").strip()
        if not tok:
            return
        with self._lock:
            self._conn.execute("DELETE FROM user_sessions WHERE token = ?", (tok,))
            self._conn.commit()

    def list_assessors(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT username, display_name, org_code, org_name, staff_code FROM users WHERE role = 'assessor' ORDER BY username"
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_beneficiary(
        self,
        *,
        case_code: str,
        masked_name: str,
        disability_level: str,
        disability_label: str,
        device_id: str,
        region_tag: str,
        cognitive_exempt: bool = False,
    ) -> int:
        cc = _reject_pii(case_code, "case_code")
        mn = _reject_pii(masked_name, "masked_name")
        dl = _reject_pii(disability_level, "disability_level")
        dlb = _reject_pii(disability_label, "disability_label")
        dev = _reject_pii(device_id, "device_id")
        reg = _reject_pii(region_tag, "region_tag")
        cog_flag = 1 if cognitive_exempt else 0
        now = _utc_now_iso()

        with self._lock:
            self._conn.execute(
                """
                INSERT INTO beneficiaries (
                    case_code, masked_name, disability_level, disability_label,
                    device_id, region_tag, cognitive_exempt, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(case_code) DO UPDATE SET
                    masked_name = excluded.masked_name,
                    disability_level = excluded.disability_level,
                    disability_label = excluded.disability_label,
                    device_id = excluded.device_id,
                    region_tag = excluded.region_tag,
                    cognitive_exempt = excluded.cognitive_exempt
                """,
                (cc, mn, dl, dlb, dev, reg, cog_flag, now),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM beneficiaries WHERE case_code = ?",
                (cc,),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def upsert_work_order(
        self,
        *,
        order_code: str,
        beneficiary_id: int,
        order_type: str,
        scenario_tag: str,
        primary_pillar: str,
        title: str,
        description: str,
        org_name: str,
        staff_code: str,
        scheduled_window: str,
        dataset_id: str,
        profile_id: str,
        audit_mode: str,
        source_type: str = "simulation",
        device_sku: str = "fixed_dual_modal",
        org_code: str = "ORG-ASSESS-HX",
        assessor_username: str = "assessor_hx",
        workflow_state: str = "pending_med",
        checkin_at: str = "",
        checkin_location: str = "",
        checkin_method: str = "",
        reset_profile: bool = False,
    ) -> int:
        oc = _reject_pii(order_code, "order_code")
        ot = _reject_pii(order_type, "order_type")
        st = _reject_pii(scenario_tag, "scenario_tag")
        pp = _reject_pii(primary_pillar, "primary_pillar")
        ti = _reject_pii(title, "title")
        desc = _reject_pii(description, "description")
        org = _reject_pii(org_name, "org_name")
        sc = _reject_pii(staff_code, "staff_code")
        sw = _reject_pii(scheduled_window, "scheduled_window")
        ds = _reject_pii(dataset_id, "dataset_id")
        pf = _reject_pii(profile_id, "profile_id")
        am = _reject_pii(audit_mode, "audit_mode")
        src_type = source_type if source_type in ("real_device", "simulation") else "simulation"
        sku = device_sku if device_sku in DEVICE_SKU_LABELS else "fixed_dual_modal"
        ocode = _reject_pii(org_code, "org_code") or "ORG-ASSESS-HX"
        auser = _reject_pii(assessor_username, "assessor_username")
        wf_state = workflow_state if workflow_state in WORKFLOW_STATE_LABELS else "pending_med"
        ck_at = _reject_pii(checkin_at, "checkin_at")
        ck_loc = _reject_pii(checkin_location, "checkin_location")
        ck_mth = _reject_pii(checkin_method, "checkin_method")
        now = _utc_now_iso()

        with self._lock:
            if reset_profile:
                self._conn.execute(
                    """
                    INSERT INTO work_orders (
                        order_code, beneficiary_id, order_type, scenario_tag, primary_pillar,
                        title, description, org_name, staff_code, scheduled_window,
                        dataset_id, profile_id, audit_mode, source_type, device_sku,
                        org_code, assessor_username, workflow_state,
                        checkin_at, checkin_location, checkin_method, review_status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(order_code) DO UPDATE SET
                        beneficiary_id = excluded.beneficiary_id,
                        order_type = excluded.order_type,
                        scenario_tag = excluded.scenario_tag,
                        primary_pillar = excluded.primary_pillar,
                        title = excluded.title,
                        description = excluded.description,
                        org_name = excluded.org_name,
                        staff_code = excluded.staff_code,
                        scheduled_window = excluded.scheduled_window,
                        dataset_id = excluded.dataset_id,
                        profile_id = excluded.profile_id,
                        audit_mode = excluded.audit_mode,
                        source_type = excluded.source_type,
                        device_sku = excluded.device_sku,
                        org_code = excluded.org_code,
                        assessor_username = excluded.assessor_username,
                        workflow_state = excluded.workflow_state,
                        checkin_at = excluded.checkin_at,
                        checkin_location = excluded.checkin_location,
                        checkin_method = excluded.checkin_method
                    """,
                    (oc, int(beneficiary_id), ot, st, pp, ti, desc, org, sc, sw, ds, pf, am, src_type, sku, ocode, auser, wf_state, ck_at, ck_loc, ck_mth, now),
                )
            else:
                self._conn.execute(
                    """
                    INSERT INTO work_orders (
                        order_code, beneficiary_id, order_type, scenario_tag, primary_pillar,
                        title, description, org_name, staff_code, scheduled_window,
                        dataset_id, profile_id, audit_mode, source_type, device_sku,
                        org_code, assessor_username, workflow_state,
                        checkin_at, checkin_location, checkin_method, review_status, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(order_code) DO UPDATE SET
                        beneficiary_id = excluded.beneficiary_id,
                        order_type = excluded.order_type,
                        scenario_tag = excluded.scenario_tag,
                        primary_pillar = excluded.primary_pillar,
                        title = excluded.title,
                        description = excluded.description,
                        org_name = excluded.org_name,
                        staff_code = excluded.staff_code,
                        scheduled_window = excluded.scheduled_window,
                        dataset_id = excluded.dataset_id,
                        source_type = excluded.source_type,
                        device_sku = excluded.device_sku,
                        org_code = excluded.org_code,
                        assessor_username = excluded.assessor_username
                    """,
                    (oc, int(beneficiary_id), ot, st, pp, ti, desc, org, sc, sw, ds, pf, am, src_type, sku, ocode, auser, wf_state, ck_at, ck_loc, ck_mth, now),
                )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM work_orders WHERE order_code = ?",
                (oc,),
            ).fetchone()
            assert row is not None
            return int(row["id"])

    def update_work_order_eval_params(
        self,
        order_code: str,
        *,
        profile_id: str,
        audit_mode: str,
        cognitive_exempt: bool | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE work_orders SET profile_id = ?, audit_mode = ? WHERE order_code = ?",
                (_reject_pii(profile_id, "profile_id"), _reject_pii(audit_mode, "audit_mode"), order_code),
            )
            if cognitive_exempt is not None:
                self._conn.execute(
                    """
                    UPDATE beneficiaries
                    SET cognitive_exempt = ?
                    WHERE id = (SELECT beneficiary_id FROM work_orders WHERE order_code = ?)
                    """,
                    (1 if cognitive_exempt else 0, order_code),
                )
            self._conn.commit()

    def save_audit_record(self, order_code: str, report: dict[str, Any]) -> None:
        with self._lock:
            order_row = self._conn.execute(
                "SELECT id FROM work_orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            if order_row is None:
                raise KeyError(f"Unknown order_code: {order_code}")
            order_id = int(order_row["id"])
            fall_summary = report.get("fall_summary") or {}
            fall_confirmed = 1 if int(fall_summary.get("confirmed_falls_total", 0)) > 0 else 0
            profile_dict = report.get("profile") or {}
            profile_id = str(profile_dict.get("profile_id") or "demo_quick")
            summary_json = json.dumps(report, ensure_ascii=False, separators=(",", ":"))
            evaluated_at = str(report.get("generated_at_iso") or _utc_now_iso())

            self._conn.execute(
                """
                INSERT INTO audit_records (
                    order_id, engine_version, profile_id, audit_mode,
                    overall_verdict, overall_verdict_label, certificate_id,
                    sha256, fall_confirmed, summary_json, evaluated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(order_id) DO UPDATE SET
                    engine_version = excluded.engine_version,
                    profile_id = excluded.profile_id,
                    audit_mode = excluded.audit_mode,
                    overall_verdict = excluded.overall_verdict,
                    overall_verdict_label = excluded.overall_verdict_label,
                    certificate_id = excluded.certificate_id,
                    sha256 = excluded.sha256,
                    fall_confirmed = excluded.fall_confirmed,
                    summary_json = excluded.summary_json,
                    evaluated_at = excluded.evaluated_at
                """,
                (
                    order_id,
                    str(report.get("engine_version") or ""),
                    profile_id,
                    str(report.get("audit_mode") or "auto"),
                    str(report.get("overall_verdict") or "INCONCLUSIVE"),
                    str(report.get("overall_verdict_label") or ""),
                    str(report.get("certificate_id") or ""),
                    str(report.get("audit_fingerprint_sha256") or ""),
                    fall_confirmed,
                    summary_json,
                    evaluated_at,
                ),
            )
            self._conn.commit()

    def list_cases(
        self,
        *,
        verdict: str | None = None,
        pillar: str | None = None,
        order_type: str | None = None,
        source_type: str | None = None,
        device_sku: str | None = None,
        org_code: str | None = None,
        assessor_username: str | None = None,
        workflow_state: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if verdict and verdict != "ALL":
            clauses.append("a.overall_verdict = ?")
            params.append(verdict)
        if pillar and pillar != "ALL":
            clauses.append("w.primary_pillar = ?")
            params.append(pillar)
        if order_type and order_type != "ALL":
            clauses.append("w.order_type = ?")
            params.append(order_type)
        if source_type and source_type != "ALL":
            clauses.append("w.source_type = ?")
            params.append(source_type)
        if device_sku and device_sku != "ALL":
            clauses.append("w.device_sku = ?")
            params.append(device_sku)
        if org_code and org_code != "ALL":
            clauses.append("w.org_code = ?")
            params.append(org_code)
        if assessor_username:
            clauses.append("w.assessor_username = ?")
            params.append(assessor_username)
        if workflow_state and workflow_state != "ALL":
            clauses.append("w.workflow_state = ?")
            params.append(workflow_state)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT
                w.id AS order_id,
                w.order_code,
                w.order_type,
                w.scenario_tag,
                w.primary_pillar,
                w.title,
                w.description,
                w.org_name,
                w.org_code,
                w.staff_code,
                w.assessor_username,
                w.scheduled_window,
                w.dataset_id,
                w.profile_id,
                w.audit_mode,
                w.source_type,
                w.device_sku,
                w.workflow_state,
                w.checkin_at,
                w.checkin_location,
                w.checkin_method,
                w.review_status,
                w.created_at,
                b.case_code,
                b.masked_name,
                b.disability_level,
                b.disability_label,
                b.device_id,
                b.region_tag,
                b.cognitive_exempt,
                a.engine_version,
                a.overall_verdict,
                a.overall_verdict_label,
                a.certificate_id,
                a.sha256,
                a.fall_confirmed,
                a.summary_json,
                a.evaluated_at,
                (SELECT COUNT(*) FROM review_actions ra WHERE ra.order_id = w.id) AS review_actions_count
            FROM work_orders w
            JOIN beneficiaries b ON b.id = w.beneficiary_id
            LEFT JOIN audit_records a ON a.order_id = w.id
            {where_sql}
            ORDER BY CASE WHEN w.source_type = 'real_device' THEN 0 ELSE 1 END, w.created_at DESC, w.order_code ASC
        """
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            raw_json = item.pop("summary_json", None)
            item["report"] = json.loads(raw_json) if raw_json else None
            item["fall_confirmed"] = bool(item.get("fall_confirmed"))
            item["cognitive_exempt"] = bool(item.get("cognitive_exempt"))
            item["device_sku"] = str(item.get("device_sku") or "fixed_dual_modal")
            item["device_sku_label"] = DEVICE_SKU_LABELS.get(item["device_sku"], item["device_sku"])
            wf = str(item.get("workflow_state") or "pending_med")
            item["workflow_state"] = wf
            item["workflow_state_label"] = WORKFLOW_STATE_LABELS.get(wf, wf)
            item["review_status_label"] = REVIEW_STATUS_LABELS.get(
                str(item.get("review_status") or "pending"), "待处理"
            )
            out.append(item)
        return out

    def get_case(self, order_code: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT
                    w.id AS order_id,
                    w.order_code,
                    w.order_type,
                    w.scenario_tag,
                    w.primary_pillar,
                    w.title,
                    w.description,
                    w.org_name,
                    w.org_code,
                    w.staff_code,
                    w.assessor_username,
                    w.scheduled_window,
                    w.dataset_id,
                    w.profile_id,
                    w.audit_mode,
                    w.source_type,
                    w.device_sku,
                    w.workflow_state,
                    w.checkin_at,
                    w.checkin_location,
                    w.checkin_method,
                    w.review_status,
                    w.created_at,
                    b.case_code,
                    b.masked_name,
                    b.disability_level,
                    b.disability_label,
                    b.device_id,
                    b.region_tag,
                    b.cognitive_exempt,
                    a.engine_version,
                    a.overall_verdict,
                    a.overall_verdict_label,
                    a.certificate_id,
                    a.sha256,
                    a.fall_confirmed,
                    a.summary_json,
                    a.evaluated_at
                FROM work_orders w
                JOIN beneficiaries b ON b.id = w.beneficiary_id
                LEFT JOIN audit_records a ON a.order_id = w.id
                WHERE w.order_code = ?
                """,
                (order_code,),
            ).fetchone()
            if row is None:
                return None
            actions_rows = self._conn.execute(
                """
                SELECT id, role, action_code, action_label, note, operator_label, created_at
                FROM review_actions
                WHERE order_id = ?
                ORDER BY id DESC
                """,
                (int(row["order_id"]),),
            ).fetchall()

        item = dict(row)
        raw_json = item.pop("summary_json", None)
        item["report"] = json.loads(raw_json) if raw_json else None
        item["fall_confirmed"] = bool(item.get("fall_confirmed"))
        item["cognitive_exempt"] = bool(item.get("cognitive_exempt"))
        item["device_sku"] = str(item.get("device_sku") or "fixed_dual_modal")
        item["device_sku_label"] = DEVICE_SKU_LABELS.get(item["device_sku"], item["device_sku"])
        wf = str(item.get("workflow_state") or "pending_med")
        item["workflow_state"] = wf
        item["workflow_state_label"] = WORKFLOW_STATE_LABELS.get(wf, wf)
        item["review_status_label"] = REVIEW_STATUS_LABELS.get(
            str(item.get("review_status") or "pending"), "待处理"
        )
        actions = []
        for ar in actions_rows:
            d = dict(ar)
            spec = ROLE_SPECS.get(d["role"])
            d["role_label"] = spec["role_label"] if spec else ROLE_LABELS.get(d["role"], d["role"])
            actions.append(d)
        item["review_actions"] = actions
        item["review_actions_count"] = len(actions)
        return item

    def update_workflow_checkin(
        self,
        order_code: str,
        *,
        assessor_username: str,
        location: str,
        method: str = "实名定位 + NFC 打卡",
        operator_label: str = "",
    ) -> dict[str, Any]:
        loc = _reject_pii(location, "location") or "参保人登记住址（定位核验通过）"
        mth = _reject_pii(method, "method") or "实名定位 + NFC 打卡"
        op_label = _reject_pii(operator_label, "operator_label") or assessor_username
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute(
                "SELECT id, assessor_username, workflow_state FROM work_orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Unknown order_code: {order_code}")
            if row["assessor_username"] and row["assessor_username"] != assessor_username:
                raise PermissionError("只能对本人名下的评估任务执行实名签到")
            self._conn.execute(
                """
                UPDATE work_orders
                SET workflow_state = 'in_progress',
                    checkin_at = ?,
                    checkin_location = ?,
                    checkin_method = ?
                WHERE id = ?
                """,
                (now, loc, mth, int(row["id"])),
            )
            self._conn.execute(
                """
                INSERT INTO review_actions (order_id, role, action_code, action_label, note, operator_label, created_at)
                VALUES (?, 'assessor', 'assessor_checkin', '现场评估员实名定位签到', ?, ?, ?)
                """,
                (int(row["id"]), f"{mth} · {loc}", op_label, now),
            )
            self._conn.commit()
        res = self.get_case(order_code)
        assert res is not None
        return res

    def add_dispatch_log(self, order_code: str, *, role: str, operator_label: str, note: str) -> None:
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT id FROM work_orders WHERE order_code = ?", (order_code,)).fetchone()
            if row is None:
                return
            self._conn.execute(
                """
                INSERT INTO review_actions (order_id, role, action_code, action_label, note, operator_label, created_at)
                VALUES (?, ?, 'task_dispatched', '新建评估任务并派单', ?, ?, ?)
                """,
                (
                    int(row["id"]),
                    role,
                    _reject_pii(note, "note"),
                    _reject_pii(operator_label, "operator_label"),
                    now,
                ),
            )
            self._conn.commit()

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM users WHERE username = ?", (str(username or "").strip(),)).fetchone()
        if row is None:
            return None
        return decorate_user_profile(dict(row))

    def mark_assessor_submitted(self, order_code: str, *, operator_label: str, note: str = "") -> dict[str, Any]:
        clean_note = _reject_pii(note, "note") or "评估员已完成现场采集与 5 项门禁自检，提交质控初审"
        now = _utc_now_iso()
        with self._lock:
            row = self._conn.execute("SELECT id FROM work_orders WHERE order_code = ?", (order_code,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown order_code: {order_code}")
            self._conn.execute(
                "UPDATE work_orders SET workflow_state = 'pending_qc', review_status = 'pending' WHERE id = ?",
                (int(row["id"]),),
            )
            self._conn.execute(
                """
                INSERT INTO review_actions (order_id, role, action_code, action_label, note, operator_label, created_at)
                VALUES (?, 'assessor', 'assessor_submit', '现场采集完成 · 提交质控初审', ?, ?, ?)
                """,
                (int(row["id"]), clean_note, _reject_pii(operator_label, "operator_label"), now),
            )
            self._conn.commit()
        res = self.get_case(order_code)
        assert res is not None
        return res

    def apply_workflow_action(
        self,
        order_code: str,
        *,
        user: dict[str, Any],
        action_code: str,
        note: str = "",
    ) -> dict[str, Any]:
        user_role = str(user.get("role") or "")
        allowed = {a["action_code"]: a for a in ROLE_WORKFLOW_ACTIONS.get(user_role, [])}
        if action_code not in allowed:
            raise PermissionError(f"当前岗位（{user.get('role_label', user_role)}）无权执行操作 {action_code}")
        meta = allowed[action_code]
        clean_note = _reject_pii(note, "note")
        op_label = _reject_pii(f"{user.get('display_name', '')} · {user.get('org_name', '')}", "operator_label")
        now = _utc_now_iso()

        with self._lock:
            row = self._conn.execute("SELECT id FROM work_orders WHERE order_code = ?", (order_code,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown order_code: {order_code}")
            order_id = int(row["id"])
            cur = self._conn.execute(
                """
                INSERT INTO review_actions (order_id, role, action_code, action_label, note, operator_label, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (order_id, user_role, action_code, meta["label"], clean_note, op_label, now),
            )
            self._conn.execute(
                "UPDATE work_orders SET workflow_state = ?, review_status = ? WHERE id = ?",
                (meta["next_workflow_state"], meta["review_status"], order_id),
            )
            self._conn.commit()
            action_id = int(cur.lastrowid)

        return {
            "id": action_id,
            "order_code": order_code,
            "role": user_role,
            "role_label": str(user.get("role_label") or user_role),
            "action_code": action_code,
            "action_label": meta["label"],
            "next_workflow_state": meta["next_workflow_state"],
            "review_status": meta["review_status"],
            "note": clean_note,
            "operator_label": op_label,
            "created_at": now,
        }

    def add_review_action(
        self,
        order_code: str,
        *,
        role: str,
        action_code: str,
        note: str = "",
        operator_label: str = "",
    ) -> dict[str, Any]:
        if role not in ROLE_ACTIONS:
            raise ValueError(f"Unsupported role: {role}")
        allowed = {a["action_code"]: a for a in ROLE_ACTIONS[role]}
        if action_code not in allowed:
            raise ValueError(f"Action {action_code!r} is not allowed for role {role!r}")
        action_meta = allowed[action_code]
        clean_note = _reject_pii(note, "note")
        clean_op = _reject_pii(operator_label, "operator_label") or f"{ROLE_LABELS[role]}演示席位"
        now = _utc_now_iso()

        with self._lock:
            order_row = self._conn.execute(
                "SELECT id FROM work_orders WHERE order_code = ?",
                (order_code,),
            ).fetchone()
            if order_row is None:
                raise KeyError(f"Unknown order_code: {order_code}")
            order_id = int(order_row["id"])
            cur = self._conn.execute(
                """
                INSERT INTO review_actions (
                    order_id, role, action_code, action_label, note, operator_label, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    role,
                    action_code,
                    action_meta["label"],
                    clean_note,
                    clean_op,
                    now,
                ),
            )
            self._conn.execute(
                "UPDATE work_orders SET review_status = ? WHERE id = ?",
                (action_meta["review_status"], order_id),
            )
            self._conn.commit()
            action_id = int(cur.lastrowid)

        return {
            "id": action_id,
            "order_code": order_code,
            "role": role,
            "role_label": ROLE_LABELS[role],
            "action_code": action_code,
            "action_label": action_meta["label"],
            "review_status": action_meta["review_status"],
            "note": clean_note,
            "operator_label": clean_op,
            "created_at": now,
        }

    def list_recent_review_actions(self, limit: int = 12) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    ra.id,
                    w.order_code,
                    b.masked_name,
                    ra.role,
                    ra.action_code,
                    ra.action_label,
                    ra.note,
                    ra.operator_label,
                    ra.created_at
                FROM review_actions ra
                JOIN work_orders w ON w.id = ra.order_id
                JOIN beneficiaries b ON b.id = w.beneficiary_id
                ORDER BY ra.id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            spec = ROLE_SPECS.get(d["role"])
            d["role_label"] = spec["role_label"] if spec else ROLE_LABELS.get(d["role"], d["role"])
            out.append(d)
        return out

    def reset_review_state(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM review_actions")
            self._conn.execute("UPDATE work_orders SET review_status = 'pending'")
            self._conn.commit()

    def list_beneficiaries(self) -> list[dict[str, Any]]:
        """List all masked assessment subjects with their bound device SKU and latest order status."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    b.id,
                    b.case_code,
                    b.masked_name,
                    b.disability_level,
                    b.disability_label,
                    b.device_id,
                    b.region_tag,
                    b.cognitive_exempt,
                    b.created_at,
                    (SELECT COUNT(*) FROM work_orders w WHERE w.beneficiary_id = b.id) AS orders_count,
                    (SELECT w.source_type FROM work_orders w WHERE w.beneficiary_id = b.id ORDER BY CASE WHEN w.source_type = 'real_device' THEN 0 ELSE 1 END, w.id DESC LIMIT 1) AS latest_source_type,
                    (SELECT w.device_sku FROM work_orders w WHERE w.beneficiary_id = b.id ORDER BY w.id DESC LIMIT 1) AS latest_device_sku,
                    (SELECT w.order_code FROM work_orders w WHERE w.beneficiary_id = b.id ORDER BY w.id DESC LIMIT 1) AS latest_order_code,
                    (SELECT a.overall_verdict FROM work_orders w LEFT JOIN audit_records a ON a.order_id = w.id WHERE w.beneficiary_id = b.id ORDER BY w.id DESC LIMIT 1) AS latest_verdict,
                    (SELECT a.overall_verdict_label FROM work_orders w LEFT JOIN audit_records a ON a.order_id = w.id WHERE w.beneficiary_id = b.id ORDER BY w.id DESC LIMIT 1) AS latest_verdict_label
                FROM beneficiaries b
                WHERE EXISTS (SELECT 1 FROM work_orders w WHERE w.beneficiary_id = b.id)
                ORDER BY CASE WHEN latest_source_type = 'real_device' THEN 0 ELSE 1 END, b.case_code ASC
                """
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            d["cognitive_exempt"] = bool(d.get("cognitive_exempt"))
            sku = str(d.get("latest_device_sku") or "fixed_dual_modal")
            d["device_sku"] = sku
            d["device_sku_label"] = DEVICE_SKU_LABELS.get(sku, sku)
            d["source_type"] = str(d.get("latest_source_type") or "simulation")
            out.append(d)
        return out

    def update_beneficiary_profile(
        self,
        case_code: str,
        *,
        disability_level: str | None = None,
        disability_label: str | None = None,
        cognitive_exempt: bool | None = None,
    ) -> dict[str, Any] | None:
        cc = _reject_pii(case_code, "case_code")
        with self._lock:
            row = self._conn.execute("SELECT * FROM beneficiaries WHERE case_code = ?", (cc,)).fetchone()
            if row is None:
                return None
            next_dl = _reject_pii(disability_level, "disability_level") if disability_level else row["disability_level"]
            next_dlb = _reject_pii(disability_label, "disability_label") if disability_label else row["disability_label"]
            next_cog = (1 if cognitive_exempt else 0) if cognitive_exempt is not None else int(row["cognitive_exempt"])
            self._conn.execute(
                """
                UPDATE beneficiaries
                SET disability_level = ?, disability_label = ?, cognitive_exempt = ?
                WHERE case_code = ?
                """,
                (next_dl, next_dlb, next_cog, cc),
            )
            self._conn.commit()
        for item in self.list_beneficiaries():
            if item["case_code"] == cc:
                return item
        return None
