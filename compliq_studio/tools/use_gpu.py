"""Switch the Studio's PyTorch between the processor (CPU) build and the NVIDIA (CUDA) build, so the model runs on
the graphics card. Run it through use_gpu.bat, with the Studio closed:

    use_gpu.bat            install the CUDA build that fits this laptop's NVIDIA driver
    use_gpu.bat check      only show what is installed and what the card supports
    use_gpu.bat cpu        go back to the CPU build
    (start.bat runs "use_gpu.py auto": on a laptop with an NVIDIA card and the CPU build, it installs the CUDA
     build once, before the Studio starts; if that fails it does not try again until use_gpu.bat is run)

Only torch and torchvision in the Studio's .venv are replaced, by the same versions in the other build; settings,
inspections and the other packages stay. The CUDA build is a large download (about 3 GB). With Device on
"Auto" in Settings, both model modes then use the card.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date
from importlib import metadata
from pathlib import Path

INDEX = "https://download.pytorch.org/whl"
# CUDA builds of PyTorch for Windows, newest first, with the CUDA version the NVIDIA driver must support for each
CUDA_BUILDS = [("cu132", (13, 2)), ("cu130", (13, 0)), ("cu129", (12, 9)), ("cu128", (12, 8)), ("cu126", (12, 6))]


def installed() -> dict[str, str | None]:
    """torch / torchvision versions in this Python (from the package records, so a broken torch does not stop us)
    and the build: "cpu", "cu130", ... (asked from torch itself; None when it does not start)."""
    out: dict[str, str | None] = {}
    for name in ("torch", "torchvision"):
        try:
            out[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            out[name] = None
    out["build"] = torch_build() if out.get("torch") else None
    return out


def torch_build() -> str | None:
    """"cpu" or "cu130"..., read from torch/version.py without importing torch (fast); falls back to importing."""
    try:
        import importlib.util
        spec = importlib.util.find_spec("torch")
        for loc in (spec.submodule_search_locations or []) if spec else []:
            text = (Path(loc) / "version.py").read_text(encoding="utf-8")
            m = re.search(r"^cuda\s*(?::[^=]*)?=\s*(None|['\"]([\d.]+)['\"])", text, re.M)
            if m:
                return "cpu" if m.group(1) == "None" else "cu" + m.group(2).replace(".", "")
    except (OSError, ValueError, ImportError):
        pass
    try:
        r = subprocess.run([sys.executable, "-c", "import torch; print(torch.version.cuda or 'cpu')"],
                           capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return None
    lines = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not lines:
        return None
    v = lines[-1].strip()
    return "cpu" if v == "cpu" else "cu" + v.replace(".", "")


def base(version: str | None) -> str | None:
    return version.split("+", 1)[0] if version else None


def parse_driver(smi_banner: str, smi_query: str) -> dict | None:
    """From `nvidia-smi` (banner with "CUDA Version: 13.0") and its name/driver query."""
    # "CUDA Version: 13.0" (older drivers) or "CUDA UMD Version: 13.3" (newer ones)
    m = re.search(r"CUDA(?:\s+UMD)?\s+Version:\s*(\d+)\.(\d+)", smi_banner or "")
    if not m:
        return None
    first = (smi_query or "").strip().splitlines()[0] if (smi_query or "").strip() else ""
    parts = [p.strip() for p in first.split(",")]
    return {"cuda": (int(m.group(1)), int(m.group(2))), "gpu": parts[0] if parts and parts[0] else "NVIDIA GPU",
            "driver": parts[1] if len(parts) > 1 else None}


def nvidia() -> dict | None:
    try:
        banner = subprocess.run(["nvidia-smi"], capture_output=True, text=True, timeout=30).stdout
        query = subprocess.run(["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
                               capture_output=True, text=True, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_driver(banner, query)


def candidates(driver_cuda: tuple[int, int]) -> list[str]:
    """The CUDA builds this driver can run, newest first."""
    return [tag for tag, need in CUDA_BUILDS if need <= driver_cuda]


def pip_command(tag: str, torch_v: str, vision_v: str) -> list[str]:
    return [sys.executable, "-m", "pip", "install", "--force-reinstall", "--no-deps",
            f"torch=={torch_v}", f"torchvision=={vision_v}", "--index-url", f"{INDEX}/{tag}"]


def check_torch() -> str:
    code = ("import torch; ok = torch.cuda.is_available(); "
            "print(torch.__version__, 'CUDA', torch.version.cuda, '| card:', "
            "torch.cuda.get_device_name(0) if ok else 'not usable')")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    return (r.stdout or r.stderr).strip().splitlines()[-1] if (r.stdout or r.stderr).strip() else "torch did not start"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Use the NVIDIA graphics card for the Studio's model.")
    ap.add_argument("action", nargs="?", default="gpu", choices=["gpu", "check", "cpu", "auto"])
    ap.add_argument("--dry-run", action="store_true", help="print the pip command instead of running it")
    args = ap.parse_args(argv)

    if args.action == "auto":
        return auto(args.dry_run)
    if args.action in ("gpu", "cpu"):
        MARKER.unlink(missing_ok=True)       # asked by hand: start.bat may try again later if this fails
    have = installed()
    torch_v, vision_v = base(have["torch"]), base(have["torchvision"])
    print(f"Installed now: torch {have['torch'] or '-'} ({have['build'] or 'does not start'}), "
          f"torchvision {have['torchvision'] or '-'}")
    if not torch_v or not vision_v:
        print("torch or torchvision is missing. Run start.bat once first, so the Studio installs them.")
        return 1
    card = nvidia()
    if card:
        print(f"Graphics card: {card['gpu']} (driver {card['driver'] or '?'}, supports CUDA up to "
              f"{card['cuda'][0]}.{card['cuda'][1]})")
    else:
        print("No NVIDIA driver answered (nvidia-smi not found or failing).")

    if args.action == "check":
        print("PyTorch says:", check_torch())
        if card and have["build"] == "cpu":
            print("This is the CPU build: the model runs on the processor. Run use_gpu.bat to use the card.")
        return 0

    if args.action == "cpu":
        tags = ["cpu"]
    else:
        if not card:
            print("Install or update the NVIDIA driver (nvidia.com/drivers), restart, then run use_gpu.bat again.")
            return 1
        tags = candidates(card["cuda"])
        if not tags:
            print(f"The driver only supports CUDA {card['cuda'][0]}.{card['cuda'][1]}; PyTorch {torch_v} needs a newer "
                  "one. Update the NVIDIA driver (nvidia.com/drivers), restart, then run use_gpu.bat again.")
            return 1
        if have["build"] in tags:
            print(f"The CUDA build ({have['build']}) is already installed.")
            print("PyTorch says:", check_torch())
            return 0
        print(f"Installing the CUDA build of torch {torch_v} and torchvision {vision_v}. This downloads about 3 GB.")

    for tag in tags:
        cmd = pip_command(tag, torch_v, vision_v)
        print("\n> " + " ".join(cmd))
        if args.dry_run:
            return 0
        if subprocess.run(cmd).returncode == 0:
            print("\nDone. PyTorch says:", check_torch())
            if args.action == "gpu":
                print("Start the Studio again with start.bat. With Device on Auto (Settings), the model now runs on "
                      "the card. If it does not, go back with: use_gpu.bat cpu")
            return 0
        print(f"No {tag} build of these versions, or the download failed; trying the next one.")
    print("\nCould not install it. Nothing was changed if pip stopped before installing. Check the internet "
          "connection and run use_gpu.bat again.")
    return 1


MARKER = Path(sys.prefix) / "compliq_gpu_auto_failed.txt"   # inside .venv


def auto(dry_run: bool = False) -> int:
    """Run by start.bat before the Studio starts. Quiet unless there is something to do: on a laptop with an NVIDIA
    card and the CPU build of PyTorch, installs the CUDA build once. Never stops the Studio from starting."""
    try:
        if MARKER.exists():
            return 0
        have = installed()
        if have.get("build") != "cpu" or not have.get("torch") or not have.get("torchvision"):
            return 0
        card = nvidia()
        if not card:
            return 0
        tags = candidates(card["cuda"])
        if not tags:
            print(f"Your NVIDIA driver is too old for the graphics-card version of PyTorch; the model runs on the "
                  f"processor. Update the driver (nvidia.com/drivers) and run use_gpu.bat.")
            MARKER.write_text(f"{date.today()} driver CUDA {card['cuda']} too old\n")
            return 0
        print(f"Found {card['gpu']}. Installing the graphics-card version of PyTorch once (about 3 GB, a few "
              "minutes) so the model runs on it...")
        torch_v, vision_v = base(have["torch"]), base(have["torchvision"])
        for tag in tags:
            cmd = pip_command(tag, torch_v, vision_v)
            if dry_run:
                print("> " + " ".join(cmd))
                return 0
            if subprocess.run(cmd).returncode == 0:
                print("Done. PyTorch says:", check_torch())
                return 0
        MARKER.write_text(f"{date.today()} install failed; run use_gpu.bat to try again\n")
        print("Could not install it (no internet?). The Studio starts on the processor; run use_gpu.bat later.")
    except Exception as e:  # never block the start
        print(f"GPU check skipped: {e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
