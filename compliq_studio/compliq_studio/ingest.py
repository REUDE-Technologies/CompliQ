"""Stage 1 of an inspection: upload the photos first.

    1. check the photo folder strictly: folder names and photo names must give one photo per point
    2. add or confirm the turbine and its blade details in CompliQ
    3. convert every photo to the clean WebP (the same export the run used to do) and send it to R2
    4. write the inspection to D1 as a draft: status 'uploading', every point with its image, no findings yet.
       The dashboard shows drafts to admins as "In progress" and hides them from everyone else.

The model then runs on the ORIGINAL photos (pipeline.py), reusing the WebPs made here, and Publish sends only
the findings (cloud.Cloud.upload sees the draft and skips every image that is already in R2).

Local record: <workspace>_qa/ingest.json
    {"state": "uploading" | "complete" | "discarded", "inspection_id", "org_id", "org_name", "turbine": {...},
     "turbine_id", "items": {code: {"source_sig", "sha256", "bytes", "width", "height", "quality", "key"}}, ...}
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from ulid import ULID

from . import __version__
from .cloud import Cloud, CloudError, r2_image_key
from .config import Config
from .imaging import export_webp, load_rgb, sha256_file
from .package import forget_package_base
from .pipeline import RunError, _source_sig, normalise_date
from .scanner import scan_input
from .workspace import Workspace

ProgressFn = Callable[[dict[str, Any]], None]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class IngestRequest:
    input_dir: str
    inspection_date: str                 # ISO 8601 with offset; a bare date gets the settings time zone
    org_id: str
    turbine: dict[str, Any]              # code, blade_length_m, blade_serials [A, B, C], name, site, ...
    by: str                              # who is uploading (recorded as the turbine's added_by)
    org_name: str | None = None
    blade_length_m: float | None = None  # None = the turbine's blade length
    source_video: str | None = None
    overrides: dict[str, dict] = field(default_factory=dict)
    schema_version: str | None = None
    new_inspection: bool = False


def ingest_inspection(req: IngestRequest, cfg: Config, cloud: Cloud, progress: ProgressFn | None = None,
                      cancel: threading.Event | None = None) -> dict[str, Any]:
    emit = progress or (lambda _e: None)
    cancel = cancel or threading.Event()
    tz = cfg.get("inspection.timezone", "+05:30")
    turbine = dict(req.turbine or {})
    code = str(turbine.get("code") or "").strip().upper()
    if not code:
        raise RunError("Choose the turbine")
    if not req.org_id:
        raise RunError("Choose the organization")
    if not (req.by or "").strip():
        raise RunError("Enter your name (it is recorded with the upload)")
    turbine["code"] = code
    date = normalise_date(req.inspection_date, tz)
    length = req.blade_length_m if req.blade_length_m not in (None, "") else turbine.get("blade_length_m")
    try:
        length = float(length) if length not in (None, "") else None
    except (TypeError, ValueError):
        raise RunError("Blade length must be a number of metres") from None
    if not length or length <= 0:
        raise RunError("Blade length is required: enter it for the turbine")
    turbine.setdefault("blade_length_m", length)
    schema = str(req.schema_version or cfg.get("package.schema_version", "1.0"))
    if schema not in ("1.0", "1.1"):
        raise RunError("Package format must be 1.0 or 1.1")

    # 1. the folder, strictly: folder and photo names must say which point each photo is (the photos' content
    #    is not compared, so the same picture in two folders is accepted)
    emit({"phase": "checking", "message": "Checking the photo folder"})
    scan = scan_input(req.input_dir, cfg, req.overrides, strict=True)
    if not scan.ok:
        details = list(scan.issues) + [f"{k}: {i}" for k, f in scan.folders.items() for i in f.issues]
        raise RunError("The photo folder has problems to fix before uploading", details)
    plan = scan.plan(include_components=schema == "1.1")
    todo = [it for it in plan if it.photo is not None]
    if not todo:
        raise RunError("No photos to upload")

    # 2. the local workspace and the inspection ID (kept when the same turbine and date is uploaded again)
    out = cfg.output_dir
    key = Workspace.key_for(code, date)
    ws = Workspace(out, key)
    previous = ws.read("inspection") if ws.exists() else None
    published = (ws.read("upload") or {}).get("status") == "published"
    if previous and (req.new_inspection or published):
        if published and not req.new_inspection:
            raise RunError(f"{key} is already published. Start it as a new inspection to upload it again.")
        n = 2
        while Workspace(out, f"{key}-{n}").exists():
            n += 1
        ws, previous = Workspace(out, f"{key}-{n}"), None
    ws.qa_dir.mkdir(parents=True, exist_ok=True)
    forget_package_base(ws)       # this upload may rewrite WebPs: the next review edit rebuilds the whole package
    old_ingest = (ws.read("ingest") or {}) if previous else {}
    if old_ingest.get("state") == "discarded":
        old_ingest = {}
    iid = (previous or {}).get("inspection_id") or str(ULID())
    new_id = iid != (previous or {}).get("inspection_id")     # nothing can be in R2 under a new ID yet
    if old_ingest.get("org_id") and old_ingest["org_id"] != req.org_id:
        raise RunError(f"{key} was uploaded to {old_ingest.get('org_name') or 'another organization'}. Discard that "
                       "draft first, or start a new inspection.")

    emit({"phase": "turbine", "message": f"Checking turbine {code} in CompliQ", "workspace": ws.key})
    cloud.check_schema()
    row = cloud.inspection_row(iid)
    if row and row["org_id"] != req.org_id:
        raise RunError("This inspection ID is already used by another organization. Start a new inspection.")
    if row and row["status"] == "published":
        raise RunError(f"{key} is already published in CompliQ. Start a new inspection to upload it again.")
    turbine_id = cloud.ensure_turbine(req.org_id, turbine, req.by.strip())

    inspection = {
        "inspection_id": iid, "turbine_code": code, "inspection_date": date, "blade_length_m": length,
        "source_video": (req.source_video or "").strip() or None, "schema_version": schema,
        "input_dir": str(scan.input_dir), "model": (previous or {}).get("model"),
        "model_classes": (previous or {}).get("model_classes", {}),
        "unknown_model_classes": (previous or {}).get("unknown_model_classes", []),
        "camera": (previous or {}).get("camera", {}), "overrides": req.overrides,
        "cloud_target": {"org_id": req.org_id, "org_name": req.org_name, "code": code},
        "created_at": (previous or {}).get("created_at") or _now(), "updated_at": _now(), "app_version": __version__,
        "component_models": (previous or {}).get("component_models", {}),
    }
    ws.write("inspection", inspection)
    record: dict[str, Any] = {
        "state": "uploading", "inspection_id": iid, "org_id": req.org_id, "org_name": req.org_name,
        "turbine": turbine, "turbine_id": turbine_id, "by": req.by.strip(), "schema_version": schema,
        "started_at": _now(), "finished_at": None, "items": dict(old_ingest.get("items") or {}),
    }
    ws.write("ingest", record)
    ws.log(f"upload started: {ws.key} -> {req.org_name or req.org_id} / {code}, {len(todo)} photos")

    # 3. WebP + R2, a few at a time; a photo already converted and sent (same file, same WebP) is skipped
    exp = cfg.get("export", {})
    lock = threading.Lock()
    sent = skipped = done = 0
    t0 = time.perf_counter()

    def one(it) -> None:
        nonlocal sent, skipped, done
        if cancel.is_set():
            raise CloudError("Upload cancelled. Upload again to continue; photos already sent are skipped.")
        sig = _source_sig(it.photo)
        path = ws.webp_dir / f"{it.code}.webp"
        old = record["items"].get(it.code)
        if old and old.get("source_sig") == sig and path.exists() and sha256_file(path) == old.get("sha256"):
            info = {k: old[k] for k in ("width", "height", "bytes", "sha256", "quality")}
        else:
            img = load_rgb(it.photo)
            info = export_webp(img, path, int(exp.get("long_edge", 1600)), int(exp.get("webp_quality", 80)),
                               int(exp.get("max_image_bytes", 2_000_000)))
        r2_key = r2_image_key(req.org_id, iid, it.code)
        if not new_id and cloud.r2.sha_of(r2_key) == info["sha256"]:
            was_there = True
        else:
            cloud.r2.put(r2_key, path.read_bytes(), info["sha256"])
            was_there = False
        with lock:
            record["items"][it.code] = {"group": it.group, "source": str(it.photo.relative_to(scan.input_dir)),
                                        "source_sig": sig, "key": r2_key, "uploaded_at": _now(), **info}
            done += 1
            if was_there:
                skipped += 1
            else:
                sent += 1
            if done % 20 == 0:
                ws.write("ingest", record)
            elapsed = time.perf_counter() - t0
            emit({"phase": "images", "done": done, "total": len(todo), "code": it.code, "photo": it.photo.name,
                  "elapsed_s": round(elapsed, 1), "eta_s": round(elapsed / done * (len(todo) - done)),
                  "workspace": ws.key})

    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, int(cfg.get("upload.parallel", 4)))) as pool:
        futures = {pool.submit(one, it): it for it in todo}
        for f in as_completed(futures):
            try:
                f.result()
            except (CloudError, OSError, ValueError) as e:
                errors.append(f"{futures[f].code}: {e}")
    ws.write("ingest", record)
    if errors:
        ws.log(f"upload stopped: {len(errors)} photos not sent ({errors[0]})")
        msg = errors[0].split(": ", 1)[-1] if cancel.is_set() else f"{len(errors)} photos were not uploaded"
        raise CloudError(msg + ". Upload again to continue; photos already sent are skipped.", errors[:10])

    # 4. the draft in D1: hidden from viewers, "In progress" for admins
    emit({"phase": "database", "message": "Writing the draft inspection to CompliQ", "workspace": ws.key})
    unavailable = {it.code: (it.unavailable_reason or "no photo for this point") for it in plan if it.photo is None}
    cloud.write_draft(
        inspection_id=iid, org_id=req.org_id, turbine_id=turbine_id, inspection_date=date, schema_version=schema,
        blade_length_m=length, source_video=inspection["source_video"], images=record["items"],
        unavailable=unavailable, by=req.by.strip(), turbine_code=code)
    record.update(state="complete", finished_at=_now(), images_sent=sent, images_already_there=skipped,
                  image_count=len(todo), unavailable=len(unavailable))
    ws.write("ingest", record)
    ws.log(f"upload finished: {sent} photos sent, {skipped} already there; draft in CompliQ "
           f"({req.org_name or req.org_id}, {code})")
    result = {"workspace": ws.key, "state": "complete", "inspection_id": iid, "images_sent": sent,
              "images_already_there": skipped, "image_count": len(todo), "unavailable": len(unavailable),
              "org_name": req.org_name, "turbine": code}
    emit({"phase": "uploaded", **result})
    return result


def discard_draft(ws: Workspace, cloud: Cloud, by: str | None, progress: Any = None,
                  cancel: threading.Event | None = None) -> dict[str, Any]:
    """Removes a draft (never a published inspection) from CompliQ: its images first, then its rows. Local files
    stay."""
    insp = ws.read("inspection") or {}
    iid = insp.get("inspection_id")
    if not iid:
        raise RunError("This inspection has no ID yet")
    if (ws.read("upload") or {}).get("status") == "published":
        raise RunError("This inspection is published. Use Delete from CompliQ instead.")
    emit = progress or (lambda _e: None)
    result = cloud.discard_draft(iid, by, org_id=(ws.read("ingest") or {}).get("org_id"),
                                 progress=lambda e: emit({**e, "workspace": ws.key}), cancel=cancel)
    ing = ws.read("ingest") or {}
    ws.write("ingest", {**ing, "state": "discarded", "discarded_at": _now(), "discarded_by": by, "items": {}})
    ws.log(f"draft discarded from CompliQ by {by}: {result.get('images_deleted', 0)} images removed")
    return result


def ingest_summary(ws: Workspace) -> dict[str, Any] | None:
    ing = ws.read("ingest")
    if not ing:
        return None
    return {k: ing.get(k) for k in ("state", "org_id", "org_name", "turbine_id", "started_at", "finished_at",
                                    "images_sent", "images_already_there", "image_count", "unavailable",
                                    "discarded_at", "discarded_by", "by")} | {
        "turbine": {k: (ing.get("turbine") or {}).get(k) for k in ("code", "name", "blade_length_m")},
        "uploaded": len(ing.get("items") or {})}


__all__ = ["IngestRequest", "ingest_inspection", "discard_draft", "ingest_summary"]
