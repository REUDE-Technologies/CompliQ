"""Merged models like C1_A_merged.pt (a RoutedDetect head + an extra backbone) load through the Studio's stand-in for
the ML team's routed_head.py, and every class comes only from the head that owns it."""
import copy
import sys

import numpy as np
import pytest
from PIL import Image

torch = pytest.importorskip("torch")
pytest.importorskip("ultralytics")

from compliq_studio import routed_head  # noqa: E402
from compliq_studio.config import load_config  # noqa: E402
from compliq_studio.pipeline import describe_model  # noqa: E402

NAMES = {0: "Leading Edge Erosion", 1: "Coating & Gelcoat Damage", 2: "Cracks",
         3: "Trailing Edge Split / Debonding", 4: "Lightning Strike Damage", 5: "Delamination"}


def _merged_model(path):
    """Built like C1_A_merged.pt: main model, two extra heads, one extra backbone, pickled as routed_head.*"""
    from ultralytics.nn.tasks import DetectionModel
    torch.manual_seed(0)
    main = DetectionModel("yolo26n.yaml", nc=6, verbose=False)
    other = DetectionModel("yolo26n.yaml", nc=6, verbose=False)
    head = main.model[-1]
    extra = torch.nn.ModuleList([copy.deepcopy(other.model[-1]), copy.deepcopy(head)])
    for e in extra:
        for p in e.parameters():
            p.data += 0.05 * torch.randn_like(p)
    head.__class__ = routed_head.RoutedDetect
    head.extra_heads, head.head_source, head.class_owner = extra, [0, 1, 0], [1, 0, 2, 0, 0, 0]
    main.__class__ = routed_head.RoutedDetectionModel
    main.extra_models = torch.nn.ModuleList([other])
    main.names = dict(NAMES)
    saved = {c: (c.__module__, sys.modules.get("routed_head")) for c in (routed_head.RoutedDetect, routed_head.RoutedDetectionModel)}
    try:  # pickle the classes as routed_head.*, exactly like the ML team's file
        sys.modules["routed_head"] = routed_head
        for c in saved:
            c.__module__ = "routed_head"
        torch.save({"model": main.half(), "train_args": {"imgsz": 640},
                    "merge_info": {"class_sources": {"Leading Edge Erosion": "KD_best.pt"}}}, path)
    finally:
        for c, (mod, _) in saved.items():
            c.__module__ = mod
        sys.modules.pop("routed_head", None)


def test_merged_model_loads_and_routes_each_class_to_its_head(tmp_path):
    path = tmp_path / "C1_A_merged.pt"
    _merged_model(path)
    cfg = load_config()
    cfg.settings["tiles640"].update(confidence=0.001)
    d = describe_model(str(path), cfg, "tiles640")
    assert d["unknown"] == [] and d["tiles"]["routing"]["class_owner"] == [1, 0, 2, 0, 0, 0]
    assert d["tiles"]["custom_code"].startswith("Studio stand-in")
    from ultralytics import YOLO
    y = YOLO(str(path))
    y.predict(np.zeros((640, 640, 3), np.uint8), verbose=False)
    net = y.predictor.model.backend.model
    x = torch.rand(1, 3, 640, 640)
    with torch.no_grad():
        out, _ = net(x)
        head = net.model[-1]
        feats = [routed_head._features(net, x), routed_head._features(net.extra_models[0], x)]
        a = out.shape[2] // 3
        for k, h in enumerate(head._heads()):
            yk = h._inference(h.forward_head(feats[head.head_source[k]], **(h.one2one if head.end2end else h.one2many)))
            part = out[:, :, k * a:(k + 1) * a]
            own = [c for c, o in enumerate(head.class_owner) if o == k]
            rest = [c for c in range(6) if c not in own]
            assert torch.allclose(part[:, :4], yk[:, :4]) and torch.allclose(part[:, 4:][:, own], yk[:, 4:][:, own])
            assert (part[:, 4:][:, rest] == 0).all()


def test_the_ml_teams_own_routed_head_next_to_the_model_wins(tmp_path, monkeypatch):
    from compliq_studio.detector import prepare_custom_code
    (tmp_path / "routed_head.py").write_text("from compliq_studio.routed_head import *\nOWN = True\n")
    monkeypatch.delitem(sys.modules, "routed_head", raising=False)
    assert "ML team's" in prepare_custom_code(tmp_path / "C1_A_merged.pt") and sys.modules["routed_head"].OWN
    assert "stand-in" in prepare_custom_code(tmp_path / "elsewhere" / "C1_A_merged.pt")
    assert sys.modules["routed_head"] is routed_head
