"""Review and approval. A reviewer approves each photo, may remove wrong boxes, change a box's class, draw
missing boxes by hand or mark a photo unusable, then approves the package. Approval is tied to the package's fingerprint (manifest SHA-256), so any later
change to the package voids it and Upload locks again."""
from __future__ import annotations

import copy
import functools
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

from .config import Config
from .imaging import load_rgb, render_annotated
from .package import (begin_package_change, build_package, kept_detections, package_fingerprint, package_stale,
                      update_package)
from ulid import ULID

from .scheme import distance_m, parse_blade_code, zone_for
from .severity import suggest_severity
from .selection import NOT_ANALYSED, analysis_status, is_analysed
from .validator import validate_package
from .workspace import Workspace

STATES = ("pending", "approved", "failed")
MAX_HISTORY = 2000
log = logging.getLogger(__name__)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _locked(fn):
    """Runs fn(ws, ...) holding the inspection's lock: each of these reads review.json, changes it and writes it back."""
    @functools.wraps(fn)
    def wrapper(ws: Workspace, *args, **kwargs):
        with ws.lock:
            return fn(ws, *args, **kwargs)
    return wrapper


def empty_review() -> dict[str, Any]:
    return {"points": {}, "package": {"approved": False, "by": None, "at": None, "fingerprint": None},
            "history": []}


@_locked
def sync_review(ws: Workspace, items: dict[str, dict], previous: dict[str, dict]) -> dict[str, Any]:
    """After a run: keep the review of photos whose results did not change; reset the rest to pending."""
    review = ws.read("review") or empty_review()
    pts = review.setdefault("points", {})
    for code, it in items.items():
        old = previous.get(code)
        same = (old is not None and old.get("source_sig") == it.get("source_sig")
                and [d["detection_id"] for d in old.get("detections", [])]
                == [d["detection_id"] for d in it.get("detections", [])])
        if code not in pts or not same:
            added = (pts.get(code) or {}).get("added") or {}      # boxes drawn by hand survive a re-run
            pts[code] = {"state": "pending", "reason": None, "removed": {}, "by": None, "at": None}
            if added and it.get("status") == "inspected" and is_analysed(it):
                pts[code]["added"] = added
    for code in list(pts):
        if code not in items:
            del pts[code]
    review["package"] = {"approved": False, "by": None, "at": None, "fingerprint": None}
    ws.write("review", review)
    return review


def reviewable(items: dict[str, dict]) -> list[str]:
    """Photos that need a reviewer's decision: every photo the model ran on. Photos left out of the model run
    (not analysed) have nothing to review; they are published as Not analysed."""
    return [c for c, it in items.items() if is_analysed(it)]


def summary(ws: Workspace) -> dict[str, Any]:
    items = (ws.read("run") or {}).get("items", {})
    review = ws.read("review") or empty_review()
    pts = review.get("points", {})
    codes = reviewable(items)
    counts = {s: 0 for s in STATES}
    for c in codes:
        counts[pts.get(c, {}).get("state", "pending")] += 1
    pkg = review.get("package") or {}
    fp = package_fingerprint(ws)
    # stale: a saved edit whose package rebuild failed or never finished; the package on disk misses it
    approved = bool(pkg.get("approved")) and pkg.get("fingerprint") == fp and not package_stale(ws)
    not_analysed = sum(1 for it in items.values() if analysis_status(it) == NOT_ANALYSED)
    return {"reviewable": len(codes), **counts, "not_analysed": not_analysed,
            "all_reviewed": counts["pending"] == 0 and (bool(codes) or bool(not_analysed)),
            "package_approved": approved, "approved_by": pkg.get("by") if approved else None,
            "approved_at": pkg.get("at") if approved else None,
            "approval_voided": bool(pkg.get("approved")) and not approved}


def _rerender(ws: Workspace, cfg: Config, code: str, item: dict, rp: dict) -> None:
    src = item.get("source_abs")
    try:
        img = load_rgb(src) if src else load_rgb(ws.webp_dir / f"{code}.webp")
    except (OSError, ValueError):
        img = load_rgb(ws.webp_dir / f"{code}.webp")
    labels = {c: d.label for c, d in cfg.classes.items()}
    kept = kept_detections(item, rp)
    insp = ws.read("inspection") or {}
    render_annotated(img, kept, labels, ws.annotated_dir / f"{code}.jpg",
                     int(cfg.get("export.annotated_long_edge", 2400)),
                     footer=annotation_footer(code, item, len(kept), insp.get("blade_length_m")),
                     removed=list((rp.get("removed") or {}).values()))


