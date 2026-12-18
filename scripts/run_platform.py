"""CLI entrypoint for the standalone Long-Term Care Insurance '三假' evaluation platform."""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

from aiohttp import web

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from sanjia.server import create_app


def main() -> int:
    parser = argparse.ArgumentParser(description="Run sanjia LTC tri-party verification platform")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8768, help="Bind port (default 8768)")
    parser.add_argument("--data-root", default=str(ROOT / "data"), help="Persistent data root")
    parser.add_argument("--device", default="ASH01202", help="Default live device ID")
    parser.add_argument("--no-live", action="store_true", help="Disable background OSS/radar live polling")
    args = parser.parse_args()

    app = create_app(
        Path(args.data_root),
        default_device=args.device,
        enable_live=not args.no_live,
    )
    web.run_app(app, host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
