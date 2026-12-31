"""The Run step: photo by photo, run the model, measure, suggest a CAT, save the clean WebP and an
annotated QA copy, then build and validate the package (ML spec steps 6-10)."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ulid import ULID

from . import __version__
from .config import Config
from .detector import (DEMO_MODEL, MODE_LABELS, TILES640, WHOLE, Detector, RawDetection, TiledSpecDetector,
                       load_detector, model_info, replay_model, run_model)
from .imaging import export_webp, load_rgb, render_annotated, sha256_file
from .package import build_package, forget_package_base
from .photo_meta import mm_per_px, read_meta
from .review import annotation_footer, flush_redraws, sync_review
from .scanner import PlannedItem, scan_input
from .scheme import parse_blade_code, zone_for
from .selection import ANALYSED, NOT_ANALYSED, analysis_status, excluded_codes
from .severity import suggest_severity
from .tiling import CLEAN_UP_PARAMS, TileParams, tile_grid
from .validator import validate_package
from .workspace import Workspace, read_json, write_json_atomic

ProgressFn = Callable[[dict[str, Any]], None]


class RunError(Exception):
    def __init__(self, message: str, details: list[str] | None = None):
        super().__init__(message)
        self.details = details or []


@dataclass
class RunRequest:
    input_dir: str
    turbine_code: str
    inspection_date: str                 # ISO 8601 with offset; a bare date gets the settings time zone
    blade_length_m: float | None = None
    model_path: str | None = None        # None = settings model.path; "demo" = sample truth boxes
    source_video: str | None = None      # reference to where the originals live (Drive path)
    camera: dict[str, Any] = field(default_factory=dict)
    overrides: dict[str, dict] = field(default_factory=dict)
    schema_version: str | None = None
    new_inspection: bool = False         # new inspection_id even if this turbine/date exists
    fresh: bool = False                  # re-process every photo instead of reusing unchanged results
    cloud_target: dict[str, Any] = field(default_factory=dict)   # CompliQ organization picked in Setup
    workspace: str | None = None         # run in this existing workspace (e.g. one made by the upload-first step)
    mode: str | None = None              # "whole" | "tiles640"; None = settings model.mode


def normalise_date(value: str, tz: str) -> str:
    value = (value or "").strip()
    if not value:
        raise RunError("Inspection date is required")
    if len(value) == 10:
        value += "T00:00:00"
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as e:
        raise RunError(f"Inspection date must look like 2026-11-04T10:30:00+05:30 ({e})") from None
    if dt.tzinfo is None:
        dt = datetime.fromisoformat(dt.isoformat(timespec="seconds") + tz)
    return dt.isoformat(timespec="seconds")


def resolve_mode(mode: str | None, cfg: Config) -> str:
    """The switch next to the model file: "whole" (Whole photo) or "tiles640" (Tiles 640)."""
    m = str(mode or cfg.get("model.mode") or WHOLE).strip().lower()
    if m not in MODE_LABELS:
        raise RunError(f"Unknown model mode {mode!r}: use whole or tiles640")
    return m


def mode_settings(cfg: Config, mode: str) -> dict[str, Any]:
    """The detector settings of a mode. Whole photo keeps exactly the model settings it always had (so runs made
    before the switch existed are still reused); Tiles 640 takes the tiles640 section plus the device."""
    model = {k: v for k, v in (cfg.get("model", {}) or {}).items() if k != "mode"}
    if mode == TILES640:
        tiles = dict(cfg.get("tiles640", {}) or {})
        params = TileParams.from_settings(tiles)
        return {**params.public(), "mode": TILES640, "path": tiles.get("path"), "name": tiles.get("name"),
                "version": tiles.get("version"), "device": model.get("device", "auto")}
    return model


def default_model_path(cfg: Config, mode: str) -> str:
    if mode == TILES640:
        return str(cfg.get("tiles640.path") or "models/C1_A_merged.pt")
    return str(cfg.get("model.path") or "models/model.pt")


def conf_floor_for(cfg: Config, mode: str) -> float:
    """What the model is asked for. Whole photo: the lowest class threshold. Tiles 640: the tile confidence of the
    spec. Each class's own threshold is applied afterwards in both modes (Tiles 640: whichever is higher)."""
    if mode == TILES640:
        return TileParams.from_settings(cfg.get("tiles640")).confidence
    return max(0.001, min(c.threshold for c in cfg.classes.values()))


def model_output_settings(m_settings: dict[str, Any], mode: str) -> dict[str, Any]:
    """The mode settings the model's output depends on. Tiles 640's clean-up settings are left out: the stored tile
    boxes are reconciled again when they change."""
    if mode == TILES640:
        return {k: v for k, v in m_settings.items() if k not in CLEAN_UP_PARAMS}
    return m_settings


def _sig(obj: Any) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:16]


_WEBP_KEYS = ("width", "height", "bytes", "sha256", "quality")


