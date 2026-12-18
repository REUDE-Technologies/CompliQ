"""Tiles 640: tile positions (the spec's worked examples), mapping back to the photo, the three clean-up steps,
and the detector end to end with a stand-in model that boxes whatever coloured marks it sees in each tile."""
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from compliq_studio.tiling import (Box, TileParams, axis_positions, cut_tile, gap, iou, map_to_photo,  # noqa: E402
                                   merge_close_boxes, reconcile, reconcile_duplicates, resolve_class_conflicts,
                                   tile_grid)

NAMES = {0: "Leading Edge Erosion", 1: "Coating & Gelcoat Damage", 2: "Cracks",
         3: "Trailing Edge Split / Debonding", 4: "Lightning Strike Damage", 5: "Delamination"}
CODES = {0: "leading_edge_erosion", 1: "coating_gelcoat_damage", 2: "crack", 3: "trailing_edge_split",
         4: "lightning_damage", 5: "delamination"}
NAME_TO_CODE = {NAMES[k]: CODES[k] for k in NAMES}
P = TileParams()


def box(x1, y1, x2, y2, conf=0.5, cls=2, tile=1, idx=0):
    return Box(float(x1), float(y1), float(x2), float(y2), conf, cls, NAMES[cls], CODES[cls], tile, idx)


# ---------------------------------------------------------------- tiles
def test_spec_worked_example_3840x2160():
    assert P.stride == 512
    assert axis_positions(3840, 640, 512) == [0, 512, 1024, 1536, 2048, 2560, 3072, 3200]
    assert axis_positions(2160, 640, 512) == [0, 512, 1024, 1520]
    grid = tile_grid(3840, 2160, 640, 512)
    assert len(grid) == 32
    assert [t.tile_id for t in grid] == list(range(1, 33))           # row by row, top-left first
    assert (grid[1].x, grid[1].y, grid[8].x, grid[8].y) == (512, 0, 0, 512)
    assert all(t.valid_w == 640 and t.valid_h == 640 for t in grid)  # no padding on normal photos
    assert 3072 + 640 - 3200 == 512 and 1024 + 640 - 1520 == 144     # the spec's edge overlaps


def test_spec_8064x4536_makes_144_tiles_with_the_spec_overlaps():
    xs, ys = axis_positions(8064, 640, 512), axis_positions(4536, 640, 512)
    assert len(tile_grid(8064, 4536, 640, 512)) == len(xs) * len(ys) == 144
    assert xs[-2] + 640 - xs[-1] == 384 and ys[-2] + 640 - ys[-1] == 328


def test_photo_smaller_than_a_tile_is_padded_by_edge_replication():
    img = np.zeros((300, 500, 3), dtype=np.uint8)
    img[:, -1] = (10, 20, 30)
    img[-1, :] = (40, 50, 60)
    (t,) = tile_grid(500, 300, 640, 512)
    assert (t.x, t.y, t.valid_w, t.valid_h) == (0, 0, 500, 300)
    tile = cut_tile(img, t, 640)
    assert tile.shape == (640, 640, 3) and tile.flags["C_CONTIGUOUS"]
    assert tuple(tile[100, 639]) == (10, 20, 30) and tuple(tile[639, 100]) == (40, 50, 60)


def test_bad_tile_settings_are_refused():
    with pytest.raises(ValueError):
        TileParams.from_settings({"overlap": 1.0})
    with pytest.raises(ValueError):
        TileParams.from_settings({"confidence": "high"})
    assert TileParams.from_settings({"merge": "false", "batch": "4"}).merge is False


# ---------------------------------------------------------------- mapping back
def test_mapping_adds_the_offset_clips_and_drops_padding_boxes():
    (t,) = [x for x in tile_grid(1000, 700, 640, 512) if x.x and x.y]          # bottom-right tile
    assert (t.x, t.y) == (360, 60)
    xyxy = np.array([[10, 20, 110, 120], [0, 5, 40, 50], [500, 500, 640, 640]], dtype=float)
    out = map_to_photo(xyxy, np.array([0.9, 0.8, 0.7]), np.array([2, 0, 1]), t, 1000, 700, NAMES, CODES, 5)
    assert [b.xyxy() for b in out] == [[370, 80, 470, 180], [360, 65, 400, 110], [860, 560, 1000, 700]]
    assert [b.idx for b in out] == [5, 6, 7] and out[0].code == "crack" and out[0].tile_id == t.tile_id
    (small,) = tile_grid(500, 300, 640, 512)
    xyxy = np.array([[480, 10, 560, 50], [400, 200, 520, 330]], dtype=float)
    out = map_to_photo(xyxy, np.array([0.9, 0.9]), np.array([2, 2]), small, 500, 300, NAMES, CODES, 0)
    assert [b.xyxy() for b in out] == [[400, 200, 500, 300]]   # centre x=520 is in the padding; the other clipped