# ---- annotated copies redrawn after a review edit ------------------------------------------------------------------
# Redrawing a photo's annotated QA copy decodes the full-size photo, so it is done on a worker thread after the edit's
# response: one worker per inspection. Each job carries the photo's results and review as they were saved, so the
# copy is drawn exactly as before; a photo edited again before its turn is drawn once, with the latest boxes. The
# photos still to draw are also listed in annotate_pending.json, so a copy the app closed before drawing (or one
# that failed) is drawn on the next look at it or before the next run.
_REDRAW = threading.Condition()
_QUEUES: dict[str, dict[str, Any]] = {}
PENDING_FILE = "annotate_pending"


def _queue_of(ws: Workspace) -> dict[str, Any]:
    key = os.path.normcase(os.path.abspath(ws.qa_dir))
    return _QUEUES.setdefault(key, {"jobs": {}, "busy": None, "errors": {}, "worker": False})


def _mark_pending(ws: Workspace, add: str | None = None, drop: str | None = None) -> None:
    """Called holding _REDRAW."""
    codes = set((ws.read(PENDING_FILE) or {}).get("codes") or [])
    new = (codes | {add} if add else codes) - ({drop} if drop else set())
    if new != codes:
        ws.write(PENDING_FILE, {"codes": sorted(new)})


def _queue_redraw(ws: Workspace, cfg: Config, code: str, item: dict, rp: dict) -> None:
    """Called holding ws.lock, after review.json was written, so jobs queue up in the order the edits were saved."""
    job = (ws, cfg, code, copy.deepcopy(item), copy.deepcopy(rp))
    with _REDRAW:
        q = _queue_of(ws)
        q["jobs"].pop(code, None)
        q["jobs"][code] = job
        if not q["worker"]:
            q["worker"] = True
            threading.Thread(target=_redraw_worker, args=(q,), name=f"redraw {ws.key}", daemon=True).start()
        try:
            _mark_pending(ws, add=code)
        except OSError as e:                  # only the after-restart retry is lost
            log.warning("could not note the pending redraw of %s in %s: %s", code, ws.key, e)


def _redraw_worker(q: dict[str, Any]) -> None:
    while True:
        with _REDRAW:
            if not q["jobs"]:
                q["worker"] = False
                _REDRAW.notify_all()
                return
            code = next(iter(q["jobs"]))
            ws, cfg, _, item, rp = q["jobs"].pop(code)
            q["busy"] = code
        error = None
        try:
            _rerender(ws, cfg, code, item, rp)
        except Exception as e:                # kept in the list: tried again on the next look or run
            error = f"{e.__class__.__name__}: {e}"
            log.warning("could not redraw the annotated copy of %s in %s: %s", code, ws.key, error)
            try:
                ws.log(f"{code}: could not redraw the annotated copy after a review edit: {error}")
            except OSError:
                pass
        with _REDRAW:
            q["busy"] = None
            if error:
                q["errors"][code] = error
                try:                          # its error is only reported while it is listed
                    _mark_pending(ws, add=code)
                except OSError:
                    pass
            else:
                q["errors"].pop(code, None)
                if code not in q["jobs"]:
                    try:
                        _mark_pending(ws, drop=code)
                    except OSError:
                        pass
            _REDRAW.notify_all()


def wait_for_redraws(ws: Workspace, code: str | None = None, timeout: float = 120.0) -> str | None:
    """Waits until the photo's queued annotated copy (or, without a code, every queued copy of the inspection) is
    drawn. Returns the error of its last attempt if that failed and the copy is still listed as pending, else None."""
    deadline = time.monotonic() + timeout
    with _REDRAW:
        q = _queue_of(ws)
        if code in q["jobs"]:                 # someone is waiting for this photo: draw it next
            q["jobs"] = {code: q["jobs"].pop(code), **q["jobs"]}
        while (code in q["jobs"] or q["busy"] == code) if code else (q["jobs"] or q["busy"]):
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("the annotated copy is still being drawn")
            _REDRAW.wait(left)
        if not q["errors"]:
            return None
        # a copy no longer listed has nothing left to draw: its old error no longer applies
        listed = set((ws.read(PENDING_FILE) or {}).get("codes") or [])
        for c in [c for c in q["errors"] if c not in listed]:
            q["errors"].pop(c)
        if code:
            return q["errors"].get(code)
        return next(iter(q["errors"].values()), None)