def _source_sig(p: Path) -> dict[str, Any]:
    st = p.stat()
    return {"path": str(p.resolve()), "size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _post_process(raw: list[RawDetection], item: PlannedItem, cfg: Config, w: int, h: int,
                  mmpp_full: float | None, threshold: float | None = None) -> tuple[list[dict], dict[str, Any]]:
    """Class mapping, per-class thresholds (Tiles 640: the class threshold or the tile confidence `threshold`, whichever
    is higher), clamping, size in mm, suggested CAT (spec export code)."""
    side = point = zone = None
    if item.group == "blade":
        _, side, point = parse_blade_code(item.code)  # type: ignore[misc]
        zone = zone_for(point, cfg.severity.zones)
    dets: list[dict] = []
    dropped: dict[str, Any] = {"below_threshold": 0, "unknown_class": {}}
    for r in raw:
        code = cfg.class_for_model_name(r.cls_name)
        if code is None:
            dropped["unknown_class"][r.cls_name] = dropped["unknown_class"].get(r.cls_name, 0) + 1
            continue
        cdef = cfg.classes[code]
        if r.confidence < (cdef.threshold if threshold is None else max(threshold, cdef.threshold)):
            dropped["below_threshold"] += 1
            continue
        x0, y0, x1, y1 = (min(max(v, 0.0), 1.0) for v in (r.x0, r.y0, r.x1, r.y1))
        bx = {"x_min": round(x0, 4), "y_min": round(y0, 4), "x_max": round(x1, 4), "y_max": round(y1, 4)}
        if bx["x_max"] <= bx["x_min"] or bx["y_max"] <= bx["y_min"]:
            continue
        sides_px = sorted([(x1 - x0) * w, (y1 - y0) * h])
        length_mm = round(sides_px[1] * mmpp_full, 1) if mmpp_full else None
        width_mm = round(sides_px[0] * mmpp_full, 1) if mmpp_full else None
        cat, reason = suggest_severity(cdef, length_mm, zone, cfg.severity)
        flags = []
        if cdef.sides and side and side not in cdef.sides:
            flags.append(f"{cdef.label} is expected only on {'/'.join(cdef.sides)}")
        det = {"detection_id": str(ULID()), "class": code, "confidence": round(float(r.confidence), 3),
               "bbox": bx, "length_mm": length_mm, "width_mm": width_mm, "severity_suggested": cat,
               "severity_reason": reason, "model_class": r.cls_name, "flags": flags}
        if getattr(r, "pieces", 1) > 1:              # Tiles 640: joined from several tile boxes
            det["pieces"] = int(r.pieces)
        dets.append(det)
    dets.sort(key=lambda d: (-d["severity_suggested"], -d["confidence"]))
    return dets, dropped


