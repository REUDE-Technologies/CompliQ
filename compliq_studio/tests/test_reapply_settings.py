"""A settings change that does not touch the model (a class threshold, a severity rule, the class map, the camera
values, an export setting, Tiles 640's clean-up) is applied to the model output stored per photo, without running the
model again; WebPs are re-encoded only when an export setting changed. Every result must be exactly what a fresh run
with the new settings gives."""
import json
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest

from compliq_studio import detector, pipeline
from compliq_studio.pipeline import run_inspection
from compliq_studio.sample import SAMPLE_CAMERA
from compliq_studio.scheme import is_ulid
from compliq_studio.selection import save_selection
from compliq_studio.workspace import Workspace

from conftest import demo_request
from test_mode_switch import FixedYOLO
from test_tiling import NAMES

# three blade sides (a trailing edge split at B1-TE-07, an unknown "bird" at B2-LE-09, blade 3 without laser range)
# and the components keep the runs short
KEEP = ("B1-TE", "B2-LE", "B3-SS")
NOT_FILMED = {f"B{b}-{s}": {"not_filmed": "test"} for b in (1, 2, 3) for s in ("SS", "LE", "PS", "TE")
              if f"B{b}-{s}" not in KEEP}
N = 20 * len(KEEP) + 8 + 10


def few(sample_dir, **kw):
    return demo_request(sample_dir, overrides=NOT_FILMED, **kw)

# differ between any two runs: new ids for every finding (a fresh run makes new ones too), times, and the hashes of
# the files that hold the ids
VOLATILE = {"detection_id", "processed_at", "inference_ms", "started_at", "finished_at", "created_at", "updated_at",
            "generated_at", "checked_at"}


def _clean(obj):
    if isinstance(obj, dict):
        return {k: _clean(v) for k, v in obj.items() if k not in VOLATILE}
    if isinstance(obj, list):
        return [_clean(v) for v in obj]
    return obj