def flush_redraws(ws: Workspace, cfg: Config, code: str | None = None, timeout: float = 120.0) -> str | None:
    """wait_for_redraws, after queueing again the copies listed as pending that no worker holds (the app was closed
    before drawing them, or drawing failed)."""
    listed = set((ws.read(PENDING_FILE) or {}).get("codes") or [])
    if code is not None:
        listed &= {code}
    if listed:
        with ws.lock:
            with _REDRAW:
                q = _queue_of(ws)
                listed -= set(q["jobs"]) | {q["busy"]}
            if listed:
                items = (ws.read("run") or {}).get("items", {})
                points = (ws.read("review") or {}).get("points", {})
                for c in sorted(listed):
                    it = items.get(c)
                    if it and it.get("status") == "inspected" and is_analysed(it):
                        _queue_redraw(ws, cfg, c, it, points.get(c) or {})
                    else:                     # no longer a photo with findings: nothing to draw
                        with _REDRAW:
                            _mark_pending(ws, drop=c)
                            q["errors"].pop(c, None)
    return wait_for_redraws(ws, code, timeout)


def annotation_footer(code: str, item: dict, n_kept: int, blade_length: float | None) -> str:
    parts = [code]
    if item.get("group") == "blade":
        point = int(code[-2:])
        parts.append(item.get("zone") or "")
        d = distance_m(point, blade_length)
        if d is not None:
            parts.append(f"{d:.2f} m from root")
    parts.append(f"{n_kept} finding{'s' if n_kept != 1 else ''}")
    parts.append("QA copy - not uploaded")
    return "  ·  ".join(p for p in parts if p)


def _zone_and_side(code: str, item: dict, cfg: Config) -> tuple[str | None, str | None]:
    if item.get("group") != "blade":
        return None, None
    parsed = parse_blade_code(code)
    if not parsed:
        return item.get("zone"), None
    _, side, point = parsed
    return item.get("zone") or zone_for(point, cfg.severity.zones), side


def _class_fields(cfg: Config, cls: str, length_mm: float | None, code: str, item: dict, why: str) -> dict:
    """Class, suggested CAT and reason for a box whose class the reviewer chose (same rule as the model's boxes)."""
    if cls not in cfg.classes:
        raise ValueError(f"unknown class {cls}")
    cdef = cfg.classes[cls]
    zone, side = _zone_and_side(code, item, cfg)
    cat, reason = suggest_severity(cdef, length_mm, zone, cfg.severity)
    flags = [f"{cdef.label} is expected only on {'/'.join(cdef.sides)}"] if cdef.sides and side and side not in cdef.sides else []
    return {"class": cls, "severity_suggested": cat, "severity_reason": f"{why}; {reason}", "flags": flags}


def _clean_bbox(bbox: dict | None) -> dict:
    try:
        x0, y0, x1, y1 = (float(bbox[k]) for k in ("x_min", "y_min", "x_max", "y_max"))  # type: ignore[index]
    except (TypeError, KeyError, ValueError):
        raise ValueError("draw a box first") from None
    x0, x1 = sorted((min(max(x0, 0.0), 1.0), min(max(x1, 0.0), 1.0)))
    y0, y1 = sorted((min(max(y0, 0.0), 1.0), min(max(y1, 0.0), 1.0)))
    if x1 - x0 < 0.004 or y1 - y0 < 0.004:
        raise ValueError("the box is too small; drag a larger box")
    return {"x_min": round(x0, 4), "y_min": round(y0, 4), "x_max": round(x1, 4), "y_max": round(y1, 4)}