class _Run:
    def __init__(self, req: RunRequest, cfg: Config, progress: ProgressFn | None, cancel: threading.Event | None):
        self.req, self.cfg = req, cfg
        self.progress = progress or (lambda _e: None)
        self.cancel = cancel or threading.Event()
        self.tz = cfg.get("inspection.timezone", "+05:30")
        self.ingested: dict[str, dict] = {}   # code -> WebP already uploaded in the upload-first step
        self.mode = WHOLE
        self.m_settings: dict[str, Any] = {}
        self.threshold: float | None = None   # Tiles 640: one confidence for every class
        self.model_sig: dict[str, str] = {}    # group -> what the model's output depends on
        self.export_sig: str | None = None     # what the clean WebP depends on
        # Photos are worked on by a few threads at once, so the next photo is read and the last one encoded while
        # the model runs; the model itself takes one photo at a time.
        self._model_lock = threading.Lock()

    # ---- detectors -----------------------------------------------------------
    def _detector_for(self, group: str, main: Detector | None) -> tuple[Detector | None, dict | None]:
        if group == "blade":
            return main, main.info if main else None
        choice = str(self.cfg.get(f"components.{group}_model", "same") or "same")
        if choice == "none":
            return None, None
        if choice == "same":
            return main, main.info if main else None
        path = str(self.cfg.resolve_path(choice))
        det = load_detector(path, {**self.m_settings, "name": None, "version": None},
                            list(self.cfg.classes), self._conf_floor(), self.cfg.class_for_model_name)
        return det, det.info

    def _conf_floor(self) -> float:
        return conf_floor_for(self.cfg, self.mode)

    # ---- one photo -----------------------------------------------------------
    def _process(self, ws: Workspace, item: PlannedItem, det: Detector | None, analysed: bool,
                 stored: dict | None = None) -> dict[str, Any]:
        """One photo: the model, then sizes, CATs, the clean WebP and the annotated copy. `stored` is what an earlier
        run kept for this photo (_stored): with "raw" in it (the model output replayed for the current settings) the
        model is not run, and the WebP and the annotated copy are made again only if they would come out different.
        The photo itself is then loaded only if something has to be drawn."""
        assert item.photo is not None
        t0 = time.perf_counter()
        waited = 0.0                                         # time spent waiting for another photo's model run
        replay = stored is not None and "raw" in stored
        img = None if replay else load_rgb(item.photo)
        w, h = img.size if img is not None else stored["orig_size"]
        meta = read_meta(item.photo, self.tz)
        cam = {**(self.cfg.get("camera") or {}), **{k: v for k, v in self.req.camera.items() if v not in (None, "")}}
        if meta["lrf_distance_m"]:
            dist, dist_src = meta["lrf_distance_m"], "photo laser range"
        elif item.group == "blade" and cam.get("distance_to_blade_m"):
            dist, dist_src = float(cam["distance_to_blade_m"]), "settings"
        else:
            dist, dist_src = None, None
        focal = float(cam["focal_length_mm"]) if cam.get("focal_length_mm") else meta["focal_length_mm"]
        sensor = float(cam["sensor_width_mm"]) if cam.get("sensor_width_mm") else None
        mmpp_full = mm_per_px(dist, focal, sensor, max(w, h))
        if replay:
            raw, output = stored["raw"], stored["output"]
        elif det:
            # the model always sees the original, full-size photo
            t_wait = time.perf_counter()
            with self._model_lock:
                waited = time.perf_counter() - t_wait
                raw, output = run_model(det, img, item.photo, self._conf_floor())
        else:
            raw, output = [], {"kind": "boxes", "boxes": []}
        dets, dropped = _post_process(raw, item, self.cfg, w, h, mmpp_full, self.threshold)
        audit = getattr(raw, "audit", None)                  # Tiles 640: tiles, raw boxes and the clean-up
        if audit:
            dropped["tiles"] = {"tiles": audit["tiles"], "raw": audit["raw"], "kept": audit["kept"],
                                **audit["removed"]}
        exp = self.cfg.get("export", {})
        webp_path = ws.webp_dir / f"{item.code}.webp"
        up = self.ingested.get(item.code)
        kept_webp = (stored or {}).get("webp") or {}
        made_webp: dict | None = None
        if (up and up.get("source_sig") == _source_sig(item.photo) and webp_path.exists()
                and sha256_file(webp_path) == up.get("sha256")):
            # already converted and uploaded in the upload-first step: keep that exact file, so R2 matches
            webp = {k: up[k] for k in ("width", "height", "bytes", "sha256", "quality")}
        elif (kept_webp.get("sig") == self.export_sig and all(k in kept_webp for k in _WEBP_KEYS)
              and webp_path.exists() and sha256_file(webp_path) == kept_webp.get("sha256")):
            # exported by an earlier run from this same photo with the same export settings: a new export would
            # write the same file
            webp = made_webp = {k: kept_webp[k] for k in _WEBP_KEYS}
        else:
            if img is None:
                img = load_rgb(item.photo)
            webp = made_webp = export_webp(img, webp_path, int(exp.get("long_edge", 1600)),
                                           int(exp.get("webp_quality", 80)), int(exp.get("max_image_bytes", 2_000_000)))
        # sizes were measured on the full-resolution frame; points.json mm_per_px refers to the delivered WebP
        mmpp_webp = round(mmpp_full * max(w, h) / max(webp["width"], webp["height"]), 4) if mmpp_full else None
        zone = zone_for(int(item.code[-2:]), self.cfg.severity.zones) if item.group == "blade" else None
        record = {
            "position_code": item.code, "group": item.group, "key": item.key,
            "source": str(item.photo.relative_to(self.req_input)), "source_abs": str(item.photo.resolve()),
            "source_sig": _source_sig(item.photo), "status": "inspected", "reason": None, "zone": zone,
            "orig_width": w, "orig_height": h, "image_width": webp["width"], "image_height": webp["height"],
            "image_bytes": webp["bytes"], "image_sha256": webp["sha256"], "webp_quality": webp["quality"],
            "mm_per_px": mmpp_webp, "mm_per_px_full": mmpp_full, "distance_to_target_m": dist,
            "distance_source": dist_src, "focal_length_mm": focal, "sensor_width_mm": sensor,
            "captured_at": meta["captured_at"], "relative_altitude_m": meta["relative_altitude_m"],
            "camera_model": meta["model"], "analysed": analysed, "detections": dets, "dropped": dropped,
            "analysis_status": ANALYSED if det is not None else NOT_ANALYSED,
            "proc_sig": self.proc_sig.get(item.group),
            "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if audit:
            # run.json keeps the counts; every removed or merged box, with its reason, goes to tiling/<code>.json, so
            # run.json stays small (it is read on every review click and rewritten while the run goes)
            record["tiling"] = {k: v for k, v in audit.items() if k != "suppressed"}
            try:
                write_json_atomic(ws.tiling_dir / f"{item.code}.json",
                                  {"position_code": item.code, "suppressed": audit.get("suppressed") or []},
                                  indent=None)
                record["tiling"]["suppressed_file"] = f"tiling/{item.code}.json"
            except OSError as e:              # the list of removed boxes is for QA only
                ws.log(f"{item.code}: could not keep the list of removed boxes: {e}")
        labels = {c: d.label for c, d in self.cfg.classes.items()}
        ann_path = ws.annotated_dir / f"{item.code}.jpg"
        long_edge = int(exp.get("annotated_long_edge", 2400))
        footer = annotation_footer(item.code, record, len(dets), self.blade_length)
        # everything the annotated copy is drawn from (the ids are not drawn)
        ann_sig = _sig({"detections": [{k: v for k, v in d.items() if k != "detection_id"} for d in dets],
                        "labels": labels, "footer": footer, "long_edge": long_edge})
        kept_ann = (stored or {}).get("annotated") or {}
        ann_sha = kept_ann.get("sha256")
        if not (kept_ann.get("sig") == ann_sig and ann_path.exists() and sha256_file(ann_path) == ann_sha):
            if img is None:
                img = load_rgb(item.photo)
            render_annotated(img, dets, labels, ann_path, long_edge, footer=footer)
            ann_sha = sha256_file(ann_path)
        if replay:
            # the time the model run took: the photo-selection screen estimates the next run from it
            record["inference_ms"] = stored.get("model_ms") or round((time.perf_counter() - t0) * 1000)
        else:
            record["inference_ms"] = round((time.perf_counter() - t0 - waited) * 1000)
        self._store(ws, item, {
            "source_sig": record["source_sig"], "model_sig": self.model_sig.get(item.group),
            "orig_size": [w, h], "model_ms": record["inference_ms"], "output": output,
            "webp": {"sig": self.export_sig, **made_webp} if made_webp else None,
            "annotated": {"sig": ann_sig, "sha256": ann_sha}})
        return record

    # ---- stored model output (raw_detections/<code>.json) ----------------------
    def _stored(self, ws: Workspace, item: PlannedItem, det: Detector | None) -> dict | None:
        """What an earlier run kept for this photo, if the photo is unchanged. "raw" is added when its model output
        can be replayed for the current settings (same model and model settings, confidence floor not lowered), so
        the model need not run."""
        try:
            entry = read_json(ws.raw_dir / f"{item.code}.json")
        except (OSError, ValueError):
            return None
        if not isinstance(entry, dict) or entry.get("source_sig") != _source_sig(item.photo):
            return None
        size = entry.get("orig_size")
        if (entry.get("model_sig") == self.model_sig.get(item.group) and isinstance(entry.get("output"), dict)
                and isinstance(size, list) and len(size) == 2 and all(isinstance(v, int) and v > 0 for v in size)):
            try:
                raw = replay_model(det, entry["output"], self._conf_floor(), item.photo)
            except Exception:                 # an unreadable entry: the model runs, as without one
                raw = None
            if raw is not None:
                entry["raw"] = raw
        return entry

    def _store(self, ws: Workspace, item: PlannedItem, entry: dict) -> None:
        try:
            write_json_atomic(ws.raw_dir / f"{item.code}.json", entry, indent=None)
        except OSError as e:                  # only costs a model run next time
            ws.log(f"{item.code}: could not keep the model output: {e}")

    def _webp_for(self, ws: Workspace, item: PlannedItem) -> tuple[dict[str, Any], Any]:
        """The point's clean WebP: the uploaded one when it still matches the photo, else a fresh export.
        Returns (webp info, the original image if it had to be loaded, else None)."""
        webp_path = ws.webp_dir / f"{item.code}.webp"
        up = self.ingested.get(item.code)
        if (up and up.get("source_sig") == _source_sig(item.photo) and webp_path.exists()
                and sha256_file(webp_path) == up.get("sha256")):
            return {k: up[k] for k in ("width", "height", "bytes", "sha256", "quality")}, None
        exp = self.cfg.get("export", {})
        img = load_rgb(item.photo)
        return export_webp(img, webp_path, int(exp.get("long_edge", 1600)), int(exp.get("webp_quality", 80)),
                           int(exp.get("max_image_bytes", 2_000_000))), img

    def _skip(self, ws: Workspace, item: PlannedItem) -> dict[str, Any]:
        """A photo left out of the model run: its WebP is kept (and published) but it gets no findings and is
        marked not analysed. No model, no full-size work unless the WebP has to be made."""
        assert item.photo is not None
        t0 = time.perf_counter()
        webp, img = self._webp_for(ws, item)
        zone = zone_for(int(item.code[-2:]), self.cfg.severity.zones) if item.group == "blade" else None
        record = {
            "position_code": item.code, "group": item.group, "key": item.key,
            "source": str(item.photo.relative_to(self.req_input)), "source_abs": str(item.photo.resolve()),
            "source_sig": _source_sig(item.photo), "status": "inspected", "reason": None, "zone": zone,
            "orig_width": img.size[0] if img else None, "orig_height": img.size[1] if img else None,
            "image_width": webp["width"], "image_height": webp["height"], "image_bytes": webp["bytes"],
            "image_sha256": webp["sha256"], "webp_quality": webp["quality"], "mm_per_px": None,
            "mm_per_px_full": None, "distance_to_target_m": None, "distance_source": None, "focal_length_mm": None,
            "sensor_width_mm": None, "captured_at": None, "relative_altitude_m": None, "camera_model": None,
            "analysed": False, "analysis_status": NOT_ANALYSED, "detections": [],
            "dropped": {"below_threshold": 0, "unknown_class": {}},
            "processed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self._render(ws, item.code, record, [], img)
        record["inference_ms"] = round((time.perf_counter() - t0) * 1000)
        return record

    def _render(self, ws: Workspace, code: str, record: dict, dets: list[dict], img: Any = None) -> None:
        """Annotated QA copy; drawn from the WebP when the original isn't loaded (photos without a model run, or
        results taken back from the cache)."""
        exp = self.cfg.get("export", {})
        base = img if img is not None else load_rgb(ws.webp_dir / f"{code}.webp")
        footer = annotation_footer(code, record, len(dets), self.blade_length)
        if analysis_status(record) == NOT_ANALYSED:
            footer = footer.replace("0 findings", "NOT ANALYSED - model not run")
        labels = {c: d.label for c, d in self.cfg.classes.items()}
        render_annotated(base, dets, labels, ws.annotated_dir / f"{code}.jpg",
                         int(exp.get("annotated_long_edge", 2400)), footer=footer)

    # ---- whole run -----------------------------------------------------------
    def execute(self) -> dict[str, Any]:
        req, cfg = self.req, self.cfg
        if not req.turbine_code.strip():
            raise RunError("Turbine code is required, e.g. WTG-001")
        date = normalise_date(req.inspection_date, self.tz)
        self.blade_length = float(req.blade_length_m) if req.blade_length_m not in (None, "") else None
        if self.blade_length is not None and self.blade_length <= 0:
            raise RunError("Blade length must be a positive number of metres")
        schema = str(req.schema_version or cfg.get("package.schema_version", "1.1"))
        if schema not in ("1.0", "1.1"):
            raise RunError("Package format must be 1.0 or 1.1")

        scan = scan_input(req.input_dir, cfg, req.overrides)
        if not scan.ok:
            details = list(scan.issues) + [f"{k}: {i}" for k, f in scan.folders.items() for i in f.issues]
            raise RunError("The input folder has problems to fix before running", details)
        self.req_input = scan.input_dir

        out = cfg.output_dir
        key = req.workspace or Workspace.key_for(req.turbine_code, date)
        ws = Workspace(out, key)
        previous = ws.read("inspection") if ws.exists() else None
        uploaded = (ws.read("upload") or {}).get("status") == "published"
        if req.workspace and uploaded:
            raise RunError(f"{key} is already published. Start it as a new inspection to run it again.")
        if previous and not req.workspace and (req.new_inspection or uploaded):
            if uploaded and not req.new_inspection:
                raise RunError(f"{key} was already uploaded. Start it as a new inspection to run it again.")
            n = 2
            while Workspace(out, f"{key}-{n}").exists():
                n += 1
            ws, previous = Workspace(out, f"{key}-{n}"), None
        ws.qa_dir.mkdir(parents=True, exist_ok=True)
        # review edits still being drawn finish before this run draws the photos again (one that fails stays listed
        # and is drawn on the next look at it)
        flush_redraws(ws, cfg, timeout=3600)
        forget_package_base(ws)       # this run may rewrite WebPs: the next review edit rebuilds the whole package
        ingest = (ws.read("ingest") or {}) if previous else {}
        self.ingested: dict[str, dict] = (ingest.get("items") or {}) if ingest.get("state") != "discarded" else {}

        try:
            self.mode = resolve_mode(req.mode, cfg)
            m_settings = mode_settings(cfg, self.mode)
        except ValueError as e:
            raise RunError(str(e)) from None
        self.m_settings = m_settings
        self.threshold = conf_floor_for(cfg, self.mode) if self.mode == TILES640 else None
        model_path = req.model_path or str(cfg.resolve_path(default_model_path(cfg, self.mode)))
        if model_path != DEMO_MODEL:
            model_path = str(cfg.resolve_path(model_path))
        self._emit({"phase": "loading_model", "message": f"Loading {Path(model_path).name}"
                    + (" · Tiles 640" if self.mode == TILES640 else "")})
        main = load_detector(model_path, m_settings, list(cfg.classes), self._conf_floor(), cfg.class_for_model_name)
        unknown = [n for n in main.names.values() if cfg.class_for_model_name(n) is None]

        inspection = {
            "inspection_id": (previous or {}).get("inspection_id") or str(ULID()),
            "turbine_code": req.turbine_code.strip(), "inspection_date": date,
            "blade_length_m": self.blade_length, "source_video": (req.source_video or "").strip() or None,
            "schema_version": schema, "input_dir": str(scan.input_dir), "model": main.info,
            "model_classes": main.names, "unknown_model_classes": unknown, "camera": req.camera,
            "overrides": req.overrides,
            "cloud_target": req.cloud_target or (previous or {}).get("cloud_target") or {},
            "created_at": (previous or {}).get("created_at")
            or datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "app_version": __version__,
        }
        comp_models: dict[str, Any] = {}
        detectors: dict[str, tuple[Detector | None, dict | None]] = {"blade": (main, main.info)}
        for comp in ("nacelle", "tower"):
            detectors[comp] = self._detector_for(comp, main)
            info = detectors[comp][1]
            comp_models[comp] = ({"model_name": info["model_name"], "model_version": info["model_version"],
                                  "mode": info.get("mode", self.mode)} if info else None)
        inspection["component_models"] = comp_models
        ws.write("inspection", inspection)
        ws.log(f"run started: {key} model={main.info.get('model_name')} {main.info.get('model_version')} "
               f"mode={self.mode} schema={schema} input={scan.input_dir}")
        if unknown:
            ws.log(f"model classes not among the six codes (skipped): {unknown}")

        sev = cfg.severity
        severity_sig = {"zones": sev.zones, "steps": sev.length_steps, "tip": [sev.tip_zone, sev.tip_add,
                                                                              sorted(sev.tip_classes)]}
        proc_sig = {g: _sig({"model": (d[1] or {}).get("sha256") or (d[1] or {}).get("model_name"),
                             "model_settings": m_settings, "classes": {c: vars(v) for c, v in cfg.classes.items()},
                             "map": cfg.model_name_map, "severity": severity_sig, "export": cfg.get("export"),
                             "camera": {**(cfg.get("camera") or {}), **req.camera}, "analysed": d[0] is not None})
                    for g, d in detectors.items()}
        self.proc_sig = proc_sig
        # proc_sig split: what the model's output depends on (while unchanged, a photo's stored output is replayed and
        # only the steps after the model run again) and what the clean WebP depends on (re-encoded only when it changes)
        self.model_sig = {g: _sig({"model": (d[1] or {}).get("sha256") or (d[1] or {}).get("model_name"),
                                   "mode": self.mode, "model_settings": model_output_settings(m_settings, self.mode),
                                   "analysed": d[0] is not None})
                          for g, d in detectors.items()}
        exp = cfg.get("export", {}) or {}
        self.export_sig = _sig([exp.get("long_edge", 1600), exp.get("webp_quality", 80),
                                exp.get("max_image_bytes", 2_000_000)])
        old_run = ws.read("run") or {}
        old_items: dict[str, dict] = old_run.get("items", {}) if previous else {}
        # results of photos analysed earlier and then left out: kept so selecting them again is instant
        cache: dict[str, dict] = dict(old_run.get("analysed_cache") or {}) if previous else {}
        excluded = excluded_codes(ws) if previous else set()
        plan = scan.plan(include_components=True)
        run: dict[str, Any] = {"started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               "finished_at": None, "state": "running", "items": {}, "proc_sig": proc_sig,
                               "total": len(plan), "analysed_cache": cache}
        todo = [it for it in plan if it.photo is not None]
        to_model = sum(1 for it in todo if it.code not in excluded)
        t_start, processed, reused, skipped, modelled, replayed = time.perf_counter(), 0, 0, 0, 0, 0

        def usable(c: dict | None, item: PlannedItem, analysed: bool, need_annotated: bool = True) -> bool:
            if req.fresh or not c or c.get("status") != "inspected" or c.get("source_sig") != _source_sig(item.photo):
                return False
            if (analysis_status(c) == ANALYSED) != analysed:
                return False
            if analysed and (c.get("proc_sig") or old_run.get("proc_sig", {}).get(item.group)) != proc_sig[item.group]:
                return False
            return (ws.webp_dir / f"{item.code}.webp").exists() and (
                not need_annotated or (ws.annotated_dir / f"{item.code}.jpg").exists())

        def work(item: PlannedItem) -> tuple[dict[str, Any], dict | None]:
            """One photo through the model (or its stored output) and the steps after it."""
            det = detectors[item.group][0]
            stored = None
            try:
                stored = None if req.fresh else self._stored(ws, item, det)
                rec = self._process(ws, item, det, analysed=det is not None, stored=stored)
            except Exception as e:  # one bad photo must not stop the inspection
                ws.log(f"{item.code}: failed on {item.photo.name}: {e}\n{traceback.format_exc()}")
                rec = {"position_code": item.code, "group": item.group, "key": item.key,
                       "source": str(item.photo.relative_to(scan.input_dir)),
                       "source_abs": str(item.photo.resolve()), "source_sig": _source_sig(item.photo),
                       "status": "failed", "reason": f"could not process photo: {e}", "detections": []}
            return rec, stored

        # The photos that go through the model, started a few ahead on the worker threads. Results are still taken
        # in the plan's order below, so run.json, the log and the progress read as before.
        ahead = [it for it in plan if it.photo is not None and it.code not in excluded
                 and not usable(old_items.get(it.code), it, analysed=True)
                 and not usable(cache.get(it.code), it, analysed=True, need_annotated=False)]
        ahead_codes = {it.code for it in ahead}   # decided here once: a worker may write their files any moment
        workers = max(1, min(int(cfg.get("run.photo_workers", 3) or 1), os.cpu_count() or 1, len(ahead) or 1))
        pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="compliq-photo")
        started: dict[str, Future] = {}
        next_ahead = 0

        def start_ahead() -> None:
            nonlocal next_ahead
            while next_ahead < len(ahead) and len(started) < workers + 1 and not self.cancel.is_set():
                it = ahead[next_ahead]
                started[it.code] = pool.submit(work, it)
                next_ahead += 1
        start_ahead()
        try:
            for idx, item in enumerate(plan, start=1):
                if self.cancel.is_set():
                    run["state"] = "cancelled"
                    break
                if item.photo is None:
                    run["items"][item.code] = {"position_code": item.code, "group": item.group, "key": item.key,
                                               "status": "unavailable", "reason": item.unavailable_reason,
                                               "detections": []}
                    continue
                old = old_items.get(item.code)
                selected = item.code not in excluded
                cached = cache.get(item.code)
                if not selected:
                    if old and analysis_status(old) == ANALYSED:
                        cache[item.code] = {**old, "proc_sig": old.get("proc_sig")
                                            or old_run.get("proc_sig", {}).get(item.group)}
                    if usable(old, item, analysed=False):
                        rec = old
                        reused += 1
                    else:
                        try:
                            rec = self._skip(ws, item)
                        except Exception as e:
                            ws.log(f"{item.code}: failed on {item.photo.name}: {e}\n{traceback.format_exc()}")
                            rec = {"position_code": item.code, "group": item.group, "key": item.key,
                                   "source": str(item.photo.relative_to(scan.input_dir)),
                                   "source_abs": str(item.photo.resolve()), "source_sig": _source_sig(item.photo),
                                   "status": "failed", "reason": f"could not process photo: {e}", "detections": []}
                        skipped += 1
                        ws.log(f"{item.code}: {item.photo.name} -> not analysed (left out of the model run)")
                    run["items"][item.code] = rec
                elif item.code not in ahead_codes and usable(old, item, analysed=True):
                    run["items"][item.code] = old
                    reused += 1
                    rec = old
                    cache.pop(item.code, None)
                elif item.code not in ahead_codes and usable(cached, item, analysed=True, need_annotated=False):
                    rec = cached                                   # selected again: take the earlier result back
                    self._render(ws, item.code, rec, rec.get("detections", []))
                    run["items"][item.code] = rec
                    cache.pop(item.code, None)
                    reused += 1
                    ws.log(f"{item.code}: {item.photo.name} -> earlier result taken back, "
                           f"{len(rec.get('detections', []))} detections")
                else:
                    cache.pop(item.code, None)
                    start_ahead()
                    fut = started.pop(item.code, None)
                    rec, stored = fut.result() if fut is not None else work(item)
                    start_ahead()
                    run["items"][item.code] = rec
                    processed += 1
                    if stored is not None and "raw" in stored and rec["status"] != "failed":
                        replayed += 1
                        ws.log(f"{item.code}: {item.photo.name} -> {rec['status']}, {len(rec.get('detections', []))} "
                               f"detections, settings applied to the stored model output (model not run)")
                    else:
                        modelled += 1
                        ws.log(f"{item.code}: {item.photo.name} -> {rec['status']}, {len(rec.get('detections', []))} "
                               f"detections, {rec.get('inference_ms', '-')} ms")
                # progress counts only the photos selected for the model run; left-out photos are passed over
                done = sum(1 for c in run["items"] if c not in excluded and run["items"][c].get("source_sig"))
                elapsed = time.perf_counter() - t_start
                rate = elapsed / processed if processed else 0
                remaining = max(0, to_model - done)
                self._emit({"phase": "running", "done": done, "total": to_model, "not_selected": len(todo) - to_model,
                            "selected": selected, "index": idx, "code": item.code,
                            "photo": item.photo.name, "status": rec["status"],
                            "detections": len(rec.get("detections", [])), "elapsed_s": round(elapsed, 1),
                            "eta_s": round(rate * remaining) if processed else None, "workspace": ws.key,
                            "reused": reused})
                if idx % 10 == 0:
                    ws.write("run", run)
        finally:
            for f in started.values():          # cancelled: photos not begun are dropped, those begun finish
                f.cancel()
            pool.shutdown(wait=True)
        # cancelled: photos a worker had already finished keep their result, as their new files are written
        for code, f in started.items():
            if f.done() and not f.cancelled():
                rec, _ = f.result()
                run["items"][code] = rec
                processed += 1
                ws.log(f"{code}: finished before the cancel -> {rec['status']}, "
                       f"{len(rec.get('detections', []))} detections")
        if run["state"] == "running":
            run["state"] = "complete"
        run["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if run["state"] != "complete":  # keep earlier results for photos this run did not reach
            run["items"] = {**old_items, **run["items"]}
        else:                           # stored model output of photos no longer in the folder
            photos = {f"{it.code}.json" for it in todo}
            for f in (ws.raw_dir.glob("*.json") if ws.raw_dir.is_dir() else []):
                if f.name not in photos:
                    f.unlink(missing_ok=True)
            # removed-box lists no kept result points at any more (a photo since run in Whole photo, or gone)
            listed = {(it.get("tiling") or {}).get("suppressed_file")
                      for it in [*run["items"].values(), *cache.values()]}
            for f in (ws.tiling_dir.glob("*.json") if ws.tiling_dir.is_dir() else []):
                if f"tiling/{f.name}" not in listed:
                    f.unlink(missing_ok=True)
        ws.write("run", run)
        sync_review(ws, run["items"], old_items)
        if run["state"] != "complete":
            ws.log("run cancelled; finished photos are kept, run again to continue")
            self._emit({"phase": "cancelled", "workspace": ws.key})
            return {"workspace": ws.key, "state": "cancelled"}
        self._emit({"phase": "packaging", "message": "Writing the package and validating"})
        built = build_package(ws, cfg)
        report = validate_package(ws.package_dir, cfg, max_component_photos={
            "nacelle": int(cfg.get("input.nacelle_max_photos", 40)),
            "tower": int(cfg.get("input.tower_max_photos", 60))})
        ws.write("validation", report)
        n_det = sum(len(it.get("detections", [])) for it in run["items"].values())
        n_not = sum(1 for it in run["items"].values() if analysis_status(it) == NOT_ANALYSED)
        ws.log(f"run finished: {processed} processed ({modelled} through the model, {replayed} from stored model "
               f"output), {reused} reused, {n_not} not analysed, {n_det} detections, "
               f"validation {'ok' if report['ok'] else str(len(report['errors'])) + ' errors'}")
        result = {"workspace": ws.key, "state": "complete", "processed": processed, "reused": reused,
                  "model_runs": modelled, "replayed": replayed, "not_analysed": n_not, "skipped": skipped,
                  "detections": n_det, "package": built, "validation_ok": report["ok"],
                  "validation_errors": report["errors"][:20], "unknown_model_classes": unknown}
        self._emit({"phase": "complete", **result})
        return result

    def _emit(self, event: dict[str, Any]) -> None:
        try:
            self.progress(event)
        except Exception:
            pass


def run_inspection(req: RunRequest, cfg: Config, progress: ProgressFn | None = None,
                   cancel: threading.Event | None = None) -> dict[str, Any]:
    return _Run(req, cfg, progress, cancel).execute()


def first_photo_size(input_dir: str | None) -> tuple[int, int] | None:
    """Upright width and height of the first photo found in the folder (one level of sub-folders), or None.
    Reads the header and the EXIF orientation only."""
    if not input_dir:
        return None
    root = Path(str(input_dir).strip().strip('"'))
    if not root.is_dir():
        return None
    exts = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp"}
    try:
        dirs = [root] + sorted(d for d in root.iterdir() if d.is_dir())
        for d in dirs:
            for f in sorted(d.iterdir()):
                if f.is_file() and f.suffix.lower() in exts:
                    from PIL import Image
                    with Image.open(f) as im:
                        w, h = im.size
                        if im.getexif().get(0x0112) in (5, 6, 7, 8):   # rotated 90 degrees
                            w, h = h, w
                    return w, h
    except OSError:
        return None
    return None


def describe_model(model_path: str, cfg: Config, mode: str | None = None,
                   input_dir: str | None = None) -> dict[str, Any]:
    """For the Check button: model name/version, how its classes map to the six codes and, for Tiles 640, the size
    it was trained at, whether NMS runs inside a tile and how many tiles the folder's photos make."""
    mode = resolve_mode(mode, cfg)
    path = model_path if model_path == DEMO_MODEL else str(cfg.resolve_path(model_path))
    det = load_detector(path, mode_settings(cfg, mode), list(cfg.classes), conf_floor_for(cfg, mode),
                        cfg.class_for_model_name)
    mapping = {name: cfg.class_for_model_name(name) for name in det.names.values()}
    missing = [c for c in cfg.classes if c not in mapping.values()]
    out: dict[str, Any] = {"info": det.info, "classes": mapping, "unknown": [n for n, c in mapping.items() if c is None],
                           "not_covered": missing, "mode": mode}
    if mode == TILES640:
        params = TileParams.from_settings(cfg.get("tiles640"))
        tiles: dict[str, Any] = det.describe() if isinstance(det, TiledSpecDetector) else {"params": params.public()}
        size = first_photo_size(input_dir)
        if size:
            tiles["photo_size"] = list(size)
            tiles["tiles_per_photo"] = len(tile_grid(size[0], size[1], params.tile_size, params.stride))
        out["tiles"] = tiles
    return out


__all__ = ["RunRequest", "RunError", "run_inspection", "describe_model", "normalise_date", "model_info",
           "resolve_mode", "mode_settings", "model_output_settings", "default_model_path", "conf_floor_for"]
