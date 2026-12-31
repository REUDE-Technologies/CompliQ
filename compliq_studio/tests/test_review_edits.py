"""A review edit rebuilds only the edited photo's part of the package before its response and redraws the photo's
annotated QA copy after it: the package must still be exactly what a full build writes, approval must see every
saved edit, and a rebuild or redraw that fails must never leave a stale package that can be approved."""
import json
import threading

import pytest
from fastapi.testclient import TestClient

from compliq_studio import package, review
from compliq_studio.package import build_package, package_fingerprint, package_stale
from compliq_studio.review import (apply_action, approve_package, bulk_approve, flush_redraws, summary,
                                   wait_for_redraws)
from compliq_studio.workspace import Workspace

BOX = {"x_min": 0.10, "y_min": 0.20, "x_max": 0.30, "y_max": 0.35}
H = {"X-Studio": "1"}


def snapshot(ws):
    """Every byte of the package folder, plus the QA note."""
    files = {p.relative_to(ws.package_dir).as_posix(): p.read_bytes() for p in ws.package_dir.rglob("*") if p.is_file()}
    return files, ws.qa_note_path.read_bytes(), package_fingerprint(ws)


def with_findings(ws, n=1):
    items = ws.read("run")["items"]
    return [c for c, it in items.items() if it.get("detections") and it.get("group") == "blade"][:n]


def app_client(cfg, monkeypatch):
    from compliq_studio.app import server
    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    return TestClient(server.create_app(), base_url="http://localhost")


def test_edit_rebuilds_the_same_package_as_a_full_build(demo_run, monkeypatch):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    a, b = with_findings(ws, 2)
    items = ws.read("run")["items"]
    det_a, det_b = items[a]["detections"][0], items[b]["detections"][0]
    new_cls = next(c for c in cfg.classes if c != det_a["class"])
    full_builds = []
    real_build = package.build_package
    monkeypatch.setattr(package, "build_package", lambda w, c: full_builds.append(1) or real_build(w, c))
    edits = [
        (a, "remove_detection", {"detection_id": det_a["detection_id"], "note": "glare"}),
        (a, "add_detection", {"cls": "crack", "bbox": BOX}),
        (b, "relabel_detection", {"detection_id": det_b["detection_id"], "cls": new_cls}),
        (b, "fail", {"reason": "Blurred"}),                  # the photo's image leaves the package
        (a, "restore_detection", {"detection_id": det_a["detection_id"]}),
        (b, "reset", {}),                                    # and comes back
        (a, "approve", {}),                                  # no package change
    ]
    b_out = False
    for code, action, kw in edits:
        b_out = {"fail": True, "reset": False}.get(action, b_out) if code == b else b_out
        view = apply_action(ws, cfg, code, action, by="SK", **kw)
        if action == "add_detection":                        # deleting a drawn box removes it outright
            drawn = next(d["detection_id"] for d in view["detections"] if d["manual"])
            edits.append((a, "remove_detection", {"detection_id": drawn}))
        after_edit = snapshot(ws)
        assert not package_stale(ws)
        assert (f"images/{b}.webp" in after_edit[0]) != b_out
        real_build(ws, cfg)
        assert snapshot(ws) == after_edit, f"{action} on {code}"
    assert not full_builds                                   # every edit took the incremental path
    assert wait_for_redraws(ws) is None

    # after a run (WebPs may change) or with the package folder changed by hand, an edit rebuilds everything
    package.forget_package_base(ws)
    apply_action(ws, cfg, a, "remove_detection", by="SK", detection_id=det_a["detection_id"])
    assert len(full_builds) == 1
    (ws.package_dir / "manifest.json").write_text("{}")
    apply_action(ws, cfg, a, "restore_detection", by="SK", detection_id=det_a["detection_id"])
    assert len(full_builds) == 2
    after_edit = snapshot(ws)
    real_build(ws, cfg)
    assert snapshot(ws) == after_edit


