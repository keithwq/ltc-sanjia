"""Async HTTP API tests for V5 multi-organization RBAC, anti-collusion redaction, 4-role workflow, and zero debug leaks."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from aiohttp.test_utils import AioHTTPTestCase

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sanjia.server import create_app

FORBIDDEN_DEBUG_KEYS = {"vdd_v", "die_temp_c", "frame_counter", "account", "pixels_dk", "raw_detection_count"}


def _collect_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _collect_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _collect_keys(item)


class TestApiMultiOrgRbac(AioHTTPTestCase):
    async def get_application(self):
        self._tmp_dir = tempfile.TemporaryDirectory()
        return create_app(Path(self._tmp_dir.name), default_device="ASH01202", enable_live=False)

    async def tearDownAsync(self) -> None:
        await super().tearDownAsync()
        if hasattr(self, "_tmp_dir"):
            self._tmp_dir.cleanup()

    async def _login_as(self, username: str, password: str = "sanjia2026") -> dict:
        await self.client.post("/api/auth/logout")
        resp = await self.client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(resp.status, 200, msg=f"Login failed for {username}")
        data = await resp.json()
        self.assertTrue(data["ok"])
        return data["user"]

    async def test_index_relative_paths_no_debug_routes_and_unauth_401(self) -> None:
        resp = await self.client.get("/")
        self.assertEqual(resp.status, 200)
        body = await resp.text()
        self.assertIn("static/app.js?v=20261216v5", body)
        self.assertIn("static/styles.css?v=20261216v5", body)
        self.assertNotIn('"/api/', body)
        self.assertNotIn('"/static/', body)

        # Engineering debug endpoints must NOT be exposed
        for removed in ("/api/oss/catalog", "/api/oss/sync", "/api/recorder/start", "/api/install_check/start", "/api/live/bed/roi"):
            r = await self.client.get(removed)
            self.assertEqual(r.status, 404, msg=f"Engineering debug route still exposed: {removed}")

        # Public auth probe reports unauthenticated + 5 demo accounts
        r_me = await self.client.get("/api/auth/me")
        self.assertEqual(r_me.status, 200)
        me = await r_me.json()
        self.assertFalse(me["authenticated"])
        self.assertEqual(len(me["demo_accounts"]), 5)

        # Protected APIs strictly enforce 401 before login
        for protected in ("/api/overview", "/api/cases", "/api/live/status", "/api/beneficiaries", "/api/compliance/report.html?order_code=WO-FA-01"):
            r_unauth = await self.client.get(protected)
            self.assertEqual(r_unauth.status, 401, msg=f"Expected 401 for unauth {protected}")

    async def test_end_to_end_four_role_workflow_and_anti_collusion_isolation(self) -> None:
        # 1. Dispatcher creates & dispatches a new assessment task to assessor_hx
        await self._login_as("dispatch_hx")
        # Dispatcher cannot audit or export PDF
        self.assertEqual((await self.client.get("/api/compliance/report.html?order_code=WO-FA-01")).status, 403)
        self.assertEqual((await self.client.post("/api/cases/WO-FA-01/review", json={"action_code": "med_approve"})).status, 403)

        r_disp = await self.client.post(
            "/api/tasks/dispatch",
            json={
                "masked_name": "测试参保户**",
                "disability_level": "severe_bedridden",
                "device_id": "ASH01202",
                "device_sku": "fixed_dual_modal",
                "region_tag": "姑苏试点片区 · 测试派单",
                "assessor_username": "assessor_hx",
                "scenario_sample": "staged_rebound",
            },
        )
        self.assertEqual(r_disp.status, 200)
        new_code = (await r_disp.json())["case"]["order_code"]
        self.assertTrue(new_code.startswith("WO-FA-D"))

        # 2. Field assessor logs in — strictly isolated & anti-collusion redacted!
        await self._login_as("assessor_hx")
        # Assessor CANNOT view live penetration, global beneficiaries, PDF reports, or other org's orders
        self.assertEqual((await self.client.get("/api/live/status")).status, 403)
        self.assertEqual((await self.client.get("/api/beneficiaries")).status, 403)
        self.assertEqual((await self.client.get(f"/api/compliance/report.html?order_code=WO-FA-01")).status, 403)
        self.assertEqual((await self.client.get("/api/cases/WO-FA-03")).status, 403)

        # Assessor sees the newly dispatched task and WO-FA-01, both strictly redacted
        r_my = await self.client.get(f"/api/cases/{new_code}")
        self.assertEqual(r_my.status, 200)
        my_case = await r_my.json()
        self.assertEqual(my_case["workflow_state"], "assigned")
        for forbidden in ("overall_verdict", "assessment_checks", "adl_benchmark", "report", "staged_rebound_detected"):
            self.assertNotIn(forbidden, set(_collect_keys(my_case)))

        # Submit before check-in must fail cleanly with 400
        self.assertEqual((await self.client.post(f"/api/cases/{new_code}/submit", json={})).status, 400)

        # Check-in -> in_progress
        r_ck = await self.client.post(
            f"/api/cases/{new_code}/checkin",
            json={"location": "姑苏区测试住址（定位 6m）", "method": "实名定位 + NFC 打卡"},
        )
        self.assertEqual(r_ck.status, 200)
        self.assertEqual((await r_ck.json())["case"]["workflow_state"], "in_progress")

        # Submit -> evaluates silently & moves to pending_qc, returning ONLY 5-gate receipt (zero rebound leak!)
        r_sub = await self.client.post(f"/api/cases/{new_code}/submit", json={"note": "已完成近床查体"})
        self.assertEqual(r_sub.status, 200)
        sub_case = (await r_sub.json())["case"]
        self.assertEqual(sub_case["workflow_state"], "pending_qc")
        self.assertEqual(len(sub_case["capture_gates"]), 5)
        for forbidden in ("overall_verdict", "assessment_checks", "adl_benchmark", "report", "staged_rebound_detected"):
            self.assertNotIn(forbidden, set(_collect_keys(sub_case)))

        # 3. QC Reviewer logs in — sees ORG-ASSESS-HX cases, blocked from ORG-MED-CENTER (WO-FA-03) and med_auditor actions
        await self._login_as("qc_hx")
        self.assertEqual((await self.client.get("/api/cases/WO-FA-03")).status, 403)
        self.assertEqual((await self.client.get("/api/live/status")).status, 403)
        self.assertEqual(
            (await self.client.post(f"/api/cases/{new_code}/review", json={"action_code": "med_reject_audit"})).status,
            403,
        )

        # QC reviewer DOES see the staged rebound that was hidden from the assessor!
        r_qc_det = await self.client.get(f"/api/cases/{new_code}")
        self.assertEqual(r_qc_det.status, 200)
        qc_det = await r_qc_det.json()
        self.assertTrue(qc_det["assessment_checks"]["staged_rebound_detected"])

        # QC flags & forwards to med_auditor (pending_med)
        r_qc_act = await self.client.post(
            f"/api/cases/{new_code}/review",
            json={"action_code": "qc_flag_blind", "note": "检出评估员离场后演戏反差，提请医保终审"},
        )
        self.assertEqual(r_qc_act.status, 200)
        self.assertEqual((await r_qc_act.json())["case"]["workflow_state"], "pending_med")

        # 4. Medical Insurance Final Auditor logs in — sees all orgs, final rules, exports PDF
        await self._login_as("med_audit")
        r_med_all = await self.client.get("/api/cases")
        self.assertEqual(r_med_all.status, 200)
        self.assertGreaterEqual(len((await r_med_all.json())["cases"]), 10)

        r_med_rule = await self.client.post(
            f"/api/cases/{new_code}/review",
            json={"action_code": "med_reject_audit", "note": "确认假评估演戏，驳回并立案"},
        )
        self.assertEqual(r_med_rule.status, 200)
        self.assertEqual((await r_med_rule.json())["case"]["workflow_state"], "rejected")

        r_pdf = await self.client.get("/api/compliance/report.html", params={"order_code": new_code})
        self.assertEqual(r_pdf.status, 200)
        pdf_html = await r_pdf.text()
        self.assertIn(new_code, pdf_html)
        self.assertIn("实名定位 + NFC 打卡", pdf_html)
        self.assertIn("国家长护险 ADL 移动能力核心分项对照", pdf_html)
        self.assertIn("物理边界与合规使用声明", pdf_html)

        # 5. Executive Read-Only logs in — can view board overview & live frame & PDF, CANNOT modify anything (403)
        await self._login_as("exec_leader")
        r_exec_ov = await self.client.get("/api/overview")
        self.assertEqual(r_exec_ov.status, 200)
        ov = await r_exec_ov.json()
        self.assertGreaterEqual(len(ov["org_rankings"]), 2)
        self.assertEqual((await self.client.get("/api/live/status")).status, 200)
        self.assertEqual((await self.client.get("/api/compliance/report.html", params={"order_code": new_code})).status, 200)
        # Strictly read-only: write endpoints must return 403
        self.assertEqual((await self.client.post(f"/api/cases/{new_code}/review", json={"action_code": "med_approve"})).status, 403)
        self.assertEqual((await self.client.post("/api/live/profile", json={"device_sku": "portable_ir_service"})).status, 403)
        self.assertEqual((await self.client.post("/api/demo/reset")).status, 403)

    async def test_med_auditor_live_profile_switching_and_zero_debug_leaks(self) -> None:
        await self._login_as("med_audit")
        r_cap = await self.client.get("/api/capabilities")
        self.assertEqual(r_cap.status, 200)
        cap = await r_cap.json()
        self.assertIn("fixed_dual_modal", cap["device_skus"])
        self.assertIn("portable_ir_service", cap["device_skus"])
        self.assertIn("combined_dual_unit", cap["device_skus"])

        r_st = await self.client.get("/api/live/status")
        self.assertEqual(r_st.status, 200)
        st = await r_st.json()
        leaked = FORBIDDEN_DEBUG_KEYS.intersection(set(_collect_keys(st)))
        self.assertEqual(leaked, set(), msg=f"Debug/PII keys leaked: {leaked}")
        self.assertEqual(st["device_sku"], "fixed_dual_modal")
        self.assertEqual(len(st["gates"]), 5)
        self.assertTrue(st["adl_benchmark"]["applicable"])

        r_port = await self.client.post(
            "/api/live/profile",
            json={"device_sku": "portable_ir_service", "view_mode": "person_only"},
        )
        self.assertEqual(r_port.status, 200)
        pst = await r_port.json()
        self.assertEqual(pst["device_sku"], "portable_ir_service")
        self.assertTrue(pst["radar"]["disabled_by_sku"])
        self.assertEqual(pst["fall_state"], "DISABLED_BY_SKU")
        self.assertEqual(pst["bed_state"], "ZERO_ROI_SEPARATION")
        self.assertFalse(pst["adl_benchmark"]["applicable"])

        r_rad_port = await self.client.get("/api/radar/today")
        self.assertEqual(r_rad_port.status, 200)
        self.assertTrue((await r_rad_port.json())["disabled_by_sku"])

        r_fx = await self.client.post(
            "/api/live/profile",
            json={"device_sku": "fixed_dual_modal", "cognitive_exempt": True, "view_mode": "separation"},
        )
        self.assertEqual(r_fx.status, 200)
        fst = await r_fx.json()
        self.assertTrue(fst["cognitive_exempt"])
        self.assertEqual(fst["adl_benchmark"]["consistency_status"], "COGNITIVE_EXEMPT")

        r_jpg = await self.client.get("/api/live/frame.jpg")
        self.assertEqual(r_jpg.status, 200)
        self.assertTrue((await r_jpg.read()).startswith(b"\xff\xd8"))


if __name__ == "__main__":
    unittest.main()
