"""Unit tests verifying deterministic LTC compliance verdicts, SHA-256 parity, and report HTML."""

from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sanjia.demo_service import DemoPlatformService


class TestComplianceParity(unittest.TestCase):
    def test_all_seven_cases_deterministic_verdicts_and_parity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            svc = DemoPlatformService(Path(tmp))
            try:
                svc.ensure_seeded(force_recompute=False)

                c1 = svc.get_case_detail("WO-FA-03", "medical_insurance")
                c2 = svc.get_case_detail("WO-FA-01", "insurer_assessor")
                c3 = svc.get_case_detail("WO-FA-02", "insurer_assessor")
                c4 = svc.get_case_detail("WO-FA-06", "medical_insurance")
                c5 = svc.get_case_detail("WO-FA-04", "insurer_assessor")
                c6 = svc.get_case_detail("WO-FA-07", "medical_insurance")
                c7 = svc.get_case_detail("WO-FA-08", "insurer_assessor")
                c8 = svc.get_case_detail("WO-FA-05", "insurer_assessor")

                assert c1 and c2 and c3 and c4 and c5 and c6 and c7 and c8

                self.assertEqual(c1["overall_verdict"], "DETERMINISTIC_FAIL")
                self.assertEqual(c1["report"]["pillars"]["fake_disability"]["verdict"], "DETERMINISTIC_FAIL")

                self.assertEqual(c2["overall_verdict"], "DETERMINISTIC_FAIL")
                self.assertEqual(c2["report"]["pillars"]["fake_assessment"]["verdict"], "DETERMINISTIC_FAIL")
                self.assertTrue(c2["assessment_checks"]["staged_rebound_detected"])

                self.assertEqual(c3["overall_verdict"], "DETERMINISTIC_FAIL")
                self.assertEqual(c3["report"]["pillars"]["fake_assessment"]["verdict"], "DETERMINISTIC_FAIL")

                self.assertEqual(c4["overall_verdict"], "DETERMINISTIC_PASS")
                self.assertTrue(c4["fall_confirmed"])
                self.assertEqual(
                    c4["report"]["pillars"]["fake_disability"]["objective_adl_reference"]["tier_code"],
                    "HIGH_RISK_FALL_SEVERE",
                )

                self.assertEqual(c5["overall_verdict"], "DETERMINISTIC_PASS")

                self.assertEqual(c6["overall_verdict"], "REVIEW_REQUIRED")
                self.assertEqual(c6["report"]["pillars"]["fake_disability"]["verdict"], "REVIEW_REQUIRED")

                self.assertEqual(c7["overall_verdict"], "INCONCLUSIVE")

                # 100% deterministic SHA-256 fingerprint parity across recomputation
                fp_before = c8["sha256"]
                c8_re = svc.reevaluate_case(
                    "WO-FA-05",
                    role="insurer_assessor",
                    profile_id="demo_quick",
                    audit_mode="assessment_order",
                )
                self.assertEqual(c8_re["sha256"], fp_before)

                # Formal HTML report formatting & absence of broken person-only links
                html_doc = svc.render_case_report_html("WO-FA-01", role="medical_insurance")
                self.assertIn("WO-FA-01", html_doc)
                self.assertIn(c2["certificate_id"], html_doc)
                self.assertIn("SHA-256", html_doc)
                self.assertNotIn("person-only", html_doc)
            finally:
                svc.db.close()

    def test_linux_bundle_preserves_onnx_binaries_bit_for_bit(self) -> None:
        import subprocess
        import tarfile

        res = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "build_linux.py")],
            cwd=str(ROOT),
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        archive = ROOT / "dist" / "sanjia-platform-linux.tar.gz"
        self.assertTrue(archive.is_file())
        with tarfile.open(archive, "r:gz") as tf:
            for model_name in ("thermal_scene_v1.onnx", "thermal_action_v1.onnx"):
                tar_member = f"sanjia-platform/src/sanjia/core/analytics/models/{model_name}"
                tar_bytes = tf.extractfile(tar_member).read()  # type: ignore[union-attr]
                disk_bytes = (ROOT / "src" / "sanjia" / "core" / "analytics" / "models" / model_name).read_bytes()
                self.assertEqual(tar_bytes, disk_bytes, f"ONNX binary {model_name} corrupted in Linux tarball")


if __name__ == "__main__":
    unittest.main()
