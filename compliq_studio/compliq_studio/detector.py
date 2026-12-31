"""Model wrapper. Two modes, picked with the switch next to the model file:

  whole     "Whole photo": the Ultralytics model runs on the full-resolution, upright photo (ML spec step 6),
            optionally also on 1280 px tiles for small defects (the older small-defect option).
  tiles640  "Tiles 640": the ML team's Overlapping Tiling Layer (see tiling.py): 640 px tiles with 20 % overlap,
            the tile model on every tile, boxes mapped back and reconciled.

Both return boxes as 0-1 fractions of the upright photo."""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

import numpy as np
from PIL import Image

from .imaging import sha256_file
from .tiling import Box, TileParams, cut_tile, map_to_photo, reconcile, tile_grid

DEMO_MODEL = "demo"   # special model path: replays *.truth.json sidecars made by the sample generator
WHOLE = "whole"
TILES640 = "tiles640"
MODE_LABELS = {WHOLE: "Whole photo", TILES640: "Tiles 640"}


@dataclass
class RawDetection:
    cls_name: str        # class name as the model reports it
    confidence: float
    x0: float            # box corners as fractions of the frame the model saw
    y0: float
    x1: float
    y1: float
    pieces: int = 1      # Tiles 640: how many tile boxes were joined into this one (chain merge)


def prepare_custom_code(model_path: str | Path) -> str:
    """Some models need the ML team's own Python code to load (C1_A_merged.pt needs routed_head.py). If such a file
    sits next to the model, it is used; otherwise the Studio's stand-in (compliq_studio/routed_head.py). Returns
    which one, for the Check button."""
    import importlib.util
    import sys

    own = Path(model_path).with_name("routed_head.py")
    if own.is_file():
        spec = importlib.util.spec_from_file_location("routed_head", own)
        mod = importlib.util.module_from_spec(spec)
        sys.modules["routed_head"] = mod
        spec.loader.exec_module(mod)
        return f"ML team's routed_head.py ({own})"
    from . import routed_head
    if sys.modules.get("routed_head") is not None and sys.modules["routed_head"] is not routed_head:
        sys.modules["routed_head"] = routed_head        # a model moved away from the ML team's file
    routed_head.register()
    return "Studio stand-in (compliq_studio/routed_head.py)"


def _routing(model: Any) -> dict[str, Any] | None:
    """For a merged model: which source model each class comes from."""
    head = model.model.model[-1] if hasattr(model.model, "model") else None
    owner = getattr(head, "class_owner", None)
    if owner is None:
        return None
    sources = ((getattr(model, "ckpt", None) or {}).get("merge_info") or {}).get("class_sources") or {}
    return {"class_owner": list(owner), "head_source": list(getattr(head, "head_source", [])), "class_sources": sources}


class DetectionList(list):
    """What detect() returns: the boxes, plus `audit` (what tiling did) for Tiles 640 runs, else None."""
    audit: dict[str, Any] | None = None


class Detector(Protocol):
    names: dict[int, str]
    info: dict[str, Any]

    def detect(self, img: Image.Image, photo_path: Path | None = None) -> list[RawDetection]: ...


def model_info(model_path: str | Path, name: str | None = None, version: str | None = None) -> dict[str, Any]:
    """model_name / model_version from settings, else models/model.json (or <model>.json), else the file name."""
    if str(model_path) == DEMO_MODEL:
        return {"path": DEMO_MODEL, "model_name": name or "demo-sample-truth", "model_version": version or "0.0.0",
                "sha256": None, "demo": True}
    p = Path(model_path)
    meta: dict[str, Any] = {}
    for side in (p.with_suffix(".json"), p.parent / "model.json"):
        if side.exists():
            try:
                meta = json.loads(side.read_text(encoding="utf-8"))
                break
            except (OSError, json.JSONDecodeError):
                pass
    return {
        "path": str(p),
        "model_name": name or meta.get("model_name") or p.stem,
        "model_version": version or meta.get("model_version") or "0.0.0",
        "version_from": "settings" if version else ("model.json" if meta.get("model_version") else "default"),
        "sha256": sha256_file(p) if p.exists() else None,
        "demo": False,
    }


