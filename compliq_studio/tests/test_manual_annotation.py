"""Manual annotation in review: drawing a missing box with a class, changing the class of a box the model
named wrongly, removing / undoing those edits, and publishing them (D1 detections.source = 'reviewer')."""
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from compliq_studio.cloud import Cloud
from compliq_studio.package import kept_detections
from compliq_studio.review import apply_action, approve_package, bulk_approve, sync_review
from compliq_studio.workspace import Workspace

TURBINE = {"code": "WTG-001", "name": "WTG-001 Kayathar", "site": "Kayathar", "state": "Tamil Nadu",
           "blade_length_m": 48.5, "blade_serials": ["5297", "5310", "5288"], "manufacturer": "Gamesa", "model": "G97"}
BOX = {"x_min": 0.10, "y_min": 0.20, "x_max": 0.30, "y_max": 0.35}


def points_json(ws):
    doc = json.loads((ws.package_dir / "points.json").read_text())
    return {p["position_code"]: p for p in doc["points"]}


def first_with_findings(ws):
    items = ws.read("run")["items"]
    return next(c for c, it in items.items() if it.get("detections") and it.get("group") == "blade")


def test_draw_relabel_remove(demo_run):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    code = first_with_findings(ws)
    item = ws.read("run")["items"][code]
    model_det = item["detections"][0]
    n_model = len(item["detections"])
    new_cls = next(c for c in cfg.classes if c != model_det["class"])

    # draw a box by hand
    view = apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack", bbox=BOX)
    manual = [d for d in view["detections"] if d["manual"]]
    assert len(manual) == 1 and manual[0]["class"] == "crack" and manual[0]["confidence"] == 1.0
    lo, hi = cfg.classes["crack"].cat_min, cfg.classes["crack"].cat_max
    assert lo <= manual[0]["severity_suggested"] <= hi and manual[0]["severity_reason"].startswith("drawn by reviewer")
    assert view["kept_count"] == n_model + 1
    pkg = points_json(ws)[code]["detections"]
    drawn = [d for d in pkg if d.get("source") == "reviewer"]
    assert len(drawn) == 1 and drawn[0]["bbox"] == BOX and "by" not in drawn[0]
    assert all("source" not in d for d in pkg if d is not drawn[0])     # model boxes unchanged in the package

    # change the class of the model's box
    view = apply_action(ws, cfg, code, "relabel_detection", by="SK", detection_id=model_det["detection_id"], cls=new_cls)
    d = next(x for x in view["detections"] if x["detection_id"] == model_det["detection_id"])
    assert d["class"] == new_cls and d["relabeled_from"] == model_det["class"]
    assert d["severity_reason"].startswith("class set by reviewer")
    assert cfg.classes[new_cls].cat_min <= d["severity_suggested"] <= cfg.classes[new_cls].cat_max
    pkg = {x["detection_id"]: x for x in points_json(ws)[code]["detections"]}
    assert pkg[model_det["detection_id"]]["class"] == new_cls
    assert ws.read("run")["items"][code]["detections"][0]["class"] == model_det["class"]   # run results untouched

    # change the hand-drawn box's class, then set the model box back to the model's class
    did = manual[0]["detection_id"]
    view = apply_action(ws, cfg, code, "relabel_detection", by="SK", detection_id=did, cls="delamination")
    assert next(x for x in view["detections"] if x["detection_id"] == did)["class"] == "delamination"
    view = apply_action(ws, cfg, code, "relabel_detection", by="SK", detection_id=model_det["detection_id"],
                        cls=model_det["class"])
    d = next(x for x in view["detections"] if x["detection_id"] == model_det["detection_id"])
    assert d["class"] == model_det["class"] and d["relabeled_from"] is None

    # a removed model box with a class change does not come back; removing a drawn box deletes it
    apply_action(ws, cfg, code, "remove_detection", by="SK", detection_id=did)
    view = apply_action(ws, cfg, code, "remove_detection", by="SK", detection_id=model_det["detection_id"])
    assert view["kept_count"] == n_model - 1 and not any(x["manual"] for x in view["detections"])
    assert model_det["detection_id"] not in {x["detection_id"] for x in points_json(ws)[code]["detections"]}

    # bad input
    with pytest.raises(ValueError, match="unknown class"):
        apply_action(ws, cfg, code, "add_detection", by="SK", cls="nope", bbox=BOX)
    with pytest.raises(ValueError, match="too small"):
        apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack",
                     bbox={"x_min": 0.5, "y_min": 0.5, "x_max": 0.501, "y_max": 0.6})
    with pytest.raises(ValueError, match="draw a box"):
        apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack", bbox=None)


