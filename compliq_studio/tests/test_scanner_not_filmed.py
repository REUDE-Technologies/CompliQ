"""A side marked "not filmed" whose folder has photos must say so, so marks carried over from another folder are seen."""
from pathlib import Path

from compliq_studio.config import load_config
from compliq_studio.scanner import scan_input

ROOT = Path(__file__).resolve().parents[1]


def test_not_filmed_side_with_photos_warns(tmp_path):
    for side in ("SS", "LE", "PS", "TE"):
        for b in (1, 2, 3):
            d = tmp_path / f"BLADE_{b}_{side}"; d.mkdir()
            for n in range(1, 21):
                (d / f"Vestas_1.6_MW_Blade_{b}_{side}_{n}.jpg").write_bytes(b"x")
    r = scan_input(tmp_path, load_config(ROOT), overrides={"B3-TE": {"not_filmed": "Blade side not reachable"}})
    f = r.folders["B3-TE"]
    assert f.mode == "not_filmed" and len(f.photos) == 20 and "will NOT be used" in f.warnings[0]
    assert any("B3-TE is marked not filmed" in w for w in r.warnings)
    assert sum(len(r.folders[k].assignment) for k in r.folders) == 220
