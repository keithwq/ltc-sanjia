"""Assemble a deterministic source-only Linux tarball from an explicit runtime whitelist."""

from __future__ import annotations

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tarfile

ROOT = Path(__file__).resolve().parents[1]
NAME = "sanjia-platform"
FILES = [
    "scripts/run_platform.py",
    "scripts/seed_demo_data.py",
    "scripts/sanjia.service",
    "src/sanjia/__init__.py",
    "src/sanjia/auth.py",
    "src/sanjia/db.py",
    "src/sanjia/demo_service.py",
    "src/sanjia/device_runtime.py",
    "src/sanjia/server.py",
    "src/sanjia/core/__init__.py",
    "src/sanjia/core/SYNC_MANIFEST.json",
    *[
        f"src/sanjia/core/{name}.py"
        for name in (
            "protocol",
            "recorder",
            "oss_client",
            "oss_stream",
            "radar_client",
            "analytics/__init__",
            "analytics/bed_calibrator",
            "analytics/behavior",
            "analytics/compliance",
            "analytics/config",
            "analytics/detector",
            "analytics/evaluation",
            "analytics/fusion",
            "analytics/install_check",
            "analytics/ml_action",
            "analytics/ml_detector",
            "analytics/ml_features",
            "analytics/ml_runtime",
            "analytics/person_matte",
            "analytics/pipeline",
            "analytics/simulator",
            "analytics/tracker",
        )
    ],
    *[
        f"src/sanjia/web/{name}"
        for name in (
            "index.html",
            "styles.css",
            "app.js",
        )
    ],
]


def build() -> None:
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    archive = dist / f"{NAME}-linux.tar.gz"
    files = {name: (ROOT / name).read_bytes() for name in FILES}

    # Include optional trained ONNX model artifacts if synced from ts
    models_dir = ROOT / "src" / "sanjia" / "core" / "analytics" / "models"
    if models_dir.is_dir():
        for model_name in ("thermal_scene_v1.onnx", "thermal_action_v1.onnx", "model_manifest.json"):
            mpath = models_dir / model_name
            if mpath.is_file():
                files[f"src/sanjia/core/analytics/models/{model_name}"] = mpath.read_bytes()

    lines = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
    deps = [line.strip() for line in lines if line.strip().startswith(("aiohttp>=", "numpy>=", "pillow>="))]
    if len(deps) != 3:
        raise ValueError("Check requirements.txt runtime dependencies (expected aiohttp, numpy, pillow)")
    files["requirements.txt"] = ("\n".join(deps) + "\n").encode("utf-8")

    with tarfile.open(archive, "w:gz") as bundle:
        for name, data in files.items():
            normalized = data if name.endswith(".onnx") else data.replace(b"\r\n", b"\n")
            entry = tarfile.TarInfo(f"{NAME}/{name}")
            entry.size = len(normalized)
            entry.mtime = 0
            entry.mode = 0o644
            bundle.addfile(entry, BytesIO(normalized))

    checksum = sha256(archive.read_bytes()).hexdigest()
    (dist / (archive.name + ".sha256")).write_text(f"{checksum}  {archive.name}\n", encoding="ascii", newline="\n")
    print(archive, len(files), "files", checksum)


if __name__ == "__main__":
    build()
