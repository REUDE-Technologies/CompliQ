"""Direct connection to CompliQ's Cloudflare storage — no dashboard login.

    D1 (database)       Cloudflare REST API  POST /accounts/{account}/d1/database/{db}/query   (API token, D1 Edit)
    R2 (image storage)  S3-compatible API    https://{account}.r2.cloudflarestorage.com       (R2 access keys)

The tool writes exactly what the dashboard's Worker reads: one inspection row, its points, its detections and
one WebP per inspected point at org/{org_id}/insp/{inspection_id}/{code}.webp. It never touches the
dashboard's own saved data; the dashboard merges turbines added here into its fleet when it loads.
Needs migration 0002_inspection_tool.sql on the database. Migration 0005_analysis_status.sql (called
0003_analysis_status.sql in older copies of the docs; the Studio checks the column, not the file name) adds
inspection_points.analysis_status, which an inspection needs when some photos were not run through the model
(selective inference); without it such an inspection is refused, and fully analysed ones publish as before.

Two ways in:
  * upload-first (ingest.py): the photos go to R2 and the inspection is written as a draft (status 'uploading',
    no findings) before the model runs; Publish then adds the findings to that draft and makes it 'published'.
  * all at once (upload): images and rows in one go, for a package that was never uploaded as a draft.
Both end in upload(), which reuses a draft's row and skips images already in R2.
"""
from __future__ import annotations

import hashlib
import json
import re
import threading
import time
import uuid
from concurrent.futures import CancelledError, ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import requests

from . import __version__

Progress = Callable[[dict[str, Any]], None]
BATCH_SIZE = 40                      # statements per D1 call (the free plan counts a batch as one query)
MAX_PARAMS = 100                     # D1's limit of bound parameters in one statement
DELETE_PARALLEL = 16                 # photos deleted from R2 at once
LEFTOVER_MIN_AGE_H = 1               # a photo folder changed more recently may be an upload still running
SECRET_FIELDS = ("api_token", "r2_secret_access_key")
ANALYSIS_STATUSES = ("analysed", "not_analysed", "failed", "unavailable")
NEED_0003 = ("The CompliQ database does not have migration 0005_analysis_status.sql (formerly "
             "0003_analysis_status.sql) yet, so it cannot show photos as 'Not analysed'. Ask the dashboard owner "
             "to apply it together with the dashboard change (docs/CLOUDFLARE_CHANGES.md), or select every photo "
             "and run the model on all of them.")
# A discard (or a delete) first hides the inspection by setting its status to 'failed', then removes its photos
# and rows. A row in that state is never published again; the discard has to finish first.
DISCARDING = ("This upload was discarded or deleted in CompliQ (perhaps on another laptop), or a discard stopped "
              "half-way. Discard it again to finish, then upload again.")


def _review_columns(d: dict) -> tuple[int | None, int | None, str]:
    """(severity_suggested, severity, review_status) of a packaged finding. Packages that record what the model found
    (model_class / model_severity) were approved in the Studio's review: the finding is published as reviewed, with
    the reviewer's CAT in severity ('corrected' when the reviewer changed the class) and the model's CAT in
    severity_suggested. Packages built before that stay as they were published before: suggested CAT only, 'pending'."""
    if "model_class" not in d:
        return d["severity_suggested"], None, "pending"
    model_cat = d.get("model_severity")
    status = "corrected" if d["model_class"] is not None and d["model_class"] != d["class"] else "confirmed"
    return (model_cat if model_cat is not None else d["severity_suggested"]), d["severity_suggested"], status


def analysis_status_of(rec: dict) -> str:
    """A package record's analysis status; records from before selective inference were all analysed."""
    if rec.get("status") != "inspected":
        return str(rec.get("status"))
    return rec.get("analysis_status") or "analysed"

# The order that picks a turbine's latest published inspection; the same as the Worker's LATEST
# (compliq-cloudflare src/inspections.ts) and idx_inspections_latest. Change both together.
LATEST_ORDER = "inspection_date DESC, published_at DESC, id DESC"
# The published inspection a trend compares with: the latest one dated before inspection ?2 of turbine ?1.
# Looked up once per inspection, not once per finding.
PREV_SQL = ("SELECT id FROM inspections WHERE turbine_id = ? AND status = 'published' AND id != ? "
            f"AND inspection_date < ? ORDER BY {LATEST_ORDER} LIMIT 1")
# Same rule the Worker runs on publish (src/inspections.ts): same class at the same position code in the previous
# published inspection (params: previous inspection id, this inspection id) -> none: new, length grew > 10 %:
# worsening, else stable; an unknown length on either side is stable. The previous point is found by its unique
# (inspection_id, position_code), then its findings by point_id, so each finding reads only a few rows.
TREND_SQL = """UPDATE detections SET trend = (
  SELECT CASE WHEN prev.id IS NULL THEN 'new'
              WHEN detections.length_mm IS NULL OR prev.length_mm IS NULL THEN 'stable'
              WHEN detections.length_mm > prev.length_mm * 1.1 THEN 'worsening'
              ELSE 'stable' END
    FROM (SELECT 1) LEFT JOIN (
      SELECT d2.id, d2.length_mm FROM inspection_points p1
        JOIN inspection_points p2 ON p2.inspection_id = ? AND p2.position_code = p1.position_code
        JOIN detections d2 ON d2.point_id = p2.id AND d2.class = detections.class AND d2.review_status != 'rejected'
       WHERE p1.id = detections.point_id
       ORDER BY d2.length_mm DESC LIMIT 1) prev)
WHERE inspection_id = ?"""
TREND_NEW_SQL = "UPDATE detections SET trend = 'new' WHERE inspection_id = ?"   # no previous inspection


# The dashboard's "current inspection" of a turbine: its latest published inspection (LATEST_ORDER).
CURRENT_SQL = ("SELECT j.id FROM inspections j WHERE j.turbine_id = t.id AND j.status = 'published' "
               "ORDER BY j.inspection_date DESC, j.published_at DESC, j.id DESC LIMIT 1")
# An inspection's findings by CAT as [[cat, count], ...]; the reviewer's CAT, else the suggested one (0: none).
# The number of findings is the sum of the counts (_findings), so findings are read once.
CATS_SQL = ("(SELECT json_group_array(json_array(sev, n)) FROM (SELECT COALESCE(d.severity, d.severity_suggested, 0) "
            "AS sev, COUNT(*) AS n FROM detections d WHERE d.inspection_id = {insp} AND d.review_status != 'rejected' "
            "GROUP BY 1))")
# Who started an upload (the name typed in the Studio, kept in its 'inspection_uploaded' activity event). Only
# looked up for unfinished uploads: the name is shown only for those, and the lookup reads the activity log.
UPLOADED_BY_SQL = ("CASE WHEN i.status = 'uploading' THEN (SELECT json_extract(e.detail_json, '$.by') "
                   "FROM activity_events e WHERE e.org_id = i.org_id AND e.type = 'inspection_uploaded' "
                   "AND json_extract(e.detail_json, '$.inspection_id') = i.id ORDER BY e.id DESC LIMIT 1) END")
NO_INSPECTION = {"current_id": None, "current_date": None, "current_published_at": None, "current_photos": None,
                 "current_findings": 0, "current_cats": {}, "current_not_analysed": 0, "drafts": []}


def _cats(value: Any) -> dict[str, int]:
    """[[3, 8], [2, 60]] (JSON text) -> {"3": 8, "2": 60}"""
    try:
        pairs = json.loads(value) if isinstance(value, str) else (value or [])
        return {str(int(c)): int(n) for c, n in pairs if c is not None}
    except (TypeError, ValueError):
        return {}


def _findings(value: Any) -> int:
    """The number of findings in a CATS_SQL value: the sum of its counts."""
    try:
        pairs = json.loads(value) if isinstance(value, str) else (value or [])
        return sum(int(n) for _c, n in pairs)
    except (TypeError, ValueError):
        return 0