def test_quick_edits_at_once_end_as_if_made_one_by_one(demo_run):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    codes = with_findings(ws, 4)
    items = ws.read("run")["items"]
    jobs = [(c, d["detection_id"]) for c in codes for d in items[c]["detections"][:2]]
    errors = []

    def remove(code, did):
        try:
            apply_action(ws, cfg, code, "remove_detection", by="SK", detection_id=did)
        except Exception as e:      # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=remove, args=job) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert wait_for_redraws(ws) is None
    points = ws.read("review")["points"]
    assert {(c, d) for c, d in jobs} == {(c, d) for c in codes for d in points[c]["removed"]}
    pkg = {p["position_code"]: p for p in json.loads((ws.package_dir / "points.json").read_text())["points"]}
    assert not {d for _, d in jobs} & {d["detection_id"] for c in codes for d in pkg[c]["detections"]}
    after = snapshot(ws)
    build_package(ws, cfg)
    assert snapshot(ws) == after
    # each annotated copy shows its photo's final review, as drawing it now would
    for c in codes:
        drawn = (ws.annotated_dir / f"{c}.jpg").read_bytes()
        review._rerender(ws, cfg, c, items[c], points[c])
        assert (ws.annotated_dir / f"{c}.jpg").read_bytes() == drawn


def test_summary_and_approval_right_after_an_edit_see_it(demo_run, monkeypatch):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    code = with_findings(ws)[0]
    det = ws.read("run")["items"][code]["detections"][0]["detection_id"]
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    release = threading.Event()
    real = review._rerender
    monkeypatch.setattr(review, "_rerender", lambda *a: release.wait(30) and real(*a))
    c = app_client(cfg, monkeypatch)
    r = c.post(f"/api/inspections/{key}/review", headers=H,
               json={"code": code, "action": "remove_detection", "by": "SK", "detection_id": det})
    assert r.status_code == 200, r.text                   # answered while the annotated copy is still drawing
    assert r.json()["review"]["approval_voided"] and not r.json()["review"]["package_approved"]
    assert det not in (ws.package_dir / "points.json").read_text()
    r = c.post(f"/api/inspections/{key}/approve", headers=H, json={"by": "SK"})
    assert r.status_code == 200 and r.json()["review"]["package_approved"]
    assert ws.read("review")["package"]["fingerprint"] == package_fingerprint(ws)
    assert det not in (ws.package_dir / "points.json").read_text()
    release.set()
    r = c.get(f"/api/inspections/{key}/image/{code}?kind=annotated")   # waits for the redraw
    assert r.status_code == 200 and r.content == (ws.annotated_dir / f"{code}.jpg").read_bytes()
    assert not (ws.read("annotate_pending") or {}).get("codes")


def test_failed_rebuild_leaves_the_package_unapproved(demo_run, monkeypatch):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    code = with_findings(ws)[0]
    det = ws.read("run")["items"][code]["detections"][0]["detection_id"]
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    fp = package_fingerprint(ws)

    def locked(*a, **k):
        raise PermissionError("points.json is open in another program")

    monkeypatch.setattr(package, "write_json_atomic", locked)
    with pytest.raises(PermissionError):
        apply_action(ws, cfg, code, "remove_detection", by="SK", detection_id=det)
    monkeypatch.undo()
    # the edit is saved, the package on disk is the approved one without it: approval is void, publishing locked
    assert det in ws.read("review")["points"][code]["removed"] and package_fingerprint(ws) == fp
    s = summary(ws)
    assert package_stale(ws) and not s["package_approved"] and s["approval_voided"]
    assert "could not be rebuilt" in ws.log_path.read_text(encoding="utf-8")
    c = app_client(cfg, monkeypatch)
    r = c.post(f"/api/inspections/{key}/publish", headers=H, json={"org_id": "o", "turbine": {"code": "WTG-001"}})
    assert r.status_code == 400 and "approve it again" in r.text
    # the next edit rebuilds the whole package; approving again works
    apply_action(ws, cfg, code, "approve", by="SK")
    assert package_stale(ws)                              # an approval click does not touch the package
    apply_action(ws, cfg, code, "add_detection", by="SK", cls="crack", bbox=BOX)
    assert not package_stale(ws) and det not in (ws.package_dir / "points.json").read_text()
    assert approve_package(ws, cfg, "SK")["package_approved"]

    # a photo restored while its WebP is missing: the rebuild fails, and so does approving
    apply_action(ws, cfg, code, "fail", by="SK", reason="Blurred")
    approve_package(ws, cfg, "SK")
    webp = ws.webp_dir / f"{code}.webp"
    kept = webp.read_bytes()
    webp.unlink()
    with pytest.raises(FileNotFoundError):
        apply_action(ws, cfg, code, "reset", by="SK")
    apply_action(ws, cfg, code, "approve", by="SK")
    assert not summary(ws)["package_approved"]
    with pytest.raises(FileNotFoundError):
        approve_package(ws, cfg, "SK")
    assert not summary(ws)["package_approved"]
    webp.write_bytes(kept)
    assert approve_package(ws, cfg, "SK")["package_approved"]