@_locked
def apply_action(ws: Workspace, cfg: Config, code: str, action: str, by: str | None = None,
                 reason: str | None = None, detection_id: str | None = None, note: str | None = None,
                 cls: str | None = None, bbox: dict | None = None) -> dict:
    items = (ws.read("run") or {}).get("items", {})
    if code not in items:
        raise KeyError(f"unknown position code {code}")
    item = items[code]
    if item.get("status") != "inspected":
        raise ValueError(f"{code} has no photo to review ({item.get('status')}: {item.get('reason')})")
    review = ws.read("review") or empty_review()
    rp = review["points"].setdefault(code, {"state": "pending", "reason": None, "removed": {}, "by": None, "at": None})
    rp.setdefault("removed", {})
    added = rp.setdefault("added", {})
    relabeled = rp.setdefault("relabeled", {})
    changes_package = False
    if action in ("add_detection", "relabel_detection"):
        if analysis_status(item) == NOT_ANALYSED:
            raise ValueError(f"{code} was not run through the model; select it for the model run before editing its findings")
        if rp["state"] == "failed":
            raise ValueError("restore the photo before editing its findings")
    if action == "approve":
        if analysis_status(item) == NOT_ANALYSED:
            raise ValueError(f"{code} was not run through the model, so there is nothing to approve")
        if rp["state"] == "failed":
            raise ValueError("restore the photo before approving it")
        rp.update(state="approved", by=by, at=now_iso())
    elif action == "reset":
        if rp["state"] == "failed":
            changes_package = True
        rp.update(state="pending", reason=None, by=by, at=now_iso())
    elif action == "fail":
        if not (reason or "").strip():
            raise ValueError("give a reason, e.g. 'blurred' or 'wrong side'")
        rp.update(state="failed", reason=reason.strip(), by=by, at=now_iso())
        changes_package = True
    elif action == "add_detection":
        box = _clean_bbox(bbox)
        w, h, mmpp = item.get("image_width"), item.get("image_height"), item.get("mm_per_px")
        length_mm = width_mm = None
        if w and h and mmpp:                      # mm per px refers to the WebP, so measure the box on the WebP
            sides_px = sorted([(box["x_max"] - box["x_min"]) * w, (box["y_max"] - box["y_min"]) * h])
            length_mm, width_mm = round(sides_px[1] * mmpp, 1), round(sides_px[0] * mmpp, 1)
        did = str(ULID())
        added[did] = {"detection_id": did, "confidence": 1.0, "bbox": box, "length_mm": length_mm, "width_mm": width_mm,
                      **_class_fields(cfg, str(cls or ""), length_mm, code, item, "drawn by reviewer"),
                      "model_class": None, "source": "reviewer", "by": by, "at": now_iso()}
        detection_id = did
        changes_package = True
    elif action == "relabel_detection":
        if detection_id in added:
            d = added[detection_id]
            d.update(_class_fields(cfg, str(cls or ""), d.get("length_mm"), code, item, "drawn by reviewer"))
            d.update(by=by, at=now_iso())
        else:
            det = next((d for d in item.get("detections", []) if d["detection_id"] == detection_id), None)
            if det is None:
                raise KeyError(f"{code}: no detection {detection_id}")
            if cls == det["class"]:
                relabeled.pop(detection_id, None)          # back to the model's class
            else:
                label = cfg.classes[det["class"]].label if det["class"] in cfg.classes else det["class"]
                f = _class_fields(cfg, str(cls or ""), det.get("length_mm"), code, item,
                                  f"class set by reviewer (model: {label})")
                relabeled[detection_id] = {"class": f["class"], "severity_suggested": f["severity_suggested"],
                                           "severity_reason": f["severity_reason"], "flags": f["flags"],
                                           "from": det["class"], "by": by, "at": now_iso()}
        changes_package = True
    elif action == "remove_detection" and detection_id in added:
        added.pop(detection_id)                            # a hand-drawn box is simply deleted
        changes_package = True
    elif action in ("remove_detection", "restore_detection"):
        det = next((d for d in item.get("detections", []) if d["detection_id"] == detection_id), None)
        if det is None:
            raise KeyError(f"{code}: no detection {detection_id}")
        if action == "remove_detection":
            rp["removed"][detection_id] = {**{k: det[k] for k in ("detection_id", "class", "confidence", "bbox",
                                                                 "severity_suggested")},
                                           "note": (note or "").strip() or None, "by": by, "at": now_iso()}
        else:
            rp["removed"].pop(detection_id, None)
        changes_package = True
    else:
        raise ValueError(f"unknown action {action}")
    review.setdefault("history", []).append({"at": now_iso(), "by": by, "code": code, "action": action,
                                             "detection_id": detection_id, "reason": reason,
                                             **({"class": cls} if cls else {})})
    review["history"] = review["history"][-MAX_HISTORY:]
    base = begin_package_change(ws) if changes_package else None
    ws.write("review", review)
    if changes_package:
        try:
            update_package(ws, cfg, base)             # only this photo's part of the package changes
        except Exception as e:
            ws.log(f"{code}: the package could not be rebuilt after {action}: {e.__class__.__name__}: {e}; "
                   "it stays unapproved until a rebuild succeeds")
            raise
        finally:
            if action in ("remove_detection", "restore_detection", "add_detection", "relabel_detection"):
                _queue_redraw(ws, cfg, code, item, rp)    # drawn after the response; see wait_for_redraws
    return point_view(code, item, rp)


