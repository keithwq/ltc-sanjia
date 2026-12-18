"""Real-device hardware runtime for MI1602 (Aliyun OSS) + K6 millimeter-wave radar.

Provides de-engineered, privacy-first real device operations ported cleanly from D:/dev/ts:
  - DeviceRegistry & sanitized multi-device OSS/Radar health probe
  - Live Aliyun OSS stream + K6 radar vitals + DualModalFusionEngine
  - Privacy-safe rendering ('focus' dim-context or 'person_only' strict silhouette) + dashed bed overlay
  - 30s Dual-Modal Installation Self-Check (C1~C4) & 15s Live Auto-Bed Calibration + normalized BedROI setter
  - Lossless .bin FrameRecorder & Aliyun OSS cloud catalog / 24h periods / segment sync
  - Offline real dataset timeline, privacy-safe frame playback, and auto-bed detection
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import re
import socket
import struct
import time
from typing import Any

import aiohttp
from aiohttp import web
from PIL import Image, ImageDraw

from .core import (
    AliyunOSSClient,
    AliyunOSSConfig,
    AliyunOSSLiveStreamClient,
    AnalyticsConfig,
    AnalyticsConfigStore,
    BedROI,
    DEFAULT_SCENARIO_BED,
    FrameRecorder,
    HEIGHT,
    InstallationSelfCheckManager,
    LiveBedCalibrationSession,
    PersonMatteResult,
    RECOMMENDED_MOUNT_SPEC,
    RadarConfig,
    RadarVitalsPoller,
    SCENARIO_META,
    ThermalAnalyticsPipeline,
    ThermalFrame,
    WIDTH,
    auto_detect_bed_from_dataset,
    encode_person_only_image,
    evaluate_deterministic_compliance,
    format_hhmmss,
    get_ml_runtime_status,
    normalize_hhmmss_input,
    parse_oss_iso_utc,
    render_compliance_report_html,
    render_person_only_array,
    shift_hhmmss,
)
from .demo_service import (
    DEVICE_SKU_PROFILES,
    DemoPlatformService,
    VALID_ROLES,
    build_adl_mobility_benchmark,
    normalize_sku,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DEVICES = ("ASH01201", "ASH01202", "ASH01203")
_SAFE_DEV_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
_DEVICE_ID_RE = re.compile(r"(?:^|[^A-Za-z0-9])(ASH[0-9A-Za-z]{3,})(?:$|[^A-Za-z0-9])")

REPLAY_SCENARIO_ORDER = (
    "sim_ltc_real_service",
    "sim_ltc_fake_disability",
    "sim_ltc_fake_assessment_staged",
    "sim_ltc_fake_service_ghost",
    "sim_ltc_fall_emergency",
)


class DeviceRegistry:
    """Persists registered real hardware device IDs in <data_root>/devices.json."""

    def __init__(self, data_root: Path, defaults: tuple[str, ...] = DEFAULT_DEVICES) -> None:
        self.path = Path(data_root) / "devices.json"
        self._devices: list[str] = []
        self._load(defaults)

    def _load(self, defaults: tuple[str, ...]) -> None:
        loaded: list[str] = []
        if self.path.is_file():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, list):
                    loaded = [str(x).strip() for x in raw if _SAFE_DEV_RE.match(str(x).strip())]
            except Exception:
                loaded = []
        for dev in loaded + list(defaults):
            if dev and dev not in self._devices:
                self._devices.append(dev)
        self._save()

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._devices, ensure_ascii=False, indent=2), encoding="utf-8")

    def list(self) -> list[str]:
        return list(self._devices)

    def add(self, device_id: str) -> list[str]:
        clean = str(device_id or "").strip().upper()
        if not _SAFE_DEV_RE.match(clean):
            raise ValueError("设备号格式无效，仅允许 3~32 位字母/数字/下划线/短横线")
        if clean not in self._devices:
            self._devices.append(clean)
            self._save()
        return self.list()

    def sync_from_datasets(self, datasets: list[dict[str, Any]]) -> list[str]:
        changed = False
        for ds in datasets:
            m = _DEVICE_ID_RE.search(str(ds.get("name", "")))
            if m:
                dev = m.group(1)
                if dev not in self._devices:
                    self._devices.append(dev)
                    changed = True
        if changed:
            self._save()
        return self.list()


def _draw_dashed_line(
    draw: ImageDraw.ImageDraw,
    p0: tuple[float, float],
    p1: tuple[float, float],
    *,
    fill: tuple[int, int, int],
    width: int = 2,
    dash: int = 10,
    gap: int = 6,
) -> None:
    dx = p1[0] - p0[0]
    dy = p1[1] - p0[1]
    dist = (dx * dx + dy * dy) ** 0.5
    if dist < 1.0:
        return
    ux, uy = dx / dist, dy / dist
    pos = 0.0
    while pos < dist:
        end = min(dist, pos + dash)
        draw.line(
            [(p0[0] + ux * pos, p0[1] + uy * pos), (p0[0] + ux * end, p0[1] + uy * end)],
            fill=fill,
            width=width,
        )
        pos += dash + gap


def _draw_bed_overlay(draw: ImageDraw.ImageDraw, bed_roi: BedROI | None, scale: int) -> None:
    if bed_roi is None:
        return
    norm = bed_roi.normalized()
    pts = norm.quad_points() if hasattr(norm, "quad_points") else [
        (norm.x0, norm.y0),
        (norm.x1, norm.y0),
        (norm.x1, norm.y1),
        (norm.x0, norm.y1),
    ]
    scaled = [(float(x) * scale, float(y) * scale) for x, y in pts]
    for i in range(len(scaled)):
        _draw_dashed_line(
            draw,
            scaled[i],
            scaled[(i + 1) % len(scaled)],
            fill=(56, 189, 248),
            width=2,
        )
    draw.text((scaled[0][0] + 6, max(4.0, scaled[0][1] + 4)), "BED ZONE", fill=(125, 211, 252))


def render_standby_jpeg(subtitle: str = "MI1602 SILHOUETTE x K6 RADAR") -> bytes:
    """Render an ASCII-safe dark slate standby canvas JPEG."""
    w, h = 640, 480
    img = Image.new("RGB", (w, h), (11, 18, 32))
    draw = ImageDraw.Draw(img)

    for gx in range(40, w, 40):
        draw.line([(gx, 0), (gx, h)], fill=(20, 32, 52), width=1)
    for gy in range(40, h, 40):
        draw.line([(0, gy), (w, gy)], fill=(20, 32, 52), width=1)

    cx, cy = w // 2, h // 2 - 20
    draw.ellipse([(cx - 72, cy - 72), (cx + 72, cy + 72)], outline=(24, 160, 108), width=2)
    draw.ellipse([(cx - 18, cy - 42), (cx + 18, cy - 6)], outline=(52, 211, 153), width=2)
    draw.arc([(cx - 38, cy + 4), (cx + 38, cy + 72)], start=180, end=360, fill=(52, 211, 153), width=2)

    draw.text((cx - 126, cy + 92), "PRIVACY-SAFE PERSON-ONLY MONITOR", fill=(148, 163, 184))
    draw.text((cx - 102, cy + 112), subtitle, fill=(100, 116, 139))

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


_STANDBY_JPEG = render_standby_jpeg()


def render_privacy_frame_jpeg(
    matte: PersonMatteResult | None,
    bed_roi: BedROI | None,
    *,
    view_mode: str = "separation",
    colormap: str = "green_hot",
    scale: int = 4,
    quality: int = 84,
    show_bed: bool = True,
    separation_bbox: list[int] | None = None,
) -> bytes:
    """Render a privacy-safe silhouette JPEG ('separation' person/bed split or 'person_only' strict mask)."""
    if matte is None:
        return _STANDBY_JPEG

    cmap = colormap if colormap in ("green_hot", "inferno", "arctic", "ironbow", "white_hot") else "green_hot"
    # Never expose raw thermal background — strict black mask for person_only, clean privacy slate for separation
    bg_mode = "dim" if view_mode == "focus" else "black"
    arr = render_person_only_array(matte, colormap=cmap, bg_mode=bg_mode)
    img = Image.fromarray(arr, mode="RGB")
    s = max(1, min(6, int(scale)))
    if s > 1:
        img = img.resize((WIDTH * s, HEIGHT * s), resample=Image.Resampling.BILINEAR)

    w, h = img.size
    if view_mode in ("separation", "person_only"):
        # Blend subtle privacy-safe dark slate grid behind black areas so empty scenes never look like a broken black box
        overlay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        od = ImageDraw.Draw(overlay)
        for gx in range(64, w, 64):
            od.line([(gx, 0), (gx, h)], fill=(30, 48, 72, 70), width=1)
        for gy in range(64, h, 64):
            od.line([(0, gy), (w, gy)], fill=(30, 48, 72, 70), width=1)
        if view_mode == "separation" and show_bed:
            if bed_roi is not None:
                norm = bed_roi.normalized()
                pts = norm.quad_points() if hasattr(norm, "quad_points") else [
                    (norm.x0, norm.y0),
                    (norm.x1, norm.y0),
                    (norm.x1, norm.y1),
                    (norm.x0, norm.y1),
                ]
                scaled = [(float(x) * s, float(y) * s) for x, y in pts]
                od.polygon(scaled, fill=(14, 165, 233, 38), outline=(56, 189, 248, 175))
            elif separation_bbox and len(separation_bbox) == 4:
                x0, y0, x1, y1 = [int(v) * s for v in separation_bbox]
                od.rectangle([(x0, y0), (x1, y1)], fill=(14, 165, 233, 34), outline=(56, 189, 248, 165), width=2)
        img = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")

    draw = ImageDraw.Draw(img)
    if not matte.has_person:
        draw.rectangle([(12, 12), (w - 13, h - 13)], outline=(30, 58, 95), width=1)
        draw.text((22, 20), "PRIVACY SHIELD ACTIVE - NO PERSON DETECTED", fill=(148, 163, 184))

    if show_bed and bed_roi is not None:
        _draw_bed_overlay(draw, bed_roi, s)

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(45, min(95, int(quality))), optimize=False)
    return buf.getvalue()


class _ViewerSlot:
    """Per-browser latest-frame mailbox preventing slow TCP links from buffering stale frames."""

    def __init__(self, ws: web.WebSocketResponse) -> None:
        self.ws = ws
        self._latest: bytes | None = None
        self._event = asyncio.Event()
        self._closed = False
        self._tune_socket()
        self._task = asyncio.create_task(self._sender_loop())

    def _get_transport(self):
        writer = getattr(self.ws, "_writer", None)
        return getattr(writer, "transport", None) if writer is not None else None

    def _tune_socket(self) -> None:
        transport = self._get_transport()
        if transport is None:
            return
        try:
            transport.set_write_buffer_limits(high=65536, low=16384)
        except Exception:
            pass
        try:
            sock = transport.get_extra_info("socket")
            if sock is not None:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
        except Exception:
            pass

    def offer(self, packet: bytes) -> None:
        if self._closed or self.ws.closed:
            return
        self._latest = packet
        self._event.set()

    async def _sender_loop(self) -> None:
        try:
            while not self._closed and not self.ws.closed:
                await self._event.wait()
                self._event.clear()
                pkt = self._latest
                self._latest = None
                if pkt is None or self._closed or self.ws.closed:
                    continue
                if getattr(self.ws, "_closing", False):
                    self._closed = True
                    break
                transport = self._get_transport()
                if transport is not None and transport.get_write_buffer_size() > 32768:
                    await asyncio.sleep(0.03)
                    if self._latest is not None:
                        pkt = self._latest
                        self._latest = None
                await asyncio.wait_for(self.ws.send_bytes(pkt), timeout=4.0)
        except asyncio.CancelledError:
            pass
        except (
            ConnectionResetError,
            aiohttp.ClientConnectionResetError,
            BrokenPipeError,
            asyncio.TimeoutError,
            Exception,
        ):
            self._closed = True
            if not self.ws.closed:
                try:
                    await asyncio.wait_for(self.ws.close(), timeout=1.0)
                except Exception:
                    pass

    def close(self) -> None:
        self._closed = True
        self._event.set()
        if not self._task.done():
            self._task.cancel()


def _sanitize_radar(raw_radar: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_radar, dict):
        return {
            "available": False,
            "fresh": False,
            "hr": None,
            "br": None,
            "is_bed": None,
            "body_movement": None,
            "vital_abnormal_label": "",
            "created_at": None,
            "today": {
                "in_bed_pct": 0.0,
                "off_bed_episodes": 0,
                "movement_events": 0,
                "hr_avg": None,
                "br_avg": None,
                "total_samples": 0,
            },
        }
    td = raw_radar.get("today") if isinstance(raw_radar.get("today"), dict) else {}
    return {
        "available": bool(raw_radar.get("available")),
        "fresh": bool(raw_radar.get("fresh")),
        "hr": raw_radar.get("hr"),
        "br": raw_radar.get("br"),
        "is_bed": raw_radar.get("is_bed"),
        "body_movement": raw_radar.get("body_movement"),
        "vital_abnormal_label": str(raw_radar.get("vital_abnormal_label") or ""),
        "created_at": raw_radar.get("created_at"),
        "today": {
            "in_bed_pct": td.get("in_bed_pct", 0.0),
            "off_bed_episodes": td.get("off_bed_episodes", 0),
            "movement_events": td.get("movement_events", 0),
            "hr_avg": td.get("hr_avg"),
            "br_avg": td.get("br_avg"),
            "total_samples": td.get("total_samples", 0),
        },
    }


def _sanitize_fusion(raw_fusion: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_fusion, dict):
        return {
            "liveness_status": "UNAVAILABLE",
            "liveness_label": "未接入雷达",
            "consistency": "THERMAL_ONLY",
            "consistency_label": "仅热成像纯人像监测",
            "spoof_suspected": False,
            "evidence_notes": [],
        }
    return {
        "liveness_status": str(raw_fusion.get("liveness_status") or "UNAVAILABLE"),
        "liveness_label": str(raw_fusion.get("liveness_label") or "未接入雷达"),
        "consistency": str(raw_fusion.get("consistency") or "THERMAL_ONLY"),
        "consistency_label": str(raw_fusion.get("consistency_label") or "仅热成像纯人像监测"),
        "spoof_suspected": bool(raw_fusion.get("spoof_suspected", False)),
        "evidence_notes": list(raw_fusion.get("evidence_notes") or [])[:4],
    }


def _sanitize_ltc(raw_ltc: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw_ltc, dict):
        return {
            "monitored_s": 0.0,
            "max_concurrent_persons": 0,
            "fake_disability": {"verdict_label": "失能表现吻合", "adl_mobility_index": 0, "bed_linked_upright_s": 0.0},
            "fake_assessment": {"verdict_label": "未发起评估", "multi_person_s": 0.0, "exam_ratio_pct": 0.0, "staged_rebound_detected": False},
            "fake_service": {"verdict_label": "未发起护理工单", "multi_person_s": 0.0, "bedside_care_s": 0.0, "bedside_ratio_pct": 0.0, "bedside_quarters": 0},
        }
    fd = raw_ltc.get("fake_disability") or {}
    fa = raw_ltc.get("fake_assessment") or {}
    fs = raw_ltc.get("fake_service") or {}
    return {
        "monitored_s": raw_ltc.get("monitored_s", 0.0),
        "max_concurrent_persons": raw_ltc.get("max_concurrent_persons", 0),
        "fake_disability": {
            "verdict_label": str(fd.get("verdict_label") or "失能表现吻合"),
            "adl_mobility_index": int(fd.get("adl_mobility_index") or 0),
            "bed_linked_upright_s": float(fd.get("bed_linked_upright_s") or 0.0),
            "unlinked_solo_upright_s": float(fd.get("unlinked_solo_upright_s") or 0.0),
        },
        "fake_assessment": {
            "verdict_label": str(fa.get("verdict_label") or "未发起评估"),
            "multi_person_s": float(fa.get("multi_person_s") or 0.0),
            "exam_ratio_pct": float(fa.get("exam_ratio_pct") or 0.0),
            "staged_rebound_detected": bool(fa.get("staged_rebound_detected", False)),
        },
        "fake_service": {
            "verdict_label": str(fs.get("verdict_label") or "未发起护理工单"),
            "multi_person_s": float(fs.get("multi_person_s") or 0.0),
            "bedside_care_s": float(fs.get("bedside_care_s") or 0.0),
            "bedside_ratio_pct": float(fs.get("bedside_ratio_pct") or 0.0),
            "bedside_quarters": int(fs.get("bedside_quarters") or 0),
        },
    }


def _sanitize_install_check(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "state": "IDLE",
            "active": False,
            "passed": False,
            "verdict_label": "待执行装机自检",
            "progress_pct": 0.0,
            "checks": [],
            "adjustment_tips": [],
            "recommended_mount": RECOMMENDED_MOUNT_SPEC,
        }
    return {
        "device_id": raw.get("device_id", ""),
        "state": raw.get("state", "IDLE"),
        "active": bool(raw.get("active", False)),
        "passed": bool(raw.get("passed", False)),
        "verdict_label": str(raw.get("verdict_label") or "待执行装机自检"),
        "duration_s": raw.get("duration_s", 30.0),
        "elapsed_s": raw.get("elapsed_s", 0.0),
        "remaining_s": raw.get("remaining_s", 0.0),
        "progress_pct": raw.get("progress_pct", 0.0),
        "checks": list(raw.get("checks") or []),
        "adjustment_tips": list(raw.get("adjustment_tips") or []),
        "recommended_mount": raw.get("recommended_mount") or RECOMMENDED_MOUNT_SPEC,
    }


def _sanitize_auto_bed(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {"state": "IDLE", "active": False, "progress_pct": 0.0, "summary": "待启动自动识别"}
    res = raw.get("result") if isinstance(raw.get("result"), dict) else {}
    return {
        "device_id": raw.get("device_id", ""),
        "state": raw.get("state", "IDLE"),
        "active": raw.get("state") == "RUNNING",
        "progress_pct": raw.get("progress_pct", 0.0),
        "elapsed_s": raw.get("elapsed_s", 0.0),
        "ok": bool(res.get("ok", False)),
        "confidence": res.get("confidence", 0.0),
        "summary": str(res.get("summary") or raw.get("summary") or ""),
    }


def _format_oss_bjt(iso_str: str | None) -> str:
    if not iso_str:
        return ""
    ts = parse_oss_iso_utc(iso_str)
    if ts is None:
        return str(iso_str)
    bjt = datetime.fromtimestamp(ts, tz=timezone(timedelta(hours=8)))
    return bjt.strftime("%Y-%m-%d %H:%M:%S")


class RealDeviceRuntime:
    """Complete privacy-first runtime bridging real MI1602 OSS streams, K6 radar, and offline archives."""

    def __init__(
        self,
        service: DemoPlatformService,
        *,
        default_device: str = "ASH01202",
        enable_live: bool = True,
    ) -> None:
        self.service = service
        self.enable_live = bool(enable_live)
        self.devices = DeviceRegistry(service.data_root)
        clean_dev = (default_device or "ASH01202").strip().upper() or "ASH01202"
        self.devices.add(clean_dev)
        self.device_id = clean_dev

        self.oss_cfg = AliyunOSSConfig.from_local_env(REPO_ROOT)
        self.oss = AliyunOSSClient(self.oss_cfg)
        self.radar_cfg = RadarConfig.from_local_env(REPO_ROOT)
        self._oss_stream: AliyunOSSLiveStreamClient | None = None
        self._radar_poller: RadarVitalsPoller | None = None

        self.recorder = FrameRecorder(service.data_root / "recordings")
        self.install_check = InstallationSelfCheckManager(self.device_id)
        self.bed_calibrator = LiveBedCalibrationSession(self.device_id)

        self.view_mode: str = "separation"  # "separation" (person/bed split) | "person_only" (strict silhouette)
        self.colormap: str = "green_hot"
        self.device_sku: str = "fixed_dual_modal"
        self.cognitive_exempt: bool = False
        self.disability_level: str = "severe_bedridden"

        cfg = self._load_device_config(self.device_id)
        self.pipe = ThermalAnalyticsPipeline(cfg)
        self._frame_buffer: deque[ThermalFrame] = deque(maxlen=400)
        self._last_result: dict[str, Any] | None = None
        self._last_matte: PersonMatteResult | None = None
        self._latest_jpeg: bytes = _STANDBY_JPEG
        self._last_frame_mono: float = 0.0

        self._replay_scenario: str | None = None
        self._replay_task: asyncio.Task | None = None
        self._auto_seed_task: asyncio.Task | None = None

        self._session_active: bool = False
        self._session_mode: str = "assessment_order"
        self._session_started_at: str | None = None
        self._session_started_mono: float = 0.0
        self._session_frames: list[ThermalFrame] = []
        self.last_live_report: dict[str, Any] | None = None
        self.last_created_order_code: str | None = None

        self._replay_pipelines: dict[str, tuple[int, ThermalAnalyticsPipeline]] = {}
        self._oss_periods_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._oss_sync_lock = asyncio.Lock()

        self._viewers: set[_ViewerSlot] = set()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sanjia-dev")

    def _load_device_config(self, device_id: str) -> AnalyticsConfig:
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)
        cfg = self.service.config_store.get(f"device:{device_id}")
        is_portable = self.device_sku == "portable_ir_service"
        patch: dict[str, Any] = {
            "enabled": True,
            "perception_backend": "auto",
            "device_profile": "portable_ir_service" if is_portable else "fixed_dual_modal",
            "disability_level": self.disability_level,
            "mount_mode": "side_angled",
            "fall_enabled": not is_portable,
        }
        return cfg.updated(patch)

    async def start(self) -> None:
        if not self.enable_live:
            return
        if self.oss_cfg.has_access_key:
            self._oss_stream = AliyunOSSLiveStreamClient(
                device_id=self.device_id,
                oss_client=self.oss,
                on_frame=self._on_oss_frame,
            )
            await self._oss_stream.start()
            self._auto_seed_task = asyncio.create_task(self._ensure_initial_real_audit())
        if self.radar_cfg.enabled:
            self._radar_poller = RadarVitalsPoller(
                device_id=self.device_id,
                config=self.radar_cfg,
            )
            await self._radar_poller.start()

    async def _ensure_initial_real_audit(self) -> None:
        """Silently pull and evaluate the latest real cloud segment once if no real_device work orders exist."""
        try:
            await asyncio.sleep(2.5)
            existing_real = self.service.db.list_cases(source_type="real_device")
            if existing_real:
                return
            cat = await self.list_oss_catalog()
            dev_entry = None
            for d in cat.get("devices") or []:
                if d.get("device_id") == self.device_id and d.get("dates"):
                    dev_entry = d
                    break
            if dev_entry is None:
                for d in cat.get("devices") or []:
                    if d.get("dates"):
                        dev_entry = d
                        break
            if dev_entry is None:
                return
            dev_id = str(dev_entry["device_id"])
            latest_date = str(dev_entry["dates"][0])
            res = await self.sync_oss_segment(
                device_id=dev_id,
                date_str=latest_date,
                mode="latest",
                max_files=240,
                auto_bed=True,
            )
            ds_id = str(res.get("dataset_id") or "")
            if ds_id:
                loop = asyncio.get_running_loop()
                await loop.run_in_executor(
                    None,
                    lambda: self.service.evaluate_and_register_real_dataset(
                        ds_id,
                        device_id=dev_id,
                        device_sku="fixed_dual_modal",
                        disability_level="severe_bedridden",
                        order_type="monitoring",
                        profile_id="demo_quick",
                        audit_mode="auto",
                    ),
                )
        except asyncio.CancelledError:
            pass
        except Exception:
            pass

    async def stop(self) -> None:
        if self._auto_seed_task is not None and not self._auto_seed_task.done():
            self._auto_seed_task.cancel()
        await self.stop_replay()
        if self.recorder.status().get("active"):
            self.recorder.stop()
        for slot in list(self._viewers):
            slot.close()
        self._viewers.clear()
        if self._oss_stream is not None:
            await self._oss_stream.stop()
            self._oss_stream = None
        if self._radar_poller is not None:
            await self._radar_poller.stop()
            self._radar_poller = None
        self._executor.shutdown(wait=False)

    async def _on_oss_frame(self, frame: ThermalFrame) -> None:
        if self._replay_scenario is not None:
            return
        if self.recorder.status().get("active"):
            self.recorder.write_frame(frame)
        radar_snap = self._radar_poller.latest_snapshot() if self._radar_poller is not None else None
        stream_st = self._oss_stream.status() if self._oss_stream is not None else None
        thermal_stale = bool(stream_st and stream_st.get("stream_state") != "live")
        await self._process_and_broadcast(
            frame,
            radar_snap=radar_snap,
            stream_st=stream_st,
            thermal_stale=thermal_stale,
        )

    async def _process_and_broadcast(
        self,
        frame: ThermalFrame,
        *,
        radar_snap: dict[str, Any] | None,
        stream_st: dict[str, Any] | None = None,
        thermal_stale: bool = False,
    ) -> None:
        loop = asyncio.get_running_loop()
        v_mode = self.view_mode
        cmap = self.colormap

        def _work() -> tuple[dict[str, Any], PersonMatteResult | None, bytes]:
            res = self.pipe.process_frame(
                frame,
                extract_matte=True,
                radar=radar_snap,
                thermal_stale=thermal_stale,
            )
            matte = self.pipe.last_matte
            # Feed live install self-check & auto-bed calibrator if active
            det = self.pipe.detector
            t_med = det.last_t_med if det.last_t_med is not None else frame.temp_c
            h_mask = det.last_confirmed_human_mask
            if self.install_check.is_running() and self._replay_scenario is None:
                ic_st = self.install_check.observe(
                    device_id=self.device_id,
                    stream_status=stream_st,
                    integrity=self.pipe.integrity_summary(),
                    analytics_res=res,
                    radar_snap=radar_snap,
                    config=self.pipe.cfg,
                    human_mask=h_mask,
                    t_med=t_med,
                    camera_handling_rejected=det.last_camera_handling,
                    new_frame=True,
                )
                self._maybe_apply_auto_bed_from_dict(ic_st.get("auto_bed"))
            if self.bed_calibrator.status().get("state") == "RUNNING" and self._replay_scenario is None:
                ab_st = self.bed_calibrator.observe(
                    device_id=self.device_id,
                    t_med=t_med,
                    human_mask=h_mask,
                    tracks=res.get("tracks") or (),
                    person_count=int(res.get("person_count") or 0),
                    ambient_c=float(det.last_ambient_c),
                    radar_snap=radar_snap,
                    camera_handling_rejected=det.last_camera_handling,
                    dt_s=float(res.get("dt_s") or 0.1),
                )
                self._maybe_apply_auto_bed_from_dict(ab_st)

            sep_bbox = None
            scene_sep = res.get("scene_separation")
            if isinstance(scene_sep, dict) and isinstance(scene_sep.get("bed_bbox"), list):
                sep_bbox = scene_sep.get("bed_bbox")
            jpg = render_privacy_frame_jpeg(
                matte,
                self.pipe.cfg.bed_roi,
                view_mode=v_mode,
                colormap=cmap,
                scale=4,
                show_bed=(self.device_sku != "portable_ir_service") or (sep_bbox is not None),
                separation_bbox=sep_bbox,
            )
            return res, matte, jpg

        res, matte, jpg = await loop.run_in_executor(self._executor, _work)
        self._frame_buffer.append(frame)
        if self._session_active and len(self._session_frames) < 600:
            self._session_frames.append(frame)
        self._last_result = res
        self._last_matte = matte
        self._latest_jpeg = jpg
        self._last_frame_mono = time.monotonic()
        self._broadcast_frame()

    def _maybe_apply_auto_bed_from_dict(self, ab_state: dict[str, Any] | None) -> None:
        if not isinstance(ab_state, dict):
            return
        if ab_state.get("state") not in ("DONE", "READY"):
            return
        res = ab_state.get("result") if isinstance(ab_state.get("result"), dict) else ab_state
        if not res.get("ok") or not res.get("bed_roi"):
            return
        roi = BedROI.from_dict(res.get("bed_roi"))
        if roi is None:
            return
        next_cfg = self.pipe.cfg.updated({"bed_roi": roi.to_dict()})
        self.pipe.update_config(next_cfg)
        self.service.config_store.set(f"device:{self.device_id}", next_cfg)

    def _rerender_latest(self) -> None:
        if self._last_matte is not None:
            sep_bbox = None
            if isinstance(self._last_result, dict):
                scene_sep = self._last_result.get("scene_separation")
                if isinstance(scene_sep, dict) and isinstance(scene_sep.get("bed_bbox"), list):
                    sep_bbox = scene_sep.get("bed_bbox")
            self._latest_jpeg = render_privacy_frame_jpeg(
                self._last_matte,
                self.pipe.cfg.bed_roi,
                view_mode=self.view_mode,
                colormap=self.colormap,
                scale=4,
                show_bed=(self.device_sku != "portable_ir_service") or (sep_bbox is not None),
                separation_bbox=sep_bbox,
            )
            self._broadcast_frame()

    def set_display_options(self, *, view_mode: str | None = None, colormap: str | None = None) -> dict[str, Any]:
        if view_mode in ("separation", "person_only", "focus"):
            self.view_mode = "separation" if view_mode == "focus" else view_mode
        if colormap in ("green_hot", "inferno", "arctic"):
            self.colormap = colormap
        self._rerender_latest()
        return self.get_status()

    def set_profile_options(
        self,
        *,
        device_sku: str | None = None,
        view_mode: str | None = None,
        cognitive_exempt: bool | None = None,
        disability_level: str | None = None,
    ) -> dict[str, Any]:
        cfg_changed = False
        if device_sku is not None:
            next_sku = normalize_sku(device_sku)
            if next_sku != self.device_sku:
                self.device_sku = next_sku
                cfg_changed = True
        if cognitive_exempt is not None:
            self.cognitive_exempt = bool(cognitive_exempt)
        if disability_level in ("severe_bedridden", "moderate", "mild") and disability_level != self.disability_level:
            self.disability_level = disability_level
            cfg_changed = True
        if view_mode in ("separation", "person_only", "focus"):
            self.view_mode = "separation" if view_mode == "focus" else view_mode
        if cfg_changed:
            self.pipe.update_config(self._load_device_config(self.device_id))
        self._rerender_latest()
        self._broadcast_frame()
        return self.get_status()

    def _broadcast_frame(self) -> None:
        if not self._viewers:
            return
        meta_bytes = json.dumps(
            self.get_status(),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        pkt = struct.pack("<I", len(meta_bytes)) + meta_bytes + self._latest_jpeg
        for slot in list(self._viewers):
            if slot.ws.closed or slot._closed:
                self._viewers.discard(slot)
                slot.close()
            else:
                slot.offer(pkt)

    async def add_device(self, device_id: str) -> list[str]:
        return self.devices.add(device_id)

    async def switch_device(self, device_id: str) -> dict[str, Any]:
        clean = str(device_id or "").strip().upper()
        self.devices.add(clean)
        await self.stop_replay()
        if self.recorder.status().get("active"):
            self.recorder.stop()
        self.device_id = clean
        self._session_active = False
        self._session_started_at = None
        self._frame_buffer.clear()
        self._last_result = None
        self._last_matte = None
        self._latest_jpeg = _STANDBY_JPEG
        self._last_frame_mono = 0.0
        self.install_check.reset(clean)
        self.bed_calibrator.reset(clean)
        self.pipe = ThermalAnalyticsPipeline(self._load_device_config(clean))
        if self._oss_stream is not None:
            await self._oss_stream.switch_device(clean)
        if self._radar_poller is not None:
            self._radar_poller.set_device(clean)
        self._broadcast_frame()
        return self.get_status()

    async def probe_devices_health(self) -> dict[str, Any]:
        """Probe OSS latest upload age & K6 radar availability for all registered devices (zero debug/PII)."""
        devs = self.devices.list()
        active_st = self._oss_stream.status() if self._oss_stream is not None else None
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)

        async def _probe_one(dev: str) -> dict[str, Any]:
            bed_cal = self.service.config_store.get(f"device:{dev}").bed_roi is not None
            radar_snap = None
            if self._radar_poller is not None and dev == self.device_id:
                radar_snap = _sanitize_radar(self._radar_poller.latest_snapshot())

            if dev == self.device_id and active_st is not None and active_st.get("frames_received", 0) > 0:
                st_state = str(active_st.get("stream_state") or "offline")
                return {
                    "device_id": dev,
                    "active": True,
                    "online": st_state == "live",
                    "stream_state": st_state,
                    "oss_last_modified": active_st.get("oss_last_modified") or "",
                    "oss_last_bjt": _format_oss_bjt(active_st.get("oss_last_modified")),
                    "oss_age_s": active_st.get("oss_age_s"),
                    "crc_ok": active_st.get("crc_errors", 0) == 0,
                    "bed_calibrated": bed_cal,
                    "radar": radar_snap,
                }

            if not self.enable_live or not self.oss_cfg.has_access_key:
                return {
                    "device_id": dev,
                    "active": dev == self.device_id,
                    "online": False,
                    "stream_state": "offline",
                    "oss_last_modified": "",
                    "oss_last_bjt": "",
                    "oss_age_s": None,
                    "crc_ok": None,
                    "bed_calibrated": bed_cal,
                    "radar": radar_snap,
                }

            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as sess:
                    dev_pref = f"thermal/{dev}/"
                    dates_res = await self.oss.list_objects(
                        prefix=dev_pref, delimiter="/", max_keys=60, session=sess
                    )
                    dates = sorted(
                        (
                            p[len(dev_pref) :].strip("/")
                            for p in dates_res["common_prefixes"]
                            if p[len(dev_pref) :].strip("/")
                        ),
                        reverse=True,
                    )
                    if not dates:
                        return {
                            "device_id": dev,
                            "active": dev == self.device_id,
                            "online": False,
                            "stream_state": "offline",
                            "oss_last_modified": "",
                            "oss_last_bjt": "",
                            "oss_age_s": None,
                            "crc_ok": None,
                            "bed_calibrated": bed_cal,
                            "radar": radar_snap,
                        }
                    day_pref = f"{dev_pref}{dates[0]}/"
                    hhmm = await self.oss.find_latest_hhmm(day_pref, session=sess)
                    page = await self.oss.list_objects(
                        prefix=day_pref,
                        start_after=f"{day_pref}{hhmm}" if hhmm else "",
                        max_keys=40,
                        session=sess,
                    )
                    objs = [o for o in page["objects"] if o.key.lower().endswith(".bin")]
                    if not objs:
                        return {
                            "device_id": dev,
                            "active": dev == self.device_id,
                            "online": False,
                            "stream_state": "offline",
                            "oss_last_modified": "",
                            "oss_last_bjt": "",
                            "oss_age_s": None,
                            "crc_ok": None,
                            "bed_calibrated": bed_cal,
                            "radar": radar_snap,
                        }
                    last_o = objs[-1]
                    lm_ts = parse_oss_iso_utc(last_o.last_modified)
                    age_s = max(0.0, time.time() - lm_ts) if lm_ts else None
                    online = age_s is not None and age_s <= 15.0
                    return {
                        "device_id": dev,
                        "active": dev == self.device_id,
                        "online": online,
                        "stream_state": "live" if online else "stale_cache",
                        "oss_last_modified": last_o.last_modified,
                        "oss_last_bjt": _format_oss_bjt(last_o.last_modified),
                        "oss_age_s": round(age_s, 1) if age_s is not None else None,
                        "crc_ok": True,
                        "bed_calibrated": bed_cal,
                        "radar": radar_snap,
                    }
            except Exception:
                return {
                    "device_id": dev,
                    "active": dev == self.device_id,
                    "online": False,
                    "stream_state": "offline",
                    "oss_last_modified": "",
                    "oss_last_bjt": "",
                    "oss_age_s": None,
                    "crc_ok": None,
                    "bed_calibrated": bed_cal,
                    "radar": radar_snap,
                }

        results = list(await asyncio.gather(*(_probe_one(d) for d in devs)))
        return {
            "active_device": self.device_id,
            "oss_configured": bool(self.oss_cfg.has_access_key),
            "devices": results,
        }

    # ---- Live Bed Calibration & Normalized Interactive ROI ----
    def set_bed_roi_normalized(self, scope: str, rect: dict[str, Any] | None) -> dict[str, Any]:
        """Set or clear BedROI using normalized [0..1] viewport coordinates (zero pixel jargon)."""
        clean_scope = (scope or "").strip() or f"device:{self.device_id}"
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)
        if rect is None:
            cfg = self.service.config_store.patch(clean_scope, {"bed_roi": None})
        else:
            x0 = max(0, min(WIDTH - 1, int(round(float(rect["x0"]) * (WIDTH - 1)))))
            y0 = max(0, min(HEIGHT - 1, int(round(float(rect["y0"]) * (HEIGHT - 1)))))
            x1 = max(0, min(WIDTH - 1, int(round(float(rect["x1"]) * (WIDTH - 1)))))
            y1 = max(0, min(HEIGHT - 1, int(round(float(rect["y1"]) * (HEIGHT - 1)))))
            if abs(x1 - x0) < 6 or abs(y1 - y0) < 6:
                raise ValueError("床区框选区域过小，请拖动覆盖完整床面")
            roi = BedROI(x0=min(x0, x1), y0=min(y0, y1), x1=max(x0, x1), y1=max(y0, y1))
            cfg = self.service.config_store.patch(clean_scope, {"bed_roi": roi.to_dict()})

        if clean_scope == f"device:{self.device_id}" and self._replay_scenario is None:
            self.pipe.update_config(cfg.updated({"enabled": True}))
            self._rerender_latest()
        elif clean_scope in self._replay_pipelines:
            _, p = self._replay_pipelines[clean_scope]
            p.update_config(cfg.updated({"enabled": True}))
        return {
            "ok": True,
            "scope": clean_scope,
            "bed_calibrated": cfg.bed_roi is not None,
        }

    def start_live_auto_bed(self, duration_s: float = 15.0) -> dict[str, Any]:
        if self.install_check.is_running():
            self.install_check.stop()
        st = self.bed_calibrator.start(
            self.device_id,
            duration_s=max(5.0, min(45.0, float(duration_s))),
            mount_mode=self.pipe.cfg.mount_mode,
            use_radar=True,
            radar_range_verified=self.pipe.fusion._radar_ever_verified_live,
        )
        return {"ok": True, "auto_bed": _sanitize_auto_bed(st)}

    def get_live_auto_bed_status(self) -> dict[str, Any]:
        raw = self.bed_calibrator.status()
        self._maybe_apply_auto_bed_from_dict(raw)
        return {"ok": True, "auto_bed": _sanitize_auto_bed(raw), "bed_calibrated": self.pipe.cfg.bed_roi is not None}

    def stop_live_auto_bed(self) -> dict[str, Any]:
        raw = self.bed_calibrator.stop()
        self._maybe_apply_auto_bed_from_dict(raw)
        return {"ok": True, "auto_bed": _sanitize_auto_bed(raw), "bed_calibrated": self.pipe.cfg.bed_roi is not None}

    # ---- Dual-Modal Installation Self-Check (C1~C4) ----
    def start_install_check(self, duration_s: float = 30.0) -> dict[str, Any]:
        if self.bed_calibrator.status().get("state") == "RUNNING":
            self.bed_calibrator.stop()
        stream_st = self._oss_stream.status() if self._oss_stream is not None else None
        raw = self.install_check.start(
            self.device_id,
            duration_s=max(10.0, min(60.0, float(duration_s))),
            baseline_integrity=self.pipe.integrity_summary(),
            stream_status=stream_st,
            config=self.pipe.cfg,
            auto_bed=(self.pipe.cfg.bed_roi is None),
        )
        return {"ok": True, "install_check": _sanitize_install_check(raw)}

    def get_install_check_status(self) -> dict[str, Any]:
        raw = self.install_check.status()
        self._maybe_apply_auto_bed_from_dict(raw.get("auto_bed"))
        return {"ok": True, "install_check": _sanitize_install_check(raw)}

    def stop_install_check(self) -> dict[str, Any]:
        raw = self.install_check.stop()
        return {"ok": True, "install_check": _sanitize_install_check(raw)}

    # ---- Lossless Recording ----
    def start_recording(self, label: str = "") -> dict[str, Any]:
        st = self.recorder.start(self.device_id, label=label)
        return {"ok": True, "recorder": st}

    async def stop_recording(self) -> dict[str, Any]:
        st = self.recorder.stop()
        loop = asyncio.get_running_loop()
        datasets = await loop.run_in_executor(None, self.service.catalog.scan)
        self.devices.sync_from_datasets(datasets)
        return {"ok": True, "recorder": st, "datasets": self.list_datasets()}

    # ---- Radar Today Trend ----
    async def get_radar_today(self, device_id: str | None = None, window_minutes: int | None = 180) -> dict[str, Any]:
        dev = (device_id or self.device_id).strip().upper() or self.device_id
        win = None if (window_minutes is not None and int(window_minutes) <= 0) else window_minutes
        if self._radar_poller is not None:
            return await self._radar_poller.fetch_today(dev, window_minutes=win, max_points=180)
        return {
            "device_id": dev,
            "ok": True,
            "error": "",
            "window_minutes": win,
            "summary": {
                "total_samples": 0,
                "in_bed_pct": 0.0,
                "off_bed_episodes": 0,
                "movement_events": 0,
                "hr_min": None,
                "hr_avg": None,
                "hr_max": None,
                "br_min": None,
                "br_avg": None,
                "br_max": None,
            },
            "series": [],
        }

    # ---- Aliyun OSS Cloud Archive ----
    async def list_oss_catalog(self) -> dict[str, Any]:
        if not self.oss_cfg.has_access_key:
            return {
                "ok": False,
                "error": "当前环境未配置阿里云 OSS 只读凭证",
                "devices": [],
                "registered_devices": self.devices.list(),
            }
        catalog = await self.oss.list_devices_and_dates(root_prefix="thermal/")
        for item in catalog:
            dev = str(item.get("device_id", "")).strip()
            if dev and _SAFE_DEV_RE.match(dev):
                self.devices.add(dev)
        return {
            "ok": True,
            "bucket": self.oss_cfg.bucket,
            "region": self.oss_cfg.region,
            "devices": catalog,
            "registered_devices": self.devices.list(),
        }

    async def get_oss_periods(self, device_id: str, date_str: str, *, force: bool = False) -> dict[str, Any]:
        if not self.oss_cfg.has_access_key:
            raise ValueError("当前环境未配置阿里云 OSS 只读凭证")
        dev = re.sub(r"[^A-Za-z0-9_-]", "", str(device_id or "").strip())
        dt_s = re.sub(r"[^0-9]", "", str(date_str or "").strip())
        if not dev or len(dt_s) != 8:
            raise ValueError("请提供有效的设备号和 8 位日期 (YYYYMMDD)")
        cache_key = f"{dev}/{dt_s}"
        today_bjt = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d")
        ttl_s = 20.0 if dt_s == today_bjt else 300.0
        now_m = time.monotonic()
        if not force and cache_key in self._oss_periods_cache:
            ts_c, cached = self._oss_periods_cache[cache_key]
            if (now_m - ts_c) < ttl_s:
                return {**cached, "cached": True}

        prefix = f"thermal/{dev}/{dt_s}/"
        scan = await self.oss.scan_day_periods(prefix)
        payload = {"ok": True, "device_id": dev, "date": dt_s, "cached": False, **scan}
        self._oss_periods_cache[cache_key] = (time.monotonic(), payload)
        return payload

    async def sync_oss_segment(
        self,
        *,
        device_id: str,
        date_str: str,
        mode: str = "latest",
        target_hhmmss: str = "",
        max_files: int = 300,
        auto_bed: bool = True,
    ) -> dict[str, Any]:
        if not self.oss_cfg.has_access_key:
            raise ValueError("当前环境未配置阿里云 OSS 只读凭证")
        if self._oss_sync_lock.locked():
            raise RuntimeError("云端录像正在拉取中，请稍候")

        dev = re.sub(r"[^A-Za-z0-9_-]", "", str(device_id or "").strip())
        dt_s = re.sub(r"[^0-9]", "", str(date_str or "").strip())
        if not dev or len(dt_s) != 8:
            raise ValueError("请提供有效的设备号和 8 位日期 (YYYYMMDD)")

        max_n = max(40, min(1500, int(max_files)))
        prefix = f"thermal/{dev}/{dt_s}/"
        tail_latest = True
        start_after = ""
        norm_target = ""
        tag = f"latest{max_n}"

        if mode == "around_time":
            parsed_t = normalize_hhmmss_input(target_hhmmss, pad_seconds=True)
            if parsed_t is None:
                raise ValueError("目标时刻格式无效，请使用 HH:MM:SS 或 HHMM")
            norm_target = parsed_t
            lead_s = max(10, min(45, max_n // 30))
            start_hh = shift_hhmmss(norm_target, -lead_s)
            tail_latest = False
            start_after = f"{prefix}{start_hh}"
            tag = f"at{norm_target}_{max_n}"
        elif mode == "from_time":
            tail_latest = False
            parsed_f = normalize_hhmmss_input(target_hhmmss, pad_seconds=False) if target_hhmmss else ""
            if target_hhmmss and parsed_f is None:
                raise ValueError("起始时刻格式无效，请使用 HH:MM:SS 或 HHMM")
            if parsed_f:
                start_after = f"{prefix}{parsed_f}"
                tag = f"from{parsed_f}_{max_n}"
            else:
                tag = f"first{max_n}"

        folder_name = f"OSS_{dev}_{dt_s}_{tag}"
        dest_dir = self.service.data_root / "oss_cache" / folder_name

        async with self._oss_sync_lock:
            summary = await self.oss.sync_prefix_to_local(
                prefix=prefix,
                dest_dir=dest_dir,
                max_files=max_n,
                start_after=start_after,
                tail_latest=tail_latest,
                concurrency=12,
            )
            loop = asyncio.get_running_loop()
            datasets = await loop.run_in_executor(None, self.service.catalog.scan)
            self.devices.sync_from_datasets(datasets)
            ds_id = f"oss_cache/{folder_name}"
            ds_obj = self.service.catalog.get(ds_id)
            initial_idx = 0
            matched_time = format_hhmmss(ds_obj.first_hhmmss) if ds_obj else ""
            if mode == "around_time" and ds_obj is not None and ds_obj.frame_count > 0:
                seek = ds_obj.find_nearest_frame_index(norm_target)
                initial_idx = int(seek["index"])
                matched_time = str(seek["matched_time"])

            auto_bed_res = None
            if auto_bed and ds_obj is not None and ds_obj.frame_count >= 12:
                auto_bed_res = await self.auto_bed_dataset(ds_id)

            return {
                "ok": True,
                "dataset_id": ds_id,
                "device_id": dev,
                "date": dt_s,
                "initial_frame_index": initial_idx,
                "matched_time": matched_time,
                "downloaded": summary.get("downloaded", 0),
                "skipped": summary.get("skipped", 0),
                "total_matched": summary.get("total_matched", 0),
                "auto_bed": auto_bed_res,
                "datasets": self.list_datasets(),
            }

    # ---- Offline Real Dataset Listing, Timeline, Privacy Playback & Auto-Bed ----
    def list_datasets(self) -> list[dict[str, Any]]:
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)
        raw_list = self.service.catalog.list_cached() or self.service.catalog.scan()
        out: list[dict[str, Any]] = []
        for d in raw_list:
            cat = d.get("category", "")
            is_sim = cat == "samples"
            cfg = self.service.config_store.get(d["id"])
            out.append(
                {
                    "id": d["id"],
                    "name": d["name"],
                    "category": cat,
                    "is_simulation": is_sim,
                    "source_label": "仿真样本" if is_sim else ("云端归档" if cat == "oss_cache" else "本地录制"),
                    "device_id": d.get("device_id") or "",
                    "date": d.get("date") or "",
                    "frame_count": d.get("frame_count", 0),
                    "size_mb": d.get("size_mb", 0.0),
                    "first_time": d.get("first_time") or "",
                    "last_time": d.get("last_time") or "",
                    "bed_calibrated": cfg.bed_roi is not None,
                }
            )
        out.sort(key=lambda x: (1 if x["is_simulation"] else 0, x["name"]), reverse=False)
        # Keep newest real datasets first
        real_items = sorted([x for x in out if not x["is_simulation"]], key=lambda x: x["name"], reverse=True)
        sim_items = sorted([x for x in out if x["is_simulation"]], key=lambda x: x["name"])
        return real_items + sim_items

    def get_dataset_timeline(self, ds_id: str, target: str = "") -> dict[str, Any]:
        ds = self.service.catalog.get(ds_id)
        if ds is None:
            raise FileNotFoundError(f"Dataset not found: {ds_id}")
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)
        cfg = self.service.config_store.get(ds_id)
        payload: dict[str, Any] = {
            "ok": True,
            "dataset_id": ds.dataset_id,
            "dataset_name": ds.name,
            "device_id": ds.device_id,
            "date": ds.date_str,
            "frame_count": ds.frame_count,
            "first_time": format_hhmmss(ds.first_hhmmss),
            "last_time": format_hhmmss(ds.last_hhmmss),
            "bed_calibrated": cfg.bed_roi is not None,
        }
        if target:
            payload["seek"] = ds.find_nearest_frame_index(target)
        return payload

    def _compute_dataset_frame(
        self,
        ds_id: str,
        index: int,
        *,
        view_mode: str = "focus",
        colormap: str = "green_hot",
        reset: bool = False,
    ) -> tuple[bytes, dict[str, Any]]:
        ds = self.service.catalog.get(ds_id)
        if ds is None:
            raise FileNotFoundError(f"Dataset not found: {ds_id}")
        idx = max(0, min(int(index), ds.frame_count - 1))
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)
        cfg = self.service.config_store.get(ds_id)
        if cfg.bed_roi is None and ds.device_id:
            dev_cfg = self.service.config_store.get(f"device:{ds.device_id}")
            if dev_cfg.bed_roi is not None:
                cfg = cfg.updated({"bed_roi": dev_cfg.bed_roi.to_dict(), "mount_mode": dev_cfg.mount_mode})
        cfg = cfg.updated({"enabled": True})

        entry = self._replay_pipelines.get(ds_id)
        if reset or entry is None or idx != entry[0] + 1:
            pipe = ThermalAnalyticsPipeline(cfg)
            w0 = max(0, idx - 24)
            m0 = max(w0, idx - 4)
            for j in range(w0, idx):
                wf = ds.get_frame(j, verify_crc=False)
                pipe.process_frame(wf, frame_index=j, extract_matte=(j >= m0))
        else:
            pipe = entry[1]
            pipe.update_config(cfg)

        frame = ds.get_frame(idx, verify_crc=True)
        res = pipe.process_frame(frame, frame_index=idx, extract_matte=True)
        self._replay_pipelines[ds_id] = (idx, pipe)
        if len(self._replay_pipelines) > 6:
            oldest_key = next(iter(self._replay_pipelines.keys()))
            if oldest_key != ds_id:
                self._replay_pipelines.pop(oldest_key, None)

        jpg = render_privacy_frame_jpeg(
            pipe.last_matte,
            cfg.bed_roi,
            view_mode=view_mode,
            colormap=colormap,
            scale=4,
        )
        bed = res.get("bed") or {}
        fall = res.get("fall") or {}
        meta = {
            "dataset_id": ds.dataset_id,
            "device_id": ds.device_id,
            "frame_index": idx,
            "frame_total": ds.frame_count,
            "wall_time": format_hhmmss(ds.frame_hhmmss[idx]) if idx < len(ds.frame_hhmmss) else "",
            "person_count": int(res.get("person_count") or 0),
            "has_person": bool(pipe.last_matte and pipe.last_matte.has_person),
            "bed_state": str(bed.get("state") or "NO_BED_ROI"),
            "bed_calibrated": bool(bed.get("bed_calibrated", False)),
            "fall_state": str(fall.get("state") or "NORMAL"),
            "alerts": list(res.get("alerts") or []),
            "ltc_summary": _sanitize_ltc(res.get("ltc")),
        }
        return jpg, meta

    async def get_dataset_frame(
        self,
        ds_id: str,
        index: int,
        *,
        view_mode: str = "focus",
        colormap: str = "green_hot",
        reset: bool = False,
    ) -> tuple[bytes, dict[str, Any]]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            self._executor,
            lambda: self._compute_dataset_frame(
                ds_id, index, view_mode=view_mode, colormap=colormap, reset=reset
            ),
        )

    async def auto_bed_dataset(self, ds_id: str) -> dict[str, Any]:
        ds = self.service.catalog.get(ds_id)
        if ds is None:
            raise FileNotFoundError(f"Dataset not found: {ds_id}")
        self.service.config_store = AnalyticsConfigStore(self.service.config_store_path)
        cfg = self.service.config_store.get(ds_id)
        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            self._executor,
            lambda: auto_detect_bed_from_dataset(ds, cfg, max_samples=160, source="auto_replay"),
        )
        if res.ok and res.bed_roi is not None:
            self.service.config_store.patch(ds_id, {"bed_roi": res.bed_roi.to_dict()})
            if ds.device_id:
                dev_cfg = self.service.config_store.get(f"device:{ds.device_id}")
                if dev_cfg.bed_roi is None:
                    self.service.config_store.patch(f"device:{ds.device_id}", {"bed_roi": res.bed_roi.to_dict()})
            self._replay_pipelines.pop(ds_id, None)
        return {
            "ok": bool(res.ok),
            "status": res.status,
            "bed_calibrated": bool(res.ok and res.bed_roi is not None),
            "confidence": round(float(res.confidence), 2),
            "summary": res.summary,
        }

    # ---- Live Demo Scenario Replay & Work-Order Sessions ----
    async def start_replay(self, scenario_name: str) -> dict[str, Any]:
        if scenario_name not in REPLAY_SCENARIO_ORDER:
            raise ValueError(f"Unsupported replay scenario: {scenario_name}")
        await self.stop_replay()
        ds_id = f"samples/{scenario_name}"
        ds = self.service.catalog.get(ds_id)
        if ds is None:
            self.service.ensure_scenarios_materialized()
            ds = self.service.catalog.get(ds_id)
        if ds is None or ds.frame_count == 0:
            raise FileNotFoundError(f"Replay dataset missing: {ds_id}")

        cfg = self.service.config_store.get(ds_id)
        if cfg.bed_roi is None:
            cfg = cfg.updated({"bed_roi": DEFAULT_SCENARIO_BED.to_dict()})
        self.pipe = ThermalAnalyticsPipeline(cfg.updated({"enabled": True}))
        self._frame_buffer.clear()
        self._last_result = None
        self._last_matte = None
        self._session_active = False
        self._session_started_at = None
        self._replay_scenario = scenario_name
        self._replay_task = asyncio.create_task(
            self._replay_loop(scenario_name, cfg),
            name=f"sanjia-replay-{scenario_name}",
        )
        return self.get_status()

    async def stop_replay(self) -> dict[str, Any]:
        task = self._replay_task
        self._replay_task = None
        was_replay = self._replay_scenario is not None
        self._replay_scenario = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if was_replay:
            self._frame_buffer.clear()
            self._last_result = None
            self._last_matte = None
            self._latest_jpeg = _STANDBY_JPEG
            self._last_frame_mono = 0.0
            self.pipe = ThermalAnalyticsPipeline(self._load_device_config(self.device_id))
            self._broadcast_frame()
        return self.get_status()

    async def _replay_loop(self, scenario_name: str, cfg: AnalyticsConfig) -> None:
        ds_id = f"samples/{scenario_name}"
        ds = self.service.catalog.get(ds_id)
        if ds is None:
            return
        total = ds.frame_count
        idx = 0
        try:
            while self._replay_scenario == scenario_name:
                if idx >= total:
                    if self._session_active:
                        await asyncio.sleep(0.35)
                        continue
                    idx = 0
                    self.pipe = ThermalAnalyticsPipeline(cfg.updated({"enabled": True}))
                fr = ds.get_frame(idx, verify_crc=True)
                await self._process_and_broadcast(fr, radar_snap=None)
                idx += 1
                await asyncio.sleep(0.20)
        except asyncio.CancelledError:
            pass

    def start_session(self, mode: str) -> dict[str, Any]:
        if mode not in ("assessment_order", "service_order", "auto"):
            raise ValueError("mode must be assessment_order, service_order, or auto")
        cur_cfg = self.pipe.cfg
        self.pipe = ThermalAnalyticsPipeline(cur_cfg.updated({"enabled": True}))
        if mode == "assessment_order":
            self.pipe.ltc.start_assessment_session(emit_fn=self.pipe._emit_event)
        elif mode == "service_order":
            self.pipe.ltc.start_service_session(emit_fn=self.pipe._emit_event)
        self._session_active = True
        self._session_mode = mode
        self._session_started_at = datetime.now(timezone.utc).isoformat()
        self._session_started_mono = time.monotonic()
        self._session_frames = []
        self._broadcast_frame()
        return self.get_status()

    async def create_work_order_from_device(
        self,
        *,
        mode: str = "assessment_order",
        role: str = "medical_insurance",
        profile_id: str = "demo_quick",
    ) -> dict[str, Any]:
        """Create and persist a deterministic real_device assessment order from live frames or latest cloud evidence."""
        am = mode if mode in ("auto", "service_order", "assessment_order") else "assessment_order"
        sku = self.device_sku
        if sku == "portable_ir_service" and am == "auto":
            am = "assessment_order"
        ot = "assessment" if am == "assessment_order" else ("service" if am == "service_order" else "monitoring")

        # 1) Prefer real frames collected during the live session or recent live buffer
        frames_to_save: list[ThermalFrame] = []
        if self._replay_scenario is None:
            if len(self._session_frames) >= 20:
                frames_to_save = list(self._session_frames)
            elif len(self._frame_buffer) >= 20:
                frames_to_save = list(self._frame_buffer)

        dataset_id = ""
        if frames_to_save:
            stamp = datetime.now(timezone(timedelta(hours=8))).strftime("%Y%m%d_%H%M%S")
            out_dir = self.service.data_root / "recordings" / f"{self.device_id}_{stamp}"
            out_dir.mkdir(parents=True, exist_ok=True)
            for idx, fr in enumerate(frames_to_save):
                raw_bytes = getattr(fr, "raw_bytes", None)
                if raw_bytes:
                    hhmmss = datetime.now(timezone(timedelta(hours=8))).strftime("%H%M%S")
                    (out_dir / f"{hhmmss}_{idx:05d}.bin").write_bytes(raw_bytes)
            if any(out_dir.glob("*.bin")):
                self.service.catalog.scan()
                dataset_id = f"recordings/{out_dir.name}"

        # 2) If device is currently in standby with no active frame stream, reuse latest real dataset or silently pull latest cloud segment
        if not dataset_id:
            candidates = [
                d for d in self.service.catalog.scan()
                if not str(d.get("name", "")).startswith("sim_ltc_")
                and str(d.get("device_id") or "").upper() == self.device_id
                and int(d.get("frame_count") or 0) >= 20
            ]
            if candidates:
                dataset_id = str(candidates[0]["id"])
            elif self.enable_live and self.oss_cfg.has_access_key:
                cat = await self.list_oss_catalog()
                for d in cat.get("devices") or []:
                    if str(d.get("device_id") or "").upper() == self.device_id and d.get("dates"):
                        sync_res = await self.sync_oss_segment(
                            device_id=self.device_id,
                            date_str=str(d["dates"][0]),
                            mode="latest",
                            max_files=240,
                            auto_bed=(sku != "portable_ir_service"),
                        )
                        dataset_id = str(sync_res.get("dataset_id") or "")
                        break

        if not dataset_id:
            raise RuntimeError(f"当前终端 {self.device_id} 暂无足够实测数据可生成正式核验单，请等待设备上线回传后再试。")

        loop = asyncio.get_running_loop()
        detail = await loop.run_in_executor(
            None,
            lambda: self.service.evaluate_and_register_real_dataset(
                dataset_id,
                role=role,
                device_id=self.device_id,
                device_sku=sku,
                disability_level=self.disability_level,
                cognitive_exempt=self.cognitive_exempt,
                order_type=ot,
                profile_id=profile_id,
                audit_mode=am,
            ),
        )
        self.last_created_order_code = detail["order_code"]
        self.last_live_report = detail.get("report")
        self._session_active = False
        self._session_frames = []
        self._broadcast_frame()
        return {
            "ok": True,
            "case": detail,
            "status": self.get_status(),
        }

    def render_live_report_html(self, role: str = "all") -> str:
        if self.last_created_order_code:
            return self.service.render_case_report_html(self.last_created_order_code, role=role)
        if not self.last_live_report:
            raise KeyError("尚未生成现场核验工单，请先点击「生成核验工单」完成核验。")
        hl_role = role if role in VALID_ROLES else "all"
        raw_html = render_compliance_report_html(self.last_live_report, highlight_role=hl_role)
        cleaned = raw_html.replace('<a href="../../person-only" target="_blank">查看纯人像直出</a>', "")
        return cleaned.replace("返回主监管台", "返回三假评估平台")

    def _build_live_gates(self, integrity: dict[str, Any], bed_calibrated: bool, is_portable: bool) -> list[dict[str, str]]:
        total = int(integrity.get("total_frames") or 0)
        crc_rate = float(integrity.get("crc_pass_rate_pct") or 0.0)
        vdd_bad = float(integrity.get("vdd_anomaly_pct") or 0.0)
        occ_pct = float(integrity.get("occluded_pct") or 0.0)
        sat_pct = float(integrity.get("saturated_pct") or 0.0)
        elapsed_s = float(integrity.get("elapsed_s") or 0.0)

        g1 = "PASS" if (total > 0 and crc_rate >= 99.0) else ("WAIT" if total == 0 else "FAIL")
        g2 = "PASS" if (total > 0 and vdd_bad <= 2.0) else ("WAIT" if total == 0 else "WARN")
        g3 = "FAIL" if (total > 0 and (occ_pct > 10.0 or sat_pct > 6.0)) else ("PASS" if total > 0 else "WAIT")
        g4 = "PASS" if elapsed_s >= 8.0 else "WAIT"
        g5 = "PASS" if (is_portable or bed_calibrated) else "WARN"
        return [
            {"id": "G1", "name": "帧链防篡改", "status": g1, "detail": "CRC-16 完整" if g1 == "PASS" else ("待接入" if g1 == "WAIT" else "校验异常")},
            {"id": "G2", "name": "传感器健康", "status": g2, "detail": "运行稳定" if g2 == "PASS" else ("待接入" if g2 == "WAIT" else "需关注")},
            {"id": "G3", "name": "防遮挡作弊", "status": g3, "detail": "无遮挡" if g3 == "PASS" else ("待接入" if g3 == "WAIT" else "疑似遮挡")},
            {"id": "G4", "name": "观测充分性", "status": g4, "detail": f"已观测 {round(elapsed_s, 1)}s" if total > 0 else "待机中"},
            {"id": "G5", "name": "场景就绪度", "status": g5, "detail": "零标定人床分离" if is_portable else ("床区已就绪" if bed_calibrated else "待自动拟合")},
        ]

    def get_status(self) -> dict[str, Any]:
        res = self._last_result or {}
        bed = res.get("bed") if isinstance(res.get("bed"), dict) else self.pipe.bed.summary()
        fall = res.get("fall") if isinstance(res.get("fall"), dict) else {"state": "NORMAL"}
        raw_ltc = res.get("ltc") if isinstance(res.get("ltc"), dict) else self.pipe.ltc.summary(bed)
        raw_fusion = res.get("fusion") if isinstance(res.get("fusion"), dict) else self.pipe.fusion.last_summary
        integrity = self.pipe.integrity_summary()

        sku = self.device_sku
        sku_profile = DEVICE_SKU_PROFILES[sku]
        uses_radar = bool(sku_profile["uses_radar"])
        is_portable = sku == "portable_ir_service"

        oss_st = self._oss_stream.status() if self._oss_stream is not None else {}
        oss_last_mod = str(oss_st.get("oss_last_modified") or "")
        oss_age_s = oss_st.get("oss_age_s")

        if self._replay_scenario is not None:
            source_mode = "demo_replay"
            stream_state = "demo_replay"
            stream_online = True
            radar_sanitized = _sanitize_radar(None)
        elif self._oss_stream is not None:
            stream_state = str(oss_st.get("stream_state") or "offline")
            stream_online = stream_state == "live"
            source_mode = "live_oss" if stream_online else ("stale_cache" if stream_state == "stale_cache" else "standby")
            radar_raw = (self._radar_poller.latest_snapshot() if self._radar_poller is not None else None) if uses_radar else None
            radar_sanitized = _sanitize_radar(radar_raw)
        else:
            source_mode = "standby"
            stream_state = "offline"
            stream_online = False
            radar_raw = (self._radar_poller.latest_snapshot() if self._radar_poller is not None else None) if uses_radar else None
            radar_sanitized = _sanitize_radar(radar_raw)

        radar_sanitized["disabled_by_sku"] = not uses_radar
        fusion_sanitized = _sanitize_fusion(raw_fusion if uses_radar else None)
        if not uses_radar:
            fusion_sanitized["liveness_label"] = "便捷款纯红外（无雷达）"
            fusion_sanitized["consistency_label"] = "零标定人床分离模式 · 专注反假服务与查体取证"

        age_s = round(time.monotonic() - self._last_frame_mono, 1) if self._last_frame_mono > 0 else None
        last_rep_summary = None
        if self.last_live_report:
            last_rep_summary = {
                "order_code": self.last_created_order_code or "",
                "certificate_id": self.last_live_report.get("certificate_id", ""),
                "overall_verdict": self.last_live_report.get("overall_verdict", "INCONCLUSIVE"),
                "overall_verdict_label": self.last_live_report.get("overall_verdict_label", ""),
                "sha256": self.last_live_report.get("audit_fingerprint_sha256", ""),
                "generated_at_iso": self.last_live_report.get("generated_at_iso", ""),
            }

        # Live ADL 30-pt mobility benchmark derived from current pipeline state
        live_fd = (raw_ltc.get("fake_disability") or {}) if isinstance(raw_ltc, dict) else {}
        synthetic_report_stub = {
            "fall_summary": {"confirmed_falls_total": self.pipe.fall.confirmed_falls_total if sku_profile["supports_fall"] else 0},
            "pillars": {
                "fake_disability": {
                    "metrics": {
                        "bed_linked_upright_s": float(live_fd.get("bed_linked_upright_s") or 0.0),
                        "unassisted_bed_exits": int(bed.get("unassisted_bed_exits") or 0),
                        "alone_room_exits": int(bed.get("alone_room_exits") or 0),
                        "peak_speed_px_s": float(live_fd.get("peak_speed_px_s") or 0.0),
                        "bed_occupancy_ratio": float(bed.get("in_bed_ratio") or 0.0),
                        "mobility_index": float(live_fd.get("adl_mobility_index") or 0.0),
                    }
                }
            },
        }
        adl_benchmark = build_adl_mobility_benchmark(
            synthetic_report_stub,
            disability_level=self.disability_level,
            cognitive_exempt=self.cognitive_exempt,
            device_sku=sku,
        )

        bed_calibrated = bool(bed.get("bed_calibrated", False))
        gates = self._build_live_gates(integrity, bed_calibrated, is_portable)

        return {
            "device_id": self.device_id,
            "available_devices": self.devices.list(),
            "device_sku": sku,
            "sku_profile": sku_profile,
            "cognitive_exempt": self.cognitive_exempt,
            "disability_level": self.disability_level,
            "engine_backend": getattr(self.pipe, "active_backend", "heuristic"),
            "ml_runtime": get_ml_runtime_status(),
            "source_mode": source_mode,
            "stream_state": stream_state,
            "stream_online": stream_online,
            "stream_connected": stream_online,
            "oss_configured": bool(self.oss_cfg.has_access_key),
            "oss_last_modified": oss_last_mod,
            "oss_last_bjt": _format_oss_bjt(oss_last_mod),
            "oss_age_s": oss_age_s,
            "frame_age_s": age_s,
            "view_mode": self.view_mode,
            "has_person": bool(self._last_matte and self._last_matte.has_person),
            "person_count": int(res.get("person_count") or 0),
            "bed_state": "ZERO_ROI_SEPARATION" if is_portable else str(bed.get("state") or "NO_BED_ROI"),
            "bed_calibrated": True if is_portable else bed_calibrated,
            "fall_state": "DISABLED_BY_SKU" if not sku_profile["supports_fall"] else str(fall.get("state") or "NORMAL"),
            "alerts": list(res.get("alerts") or []),
            "gates": gates,
            "adl_benchmark": adl_benchmark,
            "ltc_summary": _sanitize_ltc(raw_ltc),
            "radar": radar_sanitized,
            "fusion": fusion_sanitized,
            "session": {
                "active": self._session_active,
                "mode": self._session_mode,
                "started_at": self._session_started_at,
                "elapsed_s": round(time.monotonic() - self._session_started_mono, 1) if self._session_active else 0.0,
                "frames_captured": len(self._session_frames),
                "has_last_report": self.last_live_report is not None,
                "last_order_code": self.last_created_order_code or "",
                "last_report_summary": last_rep_summary,
            },
        }

    def latest_jpeg(self) -> bytes:
        return self._latest_jpeg

    def register_viewer(self, ws: web.WebSocketResponse) -> _ViewerSlot:
        slot = _ViewerSlot(ws)
        self._viewers.add(slot)
        meta_bytes = json.dumps(
            self.get_status(),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        slot.offer(struct.pack("<I", len(meta_bytes)) + meta_bytes + self._latest_jpeg)
        return slot

    def unregister_viewer(self, slot: _ViewerSlot) -> None:
        self._viewers.discard(slot)
        slot.close()