def test_failed_redraw_is_reported_and_tried_again(demo_run, monkeypatch):
    cfg, key, _ = demo_run
    ws = Workspace(cfg.output_dir, key)
    code, other = with_findings(ws, 2)
    det = ws.read("run")["items"][code]["detections"][0]["detection_id"]
    real = review._rerender

    def broken(*a):
        raise OSError("photo is unreadable")

    monkeypatch.setattr(review, "_rerender", broken)
    apply_action(ws, cfg, code, "remove_detection", by="SK", detection_id=det)
    assert "photo is unreadable" in wait_for_redraws(ws, code)
    assert ws.read("annotate_pending")["codes"] == [code]
    assert "could not redraw" in ws.log_path.read_text(encoding="utf-8")
    c = app_client(cfg, monkeypatch)
    r = c.get(f"/api/inspections/{key}/image/{code}?kind=annotated")
    assert r.status_code == 500 and "photo is unreadable" in r.text
    assert c.get(f"/api/inspections/{key}/image/{code}?kind=webp").status_code == 200
    monkeypatch.setattr(review, "_rerender", real)
    assert flush_redraws(ws, cfg, code) is None           # drawn again on the next look
    assert not ws.read("annotate_pending")["codes"]

    # a copy listed as pending when the app closed is drawn on the next look, from the saved review
    ws.write("annotate_pending", {"codes": [other]})
    (ws.annotated_dir / f"{other}.jpg").unlink()
    r = c.get(f"/api/inspections/{key}/image/{other}?kind=athumb")
    assert r.status_code == 200 and (ws.annotated_dir / f"{other}.jpg").exists()
    assert not ws.read("annotate_pending")["codes"]

    # only a model run draws the photos itself: during any other job (here a publish) the copy is still redrawn
    from compliq_studio.app import server
    job = {"state": "running", "workspace": key, "kind": "run"}
    monkeypatch.setattr(server.JobManager, "snapshot", lambda self: dict(job))
    ws.write("annotate_pending", {"codes": [other]})
    (ws.annotated_dir / f"{other}.jpg").unlink()
    c.get(f"/api/inspections/{key}/image/{other}?kind=annotated")
    assert not (ws.annotated_dir / f"{other}.jpg").exists()           # a run: only waits
    job["kind"] = "publish"
    assert c.get(f"/api/inspections/{key}/image/{other}?kind=annotated").status_code == 200
    assert (ws.annotated_dir / f"{other}.jpg").exists() and not ws.read("annotate_pending")["codes"]
    monkeypatch.undo()

    # an old error is not reported once the copy is no longer pending: dropped because the photo has no findings now
    monkeypatch.setattr(review, "_rerender", broken)
    apply_action(ws, cfg, code, "restore_detection", by="SK", detection_id=det)
    assert "photo is unreadable" in wait_for_redraws(ws, code)
    run = ws.read("run")
    saved = json.loads(json.dumps(run))
    run["items"][code]["status"] = "failed"
    ws.write("run", run)
    assert flush_redraws(ws, cfg, code) is None and not ws.read("annotate_pending")["codes"]
    ws.write("run", saved)
    assert wait_for_redraws(ws, code) is None and wait_for_redraws(ws) is None
    # ... or no longer listed at all (the list was cleared outside this app)
    apply_action(ws, cfg, code, "remove_detection", by="SK", detection_id=det)
    assert "photo is unreadable" in wait_for_redraws(ws)
    ws.write("annotate_pending", {"codes": []})
    assert wait_for_redraws(ws, code) is None and wait_for_redraws(ws) is None
