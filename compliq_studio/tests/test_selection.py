"""Selective inference: choose which uploaded photos go through the model; the rest are published as
'Not analysed' (migration 0003), never as clean."""
import json
import sqlite3

import pytest

from compliq_studio.cloud import Cloud, CloudError
from compliq_studio.imaging import sha256_file
from compliq_studio.ingest import IngestRequest, ingest_inspection
from compliq_studio.pipeline import run_inspection
from compliq_studio.review import apply_action, approve_package, bulk_approve, summary
from compliq_studio.selection import excluded_codes, save_selection
from compliq_studio.workspace import Workspace

from conftest import DATE, demo_request

TURBINE = {"code": "WTG-001", "blade_length_m": 48.5, "blade_serials": ["5297", "5310", "5288"]}
B1_SS = [f"B1-SS-{i:02d}" for i in range(1, 21)]


def q(db, sql, *args):
    con = sqlite3.connect(db)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def ingest(cfg, sample_dir, cloud):
    req = IngestRequest(input_dir=str(sample_dir), inspection_date=DATE, org_id="org-acme", org_name="Acme Wind",
                        turbine=dict(TURBINE), by="SK")
    res = ingest_inspection(req, cfg, cloud)
    return Workspace(cfg.output_dir, res["workspace"])


def publish(cfg, ws, cloud):
    bulk_approve(ws, "SK", only_clean=False)
    approve_package(ws, cfg, "SK")
    return cloud.upload(ws.package_dir, "org-acme", TURBINE, "SK", None)


def test_only_selected_photos_go_through_the_model(cfg, sample_dir, fake_cloud):
    cs, _, db = fake_cloud
    cloud = Cloud(cs)
    ws = ingest(cfg, sample_dir, cloud)
    assert q(db, "SELECT analysis_status, COUNT(*) FROM inspection_points GROUP BY 1") == [("not_analysed", 258)]
    assert excluded_codes(ws) == set()                               # every photo selected by default
    save_selection(ws, B1_SS, "SK")
    uploaded = sha256_file(ws.webp_dir / "B1-SS-03.webp")
    res = run_inspection(demo_request(sample_dir), cfg)
    assert res["not_analysed"] == 20 and res["processed"] == 238 and res["skipped"] == 20
    items = ws.read("run")["items"]
    left_out = items["B1-SS-03"]
    assert left_out["analysis_status"] == "not_analysed" and left_out["detections"] == []
    assert left_out["status"] == "inspected" and left_out["image_sha256"] == uploaded
    assert (ws.annotated_dir / "B1-SS-03.jpg").exists()
    assert items["B1-LE-03"]["analysis_status"] == "analysed"
    # nothing to review on a photo that was not analysed; the package can still be approved
    s = summary(ws)
    assert s["reviewable"] == 238 and s["not_analysed"] == 20
    with pytest.raises(ValueError, match="not run through the model"):
        apply_action(ws, cfg, "B1-SS-03", "approve", by="SK")
    out = publish(cfg, ws, cloud)
    assert out["from_draft"] and out["images_sent"] == 0
    pts = json.loads((ws.package_dir / "points.json").read_text())["points"]
    rec = next(p for p in pts if p["position_code"] == "B1-SS-03")
    assert rec["analysis_status"] == "not_analysed" and rec["image"] == "images/B1-SS-03.webp"
    manifest = json.loads((ws.package_dir / "manifest.json").read_text())
    assert manifest["not_analysed_count"] == 20 and manifest["analysed_count"] == 238
    assert any("not run through the model" in w for w in ws.read("validation")["warnings"])
    assert q(db, "SELECT analysis_status, COUNT(*) FROM inspection_points GROUP BY 1 ORDER BY 1") == \
        [("analysed", 238), ("not_analysed", 20)]
    assert q(db, "SELECT image_key IS NOT NULL, detection_count FROM inspection_points "
                 "WHERE position_code = 'B1-SS-03'") == [(1, 0)]


def test_selecting_a_photo_again_takes_its_earlier_result_back(cfg, sample_dir):
    first = run_inspection(demo_request(sample_dir), cfg)
    ws = Workspace(cfg.output_dir, first["workspace"])
    with_finding = next(c for c, it in ws.read("run")["items"].items() if it.get("detections"))
    ids = [d["detection_id"] for d in ws.read("run")["items"][with_finding]["detections"]]
    save_selection(ws, [with_finding], "SK")
    second = run_inspection(demo_request(sample_dir), cfg)
    assert second["processed"] == 0 and second["not_analysed"] == 1      # no model run for anything
    assert ws.read("run")["items"][with_finding]["detections"] == []
    assert with_finding in ws.read("run")["analysed_cache"]
    save_selection(ws, [], "SK")
    third = run_inspection(demo_request(sample_dir), cfg)
    assert third["processed"] == 0 and third["not_analysed"] == 0        # taken back, not run again
    assert [d["detection_id"] for d in ws.read("run")["items"][with_finding]["detections"]] == ids
    assert with_finding not in ws.read("run")["analysed_cache"]


def test_without_migration_0003_only_fully_analysed_inspections_publish(cfg, sample_dir, fake_cloud):
    cs, _, db = fake_cloud
    con = sqlite3.connect(db)
    con.execute("ALTER TABLE inspection_points DROP COLUMN analysis_status")
    con.commit()
    con.close()
    cloud = Cloud(cs)
    assert "0003" in cloud.check()["warnings"][0]
    ws = ingest(cfg, sample_dir, cloud)                                   # drafts work without the column
    assert q(db, "SELECT status FROM inspections") == [("uploading",)]
    save_selection(ws, B1_SS, "SK")
    run_inspection(demo_request(sample_dir), cfg)
    with pytest.raises(CloudError, match="0003"):
        publish(cfg, ws, cloud)
    assert q(db, "SELECT status FROM inspections") == [("uploading",)]    # still a draft, nothing lost
    save_selection(ws, [], "SK")
    run_inspection(demo_request(sample_dir), cfg)
    assert publish(cfg, ws, cloud)["status"] == "published"
