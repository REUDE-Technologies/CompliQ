"""Editing an existing turbine's details from the Studio: saved to CompliQ's database (the dashboard copies them
into its fleet on its next load), checked first, logged, and refused when someone changed the turbine meanwhile."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from compliq_studio.cloud import Cloud, CloudError, validate_serials, validate_turbine_fields

from test_turbine_picker import TURBINE, sql

H = {"X-Studio": "1"}


@pytest.fixture
def acme(fake_cloud):
    cs, app, db = fake_cloud
    cloud = Cloud(cs)
    cloud.ensure_turbine("org-acme", TURBINE, "SK")
    return cs, db, cloud


def card(cloud, code):
    return next(t for t in cloud.turbines("org-acme") if t["code"] == code)


def test_checks_refuse_bad_values():
    clean, bad = validate_turbine_fields({"site": "  Kayathar   north ", "latitude": "8.9", "longitude": "",
                                          "hub_height_m": "900", "name": "<b>x</b>", "commissioned_year": "1890",
                                          "code": "X", "blade_length_m": ""})
    assert clean["site"] == "Kayathar north"
    assert any("Hub height" in p for p in bad) and any("Name cannot contain" in p for p in bad)
    assert any("Commissioned" in p for p in bad) and any("code cannot be edited" in p for p in bad)
    assert any("both latitude and longitude" in p for p in bad) and any("blade length" in p for p in bad)
    assert validate_turbine_fields({"model": "", "rated_power_mw": "2.0"}) == ({"model": None, "rated_power_mw": 2.0}, [])
    assert validate_serials(["A1", "a1", "B"])[1] == ["the three blade serials must be different"]
    assert validate_serials(["A1", "", "B"])[1] == ["all three blade serials (A, B, C) are needed"]


def test_saves_only_what_changed_with_a_log_entry(acme):
    cs, db, cloud = acme
    t = card(cloud, "WTG-001")
    assert t["db"]["site"] == "Kayathar" and t["db"]["blade_serials"] == ["5297", "5310", "5288"]
    out = cloud.update_turbine("org-acme", "WTG-001",
                               {"site": "Kayathar", "state": "Tamil Nadu", "latitude": 8.945, "longitude": 77.723,
                                "rated_power_mw": 2, "model": ""},
                               ["5297", "5310", "5300"], t["db"], "Sanjai")
    assert out["updated"] and set(out["changes"]) == {"state", "latitude", "longitude", "rated_power_mw", "model",
                                                       "blade_serials"}
    assert out["changes"]["model"] == ["G97", None]
    row = sql(db, "SELECT site, state, latitude, longitude, rated_power_mw, model, blade_length_m FROM turbines "
                  "WHERE code = 'WTG-001'")[0]
    assert row == ("Kayathar", "Tamil Nadu", 8.945, 77.723, 2, None, 48.5)
    assert [r[0] for r in sql(db, "SELECT serial FROM blades b JOIN turbines t ON t.id = b.turbine_id "
                                  "WHERE t.code = 'WTG-001' ORDER BY blade")] == ["5297", "5310", "5300"]
    (ev,) = sql(db, "SELECT detail_json FROM activity_events WHERE type = 'turbine_updated'")
    ev = json.loads(ev[0])
    assert ev["by"] == "Sanjai" and ev["code"] == "WTG-001" and ev["changes"]["state"] == [None, "Tamil Nadu"]
    again = cloud.update_turbine("org-acme", "WTG-001", {"state": "Tamil Nadu"}, None, card(cloud, "WTG-001")["db"], "S")
    assert again["updated"] is False                                          # nothing changed: nothing written


def test_refuses_when_someone_changed_it_meanwhile(acme):
    cs, db, cloud = acme
    opened = card(cloud, "WTG-001")["db"]
    sql(db, "UPDATE turbines SET site = 'Tirunelveli' WHERE code = 'WTG-001'")           # e.g. another laptop
    with pytest.raises(CloudError, match="Someone changed this turbine.*Site"):
        cloud.update_turbine("org-acme", "WTG-001", {"site": "Kayathar 2"}, None, opened, "S")
    assert sql(db, "SELECT site FROM turbines WHERE code = 'WTG-001'") == [("Tirunelveli",)]
    cloud.update_turbine("org-acme", "WTG-001", {"hub_height_m": 90}, None, opened, "S")   # other fields still fine


def test_a_turbine_only_in_the_dashboard_fleet_is_added_to_the_database(acme):
    cs, db, cloud = acme
    fleet = {"turbines": [{"id": 7, "assetId": "WTG-009", "name": "Hill 9", "site": "Muppandal", "bladeLength": 45,
                           "blades": ["9A", "9B", "9C"], "gps": {"lat": 8.2, "lng": 77.5}, "power": 2.5}]}
    cloud.r2.put("org/org-acme/data/reude_fleet_db.json", json.dumps(fleet).encode(), "x",
                 content_type="application/json")
    sql(db, "INSERT INTO fleet_data (org_id, key, r2_key, bytes, version, updated_at) VALUES "
            "('org-acme', 'reude_fleet_db', 'org/org-acme/data/reude_fleet_db.json', 10, 1, '2026-12-01')")
    t = card(cloud, "WTG-009")
    assert not t["in_database"]
    out = cloud.update_turbine("org-acme", "WTG-009", {"state": "Tamil Nadu"}, None, t.get("db"), "S")
    assert out["added"]
    assert sql(db, "SELECT name, site, state, blade_length_m, rated_power_mw, latitude FROM turbines WHERE code = 'WTG-009'") == \
        [("Hill 9", "Muppandal", "Tamil Nadu", 45, 2.5, 8.2)]
    assert card(cloud, "WTG-009")["in_database"]


def test_app_endpoint(acme, cfg, monkeypatch):
    cs, db, cloud = acme
    from compliq_studio.app import server
    cfg.settings["cloudflare"] = {**cs.__dict__}
    monkeypatch.setattr(server, "load_config", lambda root=None: cfg)
    c = TestClient(server.create_app(), base_url="http://localhost")
    opened = c.get("/api/cloud/turbines", params={"org_id": "org-acme"}).json()[0]["db"]
    url = "/api/cloud/turbines/WTG-001/edit"
    assert c.post(url, json={"org_id": "org-acme", "by": "S", "fields": {}}).status_code == 403          # no header
    assert c.post(url, headers=H, json={"org_id": "org-acme", "fields": {"site": "x"}}).status_code == 400  # no name
    bad = c.post(url, headers=H, json={"org_id": "org-acme", "by": "S", "fields": {"hub_height_m": -3}})
    assert bad.status_code == 400 and "Hub height" in bad.json()["detail"]
    ok = c.post(url, headers=H, json={"org_id": "org-acme", "by": "S", "fields": {"site": "Kayathar West"},
                                      "expected": opened})
    assert ok.status_code == 200 and ok.json()["changes"]["site"] == ["Kayathar", "Kayathar West"]
    stale = c.post(url, headers=H, json={"org_id": "org-acme", "by": "S", "fields": {"site": "Other"}, "expected": opened})
    assert stale.status_code == 409


def test_dashboard_unknowns_are_not_copied_as_real_values(acme):
    """The dashboard keeps an unknown GPS as 0, 0 and unknown sizes as 0: the edit form must show them empty, not
    save 0, 0 into CompliQ."""
    cs, db, cloud = acme
    fleet = {"turbines": [{"assetId": "WTG-001", "gps": {"lat": 0, "lng": 0}, "power": 0, "hubHeight": 0, "site": "—"},
                          {"assetId": "WTG-010", "gps": {"lat": 0, "lng": 0}, "rotorDia": 0, "bladeLength": 40,
                           "site": "—", "blades": ["1", "2", "3"]}]}
    cloud.r2.put("org/org-acme/data/reude_fleet_db.json", json.dumps(fleet).encode(), "x", content_type="application/json")
    sql(db, "INSERT INTO fleet_data (org_id, key, r2_key, bytes, version, updated_at) VALUES "
            "('org-acme', 'reude_fleet_db', 'org/org-acme/data/reude_fleet_db.json', 10, 1, '2026-12-01')")
    w1, w10 = card(cloud, "WTG-001"), card(cloud, "WTG-010")
    assert w1["latitude"] is None and w1["rated_power_mw"] is None and w1["hub_height_m"] is None
    assert w10["latitude"] is None and w10["site"] is None and w10["rotor_diameter_m"] is None