def snapshot(ws):
    """Everything a run leaves behind, without what differs between any two runs."""
    run = ws.read("run")
    ids = [d["detection_id"] for it in run["items"].values() for d in it.get("detections", [])]
    assert all(is_ulid(i) for i in ids) and len(set(ids)) == len(ids)
    manifest = json.loads((ws.package_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["files"] = [f for f in manifest["files"] if f["path"] != "points.json"]     # holds the ids
    return {"items": _clean(run["items"]), "proc_sig": run["proc_sig"], "state": run["state"],
            "analysed_cache": _clean(run.get("analysed_cache") or {}),
            "webp": {f.name: f.read_bytes() for f in sorted(ws.webp_dir.iterdir())},
            "annotated": {f.name: f.read_bytes() for f in sorted(ws.annotated_dir.iterdir())},
            "images": {f.name: f.read_bytes() for f in sorted(ws.images_dir.iterdir())},
            "points": _clean(json.loads((ws.package_dir / "points.json").read_text(encoding="utf-8"))),
            "manifest": _clean(manifest), "validation": _clean(ws.read("validation"))}


def assert_same(a, b):
    assert a.keys() == b.keys()
    for k in a:
        if k in ("webp", "annotated", "images"):
            assert a[k].keys() == b[k].keys(), k
            assert [n for n in a[k] if a[k][n] != b[k][n]] == [], k
        elif k == "items":
            assert a[k].keys() == b[k].keys()
            for code in a[k]:
                assert a[k][code] == b[k][code], code
        else:
            assert a[k] == b[k], k


@pytest.fixture
def counters(monkeypatch):
    """Counts model calls (the demo model's detect), WebP exports and annotated copies drawn."""
    n = {"model": 0, "webp": 0, "annotated": 0}

    def wrap(name, fn):
        def counted(*a, **kw):
            n[name] += 1
            return fn(*a, **kw)
        return counted

    monkeypatch.setattr(detector.DemoDetector, "detect", wrap("model", detector.DemoDetector.detect))
    monkeypatch.setattr(pipeline, "export_webp", wrap("webp", pipeline.export_webp))
    monkeypatch.setattr(pipeline, "render_annotated", wrap("annotated", pipeline.render_annotated))

    def reset():
        out = dict(n)
        n.update(model=0, webp=0, annotated=0)
        return out
    return reset


def _threshold(cfg):
    # raised: drops the 0.74 Coating box of the nacelle; lowered: keeps the 0.589 split on B1-TE-07
    cfg.classes["coating_gelcoat_damage"] = replace(cfg.classes["coating_gelcoat_damage"], threshold=0.8)
    cfg.classes["trailing_edge_split"] = replace(cfg.classes["trailing_edge_split"], threshold=0.5)


def _severity(cfg):
    cfg.severity.length_steps = [{"from_mm": 0.0, "add": 0.0}]
    cfg.severity.tip_add = 2


def _class_map(cfg):
    cfg.model_name_map = {"bird": "crack", "coating_gelcoat_damage": "lightning_damage"}


CHANGES = {
    "class threshold": (_threshold, {}),
    "severity rule": (_severity, {}),
    "class map": (_class_map, {}),
    "camera values": (lambda cfg: None, {"camera": {**SAMPLE_CAMERA, "sensor_width_mm": 9.5, "distance_to_blade_m": 12}}),
    "export setting": (lambda cfg: cfg.settings["export"].update(long_edge=400, webp_quality=70), {}),
}


@pytest.mark.parametrize("change", list(CHANGES))
def test_a_settings_change_is_applied_without_the_model_and_matches_a_fresh_run(cfg, sample_dir, counters, change):
    first = run_inspection(few(sample_dir), cfg)
    assert counters() == {"model": N, "webp": N, "annotated": N}
    ws = Workspace(cfg.output_dir, first["workspace"])
    edit, req = CHANGES[change]
    edit(cfg)

    again = run_inspection(few(sample_dir, **req), cfg)
    n = counters()
    assert n["model"] == 0 and again["model_runs"] == 0 and again["replayed"] == N
    assert again["processed"] == N and again["validation_ok"], again    # the run screen counts them as before
    assert n["webp"] == (N if change == "export setting" else 0)
    assert n["annotated"] <= N and (n["annotated"] == 0 or change != "export setting")
    reapplied = snapshot(ws)

    fresh = run_inspection(few(sample_dir, fresh=True, **req), cfg)
    assert counters()["model"] == N and fresh["model_runs"] == N
    assert_same(reapplied, snapshot(ws))
    assert (again["detections"], again["not_analysed"]) == (fresh["detections"], fresh["not_analysed"])


def test_an_unchanged_photo_keeps_its_files_and_only_changed_findings_are_drawn_again(cfg, sample_dir, counters):
    first = run_inspection(few(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, first["workspace"])
    counters()
    before = ws.read("run")["items"]
    _threshold(cfg)
    run_inspection(few(sample_dir), cfg)
    after = ws.read("run")["items"]
    changed = [c for c in after if _clean(after[c].get("detections")) != _clean(before[c].get("detections"))]
    assert "B1-TE-07" in changed and len(changed) < N / 4
    assert counters() == {"model": 0, "webp": 0, "annotated": len(changed)}


def test_old_workspaces_without_stored_output_run_the_model_and_left_over_files_are_removed(cfg, sample_dir, counters):
    first = run_inspection(few(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, first["workspace"])
    assert len(list(ws.raw_dir.glob("*.json"))) == N
    for f in ws.raw_dir.iterdir():                       # as a workspace made before the store existed
        f.unlink()
    (ws.raw_dir / "B9-SS-01.json").write_text("{}", encoding="utf-8")    # a photo that is not in the folder
    (ws.raw_dir / "B1-SS-02.json").write_text("{broken", encoding="utf-8")
    counters()
    _threshold(cfg)
    again = run_inspection(few(sample_dir), cfg)
    assert counters()["model"] == N and again["model_runs"] == N and again["validation_ok"]
    assert sorted(f.name for f in ws.raw_dir.iterdir()) == sorted(f"{c}.json" for c in ws.read("run")["items"]
                                                                  if ws.read("run")["items"][c].get("source_sig"))


def test_a_changed_photo_or_truth_file_runs_the_model_again(cfg, sample_dir, counters, tmp_path):
    import os
    import shutil
    src = tmp_path / "photos"
    shutil.copytree(sample_dir, src)
    first = run_inspection(few(src), cfg)
    counters()
    sidecar = src / "B1-TE" / sorted(p.name for p in (src / "B1-TE").glob("*.truth.json"))[6]
    data = json.loads(sidecar.read_text())
    data["detections"] = []
    sidecar.write_text(json.dumps(data))
    photo = sorted((src / "B3-SS").glob("*.jpg"))[0]
    st = photo.stat()
    os.utime(photo, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))      # the photo was replaced
    _threshold(cfg)
    again = run_inspection(few(src), cfg)
    assert counters()["model"] == 2 and again["model_runs"] == 2 and again["replayed"] == N - 2
    assert Workspace(cfg.output_dir, first["workspace"]).read("run")["items"]["B1-TE-07"]["detections"] == []


def test_a_photo_selected_again_after_a_settings_change_uses_the_stored_output(cfg, sample_dir, counters):
    first = run_inspection(few(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, first["workspace"])
    left_out = ["B1-TE-07", "B2-LE-09", "NAC-01"]
    save_selection(ws, left_out, "SK")
    counters()
    second = run_inspection(few(sample_dir), cfg)
    assert counters()["model"] == 0 and second["not_analysed"] == 3 and second["processed"] == 0
    assert set(left_out) <= set(ws.read("run")["analysed_cache"])
    _class_map(cfg)                                       # the kept results no longer match the settings
    third = run_inspection(few(sample_dir), cfg)
    assert counters()["model"] == 0 and third["not_analysed"] == 3
    save_selection(ws, [], "SK")
    fourth = run_inspection(few(sample_dir), cfg)
    assert counters()["model"] == 0 and fourth["not_analysed"] == 0 and fourth["replayed"] == 3
    assert not set(left_out) & set(ws.read("run").get("analysed_cache") or {})
    reapplied = snapshot(ws)
    run_inspection(few(sample_dir, fresh=True), cfg)
    assert_same(reapplied, snapshot(ws))


def test_a_webp_written_over_since_it_was_kept_is_exported_again(cfg, sample_dir, counters):
    first = run_inspection(few(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, first["workspace"])
    left_out = ["B1-TE-07", "NAC-01"]
    export = dict(cfg.settings["export"])
    save_selection(ws, left_out, "SK")
    cfg.settings["export"].update(long_edge=400, webp_quality=70)     # the left-out WebPs are exported at this size
    run_inspection(few(sample_dir), cfg)
    counters()
    cfg.settings["export"] = export                                   # back to the size their stored output was made at
    _threshold(cfg)
    save_selection(ws, [], "SK")
    again = run_inspection(few(sample_dir), cfg)
    n = counters()
    assert (n["model"], n["webp"], again["replayed"]) == (0, N, N)         # the two left-out ones too
    reapplied = snapshot(ws)
    run_inspection(few(sample_dir, fresh=True), cfg)
    assert_same(reapplied, snapshot(ws))


def test_a_replayed_photo_that_fails_is_not_counted_as_replayed(cfg, sample_dir, monkeypatch):
    first = run_inspection(few(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, first["workspace"])
    draw = pipeline.render_annotated

    def disk_full(img, dets, labels, path, *a, **kw):
        if path.stem == "B1-TE-07":
            raise OSError("disk full")
        return draw(img, dets, labels, path, *a, **kw)
    monkeypatch.setattr(pipeline, "render_annotated", disk_full)
    _threshold(cfg)
    again = run_inspection(few(sample_dir), cfg)
    assert again["replayed"] == N - 1 and again["processed"] == N
    assert ws.read("run")["items"]["B1-TE-07"]["status"] == "failed"
    log = ws.log_path.read_text(encoding="utf-8")
    assert "B1-TE-07: " in log and "-> failed, 0 detections, - ms" in log

# ---------------------------------------------------------------- Tiles 640
class CountingYOLO(FixedYOLO):
    calls = 0

    def predict(self, tiles, **kw):
        CountingYOLO.calls += 1
        return super().predict(tiles, **kw)


def test_tiles_mode_reapplies_class_map_threshold_and_clean_up_without_the_model(cfg, sample_dir, monkeypatch, tmp_path):
    import ultralytics
    monkeypatch.setattr(ultralytics, "YOLO", CountingYOLO)
    weights = tmp_path / "C1_A_merged.pt"
    weights.write_bytes(b"stand-in weights")

    def run(**kw):
        CountingYOLO.calls = 0
        result = run_inspection(few(sample_dir, model_path=str(weights), mode="tiles640", **kw), cfg)
        return result, CountingYOLO.calls

    first, calls = run()
    ws = Workspace(cfg.output_dir, first["workspace"])
    assert calls == N and first["validation_ok"]
    assert ws.read("run")["items"]["B1-TE-01"]["tiling"]["removed"]["class_conflict"] == 1

    # Cracks counted as Delamination: the Coating box over it is no longer a class conflict and stays (thresholds
    # lowered so both boxes pass). The loaded detector keeps the class map it was loaded with, as before: the app
    # is restarted so the class conflict step uses the new one
    cfg.model_name_map = {"Cracks": "delamination"}
    detector._cache.clear()
    cfg.classes["coating_gelcoat_damage"] = replace(cfg.classes["coating_gelcoat_damage"], threshold=0.45)
    cfg.classes["delamination"] = replace(cfg.classes["delamination"], threshold=0.55)
    again, calls = run()
    assert calls == 0 and again["replayed"] == N and again["validation_ok"]
    it = ws.read("run")["items"]["B1-TE-01"]
    assert it["tiling"]["removed"]["class_conflict"] == 0
    assert sorted(d["class"] for d in it["detections"]) == ["coating_gelcoat_damage", "delamination"]
    reapplied = snapshot(ws)
    _, calls = run(fresh=True)
    assert calls == N
    assert_same(reapplied, snapshot(ws))

    cfg.settings["tiles640"]["class_conflict_iou"] = 0.99            # clean-up only
    cfg.settings["tiles640"]["merge"] = False
    _, calls = run()
    assert calls == 0
    reapplied = snapshot(ws)
    _, calls = run(fresh=True)
    assert calls == N
    assert_same(reapplied, snapshot(ws))

    cfg.settings["tiles640"]["confidence"] = 0.3                      # what the model is asked for
    _, calls = run()
    assert calls == N


# ---------------------------------------------------------------- Whole photo, a real Ultralytics detector
class _Arr:
    def __init__(self, a):
        self.a = np.asarray(a)

    def cpu(self):
        return self

    def numpy(self):
        return self.a


class FloorYOLO:
    """Stand-in whole-photo model: the same boxes on every photo, returned when their score is above `conf` (compared
    in float32, as Ultralytics does)."""
    ROWS = [[0.10, 0.10, 0.30, 0.20, 0.72, 2], [0.12, 0.10, 0.31, 0.22, 0.75, 1], [0.50, 0.50, 0.70, 0.60, 0.81, 0],
            [0.40, 0.30, 0.45, 0.40, 0.90, 5], [0.60, 0.20, 0.80, 0.30, 0.66, 3], [0.05, 0.70, 0.20, 0.90, 0.78, 4]]
    calls: list = []

    def __init__(self, path):
        self.names = dict(NAMES)

    def predict(self, source, imgsz, conf, device, verbose):
        FloorYOLO.calls.append(conf)
        rows = np.asarray(self.ROWS, dtype=np.float32)
        return [SimpleNamespace(boxes=_Boxes(rows[rows[:, 4] > np.float32(conf)]))]


class _Boxes:
    def __init__(self, rows):
        self.xyxyn, self.conf, self.cls, self.n = _Arr(rows[:, :4]), _Arr(rows[:, 4]), _Arr(rows[:, 5]), len(rows)
        self.xyxy = _Arr(rows[:, :4] * 360)                         # the old tiled mode reads pixels

    def __len__(self):
        return self.n


def test_whole_photo_floor_raised_reuses_and_floor_lowered_runs_the_model(cfg, sample_dir, monkeypatch, tmp_path):
    import ultralytics
    monkeypatch.setattr(ultralytics, "YOLO", FloorYOLO)
    weights = tmp_path / "model.pt"
    weights.write_bytes(b"stand-in weights")

    def run(**kw):
        FloorYOLO.calls = []
        result = run_inspection(few(sample_dir, model_path=str(weights), **kw), cfg)
        return result, FloorYOLO.calls

    def thresholds(**values):
        for code, thr in values.items():
            cfg.classes[code] = replace(cfg.classes[code], threshold=thr)

    first, calls = run()                                             # every class at 0.70: the floor is 0.70
    ws = Workspace(cfg.output_dir, first["workspace"])
    assert len(calls) == N and set(calls) == {0.7} and first["validation_ok"]

    thresholds(crack=0.85)                                           # above the floor: the floor stays
    again, calls = run()
    assert calls == [] and again["replayed"] == N
    reapplied = snapshot(ws)
    _, calls = run(fresh=True)
    assert len(calls) == N
    assert_same(reapplied, snapshot(ws))

    thresholds(**{c: 0.76 for c in cfg.classes})                     # the floor goes up: the stored boxes cover it
    again, calls = run()
    assert calls == [] and again["replayed"] == N
    it = ws.read("run")["items"]["B1-TE-01"]
    assert it["dropped"]["below_threshold"] == 0                     # as if the model had been asked at 0.76
    reapplied = snapshot(ws)
    _, calls = run(fresh=True)
    assert set(calls) == {0.76}
    assert_same(reapplied, snapshot(ws))

    thresholds(crack=0.5)                                            # the floor goes down: boxes never stored
    again, calls = run()
    assert len(calls) == N and set(calls) == {0.5} and again["model_runs"] == N


def test_whole_photo_tiled_runs_the_model_when_the_floor_goes_up(cfg, sample_dir, monkeypatch, tmp_path):
    # the old tiled whole-photo mode merges the tiles' boxes with its own NMS: a raised floor is not re-applied
    import ultralytics
    monkeypatch.setattr(ultralytics, "YOLO", FloorYOLO)
    cfg.settings["model"]["tiled"] = True
    weights = tmp_path / "model.pt"
    weights.write_bytes(b"stand-in weights")

    def run():
        FloorYOLO.calls = []
        return run_inspection(few(sample_dir, model_path=str(weights)), cfg), FloorYOLO.calls

    first, calls = run()
    assert calls and set(calls) == {0.7} and first["model_runs"] == N
    cfg.classes["crack"] = replace(cfg.classes["crack"], threshold=0.85)    # above the floor: the floor stays
    again, calls = run()
    assert calls == [] and again["replayed"] == N
    for code in cfg.classes:
        cfg.classes[code] = replace(cfg.classes[code], threshold=0.76)
    again, calls = run()
    assert set(calls) == {0.76} and again["model_runs"] == N and again["replayed"] == 0
