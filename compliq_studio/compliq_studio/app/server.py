"""Local web server for the browser app. Listens on 127.0.0.1 only; the browser UI in static/ calls /api/*.

One background job runs at a time (a model run, an upload, or making sample data); the UI polls /api/job.
"""
from __future__ import annotations

import copy
import logging
import os
import platform
import subprocess
import sys
import threading
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .. import __version__
from ..config import Config, deep_merge, load_config, save_local_settings
from ..review import now_iso
from ..detector import DEMO_MODEL, MODE_LABELS
from ..package import build_package, component_codes, effective_status, kept_detections
from ..pipeline import RunError, RunRequest, describe_model, run_inspection
from ..tiling import TileParams
from ..review import (apply_action, approve_package, bulk_approve, flush_redraws, point_view, revoke_approval,
                      summary as review_summary, wait_for_redraws)
from ..sample import SAMPLE_CAMERA, make_sample
from ..scanner import scan_input
from ..scheme import all_blade_codes, parse_blade_code, parse_component_code
from ..cloud import SECRET_FIELDS, Cloud, CloudError, CloudSettings
from ..ingest import IngestRequest, discard_draft, ingest_inspection, ingest_summary
from ..selection import ANALYSED, analysis_status, excluded_codes, save_selection
from ..validator import validate_package
from ..workspace import Workspace

STATIC = Path(__file__).resolve().parent / "static"
log = logging.getLogger(__name__)
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


def cross_site(request: Request) -> bool:
    """True when another website's page made this request (an <img>, link or script pointing here). The Studio's own
    pages send Sec-Fetch-Site: same-origin, typing the address gives "none", and tools such as curl send neither header.
    Without Sec-Fetch-Site (older browsers) an Origin header must be this app's own."""
    site = request.headers.get("sec-fetch-site")
    if site:
        return site not in ("same-origin", "none")
    origin = request.headers.get("origin")
    if origin:
        return origin.split("://", 1)[-1].rstrip("/").lower() != (request.headers.get("host") or "").lower()
    return False


