"""'Tiles 640' detection: the ML team's Overlapping Tiling Layer (spec of 1 Dec 2026), done in memory.

A photo is cut at full resolution into square tiles with overlap (640 px, 20 %, the last row and column moved back
to end at the photo edge), the model runs on every tile, each box is moved back into photo pixels, and the boxes of
one photo are reconciled in three steps, in this order:

  1. cross-tile duplicates  highest confidence first; a box is dropped when an already kept box has the same class,
                            comes from another tile and has IoU >= 0.50 with it. Boxes of one tile never remove
                            each other (the model's own NMS handled that).
  2. class conflict         a Coating & Gelcoat box with IoU >= 0.45 against a Cracks or Leading Edge Erosion box is
                            dropped; the Cracks / LEE box is kept.
  3. chain merge            same-class boxes that overlap, are nested or are <= 16 px apart are joined into their
                            enclosing box, closest pair first, until no pair is left. A join is refused when the
                            joined box would newly cover more than 25 % of a box of another class. Optional limits
                            (minimum fill, maximum side) are off by default, as in the spec.

Every dropped or merged box is kept with its reason (the audit), so nothing disappears silently.

This is built from the spec's text. Where the text leaves a detail open, the choice made here is marked
"Spec text:". The ML team's merge_close_boxes (detection/run_phase4_inference.py) is the reference to compare with.
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass, field
from typing import Any, Callable

import numpy as np

COATING = "coating_gelcoat_damage"
CONFLICT_WINNERS = ("crack", "leading_edge_erosion")
# Settings only the three clean-up steps read. The model's tile boxes do not depend on them, so a change to one of
# these reconciles the stored tile boxes again without a new model run.
CLEAN_UP_PARAMS = ("cross_tile_iou", "class_conflict_iou", "merge", "merge_max_gap_px", "merge_max_other_class_cover",
                   "merge_min_fill_ratio", "merge_max_side_px")


# ---------------------------------------------------------------- settings
@dataclass(frozen=True)
class TileParams:
    """The tiles640 section of the settings (names follow the spec's config/pipeline_params.json)."""
    tile_size: int = 640                     # tile_width / tile_height; also the model input size (no resizing)
    overlap: float = 0.20                    # overlap_ratio: stride = tile_size x (1 - overlap) = 512
    confidence: float = 0.25                 # confidence_threshold: one value for every class in this mode
    iou: float = 0.20                        # yolo_iou_threshold: NMS inside one tile
    max_det: int = 1000                      # max_detections per tile
    batch: int = 8                           # tiles per model call (the spec makes one call per tile)
    cross_tile_iou: float = 0.50             # step 1
    class_conflict_iou: float = 0.45         # step 2
    merge: bool = True                       # step 3 on / off
    merge_max_gap_px: float = 16.0
    merge_max_other_class_cover: float = 0.25
    merge_min_fill_ratio: float = 0.0        # 0 = off
    merge_max_side_px: float = 0.0           # 0 = off (960 keeps long edge chains in several boxes)

    @property
    def stride(self) -> int:
        return int(round(self.tile_size * (1 - self.overlap)))

    @classmethod
    def from_settings(cls, s: dict | None) -> "TileParams":
        s = s or {}
        d = cls()

        def get(key: str, cast: Callable[[Any], Any]) -> Any:
            v = s.get(key)
            if v in (None, ""):
                return getattr(d, key)
            try:
                return cast(v)
            except (TypeError, ValueError):
                raise ValueError(f"tiles640.{key} must be a number, not {v!r}") from None

        def flag(key: str) -> bool:
            v = s.get(key)
            if v in (None, ""):
                return getattr(d, key)
            return v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")

        p = cls(tile_size=get("tile_size", int), overlap=get("overlap", float), confidence=get("confidence", float),
                iou=get("iou", float), max_det=get("max_det", int), batch=get("batch", int),
                cross_tile_iou=get("cross_tile_iou", float), class_conflict_iou=get("class_conflict_iou", float),
                merge=flag("merge"), merge_max_gap_px=get("merge_max_gap_px", float),
                merge_max_other_class_cover=get("merge_max_other_class_cover", float),
                merge_min_fill_ratio=get("merge_min_fill_ratio", float),
                merge_max_side_px=get("merge_max_side_px", float))
        p.validate()
        return p

    def validate(self) -> None:
        def between(name: str, v: float, lo: float, hi: float) -> None:
            if not lo <= v <= hi:
                raise ValueError(f"tiles640.{name} must be between {lo:g} and {hi:g}")

        if self.tile_size < 32:
            raise ValueError("tiles640.tile_size must be at least 32 px")
        if not 0 <= self.overlap < 1:
            raise ValueError("tiles640.overlap must be at least 0 and below 1")
        if not 0 < self.stride <= self.tile_size:
            raise ValueError("tiles640.overlap leaves no stride between tiles")
        between("confidence", self.confidence, 0.001, 1)
        between("iou", self.iou, 0, 1)
        between("cross_tile_iou", self.cross_tile_iou, 0, 1)
        between("class_conflict_iou", self.class_conflict_iou, 0, 1)
        between("merge_max_other_class_cover", self.merge_max_other_class_cover, 0, 1)
        between("merge_min_fill_ratio", self.merge_min_fill_ratio, 0, 1)
        if self.max_det < 1 or self.batch < 1:
            raise ValueError("tiles640.max_det and tiles640.batch must be at least 1")
        if self.merge_max_gap_px < 0 or self.merge_max_side_px < 0:
            raise ValueError("tiles640.merge_max_gap_px and merge_max_side_px cannot be negative")

    def public(self) -> dict[str, Any]:
        """What goes into the run record (and the re-run signature)."""
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


# ---------------------------------------------------------------- tiles
@dataclass(frozen=True)
class Tile:
    tile_id: int        # 1-based, row by row from the top-left
    row: int
    col: int
    x: int              # top-left corner in the photo
    y: int
    valid_w: int        # real pixels in the tile; below the tile size only when the photo is smaller than a tile
    valid_h: int


def axis_positions(length: int, tile: int, stride: int) -> list[int]:
    """x_k = k x S while x_k <= L - T, then L - T if it is missing. Only 0 when L <= T (that tile is padded)."""
    if length <= tile:
        return [0]
    pos = list(range(0, length - tile + 1, stride))
    if pos[-1] != length - tile:
        pos.append(length - tile)
    return pos


def tile_grid(width: int, height: int, tile: int = 640, stride: int = 512) -> list[Tile]:
    xs, ys = axis_positions(width, tile, stride), axis_positions(height, tile, stride)
    out: list[Tile] = []
    for r, y in enumerate(ys):
        for c, x in enumerate(xs):
            out.append(Tile(len(out) + 1, r, c, x, y, min(tile, width - x), min(tile, height - y)))
    return out


def cut_tile(img: np.ndarray, t: Tile, tile: int) -> np.ndarray:
    """img[y:y+T, x:x+T] at native resolution; padded by edge replication only when it is smaller than T x T."""
    crop = img[t.y:t.y + tile, t.x:t.x + tile]
    if crop.shape[0] < tile or crop.shape[1] < tile:
        crop = np.pad(crop, ((0, tile - crop.shape[0]), (0, tile - crop.shape[1]), (0, 0)), mode="edge")
    return np.ascontiguousarray(crop)


# ---------------------------------------------------------------- boxes
@dataclass
class Box:
    x1: float           # photo pixels
    y1: float
    x2: float
    y2: float
    conf: float
    cls: int            # model class id
    name: str           # model class name
    code: str | None    # one of the six CompliQ codes; None when the class is not among them
    tile_id: int
    idx: int            # position in the photo's raw list: the box's id in the audit
    parts: list[int] = field(default_factory=list)   # idx of the boxes merged into this one (step 3)

    @property
    def area(self) -> float:
        return max(0.0, self.x2 - self.x1) * max(0.0, self.y2 - self.y1)

    def xyxy(self) -> list[float]:
        return [round(float(v), 1) for v in (self.x1, self.y1, self.x2, self.y2)]


def map_to_photo(xyxy: np.ndarray, conf: np.ndarray, cls: np.ndarray, t: Tile, width: int, height: int,
                 names: dict[int, str], code_of: dict[int, str | None], start_idx: int) -> list[Box]:
    """Tile pixels -> photo pixels: drop a box whose centre lies in padding, add the tile offset, clip to the
    photo, drop it if it became empty."""
    out: list[Box] = []
    for (x1, y1, x2, y2), s, c in zip(np.asarray(xyxy, dtype=float), np.asarray(conf, dtype=float),
                                      np.asarray(cls).astype(int)):
        if (x1 + x2) / 2 >= t.valid_w or (y1 + y2) / 2 >= t.valid_h:
            continue
        bx1, bx2 = float(min(max(x1 + t.x, 0.0), width)), float(min(max(x2 + t.x, 0.0), width))
        by1, by2 = float(min(max(y1 + t.y, 0.0), height)), float(min(max(y2 + t.y, 0.0), height))
        if bx2 <= bx1 or by2 <= by1:
            continue
        c = int(c)
        out.append(Box(bx1, by1, bx2, by2, float(s), c, names.get(c, str(c)), code_of.get(c), t.tile_id,
                       start_idx + len(out)))
    return out


def _inter(a: Box, b: Box) -> float:
    w = min(a.x2, b.x2) - max(a.x1, b.x1)
    h = min(a.y2, b.y2) - max(a.y1, b.y1)
    return w * h if w > 0 and h > 0 else 0.0


def _inter3(a: Box, b: Box, c: Box) -> float:
    w = min(a.x2, b.x2, c.x2) - max(a.x1, b.x1, c.x1)
    h = min(a.y2, b.y2, c.y2) - max(a.y1, b.y1, c.y1)
    return w * h if w > 0 and h > 0 else 0.0


def iou(a: Box, b: Box) -> float:
    i = _inter(a, b)
    u = a.area + b.area - i
    return i / u if u > 0 else 0.0


def gap(a: Box, b: Box) -> float:
    """Spec text: "<= 16 px apart". Measured here as the shortest distance between the two rectangles:
    0 when they touch, overlap or one holds the other."""
    dx = max(0.0, max(a.x1, b.x1) - min(a.x2, b.x2))
    dy = max(0.0, max(a.y1, b.y1) - min(a.y2, b.y2))
    return math.hypot(dx, dy)


def _enclose(a: Box, b: Box) -> Box:
    hi, lo = (a, b) if (a.conf, -a.idx) >= (b.conf, -b.idx) else (b, a)
    return Box(min(a.x1, b.x1), min(a.y1, b.y1), max(a.x2, b.x2), max(a.y2, b.y2), hi.conf, hi.cls, hi.name,
               hi.code, hi.tile_id, hi.idx, hi.parts + [lo.idx] + lo.parts)


def _entry(b: Box, reason: str, by: Box | None) -> dict[str, Any]:
    e: dict[str, Any] = {"idx": b.idx, "class": b.name, "code": b.code, "confidence": round(b.conf, 4),
                         "tile_id": b.tile_id, "bbox": b.xyxy(), "reason": reason}
    if by is not None:
        e["by"] = {"idx": by.idx, "class": by.name, "confidence": round(by.conf, 4), "bbox": by.xyxy()}
    return e


# Up to this many boxes the plain loops are quicker than setting up the arrays that narrow the search
_FEW = 48


def _coords(boxes: list[Box]) -> np.ndarray:
    rows = [[float(b.x1), float(b.y1), float(b.x2), float(b.y2)] for b in boxes]
    return np.array(rows, dtype=np.float64).reshape(-1, 4)


def _overlapping(xy: np.ndarray, b: Box) -> np.ndarray:
    """Which rows of xy share some area with b. Only narrows the search: a box that shares none has IoU 0, and the
    boxes left are still compared with iou() itself, so the result is the one the plain loop gives."""
    return ((np.minimum(xy[:, 2], b.x2) > np.maximum(xy[:, 0], b.x1))
            & (np.minimum(xy[:, 3], b.y2) > np.maximum(xy[:, 1], b.y1)))


# ---------------------------------------------------------------- the three steps
def reconcile_duplicates(boxes: list[Box], iou_thr: float) -> tuple[list[Box], list[dict]]:
    """Step 1. Highest confidence first; dropped when a kept box has the same class, another tile and IoU >= thr."""
    order = sorted(boxes, key=lambda x: (-x.conf, x.idx))
    kept: list[Box] = []
    dropped: list[dict] = []
    if len(order) <= _FEW:
        for b in order:
            hit = next((k for k in kept if k.cls == b.cls and k.tile_id != b.tile_id and iou(k, b) >= iou_thr), None)
            if hit is None:
                kept.append(b)
            else:
                dropped.append(_entry(b, "duplicate", hit))
        return kept, dropped
    xy = _coords(order)
    cls = np.array([b.cls for b in order], dtype=np.int64)
    tile = np.array([b.tile_id for b in order], dtype=np.int64)
    kept_at = np.empty(len(order), dtype=np.intp)   # positions in `order` of the kept boxes, in the order kept
    n_kept = 0
    for i, b in enumerate(order):
        hit = None
        if n_kept:
            ks = kept_at[:n_kept]
            near = (cls[ks] == b.cls) & (tile[ks] != b.tile_id)
            if iou_thr > 0:
                near &= _overlapping(xy[ks], b)
            hit = next((order[j] for j in ks[near] if iou(order[j], b) >= iou_thr), None)
        if hit is None:
            kept.append(b)
            kept_at[n_kept] = i
            n_kept += 1
        else:
            dropped.append(_entry(b, "duplicate", hit))
    return kept, dropped


def resolve_class_conflicts(boxes: list[Box], iou_thr: float) -> tuple[list[Box], list[dict]]:
    """Step 2. A Coating & Gelcoat box with IoU >= thr against a Cracks or Leading Edge Erosion box is dropped."""
    winners = [b for b in boxes if b.code in CONFLICT_WINNERS]
    wxy = _coords(winners) if len(winners) > _FEW and iou_thr > 0 else None
    kept: list[Box] = []
    dropped: list[dict] = []
    for b in boxes:
        if b.code == COATING and winners:
            # winners that share no area have IoU 0: with a threshold above 0 they can neither win nor drop the box
            near = winners if wxy is None else [winners[j] for j in np.flatnonzero(_overlapping(wxy, b))]
            if not near:
                kept.append(b)
                continue
            best = max(near, key=lambda w: (iou(w, b), w.conf))
            if iou(best, b) >= iou_thr:
                dropped.append(_entry(b, "class_conflict", best))
                continue
        kept.append(b)
    return kept, dropped


def _newly_covered_other(a: Box, b: Box, u: Box, others: list[Box], limit: float) -> Box | None:
    """Cross-class guard. Spec text: "refused if the joined box would newly cover more than 25 % of a box of
    another class". Newly covered = the part of that box inside the joined rectangle but inside neither part."""
    for o in others:
        if o.cls == a.cls or o.area <= 0:
            continue
        inside = _inter(u, o)
        if inside <= 0:
            continue
        before = _inter(a, o) + _inter(b, o) - _inter3(a, b, o)
        if (inside - before) / o.area > limit:
            return o
    return None


def merge_close_boxes(boxes: list[Box], p: TileParams) -> tuple[list[Box], list[dict]]:
    """Step 3. Same-class boxes that overlap, are nested or are <= max gap apart are joined, closest pair first
    (ties: the larger IoU, then the earlier boxes), until no pair is left. The joined box is the enclosing rectangle
    with the confidence, tile and class of its highest part; its parts are listed in `parts`."""
    alive: dict[int, Box] = {b.idx: b for b in boxes}
    order = [b.idx for b in boxes]              # keeps the caller's order for the result

    def pair_key(a: Box, b: Box) -> tuple | None:
        if a.cls != b.cls:
            return None
        g = gap(a, b)
        if g > p.merge_max_gap_px:
            return None
        lo, hi = sorted((a.idx, b.idx))
        return (g, -iou(a, b), lo, hi)

    # Candidate pairs in a heap, smallest key first: the same order as sorting them all on every pass. An entry
    # holds the version of both boxes when it was made; a box joined into another gets a new version, so the entries
    # made with its old shape are passed over when they come up.
    ver: dict[int, int] = {i: 0 for i in alive}
    heap: list[tuple[tuple, int, int]] = []

    def push(a: Box, b: Box) -> None:
        k = pair_key(a, b)
        if k is not None:
            heapq.heappush(heap, (k, ver[k[2]], ver[k[3]]))

    # With many boxes, the live boxes as arrays (one row per idx) narrow down which boxes are measured: only boxes of
    # one class whose gap could be within the limit on both axes can pair up, and only boxes the joined rectangle
    # overlaps can be newly covered by it. The boxes left are measured with gap() and _inter() themselves, as before.
    many = len(alive) > _FEW
    size = max(alive, default=-1) + 1 if many else 0
    xy = np.zeros((size, 4), dtype=np.float64)
    cls = np.full(size, -1, dtype=np.int64)
    live = np.zeros(size, dtype=bool)
    for b in alive.values() if many else ():
        xy[b.idx], cls[b.idx], live[b.idx] = (float(b.x1), float(b.y1), float(b.x2), float(b.y2)), b.cls, True
    reach = p.merge_max_gap_px * (1 + 1e-9) + 1e-9

    def within_reach(b: Box) -> list[Box]:
        if not many:
            return [o for o in alive.values() if o.idx != b.idx]
        dx = np.maximum(xy[:, 0], b.x1) - np.minimum(xy[:, 2], b.x2)
        dy = np.maximum(xy[:, 1], b.y1) - np.minimum(xy[:, 3], b.y2)
        return [alive[int(j)] for j in np.flatnonzero(live & (cls == b.cls) & (dx <= reach) & (dy <= reach))
                if int(j) != b.idx]

    def covered_others(a: Box, u: Box) -> list[Box]:
        if not many:
            return list(alive.values())
        return [alive[int(i)] for i in np.flatnonzero(live & (cls != a.cls) & _overlapping(xy, u))]

    for b in boxes:
        for o in within_reach(b):
            if o.idx > b.idx:
                push(b, o)
    merged_log: list[tuple[Box, Box]] = []      # (absorbed box as it was, the box it joined)
    while heap:
        chosen = None
        passed: list[tuple[tuple, int, int]] = []   # still candidates: they may pass once other boxes are joined
        while heap:
            entry = heapq.heappop(heap)
            k, va, vb = entry
            if ver.get(k[2]) != va or ver.get(k[3]) != vb:
                continue                              # a box of this pair has been joined since
            a, b = alive[k[2]], alive[k[3]]
            u = _enclose(a, b)
            # the size and fill limits read only the two boxes: a pair refused by one stays refused while both boxes
            # are unchanged, so it is not kept as a candidate (a box that changes is paired again)
            if p.merge_max_side_px and max(u.x2 - u.x1, u.y2 - u.y1) > p.merge_max_side_px:
                continue
            if p.merge_min_fill_ratio:
                # Spec text: "merged box must be this full" - measured as the two parts' area over the joined box
                if (a.area + b.area - _inter(a, b)) / max(u.area, 1e-9) < p.merge_min_fill_ratio:
                    continue
            if _newly_covered_other(a, b, u, covered_others(a, u), p.merge_max_other_class_cover) is not None:
                passed.append(entry)
                continue
            chosen = (a, b, u)
            break
        if chosen is None:
            break
        a, b, u = chosen
        lo = b if u.idx == a.idx else a
        merged_log.append((lo, u))
        for gone in (a.idx, b.idx):
            alive.pop(gone, None)
            ver[gone] = ver.get(gone, 0) + 1
            if many:
                live[gone] = False
        for entry in passed:
            heapq.heappush(heap, entry)
        for o in within_reach(u):
            push(u, o)
        alive[u.idx] = u
        if many:
            xy[u.idx], live[u.idx] = (float(u.x1), float(u.y1), float(u.x2), float(u.y2)), True
    # each absorbed box points at the box it ended up in
    final_of = {}
    for b in alive.values():
        for part in b.parts:
            final_of[part] = b
    dropped = [_entry(lo, "merged", final_of.get(lo.idx, into)) for lo, into in merged_log]
    kept = [alive[i] for i in order if i in alive]
    return kept, dropped


def reconcile(boxes: list[Box], p: TileParams) -> tuple[list[Box], list[dict], dict[str, int]]:
    """The three steps in the spec's order. Returns (kept boxes, removed boxes with reasons, counts)."""
    kept, d1 = reconcile_duplicates(boxes, p.cross_tile_iou)
    kept, d2 = resolve_class_conflicts(kept, p.class_conflict_iou)
    d3: list[dict] = []
    if p.merge:
        kept, d3 = merge_close_boxes(kept, p)
    return kept, d1 + d2 + d3, {"duplicate": len(d1), "class_conflict": len(d2), "merged": len(d3)}


__all__ = ["TileParams", "Tile", "Box", "CLEAN_UP_PARAMS", "axis_positions", "tile_grid", "cut_tile", "map_to_photo",
           "iou", "gap", "reconcile_duplicates", "resolve_class_conflicts", "merge_close_boxes", "reconcile"]
