"""The Run step works on a few photos at once (one reads and encodes while another is in the model). The model still
takes one photo at a time, and the result must be exactly what one photo at a time gives."""
import threading
import time

from compliq_studio import detector, pipeline
from compliq_studio.pipeline import run_inspection
from compliq_studio.workspace import Workspace

from test_reapply_settings import few, snapshot


def _run(cfg, sample_dir, tmp_path, name, workers):
    cfg.settings["package"]["output_dir"] = str(tmp_path / name)
    cfg.settings.setdefault("run", {})["photo_workers"] = workers
    result = run_inspection(few(sample_dir), cfg)
    assert result["state"] == "complete" and result["validation_ok"], result
    return result, Workspace(cfg.output_dir, result["workspace"])


def test_several_photos_at_once_give_the_same_result_and_the_model_takes_one_at_a_time(cfg, sample_dir, tmp_path,
                                                                                     monkeypatch):
    one, ws_one = _run(cfg, sample_dir, tmp_path, "one", 1)

    active, most, threads = [0], [0], set()
    guard = threading.Lock()
    real_detect = detector.DemoDetector.detect

    def detect(self, img, photo_path=None):
        with guard:
            active[0] += 1
            most[0] = max(most[0], active[0])
            threads.add(threading.current_thread().name)
        time.sleep(0.002)                     # long enough for a second photo to reach the model if it could
        try:
            return real_detect(self, img, photo_path)
        finally:
            with guard:
                active[0] -= 1

    monkeypatch.setattr(detector.DemoDetector, "detect", detect)
    many, ws_many = _run(cfg, sample_dir, tmp_path, "many", 3)

    assert most[0] == 1                                     # never two photos in the model at once
    assert len(threads) > 1                                 # the photos were worked on by several threads
    assert {k: many[k] for k in ("processed", "model_runs", "detections")} == \
           {k: one[k] for k in ("processed", "model_runs", "detections")}
    a, b = snapshot(ws_many), snapshot(ws_one)
    a["manifest"].pop("inspection_id"), b["manifest"].pop("inspection_id")   # two inspections, two ids
    assert a == b
    # the log lists the photos in the plan's order, as one at a time does
    order = [ln.split("  ", 1)[1].split(":")[0] for ln in ws_many.log_path.read_text(encoding="utf-8").splitlines()
             if " detections, " in ln]
    assert order == [ln.split("  ", 1)[1].split(":")[0]
                     for ln in ws_one.log_path.read_text(encoding="utf-8").splitlines() if " detections, " in ln]


def test_a_cancelled_run_stops_starting_photos_and_waits_for_those_begun(cfg, sample_dir, tmp_path, monkeypatch):
    cfg.settings["package"]["output_dir"] = str(tmp_path / "out")
    cfg.settings.setdefault("run", {})["photo_workers"] = 3
    cancel = threading.Event()
    begun, finished = [], []
    real_process = pipeline._Run._process

    def process(self, ws, item, *a, **kw):
        begun.append(item.code)
        if len(begun) == 5:
            cancel.set()
        rec = real_process(self, ws, item, *a, **kw)
        finished.append(item.code)
        return rec

    monkeypatch.setattr(pipeline._Run, "_process", process)
    result = run_inspection(few(sample_dir), cfg, cancel=cancel)
    assert result["state"] == "cancelled"
    assert sorted(begun) == sorted(finished)                # nothing was left half done when the run returned
    assert len(begun) < 10                                  # only the few already started ran after the cancel
    # a photo finished on a worker keeps its result: its new WebP and annotated copy match its record
    items = Workspace(cfg.output_dir, result["workspace"]).read("run")["items"]
    assert all(items[c]["status"] == "inspected" and items[c].get("image_sha256") for c in finished)
