"""The Whole photo / Tiles 640 switch: runs in either mode, what changes between them, and the app's API."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from compliq_studio.pipeline import RunRequest, describe_model, mode_settings, run_inspection
from compliq_studio.workspace import Workspace

from conftest import demo_request
from test_tiling import NAMES, _Boxes

H = {"X-Studio": "1"}


class FixedYOLO:
    """Stand-in tile model: in every tile, a crack, a Coating box over the crack and a faint erosion box."""
    ROWS = [[10, 10, 100, 60, 0.6, 2], [12, 10, 100, 60, 0.5, 1], [200, 200, 260, 240, 0.27, 0]]

    def __init__(self, path):
        self.names = dict(NAMES)
        self.ckpt = {"train_args": {"imgsz": 640}}
        self.model = SimpleNamespace(end2end=True)
        self.predictor = None

    def predict(self, tiles, **kw):
        self.predictor = SimpleNamespace(model=SimpleNamespace(end2end=False))
        return [SimpleNamespace(boxes=_Boxes(self.ROWS)) for _ in tiles]


@pytest.fixture
def tile_model(monkeypatch, tmp_path):
    import ultralytics
    monkeypatch.setattr(ultralytics, "YOLO", FixedYOLO)
    weights = tmp_path / "C1_A_merged.pt"
    weights.write_bytes(b"stand-in weights")
    return weights


def test_whole_photo_keeps_the_settings_it_always_had(cfg):
    """Runs made before the switch existed must still be reused: Whole photo's settings are the model section
    without the new mode key."""
    assert mode_settings(cfg, "whole") == {k: v for k, v in cfg.settings["model"].items() if k != "mode"}
    assert mode_settings(cfg, "tiles640")["mode"] == "tiles640" and mode_settings(cfg, "tiles640")["tile_size"] == 640


def test_switching_modes_reruns_the_photos_and_records_the_clean_up(cfg, sample_dir, tile_model):
    whole = run_inspection(demo_request(sample_dir), cfg)
    key = whole["workspace"]
    assert whole["processed"] == 258
    again = run_inspection(demo_request(sample_dir), cfg)
    assert again["processed"] == 0 and again["reused"] == 258                   # same mode: nothing re-run

    tiles = run_inspection(demo_request(sample_dir, model_path=str(tile_model), mode="tiles640"), cfg)
    assert tiles["workspace"] == key and tiles["processed"] == 258 and tiles["validation_ok"], tiles
    ws = Workspace(cfg.output_dir, key)
    insp = ws.read("inspection")
    assert insp["model"]["mode"] == "tiles640" and insp["component_models"]["nacelle"]["mode"] == "tiles640"
    it = ws.read("run")["items"]["B1-SS-01"]
    # one padded tile (the sample photos are 480 x 360); Coating under the crack dropped; the 0.27 erosion box
    # passes the tile confidence (0.25) but not the class threshold (0.30), which applies in Tiles 640 too
    assert it["tiling"]["tiles"] == 1 and it["tiling"]["removed"] == {"duplicate": 0, "class_conflict": 1, "merged": 0}
    assert "suppressed" not in it["tiling"]                    # kept out of run.json, in tiling/<code>.json
    removed = json.loads((ws.qa_dir / it["tiling"]["suppressed_file"]).read_text())["suppressed"]
    assert removed[0]["reason"] == "class_conflict"
    assert it["dropped"]["tiles"] == {"tiles": 1, "raw": 3, "kept": 2, "duplicate": 0, "class_conflict": 1, "merged": 0}
    assert sorted((d["class"], d["confidence"]) for d in it["detections"]) == [("crack", 0.6)]
    manifest = json.loads((ws.package_dir / "manifest.json").read_text())
    assert manifest["model_name"] == "C1_A_merged · tiles 640"
    assert manifest["components"]["nacelle"]["model_name"] == "C1_A_merged · tiles 640"
    assert run_inspection(demo_request(sample_dir, model_path=str(tile_model), mode="tiles640"), cfg)["reused"] == 258

    back = run_inspection(demo_request(sample_dir), cfg)                        # and back to Whole photo
    assert back["processed"] == 258 and "tiling" not in ws.read("run")["items"]["B1-SS-01"]
    assert not list(ws.tiling_dir.glob("*.json"))             # no result points at a removed-box list any more
    assert json.loads((ws.package_dir / "manifest.json").read_text())["model_name"] == "demo-sample-truth"


def test_tiles_mode_with_the_real_ultralytics_code(cfg, tmp_path):
    """An untrained YOLO26 model through the real predict call: tiles, NMS in a tile, mapping back, the package."""
    pytest.importorskip("ultralytics")
    import torch
    from ultralytics.nn.tasks import DetectionModel

    model = tmp_path / "models" / "C1_A_merged.pt"
    model.parent.mkdir()
    m = DetectionModel("yolo26n.yaml", nc=6, verbose=False)
    m.names = dict(NAMES)
    m.end2end = True
    torch.save({"model": m.half(), "train_args": {"imgsz": 640, "task": "detect"}}, model)
    root = tmp_path / "photos"
    (root / "B1-SS").mkdir(parents=True)
    for i in (1, 2):
        Image.new("RGB", (1300, 800), (90 + i * 40, 140, 200)).save(root / "B1-SS" / f"{i:02d}.jpg")
    cfg.settings["tiles640"].update(confidence=0.01, batch=4)                  # random weights: let low scores in
    overrides = {k: {"not_filmed": "test"} for k in
                 [f"B{b}-{s}" for b in (1, 2, 3) for s in ("SS", "LE", "PS", "TE")] if k != "B1-SS"}
    req = RunRequest(input_dir=str(root), turbine_code="WTG-002", inspection_date="2026-11-04", blade_length_m=50,
                     model_path=str(model), overrides=overrides, mode="tiles640",
                     camera={"distance_to_blade_m": 10, "focal_length_mm": 24, "sensor_width_mm": 13.2})
    result = run_inspection(req, cfg)
    assert result["validation_ok"], result["validation_errors"]
    ws = Workspace(cfg.output_dir, result["workspace"])
    it = ws.read("run")["items"]["B1-SS-01"]
    assert it["tiling"]["tiles"] == 6 and it["tiling"]["nms_in_tiles"] is True    # 3 columns x 2 rows
    assert it["tiling"]["raw"] == it["tiling"]["kept"] + sum(it["tiling"]["removed"].values())
    d = describe_model(str(model), cfg, "tiles640", str(root))
    assert d["tiles"]["trained_imgsz"] == 640 and d["tiles"]["end2end_head"] is True
    assert d["tiles"]["photo_size"] == [1300, 800] and d["tiles"]["tiles_per_photo"] == 6


def test_app_api_mode_check_settings_and_run(cfg, sample_dir, tile_model, monkeypatch):
    from compliq_studio.app import server

    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    saved = []
    monkeypatch.setattr(server, "save_local_settings", lambda updates, root=None: saved.append(updates))
    c = TestClient(server.create_app(), base_url="http://localhost")
    r = c.post("/api/model", headers=H, json={"model_path": str(tile_model), "mode": "tiles640",
                                               "input_dir": str(sample_dir)}).json()
    assert r["mode"] == "tiles640" and r["info"]["mode"] == "tiles640" and r["unknown"] == []
    assert r["tiles"]["photo_size"] == [480, 360] and r["tiles"]["tiles_per_photo"] == 1
    assert r["tiles"]["trained_imgsz"] == 640 and r["tiles"]["nms_in_tiles"] is True
    assert c.post("/api/model", headers=H, json={"model_path": "demo", "mode": "sideways"}).status_code == 400

    assert c.put("/api/settings", headers=H, json={"tiles640": {"overlap": 1.5}}).status_code == 400
    assert c.put("/api/settings", headers=H, json={"model": {"mode": "sideways"}}).status_code == 400
    assert saved == []                                                          # refused before anything was saved
    assert c.put("/api/settings", headers=H, json={"model": {"mode": "tiles640"}, "tiles640": {"batch": 4}}).status_code == 200
    assert saved == [{"model": {"mode": "tiles640"}, "tiles640": {"batch": 4}}]

    job = c.post("/api/run", headers=H, json={"input_dir": str(sample_dir), "turbine_code": "WTG-001",
                                              "inspection_date": "2026-11-04T10:30:00+05:30", "blade_length_m": 48.5,
                                              "model_path": str(tile_model), "mode": "tiles640",
                                              "schema_version": "1.0"}).json()
    for _ in range(600):
        job = c.get("/api/job").json()
        if job["state"] != "running":
            break
        time.sleep(0.2)
    assert job["state"] == "done", job
    key = job["result"]["workspace"]
    assert c.get("/api/local", params={"code": "WTG-001", "date": "2026-11-04"}).json()["mode"] == "tiles640"
    assert c.get("/api/inspections").json()[0]["model"]["mode"] == "tiles640"
    pt = c.get(f"/api/inspections/{key}/points/B1-SS-01").json()
    assert pt["dropped"]["tiles"]["class_conflict"] == 1
