"""
Download a whole folder (prefix) from a Cloudflare R2 bucket, read-only.

    py download_r2_folder.py --bucket compliq-inspections --prefix Kayathar_Gamesa_G97/ --out Kayathar_Gamesa_G97

Only two kinds of request are ever sent to R2: ListObjectsV2 and GetObject. Nothing in Cloudflare is created,
changed, moved or deleted.

Credentials (an R2 API token's S3 keys), first found wins:
  1. environment variables R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY, R2_ACCOUNT_ID (or R2_ENDPOINT)
  2. Inspection Studio's config/settings.local.yaml (cloudflare: account_id, r2_access_key_id, r2_secret_access_key)
The keys are never printed or written anywhere.

What it does:
  * lists every object under the prefix, nested folders included (paged, so any number of objects)
  * downloads each file, keeping the folder structure and file names below the folder
    (e.g. Kayathar_Gamesa_G97/blade_A/PS/img.jpg -> <out>/blade_A/PS/img.jpg)
  * writes to a temporary file first and renames when complete, so a broken download never looks finished
  * on a re-run, skips files already downloaded with the right size (and MD5, where R2 provides it)
  * verifies file count, total size, each file's size, and MD5 for single-part uploads
  * writes <out>/_r2_manifest.csv (key, size, etag, last modified, local path, status) and prints a summary
Exit code 0 only when every file is present and verified.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import boto3
    from botocore.config import Config
    from botocore.exceptions import ClientError, NoCredentialsError, EndpointConnectionError
except ImportError:  # pragma: no cover
    sys.exit("boto3 is not installed. Run:  py -m pip install --user boto3   (then run this again)")

WINDOWS_BAD = re.compile(r'[<>:"|?*\x00-\x1f]')
RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


# ---------------------------------------------------------------- credentials
def _yaml_cloudflare_block(path: Path) -> dict:
    """Reads the flat `cloudflare:` block of settings.local.yaml without needing PyYAML."""
    out, inside = {}, False
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if not raw.startswith((" ", "\t")):
            inside = raw.split(":")[0].strip() == "cloudflare"
            continue
        if inside:
            m = re.match(r"\s+([A-Za-z0-9_]+):\s*(.*?)\s*$", raw)
            if m:
                v = m.group(2).split(" #")[0].strip().strip("'\"")
                out[m.group(1)] = None if v in ("", "null", "~") else v
    return out


def find_credentials(settings: Path | None) -> tuple[str, str, str, str]:
    """Returns (endpoint, access_key, secret_key, source)."""
    env = os.environ
    if env.get("R2_ACCESS_KEY_ID") and env.get("R2_SECRET_ACCESS_KEY"):
        endpoint = env.get("R2_ENDPOINT") or (f"https://{env['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com" if env.get("R2_ACCOUNT_ID") else None)
        if endpoint:
            return endpoint, env["R2_ACCESS_KEY_ID"], env["R2_SECRET_ACCESS_KEY"], "environment variables"
    candidates = [settings] if settings else []
    here = Path(__file__).resolve().parent
    candidates += [here / "config" / "settings.local.yaml", here.parent / "config" / "settings.local.yaml",
                   here.parent.parent / "config" / "settings.local.yaml"]
    for c in candidates:
        if c and c.is_file():
            cf = _yaml_cloudflare_block(c)
            if cf.get("r2_access_key_id") and cf.get("r2_secret_access_key"):
                endpoint = cf.get("r2_endpoint") or (f"https://{cf['account_id']}.r2.cloudflarestorage.com" if cf.get("account_id") else None)
                if endpoint:
                    return endpoint, cf["r2_access_key_id"], cf["r2_secret_access_key"], str(c)
    sys.exit("No R2 credentials found. Set R2_ACCOUNT_ID, R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY, "
             "or pass --settings path\\to\\settings.local.yaml")


# ---------------------------------------------------------------- helpers
def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.2f} {unit}"
        n /= 1024
    return str(n)


def local_path_for(key: str, prefix: str, out: Path) -> Path | None:
    rel = key[len(prefix):] if key.startswith(prefix) else key
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    for p in parts:
        if os.name == "nt" and (WINDOWS_BAD.search(p) or p.split(".")[0].upper() in RESERVED or p.endswith((" ", "."))):
            raise ValueError(f"name not allowed on Windows: {p!r}")
    return out.joinpath(*parts)


def md5_of(path: Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def plain_md5_etag(etag: str) -> str | None:
    e = (etag or "").strip('"')
    return e.lower() if re.fullmatch(r"[0-9a-fA-F]{32}", e) else None   # multipart ETags ("...-N") are not an MD5


# ---------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--prefix", required=True, help="folder in the bucket, e.g. Kayathar_Gamesa_G97/")
    ap.add_argument("--out", required=True, help="local folder to create / fill")
    ap.add_argument("--settings", type=Path, help="path to Inspection Studio settings.local.yaml")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--list-only", action="store_true", help="only list and total the objects")
    args = ap.parse_args()

    prefix = args.prefix.lstrip("/")
    if prefix and not prefix.endswith("/"):
        prefix += "/"
    out = Path(args.out).resolve()
    endpoint, ak, sk, source = find_credentials(args.settings)
    print(f"Credentials: {source}")
    print(f"Source:      r2://{args.bucket}/{prefix}")
    print(f"Destination: {out}")

    s3 = boto3.client("s3", endpoint_url=endpoint, aws_access_key_id=ak, aws_secret_access_key=sk, region_name="auto",
                      config=Config(retries={"max_attempts": 8, "mode": "adaptive"}, max_pool_connections=max(10, args.workers * 2),
                                    signature_version="s3v4"))

    # ---- 1. list everything under the prefix
    objects = []
    try:
        for page in s3.get_paginator("list_objects_v2").paginate(Bucket=args.bucket, Prefix=prefix):
            objects.extend(page.get("Contents", []))
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        print(f"\nR2 refused the listing: {code} - {e.response.get('Error', {}).get('Message', '')}")
        if code in ("AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch", "Unauthorized"):
            print("These keys cannot read this bucket. In the Cloudflare dashboard: R2 > Manage R2 API Tokens > Create API token,\n"
                  f"permission 'Object Read only', apply to bucket '{args.bucket}'. Then set R2_ACCESS_KEY_ID / R2_SECRET_ACCESS_KEY\n"
                  "(and R2_ACCOUNT_ID) to the new token's S3 keys and run this again.")
        elif code == "NoSuchBucket":
            print(f"Bucket '{args.bucket}' does not exist for this account / endpoint.")
        return 2
    except (NoCredentialsError, EndpointConnectionError) as e:
        print(f"\nCould not reach R2: {e}")
        return 2

    files = [o for o in objects if not (o["Key"].endswith("/") and o["Size"] == 0)]   # "folder" placeholder objects
    folders = [o for o in objects if o["Key"].endswith("/") and o["Size"] == 0]
    total = sum(o["Size"] for o in files)
    subdirs = {o["Key"][len(prefix):].rsplit("/", 1)[0] for o in files if "/" in o["Key"][len(prefix):]}
    print(f"\nFound {len(files)} files, {human(total)} ({total:,} bytes), in {len(subdirs) + 1} folders"
          + (f" (+{len(folders)} empty folder markers)" if folders else ""))
    if not files:
        print("Nothing to download. Check the folder name (it is case-sensitive).")
        return 1 if not folders else 0
    if args.list_only:
        for o in files:
            print(f"  {o['Size']:>14,}  {o['Key']}")
        return 0

    # ---- 2. download
    out.mkdir(parents=True, exist_ok=True)
    for o in folders:
        p = local_path_for(o["Key"], prefix, out)
        if p:
            p.mkdir(parents=True, exist_ok=True)
    rows, failed, done_bytes, t0 = [], 0, 0, time.time()

    def fetch(o):
        key, size, etag = o["Key"], o["Size"], o.get("ETag", "")
        try:
            dest = local_path_for(key, prefix, out)
        except ValueError as e:
            return key, size, etag, o, None, f"skipped: {e}"
        if dest is None:
            return key, size, etag, o, None, "skipped: empty name"
        md5 = plain_md5_etag(etag)
        if dest.is_file() and dest.stat().st_size == size and (md5 is None or md5_of(dest) == md5):
            return key, size, etag, o, dest, "already present"
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        for attempt in range(1, 4):
            try:
                s3.download_file(args.bucket, key, str(tmp))
                got = tmp.stat().st_size
                if got != size:
                    raise IOError(f"size {got} != {size}")
                if md5 and md5_of(tmp) != md5:
                    raise IOError("MD5 mismatch")
                os.replace(tmp, dest)
                return key, size, etag, o, dest, "downloaded"
            except Exception as e:  # noqa: BLE001
                err = e
                time.sleep(2 * attempt)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return key, size, etag, o, None, f"FAILED: {err}"

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(fetch, o) for o in files]
        for n, f in enumerate(as_completed(futures), 1):
            key, size, etag, o, dest, status = f.result()
            if status.startswith(("FAILED", "skipped")):
                failed += 1
                print(f"  {status}  {key}")
            else:
                done_bytes += size
            rows.append({"key": key, "size": size, "etag": etag.strip('"'), "last_modified": o["LastModified"].isoformat(),
                         "local_path": str(dest.relative_to(out)) if dest else "", "status": status})
            if n % 25 == 0 or n == len(files):
                rate = done_bytes / max(1e-6, time.time() - t0)
                print(f"  {n}/{len(files)} files, {human(done_bytes)} of {human(total)}  ({human(rate)}/s)")

    # ---- 3. verify against the listing
    rows.sort(key=lambda r: r["key"])
    with (out / "_r2_manifest.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    local_files = [p for p in out.rglob("*") if p.is_file() and p.name != "_r2_manifest.csv" and not p.name.endswith(".part")]
    expected = {r["local_path"]: r["size"] for r in rows if r["local_path"]}
    present = {str(p.relative_to(out)): p.stat().st_size for p in local_files}
    missing = [k for k in expected if k not in present]
    wrong = [k for k, s in expected.items() if k in present and present[k] != s]
    extra = [k for k in present if k not in expected]
    local_total = sum(present[k] for k in expected if k in present)

    print("\n================ verification ================")
    print(f"Source (R2):  {len(files)} files, {total:,} bytes")
    print(f"Local:        {len([k for k in expected if k in present])} files, {local_total:,} bytes")
    print(f"Missing: {len(missing)}   wrong size: {len(wrong)}   failed/skipped: {failed}"
          + (f"   other files already in the folder: {len(extra)}" if extra else ""))
    md5_checked = sum(1 for r in rows if plain_md5_etag(r["etag"]) and r["local_path"])
    print(f"MD5 verified for {md5_checked} files (the rest were multipart uploads: size checked)")
    ok = not missing and not wrong and not failed and len(expected) == len(files) and local_total == total
    print("RESULT: COMPLETE - every file downloaded and verified" if ok else "RESULT: INCOMPLETE - run again to retry the missing files")
    print(f"Manifest: {out / '_r2_manifest.csv'}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
