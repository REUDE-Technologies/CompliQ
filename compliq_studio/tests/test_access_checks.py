"""Local-server and write-path safety: other websites can't call the Studio's GET routes, turbine text follows the
Worker's checkText rules, a turbine code typed in another case finds the stored turbine, and concurrent JSON writes
don't share a temp file."""
import json
import threading

import pytest
from fastapi.testclient import TestClient

from compliq_studio.cloud import Cloud, CloudError, text_problem
from compliq_studio.workspace import Workspace, read_json, write_json_atomic

from test_turbine_picker import TURBINE, sql


def test_text_problem_matches_the_worker():
    for ok in ("WTG-001", "Kayathar north", "Gamesa G97", "Tamil Nadu", "5297", "Smith & O'Brien", None, ""):
        assert text_problem("Site", ok) is None
    assert text_problem("Site", "<b>x</b>") == 'Site cannot contain < > " ` \\ or control characters.'
    assert text_problem("Model", 'G97 "new"') == 'Model cannot contain < > " ` \\ or control characters.'
    assert text_problem("Name", "tab\there") is not None
    assert text_problem("Name", "javascript: alert(1)") == "Name cannot contain HTML or script."


def test_new_turbine_text_is_checked(fake_cloud):
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    with pytest.raises(CloudError, match="Name cannot contain"):
        cloud.ensure_turbine("org-acme", {**TURBINE, "name": '<img src=x onerror="alert(1)">'}, "SK")
    with pytest.raises(CloudError, match="Blade B serial cannot contain"):
        cloud.ensure_turbine("org-acme", {**TURBINE, "blade_serials": ["1", "2`", "3"]}, "SK")
    assert sql(db, "SELECT COUNT(*) FROM turbines WHERE org_id = 'org-acme'") == [(0,)]
    tid = cloud.ensure_turbine("org-acme", TURBINE, "SK")                       # normal values still go in
    assert sql(db, "SELECT name, site, manufacturer, model FROM turbines WHERE id = ?", tid) == [
        ("WTG-001 Kayathar", "Kayathar", "Gamesa", "G97")]


def test_turbine_code_in_another_case_finds_the_stored_turbine(fake_cloud):
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    tid = cloud.ensure_turbine("org-acme", {**TURBINE, "code": "wtg-009"}, "SK")
    assert cloud.ensure_turbine("org-acme", {**TURBINE, "code": "WTG-009"}, "SK") == tid
    assert sql(db, "SELECT code FROM turbines WHERE org_id = 'org-acme'") == [("wtg-009",)]   # not rewritten


def test_other_sites_cannot_call_get_routes(cfg, monkeypatch):
    from compliq_studio.app import server

    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    c = TestClient(server.create_app(), base_url="http://localhost")
    assert c.get("/api/info").status_code == 200                                         # curl, tests: no headers
    assert c.get("/api/info", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200   # the Studio's pages
    assert c.get("/api/info", headers={"Sec-Fetch-Site": "none"}).status_code == 200          # address typed
    assert c.get("/api/info", headers={"Origin": "http://localhost"}).status_code == 200
    for h in ({"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"}, {"Origin": "https://evil.example"},
              {"Origin": "null"}):
        assert c.get("/api/cloud/orgs", headers=h).status_code == 403
        assert c.get("/api/info", headers=h).status_code == 403
    assert c.get("/", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 200            # a link to the app opens it


def test_concurrent_writes_use_their_own_temp_file(tmp_path):
    ws = Workspace(tmp_path, "WTG-001_2026-11-04")
    assert ws.lock is Workspace(tmp_path, "WTG-001_2026-11-04").lock               # one lock per folder
    assert ws.lock is not Workspace(tmp_path, "WTG-002_2026-11-04").lock
    target = tmp_path / "x.json"
    errors = []

    def write(n):
        try:
            for i in range(30):
                write_json_atomic(target, {"writer": n, "i": i, "pad": "x" * 2000})
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert read_json(target)["i"] == 29
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]                     # no temp files left behind
    json.loads(target.read_text(encoding="utf-8"))