def _nms(boxes: np.ndarray, scores: np.ndarray, iou_thr: float = 0.5, ios_thr: float = 0.85) -> list[int]:
    """Greedy NMS that also drops a box mostly inside a stronger one (partial boxes cut by tile edges)."""
    order = scores.argsort()[::-1]
    areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    keep: list[int] = []
    while order.size:
        i = int(order[0])
        keep.append(i)
        rest = order[1:]
        xx0 = np.maximum(boxes[i, 0], boxes[rest, 0])
        yy0 = np.maximum(boxes[i, 1], boxes[rest, 1])
        xx1 = np.minimum(boxes[i, 2], boxes[rest, 2])
        yy1 = np.minimum(boxes[i, 3], boxes[rest, 3])
        inter = np.clip(xx1 - xx0, 0, None) * np.clip(yy1 - yy0, 0, None)
        iou = inter / np.maximum(areas[i] + areas[rest] - inter, 1e-9)
        ios = inter / np.maximum(np.minimum(areas[i], areas[rest]), 1e-9)
        order = rest[(iou <= iou_thr) & (ios <= ios_thr)]
    return keep


def _tile_origins(length: int, tile: int, stride: int) -> list[int]:
    if length <= tile:
        return [0]
    xs = list(range(0, length - tile + 1, stride))
    if xs[-1] + tile < length:
        xs.append(length - tile)
    return xs


class UltralyticsDetector:
    def __init__(self, model_path: str | Path, imgsz: int = 1024, device: str | int | None = "auto",
                 tiled: bool = False, tile_size: int = 1280, tile_overlap: float = 0.2, conf_floor: float = 0.05,
                 info: dict[str, Any] | None = None):
        from ultralytics import YOLO  # imported here so demo mode and tests run without torch

        prepare_custom_code(model_path)   # e.g. routed_head for merged models
        self.model = YOLO(str(model_path))
        self.names = {int(k): str(v) for k, v in dict(self.model.names).items()}
        self.imgsz = int(imgsz)
        self.device = None if device in (None, "", "auto") else device
        self.tiled = bool(tiled)
        self.tile_size = int(tile_size)
        self.tile_overlap = float(tile_overlap)
        self.conf_floor = float(conf_floor)
        self.info = info or model_info(model_path)
        self._lock = threading.Lock()

    def _predict(self, source: Any) -> list[Any]:
        with self._lock:
            return self.model.predict(source, imgsz=self.imgsz, conf=self.conf_floor, device=self.device,
                                      verbose=False)

    def detect(self, img: Image.Image, photo_path: Path | None = None) -> list[RawDetection]:
        w, h = img.size
        if not self.tiled:
            r = self._predict(img)[0]
            if r.boxes is None or len(r.boxes) == 0:
                return []
            xyxyn = r.boxes.xyxyn.cpu().numpy()
            conf = r.boxes.conf.cpu().numpy()
            cls = r.boxes.cls.cpu().numpy().astype(int)
            return [RawDetection(self.names.get(int(c), str(c)), float(s), *map(float, b))
                    for b, s, c in zip(xyxyn, conf, cls)]
        # SAHI-style: full frame + overlapping tiles, boxes mapped back to full-frame pixels, then merged
        tile = min(self.tile_size, max(w, h))
        stride = max(1, int(tile * (1 - self.tile_overlap)))
        origins = [(x, y) for y in _tile_origins(h, tile, stride) for x in _tile_origins(w, tile, stride)]
        all_boxes, all_scores, all_cls = [], [], []

        def collect(results: list[Any], offsets: list[tuple[int, int]]) -> None:
            for r, (ox, oy) in zip(results, offsets):
                if r.boxes is None or len(r.boxes) == 0:
                    continue
                b = r.boxes.xyxy.cpu().numpy() + np.array([ox, oy, ox, oy], dtype=np.float32)
                all_boxes.append(b)
                all_scores.append(r.boxes.conf.cpu().numpy())
                all_cls.append(r.boxes.cls.cpu().numpy().astype(int))

        collect(self._predict(img), [(0, 0)])
        for i in range(0, len(origins), 4):  # small batches keep a 2 GB GPU happy
            chunk = origins[i:i + 4]
            crops = [img.crop((x, y, min(x + tile, w), min(y + tile, h))) for x, y in chunk]
            collect(self._predict(crops), chunk)
        if not all_boxes:
            return []
        boxes, scores, classes = np.concatenate(all_boxes), np.concatenate(all_scores), np.concatenate(all_cls)
        out: list[RawDetection] = []
        for c in np.unique(classes):
            idx = np.where(classes == c)[0]
            for k in _nms(boxes[idx], scores[idx]):
                bx = boxes[idx][k]
                out.append(RawDetection(self.names.get(int(c), str(c)), float(scores[idx][k]),
                                        float(bx[0] / w), float(bx[1] / h), float(bx[2] / w), float(bx[3] / h)))
        return out