class JobManager:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.job: dict[str, Any] | None = None
        self.cancel = threading.Event()

    def busy(self) -> bool:
        return bool(self.job and self.job["state"] == "running")

    def start(self, kind: str, label: str, fn: Callable[[Callable[[dict], None], threading.Event], Any],
              workspace: str | None = None, meta: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            if self.busy():
                raise HTTPException(409, f"Wait for the current job to finish: {self.job['label']}")
            self.cancel = threading.Event()
            job = {"id": uuid.uuid4().hex[:8], "kind": kind, "label": label, "state": "running",
                   "workspace": workspace, "progress": {}, "counts": {}, "events": [], "result": None, "error": None,
                   "details": [], "started_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "finished_at": None, **(meta or {})}
            self.job = job
        cancel = self.cancel

        def progress(event: dict) -> None:
            with self.lock:
                job["progress"] = event
                if "done" in event and "total" in event:
                    job["counts"] = {k: event.get(k) for k in ("done", "total", "elapsed_s", "eta_s")}
                if event.get("workspace"):
                    job["workspace"] = event["workspace"]
                if event.get("phase") != "running" or event.get("detections"):
                    job["events"] = (job["events"] + [{**event, "at": datetime.now().strftime("%H:%M:%S")}])[-40:]

        def runner() -> None:
            try:
                result = fn(progress, cancel)
                state = "cancelled" if (isinstance(result, dict) and result.get("state") == "cancelled") else "done"
                with self.lock:
                    job.update(state=state, result=result)
            except (RunError, CloudError, ValueError, FileNotFoundError, KeyError) as e:
                with self.lock:
                    job.update(state="cancelled" if "cancelled" in str(e).lower() else "error", error=str(e),
                               details=list(getattr(e, "details", []) or []))
            except Exception as e:  # unexpected: keep the trace for the log panel
                with self.lock:
                    job.update(state="error", error=f"{e.__class__.__name__}: {e}",
                               details=traceback.format_exc().splitlines()[-8:])
            finally:
                with self.lock:
                    job["finished_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

        threading.Thread(target=runner, daemon=True, name=f"job-{kind}").start()
        return job

    def snapshot(self) -> dict[str, Any] | None:
        with self.lock:
            return None if self.job is None else {**self.job, "events": list(self.job["events"])}


def public_settings(settings: dict) -> dict:
    """Settings for the browser: Cloudflare secrets are never sent back, only whether they are set."""
    out = copy.deepcopy(settings)
    cf = out.setdefault("cloudflare", {}) or {}
    for f in SECRET_FIELDS:
        cf[f"{f}_set"] = bool(cf.get(f))
        cf[f] = ""
    out["cloudflare"] = cf
    return out


def create_app(root: str | os.PathLike | None = None) -> FastAPI:
    app = FastAPI(title="CompliQ Inspection Studio", version=__version__, docs_url=None, redoc_url=None)
    jobs = JobManager()
    state: dict[str, Any] = {"cfg": load_config(root), "cfg_error": None, "cloud": None,
                             "cloud_lock": threading.Lock()}

    def _cfg_files_sig(c: Config) -> tuple:
        out = []
        for name in ("classes.yaml", "severity_rules.yaml", "settings.yaml", "settings.local.yaml"):
            try:
                st = (c.root / "config" / name).stat()
                out.append((name, st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((name, None, None))
        return tuple(out)

    state["cfg_sig"] = _cfg_files_sig(state["cfg"])

    def cfg() -> Config:
        """The settings, re-read when a file in config/ was edited (e.g. class thresholds in classes.yaml), so a
        change applies to the next run without restarting the app. A file that no longer parses keeps the last good
        settings and is reported in /api/info."""
        sig = _cfg_files_sig(state["cfg"])
        if sig != state["cfg_sig"]:
            state["cfg_sig"] = sig
            try:
                state["cfg"], state["cfg_error"] = load_config(state["cfg"].root), None
            except Exception as e:                # bad YAML, a bad value, a half-saved file
                state["cfg_error"] = f"{e} (still using the settings from before this edit)"
        return state["cfg"]

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = (request.headers.get("host") or "").rsplit(":", 1)[0]
        if host not in ALLOWED_HOSTS:  # blocks DNS-rebinding pages
            return JSONResponse({"detail": "This app only answers on localhost"}, 403)
        if request.method in ("POST", "PUT", "DELETE") and request.headers.get("x-studio") != "1":
            return JSONResponse({"detail": "Missing X-Studio header"}, 403)  # blocks cross-site form posts
        if request.method in ("GET", "HEAD") and request.url.path.startswith("/api/") and cross_site(request):
            # Other sites must not start paid Cloudflare queries, 15 MB downloads or read local results.
            return JSONResponse({"detail": "This app only answers its own pages"}, 403)
        return await call_next(request)

    def ws_or_404(key: str) -> Workspace:
        try:
            ws = Workspace(cfg().output_dir, key)
        except ValueError:
            raise HTTPException(404, "Inspection not found") from None
        if not ws.exists():
            raise HTTPException(404, "Inspection not found")
        return ws

    def guard_ws(key: str) -> None:
        snap = jobs.snapshot()
        if snap and snap["state"] == "running" and snap.get("workspace") == key:
            raise HTTPException(409, "This inspection is busy with a running job")

    # ---- basics ---------------------------------------------------------------
    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    @app.get("/api/info")
    def info() -> dict[str, Any]:
        c = cfg()
        model_path = c.resolve_path(c.get("model.path"))
        return {"version": __version__, "project": str(c.root), "output_dir": str(c.output_dir),
                "model_path": str(model_path) if model_path else None,
                "model_exists": bool(model_path and model_path.exists()), "settings": public_settings(c.settings),
                "classes": {k: {"label": v.label, "cat": [v.cat_min, v.cat_max], "threshold": v.threshold}
                            for k, v in c.classes.items()},
                "platform": platform.system(), "sample_camera": SAMPLE_CAMERA, "config_error": state["cfg_error"]}

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        return public_settings(cfg().settings)

    @app.put("/api/settings")
    def put_settings(updates: dict = Body(...)) -> dict[str, Any]:
        allowed = {"model", "tiles640", "export", "package", "inspection", "camera", "input", "components", "upload",
                   "cloudflare"}
        bad = set(updates) - allowed
        if bad:
            raise HTTPException(400, f"Unknown settings sections: {sorted(bad)}")
        merged = deep_merge(cfg().settings, updates)
        try:                               # refuse values that would stop a run, before anything is saved
            TileParams.from_settings(merged.get("tiles640"))
            if str((merged.get("model") or {}).get("mode") or "whole") not in MODE_LABELS:
                raise ValueError("model.mode must be whole or tiles640")
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        cf = updates.get("cloudflare")
        if isinstance(cf, dict):           # an empty secret field means "keep the saved one"
            for f in SECRET_FIELDS:
                if not cf.get(f):
                    cf.pop(f, None)
            for f in list(cf):
                if f.endswith("_set"):
                    cf.pop(f)
        save_local_settings(updates, cfg().root)
        try:
            state["cfg"] = load_config(cfg().root)
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return public_settings(cfg().settings)

    @app.post("/api/browse")
    def browse(body: dict = Body(...)) -> dict[str, Any]:
        kind = body.get("kind", "folder")
        initial = body.get("initial") or str(cfg().root)
        script = ("import sys,tkinter as tk\nfrom tkinter import filedialog\nr=tk.Tk();r.withdraw()\n"
                  "r.attributes('-topmost',True)\n"
                  + ("p=filedialog.askdirectory(initialdir=sys.argv[1])\n" if kind == "folder" else
                     "p=filedialog.askopenfilename(initialdir=sys.argv[1],filetypes=[('Model','*.pt *.onnx'),"
                     "('All','*.*')])\n")
                  + "print(p or '')")
        try:
            out = subprocess.run([sys.executable, "-c", script, initial], capture_output=True, text=True,
                                 timeout=600)
        except (OSError, subprocess.TimeoutExpired) as e:
            return {"path": None, "error": f"Could not open a file dialog ({e}); type the path instead."}
        if out.returncode != 0:
            return {"path": None, "error": "No file dialog on this computer; type or paste the path instead."}
        return {"path": out.stdout.strip() or None}

    # ---- CompliQ (Cloudflare) -----------------------------------------------------
    def cloud() -> Cloud:
        """One cloud client for the app (its connections, schema checks and fleet file are reused), made again
        when the Cloudflare settings change."""
        try:
            settings = CloudSettings.from_config(cfg())
            with state["cloud_lock"]:
                if state.get("cloud") is None or state["cloud"].s != settings:
                    state["cloud"] = Cloud(settings)
                return state["cloud"]
        except CloudError as e:
            raise HTTPException(400, str(e)) from None

    def cloud_call(fn):
        try:
            return fn()
        except CloudError as e:
            raise HTTPException(502, str(e)) from None

    @app.post("/api/cloud/test")
    def cloud_test() -> dict[str, Any]:
        c = cloud()
        return cloud_call(c.check)

    @app.get("/api/cloud/orgs")
    def cloud_orgs() -> list[dict[str, Any]]:
        c = cloud()
        return cloud_call(c.organizations)

    @app.get("/api/cloud/turbines")
    def cloud_turbines(org_id: str) -> list[dict[str, Any]]:
        """The organization's turbines for the start screen, each with its runs on this laptop."""
        c = cloud()
        rows = cloud_call(lambda: c.turbines(org_id))
        mine = local_runs(org_id)
        for r in rows:
            r["local"] = mine.get(str(r["code"]).upper(), [])
        return rows

    @app.post("/api/cloud/turbines/{code}/edit")
    def cloud_turbine_edit(code: str, body: dict[str, Any]) -> dict[str, Any]:
        """Edited details of an existing turbine, saved to CompliQ (the dashboard shows them on its next load)."""
        org_id = str(body.get("org_id") or "")
        by = str(body.get("by") or "").strip()
        if not org_id or not by:
            raise HTTPException(400, "org_id and by (your name) are required")
        c = cloud()
        try:
            return c.update_turbine(org_id, code, body.get("fields") or {}, body.get("serials"),
                                    body.get("expected"), by)
        except CloudError as e:
            msg = str(e)
            if msg.startswith("Not saved"):
                raise HTTPException(400, msg) from None
            if msg.startswith("Someone changed") or "not a turbine of this organization" in msg:
                raise HTTPException(409, msg) from None
            raise HTTPException(502, msg) from None

    @app.get("/api/cloud/turbines/{code}/history")
    def cloud_turbine_history(code: str, org_id: str) -> list[dict[str, Any]]:
        c = cloud()
        rows = cloud_call(lambda: c.turbine_history(org_id, code))
        by_id = {r["inspection_id"]: r for runs in local_runs(org_id).values() for r in runs if r.get("inspection_id")}
        for r in rows:
            r["local"] = by_id.get(r["id"])
        return rows

    @app.get("/api/cloud/orgs/{org_id}/logo")
    def cloud_org_logo(org_id: str) -> Response:
        c = cloud()
        found = cloud_call(lambda: c.org_logo(org_id))
        if not found:
            raise HTTPException(404, "No logo")
        data, ctype = found
        kind = ("image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg" if data[:3] == b"\xff\xd8\xff"
                else "image/webp" if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None)
        if not kind:                      # only the three image types CompliQ accepts for logos
            raise HTTPException(404, "No logo")
        return Response(data, media_type=kind, headers={"Cache-Control": "private, max-age=86400",
                                                        "X-Content-Type-Options": "nosniff"})

    @app.post("/api/cloud/drafts/{inspection_id}/discard")
    def discard_cloud_draft(inspection_id: str, body: dict = Body(...)) -> dict[str, Any]:
        """Discards an unfinished upload shown on the turbine screen, also one started on another laptop.
        Type the turbine code to confirm. A run on this laptop that made the draft is marked discarded too."""
        org_id = str(body.get("org_id") or "")
        by = str(body.get("by") or "").strip()
        if not org_id or not by:
            raise HTTPException(400, "Choose the organization and enter your name")
        c = cloud()
        row = cloud_call(lambda: c.draft_for_discard(inspection_id, org_id))
        meta = {"inspection_id": inspection_id}
        ws = next((w for w in Workspace.list_all(cfg().output_dir)
                   if (w.read("inspection") or {}).get("inspection_id") == inspection_id), None)
        if row is None:
            # already gone (a second click, or the list was out of date): only photos left behind are removed
            if ws is not None:
                guard_ws(ws.key)
            return jobs.start("discard", "Clean up a discarded upload",
                              lambda progress, cancel: c.discard_draft(inspection_id, by, org_id=org_id,
                                                                       progress=progress, cancel=cancel), meta=meta)
        if str(body.get("confirm", "")).strip().upper() != str(row["code"]).upper():
            raise HTTPException(400, "Type the turbine code to confirm")
        if ws is not None:
            guard_ws(ws.key)
            return jobs.start("discard", f"Discard draft {ws.key}",
                              lambda progress, cancel: discard_draft(ws, c, by, progress=progress, cancel=cancel),
                              ws.key, meta=meta)
        return jobs.start("discard", f"Discard draft of {row['code']}",
                          lambda progress, cancel: c.discard_draft(inspection_id, by, org_id=org_id,
                                                                   progress=progress, cancel=cancel), meta=meta)

    @app.get("/api/local")
    def local_run(code: str, date: str) -> dict[str, Any]:
        """Whether this laptop already has an inspection of this turbine on this date (the upload reuses it)."""
        try:
            ws = Workspace(cfg().output_dir, Workspace.key_for(code.upper(), date[:10]))
        except ValueError:
            raise HTTPException(400, "Invalid turbine code or date") from None
        if not ws.exists():
            return {"exists": False, "key": ws.key}
        return {"exists": True, **local_state(ws)}

    def local_state(ws: Workspace) -> dict[str, Any]:
        insp = ws.read("inspection") or {}
        ing = ws.read("ingest") or {}
        up = ws.read("upload") or {}
        state = ("published" if up.get("status") == "published" else
                 "deleted" if up.get("status") == "deleted" else
                 "discarded" if ing.get("state") == "discarded" else
                 "uploading" if ing.get("state") == "uploading" else
                 "draft" if ing.get("state") == "complete" else "local")
        model = insp.get("model") or {}
        return {"key": ws.key, "inspection_id": insp.get("inspection_id"), "code": insp.get("turbine_code"),
                "mode": (model.get("mode") or "whole") if model else None,
                "inspection_date": insp.get("inspection_date"), "state": state, "ran": ws.qa_file("run").exists(),
                "input_dir": insp.get("input_dir"), "updated_at": insp.get("updated_at"),
                "org_id": (ing.get("org_id") if ing.get("state") != "discarded" else None)
                or (insp.get("cloud_target") or {}).get("org_id")}

    def local_runs(org_id: str) -> dict[str, list[dict[str, Any]]]:
        """This laptop's inspections for an organization, by turbine code (upper case), newest first.
        Runs never linked to an organization (Run without uploading) are left out."""
        out: dict[str, list[dict[str, Any]]] = {}
        for ws in Workspace.list_all(cfg().output_dir):
            try:
                st = local_state(ws)
            except (OSError, ValueError):
                continue
            if st["org_id"] != org_id or not st["code"]:
                continue
            out.setdefault(str(st["code"]).upper(), []).append(st)
        return out

    # ---- setup ----------------------------------------------------------------
    @app.post("/api/scan")
    def scan(body: dict = Body(...)) -> dict[str, Any]:
        path = (body.get("input_dir") or "").strip().strip('"')
        if not path:
            raise HTTPException(400, "Enter the photo folder")
        result = scan_input(path, cfg(), body.get("overrides") or {}, strict=bool(body.get("strict", True)))
        data = result.to_dict()
        first = next((f.photos[0] for f in result.folders.values() if f.photos), None)
        if first is not None:
            from ..photo_meta import read_meta
            data["first_capture"] = read_meta(first, cfg().get("inspection.timezone", "+05:30"))["captured_at"]
            data["demo_data"] = first.with_name(first.name + ".truth.json").exists()
        key = Workspace.key_for(data.get("suggested_turbine") or "x", data.get("suggested_date") or "0000-00-00")
        data["existing"] = Workspace(cfg().output_dir, key).exists() if data.get("suggested_turbine") else False
        return data

    @app.get("/api/device")
    def device() -> dict[str, Any]:
        """Where the model runs: the NVIDIA card (CUDA build of PyTorch, card visible) or the processor."""
        import shutil
        want = str(cfg().get("model.device") or "auto")
        try:
            import torch
            ok = bool(torch.cuda.is_available())
            out: dict[str, Any] = {"torch": torch.__version__, "cuda_build": torch.version.cuda, "cuda_ok": ok,
                                   "gpu": torch.cuda.get_device_name(0) if ok else None}
        except Exception as e:  # torch missing or broken
            out = {"torch": None, "cuda_build": None, "cuda_ok": False, "gpu": None, "error": str(e)}
        return {**out, "setting": want, "nvidia_present": shutil.which("nvidia-smi") is not None,
                "runs_on": "gpu" if out["cuda_ok"] and want != "cpu" else "cpu"}

    @app.post("/api/model")
    def model(body: dict = Body(...)) -> dict[str, Any]:
        path = (body.get("model_path") or "").strip().strip('"')
        if not path:
            raise HTTPException(400, "Enter the model path")
        try:
            return describe_model(path, cfg(), body.get("mode") or None, body.get("input_dir") or None)
        except FileNotFoundError as e:
            raise HTTPException(404, str(e)) from None
        except Exception as e:
            raise HTTPException(400, f"Could not load the model: {e}") from None

    @app.post("/api/run")
    def run(body: dict = Body(...)) -> dict[str, Any]:
        fields = {k: body.get(k) for k in RunRequest.__dataclass_fields__ if k in body}
        try:
            req = RunRequest(**fields)
        except TypeError as e:
            raise HTTPException(400, str(e)) from None
        if req.model_path == DEMO_MODEL and not req.camera.get("sensor_width_mm"):
            req.camera = {**SAMPLE_CAMERA, **req.camera}
        key = Workspace.key_for(req.turbine_code or "x", (req.inspection_date or "0000-00-00")[:10])
        job = jobs.start("run", f"Run {req.turbine_code} {req.inspection_date[:10]}",
                         lambda progress, cancel: run_inspection(req, cfg(), progress, cancel), key)
        return job

    def run_request_for(ws: Workspace, body: dict) -> RunRequest:
        """A model run in an existing workspace, with the folder, turbine and date it was uploaded with."""
        insp = ws.read("inspection") or {}
        if not insp.get("input_dir"):
            raise HTTPException(400, "This inspection has no photo folder recorded")
        camera = body.get("camera") if body.get("camera") is not None else (insp.get("camera") or {})
        req = RunRequest(input_dir=insp["input_dir"], turbine_code=insp["turbine_code"],
                         inspection_date=insp["inspection_date"], blade_length_m=insp.get("blade_length_m"),
                         model_path=body.get("model_path") or None, source_video=insp.get("source_video"),
                         camera=camera, overrides=insp.get("overrides") or {},
                         schema_version=insp.get("schema_version"), fresh=bool(body.get("fresh")),
                         cloud_target=insp.get("cloud_target") or {}, workspace=ws.key, mode=body.get("mode") or None)
        if req.model_path == DEMO_MODEL and not req.camera.get("sensor_width_mm"):
            req.camera = {**SAMPLE_CAMERA, **req.camera}
        return req

    @app.post("/api/ingest")
    def ingest(body: dict = Body(...)) -> dict[str, Any]:
        """Upload-first: photos to R2 and the draft to D1, then (run_after) the model on the original photos."""
        fields = {k: body.get(k) for k in IngestRequest.__dataclass_fields__ if k in body}
        try:
            ireq = IngestRequest(**fields)
        except TypeError as e:
            raise HTTPException(400, str(e)) from None
        c = cloud()
        conf = cfg()
        run_after = bool(body.get("run_after", True))
        code = str((ireq.turbine or {}).get("code") or "x").upper()
        key = Workspace.key_for(code, (ireq.inspection_date or "0000-00-00")[:10])

        def work(progress, cancel):
            res = ingest_inspection(ireq, conf, c, progress, cancel)
            if not run_after:
                return res
            ws = Workspace(conf.output_dir, res["workspace"])
            req = run_request_for(ws, {"model_path": body.get("model_path"), "camera": body.get("camera"),
                                       "fresh": body.get("fresh"), "mode": body.get("mode")})
            result = run_inspection(req, conf, progress, cancel)
            return {**result, "ingest": res}

        label = f"Upload {code} {(ireq.inspection_date or '')[:10]}" + (" and run the model" if run_after else "")
        return jobs.start("ingest", label, work, key, meta={"run_after": run_after})

    @app.post("/api/inspections/{key}/run")
    def run_existing(key: str, body: dict = Body(default={})) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        req = run_request_for(ws, body)
        return jobs.start("run", f"Run {req.turbine_code} {req.inspection_date[:10]}",
                          lambda progress, cancel: run_inspection(req, cfg(), progress, cancel), key)

    @app.post("/api/inspections/{key}/discard")
    def discard(key: str, body: dict = Body(default={})) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        insp = ws.read("inspection") or {}
        if str(body.get("confirm", "")).strip().upper() != str(insp.get("turbine_code", "")).upper():
            raise HTTPException(400, "Type the turbine code to confirm")
        c = cloud()
        return jobs.start("discard", f"Discard draft {key}",
                          lambda progress, cancel: discard_draft(ws, c, body.get("by"), progress=progress,
                                                                 cancel=cancel),
                          key, meta={"inspection_id": insp.get("inspection_id")})

    @app.post("/api/sample")
    def sample() -> dict[str, Any]:
        out = cfg().root / "samples"

        def work(progress, cancel):
            root = make_sample(out, progress=lambda d, t: progress({"phase": "sample", "done": d, "total": t}))
            return {"input_dir": str(root)}

        return jobs.start("sample", "Making sample photos", work)

    @app.get("/api/job")
    def job() -> dict[str, Any] | None:
        return jobs.snapshot()

    @app.post("/api/job/cancel")
    def cancel_job() -> dict[str, Any]:
        jobs.cancel.set()
        return {"ok": True}

    # ---- inspections ------------------------------------------------------------
    def ws_summary(ws: Workspace) -> dict[str, Any]:
        insp = ws.read("inspection") or {}
        run = ws.read("run") or {}
        items = run.get("items", {})
        validation = ws.read("validation") or {}
        upload = ws.read("upload") or {}
        dets = gaps = 0
        review = (ws.read("review") or {}).get("points", {})
        for code, it in items.items():
            status, _ = effective_status(it, review.get(code))
            if status == "inspected":
                dets += len(kept_detections(it, review.get(code, {})))
            else:
                gaps += 1
        return {"key": ws.key, "turbine_code": insp.get("turbine_code"), "inspection_date": insp.get("inspection_date"),
                "inspection_id": insp.get("inspection_id"), "schema_version": insp.get("schema_version"),
                "model": insp.get("model"), "run_state": run.get("state"), "photos": len(items) - gaps,
                "gaps": gaps, "detections": dets, "review": review_summary(ws),
                "validation_ok": validation.get("ok"), "validation_errors": len(validation.get("errors", [])),
                "upload": upload or None, "ingest": ingest_summary(ws), "updated_at": insp.get("updated_at")}

    @app.get("/api/inspections")
    def inspections() -> list[dict[str, Any]]:
        out = []
        for ws in Workspace.list_all(cfg().output_dir):
            try:                               # one unreadable folder must not hide the others
                out.append(ws_summary(ws))
            except Exception as e:
                log.warning("skipping unreadable inspection folder %s: %s: %s", ws.key, e.__class__.__name__, e)
        return out

    @app.get("/api/inspections/{key}")
    def inspection(key: str) -> dict[str, Any]:
        ws = ws_or_404(key)
        insp = ws.read("inspection") or {}
        items = (ws.read("run") or {}).get("items", {})
        review = (ws.read("review") or {}).get("points", {})
        pts = []
        comps = component_codes(items)
        for code in all_blade_codes() + comps["nacelle"] + comps["tower"]:
            it = items.get(code)
            rp = review.get(code, {})
            status, reason = effective_status(it, rp)
            kept = kept_detections(it, rp) if it and it.get("status") == "inspected" else []
            a = analysis_status(it) if status == "inspected" else None
            pts.append({"code": code, "group": (it or {}).get("group", "blade"), "status": status, "reason": reason,
                        "analysis_status": a,
                        "review_state": rp.get("state", "pending") if a == ANALYSED else None,
                        "count": len(kept), "max_cat": max((d["severity_suggested"] for d in kept), default=None),
                        "flagged": any(d.get("flags") for d in kept)})
        return {**ws_summary(ws), "inspection": insp, "points": pts, "validation": ws.read("validation"),
                "package_dir": str(ws.package_dir), "qa_dir": str(ws.qa_dir),
                "removed": sum(len(r.get("removed") or {}) for r in review.values())}

    @app.get("/api/inspections/{key}/points/{code}")
    def point(key: str, code: str) -> dict[str, Any]:
        ws = ws_or_404(key)
        items = (ws.read("run") or {}).get("items", {})
        if code not in items:
            raise HTTPException(404, "Unknown position code")
        rp = (ws.read("review") or {}).get("points", {}).get(code)
        return point_view(code, items[code], rp)

    @app.get("/api/inspections/{key}/selection")
    def get_selection(key: str) -> dict[str, Any]:
        """Every photo of the inspection with whether it goes through the model (selective inference)."""
        ws = ws_or_404(key)
        run = ws.read("run") or {}
        items = run.get("items", {})
        cache = run.get("analysed_cache") or {}
        ing = ws.read("ingest") or {}
        uploaded = (ing.get("items") or {}) if ing.get("state") != "discarded" else {}
        excluded = excluded_codes(ws)
        codes = set(uploaded) | {c for c, it in items.items() if it.get("status") == "inspected"}
        comps = component_codes({c: {"group": (uploaded.get(c) or items.get(c) or {}).get("group")} for c in codes})
        order = [c for c in all_blade_codes() if c in codes] + comps["nacelle"] + comps["tower"]
        ms = [it["inference_ms"] for it in items.values() if analysis_status(it) == ANALYSED and it.get("inference_ms")]
        photos = []
        for c in order:
            it = items.get(c)
            photos.append({"code": c, "group": (uploaded.get(c) or it or {}).get("group", "blade"),
                           "selected": c not in excluded,
                           "analysed": analysis_status(it) == ANALYSED or c in cache,
                           "detections": len((it or cache.get(c) or {}).get("detections") or []),
                           "has_image": (ws.webp_dir / f"{c}.webp").exists()})
        sel = ws.read("selection") or {}
        return {"photos": photos, "excluded": sorted(excluded), "by": sel.get("by"), "at": sel.get("at"),
                "ms_per_photo": round(sum(ms) / len(ms)) if ms else 2200, "run_state": run.get("state")}

    @app.put("/api/inspections/{key}/selection")
    def put_selection(key: str, body: dict = Body(...)) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        try:
            save_selection(ws, body.get("excluded") or [], body.get("by"))
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return get_selection(key)

    @app.get("/api/inspections/{key}/image/{code}")
    def image(key: str, code: str, kind: str = "webp") -> FileResponse:
        try:
            ws = Workspace(cfg().output_dir, key)
        except ValueError:
            raise HTTPException(404, "Inspection not found") from None
        if not (parse_blade_code(code) or parse_component_code(code)):
            raise HTTPException(404, "Unknown position code")
        if kind not in ("webp", "thumb"):     # annotated copy: a review edit may still be redrawing it
            snap = jobs.snapshot()
            busy = (snap and snap["state"] == "running" and snap.get("workspace") == key
                    and (snap["kind"] == "run" or (snap["kind"] == "ingest" and snap.get("run_after"))))
            try:                              # a running model run may be drawing the photos: only wait, never redraw
                error = wait_for_redraws(ws, code) if busy else flush_redraws(ws, cfg(), code)
            except TimeoutError as e:
                raise HTTPException(503, f"{e}; try again in a moment") from None
            if error:
                raise HTTPException(500, f"The annotated copy could not be redrawn after the last edit: {error}")
        if kind in ("thumb", "athumb"):        # small copies: photo-selection grid, findings on the run screen
            annotated = kind == "athumb"
            src = (ws.annotated_dir / f"{code}.jpg") if annotated else (ws.webp_dir / f"{code}.webp")
            path = ws.qa_dir / "thumbs" / (f"{code}.annotated.jpg" if annotated else f"{code}.jpg")
            if src.exists() and (not path.exists() or path.stat().st_mtime < src.stat().st_mtime):
                from PIL import Image
                path.parent.mkdir(parents=True, exist_ok=True)
                with Image.open(src) as im:
                    im = im.convert("RGB")
                    im.thumbnail((480, 480) if annotated else (320, 320))
                    # unique temp name: two requests for the same preview must not write one file
                    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
                    im.save(tmp, "JPEG", quality=80 if annotated else 72)
                try:
                    os.replace(tmp, path)
                except OSError:                  # another request just put its copy there (Windows: file in use)
                    tmp.unlink(missing_ok=True)
                    if not path.exists():
                        raise
        else:
            path = (ws.webp_dir / f"{code}.webp") if kind == "webp" else (ws.annotated_dir / f"{code}.jpg")
        if not path.exists():
            raise HTTPException(404, "No image for this point")
        return FileResponse(path, headers={"Cache-Control": "no-cache"})

    @app.post("/api/inspections/{key}/review")
    def review(key: str, body: dict = Body(...)) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        try:
            view = apply_action(ws, cfg(), body.get("code", ""), body.get("action", ""), by=body.get("by"),
                                reason=body.get("reason"), detection_id=body.get("detection_id"),
                                note=body.get("note"), cls=body.get("class"), bbox=body.get("bbox"))
        except KeyError as e:
            raise HTTPException(404, str(e).strip("'")) from None
        except ValueError as e:
            raise HTTPException(400, str(e)) from None
        return {"point": view, "review": review_summary(ws)}

    @app.post("/api/inspections/{key}/bulk")
    def bulk(key: str, body: dict = Body(...)) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        n = bulk_approve(ws, body.get("by"), only_clean=body.get("action") != "approve_all")
        return {"approved": n, "review": review_summary(ws)}

    @app.post("/api/inspections/{key}/approve")
    def approve(key: str, body: dict = Body(...)) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        try:
            return {"review": approve_package(ws, cfg(), body.get("by", "")), "validation": ws.read("validation")}
        except ValueError as e:
            raise HTTPException(400, str(e)) from None

    @app.post("/api/inspections/{key}/revoke")
    def revoke(key: str, body: dict = Body(default={})) -> dict[str, Any]:
        guard_ws(key)
        return {"review": revoke_approval(ws_or_404(key), body.get("by"))}

    @app.post("/api/inspections/{key}/validate")
    def validate(key: str) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        build_package(ws, cfg())
        report = validate_package(ws.package_dir, cfg())
        ws.write("validation", report)
        return {"validation": report, "review": review_summary(ws)}

    @app.post("/api/inspections/{key}/schema")
    def schema(key: str, body: dict = Body(...)) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        version = str(body.get("schema_version"))
        if version not in ("1.0", "1.1"):
            raise HTTPException(400, "Package format must be 1.0 or 1.1")
        insp = ws.read("inspection")
        insp["schema_version"] = version
        ws.write("inspection", insp)
        build_package(ws, cfg())
        report = validate_package(ws.package_dir, cfg())
        ws.write("validation", report)
        return {"validation": report, "review": review_summary(ws)}

    @app.post("/api/inspections/{key}/turbine")
    def change_turbine(key: str, body: dict = Body(...)) -> dict[str, Any]:
        """Point the package at another turbine (code + blade length). Rebuilds it, so approve it again."""
        guard_ws(key)
        ws = ws_or_404(key)
        code = str(body.get("code") or "").strip()
        length = body.get("blade_length_m")
        if not code:
            raise HTTPException(400, "Choose a turbine")
        insp = ws.read("inspection")
        insp["turbine_code"] = code
        if length not in (None, ""):
            try:
                insp["blade_length_m"] = float(length)
            except (TypeError, ValueError):
                raise HTTPException(400, "Blade length must be a number") from None
        if body.get("org_id"):
            insp["cloud_target"] = {"org_id": body["org_id"], "org_name": body.get("org_name")}
        ws.write("inspection", insp)
        build_package(ws, cfg())
        report = validate_package(ws.package_dir, cfg())
        ws.write("validation", report)
        ws.log(f"turbine changed to {code} (blade length {insp.get('blade_length_m')} m); approve again")
        return {"validation": report, "review": review_summary(ws)}

    @app.post("/api/inspections/{key}/publish")
    def publish(key: str, body: dict = Body(...)) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        s = review_summary(ws)
        if not s["package_approved"]:
            raise HTTPException(400, "Approve the package in Review first" + (
                " (it changed after approval, so approve it again)" if s["approval_voided"] else ""))
        org_id, turbine = body.get("org_id"), body.get("turbine") or {}
        ing = ws.read("ingest") or {}
        if ing.get("state") == "complete":     # uploaded first: the organization and turbine are already fixed
            org_id, turbine = ing["org_id"], ing.get("turbine") or {}
            body = {**body, "org_name": ing.get("org_name")}
        if not org_id or not turbine.get("code"):
            raise HTTPException(400, "Choose the organization and the turbine")
        c = cloud()
        conf = cfg()
        insp = ws.read("inspection") or {}

        def work(progress, cancel):
            report = validate_package(ws.package_dir, conf)
            ws.write("validation", report)
            if not report["ok"]:
                raise CloudError("The package no longer passes validation", report["errors"][:20])
            try:
                result = c.upload(ws.package_dir, org_id, turbine, s["approved_by"], s["approved_at"],
                                  progress=lambda e: progress({**e, "workspace": key}), cancel=cancel,
                                  parallel=int(conf.get("upload.parallel", 4)))
            except CloudError as e:
                ws.write("upload", {**(ws.read("upload") or {}), "status": "incomplete", "error": str(e),
                                    "details": e.details[:20], "at": now_iso()})
                ws.log(f"publish failed: {e}")
                raise
            result.update(org_name=body.get("org_name"), turbine=turbine.get("code"), approved_by=s["approved_by"])
            ws.write("upload", result)
            insp["cloud_target"] = {"org_id": org_id, "org_name": body.get("org_name")}
            ws.write("inspection", insp)
            ws.log(f"published to CompliQ ({body.get('org_name')}, {turbine.get('code')}): "
                   f"{result['images_sent']} images sent, {result['images_already_there']} already there"
                   + (", findings added to the draft" if result.get("from_draft") else "")
                   + (f"; {result['trends_error']}" if result.get("trends_error") else ""))
            return result

        return jobs.start("publish", f"Publish {key}", work, key)

    @app.post("/api/inspections/{key}/unpublish")
    def unpublish(key: str, body: dict = Body(default={})) -> dict[str, Any]:
        guard_ws(key)
        ws = ws_or_404(key)
        insp = ws.read("inspection") or {}
        if str(body.get("confirm", "")).strip().upper() != str(insp.get("turbine_code", "")).upper():
            raise HTTPException(400, "Type the turbine code to confirm")
        c = cloud()

        def work(progress, cancel):
            result = c.delete(insp["inspection_id"], body.get("by"),
                              progress=lambda e: progress({**e, "workspace": key}), cancel=cancel)
            ws.write("upload", {**(ws.read("upload") or {}), "status": "deleted", "deleted_at": now_iso(),
                                "deleted_by": body.get("by"), "images_deleted": result.get("images_deleted")})
            ws.log(f"deleted from CompliQ by {body.get('by')}: {result}")
            return result

        return jobs.start("unpublish", f"Delete {key} from CompliQ", work, key)

    @app.post("/api/inspections/{key}/open")
    def open_folder(key: str, body: dict = Body(...)) -> dict[str, Any]:
        ws = ws_or_404(key)
        target = ws.qa_dir if body.get("which") == "qa" else ws.package_dir
        if target == ws.qa_dir:               # annotated copies still being redrawn after review edits land first
            try:
                wait_for_redraws(ws, timeout=30)
            except TimeoutError:
                pass
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(target))  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(target)])
            else:
                subprocess.Popen(["xdg-open", str(target)])
        except OSError as e:
            return {"ok": False, "path": str(target), "error": str(e)}
        return {"ok": True, "path": str(target)}

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
