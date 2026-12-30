"""Upload-first flow: photos and the draft go to CompliQ before the model runs; Publish adds only the findings."""
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

from compliq_studio.cloud import Cloud, CloudError
from compliq_studio.imaging import sha256_file
from compliq_studio.ingest import IngestRequest, discard_draft, ingest_inspection
from compliq_studio.pipeline import RunError, run_inspection
from compliq_studio.review import approve_package, bulk_approve
from compliq_studio.scanner import scan_input
from compliq_studio.workspace import Workspace

from conftest import DATE, demo_request

TURBINE = {"code": "WTG-001", "name": "WTG-001 Kayathar", "site": "Kayathar", "blade_length_m": 48.5,
           "blade_serials": ["5297", "5310", "5288"], "manufacturer": "Gamesa", "model": "G97"}


def q(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def req(sample_dir, **kw):
    base = dict(input_dir=str(sample_dir), inspection_date=DATE, org_id="org-acme", org_name="Acme Wind",
                turbine=dict(TURBINE), by="SK")
    base.update(kw)
    return IngestRequest(**base)


def numbered_folder(tmp_path, names):
    side = tmp_path / "in" / "B1-SS"
    side.mkdir(parents=True)
    for n in names:
        (side / n).write_bytes(b"x")
    return tmp_path / "in"


def test_scan_warns_about_copies_and_duplicate_numbers(cfg, tmp_path):
    names = [f"BLADE1_PS-{i:02d}.png" for i in range(1, 21) if i not in (11, 12, 13, 14)]
    names += ["BLADE1_PS-09(1).png", "BLADE1_PS-09(2).png", "BLADE1_PS-10(1).png", "BLADE1_PS-17(1).png"]
    root = numbered_folder(tmp_path, names)
    loose = scan_input(root, cfg).folders["B1-SS"]
    assert loose.mode == "order" and len(loose.assignment) == 20
    assert any("look numbered" in w and "file-name order" in w for w in loose.warnings)
    strict = scan_input(root, cfg, strict=True).folders["B1-SS"]   # accepted for upload too, in name order
    assert not strict.issues and len(strict.assignment) == 20 and "09(1)" in strict.warnings[0]


def test_unnumbered_names_still_use_name_order(cfg, tmp_path):
    root = numbered_folder(tmp_path, [f"DJI_2026110410{i:04d}_{i:04d}_Z.JPG" for i in range(1, 21)])
    fm = scan_input(root, cfg, strict=True).folders["B1-SS"]
    assert fm.mode == "order" and len(fm.assignment) == 20 and not fm.issues and not fm.warnings


def test_same_photo_in_two_folders_is_accepted(cfg, sample_dir, tmp_path, fake_cloud):
    """Only folder and photo names are checked; the photos' content is not compared."""
    cs, _, db = fake_cloud
    copy = tmp_path / "copy"
    shutil.copytree(sample_dir, copy)
    for a, b in zip(sorted((copy / "B2-SS").iterdir()), sorted((copy / "B2-PS").iterdir())):
        if a.suffix.lower() == ".jpg":
            shutil.copy2(a, b)                        # B2-PS = B2-SS, as in the GDS folder
    res = ingest_inspection(req(copy), cfg, Cloud(cs))
    assert res["image_count"] == 258
    assert q(db, "SELECT status FROM inspections") == [("uploading",)]


def test_upload_first_then_model_then_publish_findings(cfg, sample_dir, fake_cloud):
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    stop, seen = threading.Event(), []

    def progress(e):
        if e.get("phase") == "images":
            seen.append(e["code"])
            if len(seen) == 30:
                stop.set()

    # 1. upload-first, interrupted, then resumed
    with pytest.raises(CloudError, match="cancelled"):
        ingest_inspection(req(sample_dir), cfg, cloud, progress=progress, cancel=stop)
    assert q(db, "SELECT COUNT(*) FROM inspections") == [(0,)]           # no draft until every photo is in R2
    assert q(db, "SELECT code, blade_length_m FROM turbines") == [("WTG-001", 48.5)]   # turbine comes first
    puts_before = app.state.r2_puts
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    assert res["image_count"] == 258 and res["images_already_there"] >= 30
    assert app.state.r2_puts - puts_before == res["images_sent"] == 258 - res["images_already_there"]
    iid, key = res["inspection_id"], res["workspace"]
    [(status, model, n_img, n_det, pkg)] = q(db, "SELECT status, model_name, image_count, detection_count, "
                                             "package_status FROM inspections WHERE id = ?", iid)
    assert (status, model, n_img, n_det, pkg) == ("uploading", "pending", 258, 0, "complete")
    assert q(db, "SELECT COUNT(*), SUM(image_key IS NOT NULL), SUM(detection_count) FROM inspection_points") == \
        [(258, 258, 0)]
    assert q(db, "SELECT distance_m, zone FROM inspection_points WHERE position_code = 'B1-SS-20'") == [(48.5, "tip")]
    assert [r[0] for r in q(db, "SELECT type FROM activity_events")] == ["inspection_uploaded"]
    ws = Workspace(cfg.output_dir, key)
    ingested = ws.read("ingest")
    assert ingested["state"] == "complete" and len(ingested["items"]) == 258

    # 2. the model runs on the originals and keeps the uploaded WebPs byte for byte
    webp = ws.webp_dir / "B1-SS-01.webp"
    before = (sha256_file(webp), webp.stat().st_mtime_ns)
    run = run_inspection(demo_request(sample_dir), cfg)
    assert run["workspace"] == key and run["detections"] > 0
    assert (sha256_file(webp), webp.stat().st_mtime_ns) == before
    assert ws.read("inspection")["inspection_id"] == iid
    assert ws.read("inspection")["cloud_target"]["org_id"] == "org-acme"

    # 3. publish sends only the findings: every image is already in R2
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    puts_before = app.state.r2_puts
    out = cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", "2026-11-04T12:00:00Z")
    assert out["from_draft"] and out["images_sent"] == 0 and out["images_already_there"] == 258
    assert app.state.r2_puts == puts_before
    [(status, model, n_det)] = q(db, "SELECT status, model_name, detection_count FROM inspections")
    assert status == "published" and model == "demo-sample-truth" and n_det == run["detections"]
    assert q(db, "SELECT COUNT(*) FROM detections") == [(run["detections"],)]
    assert q(db, "SELECT COUNT(*) FROM inspection_points") == [(258,)]
    assert [r[0] for r in q(db, "SELECT type FROM activity_events ORDER BY id")] == ["inspection_uploaded",
                                                                                     "inspection_published"]
    # a published inspection can't be discarded as a draft, nor uploaded again as one
    with pytest.raises((RunError, CloudError), match="published"):
        discard_draft(ws, cloud, "SK")
    ws.write("upload", {"status": "published"})
    with pytest.raises(RunError, match="already published"):
        ingest_inspection(req(sample_dir), cfg, cloud)


def test_changed_photo_after_upload_is_sent_again_on_publish(cfg, sample_dir, tmp_path, fake_cloud):
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    copy = tmp_path / "copy"
    shutil.copytree(sample_dir, copy)
    res = ingest_inspection(req(copy), cfg, cloud)
    photo = sorted(p for p in (copy / "B1-SS").iterdir() if p.suffix.lower() == ".jpg")[0]
    from PIL import Image
    with Image.open(photo) as im:
        im.rotate(180).save(photo, quality=90)     # the photo is replaced after it was uploaded
    run_inspection(demo_request(copy), cfg)
    ws = Workspace(cfg.output_dir, res["workspace"])
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    out = cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    assert out["images_sent"] == 1 and out["images_already_there"] == 257


def test_discard_draft_removes_rows_and_images(cfg, sample_dir, fake_cloud):
    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    r2 = Path(db).parent / "r2" / "org" / "org-acme" / "insp" / res["inspection_id"]
    assert len(list(r2.glob("*.webp"))) == 258
    ws = Workspace(cfg.output_dir, res["workspace"])
    out = discard_draft(ws, cloud, "SK")
    assert out["discarded"] and out["images_deleted"] == 258
    assert q(db, "SELECT COUNT(*) FROM inspections") == [(0,)] and not list(r2.glob("*.webp"))
    assert q(db, "SELECT COUNT(*) FROM turbines") == [(1,)]               # the turbine stays
    assert ws.read("ingest")["state"] == "discarded"
    # uploading again after a discard starts clean and gives the same local inspection a fresh draft
    again = ingest_inspection(req(sample_dir), cfg, cloud)
    assert again["images_sent"] == 258 and q(db, "SELECT status FROM inspections") == [("uploading",)]


def test_discard_deletes_photos_first_in_parallel_and_rows_last(cfg, sample_dir, fake_cloud, monkeypatch):
    """A photo that can't be deleted keeps the draft in CompliQ (so Discard can simply run again); the stray files
    in the draft's folder go too; progress counts the photos."""
    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    iid = res["inspection_id"]
    stray = f"org/org-acme/insp/{iid}/notes.json"
    cloud.r2.put(stray, b"{}", "x", content_type="application/json")
    ws = Workspace(cfg.output_dir, res["workspace"])
    real_delete, threads = cloud.r2.delete, set()

    def flaky(key):
        threads.add(threading.get_ident())
        if key.endswith("B2-PS-07.webp"):
            raise CloudError("R2 error: timed out")
        real_delete(key)

    monkeypatch.setattr(cloud.r2, "delete", flaky)
    with pytest.raises(CloudError, match="1 of 259 photos could not be deleted"):
        discard_draft(ws, cloud, "SK")
    assert q(db, "SELECT COUNT(*) FROM inspections WHERE id = ?", iid) == [(1,)]       # the draft is still there
    assert cloud.r2.list_keys(f"org/org-acme/insp/{iid}/") == [f"org/org-acme/insp/{iid}/B2-PS-07.webp"]
    assert len(threads) > 1                                                             # deleted in parallel
    monkeypatch.setattr(cloud.r2, "delete", real_delete)
    events = []
    out = discard_draft(ws, cloud, "SK", progress=events.append)
    assert out["discarded"] and out["images_deleted"] == 1
    assert q(db, "SELECT COUNT(*) FROM inspections WHERE id = ?", iid) == [(0,)]
    assert any(e.get("message") == "Deleting photos 1 of 1" for e in events)
    assert events[-1]["phase"] == "database" and all(e.get("workspace") == ws.key for e in events)


def test_leftovers_lists_and_removes_folders_without_an_inspection(cfg, sample_dir, fake_cloud):
    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    cloud.r2.put("org/org-acme/insp/01ORPHAN/B1-SS-P01.webp", b"x" * 10, "x")
    cloud.r2.put("org/org-acme/insp/01ORPHAN/B1-SS-P02.webp", b"x" * 10, "x")
    rows = cloud.leftovers("org-acme")
    assert [r["inspection_id"] for r in rows] == ["01ORPHAN"] and rows[0]["photos"] == 2   # the draft is not listed
    assert rows[0]["recent"]                                       # just written: may be an upload still running
    with pytest.raises(CloudError, match="less than an hour ago"):
        cloud.remove_leftovers("org-acme", "01ORPHAN", "SK")
    with pytest.raises(CloudError, match="is in CompliQ"):
        cloud.remove_leftovers("org-acme", res["inspection_id"], "SK", force=True)
    assert cloud.remove_leftovers("org-acme", "01ORPHAN", "SK", force=True)["images_deleted"] == 2
    assert cloud.leftovers("org-acme") == []
    assert q(db, "SELECT COUNT(*) FROM activity_events WHERE type = 'leftover_photos_removed'") == [(1,)]


def test_discard_hides_the_draft_first_so_a_publish_meanwhile_cannot_be_wiped(cfg, sample_dir, fake_cloud):
    """Discard flips the draft to 'failed' before it deletes a photo: a publish after that is refused (nothing is
    published with photos missing), a stopped discard still shows as an unfinished upload and can be repeated, and
    a published inspection is never deleted by a discard."""
    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    iid, ws = res["inspection_id"], Workspace(cfg.output_dir, res["workspace"])
    run_inspection(demo_request(sample_dir), cfg)
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    stop, seen = threading.Event(), []

    def progress(e):
        if e.get("phase") == "deleting" or e.get("done"):
            seen.append(q(db, "SELECT status FROM inspections WHERE id = ?", iid))
            if len(seen) == 20:
                stop.set()

    with pytest.raises(CloudError, match="Stopped after deleting"):
        cloud.discard_draft(iid, "SK", org_id="org-acme", progress=progress, cancel=stop)
    assert seen and all(s == [("failed",)] for s in seen)          # hidden before the first photo went
    # the half-discarded draft is still listed as an unfinished upload, so Discard can be repeated from there
    [hist] = cloud.turbine_history("org-acme", "WTG-001")
    assert hist["id"] == iid and hist["status"] == "uploading"
    [t] = [t for t in cloud.turbines("org-acme") if t["code"] == "WTG-001"]
    assert [d["id"] for d in t["drafts"]] == [iid]
    # publishing it now is refused and changes nothing
    with pytest.raises(CloudError, match="discarded"):
        cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    assert q(db, "SELECT status FROM inspections WHERE id = ?", iid) == [("failed",)]
    with pytest.raises(CloudError, match="discarded"):
        ingest_inspection(req(sample_dir), cfg, cloud)
    # repeating the discard finishes it
    out = cloud.discard_draft(iid, "SK", org_id="org-acme")
    assert out["discarded"] and out["deleted"]
    assert q(db, "SELECT COUNT(*) FROM inspections") == [(0,)]
    assert cloud.r2.list_keys(f"org/org-acme/insp/{iid}/") == []


def test_a_publish_that_lands_first_is_never_deleted_by_a_discard(cfg, sample_dir, fake_cloud):
    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    iid, ws = res["inspection_id"], Workspace(cfg.output_dir, res["workspace"])
    run_inspection(demo_request(sample_dir), cfg)
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    # another laptop publishes the draft just before this one's discard gets to flip it
    assert Cloud(cs).upload(ws.package_dir, "org-acme", TURBINE, "SK", None)["status"] == "published"
    with pytest.raises(CloudError, match="published"):
        cloud.delete(iid, "SK", draft_only=True)
    assert q(db, "SELECT status FROM inspections WHERE id = ?", iid) == [("published",)]
    assert len(cloud.r2.list_keys(f"org/org-acme/insp/{iid}/")) == 258
    # unpublish hides it with one UPDATE before any photo is deleted
    statuses = []
    cloud.delete(iid, "SK", progress=lambda e: statuses.append(
        q(db, "SELECT status FROM inspections WHERE id = ?", iid)) if e.get("done") else None)
    assert statuses and all(s in ([("failed",)], []) for s in statuses)
    assert q(db, "SELECT COUNT(*) FROM inspections") == [(0,)]


def test_publish_of_a_draft_sends_no_head_rewrites_only_changes_and_removes_dropped_photos(cfg, sample_dir, fake_cloud):
    """A new inspection ID is uploaded without asking R2 first; publishing the draft finds the photos with one
    listing, keeps the draft's point rows (updating them in place) and removes a photo dropped in review."""
    from compliq_studio.review import apply_action

    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    assert app.state.r2_heads == 0 and res["images_sent"] == 258
    iid, key = res["inspection_id"], res["workspace"]
    ids_before = dict(q(db, "SELECT position_code, id FROM inspection_points WHERE inspection_id = ?", iid))
    run_inspection(demo_request(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, key)
    apply_action(ws, cfg, "B1-SS-02", "fail", by="SK", reason="blurred")
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    puts = app.state.r2_puts
    out = cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    assert out["from_draft"] and out["images_sent"] == 0 and out["images_already_there"] == 257
    assert app.state.r2_heads == 0 and app.state.r2_puts == puts
    assert dict(q(db, "SELECT position_code, id FROM inspection_points WHERE inspection_id = ?", iid)) == ids_before
    assert q(db, "SELECT status, image_key, reason FROM inspection_points WHERE position_code = 'B1-SS-02'") == \
        [("failed", None, "blurred")]
    left = cloud.r2.list_keys(f"org/org-acme/insp/{iid}/")
    assert len(left) == 257 and f"org/org-acme/insp/{iid}/B1-SS-02.webp" not in left
    assert q(db, "SELECT COUNT(*) FROM inspection_points WHERE inspection_id = ? AND image_key IS NOT NULL", iid) \
        == [(257,)]


def test_batches_sent_twice_change_nothing(cfg, sample_dir, fake_cloud, monkeypatch):
    """Cloudflare may run a batch whose answer never arrives; the Studio then sends it again. Every write must
    give the same result when it runs twice."""
    from compliq_studio import cloud as cloud_mod

    cs, app, db = fake_cloud
    real = cloud_mod.D1._post

    def twice(self, body):
        real(self, body)
        return real(self, body)

    monkeypatch.setattr(cloud_mod.D1, "_post", twice)
    cloud = Cloud(cs)
    res = ingest_inspection(req(sample_dir), cfg, cloud)
    iid = res["inspection_id"]
    assert q(db, "SELECT COUNT(*) FROM inspection_points WHERE inspection_id = ?", iid) == [(258,)]
    assert q(db, "SELECT code FROM turbines") == [("WTG-001",)] and q(db, "SELECT COUNT(*) FROM blades") == [(3,)]
    run = run_inspection(demo_request(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, res["workspace"])
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    out = cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    assert out["status"] == "published"
    assert q(db, "SELECT COUNT(*) FROM detections") == [(run["detections"],)]
    assert q(db, "SELECT COUNT(*) FROM inspection_points") == [(258,)]
    assert [r[0] for r in q(db, "SELECT type FROM activity_events ORDER BY id")] == ["inspection_uploaded",
                                                                                     "inspection_published"]
    cloud.delete(iid, "SK")
    assert q(db, "SELECT COUNT(*) FROM inspections") == [(0,)]
    assert [r[0] for r in q(db, "SELECT type FROM activity_events ORDER BY id")] == [
        "inspection_uploaded", "inspection_published", "inspection_deleted"]



def run_sql(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        con.execute(sql, args)
        con.commit()
    finally:
        con.close()


def approved_draft(cfg, sample_dir, cloud, drop=None):
    """An upload-first draft whose model run is approved, ready to publish. drop: a point the reviewer fails."""
    from compliq_studio.review import apply_action

    res = ingest_inspection(req(sample_dir), cfg, cloud)
    ws = Workspace(cfg.output_dir, res["workspace"])
    run = run_inspection(demo_request(sample_dir), cfg)
    if drop:
        apply_action(ws, cfg, drop, "fail", by="SK", reason="blurred")
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    return res["inspection_id"], ws, run


def test_a_publish_that_loses_the_race_after_its_claim_writes_nothing(cfg, sample_dir, fake_cloud, monkeypatch):
    """This laptop claims the draft, then another laptop publishes it first: this run must not rewrite the
    published points or add findings to them, and it reports 'Already published'."""
    from compliq_studio import cloud as cloud_mod

    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    iid, ws, run = approved_draft(cfg, sample_dir, cloud)
    assert run["detections"] > 0
    real = cloud_mod.D1.query

    def query(self, sql, params=()):
        out = real(self, sql, params)
        if sql.lstrip().startswith("UPDATE inspections SET org_id") and out:   # just after this run's claim
            run_sql(db, "UPDATE inspection_points SET reason = 'other laptop' WHERE inspection_id = ?", iid)
            run_sql(db, "UPDATE inspections SET status = 'published', published_at = '2026-01-01T00:00:00.000Z' "
                        "WHERE id = ?", iid)
        return out

    monkeypatch.setattr(cloud_mod.D1, "query", query)
    out = cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    assert out["already_published"]
    assert q(db, "SELECT COUNT(*) FROM detections WHERE inspection_id = ?", iid) == [(0,)]
    assert q(db, "SELECT DISTINCT reason FROM inspection_points WHERE inspection_id = ?", iid) == [("other laptop",)]
    assert q(db, "SELECT status, published_at FROM inspections WHERE id = ?", iid) == \
        [("published", "2026-01-01T00:00:00.000Z")]
    assert q(db, "SELECT COUNT(*) FROM activity_events WHERE type = 'inspection_published'") == [(0,)]
    assert len(cloud.r2.list_keys(f"org/org-acme/insp/{iid}/")) == 258


def test_a_draft_rewrite_reports_a_publish_that_happened_meanwhile(cfg, sample_dir, fake_cloud, monkeypatch):
    """Uploading the photos again while another laptop publishes the draft: no point is written into the
    published inspection and the upload says it is published instead of succeeding."""
    from compliq_studio import cloud as cloud_mod

    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    iid = ingest_inspection(req(sample_dir), cfg, cloud)["inspection_id"]
    run_sql(db, "DELETE FROM inspection_points WHERE inspection_id = ? AND position_code = 'B1-SS-02'", iid)
    real = cloud_mod.D1.query

    def query(self, sql, params=()):
        out = real(self, sql, params)
        if sql.lstrip().startswith("UPDATE inspections SET turbine_id") and out:   # just after the draft's claim
            run_sql(db, "UPDATE inspections SET status = 'published', published_at = '2026-01-01T00:00:00.000Z' "
                        "WHERE id = ?", iid)
        return out

    monkeypatch.setattr(cloud_mod.D1, "query", query)
    with pytest.raises(CloudError, match="already published"):
        ingest_inspection(req(sample_dir), cfg, cloud)
    assert q(db, "SELECT COUNT(*) FROM inspection_points WHERE inspection_id = ?", iid) == [(257,)]


def test_a_dropped_photo_that_the_published_rows_still_use_is_kept(cfg, sample_dir, fake_cloud, monkeypatch):
    """This package dropped B1-SS-02, but another laptop wrote it back as inspected before this run published:
    the photo the published point shows must stay in R2."""
    from compliq_studio import cloud as cloud_mod

    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    iid, ws, _ = approved_draft(cfg, sample_dir, cloud, drop="B1-SS-02")
    photo = f"org/org-acme/insp/{iid}/B1-SS-02.webp"
    real = cloud_mod.D1.batch

    def batch(self, statements):
        if any("'inspection_published'" in sql for sql, _ in statements):   # the other laptop's rows land first
            run_sql(db, "UPDATE inspection_points SET status = 'inspected', reason = NULL, image_key = ? "
                        "WHERE inspection_id = ? AND position_code = 'B1-SS-02'", photo, iid)
        return real(self, statements)

    monkeypatch.setattr(cloud_mod.D1, "batch", batch)
    out = cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)
    assert out["status"] == "published" and not out.get("already_published")
    assert photo in cloud.r2.list_keys(f"org/org-acme/insp/{iid}/")