class TiledSpecDetector:
    """"Tiles 640": the photo is cut into tiles at full resolution, the model runs on batches of tiles (each tile
    seen 1:1 at the tile size, confidence / NMS IoU / max boxes from the settings), every box is moved back into
    photo pixels, and the photo's boxes are reconciled (tiling.reconcile). detect() also returns the audit."""

    mode = TILES640

    def __init__(self, model_path: str | Path, params: TileParams, device: str | int | None = "auto",
                 info: dict[str, Any] | None = None, code_for: Callable[[str], str | None] | None = None):
        from ultralytics import YOLO  # imported here so demo mode and tests run without torch

        self.custom_code = prepare_custom_code(model_path)
        self.model = YOLO(str(model_path))
        self.names = {int(k): str(v) for k, v in dict(self.model.names).items()}
        self.routing = _routing(self.model)
        self.params = params
        self.device = None if device in (None, "", "auto") else device
        self.info = info or model_info(model_path)
        self.code_of = {i: (code_for(n) if code_for else None) for i, n in self.names.items()}
        self.nms_in_tiles: bool | None = None     # known after the first model call
        self._lock = threading.Lock()

    def _predict(self, tiles: list[np.ndarray]) -> list[Any]:
        p = self.params
        with self._lock:
            results = self.model.predict(tiles, imgsz=p.tile_size, conf=p.confidence, iou=p.iou, max_det=p.max_det,
                                         device=self.device, verbose=False)
            if self.nms_in_tiles is None:
                # An end-to-end YOLO26 head skips NMS; Ultralytics 8.4.21x picks the NMS head unless nms=False
                backend = getattr(getattr(self.model, "predictor", None), "model", None)
                self.nms_in_tiles = not bool(getattr(backend, "end2end", False))
        return results

    def describe(self) -> dict[str, Any]:
        """For the Check button: the size the model was trained at, its head, and whether NMS runs in a tile."""
        if self.nms_in_tiles is None:
            self._predict([np.zeros((self.params.tile_size, self.params.tile_size, 3), dtype=np.uint8)])
        args = (getattr(self.model, "ckpt", None) or {}).get("train_args") or {}
        imgsz = args.get("imgsz")
        if isinstance(imgsz, (list, tuple)):
            imgsz = max(imgsz) if imgsz else None
        return {"trained_imgsz": int(imgsz) if isinstance(imgsz, (int, float)) else None,
                "end2end_head": bool(getattr(self.model.model, "end2end", False)),
                "nms_in_tiles": self.nms_in_tiles, "params": self.params.public(),
                "routing": self.routing, "custom_code": self.custom_code if self.routing else None}

    def detect(self, img: Image.Image, photo_path: Path | None = None) -> DetectionList:
        raw, tiles = self.tile_boxes(img)
        return self.clean_up(raw, tiles, img.size[0], img.size[1], self.nms_in_tiles)

    def tile_boxes(self, img: Image.Image) -> tuple[list[Box], int]:
        """The model on every tile: the boxes moved back into photo pixels, before the clean-up, and the tile count."""
        p = self.params
        # Ultralytics reads arrays as BGR (like cv2.imread); the photo is already upright (EXIF applied)
        bgr = np.asarray(img.convert("RGB"))[:, :, ::-1]
        h, w = bgr.shape[:2]
        grid = tile_grid(w, h, p.tile_size, p.stride)
        raw: list[Box] = []
        for i in range(0, len(grid), p.batch):
            chunk = grid[i:i + p.batch]
            for t, r in zip(chunk, self._predict([cut_tile(bgr, t, p.tile_size) for t in chunk])):
                if r.boxes is None or len(r.boxes) == 0:
                    continue
                raw += map_to_photo(r.boxes.xyxy.cpu().numpy(), r.boxes.conf.cpu().numpy(),
                                    r.boxes.cls.cpu().numpy(), t, w, h, self.names, self.code_of, len(raw))
        return raw, len(grid)

    def clean_up(self, raw: list[Box], tiles: int, w: int, h: int, nms_in_tiles: bool | None) -> DetectionList:
        """The three clean-up steps on a photo's tile boxes, and the audit."""
        p = self.params
        kept, removed, counts = reconcile(raw, p)
        out = DetectionList(RawDetection(b.name, b.conf, b.x1 / w, b.y1 / h, b.x2 / w, b.y2 / h,
                                         pieces=1 + len(b.parts)) for b in kept)
        out.audit = {"mode": TILES640, "tile_size": p.tile_size, "overlap": p.overlap, "tiles": tiles,
                     "raw": len(raw), "kept": len(kept), "removed": counts, "nms_in_tiles": nms_in_tiles,
                     "suppressed": removed}
        return out


