"""Class thresholds: applied in Tiles 640 too (the higher of class threshold and tile confidence), and an edited
classes.yaml is picked up by the app without a restart."""
import shutil
import time
from pathlib import Path

from fastapi.testclient import TestClient

from compliq_studio.config import load_config
from compliq_studio.detector import RawDetection
from compliq_studio.pipeline import _post_process
from compliq_studio.scanner import PlannedItem

ROOT = Path(__file__).resolve().parents[1]
H = {"X-Studio": "1"}


def _raw(cfg, conf):
    code = next(iter(cfg.classes))
    name = next((k for k, v in cfg.model_name_map.items() if v == code), code)
    return code, RawDetection(name, conf, 0.1, 0.1, 0.3, 0.2)


def test_tiles_mode_uses_the_higher_of_class_threshold_and_tile_confidence(tmp_path):
    shutil.copytree(ROOT / "config", tmp_path / "config", ignore=shutil.ignore_patterns("settings.local.yaml"))
    p = tmp_path / "config" / "classes.yaml"
    p.write_text(p.read_text(encoding="utf-8").replace("threshold: 0.30", "threshold: 0.50"), encoding="utf-8")
    cfg = load_config(tmp_path)
    code, low = _raw(cfg, 0.40)
    _, high = _raw(cfg, 0.60)
    item = PlannedItem("B1-SS-05", "blade", "B1-SS", None)
    dets, dropped = _post_process([low, high], item, cfg, 1000, 800, None, threshold=0.25)
    assert [d["confidence"] for d in dets] == [0.6] and dropped["below_threshold"] == 1
    # a class threshold below the tile confidence does not let weaker tile boxes through
    p.write_text(p.read_text(encoding="utf-8").replace("threshold: 0.50", "threshold: 0.10"), encoding="utf-8")
    cfg = load_config(tmp_path)
    _, faint = _raw(cfg, 0.20)
    dets, dropped = _post_process([faint], item, cfg, 1000, 800, None, threshold=0.25)
    assert dets == [] and dropped["below_threshold"] == 1


def test_app_rereads_classes_yaml_without_restart(tmp_path):
    from compliq_studio.app import server

    shutil.copytree(ROOT / "config", tmp_path / "config", ignore=shutil.ignore_patterns("settings.local.yaml"))
    c = TestClient(server.create_app(tmp_path), base_url="http://localhost")
    assert {v["threshold"] for v in c.get("/api/info", headers=H).json()["classes"].values()} == {0.30}
    p = tmp_path / "config" / "classes.yaml"
    time.sleep(0.01)
    p.write_text(p.read_text(encoding="utf-8").replace("threshold: 0.30", "threshold: 0.55"), encoding="utf-8")
    info = c.get("/api/info", headers=H).json()
    assert {v["threshold"] for v in info["classes"].values()} == {0.55} and info["config_error"] is None
    p.write_text("classes: {broken", encoding="utf-8")
    info = c.get("/api/info", headers=H).json()
    assert {v["threshold"] for v in info["classes"].values()} == {0.55} and "still using" in info["config_error"]
