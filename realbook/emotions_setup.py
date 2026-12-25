"""Downloads and sets up the emotions add-on (emotions.py): IndexTTS2, its models, and a Python of its own.

Everything comes from its makers' own pages, never from RealBook, in the exact versions it was tested
with, and is checked before it's used. IndexTTS2's licence has to be accepted first, and one of its
models (MaskGCT's codec) is for non-commercial use only: the app shows both.

The Python folder gets its final name only once IndexTTS2 has loaded in it, so emotions.installed() is
true only for an add-on that works. An interrupted download carries on where it stopped.
"""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
import subprocess
import tarfile
import threading
import time
from pathlib import Path

from . import designed, emotions, store, system

log = logging.getLogger(__name__)
LICENCE = "https://github.com/index-tts/index-tts/blob/main/LICENSE"
CODE = "d9e41aac89fd00b3d71497fddb287b7f24613712"  # IndexTTS2's program
CODE_URL = f"https://codeload.github.com/index-tts/index-tts/tar.gz/{CODE}"
CODE_DIGEST = "d414445c3bd962091659c6c954c83a56843306cd45ffd15c900828f08966c8c2"  # of what's kept of it: GitHub may pack the same files differently
KEEP = ("indextts/", "checkpoints/", "LICENSE", "LICENSE_ZH.txt", "DISCLAIMER")

UV = ("https://github.com/astral-sh/uv/releases/download/0.14.0/uv-aarch64-apple-darwin.tar.gz", 14761448,
      "9f29a3f22aff771cb5695eb5e3f77e359177e6d09ea0278b0aa3928ec6b63fb1")  # installs Python and the packages
PYTHON = "3.11.18"
PACKAGES_UNTIL = "2026-12-25"  # what a package needs to build itself can't be newer than this

_INDEX = ("IndexTeam/IndexTTS-2", "740dcaff396282ffb241903d150ac011cd4b1ede")
_W2V = ("facebook/w2v-bert-2.0", "da985ba0987f70aaeb84a80f2851cfac8c697a7b")
_BIGVGAN = ("nvidia/bigvgan_v2_22khz_80band_256x", "633ff708ed5b74903e86ff1298cf4a98e921c513")
FILES = [  # (repo, revision), its name there, its place in checkpoints/, bytes, sha256
    (_INDEX, "config.yaml", "config.yaml", 2882, "ea9c2815ecc3874577c7ac158b97248c027250e5b05972fbbb1216b6d6539081"),
    (_INDEX, "bpe.model", "bpe.model", 475997, "b2a5ce8090d32da3642cc4f81fdc996376bc6dd3f4cd5e3d165f71120d9f2bc8"),
    (_INDEX, "feat1.pt", "feat1.pt", 57170, "f219cb447d80216ba615666da2ff8d63ac544eee26657f3a7b278692bf7a67c4"),
    (_INDEX, "feat2.pt", "feat2.pt", 374866, "9c4292e96dee535aea9a6206e9a0c856dd578dde9212acdb16dd3ada4d12bf80"),
    (_INDEX, "wav2vec2bert_stats.pt", "wav2vec2bert_stats.pt", 9343, "c9c176c2b8850ab2e3ba828bbfa969deaf4566ce55db5f2687b8430b87526ad2"),
    (_W2V, "config.json", "hf_cache/w2v-bert-2.0/config.json", 1874, "f5572bd5998b68182e9c328a43127ed21fed687f6910497136b91a4e3b0e3675"),
    (_W2V, "preprocessor_config.json", "hf_cache/w2v-bert-2.0/preprocessor_config.json", 275,
     "8e6281aad64f97e40534135a59dcc5d33571efae376f2a25adf5551951897ab4"),
    (_BIGVGAN, "config.json", "hf_cache/bigvgan/config.json", 1405, "88a1f47acf747db0b21e97a389d838566147f7a5464583ff5c8d819d870f03ee"),
    (("funasr/campplus", "4fabf087b172c8d3c2e461a824025321bfab0240"), "campplus_cn_common.bin", "hf_cache/campplus_cn_common.bin",
     28036335, "3388cf5fd3493c9ac9c69851d8e7a8badcfb4f3dc631020c4961371646d5ada8"),
    (("amphion/MaskGCT", "265c6cef07625665d0c28d2faafb1415562379dc"), "semantic_codec/model.safetensors",
     "hf_cache/semantic_codec_model.safetensors", 177183712, "ec947271175d8cad75ec37e83aa487e27c97a0f72a303393772da5ffa84bddf2"),
    (_BIGVGAN, "bigvgan_generator.pt", "hf_cache/bigvgan/bigvgan_generator.pt", 449228171,
     "e95ba25972d3de0628d99cd156e9315a9c018899bf739988959ebe3544080ced"),
    (_INDEX, "s2mel.pth", "s2mel.pth", 1202198223, "aae1bb12017cbb47e7a5ce537fc82f40b6b1deb71acdb9b8f25686f32714b636"),
    (_W2V, "model.safetensors", "hf_cache/w2v-bert-2.0/model.safetensors", 2322063736,
     "eb890c9660ed6e3414b6812e27257b8ce5454365d5490d3ad581ea60b93be043"),
    (_INDEX, "gpt.pth", "gpt.pth", 3484663079, "baaaeb8b56328da81731dc540a85a7dee32eca9da28f174b05757cb651c602a4"),
]
MODEL_BYTES = sum(f[3] for f in FILES)
PACKAGE_BYTES = 450_000_000  # Python and its packages, about
DISK_BYTES = 12_000_000_000  # needed free to start: what's kept, and room to unpack

