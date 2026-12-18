"""use_gpu.bat's helper: reading nvidia-smi and picking the CUDA build of PyTorch the driver can run."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

import use_gpu  # noqa: E402


def test_reads_the_driver_and_picks_builds_it_can_run():
    banner = "| NVIDIA-SMI 580.88    Driver Version: 580.88    CUDA Version: 13.0 |"
    d = use_gpu.parse_driver(banner, "NVIDIA GeForce RTX 4060 Laptop GPU, 580.88\n")
    assert d == {"cuda": (13, 0), "gpu": "NVIDIA GeForce RTX 4060 Laptop GPU", "driver": "580.88"}
    assert use_gpu.candidates(d["cuda"]) == ["cu130", "cu129", "cu128", "cu126"]   # newest first, none above 13.0
    assert use_gpu.candidates((12, 4)) == []                                       # driver too old
    assert use_gpu.parse_driver("no NVIDIA here", "") is None
    newer = "| NVIDIA-SMI 610.91                 KMD Version: 610.91        CUDA UMD Version: 13.3     |"
    d = use_gpu.parse_driver(newer, "NVIDIA GeForce RTX 3050 Laptop GPU, 610.91\n")
    assert d["cuda"] == (13, 3) and d["gpu"] == "NVIDIA GeForce RTX 3050 Laptop GPU"
    assert use_gpu.candidates(d["cuda"])[0] == "cu132"


def test_pip_command_keeps_the_versions_and_only_swaps_the_build():
    cmd = use_gpu.pip_command("cu130", "2.15.0", "0.29.2")
    assert cmd[1:] == ["-m", "pip", "install", "--force-reinstall", "--no-deps", "torch==2.15.0",
                       "torchvision==0.29.2", "--index-url", "https://download.pytorch.org/whl/cu130"]
    assert use_gpu.base("2.15.0+cpu") == "2.15.0"


def test_start_bat_installs_the_card_version_once_and_never_blocks(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(use_gpu, "MARKER", tmp_path / "failed.txt")
    monkeypatch.setattr(use_gpu, "installed", lambda: {"torch": "2.15.0", "torchvision": "0.29.2", "build": "cpu"})
    monkeypatch.setattr(use_gpu, "nvidia", lambda: {"cuda": (13, 0), "gpu": "RTX 4060", "driver": "580"})
    calls = []
    monkeypatch.setattr(use_gpu.subprocess, "run", lambda cmd, **k: calls.append(cmd) or type("R", (), {"returncode": 1})())
    assert use_gpu.auto() == 0                                         # every build failed (offline): still 0
    assert [c[-1].rsplit("/", 1)[1] for c in calls] == ["cu130", "cu129", "cu128", "cu126"]
    assert use_gpu.MARKER.exists()
    calls.clear()
    assert use_gpu.auto() == 0 and calls == []                         # and it doesn't try again at every start
    use_gpu.MARKER.unlink()
    monkeypatch.setattr(use_gpu, "nvidia", lambda: None)
    assert use_gpu.auto() == 0 and calls == []                         # no NVIDIA card: nothing to do


def test_reads_the_build_from_torch_version_file(monkeypatch, tmp_path):
    pkg = tmp_path / "torch"
    pkg.mkdir()
    (pkg / "version.py").write_text("__version__ = '2.15.0+cpu'\ncuda: Optional[str] = None\n")
    import importlib.util
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: type("S", (), {"submodule_search_locations": [str(pkg)]})())
    assert use_gpu.torch_build() == "cpu"
    (pkg / "version.py").write_text("__version__ = '2.15.0+cu130'\ncuda: Optional[str] = '13.0'\n")
    assert use_gpu.torch_build() == "cu130"
