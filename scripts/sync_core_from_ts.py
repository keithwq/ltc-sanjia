"""Sync verified pure thermal protocol, OSS/radar clients, and deterministic analytics core from sibling code/ts."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import py_compile
import re
import sys

CORE_TOP_MODULES = (
    "protocol.py",
    "recorder.py",
    "oss_client.py",
    "oss_stream.py",
    "radar_client.py",
)

CORE_ANALYTICS_MODULES = (
    "__init__.py",
    "bed_calibrator.py",
    "behavior.py",
    "compliance.py",
    "config.py",
    "detector.py",
    "evaluation.py",
    "fusion.py",
    "install_check.py",
    "ml_action.py",
    "ml_detector.py",
    "ml_features.py",
    "ml_runtime.py",
    "person_matte.py",
    "pipeline.py",
    "simulator.py",
    "tracker.py",
)

CORE_MODEL_FILES = (
    "thermal_scene_v1.onnx",
    "thermal_action_v1.onnx",
    "model_manifest.json",
)

CORE_INIT_CONTENT = '''"""Clean synced core from sibling code/ts (protocol, OSS/radar clients, deterministic analytics)."""

from .analytics import (
    COMPLIANCE_PROFILES,
    ENGINE_VERSION,
    InstallationSelfCheckManager,
    LiveBedCalibrationSession,
    PersonMatteResult,
    RECOMMENDED_MOUNT_SPEC,
    SCENARIO_META,
    AnalyticsConfig,
    AnalyticsConfigStore,
    BedROI,
    ThermalAnalyticsPipeline,
    analyze_dataset_business,
    auto_detect_bed_from_dataset,
    auto_detect_bed_from_frames,
    encode_person_only_image,
    evaluate_dataset_compliance,
    evaluate_deterministic_compliance,
    generate_scenario_frames,
    list_profiles_public,
    materialize_scenario_dataset,
    render_compliance_report_html,
    render_person_only_array,
)
from .analytics.ml_runtime import get_ml_runtime_status, is_ml_available
from .analytics.simulator import DEFAULT_SCENARIO_BED, SimPerson, encode_spi_frame, render_synthetic_temp_frame
from .oss_client import AliyunOSSClient, AliyunOSSConfig
from .oss_stream import AliyunOSSLiveStreamClient, parse_oss_iso_utc, shift_hhmmss
from .protocol import HEIGHT, SPI_FRAME_BYTES, ThermalFrame, WIDTH, parse_spi_frame
from .radar_client import RadarConfig, RadarVitalsPoller
from .recorder import DatasetCatalog, FrameRecorder, OfflineDataset, format_hhmmss, normalize_hhmmss_input

__all__ = [
    "AliyunOSSClient",
    "AliyunOSSConfig",
    "AliyunOSSLiveStreamClient",
    "AnalyticsConfig",
    "AnalyticsConfigStore",
    "BedROI",
    "COMPLIANCE_PROFILES",
    "DEFAULT_SCENARIO_BED",
    "DatasetCatalog",
    "ENGINE_VERSION",
    "FrameRecorder",
    "HEIGHT",
    "InstallationSelfCheckManager",
    "LiveBedCalibrationSession",
    "OfflineDataset",
    "PersonMatteResult",
    "RECOMMENDED_MOUNT_SPEC",
    "RadarConfig",
    "RadarVitalsPoller",
    "SCENARIO_META",
    "SPI_FRAME_BYTES",
    "SimPerson",
    "ThermalAnalyticsPipeline",
    "ThermalFrame",
    "WIDTH",
    "analyze_dataset_business",
    "auto_detect_bed_from_dataset",
    "auto_detect_bed_from_frames",
    "encode_person_only_image",
    "encode_spi_frame",
    "evaluate_dataset_compliance",
    "evaluate_deterministic_compliance",
    "format_hhmmss",
    "generate_scenario_frames",
    "get_ml_runtime_status",
    "is_ml_available",
    "list_profiles_public",
    "materialize_scenario_dataset",
    "normalize_hhmmss_input",
    "parse_oss_iso_utc",
    "parse_spi_frame",
    "render_compliance_report_html",
    "render_person_only_array",
    "render_synthetic_temp_frame",
    "shift_hhmmss",
]
'''


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sync_core(ts_root: Path, sanjia_root: Path) -> dict[str, str]:
    ts_src = ts_root / "src" / "thermal_kit"
    if not ts_src.is_dir():
        raise FileNotFoundError(f"Upstream ts thermal_kit directory not found: {ts_src}")

    core_dir = sanjia_root / "src" / "sanjia" / "core"
    analytics_dir = core_dir / "analytics"
    core_dir.mkdir(parents=True, exist_ok=True)
    analytics_dir.mkdir(parents=True, exist_ok=True)

    manifest_files: dict[str, str] = {}
    compiled_paths: list[Path] = []
    bad_import_re = re.compile(r"\bthermal_kit\b")

    copy_pairs: list[tuple[Path, Path, str]] = []
    for name in CORE_TOP_MODULES:
        copy_pairs.append((ts_src / name, core_dir / name, name))
    for name in CORE_ANALYTICS_MODULES:
        copy_pairs.append((ts_src / "analytics" / name, analytics_dir / name, f"analytics/{name}"))

    for src_path, dst_path, rel_key in copy_pairs:
        if not src_path.is_file():
            raise FileNotFoundError(f"Missing upstream core file: {src_path}")
        raw_text = src_path.read_text(encoding="utf-8")
        if bad_import_re.search(raw_text):
            raise RuntimeError(f"Upstream core module references 'thermal_kit': {src_path}")
        raw_bytes = raw_text.replace("\r\n", "\n").encode("utf-8")
        dst_path.write_bytes(raw_bytes)
        manifest_files[rel_key] = _sha256_bytes(raw_bytes)
        compiled_paths.append(dst_path)

    core_init_path = core_dir / "__init__.py"
    core_init_bytes = CORE_INIT_CONTENT.replace("\r\n", "\n").encode("utf-8")
    core_init_path.write_bytes(core_init_bytes)
    compiled_paths.append(core_init_path)

    # Optionally sync ONNX model artifacts if already trained in ts
    ts_models_dir = ts_src / "analytics" / "models"
    dst_models_dir = analytics_dir / "models"
    if ts_models_dir.is_dir():
        for model_name in CORE_MODEL_FILES:
            src_model = ts_models_dir / model_name
            if src_model.is_file():
                dst_models_dir.mkdir(parents=True, exist_ok=True)
                raw_bytes = src_model.read_bytes()
                (dst_models_dir / model_name).write_bytes(raw_bytes)
                manifest_files[f"analytics/models/{model_name}"] = _sha256_bytes(raw_bytes)

    for path in compiled_paths:
        py_compile.compile(str(path), doraise=True)

    try:
        ts_root_label = "../" + ts_root.relative_to(sanjia_root.parent).as_posix()
    except ValueError:
        ts_root_label = str(ts_root)

    manifest = {
        "synced_at_utc": datetime.now(timezone.utc).isoformat(),
        "ts_root": ts_root_label,
        "file_count": len(manifest_files),
        "files": manifest_files,
    }
    manifest_path = core_dir / "SYNC_MANIFEST.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest_files


def main() -> int:
    sanjia_root = Path(__file__).resolve().parents[1]
    default_ts_root = Path(__file__).resolve().parents[2] / "ts"
    parser = argparse.ArgumentParser(description="Sync pure thermal/analytics core from sibling code/ts")
    parser.add_argument("--ts-root", default=str(default_ts_root), help="Path to upstream ts repository")
    args = parser.parse_args()

    ts_root = Path(args.ts_root).resolve()
    files = sync_core(ts_root, sanjia_root)
    print(f"Synced {len(files)} core files from {ts_root} -> {sanjia_root / 'src' / 'sanjia' / 'core'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