_install = {"state": "idle", "progress": 0.0, "message": ""}
_lock = threading.Lock()
_stop = threading.Event()


class Stopped(Exception):
    pass


def supported() -> bool:
    return emotions.enough_memory() and designed.supported()


def status() -> dict:
    return {"supported": supported(), "bytes": MODEL_BYTES + PACKAGE_BYTES, "licence": LICENCE, **_install,
            "started": _part_done() if _install["state"] in ("idle", "error") and not emotions.installed() else False}


def _part_done() -> bool:
    d = emotions._index() / "checkpoints"
    return d.exists() and any(d.rglob("*.part")) or (d / "s2mel.pth").exists()


def install_async(on_done=None) -> dict:
    with _lock:
        if _install["state"] == "downloading" or emotions.installed() or not supported():
            return status()
        _stop.clear()
        _install.update(state="downloading", progress=0.0, message="Starting download…")
    threading.Thread(target=_run, args=(on_done,), daemon=True, name="emotions-setup").start()
    return status()


def stop() -> dict:
    """Stops the download. What's there is kept, and the next one carries on from it."""
    if _install["state"] == "downloading":
        _install["message"] = "Stopping…"
        _stop.set()
    return status()


def _run(on_done) -> None:
    try:
        _models()
        _code()
        _python()
        _install.update(state="done", progress=1.0, message="Emotions installed")
        if on_done:
            on_done()
    except Stopped:
        _install.update(state="idle", message="")
    except Exception as e:  # surfaced to the UI
        log.exception("Couldn't set up the emotions add-on")
        _install.update(state="error", message=str(e))


def _check() -> None:
    system.keep_awake()
    if _stop.is_set():
        raise Stopped


def _models() -> None:
    home = emotions._index() / "checkpoints"
    home.mkdir(parents=True, exist_ok=True)
    have = sum(p.stat().st_size for p in home.rglob("*") if p.is_file())
    if (free := shutil.disk_usage(home).free) < DISK_BYTES - have:
        raise RuntimeError(f"Emotions need {(DISK_BYTES - have) / 1e9:.0f} GB of free disk space, and this Mac has {free / 1e9:.0f} GB")
    done, total = 0, MODEL_BYTES + PACKAGE_BYTES
    for (repo, rev), name, place, size, sha in FILES:
        _check()
        target = home / place
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            designed._fetch(_install, f"{designed.HF}/{repo}/resolve/{rev}/{name}", target, size, sha, done, total,
                            what="emotions", check=_check)
        done += size
        _install["progress"] = done / total


def _curl(url: str, to: Path) -> None:
    r = system.run([system.curl(), "-sSL", "--fail", "--retry", "3", "-o", str(to), url], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"Download failed: {r.stderr.strip() or 'network error'}")