# ---------------------------------------------------------------- the three steps
def test_step1_drops_cross_tile_duplicates_only():
    a = box(100, 100, 200, 200, 0.9, tile=1, idx=0)
    dup = box(105, 100, 205, 200, 0.6, tile=2, idx=1)          # same class, other tile, IoU 0.9
    same_tile = box(105, 100, 205, 200, 0.5, tile=1, idx=2)    # same tile: never removed here
    other_cls = box(100, 100, 200, 200, 0.5, cls=5, tile=2, idx=3)
    kept, dropped = reconcile_duplicates([dup, a, same_tile, other_cls], 0.5)
    assert [b.idx for b in kept] == [0, 2, 3]
    assert dropped[0]["idx"] == 1 and dropped[0]["reason"] == "duplicate" and dropped[0]["by"]["idx"] == 0


def test_step2_drops_coating_under_a_crack_or_erosion_box():
    crack = box(100, 100, 300, 200, 0.4, cls=2, idx=0)
    coat = box(110, 100, 300, 200, 0.8, cls=1, idx=1)          # IoU 0.95 with the crack
    coat_far = box(500, 500, 600, 600, 0.8, cls=1, idx=2)
    coat_delam = box(700, 700, 800, 800, 0.8, cls=1, idx=3)
    delam = box(700, 700, 800, 800, 0.9, cls=5, idx=4)         # only Cracks and LEE win the conflict
    kept, dropped = resolve_class_conflicts([crack, coat, coat_far, coat_delam, delam], 0.45)
    assert [b.idx for b in kept] == [0, 2, 3, 4]
    assert dropped == [{**dropped[0], "idx": 1, "reason": "class_conflict"}] and dropped[0]["by"]["idx"] == 0


def test_step3_joins_a_chain_into_its_enclosing_box():
    pieces = [box(100, 100, 300, 140, 0.5, idx=0), box(290, 110, 520, 150, 0.7, tile=2, idx=1),
              box(530, 120, 700, 160, 0.6, tile=3, idx=2)]       # 10 px gap between the last two
    lone = box(900, 100, 1000, 140, 0.9, tile=3, idx=3)          # 200 px away
    assert gap(pieces[1], pieces[2]) == 10
    kept, dropped = merge_close_boxes(pieces + [lone], P)
    assert len(kept) == 2
    joined = next(b for b in kept if b.idx == 1)                  # takes the highest part's id, conf and tile
    assert joined.xyxy() == [100, 100, 700, 160] and joined.conf == 0.7 and joined.tile_id == 2
    assert sorted(joined.parts) == [0, 2]
    assert {d["idx"] for d in dropped} == {0, 2} and all(d["reason"] == "merged" and d["by"]["idx"] == 1 for d in dropped)


def test_step3_guard_and_limits_refuse_a_join():
    a, b = box(0, 0, 100, 100, 0.9, idx=0), box(110, 400, 210, 500, 0.8, idx=1)
    assert merge_close_boxes([a, b], P)[0] == [a, b]                           # 300 px apart: no join
    near = box(110, 0, 210, 100, 0.8, idx=1)                                    # 10 px apart
    other = box(60, 120, 160, 300, 0.5, cls=5, idx=2)                           # outside the joined box
    kept, _ = merge_close_boxes([a, near, other], P)
    assert [b.idx for b in kept] == [0, 2] and kept[0].parts == [1]
    under = box(90, 20, 120, 95, 0.5, cls=5, idx=2)        # a third of it lies in the gap between the two parts
    kept, dropped = merge_close_boxes([a, near, under], P)
    assert len(kept) == 3 and dropped == []                                     # the join would newly cover it
    long = [box(i * 100, 0, i * 100 + 105, 40, 0.5, idx=i) for i in range(12)]
    capped = TileParams.from_settings({"merge_max_side_px": 960})
    kept, _ = merge_close_boxes(long, capped)
    assert len(kept) >= 2 and all(max(k.x2 - k.x1, k.y2 - k.y1) <= 960 for k in kept)
    kept, _ = merge_close_boxes(long, P)                                        # off by default: one box
    assert len(kept) == 1


def test_reconcile_runs_the_steps_in_order_and_counts_them():
    raw = [box(100, 100, 300, 140, 0.8, cls=2, tile=1, idx=0),
           box(102, 100, 300, 140, 0.6, cls=2, tile=2, idx=1),      # duplicate of 0
           box(100, 100, 300, 141, 0.7, cls=1, tile=1, idx=2),      # coating under the crack
           box(300, 100, 450, 140, 0.5, cls=2, tile=3, idx=3)]      # touches the crack: merged
    kept, removed, counts = reconcile(raw, P)
    assert counts == {"duplicate": 1, "class_conflict": 1, "merged": 1}
    assert len(kept) == 1 and kept[0].xyxy() == [100, 100, 450, 140] and len(removed) == 3
    off = TileParams.from_settings({"merge": False})
    assert reconcile(raw, off)[2] == {"duplicate": 1, "class_conflict": 1, "merged": 0}