@_locked
def bulk_approve(ws: Workspace, by: str | None, only_clean: bool) -> int:
    items = (ws.read("run") or {}).get("items", {})
    review = ws.read("review") or empty_review()
    n = 0
    for code in reviewable(items):
        rp = review["points"].setdefault(code, {"state": "pending", "reason": None, "removed": {}})
        if rp.get("state") != "pending":
            continue
        if only_clean and kept_detections(items[code], rp):
            continue
        rp.update(state="approved", by=by, at=now_iso())
        n += 1
    review.setdefault("history", []).append({"at": now_iso(), "by": by, "code": "*",
                                             "action": "approve_clean" if only_clean else "approve_all", "count": n})
    ws.write("review", review)
    return n


@_locked
def approve_package(ws: Workspace, cfg: Config, by: str) -> dict[str, Any]:
    if not (by or "").strip():
        raise ValueError("enter the approver's name")
    s = summary(ws)
    if s["pending"]:
        raise ValueError(f"{s['pending']} photos still need a decision")
    build_package(ws, cfg)
    report = validate_package(ws.package_dir, cfg)
    ws.write("validation", report)
    if not report["ok"]:
        raise ValueError(f"the package has {len(report['errors'])} validation errors; fix them first")
    review = ws.read("review") or empty_review()
    review["package"] = {"approved": True, "by": by.strip(), "at": now_iso(), "fingerprint": package_fingerprint(ws)}
    review.setdefault("history", []).append({"at": now_iso(), "by": by, "code": "*", "action": "approve_package"})
    ws.write("review", review)
    return summary(ws)


@_locked
def revoke_approval(ws: Workspace, by: str | None) -> dict[str, Any]:
    review = ws.read("review") or empty_review()
    review["package"] = {"approved": False, "by": None, "at": None, "fingerprint": None}
    review.setdefault("history", []).append({"at": now_iso(), "by": by, "code": "*", "action": "revoke_approval"})
    ws.write("review", review)
    return summary(ws)


def point_view(code: str, item: dict, rp: dict | None) -> dict[str, Any]:
    """Everything the review screen shows for one photo."""
    rp = rp or {}
    removed = rp.get("removed") or {}
    relabeled = rp.get("relabeled") or {}
    dets = []
    for d in item.get("detections", []):
        r = relabeled.get(d["detection_id"])
        shown = {**d, **{k: r[k] for k in ("class", "severity_suggested", "severity_reason", "flags") if k in r}} if r else d
        dets.append({**shown, "removed": d["detection_id"] in removed, "manual": False,
                     "relabeled_from": r["from"] if r else None,
                     "removed_note": (removed.get(d["detection_id"]) or {}).get("note")})
    for d in (rp.get("added") or {}).values():
        dets.append({**d, "removed": False, "manual": True, "relabeled_from": None, "removed_note": None})
    kept = [d for d in dets if not d["removed"]]
    return {
        "code": code, "group": item.get("group"), "status": item.get("status"), "reason": item.get("reason"),
        "analysis_status": analysis_status(item),
        "review_state": (rp.get("state", "pending") if is_analysed(item) else
                         ("failed" if rp.get("state") == "failed" else None)) if item.get("status") == "inspected" else None,
        "review_reason": rp.get("reason"), "reviewed_by": rp.get("by"), "reviewed_at": rp.get("at"),
        "zone": item.get("zone"), "source": item.get("source"), "captured_at": item.get("captured_at"),
        "image_width": item.get("image_width"), "image_height": item.get("image_height"),
        "orig_width": item.get("orig_width"), "orig_height": item.get("orig_height"),
        "mm_per_px": item.get("mm_per_px"), "distance_to_target_m": item.get("distance_to_target_m"),
        "distance_source": item.get("distance_source"),
        "detections": dets, "kept_count": len(kept),
        "max_cat": max((d["severity_suggested"] for d in kept), default=None),
        "flags": sorted({f for d in kept for f in d.get("flags", [])}),
        "dropped": item.get("dropped"),
    }