class DemoDetector:
    """Stands in for model.pt on sample data: replays the boxes the sample generator wrote to
    <photo>.truth.json. Lets the team try the review and upload flow before the model is ready."""

    def __init__(self, class_codes: list[str], info: dict[str, Any] | None = None):
        self.names = {i: c for i, c in enumerate(class_codes)}
        self.info = info or model_info(DEMO_MODEL)

    def detect(self, img: Image.Image, photo_path: Path | None = None) -> list[RawDetection]:
        if photo_path is None:
            return []
        side = photo_path.with_name(photo_path.name + ".truth.json")
        if not side.exists():
            return []
        data = json.loads(side.read_text(encoding="utf-8"))
        return [RawDetection(d["class"], float(d.get("confidence", 0.8)), *map(float, d["bbox"]))
                for d in data.get("detections", [])]


# ---------------------------------------------------------------- stored model output
def run_model(det: Detector, img: Image.Image, photo_path: Path | None,
              conf_floor: float) -> tuple[list[RawDetection], dict[str, Any]]:
    """detect(), plus what the model returned in a form that can be stored as JSON and replayed later without the
    model (replay_model). Tiles 640 stores the tile boxes before the clean-up, so the clean-up runs again on replay
    exactly as it does after the model; the other modes store the boxes and the confidence floor they were asked at."""
    if isinstance(det, TiledSpecDetector):
        raw, tiles = det.tile_boxes(img)
        out = det.clean_up(raw, tiles, img.size[0], img.size[1], det.nms_in_tiles)
        return out, {"kind": TILES640, "size": list(img.size), "tiles": tiles, "nms_in_tiles": det.nms_in_tiles,
                     "boxes": [[b.x1, b.y1, b.x2, b.y2, b.conf, b.cls, b.tile_id] for b in raw]}
    out = det.detect(img, photo_path)
    # the floor the weights were actually asked at (load_detector caches them per floor rounded to 4 places)
    stored = {"kind": "boxes", "floor": getattr(det, "conf_floor", conf_floor),
              "boxes": [[r.cls_name, r.confidence, r.x0, r.y0, r.x1, r.y1, r.pieces] for r in out]}
    if isinstance(det, DemoDetector):
        stored["sidecar"] = _sidecar_sig(photo_path)
    return out, stored


def _sidecar_sig(photo_path: Path | None) -> list[int] | None:
    """The demo model's "output" is the photo's truth sidecar: replayed only while that file is unchanged."""
    side = photo_path.with_name(photo_path.name + ".truth.json") if photo_path is not None else None
    if side is None or not side.exists():
        return None
    st = side.stat()
    return [st.st_size, st.st_mtime_ns]


