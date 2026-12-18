"""CLI helper to materialize synthetic LTC .bin scenarios and compute deterministic SQLite audit records."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sanjia.demo_service import DemoPlatformService


def main() -> int:
    parser = argparse.ArgumentParser(description="Seed sanjia SQLite database and deterministic demo cases")
    parser.add_argument("--data-root", default=str(ROOT / "data"), help="Runtime data directory")
    parser.add_argument("--force", action="store_true", help="Force recompute all deterministic audit records")
    args = parser.parse_args()

    svc = DemoPlatformService(Path(args.data_root))
    res = svc.ensure_seeded(force_recompute=args.force)
    cases = svc.list_cases("medical_insurance")
    print(f"Seeded {res['total_cases']} work orders (computed={res['computed_count']}) into {args.data_root}")
    for c in cases:
        print(
            f"  {c['order_code']} | {c['masked_name']} | {c['primary_pillar']} | "
            f"{c['overall_verdict']} | fall={c['fall_confirmed']} | cert={c['certificate_id']}"
        )
    svc.db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