def test_clean_photo_can_get_a_box_and_keeps_it_after_a_rerun(demo_run):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    items = ws.read("run")["items"]
    clean = next(c for c, it in items.items() if it.get("status") == "inspected" and not it.get("detections")
                 and it.get("group") == "blade")
    apply_action(ws, cfg, clean, "add_detection", by="SK", cls="leading_edge_erosion", bbox=BOX)
    assert len(points_json(ws)[clean]["detections"]) == 1
    # a re-run resets the photo's review, but the hand-drawn box stays
    sync_review(ws, items, {})
    rp = ws.read("review")["points"][clean]
    assert rp["state"] == "pending" and len(kept_detections(items[clean], rp)) == 1


def test_not_analysed_or_unusable_photo_cannot_be_edited(demo_run):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    code = first_with_findings(ws)
    apply_action(ws, cfg, code, "fail", by="SK", reason="blurred")
    with pytest.raises(ValueError, match="restore the photo"):
        apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack", bbox=BOX)


def test_drawn_box_is_published_as_reviewer(demo_run, fake_cloud):
    cfg, key, _ = demo_run
    cs, app, db = fake_cloud
    ws = Workspace(cfg.output_dir, key)
    code = first_with_findings(ws)
    view = apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack", bbox=BOX)
    did = next(d["detection_id"] for d in view["detections"] if d["manual"])
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    Cloud(cs).upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    con = sqlite3.connect(db)
    rows = con.execute("SELECT source, class, confidence FROM detections WHERE id = ?", (did,)).fetchall()
    others = con.execute("SELECT DISTINCT source FROM detections WHERE id != ?", (did,)).fetchall()
    con.close()
    assert rows == [("reviewer", "crack", 1.0)] and others == [("model",)]


def test_approved_findings_are_published_as_reviewed(demo_run, fake_cloud):
    """The package is approved in review, so its findings arrive reviewed: the reviewer's CAT in severity, the
    model's CAT in severity_suggested, 'corrected' where the reviewer changed the class (T19)."""
    from compliq_studio.cloud import _review_columns
    cfg, key, _ = demo_run
    cs, app, db = fake_cloud
    ws = Workspace(cfg.output_dir, key)
    code = first_with_findings(ws)
    model_det = ws.read("run")["items"][code]["detections"][0]
    new_cls = next(c for c in cfg.classes if c != model_det["class"])
    apply_action(ws, cfg, code, "relabel_detection", by="SK", detection_id=model_det["detection_id"], cls=new_cls)
    drawn = next(d["detection_id"] for d in apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack",
                                                         bbox=BOX)["detections"] if d["manual"])
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    pkg = {d["detection_id"]: d for p in points_json(ws).values() for d in p["detections"]}
    Cloud(cs).upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    con = sqlite3.connect(db)
    rows = {r[0]: r[1:] for r in con.execute(
        "SELECT id, class, severity, severity_suggested, review_status FROM detections")}
    con.close()
    relabeled = pkg[model_det["detection_id"]]
    assert rows[model_det["detection_id"]] == (new_cls, relabeled["severity_suggested"],
                                               model_det["severity_suggested"], "corrected")
    assert rows[drawn] == ("crack", pkg[drawn]["severity_suggested"], pkg[drawn]["severity_suggested"], "confirmed")
    others = [rows[i] for i in pkg if i not in (model_det["detection_id"], drawn)]
    assert others and all(r[3] == "confirmed" and r[1] == r[2] for r in others)
    # a package built by an older Studio (no model_class) is published as before: suggested CAT only, pending
    old = {k: v for k, v in relabeled.items() if k not in ("model_class", "model_severity")}
    assert _review_columns(old) == (relabeled["severity_suggested"], None, "pending")


def test_review_api_accepts_class_and_box(demo_run, monkeypatch):
    from compliq_studio.app import server
    cfg, key, _ = demo_run
    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    c = TestClient(server.create_app(), base_url="http://localhost")
    ws = Workspace(cfg.output_dir, key)
    code = first_with_findings(ws)
    det = ws.read("run")["items"][code]["detections"][0]
    other = next(k for k in cfg.classes if k != det["class"])
    H = {"X-Studio": "1"}
    r = c.post(f"/api/inspections/{key}/review", headers=H,
               json={"code": code, "action": "add_detection", "by": "SK", "class": "crack", "bbox": BOX})
    assert r.status_code == 200, r.text
    assert any(d["manual"] and d["class"] == "crack" for d in r.json()["point"]["detections"])
    r = c.post(f"/api/inspections/{key}/review", headers=H,
               json={"code": code, "action": "relabel_detection", "by": "SK", "detection_id": det["detection_id"],
                     "class": other})
    assert r.status_code == 200 and r.json()["point"]["detections"][0]["class"] == other
    r = c.post(f"/api/inspections/{key}/review", headers=H,
               json={"code": code, "action": "add_detection", "by": "SK", "class": "crack"})
    assert r.status_code == 400 and "draw a box" in r.text
    # the summary counts the drawn box
    pts = {p["code"]: p for p in c.get(f"/api/inspections/{key}").json()["points"]}
    assert pts[code]["count"] == len(ws.read("run")["items"][code]["detections"]) + 1