def replay_model(det: Detector | None, output: dict[str, Any], conf_floor: float,
                 photo_path: Path | None = None) -> list[RawDetection] | None:
    """What detect() would return now, rebuilt from stored model output (run_model) with the current class map and
    clean-up settings. None when it cannot be rebuilt exactly and the model has to run: another kind of detector, or
    a confidence floor below the stored one (the model would return boxes that were never stored). A higher floor
    keeps the stored boxes the model would still return: it drops a box only when its score is not above the floor,
    compared in float32 as Ultralytics does."""
    kind = output.get("kind")
    if det is None:
        return [] if kind == "boxes" and not output.get("boxes") else None
    if kind == TILES640:
        if not isinstance(det, TiledSpecDetector):
            return None
        w, h = output["size"]
        raw = [Box(float(x1), float(y1), float(x2), float(y2), float(conf), int(c), det.names.get(int(c), str(c)),
                   det.code_of.get(int(c)), int(tile), i)
               for i, (x1, y1, x2, y2, conf, c, tile) in enumerate(output.get("boxes") or [])]
        return det.clean_up(raw, int(output["tiles"]), int(w), int(h), output.get("nms_in_tiles"))
    if kind != "boxes" or isinstance(det, TiledSpecDetector):
        return None
    boxes = [RawDetection(str(n), float(s), float(x0), float(y0), float(x1), float(y1), int(pieces))
             for n, s, x0, y0, x1, y1, pieces in output.get("boxes") or []]
    if isinstance(det, DemoDetector):                    # replays the sidecars whatever the floor
        return boxes if output.get("sidecar") == _sidecar_sig(photo_path) else None
    floor = output.get("floor")
    if floor is None:
        return None
    conf_floor = getattr(det, "conf_floor", conf_floor)
    if floor == conf_floor:
        return boxes
    if isinstance(det, UltralyticsDetector) and not det.tiled and conf_floor > floor:
        limit = np.float32(conf_floor)
        return [b for b in boxes if np.float32(b.confidence) > limit]
    return None


_cache: dict[tuple, Detector] = {}
_cache_lock = threading.Lock()


def load_detector(model_path: str, settings_model: dict[str, Any], class_codes: list[str],
                  conf_floor: float, code_for: Callable[[str], str | None] | None = None) -> Detector:
    """Cached per model file + settings, so a second run does not reload the weights. settings_model["mode"]
    picks the mode: "tiles640" for Tiles 640, anything else (or nothing) for Whole photo."""
    mode = TILES640 if settings_model.get("mode") == TILES640 else WHOLE
    if str(model_path) == DEMO_MODEL:
        demo = DemoDetector(class_codes)
        demo.info = {**demo.info, "mode": mode}
        return demo
    p = Path(model_path)
    if not p.exists():
        raise FileNotFoundError(f"Model not found: {p}. Pick the model file with Browse.")
    key = (str(p.resolve()), p.stat().st_mtime, json.dumps(settings_model, sort_keys=True, default=str),
           round(conf_floor, 4))
    with _cache_lock:
        if key not in _cache:
            while len(_cache) >= 3:  # blade model + up to two component models
                _cache.pop(next(iter(_cache)))
            info = {**model_info(p, settings_model.get("name"), settings_model.get("version")), "mode": mode}
            if mode == TILES640:
                _cache[key] = TiledSpecDetector(p, TileParams.from_settings(settings_model),
                                                device=settings_model.get("device", "auto"), info=info,
                                                code_for=code_for)
            else:
                _cache[key] = UltralyticsDetector(
                    p, imgsz=settings_model.get("imgsz", 1024), device=settings_model.get("device", "auto"),
                    tiled=settings_model.get("tiled", False), tile_size=settings_model.get("tile_size", 1280),
                    tile_overlap=settings_model.get("tile_overlap", 0.2), conf_floor=conf_floor, info=info)
        return _cache[key]
