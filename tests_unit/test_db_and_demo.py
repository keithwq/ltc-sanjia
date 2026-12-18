"""Unit tests for SQLite persistence, dual-SKU drill seeding, ADL mobility benchmark, and PII protection."""

from __future__ import annotations

import json
from pathlib import Path
import re
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sanjia.demo_service import DemoPlatformService

PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            yield from _walk_keys(item)


class TestDbAndDemo(unittest.TestCase):
    def test_seed_dual_sku_pii_guard_review_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = DemoPlatformService(Path(tmp))
            try:
                res = svc.ensure_seeded(force_recompute=False)
                self.assertEqual(res["drill_cases"], 9)
                self.assertEqual(res["real_device_cases"], 0)

                cases = svc.list_cases("medical_insurance")
                self.assertEqual(len(cases), 9)

                skus = {c["device_sku"] for c in cases}
                self.assertEqual(skus, {"fixed_dual_modal", "portable_ir_service", "combined_dual_unit"})

                # Confirm zero 11-digit phone PII or 'account' field anywhere in seeded responses
                for c in cases:
                    dumped = json.dumps(c, ensure_ascii=False)
                    self.assertIsNone(PHONE_RE.search(dumped), msg=f"Phone PII matched in {c['order_code']}")
                    self.assertNotIn("account", set(_walk_keys(c)))
                    self.assertIn("adl_benchmark", c)

                # Portable SKU does not produce fake-disability ADL rating
                port_case = svc.get_case_detail("WO-FA-04", "insurer_assessor")
                assert port_case is not None
                self.assertFalse(port_case["adl_benchmark"]["applicable"])
                self.assertIn("assessment_checks", port_case)

                # Fixed SKU produces National LTC 30-pt ADL mobility benchmark + cognitive exemption toggle
                fd_case = svc.get_case_detail("WO-FA-03", "insurer_assessor")
                assert fd_case is not None
                self.assertTrue(fd_case["adl_benchmark"]["applicable"])
                self.assertEqual(fd_case["adl_benchmark"]["consistency_status"], "CONTRADICTION")

                fd_exempt = svc.reevaluate_case("WO-FA-03", role="insurer_assessor", cognitive_exempt=True)
                self.assertTrue(fd_exempt["cognitive_exempt"])
                self.assertEqual(fd_exempt["adl_benchmark"]["consistency_status"], "COGNITIVE_EXEMPT")

                # PII guard rejects 11-digit mobile numbers on writes
                with self.assertRaises(ValueError):
                    svc.db.upsert_beneficiary(
                        case_code="LTC-BAD-001",
                        masked_name="13800138000",
                        disability_level="severe_bedridden",
                        disability_label="重度失能",
                        device_id="ASH01201",
                        region_tag="测试区",
                    )
                with self.assertRaises(ValueError):
                    svc.record_review_action(
                        "WO-FA-01",
                        role="medical_insurance",
                        action_code="reject_and_audit",
                        note="联系 13912345678",
                    )

                # Valid review action persists and updates review_status
                out = svc.record_review_action(
                    "WO-FA-01",
                    role="medical_insurance",
                    action_code="reject_and_audit",
                    note="演戏反差铁证确凿，转稽核立案",
                )
                self.assertEqual(out["action"]["action_code"], "reject_and_audit")
                self.assertEqual(out["case"]["review_status"], "rejected")
                self.assertEqual(len(out["case"]["review_actions"]), 1)

                ov_after = svc.get_overview("medical_insurance")
                self.assertEqual(ov_after["counts"]["reviewed"], 1)

                # Reset clears review actions and restores 'pending'
                svc.reset_demo()
                detail_reset = svc.get_case_detail("WO-FA-01", "medical_insurance")
                assert detail_reset is not None
                self.assertEqual(detail_reset["review_status"], "pending")
                self.assertEqual(detail_reset["review_actions"], [])
                self.assertFalse(detail_reset["cognitive_exempt"])

                # Verify assessor anti-collusion redaction at service level
                assessor_user = svc.db.authenticate_user("assessor_hx", "sanjia2026")
                assert assessor_user is not None
                redacted = svc.get_case_detail_for_user("WO-FA-01", assessor_user)
                assert redacted is not None
                self.assertNotIn("overall_verdict", redacted)
                self.assertNotIn("assessment_checks", redacted)
                self.assertNotIn("adl_benchmark", redacted)
                self.assertNotIn("report", redacted)
                self.assertIn("capture_gates", redacted)
                self.assertIn("redaction_notice", redacted)
            finally:
                svc.db.close()


if __name__ == "__main__":
    unittest.main()