def test_iou_helper():
    assert iou(box(0, 0, 10, 10), box(5, 0, 15, 10)) == pytest.approx(1 / 3)


# ---------------------------------------------------------------- the detector, end to end
class _Arr:
    def __init__(self, a):
        self.a = np.asarray(a)

    def cpu(self):
        return self

    def numpy(self):
        return self.a


class _Boxes:
    def __init__(self, rows):
        rows = np.asarray(rows, dtype=float).reshape(-1, 6)
        self.xyxy, self.conf, self.cls = _Arr(rows[:, :4]), _Arr(rows[:, 4]), _Arr(rows[:, 5])
        self.n = len(rows)

    def __len__(self):
        return self.n


class MarkYOLO:
    """Stand-in for ultralytics.YOLO: in each tile it boxes the pixels of each class colour it sees (BGR input).
    A mark that crosses a tile border is therefore boxed in pieces, one per tile, like a real model would."""
    COLOURS = {2: (0, 0, 255), 1: (0, 255, 0), 0: (255, 0, 0)}   # BGR: red = Cracks, green = Coating, blue = LEE
    calls: list = []

    def __init__(self, path):
        self.names = dict(NAMES)
        self.ckpt = {"train_args": {"imgsz": 640}}
        self.model = SimpleNamespace(end2end=True)
        self.predictor = None

    def predict(self, tiles, imgsz, conf, iou, max_det, device, verbose):
        MarkYOLO.calls.append({"n": len(tiles), "imgsz": imgsz, "conf": conf, "iou": iou, "max_det": max_det})
        self.predictor = SimpleNamespace(model=SimpleNamespace(end2end=False))
        out = []
        for t in tiles:
            assert t.shape == (imgsz, imgsz, 3)
            rows = []
            for cls, col in self.COLOURS.items():
                ys, xs = np.where(np.all(t == np.array(col, dtype=np.uint8), axis=2))
                if len(xs):
                    rows.append([xs.min(), ys.min(), xs.max() + 1, ys.max() + 1, 0.9 if cls else 0.6, cls])
            out.append(SimpleNamespace(boxes=_Boxes(rows) if rows else None))
        return out


@pytest.fixture
def mark_yolo(monkeypatch, tmp_path):
    import ultralytics
    MarkYOLO.calls = []
    monkeypatch.setattr(ultralytics, "YOLO", MarkYOLO)
    weights = tmp_path / "C1_A_merged.pt"
    weights.write_bytes(b"stand-in weights")
    return weights


def test_detector_puts_a_crack_across_tile_borders_back_together(mark_yolo):
    from compliq_studio.detector import TILES640, TiledSpecDetector, load_detector
    rgb = np.full((900, 1500, 3), 128, dtype=np.uint8)
    rgb[300:330, 200:1300] = (255, 0, 0)          # RGB red: a 1100 px crack across three tile columns
    rgb[600:700, 1000:1100] = (0, 0, 255)         # RGB blue: erosion near the bottom row's top edge
    settings = {**TileParams().public(), "mode": TILES640, "batch": 4}
    det = load_detector(str(mark_yolo), settings, list(CODES.values()), 0.25, NAME_TO_CODE.get)
    assert isinstance(det, TiledSpecDetector) and det.info["mode"] == TILES640
    out = det.detect(Image.fromarray(rgb))
    a = out.audit
    assert a["tiles"] == 6 and a["raw"] > 3 and a["nms_in_tiles"] is True   # 3 columns x 2 rows
    assert MarkYOLO.calls[0] == {"n": 4, "imgsz": 640, "conf": 0.25, "iou": 0.20, "max_det": 1000}
    by_cls = {d.cls_name: d for d in out}
    assert set(by_cls) == {"Cracks", "Leading Edge Erosion"} and len(out) == 2
    crack = by_cls["Cracks"]
    assert (round(crack.x0 * 1500), round(crack.y0 * 900), round(crack.x1 * 1500), round(crack.y1 * 900)) == (200, 300, 1300, 330)
    assert crack.pieces == 3 and by_cls["Leading Edge Erosion"].pieces == 2   # joined from the tiles' pieces
    assert a["raw"] == 10 and a["removed"] == {"duplicate": 5, "class_conflict": 0, "merged": 3}
    assert a["removed"]["duplicate"] + a["removed"]["merged"] == a["raw"] - a["kept"]
    assert all(s["reason"] in ("duplicate", "merged") for s in a["suppressed"])
    desc = det.describe()
    assert desc["trained_imgsz"] == 640 and desc["end2end_head"] is True and desc["nms_in_tiles"] is True
