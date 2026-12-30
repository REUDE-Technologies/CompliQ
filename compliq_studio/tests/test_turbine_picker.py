"""The turbine start screen: Wind organizations, turbine cards with the current inspection, history, the logo and
discarding an unfinished upload from the turbine panel."""
import json
import sqlite3
import time

import pytest
from fastapi.testclient import TestClient

from compliq_studio.cloud import Cloud, CloudError
from compliq_studio.ingest import IngestRequest, ingest_inspection
from compliq_studio.workspace import Workspace

from conftest import DATE

H = {"X-Studio": "1"}
TURBINE = {"code": "WTG-001", "name": "WTG-001 Kayathar", "site": "Kayathar", "blade_length_m": 48.5,
           "blade_serials": ["5297", "5310", "5288"], "manufacturer": "Gamesa", "model": "G97"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def sql(db, statement, *args):
    con = sqlite3.connect(db)
    con.execute("PRAGMA foreign_keys = ON")
    try:
        rows = con.execute(statement, args).fetchall()
        con.commit()
        return rows
    finally:
        con.close()


def add_org_details(db):
    """What CompliQ migration 0007_organization_details adds that the Studio reads."""
    for col in ("service TEXT", "logo_key TEXT", "logo_version INTEGER NOT NULL DEFAULT 0"):
        sql(db, f"ALTER TABLE organizations ADD COLUMN {col}")


def published(db, iid, turbine_id, date, published_at, cats=(), not_analysed=0, rejected=0):
    """A published inspection with one finding per CAT in cats (plus rejected ones, which never count)."""
    sql(db, """INSERT INTO inspections (id, org_id, turbine_id, inspection_date, status, package_status, schema_version,
               model_name, model_version, expected_points, image_count, detection_count, created_at, published_at,
               approved_by) VALUES (?, 'org-acme', ?, ?, 'published', 'complete', '1.1', 'm', '1', 240, 240, ?, ?, ?, 'SK')""",
        iid, turbine_id, date, len(cats), published_at, published_at)
    for n in range(1, 2 + not_analysed):
        sql(db, """INSERT INTO inspection_points (inspection_id, position_code, component, blade, side, point, zone,
                   status, image_key, analysis_status) VALUES (?, ?, 'blade', 1, 'SS', ?, 'root', 'inspected', ?, ?)""",
            iid, f"B1-SS-{n:02d}", n, f"org/org-acme/insp/{iid}/B1-SS-{n:02d}.webp",
            "analysed" if n == 1 else "not_analysed")
    pid = sql(db, "SELECT id FROM inspection_points WHERE inspection_id = ? AND point = 1", iid)[0][0]
    for i, cat in enumerate(list(cats) + [5] * rejected):
        sql(db, """INSERT INTO detections (id, point_id, inspection_id, class, x_min, y_min, x_max, y_max, severity,
                   review_status) VALUES (?, ?, ?, 'crack', 0.1, 0.1, 0.2, 0.2, ?, ?)""",
            f"{iid}-d{i}", pid, iid, cat, "rejected" if i >= len(cats) else "confirmed")


@pytest.fixture
def fleet(cfg, sample_dir, fake_cloud):
    """Acme Wind: WTG-001 with two published inspections (the older date published last) and an unfinished
    upload started in the Studio; WTG-002 never inspected."""
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    tid = cloud.ensure_turbine("org-acme", TURBINE, "SK")
    cloud.ensure_turbine("org-acme", {"code": "WTG-002", "blade_length_m": 45, "blade_serials": ["1", "2", "3"]}, "SK")
    published(db, "I-OLD", tid, "2026-11-10T10:00:00+05:30", "2026-11-10T12:00:00.000Z", cats=[1, 1, 2])
    published(db, "I-REDO", tid, "2026-11-04T10:00:00+05:30", "2026-11-24T08:00:00.000Z", cats=[3, 2, 1, 1],
              not_analysed=2, rejected=2)
    res = ingest_inspection(IngestRequest(input_dir=str(sample_dir), inspection_date="2026-11-25T09:00:00+05:30",
                                          org_id="org-acme", org_name="Acme Wind", turbine=dict(TURBINE), by="Ravi"),
                            cfg, cloud)
    return cs, app, db, cloud, res


def test_turbine_cards_show_the_current_inspection_and_drafts(fleet):
    cs, app, db, cloud, res = fleet
    cards = {t["code"]: t for t in cloud.turbines("org-acme")}
    w1 = cards["WTG-001"]
    assert w1["current_id"] == "I-OLD"                       # the latest inspection date wins, as on the dashboard
    assert w1["current_date"].startswith("2026-11-10") and w1["current_photos"] == 240
    assert w1["current_cats"] == {"2": 1, "1": 2}
    assert w1["current_findings"] == 3 and w1["current_not_analysed"] == 0
    sql(db, "UPDATE inspections SET inspection_date = '2026-11-11T10:00:00+05:30' WHERE id = 'I-REDO'")
    w1 = {t["code"]: t for t in cloud.turbines("org-acme")}["WTG-001"]
    assert w1["current_id"] == "I-REDO"
    assert w1["current_cats"] == {"3": 1, "2": 1, "1": 2}    # rejected findings never count
    assert w1["current_findings"] == 4 and w1["current_not_analysed"] == 2
    assert w1["inspections"] == 2 and w1["blade_serials"] == ["5297", "5310", "5288"]
    assert [d["id"] for d in w1["drafts"]] == [res["inspection_id"]]
    assert w1["drafts"][0]["by"] == "Ravi" and w1["drafts"][0]["image_count"] == 258
    w2 = cards["WTG-002"]
    assert w2["current_id"] is None and w2["current_cats"] == {} and w2["drafts"] == [] and w2["inspections"] == 0


def test_turbine_history_newest_upload_first(fleet):
    cs, app, db, cloud, res = fleet
    h = cloud.turbine_history("org-acme", "WTG-001")
    assert [r["id"] for r in h] == [res["inspection_id"], "I-REDO", "I-OLD"]
    assert [r["status"] for r in h] == ["uploading", "published", "published"]
    assert [r["current"] for r in h] == [False, False, True]      # I-OLD has the latest inspection date
    assert h[0]["uploaded_by"] == "Ravi" and h[1]["findings"] == 4 and h[1]["not_analysed"] == 2
    assert h[1]["cats"] == {"3": 1, "2": 1, "1": 2} and h[2]["approved_by"] == "SK"
    assert cloud.turbine_history("org-acme", "WTG-002") == []


def test_wind_organizations_and_logo(fake_cloud):
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    names = [o["name"] for o in cloud.organizations()]       # a database without migration 0007: all count as Wind
    assert "Acme Wind" in names and names[0] == "REUDE Technologies"
    assert cloud.org_logo("org-acme") is None
    add_org_details(db)
    sql(db, "INSERT INTO organizations (id, name, org_key, service) VALUES ('org-sun', 'Sun Farms', 'sunfarms', 'solar')")
    sql(db, "UPDATE organizations SET service = 'wind', logo_key = 'org/org-acme/branding/logo', logo_version = 3 "
            "WHERE id = 'org-acme'")
    orgs = {o["name"]: o for o in cloud.organizations()}
    assert "Sun Farms" not in orgs and orgs["Acme Wind"]["logo_version"] == 3 and orgs["Acme Wind"]["turbines"] == 0
    assert "Sun Farms" in [o["name"] for o in cloud.organizations(wind_only=False)]
    assert cloud.org_logo("org-acme") is None                 # set in the database, not in R2 yet
    cloud.r2.put("org/org-acme/branding/logo", PNG, "x", content_type="image/png")
    assert cloud.org_logo("org-acme") == (PNG, "image/png")


def test_draft_for_discard_checks_organization_and_status(fleet):
    cs, app, db, cloud, res = fleet
    assert cloud.draft_for_discard(res["inspection_id"], "org-acme")["code"] == "WTG-001"
    reude = cloud.organizations()[0]["id"]
    with pytest.raises(CloudError, match="another organization"):
        cloud.draft_for_discard(res["inspection_id"], reude)
    with pytest.raises(CloudError, match="published"):
        cloud.draft_for_discard("I-REDO", "org-acme")
    assert cloud.draft_for_discard("01NOTTHERE0000000000000000", "org-acme") is None     # already discarded


def test_app_turbine_screen_api(cfg, fleet, monkeypatch):
    from compliq_studio.app import server

    cs, app, db, cloud, res = fleet
    cfg.settings["cloudflare"] = {**cs.__dict__}
    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    c = TestClient(server.create_app(), base_url="http://localhost")
    cards = {t["code"]: t for t in c.get("/api/cloud/turbines", params={"org_id": "org-acme"}).json()}
    local = cards["WTG-001"]["local"]
    assert len(local) == 1 and local[0]["state"] == "draft" and local[0]["inspection_id"] == res["inspection_id"]
    assert local[0]["key"] == res["workspace"] and cards["WTG-002"]["local"] == []
    hist = c.get("/api/cloud/turbines/WTG-001/history", params={"org_id": "org-acme"}).json()
    assert hist[0]["local"]["key"] == res["workspace"] and hist[1]["local"] is None
    assert c.get("/api/local", params={"code": "wtg-001", "date": "2026-11-25"}).json()["state"] == "draft"
    assert c.get("/api/local", params={"code": "WTG-001", "date": "2026-11-26"}).json() == {
        "exists": False, "key": "WTG-001_2026-11-26"}

    assert c.get("/api/cloud/orgs/org-acme/logo").status_code == 404
    add_org_details(db)
    sql(db, "UPDATE organizations SET logo_key = 'org/org-acme/branding/logo', logo_version = 1 WHERE id = 'org-acme'")
    cloud.r2.put("org/org-acme/branding/logo", b"<svg onload=alert(1)>", "x", content_type="image/svg+xml")
    assert c.get("/api/cloud/orgs/org-acme/logo").status_code == 404      # only PNG, JPEG or WebP is served
    cloud.r2.put("org/org-acme/branding/logo", PNG, "x", content_type="image/png")
    r = c.get("/api/cloud/orgs/org-acme/logo")
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"

    iid = res["inspection_id"]
    url = f"/api/cloud/drafts/{iid}/discard"
    assert c.post(url, json={"org_id": "org-acme", "by": "SK", "confirm": "WTG-001"}).status_code == 403   # no header
    assert c.post(url, headers=H, json={"org_id": "org-acme", "by": "SK", "confirm": "WTG-002"}).status_code == 400
    assert c.post(url, headers=H, json={"org_id": "org-acme", "confirm": "WTG-001"}).status_code == 400    # no name
    assert c.post("/api/cloud/drafts/I-REDO/discard", headers=H,
                  json={"org_id": "org-acme", "by": "SK", "confirm": "WTG-001"}).status_code == 502      # published
    assert c.post(url, headers=H, json={"org_id": "org-acme", "by": "SK", "confirm": "wtg-001"}).status_code == 200
    for _ in range(300):
        j = c.get("/api/job").json()
        if j["state"] != "running":
            break
        time.sleep(0.1)
    assert j["state"] == "done" and j["result"]["discarded"], j
    assert j["inspection_id"] == iid and j["result"]["images_deleted"] == 258   # the card knows which draft is going
    assert sql(db, "SELECT COUNT(*) FROM inspections WHERE id = ?", iid) == [(0,)]
    assert cloud.r2.list_keys(f"org/org-acme/insp/{iid}/") == []
    assert Workspace(cfg.output_dir, res["workspace"]).read("ingest")["state"] == "discarded"
    cards = {t["code"]: t for t in c.get("/api/cloud/turbines", params={"org_id": "org-acme"}).json()}
    assert cards["WTG-001"]["drafts"] == [] and cards["WTG-001"]["local"][0]["state"] == "discarded"
    assert sql(db, "SELECT COUNT(*) FROM inspections WHERE id IN ('I-OLD', 'I-REDO')") == [(2,)]   # untouched

    # a second click on a card that was out of date is no error: only photos left behind are removed
    cloud.r2.put(f"org/org-acme/insp/{iid}/B1-SS-P01.webp", b"left behind", "x")
    assert c.post(url, headers=H, json={"org_id": "org-acme", "by": "SK", "confirm": "WTG-001"}).status_code == 200
    for _ in range(300):
        j = c.get("/api/job").json()
        if j["state"] != "running":
            break
        time.sleep(0.1)
    assert j["state"] == "done" and j["result"]["already_gone"] and j["result"]["images_deleted"] == 1, j
    assert cloud.r2.list_keys(f"org/org-acme/insp/{iid}/") == []


def test_discard_a_draft_started_on_another_laptop(cfg, fleet, monkeypatch, tmp_path):
    """No run on this laptop made the draft: the draft and its images still go, nothing local changes."""
    from compliq_studio.app import server

    cs, app, db, cloud, res = fleet
    cfg.settings["cloudflare"] = {**cs.__dict__}
    cfg.settings["package"]["output_dir"] = str(tmp_path / "other-laptop")
    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    c = TestClient(server.create_app(), base_url="http://localhost")
    iid = res["inspection_id"]
    assert c.post(f"/api/cloud/drafts/{iid}/discard", headers=H,
                  json={"org_id": "org-acme", "by": "SK", "confirm": "WTG-001"}).status_code == 200
    for _ in range(300):
        j = c.get("/api/job").json()
        if j["state"] != "running":
            break
        time.sleep(0.1)
    assert j["state"] == "done" and j["workspace"] is None, j
    assert sql(db, "SELECT COUNT(*) FROM inspections WHERE id = ?", iid) == [(0,)]
    assert cloud.r2.list_keys(f"org/org-acme/insp/{iid}/") == []
    events = [json.loads(d) for (d,) in sql(db, "SELECT detail_json FROM activity_events WHERE type = 'inspection_deleted'")]
    assert events and events[-1]["inspection_id"] == iid and events[-1]["by"] == "SK"


def test_trend_labels_and_their_recompute_after_a_delete(fake_cloud):
    """new / stable / worsening against the previous published inspection by date, an unknown length is stable,
    and deleting an inspection relabels the later ones."""
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    tid = cloud.ensure_turbine("org-acme", TURBINE, "SK")

    def insp(iid, date, findings):
        """findings: (position code, class, length_mm)"""
        sql(db, """INSERT INTO inspections (id, org_id, turbine_id, inspection_date, status, package_status,
                   schema_version, model_name, model_version, expected_points, image_count, detection_count, published_at)
                   VALUES (?, 'org-acme', ?, ?, 'published', 'complete', '1.1', 'm', '1', 240, 2, ?, ?)""",
            iid, tid, date, len(findings), date)
        for n, code in enumerate(("B1-SS-01", "B1-SS-02"), start=1):
            sql(db, """INSERT INTO inspection_points (inspection_id, position_code, component, blade, side, point, zone,
                       status, image_key) VALUES (?, ?, 'blade', 1, 'SS', ?, 'root', 'inspected', 'k')""", iid, code, n)
        for i, (code, cls, length) in enumerate(findings):
            pid = sql(db, "SELECT id FROM inspection_points WHERE inspection_id = ? AND position_code = ?", iid, code)[0][0]
            sql(db, """INSERT INTO detections (id, point_id, inspection_id, class, x_min, y_min, x_max, y_max, length_mm)
                       VALUES (?, ?, ?, ?, 0.1, 0.1, 0.2, 0.2, ?)""", f"{iid}-{i}", pid, iid, cls, length)

    def trends(iid):
        return [t for (t,) in sql(db, "SELECT trend FROM detections WHERE inspection_id = ? ORDER BY id", iid)]

    insp("A", "2026-01-10", [("B1-SS-01", "crack", 100), ("B1-SS-02", "crack", None)])
    insp("C", "2026-03-10", [("B1-SS-01", "crack", 150)])
    insp("B", "2026-02-10", [("B1-SS-01", "crack", 105), ("B1-SS-01", "crack", 200), ("B1-SS-01", "crack", None),
                             ("B1-SS-01", "leading_edge_erosion", 10), ("B1-SS-02", "crack", 50)])
    assert cloud.recompute_trends(tid) == 3
    assert trends("A") == ["new", "new"]
    assert trends("B") == ["stable", "worsening", "stable", "new", "stable"]   # vs A; A's length at B1-SS-02 unknown
    assert trends("C") == ["stable"]                                            # vs B's longest crack there (200)
    cloud.delete("B", "SK")
    assert trends("C") == ["worsening"]                                         # now vs A (100)
    assert trends("A") == ["new", "new"]