def digest(folder: Path) -> str:
    """Of every file kept from IndexTTS2's program, by name and contents."""
    h = hashlib.sha256()
    for p in sorted(p for p in folder.rglob("*") if p.is_file()):
        h.update(f"{p.relative_to(folder).as_posix()}\0{designed._sha256(p)}\n".encode())
    return h.hexdigest()


def _code() -> None:
    _check()
    index = emotions._index()
    _install["message"] = "Downloading IndexTTS2…"
    new, packed = emotions.home() / "code.new", emotions.home() / "code.tar.gz"
    shutil.rmtree(new, ignore_errors=True)
    new.mkdir(parents=True)
    try:
        _curl(CODE_URL, packed)
        with tarfile.open(packed) as tar:
            for m in tar:
                name = m.name.partition("/")[2]
                if m.isfile() and name.startswith(KEEP):
                    m.name = name
                    tar.extract(m, new, filter="data")
        if digest(new) != CODE_DIGEST:
            raise RuntimeError("IndexTTS2 failed its integrity check; please try again")
        shutil.rmtree(index / "indextts", ignore_errors=True)
        shutil.copytree(new, index, dirs_exist_ok=True)
    finally:
        packed.unlink(missing_ok=True)
        shutil.rmtree(new, ignore_errors=True)


def _python() -> None:
    """A Python of its own, with IndexTTS2's packages. uv, which installs them, is only there for this."""
    home, tools = emotions.home(), emotions.home() / "setup"
    new = home / "python.new"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PYTHON", "PIP_", "VIRTUAL_ENV", "DYLD_"))}
    env |= {"UV_CACHE_DIR": str(tools / "cache"), "UV_PYTHON_INSTALL_DIR": str(home / "python-base"), "UV_NO_CONFIG": "1",
            "UV_EXCLUDE_NEWER": PACKAGES_UNTIL, "UV_MANAGED_PYTHON": "1", "UV_NO_PROGRESS": "1", "UV_LINK_MODE": "clone",
            "UV_PYTHON_INSTALL_BIN": "0", "HF_HUB_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"}

    def run(message: str, *args) -> None:
        _check()
        _install["message"] = message
        with open(home / "setup.log", "a") as out:
            proc = subprocess.Popen([str(a) for a in args], stdout=out, stderr=out, env=env, cwd=home)
            try:
                while proc.poll() is None:
                    _check()
                    time.sleep(0.4)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
        if proc.returncode:
            last = [line.strip() for line in (home / "setup.log").read_text(errors="replace").splitlines() if line.strip()]
            raise RuntimeError(f"Setting up emotions failed: {last[-1] if last else 'unknown error'}")

    shutil.rmtree(new, ignore_errors=True)
    tools.mkdir(parents=True, exist_ok=True)
    (home / "setup.log").unlink(missing_ok=True)
    try:
        url, size, sha = UV
        packed = tools / "uv.tar.gz"
        _curl(url, packed)
        if packed.stat().st_size != size or designed._sha256(packed) != sha:
            packed.unlink()
            raise RuntimeError("The installer failed its integrity check; please try again")
        with tarfile.open(packed) as tar:
            tar.extractall(tools, filter="data")
        uv = tools / "uv-aarch64-apple-darwin" / "uv"
        run("Installing Python for emotions…", uv, "venv", "--python", PYTHON, new)
        _install["progress"] = (MODEL_BYTES + PACKAGE_BYTES * 0.2) / (MODEL_BYTES + PACKAGE_BYTES)
        run("Installing what IndexTTS2 needs…", uv, "pip", "install", "--python", new / "bin" / "python", "--no-deps", "--require-hashes",
            "-r", Path(__file__).with_name("emotions-requirements.txt"))
        run("Checking that it works…", new / "bin" / "python", "-c",
            "import sys, torch; sys.path.insert(0, 'index-tts'); import indextts.infer_v2; assert torch.backends.mps.is_available()")
        shutil.rmtree(tools, ignore_errors=True)  # before it counts as installed: nothing would clear it later
        shutil.rmtree(home / "python", ignore_errors=True)
        new.rename(home / "python")
        (home / "setup.log").unlink(missing_ok=True)
    finally:
        shutil.rmtree(tools, ignore_errors=True)
        shutil.rmtree(new, ignore_errors=True)
