"""Stand-in for the ML team's detection/routed_head.py, so the Studio can load their merged model C1_A_merged.pt.

The merged checkpoint holds:
  * the main YOLO26s model (C1_A_best), whose last layer is a RoutedDetect head with two extra heads
    (extra_heads[0] = KD_best's head, extra_heads[1] = C1_A_stage1's head);
  * extra_models[0], KD_best's own backbone and neck (a full DetectionModel; only its features are used);
  * head_source  - which backbone feeds each head: 0 = main, 1 = extra_models[0]   ([0, 1, 0])
  * class_owner  - which head each class comes from                                ([1, 0, 2, 0, 0, 0])
    i.e. Leading Edge Erosion from KD_best, Cracks from C1_A_stage1, the other four from C1_A_best, exactly as
    the checkpoint's merge_info says.

Inference: each head runs on its own backbone's features and is decoded as usual; it keeps the scores only of the
classes it owns (the others are zero), the heads' candidates are put side by side, and then the usual Ultralytics
step follows (top-k for the end-to-end head, or NMS for the one-to-many head). A class therefore only ever comes
from its own head.

If the ML team's real routed_head.py is placed next to the model file, the Studio loads that instead
(detector.prepare_custom_code). Training is not supported here; this is for inference only.
"""
from __future__ import annotations

import sys

import torch
from torch import nn
from ultralytics.nn.modules.head import Detect
from ultralytics.nn.tasks import DetectionModel


def _features(dm: DetectionModel, x: torch.Tensor) -> list[torch.Tensor]:
    """Runs a model up to its detection head and returns the head's inputs (P3, P4, P5)."""
    y: list = []
    for m in dm.model[:-1]:
        if m.f != -1:
            x = y[m.f] if isinstance(m.f, int) else [x if j == -1 else y[j] for j in m.f]
        x = m(x)
        y.append(x if m.i in dm.save else None)
    det = dm.model[-1]
    return [x if j == -1 else y[j] for j in det.f]


class RoutedDetect(Detect):
    """A Detect head plus extra heads; each class is taken from the head that owns it."""

    def _heads(self) -> list[Detect]:
        return [self, *list(getattr(self, "extra_heads", []) or [])]

    @property
    def end2end(self):  # the same inference branch for every head
        return Detect.end2end.fget(self)

    @end2end.setter
    def end2end(self, value):
        Detect.end2end.fset(self, value)
        for h in list(getattr(self, "extra_heads", []) or []):
            h._end2end = value

    def fuse(self) -> None:
        e2e = self.end2end
        for h in self._heads():
            h._end2end = e2e
            Detect.fuse(h)

    def routed_forward(self, feats: list[list[torch.Tensor]]):
        """feats[b] = the (P3, P4, P5) features of backbone b."""
        if self.training:
            raise RuntimeError("The Studio's routed_head stand-in is for inference only")
        e2e = self.end2end
        owner = list(self.class_owner)
        outs = []
        for k, h in enumerate(self._heads()):
            if k not in owner:
                continue
            h._end2end = e2e
            branch = h.one2one if e2e else h.one2many
            preds = h.forward_head(feats[self.head_source[k]], **branch)
            y = h._inference(preds)                                   # (B, 4 + nc, anchors)
            keep = torch.tensor([o == k for o in owner], dtype=y.dtype, device=y.device)
            outs.append(torch.cat((y[:, :4], y[:, 4:] * keep[None, :, None]), 1))
        y = torch.cat(outs, 2)                                       # every head's candidates side by side
        if e2e:
            y = self.postprocess(y.permute(0, 2, 1))
        return y if self.export else (y, {})

    def forward(self, x):
        return self.routed_forward([x] * (1 + max(self.head_source)))   # used only if called on one backbone


class RoutedDetectionModel(DetectionModel):
    """The main model; extra_models hold the other backbones the routed head needs."""

    def _predict_once(self, x, profile=False, embed=None, *args, **kwargs):
        feats = [_features(self, x)] + [_features(m, x) for m in self.extra_models]
        return self.model[-1].routed_forward(feats)

    def fuse(self, verbose=True, imgsz=640):
        super().fuse(verbose=False, imgsz=imgsz)
        for m in self.extra_models:          # their own Conv + BN as well (DetectionModel.fuse only walks self.model)
            m.fuse(verbose=False)
        return self


def register() -> None:
    """Makes `import routed_head` find this module (what the checkpoint asks for), unless the ML team's own
    routed_head.py has already been loaded."""
    sys.modules.setdefault("routed_head", sys.modules[__name__])


__all__ = ["RoutedDetect", "RoutedDetectionModel", "register"]