def _multi_row(head: str, row: str, rows: list[list[Any]], tail: str = "",
               fixed: list[Any] | None = None) -> list[tuple[str, list[Any]]]:
    """One statement per group of rows instead of one per row (a multi-row INSERT, or an IN list), as many rows
    per statement as D1's limit of MAX_PARAMS bound parameters allows. `row` is the placeholder group of one row
    ("(?, ?, 0)"); `fixed` are parameters of `tail` that every statement repeats once. "{seq}" in `row` becomes
    the row's position, a literal that keeps the rows in order without costing a parameter."""
    fixed = list(fixed or [])
    per = max(1, (MAX_PARAMS - len(fixed)) // max(1, row.count("?")))
    out = []
    for i in range(0, len(rows), per):
        chunk = rows[i:i + per]
        groups = ", ".join(row.replace("{seq}", str(n)) for n in range(len(chunk)))
        out.append((head + groups + tail, [v for r in chunk for v in r] + fixed))
    return out


def _same_value(stored: Any, new: Any) -> bool:
    """Whether a column already holds the value that would be written (numbers compared as numbers). Anything
    unsure counts as different, so the row is written."""
    if isinstance(stored, (int, float)) and isinstance(new, (int, float)):
        return float(stored) == float(new)
    return type(stored) is type(new) and stored == new


def r2_image_key(org_id: str, inspection_id: str, code: str) -> str:
    """Where a point's clean WebP lives in R2; the same layout the dashboard Worker reads."""
    return f"org/{org_id}/insp/{inspection_id}/{code}.webp"


class CloudError(Exception):
    def __init__(self, message: str, details: list[str] | None = None):
        super().__init__(message)
        self.details = details or []


@dataclass
class CloudSettings:
    account_id: str = ""
    d1_database_id: str = ""
    api_token: str = ""
    r2_bucket: str = "compliq-files"
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    api_base: str = "https://api.cloudflare.com/client/v4"
    r2_endpoint: str = ""
    timeout_s: float = 60

    @classmethod
    def from_config(cls, cfg: Any) -> "CloudSettings":
        s = dict(cfg.get("cloudflare", {}) or {})
        keep = {k: (str(v).strip() if v is not None else "") for k, v in s.items() if k in cls.__dataclass_fields__}
        if "timeout_s" in keep:
            keep["timeout_s"] = float(keep["timeout_s"] or 60)
        return cls(**{k: v for k, v in keep.items() if v != "" or k in ("r2_endpoint",)})

    def missing(self) -> list[str]:
        names = {"account_id": "Account ID", "d1_database_id": "D1 database ID", "api_token": "API token",
                 "r2_bucket": "R2 bucket", "r2_access_key_id": "R2 access key ID",
                 "r2_secret_access_key": "R2 secret access key"}
        return [label for f, label in names.items() if not getattr(self, f)]

    @property
    def endpoint(self) -> str:
        return self.r2_endpoint or f"https://{self.account_id}.r2.cloudflarestorage.com"


# ---------------------------------------------------------------- D1 over the REST API
class D1:
    def __init__(self, s: CloudSettings):
        self.s = s
        self.url = f"{s.api_base.rstrip('/')}/accounts/{s.account_id}/d1/database/{s.d1_database_id}/query"
        self._local = threading.local()      # one HTTP session (kept-alive connections) per thread

    @property
    def http(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
            session.headers.update({"Authorization": f"Bearer {self.s.api_token}",
                                    "User-Agent": f"compliq-inspection-studio/{__version__}"})
        return session

    def _post(self, body: dict) -> list[dict]:
        last = None
        for attempt in range(4):
            try:
                r = self.http.post(self.url, json=body, timeout=self.s.timeout_s)
            except (requests.ConnectionError, requests.Timeout) as e:
                last = CloudError(f"Could not reach Cloudflare ({e.__class__.__name__}). Check the connection.")
                time.sleep(1.5 * (attempt + 1))
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = CloudError(f"Cloudflare answered {r.status_code}; try again in a minute.")
                time.sleep(1.5 * (attempt + 1))
                continue
            try:
                data = r.json()
            except ValueError:
                raise CloudError(f"Cloudflare answered {r.status_code} without JSON") from None
            if r.status_code in (401, 403) or (not data.get("success") and any(
                    e.get("code") in (10000, 9109, 7403) for e in data.get("errors", []))):
                raise CloudError("Cloudflare refused the API token. Check the token, account ID and that the "
                                 "token has 'D1: Edit' on this account.")
            if not data.get("success", False):
                msgs = [str(e.get("message", e)) for e in data.get("errors", [])] or [f"HTTP {r.status_code}"]
                raise CloudError(f"Database error: {msgs[0]}", msgs)
            return data.get("result") or []
        raise last or CloudError("Cloudflare did not answer")

    def query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        result = self._post({"sql": sql, "params": list(params)})
        return (result[0].get("results") if result else []) or []

    def batch(self, statements: list[tuple[str, list[Any]]]) -> list[list[dict]]:
        if not statements:
            return []
        result = self._post({"batch": [{"sql": sql, "params": list(p)} for sql, p in statements]})
        return [(r.get("results") or []) for r in result]


# ---------------------------------------------------------------- R2 over the S3 API
class R2:
    def __init__(self, s: CloudSettings):
        import boto3
        from botocore.config import Config

        self.bucket = s.r2_bucket
        self.s3 = boto3.client(
            "s3", endpoint_url=s.endpoint, region_name="auto",
            aws_access_key_id=s.r2_access_key_id, aws_secret_access_key=s.r2_secret_access_key,
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"},
                          retries={"max_attempts": 4, "mode": "standard"},
                          request_checksum_calculation="when_required",       # what R2 expects from new boto3
                          response_checksum_validation="when_required",
                          max_pool_connections=DELETE_PARALLEL + 8,          # parallel deletes and uploads
                          connect_timeout=15, read_timeout=s.timeout_s))

    @staticmethod
    def _explain(e: Exception) -> CloudError:
        code = getattr(e, "response", {}).get("Error", {}).get("Code", "") if hasattr(e, "response") else ""
        if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "Unauthorized"):
            return CloudError("R2 refused the access keys. Check the key ID, secret and that the key has "
                              "'Object Read & Write' on the bucket.")
        if code == "NoSuchBucket":
            return CloudError("R2 bucket not found. Check the bucket name (compliq-files).")
        return CloudError(f"R2 error: {e}")

    def check(self) -> None:
        try:
            self.s3.list_objects_v2(Bucket=self.bucket, MaxKeys=1, Prefix="org/")
        except Exception as e:
            raise self._explain(e) from None

    def sha_of(self, key: str) -> str | None:
        try:
            head = self.s3.head_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            if getattr(e, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise self._explain(e) from None
        return (head.get("Metadata") or {}).get("sha256")

    def put(self, key: str, data: bytes, sha256: str, content_type: str = "image/webp") -> None:
        try:
            self.s3.put_object(Bucket=self.bucket, Key=key, Body=data, ContentType=content_type,
                               Metadata={"sha256": sha256})
        except Exception as e:
            raise self._explain(e) from None

    def get_json(self, key: str) -> Any:
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            if getattr(e, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise self._explain(e) from None
        return json.loads(obj["Body"].read().decode("utf-8"))

    def get_json_if_changed(self, key: str, etag: str | None) -> tuple[Any, str] | None:
        """(the parsed JSON, its ETag) when the object differs from `etag`; None when it is still the same
        (a conditional GET: an unchanged object is not downloaded again). A missing object gives (None, "")."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key, **({"IfNoneMatch": etag} if etag else {}))
        except Exception as e:
            code = getattr(e, "response", {}).get("Error", {}).get("Code")
            if code in ("304", "NotModified"):
                return None
            if code in ("404", "NoSuchKey", "NotFound"):
                return None, ""
            raise self._explain(e) from None
        return json.loads(obj["Body"].read().decode("utf-8")), str(obj.get("ETag") or "")

    def get_bytes(self, key: str) -> tuple[bytes, str] | None:
        """An object's bytes and content type, or None when it isn't there."""
        try:
            obj = self.s3.get_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            if getattr(e, "response", {}).get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise self._explain(e) from None
        return obj["Body"].read(), str(obj.get("ContentType") or "")

    def delete(self, key: str) -> None:
        try:
            self.s3.delete_object(Bucket=self.bucket, Key=key)
        except Exception as e:
            raise self._explain(e) from None

    def list_keys(self, prefix: str) -> list[str]:
        return [o["key"] for o in self.list_objects(prefix)]

    def list_objects(self, prefix: str) -> list[dict[str, Any]]:
        """Every object under the prefix: key, size and last change (UTC)."""
        out: list[dict[str, Any]] = []
        token = None
        try:
            while True:
                kw = {"Bucket": self.bucket, "Prefix": prefix, **({"ContinuationToken": token} if token else {})}
                page = self.s3.list_objects_v2(**kw)
                out += [{"key": o["Key"], "size": o.get("Size", 0), "modified": o.get("LastModified"),
                         "etag": str(o.get("ETag") or "").strip('"')}
                        for o in page.get("Contents", [])]
                if not page.get("IsTruncated"):
                    return out
                token = page.get("NextContinuationToken")
        except Exception as e:
            raise self._explain(e) from None

    def list_folders(self, prefix: str) -> list[str]:
        """The "sub-folders" right under a prefix (common prefixes with delimiter "/")."""
        out: list[str] = []
        token = None
        try:
            while True:
                kw = {"Bucket": self.bucket, "Prefix": prefix, "Delimiter": "/",
                      **({"ContinuationToken": token} if token else {})}
                page = self.s3.list_objects_v2(**kw)
                out += [cp["Prefix"] for cp in page.get("CommonPrefixes", [])]
                if not page.get("IsTruncated"):
                    return out
                token = page.get("NextContinuationToken")
        except Exception as e:
            raise self._explain(e) from None

    def delete_many(self, keys: list[str], progress: Progress | None = None,
                    cancel: threading.Event | None = None) -> list[str]:
        """Deletes the objects DELETE_PARALLEL at a time (one request each; R2 answers "deleted" for a key that is
        not there, so a repeat is harmless). Returns "key: error" for the ones that failed. Stops early on cancel."""
        emit = progress or (lambda _e: None)
        total, done, failed = len(keys), 0, []
        if not keys:
            return failed
        emit({"phase": "images", "done": 0, "total": total, "message": f"Deleting photos 0 of {total}"})
        with ThreadPoolExecutor(max_workers=DELETE_PARALLEL) as pool:
            futures = {pool.submit(self.delete, k): k for k in keys}
            for f in as_completed(futures):
                if cancel is not None and cancel.is_set():
                    for other in futures:
                        other.cancel()
                try:
                    f.result()
                except CloudError as e:
                    failed.append(f"{futures[f]}: {e}")
                except CancelledError:
                    failed.append(f"{futures[f]}: not deleted (stopped)")
                    continue
                done += 1
                if done % 5 == 0 or done == total:
                    emit({"phase": "images", "done": done, "total": total,
                          "message": f"Deleting photos {done} of {total}"})
        return failed


# ---------------------------------------------------------------- the service the app uses
def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _num(v: Any) -> float | None:
    try:
        return float(v) if v not in (None, "", "—") else None
    except (TypeError, ValueError):
        return None


# Turbine details that can be edited: column -> (label, kind, min, max). Text is checked for markup because the
# dashboard shows these values as HTML.
TURBINE_FIELDS: dict[str, tuple[str, str, float | None, float | None]] = {
    "name": ("Name", "text", None, 120), "site": ("Site", "text", None, 120), "state": ("State", "text", None, 80),
    "manufacturer": ("Make", "text", None, 80), "model": ("Model", "text", None, 80),
    "blade_length_m": ("Blade length (m)", "num", 1, 150), "rotor_diameter_m": ("Rotor diameter (m)", "num", 2, 300),
    "hub_height_m": ("Hub height (m)", "num", 5, 250), "rated_power_mw": ("Rated power (MW)", "num", 0.01, 25),
    "commissioned_year": ("Commissioned", "year", 1980, None),
    "latitude": ("Latitude", "num", -90, 90), "longitude": ("Longitude", "num", -180, 180),
}
FIELD_LABELS = {k: v[0] for k, v in TURBINE_FIELDS.items()}
_MARKUP = re.compile(r"[<>]|javascript:|on\w+\s*=", re.I)
# The dashboard Worker's checkText rules for short text (compliq-cloudflare/src/auth.ts, textProblem): turbine text
# written here must pass the same check as text saved through the Worker.
_UNSAFE_SHORT = re.compile(r"[<>\"`\\\x00-\x1f\x7f]")
_WORKER_MARKUP = re.compile(r"<\s*[a-z!/?]|javascript\s*:", re.I)


def text_problem(label: str, value: Any) -> str | None:
    """The Worker's message for short text it would refuse, or None when the value is safe to store."""
    v = "" if value is None else str(value)
    if _UNSAFE_SHORT.search(v):
        return f"{label} cannot contain < > \" ` \\ or control characters."
    if _WORKER_MARKUP.search(v):
        return f"{label} cannot contain HTML or script."
    return None


def _same(a: Any, b: Any) -> bool:
    if a in (None, "") and b in (None, ""):
        return True
    if isinstance(a, (int, float)) or isinstance(b, (int, float)):
        try:
            return abs(float(a) - float(b)) < 1e-9
        except (TypeError, ValueError):
            return False
    return str(a).strip() == str(b).strip()


def validate_turbine_fields(fields: dict) -> tuple[dict, list[str]]:
    """Cleans edited turbine details. Empty clears a field, except the blade length (uploads need it).
    Unknown keys are refused. Returns (clean values, problems)."""
    clean: dict[str, Any] = {}
    problems: list[str] = []
    for k in fields:
        if k not in TURBINE_FIELDS:
            problems.append(f"{k} cannot be edited")
    for k, v in fields.items():
        if k not in TURBINE_FIELDS:
            continue
        label, kind, lo, hi = TURBINE_FIELDS[k]
        if v is None or str(v).strip() == "":
            if k == "blade_length_m":
                problems.append("blade length is needed for uploads, so it cannot be empty")
            clean[k] = None
            continue
        if kind == "text":
            t = " ".join(str(v).split())
            if _MARKUP.search(t):
                problems.append(f"{label} cannot contain < or > or script")
            elif len(t) > hi:
                problems.append(f"{label} is longer than {int(hi)} characters")
            clean[k] = t
            continue
        try:
            n = float(v)
        except (TypeError, ValueError):
            problems.append(f"{label} must be a number")
            continue
        if kind == "year":
            hi = datetime.now(timezone.utc).year + 1
            if n != int(n) or not lo <= n <= hi:
                problems.append(f"{label} must be a year between {int(lo)} and {hi}")
                continue
            clean[k] = int(n)
            continue
        if not lo <= n <= hi:
            problems.append(f"{label} must be between {lo:g} and {hi:g}")
            continue
        clean[k] = round(n, 6)
    lat_given = "latitude" in clean and clean["latitude"] is not None
    lng_given = "longitude" in clean and clean["longitude"] is not None
    if ("latitude" in fields or "longitude" in fields) and lat_given != lng_given:
        problems.append("give both latitude and longitude, or neither")
    return clean, problems


def validate_serials(serials: list) -> tuple[list[str], list[str]]:
    vals = [" ".join(str(x or "").split()) for x in list(serials)[:3]] + [""] * max(0, 3 - len(serials))
    problems = []
    if not all(vals):
        problems.append("all three blade serials (A, B, C) are needed")
    elif len({v.upper() for v in vals}) < 3:
        problems.append("the three blade serials must be different")
    if any(_MARKUP.search(v) or len(v) > 60 for v in vals):
        problems.append("blade serials must be at most 60 characters, without < or >")
    return vals, problems


class Cloud:
    def __init__(self, s: CloudSettings):
        missing = s.missing()
        if missing:
            raise CloudError("Cloudflare connection is not set up: " + ", ".join(missing) +
                             ". Fill them in under Settings → Cloudflare.")
        self.s = s
        self.d1 = D1(s)
        self._r2: R2 | None = None
        self._has_analysis: bool | None = None
        self._fleet: dict[str, tuple[str, list[dict]]] = {}   # fleet file R2 key -> (ETag, its turbines)

    def has_analysis_status(self) -> bool:
        """Whether migration 0005 (formerly 0003; inspection_points.analysis_status) is on the database."""
        if self._has_analysis is None:
            try:
                self.d1.query("SELECT analysis_status FROM inspection_points LIMIT 0")
                self._has_analysis = True
            except CloudError as e:
                # Remember only the database's own answer. A network or server failure is not cached (the next call
                # asks again), so a passing outage can't leave the app thinking the migration is missing.
                if "no such column" not in str(e).lower():
                    return False
                self._has_analysis = False
        return self._has_analysis

    @property
    def r2(self) -> R2:
        if self._r2 is None:
            self._r2 = R2(self.s)
        return self._r2

    # ---- connection -------------------------------------------------------
    def check(self) -> dict[str, Any]:
        self._has_analysis = None            # checked again: a migration may have been applied since
        orgs = self.d1.query("SELECT COUNT(*) AS n FROM organizations")
        problems = []
        try:
            self.d1.query("SELECT component, captured_at FROM inspection_points LIMIT 0")
            self.d1.query("SELECT name, added_by FROM turbines LIMIT 0")
            self.d1.query("SELECT approved_by FROM inspections LIMIT 0")
        except CloudError:
            problems.append("The database is missing migration 0002_inspection_tool.sql. In the compliq-cloudflare "
                            "folder run: npm run db:migrate:remote")
        self.r2.check()
        warnings = [] if problems or self.has_analysis_status() else [
            "Migration 0005_analysis_status.sql (formerly 0003_analysis_status.sql) is not on the database yet: "
            "inspections where only some photos went through the model can't be published until it is (see "
            "docs/CLOUDFLARE_CHANGES.md)."]
        return {"ok": not problems, "organizations": orgs[0]["n"] if orgs else 0, "problems": problems,
                "warnings": warnings, "bucket": self.s.r2_bucket}

    # ---- organizations and turbines ---------------------------------------------
    def organizations(self, wind_only: bool = True) -> list[dict]:
        """Organizations with their number of turbines. The Studio inspects blades, so by default only Wind
        organizations are listed (and REUDE itself). service and the logo come from CompliQ migration
        0007_organization_details; on a database without it every organization counts as Wind."""
        sql = """SELECT o.id, o.name, o.org_key, o.is_platform, {extra},
                        (SELECT COUNT(*) FROM turbines t WHERE t.org_id = o.id) AS turbines
                   FROM organizations o ORDER BY o.is_platform DESC, o.name COLLATE NOCASE"""
        try:
            rows = self.d1.query(sql.format(
                extra="o.service, CASE WHEN o.logo_key IS NULL THEN 0 ELSE o.logo_version END AS logo_version"))
        except CloudError as e:
            if "no such column" not in str(e).lower():
                raise
            rows = self.d1.query(sql.format(extra="NULL AS service, 0 AS logo_version"))
        if wind_only:
            rows = [r for r in rows if r.get("is_platform") or (r.get("service") or "wind") == "wind"]
        return rows

    def org_logo(self, org_id: str) -> tuple[bytes, str] | None:
        """The organization's logo (set in CompliQ's admin page), or None."""
        try:
            rows = self.d1.query("SELECT logo_key FROM organizations WHERE id = ?", [org_id])
        except CloudError as e:
            if "no such column" in str(e).lower():
                return None
            raise
        key = rows[0].get("logo_key") if rows else None
        return self.r2.get_bytes(key) if key else None

    # ---- editing a turbine's details ------------------------------------------
    def update_turbine(self, org_id: str, code: str, fields: dict, serials: list | None, expected: dict | None,
                       by: str | None) -> dict[str, Any]:
        """Saves edited details of an existing turbine to the database; the dashboard copies them into its fleet
        list the next time it loads. Only fields that differ from the database are written. `expected` is the
        database copy the form was opened with: if someone changed one of the edited fields since, nothing is
        saved. A turbine that so far is only in the dashboard's fleet is added to the database first."""
        code = str(code or "").strip()
        clean, problems = validate_turbine_fields(fields or {})
        new_serials = None
        if serials is not None:
            new_serials, more = validate_serials(serials)
            problems += more
        if problems:
            raise CloudError("Not saved: " + "; ".join(problems), problems)
        rows = self.d1.query("SELECT * FROM turbines WHERE org_id = ? AND code = ? COLLATE NOCASE "
                             "ORDER BY code = ? DESC LIMIT 1", [org_id, code, code])
        added = False
        if not rows:
            fleet = next((t for t in self.turbines(org_id) if t["code"].upper() == code.upper()), None)
            if fleet is None:
                raise CloudError(f"{code} is not a turbine of this organization any more. Reload the list.")
            merged = {**{k: fleet.get(k) for k in TURBINE_FIELDS}, **clean,
                      "blade_serials": new_serials or fleet.get("blade_serials")}
            self.ensure_turbine(org_id, {"code": fleet["code"], **merged}, by)
            rows = self.d1.query("SELECT * FROM turbines WHERE org_id = ? AND code = ? COLLATE NOCASE "
                                 "ORDER BY code = ? DESC LIMIT 1", [org_id, code, code])
            added = True
        row = dict(rows[0])
        tid = row["id"]
        cur_serials = [r["serial"] for r in self.d1.query(
            "SELECT serial FROM blades WHERE turbine_id = ? ORDER BY blade", [tid])]
        if expected is not None and not added:
            stale = [k for k in clean if k in expected and not _same(row.get(k), expected.get(k))]
            if new_serials is not None and "blade_serials" in expected and list(expected["blade_serials"] or []) != cur_serials:
                stale.append("blade serials")
            if stale:
                raise CloudError("Someone changed this turbine after you opened the form ("
                                 + ", ".join(FIELD_LABELS.get(k, k) for k in stale) + "). Reload and edit again.")
        changes = {k: [row.get(k), v] for k, v in clean.items() if not _same(row.get(k), v)}
        if new_serials is not None and new_serials != cur_serials:
            changes["blade_serials"] = [cur_serials, new_serials]
        if not changes:
            return {"updated": False, "added": added, "changes": {}, "turbine_id": tid}
        stmts: list[tuple[str, list[Any]]] = []
        cols = [k for k in changes if k in TURBINE_FIELDS]
        if cols:
            stmts.append((f"UPDATE turbines SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
                          [clean[c] for c in cols] + [tid]))
        if "blade_serials" in changes:
            for i, sn in enumerate(new_serials, start=1):
                stmts.append(("INSERT INTO blades (turbine_id, blade, serial) VALUES (?, ?, ?) "
                              "ON CONFLICT (turbine_id, blade) DO UPDATE SET serial = excluded.serial", [tid, i, sn]))
        stmts.append(("INSERT INTO activity_events (org_id, user_id, sector, type, detail_json) VALUES (?, NULL, 'wind', "
                      "'turbine_updated', ?)",
                      [org_id, json.dumps({"turbine_id": tid, "code": row["code"], "by": by, "changes": changes,
                                           "tool": f"inspection-studio {__version__}"}, default=str)]))
        self.d1.batch(stmts)
        return {"updated": True, "added": added, "changes": changes, "turbine_id": tid, "at": _now()}

    def turbines(self, org_id: str) -> list[dict]:
        """The organization's turbines: those already in the database plus those in the dashboard's fleet.
        Each comes with its current inspection (the latest published one, the dashboard's rule), that inspection's
        findings by CAT, and any unfinished upload (a draft that was never published). current_findings is the sum
        of the CAT counts (filled in below), so the findings are read once."""
        not_analysed = ("(SELECT COUNT(*) FROM inspection_points p WHERE p.inspection_id = cur.id "
                        "AND p.analysis_status = 'not_analysed')" if self.has_analysis_status() else "0")
        rows = self.d1.query(
            f"""SELECT t.id, t.code, t.name, t.site, t.state, t.latitude, t.longitude, t.manufacturer, t.model,
                      t.blade_length_m, t.rotor_diameter_m, t.hub_height_m, t.rated_power_mw, t.commissioned_year,
                      (SELECT json_group_array(serial) FROM (SELECT serial FROM blades b WHERE b.turbine_id = t.id
                         ORDER BY b.blade)) AS blade_serials,
                      (SELECT COUNT(*) FROM inspections i WHERE i.turbine_id = t.id AND i.status = 'published')
                         AS inspections,
                      cur.id AS current_id, cur.inspection_date AS current_date,
                      COALESCE(cur.published_at, cur.created_at) AS current_published_at,
                      cur.image_count AS current_photos,
                      NULL AS current_findings,
                      {CATS_SQL.format(insp="cur.id")} AS current_cats,
                      {not_analysed} AS current_not_analysed,
                      (SELECT json_group_array(json_object('id', i.id, 'inspection_date', i.inspection_date,
                                'created_at', i.created_at, 'image_count', i.image_count, 'by', {UPLOADED_BY_SQL}))
                         FROM inspections i WHERE i.turbine_id = t.id AND i.status IN ('uploading', 'failed'))
                         AS drafts
                 FROM turbines t LEFT JOIN inspections cur ON cur.id = ({CURRENT_SQL})
                WHERE t.org_id = ? ORDER BY t.code""", [org_id])
        out: dict[str, dict] = {}
        for r in rows:
            r = dict(r)
            r["blade_serials"] = json.loads(r.get("blade_serials") or "[]")
            r["current_findings"] = _findings(r.get("current_cats"))
            r["current_cats"] = _cats(r.get("current_cats"))
            r["drafts"] = json.loads(r.get("drafts") or "[]")
            r.update(in_database=True, in_dashboard=False, d1_id=r.pop("id"))
            # what the database itself holds (the edit form checks it was not changed meanwhile)
            r["db"] = {**{k: r.get(k) for k in TURBINE_FIELDS}, "blade_serials": list(r["blade_serials"])}
            out[r["code"].upper()] = r
        for t in self._dashboard_turbines(org_id):
            code = str(t.get("assetId") or "").strip()
            if not code:
                continue
            serials = [str(b) for b in (t.get("blades") or []) if str(b).strip()][:3]
            gps = t.get("gps") or {}
            lat, lng = _num(gps.get("lat")), _num(gps.get("lng"))
            if not lat and not lng:                # the dashboard stores an unknown position as 0, 0
                lat = lng = None
            known = lambda v: _num(v) or None      # ... and an unknown size or power as 0
            site = t.get("site") if str(t.get("site") or "").strip() not in ("", "—") else None
            dash = {"code": code, "name": t.get("name") or code, "site": site, "state": t.get("state") or None,
                    "latitude": lat, "longitude": lng,
                    "manufacturer": t.get("manufacturer") or None, "model": t.get("model") or None,
                    "blade_length_m": _num(t.get("bladeLength")) or (round(_num(t.get("rotorDia")) / 2, 1)
                                                                     if _num(t.get("rotorDia")) else None),
                    "rotor_diameter_m": known(t.get("rotorDia")), "hub_height_m": known(t.get("hubHeight")),
                    "rated_power_mw": known(t.get("power")),
                    "commissioned_year": int(t["commYear"]) if _num(t.get("commYear")) else None,
                    "blade_serials": serials}
            key = code.upper()
            if key in out:
                out[key]["in_dashboard"] = True
                for k, v in dash.items():          # fill gaps in the database copy from the dashboard
                    if out[key].get(k) in (None, "", []) and v not in (None, "", []):
                        out[key][k] = v
            else:
                out[key] = {**dash, "in_database": False, "in_dashboard": True, "d1_id": None, "inspections": 0,
                            **NO_INSPECTION}
        return sorted(out.values(), key=lambda r: r["code"])

    def turbine_history(self, org_id: str, code: str, limit: int = 50) -> list[dict]:
        """A turbine's inspections in CompliQ, newest upload first: published ones and unfinished uploads.
        `current` marks the current inspection on the dashboard (the latest published one, CURRENT_SQL)."""
        not_analysed = ("(SELECT COUNT(*) FROM inspection_points p WHERE p.inspection_id = i.id "
                        "AND p.analysis_status = 'not_analysed')" if self.has_analysis_status() else "0")
        rows = self.d1.query(
            f"""SELECT i.id, i.inspection_date, CASE WHEN i.status = 'failed' THEN 'uploading' ELSE i.status END
                       AS status, i.image_count, i.created_at, i.published_at, i.approved_by,
                       {CATS_SQL.format(insp="i.id")} AS cats,
                       {not_analysed} AS not_analysed,
                       {UPLOADED_BY_SQL} AS uploaded_by,
                       i.id = (SELECT j.id FROM inspections j JOIN turbines t1 ON t1.id = j.turbine_id
                                WHERE t1.org_id = ? AND t1.code = ? AND j.status = 'published'
                                ORDER BY j.inspection_date DESC, j.published_at DESC, j.id DESC LIMIT 1) AS is_current
                  FROM inspections i JOIN turbines t ON t.id = i.turbine_id
                 WHERE t.org_id = ? AND t.code = ? AND i.status IN ('uploading', 'failed', 'published')
                 ORDER BY COALESCE(i.published_at, i.created_at) DESC, i.inspection_date DESC, i.id DESC
                 LIMIT ?""", [org_id, code, org_id, code, int(limit)])
        out = []
        for r in rows:
            out.append({"id": r["id"], "inspection_date": r["inspection_date"], "status": r["status"],
                        "image_count": r["image_count"], "created_at": r["created_at"],
                        "published_at": r["published_at"], "approved_by": r["approved_by"],
                        "findings": _findings(r.get("cats")), "cats": _cats(r.get("cats")),
                        "not_analysed": r["not_analysed"], "uploaded_by": r["uploaded_by"],
                        "current": r["status"] == "published" and bool(r["is_current"])})
        return out

    def draft_for_discard(self, inspection_id: str, org_id: str) -> dict | None:
        """The unfinished upload a user asked to discard from the turbine screen: it must belong to that
        organization and not be published. Returns {id, org_id, status, code}, or None when it is not in CompliQ
        any more (already discarded)."""
        rows = self.d1.query("""SELECT i.id, i.org_id, i.status, t.code FROM inspections i
                                  JOIN turbines t ON t.id = i.turbine_id WHERE i.id = ?""", [inspection_id])
        if not rows:
            return None
        if rows[0]["org_id"] != org_id:
            raise CloudError("That upload belongs to another organization.")
        if rows[0]["status"] == "published":
            raise CloudError("This inspection is published. Delete it from its Package page instead.")
        return dict(rows[0])

    def _dashboard_turbines(self, org_id: str) -> list[dict]:
        """The turbines in the dashboard's saved fleet file. The file (up to megabytes) is kept per R2 key with its
        ETag and downloaded again only when it changed (a conditional GET)."""
        rows = self.d1.query("SELECT r2_key FROM fleet_data WHERE org_id = ? AND key = 'reude_fleet_db'", [org_id])
        if not rows:
            return []
        r2_key = rows[0]["r2_key"]
        cached = self._fleet.get(r2_key)
        try:
            fresh = self.r2.get_json_if_changed(r2_key, cached[0] if cached else None)
        except (CloudError, ValueError):
            return []
        if fresh is None and cached:
            return list(cached[1])
        data, etag = fresh if fresh is not None else (None, "")
        turbines = list((data or {}).get("turbines") or [])
        if etag:
            self._fleet[r2_key] = (etag, turbines)
        else:
            self._fleet.pop(r2_key, None)
        return list(turbines)

    def ensure_turbine(self, org_id: str, t: dict, added_by: str | None) -> str:
        """Returns the database id of turbine t in org_id, adding it (and its three blade serials) if needed."""
        code = str(t.get("code") or "").strip()
        length = _num(t.get("blade_length_m"))
        serials = [str(s).strip() for s in (t.get("blade_serials") or [])]
        problems = []
        if not code:
            problems.append("turbine code is required")
        if not length or length <= 0:
            problems.append("blade length (m) is required")
        if len(serials) != 3 or not all(serials):
            problems.append("all three blade serials (A, B, C) are required")
        # New text is checked like the Worker's checkText; values already in the database are left as they are.
        new_text = [("Turbine code", code), ("Name", t.get("name") or code)] + [
            (FIELD_LABELS[k], t.get(k)) for k in ("site", "state", "manufacturer", "model")]
        problems += [p for p in (text_problem(label, v) for label, v in new_text) if p]
        serial_problems = {i: p for i, p in ((i, text_problem(f"Blade {'ABC'[i - 1]} serial", s))
                                             for i, s in enumerate(serials[:3], start=1)) if p}
        problems += list(serial_problems.values())
        # The code typed may differ in case from the stored one (wtg-01 / WTG-01): use the stored turbine, never
        # add a second one, and never rewrite its code. An exact match wins if both spellings exist.
        rows = self.d1.query("SELECT id FROM turbines WHERE org_id = ? AND code = ? COLLATE NOCASE "
                             "ORDER BY code = ? DESC LIMIT 1", [org_id, code, code])
        stmts: list[tuple[str, list[Any]]] = []
        if rows:
            tid = rows[0]["id"]
            have = {r["blade"] for r in self.d1.query("SELECT blade FROM blades WHERE turbine_id = ?", [tid])}
            if len(have) < 3 and (len(serials) != 3 or not all(serials)):
                raise CloudError(f"{code} has no blade serials in the database yet; enter all three.")
            bad = [p for i, p in serial_problems.items() if i not in have]      # only serials that get written
            if bad:
                raise CloudError(f"Cannot save the blade serials of {code}: " + "; ".join(bad))
            stmts += _multi_row("INSERT INTO blades (turbine_id, blade, serial) VALUES ", "(?, ?, ?)",
                                [[tid, i, s] for i, s in enumerate(serials, start=1) if i not in have and s],
                                " ON CONFLICT (turbine_id, blade) DO NOTHING")
            stmts.append(("UPDATE turbines SET blade_length_m = COALESCE(blade_length_m, ?) WHERE id = ?",
                          [length, tid]))
            self.d1.batch(stmts)
            return tid
        if problems:
            raise CloudError("Cannot add the turbine: " + "; ".join(problems))
        tid = str(uuid.uuid4())
        stmts.append((
            """INSERT INTO turbines (id, org_id, code, name, site, state, latitude, longitude, manufacturer, model,
                 blade_length_m, rotor_diameter_m, hub_height_m, rated_power_mw, commissioned_year, added_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id) DO NOTHING""",
            [tid, org_id, code, t.get("name") or code, t.get("site") or None, t.get("state") or None,
             _num(t.get("latitude")), _num(t.get("longitude")), t.get("manufacturer") or None, t.get("model") or None,
             length, _num(t.get("rotor_diameter_m")), _num(t.get("hub_height_m")), _num(t.get("rated_power_mw")),
             int(_num(t.get("commissioned_year"))) if _num(t.get("commissioned_year")) else None, added_by]))
        stmts += _multi_row("INSERT INTO blades (turbine_id, blade, serial) VALUES ", "(?, ?, ?)",
                            [[tid, i, s] for i, s in enumerate(serials, start=1)],
                            " ON CONFLICT (turbine_id, blade) DO NOTHING")   # safe to repeat: a new turbine id
        self.d1.batch(stmts)
        return tid

    # ---- upload ------------------------------------------------------------
    def upload(self, pkg_dir: str | Path, org_id: str, turbine: dict, approved_by: str, approved_at: str | None,
               progress: Progress | None = None, cancel: threading.Event | None = None,
               parallel: int = 4) -> dict[str, Any]:
        emit = progress or (lambda _e: None)
        cancel = cancel or threading.Event()
        pkg = Path(pkg_dir)
        manifest = json.loads((pkg / "manifest.json").read_text(encoding="utf-8"))
        doc = json.loads((pkg / "points.json").read_text(encoding="utf-8"))
        iid = manifest["inspection_id"]
        if str(turbine.get("code", "")).upper() != str(manifest["turbine_code"]).upper():
            raise CloudError(f"This package is for {manifest['turbine_code']} but turbine {turbine.get('code')} "
                             "is selected.")
        records = list(doc["points"]) + list(doc.get("components") or [])

        emit({"phase": "checking", "message": "Checking the database"})
        self.check_schema()
        with_status = self.has_analysis_status()
        if not with_status and any(analysis_status_of(r) == "not_analysed" for r in records):
            raise CloudError(NEED_0003)
        existing = self.d1.query("SELECT id, org_id, status, turbine_id FROM inspections WHERE id = ?", [iid])
        if existing and existing[0]["org_id"] != org_id:
            raise CloudError("This inspection ID is already used by another organization. Start it as a new "
                             "inspection in the tool and approve it again.")
        if existing and existing[0]["status"] == "published":
            return self._already_published(iid, org_id, existing[0]["turbine_id"], manifest, emit)
        if existing and existing[0]["status"] == "failed":
            raise CloudError(DISCARDING)
        emit({"phase": "turbine", "message": f"Checking turbine {turbine['code']}"})
        turbine_id = self.ensure_turbine(org_id, turbine, approved_by)
        # A row that is not published yet is either a draft from the upload-first flow or an earlier attempt that
        # stopped half-way. Either way it is kept (admins see it as In progress) and its points are brought up to
        # date: only points that differ are written, and its findings are written again.
        draft = bool(existing)

        # 1. images first, so the inspection is never visible without its photos. One listing of the inspection's
        #    folder says what is there: a photo whose ETag (the MD5 of a single-part upload) matches the file is
        #    skipped, a missing one is sent without asking R2 first, any other is checked by its sha256 as before.
        sha = {f["path"]: f["sha256"] for f in manifest["files"]}
        todo = [r for r in records if r["status"] == "inspected"]
        key = lambda code: r2_image_key(org_id, iid, code)   # noqa: E731 - same layout as the Worker
        sent = skipped = 0
        lock = threading.Lock()
        emit({"phase": "images", "done": 0, "total": len(todo), "message": f"Sending {len(todo)} images"})
        in_r2 = {o["key"]: o["etag"] for o in self.r2.list_objects(f"org/{org_id}/insp/{iid}/")}

        def one(rec: dict) -> None:
            nonlocal sent, skipped
            if cancel.is_set():
                raise CloudError("Upload cancelled. Upload again to continue; images already sent are skipped.")
            code, want = rec["position_code"], sha[rec["image"]]
            data = (pkg / rec["image"]).read_bytes()
            k = key(code)
            if k in in_r2 and (in_r2[k] == hashlib.md5(data, usedforsecurity=False).hexdigest()
                               or self.r2.sha_of(k) == want):
                with lock:
                    skipped += 1
            else:
                self.r2.put(k, data, want)
                with lock:
                    sent += 1
            with lock:
                emit({"phase": "images", "done": sent + skipped, "total": len(todo), "code": code})

        with ThreadPoolExecutor(max_workers=max(1, parallel)) as pool:
            futures = [pool.submit(one, r) for r in todo]
            errors = []
            for f in as_completed(futures):
                try:
                    f.result()
                except CloudError as e:
                    errors.append(str(e))
        if errors:
            raise CloudError(errors[0] if cancel.is_set() else f"{len(errors)} images failed to upload", errors[:10])

        # 2. rows, in batches; the inspection stays 'uploading' (hidden from viewers) until the last batch.
        #    Several rows per INSERT, and every statement is safe to run twice (a batch is sent again when
        #    Cloudflare did not answer, though it may have run it).
        emit({"phase": "database", "message": "Writing the findings to the database"})
        head = [iid, org_id, turbine_id, manifest["inspection_date"], manifest["status"], manifest["schema_version"],
                manifest["model_name"], manifest["model_version"], manifest.get("source_video"),
                manifest["expected_point_count"], manifest["image_count"], manifest["detection_count"],
                approved_by, approved_at, f"inspection-studio {__version__}"]
        point_cols = ["inspection_id", "position_code", "component", "blade", "side", "point", "zone", "distance_m",
                      "frame_timestamp_ms", "captured_at", "drone_altitude_m", "status", "reason", "image_key",
                      "image_sha256", "image_width", "image_height", "image_uploaded", "mm_per_px",
                      "detection_count", "max_severity"] + (["analysis_status"] if with_status else [])
        points: list[list[Any]] = []
        dets: list[list[Any]] = []
        for rec in records:
            component = rec.get("component", "blade")
            inspected = rec["status"] == "inspected"
            rec_dets = rec.get("detections") or []
            points.append(
                [iid, rec["position_code"], component, rec.get("blade"), rec.get("side"),
                 rec.get("point") if component == "blade" else rec.get("seq"), rec.get("zone"),
                 rec.get("distance_m"), rec.get("frame_timestamp_ms"), rec.get("captured_at"),
                 rec.get("drone_altitude_m"), rec["status"], rec.get("reason"),
                 key(rec["position_code"]) if inspected else None, sha.get(rec["image"]) if inspected else None,
                 rec.get("image_width"), rec.get("image_height"), 1 if inspected else 0, rec.get("mm_per_px"),
                 len(rec_dets), max((d["severity_suggested"] for d in rec_dets), default=None)]
                + ([analysis_status_of(rec)] if with_status else []))
            for d in rec_dets:
                b = d["bbox"]
                suggested, severity, review_status = _review_columns(d)
                dets.append([d["detection_id"], d["class"], d["confidence"], b["x_min"], b["y_min"], b["x_max"],
                             b["y_max"], d.get("length_mm"), d.get("width_mm"), suggested,
                             d.get("severity_reason"), "reviewer" if d.get("source") == "reviewer" else "model",
                             rec["position_code"], severity, review_status])
        stmts: list[tuple[str, list[Any]]]
        # Every write of points and findings below runs only while the row is still a draft: a run that lost a race
        # to another laptop's publish (or to a discard) then writes nothing, and its publish step finds out.
        still_uploading = "EXISTS (SELECT 1 FROM inspections WHERE id = ? AND status = 'uploading')"
        if draft:
            # only a draft that is still a draft: a publish or a discard on another laptop may have happened while
            # the images were going up
            claimed = self.d1.query(
                """UPDATE inspections SET org_id = ?, turbine_id = ?, inspection_date = ?, package_status = ?,
                     schema_version = ?, model_name = ?, model_version = ?, source_video = ?, expected_points = ?,
                     image_count = ?, detection_count = ?, approved_by = ?, approved_at = ?, upload_tool = ?
                   WHERE id = ? AND status = 'uploading' RETURNING id""", head[1:] + [iid])
            if not claimed:
                return self._not_a_draft_any_more(iid, org_id, manifest, emit)
            # Only what changed is rewritten: the findings of an earlier attempt go, points no longer in the package
            # go, unchanged points stay as they are.
            still_draft = " AND " + still_uploading
            have = {r["position_code"]: r for r in self.d1.query(
                f"SELECT id, {', '.join(point_cols[1:])} FROM inspection_points WHERE inspection_id = ?", [iid])}
            codes = {p[1] for p in points}
            stmts = [("DELETE FROM detections WHERE inspection_id = ?" + still_draft, [iid, iid])]
            stmts += _multi_row("DELETE FROM inspection_points WHERE id IN (", "?",     # points no longer there
                                [[r["id"]] for c, r in have.items() if c not in codes], ")" + still_draft,
                                fixed=[iid])
            points = [p for p in points if not (p[1] in have and all(
                _same_value(have[p[1]].get(c), v) for c, v in zip(point_cols[1:], p[1:])))]
        else:
            stmts = [(
                """INSERT INTO inspections (id, org_id, turbine_id, inspection_date, status, package_status,
                     schema_version, model_name, model_version, source_video, expected_points, image_count,
                     detection_count, approved_by, approved_at, upload_tool)
                   VALUES (?, ?, ?, ?, 'uploading', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (id) DO NOTHING""", head)]
        stmts += _multi_row(
            f"INSERT INTO inspection_points ({', '.join(point_cols)}) SELECT * FROM (VALUES ",
            "(" + ", ".join("?" * len(point_cols)) + ")", points,
            f") WHERE {still_uploading} ON CONFLICT (inspection_id, position_code) DO UPDATE SET "
            + ", ".join(f"{c} = excluded.{c}" for c in point_cols[2:]), fixed=[iid])
        stmts += _multi_row(
            """INSERT INTO detections (id, point_id, inspection_id, class, confidence, x_min, y_min, x_max, y_max,
                 length_mm, width_mm, severity_suggested, severity_reason, source, severity, review_status)
               SELECT v.column2, p.id, p.inspection_id, v.column3, v.column4, v.column5, v.column6, v.column7,
                      v.column8, v.column9, v.column10, v.column11, v.column12, v.column13, v.column15, v.column16
                 FROM (VALUES """,
            "({seq}, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", dets,
            """) v JOIN inspection_points p ON p.inspection_id = ? AND p.position_code = v.column14
                WHERE NOT EXISTS (SELECT 1 FROM detections d WHERE d.id = v.column2 AND d.inspection_id = ?)
                  AND """ + still_uploading + """
                ORDER BY v.column1""", fixed=[iid, iid, iid])
        try:
            for i in range(0, len(stmts), BATCH_SIZE):
                if cancel.is_set():
                    raise CloudError("Upload cancelled before publishing. Upload again to finish.")
                self.d1.batch(stmts[i:i + BATCH_SIZE])
                emit({"phase": "database", "done": min(i + BATCH_SIZE, len(stmts)), "total": len(stmts)})
            # 3. trend + publish: from here on the dashboard shows it to everyone in the organization. The event is
            #    logged and the status changed only by the run that publishes it, so a repeated batch does nothing.
            emit({"phase": "publishing", "message": "Publishing"})
            # Only a row that is still 'uploading' becomes published (a discard may have started meanwhile). The
            # activity line comes first, in the same transaction and on the same condition, so only the run that
            # publishes writes it, and a batch sent twice logs it once.
            published_at = _now()
            done = self.d1.batch([
                self._trend_statement(turbine_id, iid, manifest["inspection_date"]),
                ("INSERT INTO activity_events (org_id, user_id, sector, type, detail_json) SELECT ?, NULL, 'wind', "
                 "'inspection_published', ? WHERE EXISTS (SELECT 1 FROM inspections WHERE id = ? "
                 "AND status = 'uploading')",
                 [org_id, json.dumps({"inspection_id": iid, "turbine": manifest["turbine_code"],
                                      "approved_by": approved_by, "tool": f"inspection-studio {__version__}"}), iid]),
                ("UPDATE inspections SET status = 'published', published_at = ? WHERE id = ? AND status = 'uploading' "
                 "RETURNING id", [published_at, iid]),
            ])
            claimed = len(done) > 2 and bool(done[2])
            if not claimed:   # this run's own publish, sent again because Cloudflare's answer was lost
                again = self.d1.query("SELECT status, published_at FROM inspections WHERE id = ?", [iid])
                claimed = bool(again) and again[0]["status"] == "published" \
                    and again[0]["published_at"] == published_at
        except CloudError as e:
            if not draft:   # a new row is removed again; a draft stays a draft and Publish can be repeated
                try:
                    self.d1.query("DELETE FROM inspections WHERE id = ? AND status != 'published'", [iid])
                except CloudError:
                    pass
            if "UNIQUE constraint failed: detections.id" in str(e):
                raise CloudError("A detection ID in this package is already used by another inspection. Re-run "
                                 "the photos with 'Re-process every photo' to get new IDs.") from None
            raise
        if not claimed:
            return self._not_a_draft_any_more(iid, org_id, manifest, emit)
        result = {"status": "published", "inspection_id": iid, "org_id": org_id, "turbine_id": turbine_id,
                  "from_draft": draft,
                  "turbine_code": manifest["turbine_code"], "images_sent": sent, "images_already_there": skipped,
                  "detections": manifest["detection_count"], "finished_at": _now()}
        # Published: the turbine's later inspections may now compare with this one
        trends_error = self._recompute_trends_safely(turbine_id, skip=iid)
        if trends_error:
            result["trends_error"] = trends_error
        # Photos dropped in review leave R2: only those exact keys of this inspection, and only when no row of the
        # published inspection points at them (what was published decides, not this package). A failure, or not
        # being sure, just leaves them, as before.
        dropped = [key(r["position_code"]) for r in records
                   if r["status"] != "inspected" and key(r["position_code"]) in in_r2]
        if dropped:
            try:
                used = {r["image_key"] for r in self.d1.query(
                    "SELECT image_key FROM inspection_points WHERE inspection_id = ? AND image_key IS NOT NULL", [iid])}
            except CloudError:
                used = None
            dropped = [k for k in dropped if used is not None and k not in used]
            if dropped:
                self.r2.delete_many(dropped)
        emit({"phase": "done", **result})
        return result

    def _not_a_draft_any_more(self, iid: str, org_id: str, manifest: dict, emit: Progress) -> dict[str, Any]:
        """The draft stopped being 'uploading' during the upload: published from another laptop (then it is done),
        or discarded / being discarded (then it must not be published)."""
        row = self.inspection_row(iid)
        if row and row["status"] == "published" and row["org_id"] == org_id:
            return self._already_published(iid, org_id, row["turbine_id"], manifest, emit)
        raise CloudError(DISCARDING)

    def _already_published(self, iid: str, org_id: str, turbine_id: str | None, manifest: dict,
                           emit: Progress) -> dict[str, Any]:
        """The inspection is published: by another laptop, or by an earlier attempt of this one whose answer never
        arrived. In the second case nothing relabelled the turbine's later inspections, so that is done here (it
        changes nothing when it was already done)."""
        result = {"status": "published", "inspection_id": iid, "already_published": True,
                  "org_id": org_id, "turbine_code": manifest["turbine_code"], "images_sent": 0,
                  "images_already_there": manifest["image_count"]}
        if turbine_id:
            trends_error = self._recompute_trends_safely(turbine_id)
            if trends_error:
                result["trends_error"] = trends_error
        emit({"phase": "done", "message": "Already published"})
        return result

    # ---- trend labels ---------------------------------------------------------
    def _trend_statement(self, turbine_id: str, inspection_id: str, inspection_date: str) -> tuple[str, list[Any]]:
        """The UPDATE that labels an inspection's findings new / stable / worsening against the turbine's
        previous published inspection, which is looked up here once."""
        prev = self.d1.query(PREV_SQL, [turbine_id, inspection_id, inspection_date])
        if not prev:
            return TREND_NEW_SQL, [inspection_id]
        return TREND_SQL, [prev[0]["id"], inspection_id]

    def recompute_trends(self, turbine_id: str, skip: str | None = None) -> int:
        """Labels the findings of every published inspection of the turbine again, oldest first, after a publish
        or a delete changed which inspection comes before which (skip: one just labelled). Returns how many."""
        rows = self.d1.query(
            """SELECT x.id, (SELECT p.id FROM inspections p WHERE p.turbine_id = x.turbine_id AND p.status = 'published'
                               AND p.id != x.id AND p.inspection_date < x.inspection_date
                             ORDER BY p.inspection_date DESC, p.published_at DESC, p.id DESC LIMIT 1) AS prev
                 FROM inspections x WHERE x.turbine_id = ? AND x.status = 'published'
                ORDER BY x.inspection_date, x.published_at, x.id""", [turbine_id])
        stmts = [(TREND_SQL, [r["prev"], r["id"]]) if r["prev"] else (TREND_NEW_SQL, [r["id"]])
                 for r in rows if r["id"] != skip]
        for i in range(0, len(stmts), BATCH_SIZE):
            self.d1.batch(stmts[i:i + BATCH_SIZE])
        return len(stmts)

    def _recompute_trends_safely(self, turbine_id: str, skip: str | None = None) -> str | None:
        """recompute_trends after a publish or delete that already happened: a failure must not report that
        publish or delete as failed, so it is returned as a message instead."""
        try:
            self.recompute_trends(turbine_id, skip)
        except CloudError as e:
            return f"Trend labels of this turbine's other inspections were not updated: {e}"
        return None

    # ---- upload-first drafts --------------------------------------------------
    def inspection_row(self, inspection_id: str) -> dict | None:
        rows = self.d1.query("SELECT id, org_id, turbine_id, status FROM inspections WHERE id = ?", [inspection_id])
        return dict(rows[0]) if rows else None

    def write_draft(self, *, inspection_id: str, org_id: str, turbine_id: str, inspection_date: str,
                    schema_version: str, blade_length_m: float | None, source_video: str | None,
                    images: dict[str, dict], unavailable: dict[str, str], by: str, turbine_code: str) -> None:
        """The inspection as a draft: status 'uploading', one point per position with its image, no findings.
        images: code -> {"key", "sha256", "width", "height", "group"}; unavailable: code -> reason.
        Safe to repeat: the row is kept (or added) and its points are written again."""
        from .scheme import distance_m, parse_blade_code, parse_component_code, zone_for

        row = self.inspection_row(inspection_id)
        if row and row["status"] == "published":
            raise CloudError("This inspection is already published; it cannot become a draft again.")
        if row and row["org_id"] != org_id:
            raise CloudError("This inspection ID is already used by another organization.")
        if row and row["status"] == "failed":
            raise CloudError(DISCARDING)
        package_status = "partial" if unavailable else "complete"
        common = [inspection_date, package_status, schema_version, "pending", "pending", source_video, 240,
                  len(images), 0, f"inspection-studio {__version__}"]
        stmts: list[tuple[str, list[Any]]] = []
        if row:
            # still a draft? (another laptop may have published or discarded it since it was read)
            claimed = self.d1.query("""UPDATE inspections SET turbine_id = ?, inspection_date = ?, package_status = ?,
                               schema_version = ?, model_name = ?, model_version = ?, source_video = ?,
                               expected_points = ?, image_count = ?, detection_count = ?, upload_tool = ?
                             WHERE id = ? AND status = 'uploading' RETURNING id""",
                                    [turbine_id] + common + [inspection_id])
            if not claimed:
                now = self.inspection_row(inspection_id)
                if now and now["status"] == "published":
                    raise CloudError("This inspection is already published; it cannot become a draft again.")
                raise CloudError(DISCARDING)
            stmts.append(("DELETE FROM inspection_points WHERE inspection_id = ? AND EXISTS (SELECT 1 FROM "
                          "inspections WHERE id = ? AND status = 'uploading')", [inspection_id, inspection_id]))
        else:
            # the upload is logged with the new row, and only if the row is not there yet, so that a repeated batch
            # (sent again when Cloudflare did not answer) neither fails nor logs it twice
            stmts.append(("INSERT INTO activity_events (org_id, user_id, sector, type, detail_json) SELECT ?, NULL, "
                          "'wind', 'inspection_uploaded', ? WHERE NOT EXISTS (SELECT 1 FROM inspections WHERE id = ?)",
                          [org_id, json.dumps({"inspection_id": inspection_id, "turbine": turbine_code, "by": by,
                                               "images": len(images),
                                               "tool": f"inspection-studio {__version__}"}), inspection_id]))
            stmts.append(("""INSERT INTO inspections (id, org_id, turbine_id, inspection_date, status, package_status,
                               schema_version, model_name, model_version, source_video, expected_points, image_count,
                               detection_count, upload_tool)
                             VALUES (?, ?, ?, ?, 'uploading', ?, ?, ?, ?, ?, ?, ?, ?, ?)
                             ON CONFLICT (id) DO NOTHING""",
                          [inspection_id, org_id, turbine_id] + common))
        with_status = self.has_analysis_status()   # draft photos are 'not_analysed' until the findings are published
        points: list[list[Any]] = []
        for code in sorted(set(images) | set(unavailable)):
            img = images.get(code)
            blade = parse_blade_code(code)
            if blade:
                b, side, point = blade
                where = ["blade", b, side, point, zone_for(point), distance_m(point, blade_length_m)]
            else:
                comp, seq = parse_component_code(code)  # type: ignore[misc]
                where = [comp, None, None, seq, None, None]
            if img:
                points.append([inspection_id, code] + where + ["inspected", None, img["key"], img["sha256"],
                                                              img["width"], img["height"], 1]
                              + (["not_analysed"] if with_status else []))
            else:
                points.append([inspection_id, code] + where + ["unavailable", unavailable[code], None, None,
                                                              None, None, 0]
                              + (["unavailable"] if with_status else []))
        # several points per INSERT; a point already there can only come from this same write sent again
        stmts += _multi_row(
            """INSERT INTO inspection_points (inspection_id, position_code, component, blade, side, point, zone,
                 distance_m, status, reason, image_key, image_sha256, image_width, image_height, image_uploaded,
                 detection_count""" + (", analysis_status)" if with_status else ")") + " SELECT * FROM (VALUES ",
            "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0" + (", ?)" if with_status else ")"), points,
            ") WHERE EXISTS (SELECT 1 FROM inspections WHERE id = ? AND status = 'uploading')"
            " ON CONFLICT (inspection_id, position_code) DO NOTHING", fixed=[inspection_id])
        # the last statement reads the status back: a publish or discard on another laptop meanwhile is reported
        stmts.append(("SELECT status FROM inspections WHERE id = ?", [inspection_id]))
        last: list[list[dict]] = []
        for i in range(0, len(stmts), BATCH_SIZE):
            last = self.d1.batch(stmts[i:i + BATCH_SIZE])
        status = last[-1][0]["status"] if last and last[-1] else None
        if status == "published":
            raise CloudError("This inspection is already published; it cannot become a draft again.")
        if status != "uploading":
            raise CloudError(DISCARDING)

    def discard_draft(self, inspection_id: str, by: str | None, org_id: str | None = None,
                      progress: Progress | None = None, cancel: threading.Event | None = None) -> dict[str, Any]:
        """Hides the draft (status 'failed', so it can no longer be published), deletes its photos and then its
        rows. Refuses a published inspection. With no row (already discarded, or the upload stopped before the
        draft was written) it removes any photos left in the draft's folder. A discard that stopped half-way can
        simply be run again."""
        row = self.inspection_row(inspection_id)
        if row and row["status"] == "published":
            raise CloudError("This inspection is published. Use Delete from CompliQ instead.")
        if row:
            result = self.delete(inspection_id, by, progress, cancel, draft_only=True)
            if result.get("deleted"):
                return {**result, "discarded": True}
        removed = 0
        if org_id:
            keys = self.r2.list_keys(f"org/{org_id}/insp/{inspection_id}/")
            failed = self.r2.delete_many(keys, progress, cancel)
            if failed:
                raise CloudError(f"{len(failed)} of {len(keys)} leftover photos could not be deleted. Try again.",
                                 failed[:10])
            removed = len(keys)
        return {"deleted": False, "discarded": True, "already_gone": True, "inspection_id": inspection_id,
                "images_deleted": removed}

    def check_schema(self) -> None:
        try:
            self.d1.query("SELECT component FROM inspection_points LIMIT 0")
        except CloudError:
            raise CloudError("The database is missing migration 0002_inspection_tool.sql. In the compliq-cloudflare "
                             "folder run: npm run db:migrate:remote") from None

    # ---- delete ------------------------------------------------------------
    def delete(self, inspection_id: str, by: str | None, progress: Progress | None = None,
               cancel: threading.Event | None = None, draft_only: bool = False) -> dict[str, Any]:
        """Hides the inspection first (one UPDATE to status 'failed', so customers never see it with photos
        missing and nobody can publish it meanwhile), then the photos (every point's image plus anything else in
        the inspection's folder, DELETE_PARALLEL at a time), then the rows. The rows go only when every photo is
        gone, so a stopped or failed delete can simply be run again, and no photo is left without a row.
        draft_only: refuse (and never touch) an inspection that is published."""
        emit = progress or (lambda _e: None)
        rows = self.d1.query("UPDATE inspections SET status = 'failed' WHERE id = ?"
                             + (" AND status IN ('uploading', 'failed')" if draft_only else "")
                             + " RETURNING org_id, turbine_id, published_at", [inspection_id])
        if not rows:
            row = self.inspection_row(inspection_id)
            if row and row["status"] == "published":
                raise CloudError("This inspection is published. Use Delete from CompliQ instead.")
            return {"deleted": False, "inspection_id": inspection_id, "message": "Not in the database"}
        org_id = rows[0]["org_id"]
        emit({"phase": "listing", "message": "Listing the photos"})
        prefix = f"org/{org_id}/insp/{inspection_id}/"
        keys = set(self.r2.list_keys(prefix))           # what is really in the inspection's folder
        keys |= {r["image_key"] for r in self.d1.query(  # plus any point image kept somewhere else
            "SELECT image_key FROM inspection_points WHERE inspection_id = ? AND image_key IS NOT NULL", [inspection_id])
            if not str(r["image_key"]).startswith(prefix)}
        keys_sorted = sorted(keys)
        failed = self.r2.delete_many(keys_sorted, emit, cancel)
        if cancel is not None and cancel.is_set():
            gone = len(keys_sorted) - len(failed)
            raise CloudError(f"Stopped after deleting {gone} of {len(keys_sorted)} photos. The inspection is still in "
                             "CompliQ; delete it again to finish.")
        if failed:
            raise CloudError(f"{len(failed)} of {len(keys_sorted)} photos could not be deleted, so the inspection was "
                             "kept in CompliQ. Try again.", failed[:10])
        emit({"phase": "database", "message": "Removing the inspection from CompliQ"})
        self.d1.batch([   # the event first, only while the row is there, so a repeated batch logs it once
            ("INSERT INTO activity_events (org_id, user_id, sector, type, detail_json) SELECT ?, NULL, 'wind', "
             "'inspection_deleted', ? WHERE EXISTS (SELECT 1 FROM inspections WHERE id = ? AND status != 'published')",
             [org_id, json.dumps({"inspection_id": inspection_id, "by": by, "tool": f"inspection-studio {__version__}"}),
              inspection_id]),
            # cascades to points, detections, reviews
            ("DELETE FROM inspections WHERE id = ? AND status != 'published'", [inspection_id]),
        ])
        result = {"deleted": True, "inspection_id": inspection_id, "images_deleted": len(keys_sorted),
                  "image_errors": [], "at": _now()}
        if rows[0]["published_at"]:   # it was published (drafts never are): later inspections compare anew
            trends_error = self._recompute_trends_safely(rows[0]["turbine_id"])
            if trends_error:
                result["trends_error"] = trends_error
        return result

    # ---- photos left behind ----------------------------------------------------
    def leftovers(self, org_id: str) -> list[dict[str, Any]]:
        """Photo folders org/{org}/insp/{id}/ whose inspection is not in CompliQ (a discard or delete that stopped
        half way with the older Studio, or an upload that stopped before its draft was written). Read-only.
        Newest change first; `recent` marks a folder changed in the last hour, which may be an upload still
        running on another laptop."""
        prefix = f"org/{org_id}/insp/"
        ids = [f[len(prefix):].rstrip("/") for f in self.r2.list_folders(prefix)]
        if not ids:
            return []
        known: set[str] = set()
        for i in range(0, len(ids), 50):
            chunk = ids[i:i + 50]
            rows = self.d1.query(f"SELECT id FROM inspections WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            known |= {r["id"] for r in rows}
        now = datetime.now(timezone.utc)
        out = []
        for iid in ids:
            if iid in known:
                continue
            objs = self.r2.list_objects(f"{prefix}{iid}/")
            if not objs:
                continue
            newest = max((o["modified"] for o in objs if o["modified"]), default=None)
            age_h = (now - newest).total_seconds() / 3600 if newest else None
            out.append({"inspection_id": iid, "photos": len(objs), "bytes": sum(o["size"] or 0 for o in objs),
                        "last_change": newest.isoformat(timespec="seconds") if newest else None,
                        "recent": age_h is not None and age_h < LEFTOVER_MIN_AGE_H})
        return sorted(out, key=lambda r: r["last_change"] or "", reverse=True)

    def remove_leftovers(self, org_id: str, inspection_id: str, by: str | None, force: bool = False,
                         progress: Progress | None = None) -> dict[str, Any]:
        """Deletes one leftover folder: only when its inspection is not in CompliQ, and (unless force) only when
        nothing in it changed in the last hour."""
        if self.inspection_row(inspection_id):
            raise CloudError("That inspection is in CompliQ. Discard or delete it in the app instead.")
        objs = self.r2.list_objects(f"org/{org_id}/insp/{inspection_id}/")
        newest = max((o["modified"] for o in objs if o["modified"]), default=None)
        if newest and not force and (datetime.now(timezone.utc) - newest).total_seconds() < LEFTOVER_MIN_AGE_H * 3600:
            raise CloudError("Photos in that folder changed less than an hour ago; it may be an upload still running. "
                             "Try again later.")
        keys = [o["key"] for o in objs]
        failed = self.r2.delete_many(keys, progress)
        if failed:
            raise CloudError(f"{len(failed)} of {len(keys)} photos could not be deleted. Try again.", failed[:10])
        if keys:
            self.d1.query("INSERT INTO activity_events (org_id, user_id, sector, type, detail_json) "
                          "VALUES (?, NULL, 'wind', 'leftover_photos_removed', ?)",
                          [org_id, json.dumps({"inspection_id": inspection_id, "photos": len(keys), "by": by,
                                               "tool": f"inspection-studio {__version__}"})])
        return {"inspection_id": inspection_id, "images_deleted": len(keys)}
