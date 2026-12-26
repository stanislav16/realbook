"""Designed voices: an open-source speech model that makes a voice from a written description,
offline on Apple silicon. Qwen3-TTS: a 1.7B VoiceDesign model designs each voice, a 0.6B Base model
reads every line. About 2× faster than real time on an M5. Apache 2.0.

Each character's voice is designed once from a description ("an old Scottish man with a deep,
gravelly voice") as a short reference clip. Every line they speak is then cloned from that clip,
so the voice stays the same from line to line. Voices are named `<engine>:<key>`; the description
behind each key lives in models/<engine>/voices/<key>.json and its reference clip in <key>.wav.
"""

from __future__ import annotations

import difflib
import hashlib
import itertools
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
import wave
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import numpy as np

from . import emotions, store, system

HF = "https://huggingface.co"
SAMPLE_RATE = 24000
DESIGNER_IDLE_SECONDS = 120  # a separate design model is unloaded when no new voices are being made
# MLX keeps memory freed by each line in a cache for reuse. Unlimited, that cache grows to over
# 13 GB on top of the model; this keeps the app at roughly model size plus the line being made.
MLX_CACHE_LIMIT = 512 * 1024 * 1024

# Words like "warm", "soft", "husky" and "rich" can make a voice muffled; these keep it clear.
NARRATOR_DESCRIPTION = ("An adult woman with a bright, clear voice and a neutral American accent, "
                        "reading a story aloud with feeling.")
# For a book told by a man: its author, or a character telling it as "I".
MALE_NARRATOR_DESCRIPTION = ("An adult man with a clear voice and a neutral American accent, "
                             "reading a story aloud with feeling.")


def narrator_description(narrator: dict) -> str:
    """The narrator's automatic description: a man's voice when a man tells the book."""
    return MALE_NARRATOR_DESCRIPTION if narrator.get("gender") == "male" else NARRATOR_DESCRIPTION
# Spoken by every designed voice; lines are cloned from it. It has a statement, an exclamation and
# a question, so the clone hears how this voice exclaims and asks: with a calm sample, "!" often
# came out rising like a question. A more dramatic sample fixed that but made every voice too
# excitable (and old characters sound young); listening tests chose this moderate one.
REFERENCE_TEXT = ("I have been thinking about it all morning, and I suppose I should just tell you. "
                  "It is good news, really! Would you like to hear it?")
# What voices designed before that change say in their sample; they're still cloned with it.
CALM_REFERENCE_TEXT = ("I have been thinking about it all morning, and I suppose there is no better time to tell you. "
                       "Some things are easier to say out loud than to keep to yourself.")
ACCENT_WORDS = {"south_african": "South African"}
TIMBRES = ["bright", "clear", "expressive", "lively", "crisp", "slightly raspy"]
# Files the Qwen models share byte for byte (tokenizers and the audio codec).
_QWEN_SHARED = {
    "generation_config.json": (245, "f1b90b4513f3b34c62851049e2492d7b4c5940daf1276f89c82b8ef04127f3aa"),
    "merges.txt": (1671839, "599bab54075088774b1733fde865d5bd747cbcc7a547c5bc12610e874e26f5e3"),
    "preprocessor_config.json": (127, "efdde1022ea9d76928bf7a9cd53139138f5ba2e466e837f08f6105ab1af1c119"),
    "speech_tokenizer/config.json": (2336, "ee65bb901c876664ab8707c487157aa1a6ee57c65969b28fb5ec9dc211e68167"),
    "speech_tokenizer/configuration.json": (76, "6bc26d64eb5024b4d1dab5a52371958b429256d6c9d59787f1f5294a54e0cebd"),
    "speech_tokenizer/model.safetensors": (682293092, "836b7b357f5ea43e889936a3709af68dfe3751881acefe4ecf0dbd30ba571258"),
    "speech_tokenizer/preprocessor_config.json": (234, "fcb3805e597e786d4067706e602f6688524640f8d3396790e2e09b5942fcbdfb"),
    "tokenizer_config.json": (7344, "dc3c31c3bdaedd5016382bb3cbe07323026775ad51f5a4fb564505992ae4a670"),
    "vocab.json": (2776833, "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910"),
}


@dataclass(frozen=True)
class Engine:
    name: str
    label: str
    # role -> (Hugging Face repository, pinned revision, {file: (bytes, sha256)})
    models: dict[str, tuple[str, str, dict[str, tuple[int, str]]]]
    design_role: str
    read_role: str
    design: Callable  # (model, description, sample text) -> generator of audio chunks
    read: Callable  # (model, text, reference clip, what the clip says) -> generator of audio chunks
    read_many: Callable  # (model, texts, reference clip, what the clip says) -> generator of numbered audio chunks
    speed_note: str = ""
    design_version: int = 1  # bump when design settings change, so voices are designed again
    styles: tuple[str, ...] = ()  # ways of speaking it can do (see STYLES)
    fingerprint: bool = False  # cloning takes a separate speaker fingerprint (Style.keep_voice)
    install: dict = field(default_factory=lambda: {"state": "idle", "progress": 0.0, "message": ""})

    def files(self) -> list[tuple[str, str, str, int, str]]:
        """(role, repo, revision, file, bytes, sha256) for every file to install."""
        return [(role, repo, rev, name, size, sha) for role, (repo, rev, files) in self.models.items()
                for name, (size, sha) in files.items()]

    @property
    def download_bytes(self) -> int:
        return sum({sha: size for *_, size, sha in self.files()}.values())  # identical files are fetched once


QWEN = Engine(
    name="qwen", label="Designed voices (Qwen3-TTS)",
    models={
        "designer": ("mlx-community/Qwen3-TTS-12Hz-1.7B-VoiceDesign-bf16", "7d3824abff87e49756bb0f83fb5411de75d160c4", {
            "model.safetensors": (3833402589, "96ae28bec2205ec0b5e0c750bea2b8a5deac4f14d33a8a25a5f753299486b70e"),
            "model.safetensors.index.json": (32458, "abf019e063dcc595d7aef7c9554d2806ffdc58746a7ac6238cb26177af8d431f"),
            "config.json": (5232, "8a9be83c045ee9ab9d2e6609655f547b9291a070f5acae3428c3ff07a365de40"),
            **_QWEN_SHARED,
        }),
        "reader": ("mlx-community/Qwen3-TTS-12Hz-0.6B-Base-bf16", "1eccf1cb2519b5a4e8a95b5f0544f3303568164f", {
            "model.safetensors": (1829344448, "d7c7ed3e3464e3e59de0f955b3755891fa8319ff061c3f0307fe2e1343bc122d"),
            "model.safetensors.index.json": (38573, "e02433c97b2894586e8842af2b40381c5bb644bc1c6bf71a6a52a727efe92313"),
            "config.json": (5317, "ee1871ab778c89645f8806df736cb35958619c40276598a41aeaa014615656a4"),
            **_QWEN_SHARED,
        }),
    },
    design_role="designer", read_role="reader",
    design=lambda m, description, text=REFERENCE_TEXT: m.generate_voice_design(text=text, instruct=description, language="English"),
    read=lambda m, text, ref, ref_text: m.generate(text=text, ref_audio=str(ref), ref_text=ref_text, lang_code="english"),
    read_many=lambda m, texts, ref, ref_text: m.batch_generate(texts=texts, ref_audio=str(ref), ref_text=ref_text, lang_code="english"),
    design_version=3,  # 2: an expressive sample; 3: a moderate one
    # Not "quiet": a sample designed whispering or muttering always made someone else of the voice, however
    # closely it was chosen and checked, so those lines are read in the usual voice (a blind test preferred
    # that to the usual voice softened or read from the calm part of its sample).
    styles=("loud", "upset"),
    fingerprint=True,
    speed_note="About twice as fast as listening on a recent Mac.",
)

ENGINES = {e.name: e for e in (QWEN,)}

_mlx_loads: bool | None = None


def supported() -> bool:
    """Apple silicon, with a macOS new enough for the bundled MLX runtime to load."""
    global _mlx_loads
    if platform.system() != "Darwin" or platform.machine() != "arm64":
        return False
    if _mlx_loads is None:
        try:
            import mlx.core  # noqa: F401
            _mlx_loads = True
        except Exception:
            _mlx_loads = False
    return _mlx_loads


def engine_of(voice: str) -> Engine | None:
    return ENGINES.get(voice.split(":", 1)[0]) if ":" in voice else None


def model_dir(engine: Engine) -> Path:
    return store.DATA_DIR / "models" / engine.name


def voices_dir(engine: Engine) -> Path:
    return model_dir(engine) / "voices"


def installed(engine: Engine) -> bool:
    return supported() and all((model_dir(engine) / role / name).exists() for role, _, _, name, _, _ in engine.files())


# ------------------------------------------------------------------ download

_install_lock = threading.Lock()


def install_status(engine: Engine) -> dict:
    return {"installed": installed(engine), "supported": supported(), "bytes": engine.download_bytes,
            "label": engine.label, "speed": engine.speed_note, **engine.install}


def install_async(engine: Engine, on_done=None) -> dict:
    with _install_lock:
        if engine.install["state"] == "downloading" or installed(engine) or not supported():
            return install_status(engine)
        engine.install.update(state="downloading", progress=0.0, message="Starting download…")
    threading.Thread(target=_download, args=(engine, on_done), daemon=True).start()
    return install_status(engine)


def _download(engine: Engine, on_done) -> None:
    status, total = engine.install, engine.download_bytes
    done_bytes = 0
    have: dict[str, Path] = {}  # sha256 -> a finished file, to link instead of downloading twice
    try:
        for role, repo, rev, name, size, sha in engine.files():
            target = model_dir(engine) / role / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                status["message"] = f"Preparing voices… {int(100 * status['progress'])}%"
                source = have.get(sha) or _hf_cache_copy(repo, rev, name, size, sha)
                if source and source.stat().st_dev == target.parent.stat().st_dev:
                    os.link(source, target)
                elif source:
                    shutil.copy(source, target)
                else:
                    _fetch(status, f"{HF}/{repo}/resolve/{rev}/{name}", target, size, sha, done_bytes, total)
            if sha not in have:
                have[sha] = target
                done_bytes += size
            status["progress"] = min(1.0, done_bytes / total)
        status.update(state="done", progress=1.0, message="Voices installed")
        if on_done:
            on_done()
    except Exception as e:  # surfaced to the UI
        status.update(state="error", message=str(e))


def _hf_cache_copy(repo: str, rev: str, name: str, size: int, sha: str) -> Path | None:
    """The same file from an earlier Hugging Face download on this Mac, if there is one."""
    p = Path.home() / ".cache" / "huggingface" / "hub" / f"models--{repo.replace('/', '--')}" / "snapshots" / rev / name
    try:
        p = p.resolve(strict=True)
    except OSError:
        return None
    return p if p.stat().st_size == size and _sha256(p) == sha else None


def _fetch(status: dict, url: str, target: Path, size: int, sha: str, done_bytes: int, total: int,
           what: str = "voices", check=lambda: None) -> None:
    """Downloads a file, carrying on with one that was interrupted. `check` is called all along, and stops it by raising."""
    part = target.with_name(target.name + ".part")
    if part.exists() and part.stat().st_size >= size:  # interrupted while it was being checked: there's nothing to carry on
        if part.stat().st_size == size and _sha256(part) == sha:
            part.rename(target)
            return
        part.unlink()
    # System curl uses the macOS certificate store, which a bundled Python may not have.
    proc = system.popen([system.curl(), "-sSL", "--fail", "--retry", "3", "-C", "-", "-o", str(part), url],
                        stderr=subprocess.PIPE, text=True)
    try:
        while proc.poll() is None:
            check()
            got = part.stat().st_size if part.exists() else 0
            status["progress"] = (done_bytes + got) / total
            status["message"] = f"Downloading {what}… {int(100 * status['progress'])}%"
            time.sleep(0.4)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    if proc.returncode != 0:
        raise RuntimeError(f"Download failed: {proc.stderr.read().strip() or 'network error'}")
    if part.stat().st_size != size:
        part.unlink()
        raise RuntimeError(f"{target.name} downloaded incompletely; please try again")
    status["message"] = "Checking the download…"
    if _sha256(part) != sha:
        part.unlink()
        raise RuntimeError(f"{target.name} failed its integrity check; please try again")
    part.rename(target)


# ------------------------------------------------------------------ listener
#
# Now and then the voice model adds sound that isn't speech before or after a line's words: a thump
# and a click before "the Duke said,", a few babbled syllables a second after "Paul asked." A small
# speech recogniser hears where the words begin and end, and a take with sound beyond them is made
# again. It's downloaded on its own the first time designed voices read a line; until it's there,
# lines aren't checked.

LISTENER = ("mlx-community/parakeet-tdt_ctc-110m", "d62547387c356a1ab6bb3d85d98b2103f655282e", {
    "config.json": (55801, "3e9a616ccc63fda490ca28b62ba5f480502a72a7812f0a46208f3c58785d3e27"),
    "model.safetensors": (458634828, "a2e0e3cdbc2e64ff166ef4be21566810a83dd7138903e0724c8c05e0dd4c26ee"),
    "tokenizer.model": (251875, "4b97fbc15390829e3b94069fdeccf0d053561d090e12d94789e4e71c531f93fc"),
    "vocab.txt": (5160, "8c8f4d30b7f38860667339d4a30191ea5dad8a93a8576cb03013e42a4f658118"),
})
LISTENER_RATE = 16000
_listener_install = {"state": "idle", "progress": 0.0, "message": "", "tried": float("-inf")}


def _listener_dir() -> Path:
    return store.DATA_DIR / "models" / "listener"


def _listener_installed() -> bool:
    return all((_listener_dir() / name).exists() for name in LISTENER[2])


def _download_listener() -> None:
    repo, rev, files = LISTENER
    status, total, done = _listener_install, sum(size for size, _ in files.values()), 0
    try:
        for name, (size, sha) in files.items():
            target = _listener_dir() / name
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                source = _hf_cache_copy(repo, rev, name, size, sha)
                if source:
                    shutil.copy(source, target)
                else:
                    _fetch(status, f"{HF}/{repo}/resolve/{rev}/{name}", target, size, sha, done, total)
            done += size
        status.update(state="done", progress=1.0, message="")
    except Exception as e:  # tried again later
        status.update(state="error", message=str(e))


def _listener(engine: Engine):
    """The speech recogniser, loaded; None while it's being downloaded (or after a failed try, for an hour)."""
    if not _listener_installed():
        with _install_lock:
            if _listener_install["state"] != "downloading" and time.monotonic() - _listener_install["tried"] > 3600:
                _listener_install.update(state="downloading", tried=time.monotonic())
                threading.Thread(target=_download_listener, daemon=True).start()
        return None
    if (engine.name, "listener") not in _models:
        try:
            from mlx_audio.stt.utils import load_model

            _models[engine.name, "listener"] = load_model(_listener_dir(), model_type="parakeet")
        except Exception as e:  # lines are made unchecked rather than not at all
            print(f"[designed] the listener didn't load: {e}", flush=True)
            _models[engine.name, "listener"] = None
    return _models[engine.name, "listener"]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------- descriptions


def describe_character(char: dict) -> str:
    """A voice description from what the analyzer found: who they are, how they sound, how they talk."""
    if char.get("voice_description"):
        return char["voice_description"]
    gender, age = char.get("gender", "unknown"), char.get("age", "adult")
    who = {
        ("male", "child"): "A ten-year-old boy", ("female", "child"): "A ten-year-old girl",
        ("male", "young"): "A young man in his twenties", ("female", "young"): "A young woman in her twenties",
        ("male", "adult"): "An adult man", ("female", "adult"): "An adult woman",
        ("male", "old"): "An elderly man in his late seventies", ("female", "old"): "An elderly woman in her late seventies",
    }.get((gender, age)) or {"child": "A child", "young": "A young adult", "old": "An elderly person"}.get(age, "An adult")
    if years := char.get("years"):  # a later voice: how old they are now ("A 20-year-old man")
        noun = {"male": "boy" if years < 18 else "man", "female": "girl" if years < 18 else "woman"}.get(gender, "child" if years < 13 else "person")
        who = f"A {years}-year-old {noun}"
    pitch = char.get("pitch", 0)
    # How the voice sounds: from the local AI's reading of the book when there is one; otherwise
    # unremarkable voices get a timbre of their own, so two plain characters don't sound alike.
    timbre = char.get("sound") or TIMBRES[int(hashlib.sha1(char["id"].encode()).hexdigest(), 16) % len(TIMBRES)]
    # Saying "masculine" keeps men from sounding high and soft; "feminine" darkens women's voices,
    # so they get "clear" instead.
    if age == "child" and timbre == "slightly raspy":
        timbre = "lively"
    if age == "old" and not char.get("sound"):
        timbre = "weathered" if gender == "male" else "dry"  # youthful words ("crisp", "lively") made them sound young
    parts = {-1: ["deep"], 1: ["high"]}.get(pitch, [])
    if char.get("sound") or not parts:  # deep/high voices from the free analyzer stay simple
        parts.append(timbre)
    if age == "old":
        parts.append("weathered")
        if gender == "male":
            parts.append("aged")
    if gender == "male":
        parts = [re.sub(r"\bbright\b", "clear", p) for p in parts]  # "bright" makes men's voices higher
        if age != "child":
            parts = [re.sub(r"\blively\b", "clear", p) for p in parts]  # 2 of 8 "lively" men fit, 5 of 8 "clear" ones
        parts.append("boyish" if age == "child" else "masculine")
    elif age == "old":
        pass  # "clear" makes old women sound young; "dry, weathered … shaky with age" won a listening test
    elif "clear" not in " ".join(parts):
        parts.append("clear")
    elif parts == ["clear"]:
        parts = ["bright", "clear"]
    voice = ", ".join(dict.fromkeys(w.strip() for p in parts for w in p.split(",") if w.strip()))  # no "deep, deep"
    voice = f"{'an' if voice[0] in 'aeiou' else 'a'} {voice} voice"
    if age == "old":  # both won listening tests against wording that only said "old"
        voice += ", slightly hoarse with age," if gender == "male" else ", slightly shaky with age,"
    accent = char.get("accent", "")
    text = f"{who} with {voice}".rstrip(",")
    if accent:
        word = ACCENT_WORDS.get(accent, accent.title())
        text = f"{who} with {voice} and {'an' if word[0] in 'AEIOU' else 'a'} {word} accent"
    # How they speak is left neutral: manners in the description ("with mocking, venomous glee") made
    # the designer act every line, and men came out cocky, shouting cartoon knights. A character
    # sounds shouted or upset only on the lines the book says so (see STYLES).
    speed = {-1: "slowly, ", 1: "quickly, "}.get(char.get("pace", 0), "")
    return f"{text}, speaking {speed}naturally and conversationally."


def voice_for(engine: Engine, description: str, seed: str = "", take: int = 0) -> str:
    """The voice name for a description; the clip itself is designed the first time it's spoken."""
    version = f"|v{engine.design_version}" if engine.design_version > 1 else ""
    key = hashlib.sha1(f"{seed}|{take}|{description}{version}".encode()).hexdigest()[:16]
    path = voices_dir(engine) / f"{key}.json"
    if not path.exists():
        voices_dir(engine).mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"description": description, "seed": seed, "take": take}))
    return f"{engine.name}:{key}"


def _key(voice: str) -> str:
    key = voice.split(":", 1)[1]
    if not key.isalnum():
        raise ValueError(f"Bad voice name {voice}")
    return key


def describe(voice: str) -> dict | None:
    """Catalog entry for a designed voice, in the same shape as the other engines' voices."""
    engine = engine_of(voice)
    try:
        info = json.loads((voices_dir(engine) / f"{_key(voice)}.json").read_text())
    except (OSError, ValueError, TypeError):
        return None
    return {"name": voice, "base": "Designed voice", "locale": "", "gender": "unknown", "age": "adult",
            "quality": 5, "novelty": False, "engine": engine.name, "description": info["description"]}


def prune(in_use: set[str]) -> int:
    """Delete designed voices no book uses any more (they're made again if ever needed). Returns how many."""
    removed = 0
    emotions.prune(in_use)
    for engine in ENGINES.values():
        for info in voices_dir(engine).glob("*.json") if voices_dir(engine).exists() else []:
            if f"{engine.name}:{info.stem}" not in in_use:
                info.unlink(missing_ok=True)
                info.with_suffix(".wav").unlink(missing_ok=True)
                for styled in info.parent.glob(f"{info.stem}-*.wav"):
                    styled.unlink(missing_ok=True)
                removed += 1
    return removed


def designed(voice: str) -> bool:
    return (voices_dir(engine_of(voice)) / f"{_key(voice)}.wav").exists()


# ---------------------------------------------------------------- synthesis
#
# MLX keeps its GPU state per thread, so every model call, for either engine, runs on one worker
# thread. Lines needed right now go ahead of prefetched lines, which go ahead of voices designed
# in advance.

URGENT, PREFETCH, BACKGROUND = 0, 1, 2
_queue: queue.PriorityQueue = queue.PriorityQueue()
_order = itertools.count()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()
_models: dict[tuple[str, str], object] = {}
_last_design = 0.0
_last_line = 0.0  # when a line was last asked for: background designs wait until reading is quiet
QUIET_SECONDS = 3.0
_last_listened = 0.0  # when a line was last needed right now: groups of lines wait until nobody is listening
LISTENING_SECONDS = 30.0
_queued_designs: set[str] = set()


def _submit(priority: int, fn, *args) -> Future:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = threading.Thread(target=_work, daemon=True, name="designed-voices")
            _worker.start()
    fut: Future = Future()
    _queue.put((priority, next(_order), fn, args, fut))
    return fut


def _work() -> None:
    import mlx.core as mx

    mx.set_cache_limit(MLX_CACHE_LIMIT)
    while True:
        try:
            _, _, fn, args, fut = _queue.get(timeout=30)
        except queue.Empty:
            _unload_idle()
            continue
        if not fut.set_running_or_notify_cancel():
            continue
        try:
            fut.set_result(fn(*args))
        except BaseException as e:  # handed back to the caller
            fut.set_exception(e)


def _model(engine: Engine, role: str):
    if (engine.name, role) not in _models:
        from mlx_audio.tts.utils import load_model

        # Only one engine's models stay in memory at a time.
        for loaded in [k for k in _models if k[0] != engine.name]:
            del _models[loaded]
        _models[engine.name, role] = load_model(model_dir(engine) / role)
    return _models[engine.name, role]


def _unload_idle() -> None:
    """Free separate design models (Qwen's 1.7B) when no new voices have been made for a while."""
    if time.monotonic() - _last_design < DESIGNER_IDLE_SECONDS:
        return
    idle = [k for k in _models if k[1] == ENGINES[k[0]].design_role != ENGINES[k[0]].read_role]
    if idle:
        import mlx.core as mx

        for k in idle:
            del _models[k]
        mx.clear_cache()


class NoAudio(RuntimeError):
    """The model said nothing at all, as it does for a line of a lone letter ("H")."""


def _generate(gen) -> np.ndarray:
    import mlx.core as mx

    parts = [r.audio for r in gen]
    if not parts:
        raise NoAudio("The voice made no sound for this line")
    audio = mx.concatenate(parts) if len(parts) > 1 else parts[0]
    mx.eval(audio)
    return np.clip(np.array(audio, dtype=np.float32).ravel(), -1, 1)


def _pitch(samples: np.ndarray) -> float:
    """Median speaking pitch in Hz, from voiced 40 ms frames (0 if none found)."""
    n, hop = int(0.04 * SAMPLE_RATE), int(0.01 * SAMPLE_RATE)
    lo, hi = SAMPLE_RATE // 400, SAMPLE_RATE // 60
    frames = [samples[i:i + n] for i in range(0, len(samples) - n, hop)]
    if not frames:
        return 0.0
    energy = np.array([np.sqrt(np.mean(f ** 2)) for f in frames])
    floor = 0.3 * np.median(energy[energy > 0]) if np.any(energy > 0) else 0
    found = []
    for f, e in zip(frames, energy):
        if e < floor:
            continue
        f = f - f.mean()
        ac = np.correlate(f, f, "full")[n - 1:]
        if ac[0] <= 0:
            continue
        lag = lo + int(np.argmax(ac[lo:hi]))
        if ac[lag] / ac[0] > 0.45:  # clearly periodic: a voiced sound
            found.append(SAMPLE_RATE / lag)
    return float(np.median(found)) if found else 0.0


def _write_wav(path: Path, samples: np.ndarray) -> None:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes((np.clip(samples, -1, 1) * 32767).astype("<i2").tobytes())


# Designing is random, and now and then a voice comes out nothing like its description, which every
# one of the character's lines then copies: Duke Leto, a "deep" man, got 205 Hz with a wide swing and
# sounded like he was shouting, while 15 more designs of him came out at 76-129 Hz.
DESIGN_RETRIES = 3
MAX_MAN_HZ, MAX_YOUNG_MAN_HZ, MAX_HIGH_MAN_HZ = 150, 180, 200
MAX_SWING = 2.8  # the top of the voice's pitch over the bottom
# A man whose voice is this strained sounds like he's shouting, however quiet he is: Dr. Yueh (-3.8,
# "thin, high-pitched") did, and of Dune's other men only Gurney (-3.5) comes near. Kynes (-6.4) is fine.
MAX_STRAIN = -6.0


def _strain(samples: np.ndarray) -> float:
    """How much of a voice's strength is high up, in dB: 1-4 kHz against 80 Hz-1 kHz. Effort raises it."""
    n, hop = 2048, 512
    frames = np.array([samples[i:i + n] * np.hanning(n) for i in range(0, len(samples) - n, hop)])
    if not len(frames):
        return -100.0
    energy = np.sqrt(np.mean(frames ** 2, axis=1))
    power = np.mean(np.abs(np.fft.rfft(frames[energy > 0.3 * np.median(energy[energy > 0])], axis=1)) ** 2, axis=0)
    hz = np.fft.rfftfreq(n, 1 / SAMPLE_RATE)
    return float(10 * np.log10(power[(hz >= 1000) & (hz < 4000)].sum() / (power[(hz >= 80) & (hz < 1000)].sum() + 1e-12)))


def _voice_fits(samples: np.ndarray, description: str) -> bool:
    """Whether a man's voice is about where it should be and doesn't sound shouted. Old voices only
    get the second check, since gravel throws the pitch finder off; boys' and women's are left alone."""
    words = description.lower()
    man = re.search(r"\b(adult|young|middle-aged|elderly) man\b", words)
    if not man:
        return True
    if _strain(samples) > MAX_STRAIN:
        return False
    if man.group(1) == "elderly":
        return True
    n = 2048
    found = [_pitch(samples[i:i + n]) for i in range(0, max(1, len(samples) - n), SAMPLE_RATE // 25)]
    found = [p for p in found if p > 0]
    if not found:
        return False
    limit = MAX_HIGH_MAN_HZ if re.search(r"\bhigh\b", words) else MAX_YOUNG_MAN_HZ if man.group(1) == "young" else MAX_MAN_HZ
    return np.median(found) <= limit and np.percentile(found, 90) / np.percentile(found, 10) <= MAX_SWING


def _design(engine: Engine, key: str) -> Path:
    """The voice's reference clip, designing it now if needed."""
    global _last_design
    ref = voices_dir(engine) / f"{key}.wav"
    if ref.exists():
        return ref
    info_path = voices_dir(engine) / f"{key}.json"
    info = json.loads(info_path.read_text())
    model = _model(engine, engine.design_role)
    samples = _generate(engine.design(model, info["description"]))
    for _ in range(DESIGN_RETRIES):
        if _voice_fits(samples, info["description"]):
            break
        again = _generate(engine.design(model, info["description"]))
        if _voice_fits(again, info["description"]) or _strain(again) < _strain(samples):
            samples = again
    _last_design = time.monotonic()
    info["reference_text"] = REFERENCE_TEXT  # cloning must use exactly what the sample says
    info_path.write_text(json.dumps(info))
    tmp = ref.with_suffix(".tmp.wav")
    _write_wav(tmp, samples)
    tmp.rename(ref)
    return ref


def _design_in_background(engine: Engine, name: str) -> None:
    """While lines are being asked for, it doesn't start at all: designing takes 8-25 seconds and
    can't be interrupted, so it would hold up the line being waited for."""
    if time.monotonic() - _last_line < QUIET_SECONDS:
        threading.Timer(1.0, _submit, args=(BACKGROUND, _design_in_background, engine, name)).start()
        return
    _design(engine, _key(name))
    _queued_designs.discard(name)


@dataclass(frozen=True)
class Style:
    """A way of speaking the narration asks for ("he whispered", "she shouted"), read from a second
    sample of the voice's description designed that way: the clone copies a sample's energy."""
    ending: str  # replaces the description's ", speaking …" part
    text: str  # what the sample says, in that mood
    attempts: int = 1
    # (sample, usual sample, likeness of the two by fingerprint) -> higher is better; tries stop once it's >= 0
    score: Callable | None = None
    # Keep the usual sample's speaker fingerprint and take only the delivery from the styled one:
    # otherwise shouting or crying sounds like someone else (Qwen only).
    keep_voice: bool = False
    deep_ending: str = ""  # used instead of `ending` for voices described as deep
    # Each line is checked against the usual voice: no more than `max_rise` times higher, and the
    # same speaker by fingerprint (at least `min_likeness`). A line that fails is made again; if no
    # take passes, the closest is kept when it's at least `keep_likeness`, else it's read as usual.
    check_line: bool = False
    max_rise: float = 1.7
    min_likeness: float = 0.96
    keep_likeness: float = 0.96
    version: int = 1  # bump when the style's sample changes, so samples and lines are made again


STYLES = {
    # Shouting samples came out two to three times higher than the voice (the Baron's 90 Hz voice
    # shouted at 300 Hz, like someone else): a sample must be at least 3 dB louder and at most
    # 1.8 times higher, and deep voices are asked to bellow instead.
    "loud": Style(", shouting loudly and forcefully.",
                  "Enough! I will not be kept waiting. Bring him to me, now! Do you hear me? Now!",
                  attempts=4, score=lambda s, usual, likeness: min(_loudness(s) - _loudness(usual) - 3, 10 * (1.8 - _pitch_rise(s, usual))),
                  keep_voice=True, deep_ending=", bellowing angrily in a deep, booming voice.", check_line=True, version=2),
    "upset": Style(", speaking in a shaky, tearful, upset voice.",
                   "Please, please don't go. I can't do this without you. I'm so sorry, I never meant for any of this to happen.",
                   keep_voice=True, check_line=True),
}


def style_description(description: str, style: str) -> str:
    """The same voice in another mood: "An adult woman with a clear, poised voice, shouting loudly and forcefully." """
    first = description.split(". ")[0].split(", speaking")[0].rstrip(". ")
    how = STYLES[style]
    their = "her" if re.search(r"\b(woman|girl)\b", first) else "his" if re.search(r"\b(man|boy)\b", first) else "their"
    return first + (how.deep_ending if how.deep_ending and re.search(r"\bdeep\b", first) else how.ending).format(their=their)


def style_tag(style: str) -> str:
    """`style` with its version, for naming samples and cached lines ("loud2")."""
    if emotions.active():
        return emotions.tag(style)
    version = STYLES[style].version if style in STYLES else 1
    return style if version == 1 else f"{style}{version}"


def _style_path(engine: Engine, key: str, style: str) -> Path:
    return voices_dir(engine) / f"{key}-{style_tag(style)}.wav"


def _median_pitch(samples: np.ndarray) -> float:
    found = [p for p in (_pitch(samples[i:i + 2048]) for i in range(0, len(samples) - 2048, 1200)) if p > 0]
    return float(np.median(found)) if found else 0.0


def _pitch_rise(samples: np.ndarray, usual: np.ndarray) -> float:
    base = _median_pitch(usual)
    return _median_pitch(samples) / base if base else 1.0


def supports(voice: str, style: str) -> bool:
    """Whether a line in this voice can be read in this style now. With the emotions add-on, once its sample is made."""
    engine = engine_of(voice)
    if engine and emotions.active():
        return emotions.ready(voice, style)
    return bool(engine) and style in engine.styles


def _voiced(samples: np.ndarray) -> float:
    """The share of the clip that has a pitch (voiced speech, not breath or silence)."""
    starts = range(0, len(samples) - 2048, 1200)
    return sum(_pitch(samples[i:i + 2048]) > 0 for i in starts) / max(1, len(starts))


def _loudness(samples: np.ndarray) -> float:
    return float(20 * np.log10(np.sqrt(np.mean(samples ** 2)) + 1e-9))


def _read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path)) as w:
        return np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float32) / 32768


def _design_style(engine: Engine, key: str, style: str) -> Path:
    """The voice's sample for `style`, designed the first time a line needs it. Designing is random,
    so styles with a check try up to `attempts` times and keep the best."""
    ref = _style_path(engine, key, style)
    if not ref.exists():
        how = STYLES[style]
        description = style_description(json.loads((voices_dir(engine) / f"{key}.json").read_text())["description"], style)
        usual = _read_wav(_design(engine, key))
        best, best_score = None, -1e9
        for _ in range(how.attempts):
            samples = _generate(engine.design(_model(engine, engine.design_role), description, how.text))
            score = how.score(samples, usual, _likeness(engine, samples, usual) if engine.fingerprint else 1.0) if how.score else 0.0
            if score > best_score:
                best, best_score = samples, score
            if score >= 0:
                break
        tmp = ref.with_suffix(".tmp.wav")
        _write_wav(tmp, best)
        tmp.rename(ref)
    return ref


def _likeness(engine: Engine, a: np.ndarray, b: np.ndarray) -> float:
    """How alike two clips' speakers are, by the reading model's speaker fingerprint (1 = the same)."""
    import mlx.core as mx

    model = _model(engine, engine.read_role)
    x, y = (np.array(model.extract_speaker_embedding(mx.array(c))).ravel() for c in (a, b))
    return float(x @ y / (np.linalg.norm(x) * np.linalg.norm(y) + 1e-9))


def _speak(engine: Engine, out: Path, text: str, key: str, style: str = "") -> None:
    global _last_line
    try:
        if style and emotions.active() and emotions.ready(f"{engine.name}:{key}", style):
            try:
                return _save(emotions.speak(engine, text, key, style), text, out)
            except NoAudio:
                style = ""
        _speak_line(engine, out, text, key, style)
    finally:
        _last_line = time.monotonic()  # quiet is measured from when a line finished


def _speak_many(engine: Engine, key: str, items: list[tuple[Path, str]]) -> None:
    """Several lines in one voice at once, which takes under half the time and energy and no more
    memory. They sound as different from lines made alone as any two readings of a line do. Each
    then gets the same checks as a line made alone."""
    global _last_line
    try:
        ref = _design(engine, key)
        info = json.loads((voices_dir(engine) / f"{key}.json").read_text())
        ref_text = info.get("reference_text", CALM_REFERENCE_TEXT)
        model, usual = _model(engine, engine.read_role), _read_wav(ref)

        def batch(texts: list[str]) -> list[np.ndarray | None]:
            parts: dict[int, list[np.ndarray]] = {}
            for r in engine.read_many(model, texts, ref, ref_text):
                parts.setdefault(r.sequence_idx, []).append(np.array(r.audio, dtype=np.float32).ravel())
            made = [np.clip(np.concatenate(parts[i]), -1, 1) if i in parts else None for i in range(len(texts))]
            return [s if s is not None and len(s) > SAMPLE_RATE // 10 else None for s in made]

        # A take that fails its checks is made again together with the others that failed, not one at
        # a time: alone, a take takes twice as long, and four lines in ten need a second one.
        takes = [[s] if s is not None else [] for s in batch([text for _, text in items])]
        judged: dict[int, tuple] = {}
        for _ in range(SPARE_ROUNDS):
            again = [i for i, (_, text) in enumerate(items) if takes[i] and not _good(engine, takes[i][-1], text, usual, judged)]
            if not again:
                break
            for i, s in zip(again, batch([items[i][1] for i in again])):
                if s is not None:
                    takes[i].append(s)
        for i, (out, text) in enumerate(items):
            _speak_line(engine, out, text, key, first=takes[i][0] if takes[i] else None, spares=takes[i][1:], judged=judged)
    finally:
        _last_line = time.monotonic()


def _speak_line(engine: Engine, out: Path, text: str, key: str, style: str = "", first: np.ndarray | None = None,
                spares: list[np.ndarray] | None = None, judged: dict[int, tuple] | None = None) -> None:
    """Makes one line, checks it and keeps the best take. `first` and `spares` are takes made already
    (with other lines), used before any is made here; `judged` is what's known of them (see _good)."""
    spares = list(spares or [])
    ref = _design(engine, key)
    info = json.loads((voices_dir(engine) / f"{key}.json").read_text())
    ref_text = info.get("reference_text", CALM_REFERENCE_TEXT)  # voices made before samples were recorded with it
    usual = ref
    model = _model(engine, engine.read_role)
    if style in engine.styles:
        ref, ref_text = _design_style(engine, key, style), STYLES[style].text
    styled = style in engine.styles and STYLES[style].keep_voice and engine.fingerprint
    usual_text = info.get("reference_text", CALM_REFERENCE_TEXT)

    def generate() -> np.ndarray:
        if spares and not styled:
            return spares.pop(0)
        for _ in range(2):
            try:
                return read()
            except NoAudio:
                pass
        # It's a pause rather than an error: a line that can't be made would hold up every line
        # made with it, and the iPhone's saved hours stop at the first line missing.
        return np.zeros(int(0.3 * SAMPLE_RATE), np.float32)

    def read() -> np.ndarray:
        if not styled:
            return _generate(engine.read(model, text, ref, ref_text))
        import mlx.core as mx

        fingerprint = model.extract_speaker_embedding
        model.extract_speaker_embedding = lambda audio, sr=24000: fingerprint(mx.array(_read_wav(usual)), sr)
        try:
            return _generate(engine.read(model, text, ref, ref_text))
        finally:
            model.extract_speaker_embedding = fingerprint

    samples = first if first is not None else generate()
    acceptable = lambda s: True
    if styled and STYLES[style].check_line:
        # A styled line can still come out as someone else (higher, another accent): it's made
        # again, and if it still isn't them, read in the usual voice.
        usual_samples = _read_wav(usual)
        how = STYLES[style]

        def likeness(s: np.ndarray) -> float:  # 0 if it's too high to be them
            return 0.0 if _pitch_rise(s, usual_samples) > how.max_rise else _likeness(engine, s, usual_samples)

        best = likeness(samples)
        for _ in range(STYLE_RETRIES):
            if best >= how.min_likeness:
                break
            again = generate()
            if (alike := likeness(again)) > best:
                samples, best = again, alike
        if best < how.keep_likeness:
            styled, ref, ref_text = False, usual, usual_text
            samples = generate()
        else:
            acceptable = lambda s: likeness(s) >= min(best, how.min_likeness)
    elif engine.fingerprint and short_line(text) and samples.any():
        # A line of a word or three is often read by someone else: with so little to say, the clone
        # drifts (one take in four of Leto's "Well, gentlemen," came out 30-70% higher than his
        # voice). It's made again until it sounds like them, keeping the closest.
        usual_samples, enough = _read_wav(usual), _short_enough(text)

        def score(s: np.ndarray) -> float:
            return _short_score(engine, s, text, usual_samples)

        best = score(samples)
        for _ in range(SHORT_RETRIES):
            if best >= enough:
                break
            again = generate()
            if (alike := score(again)) > best:
                samples, best = again, alike
        acceptable = lambda s: score(s) >= min(best, enough)

    # About one line in six stops while its last sound is still going (the model ends a frame too
    # soon), which sounds clipped; some statements end rising like a question, and many yes/no
    # questions end flat like a statement. Those are made again, keeping the best ending (of the
    # takes that are still the same person).
    tune = intonation(text)

    # By take, as listening to one takes a moment. A copy: takes made here are let go of after this
    # line, and another line's take could then have the same id.
    found = dict(judged or {})
    # A word heard the same wrong way in two takes is the listener mishearing it ("traitor" as
    # "trader"), not the voice: it no longer counts.
    misheard: set[tuple[int, str]] = set()

    def faults(s: np.ndarray) -> tuple[int, int, float, float, float]:
        # Sound that isn't speech and wrong words are worst, then the wrong tune, then a clipped end.
        if id(s) not in found:
            found[id(s)] = _take_faults(engine, s, text)
        noise, wrong, off, other, end = found[id(s)]
        wrong = len(set(wrong) - misheard)
        return 4 * int(noise > 0) + 4 * int(wrong > 0) + 2 * int(off > 0) + other, wrong, noise, off, end

    takes = [samples, *spares]  # kept, so a take's id isn't reused while its faults are remembered
    for _ in range(0 if not samples.any() else TUNE_RETRIES if tune == "question" else CUT_RETRIES):  # a pause has no ending to fix
        if not faults(samples)[0]:
            break
        takes.append(again := generate())
        faults(again)  # listened to
        misheard |= set(found[id(samples)][1]) & set(found[id(again)][1])
        if faults(again) < faults(samples) and acceptable(again):
            samples = again
    _save(samples, text, out)


def _save(samples: np.ndarray, text: str, out: Path) -> None:
    with tempfile.NamedTemporaryFile(suffix=".wav", dir=out.parent, delete=False) as tmp:
        wav = Path(tmp.name)
    _write_wav(wav, _tidy_ends(_longer_pauses(samples, text)))
    system.encode(wav, out, SAMPLE_RATE)


def _take_faults(engine: Engine, s: np.ndarray, text: str) -> tuple:
    """What's wrong with a take: (seconds of sound that isn't speech, words said wrong, how far the
    tune is off, clipped end, dots run through and croaks, how loud the end is)."""
    tune = intonation(text)
    clipped, rise = _ending(s) > CUT_DB, _end_rise(s) if tune else 1.0
    # A line with no tune to keep ("he said," "What then?" "…") is never off.
    off = (max(0.0, rise - MAX_STATEMENT_RISE) if tune == "statement" else
           max(0.0, MIN_QUESTION_RISE - rise) if tune == "question" else 0.0)
    if tune == "statement":  # its last word said loud and high, like a shout
        off += max(0.0, _tail_lift(s) - MAX_TAIL_LIFT)
    ran_on = _dots_gaps(s, text)[1] if SPACED_DOTS in text else 0  # ran straight through the dots
    noise, wrong = _listen(engine, s, text)
    return noise, wrong, off, int(clipped) + ran_on + 2 * _croaks(s), _ending(s)


def _short_enough(text: str) -> float:
    return MIN_ONE_WORD_LIKENESS if len(text.split()) == 1 else MIN_SHORT_LIKENESS


def _short_score(engine: Engine, s: np.ndarray, text: str, usual: np.ndarray) -> float:
    """How like the speaker a short line's take is; much less when it's too high to be them."""
    limit = MAX_SHORT_RISE_QUESTION if intonation(text) == "question" else MAX_SHORT_RISE
    return _likeness(engine, s, usual) - max(0.0, _pitch_rise(s, usual) - limit)


def _good(engine: Engine, s: np.ndarray, text: str, usual: np.ndarray, judged: dict[int, tuple]) -> bool:
    """Whether a take passes the checks _speak_line makes, so no other is needed. What's found is kept
    in `judged`, by take, for _speak_line."""
    if not s.any():
        return True  # a pause
    if engine.fingerprint and short_line(text) and _short_score(engine, s, text, usual) < _short_enough(text):
        return False
    judged[id(s)] = _take_faults(engine, s, text)
    noise, wrong, off, other, _ = judged[id(s)]
    return not (noise or wrong or off or other)


STYLE_RETRIES = 2
CUT_RETRIES = 2
SPARE_ROUNDS = 2  # rounds of retakes made together for a group of lines (see _speak_many)
# Lines this short are checked for being read in the speaker's voice (see _speak_line). By the
# fingerprint, Leto's good takes of a two-word line scored 0.97-0.98, those that weren't him 0.90-0.96
# (one word is too little to tell by: right or not, it scores 0.95-0.97, so the pitch tells); and a
# take more than 1.2 times higher than the voice (1.35 for a question, which rises) isn't them.
SHORT_WORDS = 3
SHORT_RETRIES = 3
MIN_SHORT_LIKENESS, MIN_ONE_WORD_LIKENESS = 0.97, 0.95
MAX_SHORT_RISE, MAX_SHORT_RISE_QUESTION = 1.2, 1.35
# Sound this far before the first word the listener hears, or after the last, isn't speech (see
# _stray). In 5,800 lines of Dune, 99% had less than 0.22 s before and 0.25 s after; past these limits
# were 1% of lines, nearly all with a thump, tick, hiss or stray syllable at the start or end.
STRAY_BEFORE, STRAY_AFTER = 0.25, 0.35
SOUND_DB = -30  # quieter than this against the loudest 10 ms is silence (breath is quieter still)
SHORT_VERSION = 1  # in the name of the audio of short lines: bump to make only those again


def short_line(text: str) -> bool:
    return len(text.split()) <= SHORT_WORDS
# Speech ending louder than this (against the loudest 20 ms) stopped mid-sound: in the voices' own
# recordings 4% of endings are this loud, in lines made with the old check (which looked at the
# clip's silent end) 18%.
CUT_DB = -28
SPEECH_DB = -40
# A line's last 200 ms of voice against the 600 ms before (see _end_rise). Of 476 saved statements
# the middle half ended between 0.89 and 1.04; 7% went past 1.15 and sound like questions ("This is
# a harvester factory." at 1.29). Yes/no questions read well ended at a median 1.15, but 44% of them
# stayed under 1.1 and sound like statements ("Do you dream every night?" at 1.01).
MAX_STATEMENT_RISE = 1.15
MIN_QUESTION_RISE = 1.1
# A statement's last 800 ms of voice this much higher than the whole line is its last word shouted
# ("the familiar scrawl. . . Yooay's." at 1.25-1.32 in half its takes). Of 400 saved lines of Dune, 1%
# of statements went past it.
MAX_TAIL_LIFT = 1.2
TUNE_RETRIES = 2  # a third try fixed few flat questions more, and cost a take each
TUNE_VERSION = 1  # in the name of the audio of questions: bump to make only those again
FADE_IN_MS, FADE_OUT_MS, TAIL_MS = 5, 40, 40
# A question asking who, what, where… falls at the end in English, like a statement, so it's left
# as read; one asking yes or no ("Do you…?", "Nothing to identify him?") rises.
WH_QUESTION = re.compile(r"^\W*(?:[A-Z][\w’'-]*,\s*)?(?:(?:and|but|so|well|then|oh|now|or)\W+)*"  # "Chani, what is this?"
                         r"(?:who|whom|whose|what|whatever|where|when|why|how|which)\b", re.IGNORECASE)
CLOSERS = "\"”’')]"


def _sound_span(samples: np.ndarray) -> tuple[float, float]:
    """Where the clip's sound begins and ends, in seconds (anything above SOUND_DB of its loudest 10 ms)."""
    frame = SAMPLE_RATE // 100
    n = len(samples) // frame
    rms = np.sqrt(np.mean(samples[:n * frame].reshape(n, frame) ** 2, axis=1)) + 1e-9
    on = np.where(20 * np.log10(rms / rms.max()) > SOUND_DB)[0]
    return (on[0] / 100, (on[-1] + 1) / 100) if len(on) else (0.0, 0.0)


def _listen(engine: Engine, samples: np.ndarray, text: str) -> tuple[float, list[tuple[int, str]]]:
    """What the listener (see LISTENER) makes of a take: the seconds of sound before its first word or
    after its last (see _stray), and the words it heard wrong (see _wrong_words). Nothing while
    there's no listener yet."""
    model = _listener(engine) if samples.any() else None
    if model is None:
        return 0.0, []
    import mlx.core as mx

    n = int(len(samples) * LISTENER_RATE / SAMPLE_RATE)
    heard = np.interp(np.arange(n) * SAMPLE_RATE / LISTENER_RATE, np.arange(len(samples)), samples).astype(np.float32)
    try:
        result = model.generate(mx.array(heard))
    except Exception as e:  # a line is better unchecked than not made
        print(f"[designed] the listener failed: {e!r}", flush=True)
        return 0.0, []
    return _stray(samples, text, result), _wrong_words(text, result.text) + _wrong_names(text, result.text)


def _stray(samples: np.ndarray, text: str, result) -> float:
    """Seconds of sound before the first word the listener heard, or after the last; 0 when there's
    nothing to go by: it heard fewer words than `text` has."""
    if len(result.text.split()) < len(re.findall(r"[\w’']+", text)):
        return 0.0  # it missed a word ("Busy!"), which may be the sound it didn't place
    words = [t for sentence in result.sentences for t in sentence.tokens if t.text.strip()]
    if not words:
        return 0.0
    start, end = _sound_span(samples)
    return max(0.0, words[0].start - start - STRAY_BEFORE) + max(0.0, end - words[-1].end - STRAY_AFTER)


_dictionary: set[str] | None = None
SAME_SPELLING = 0.7  # what's heard this alike in its letters is the same word, spelled the listener's way


def _known(word: str) -> bool:
    """An ordinary English word, which the listener can be trusted to hear (it hears names and the
    book's respellings, "Yooay", as whatever they sound like: "you always")."""
    global _dictionary
    if _dictionary is None:
        try:
            _dictionary = {w.strip().lower() for w in open("/usr/share/dict/words", encoding="utf-8")} | {"a", "i"}
        except OSError:  # no word list here: lower-case words in the text are taken as ordinary ones
            _dictionary = set()
    return not _dictionary or word.split("'")[0] in _dictionary


def _wrong_words(text: str, heard: str) -> list[tuple[int, str]]:
    """The words of `text` the voice said wrong or left out, and those it added, as (place in the
    text, what was heard). Only ordinary words in lower case count: "a time to hate" heard as "a time
    and a hate" is ("to", "and a")."""
    def words(t: str) -> list[str]:
        return re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", t.replace("’", "'"))

    def letters(ws: list[str]) -> str:
        return "".join(re.sub(r"'s$", "", w) for w in ws)

    said, got = words(text), [w.lower() for w in words(heard)]
    respelled = store.respellings()  # "sietch" said as "seech", which it hears as "siege"
    plain = [w.lower() for w in said]
    wrong = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, plain, got, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        if op == "insert":
            if all(_known(w) for w in got[j1:j2]):
                wrong.append((i1, " ".join(got[j1:j2])))
            continue
        # A name among them throws the words around it out of line, and a near spelling is the
        # listener's ("Be hush" as "behush", "surgeon's" as "surgeon", "ducal" as "dukeal").
        if not all(said[i].islower() and _known(plain[i]) and plain[i] not in respelled for i in range(i1, i2)):
            continue
        if op == "replace" and difflib.SequenceMatcher(None, letters(plain[i1:i2]), letters(got[j1:j2])).ratio() >= SAME_SPELLING:
            continue
        wrong += [(i, " ".join(got[j1:j2])) for i in range(i1, i2)]
    return wrong


# Spellings that sound alike, so a name can be compared with what the listener wrote down for it
# ("Mooahdeeb" with "Mu'adib"), in the order they're replaced.
_SOUNDS = [(re.compile(a), b) for a, b in (
    ("yy", "y"), ("ph", "f"), ("tch|sch|sh|ch", "C"), ("th", "t"), ("gh", "g"), ("ck", "k"), ("qu", "ku"), ("x", "ks"),
    ("oo|ou|ew(?![aeiou])|ue", "u"), ("ee|ea|ie|ei|ey|y", "i"), ("ai|ay", "e"), ("ah|aw(?![aeiou])|au|oa|oh|o", "a"),
    ("c|q", "k"), ("z", "s"), ("j", "g"), ("h", ""), ("C", "c"), (r"(.)\1+", r"\1"))]
_ALIKE = [set(p) for p in ("td", "kg", "pb", "fv", "sc", "cg", "kc", "mn", "wu")]
# A name this far from what was heard was said wrong. "Mooahdeeb" heard as "muadib" is 0 away, as
# "moudib" (a syllable lost) 1, as "moord" 2.5.
NAME_OFF = 1.5


def _sounds(text: str) -> str:
    text = re.sub(r"[^a-z]", "", unicodedata.normalize("NFD", text.lower()))
    for rx, by in _SOUNDS:
        text = rx.sub(by, text)
    return text


def _name_distance(name: str, heard: str) -> tuple[float, str]:
    """How far `name` is from the part of `heard` most like it, both by sound, and that part."""
    said, got = _sounds(name), _sounds(heard)
    vowels = set("aeiu")
    row = [(0.0, j) for j in range(len(got) + 1)]  # (distance, where in `got` it starts)
    for i, x in enumerate(said, 1):
        new = [(float(i), 0)]
        for j, y in enumerate(got, 1):
            swap = 0 if x == y else 0.5 if {x, y} <= vowels or {x, y} in _ALIKE else 1
            new.append(min((row[j - 1][0] + swap, row[j - 1][1]), (row[j][0] + 1, row[j][1]),
                           (new[j - 1][0] + (0.5 if y in vowels else 1), new[j - 1][1])))
        row = new
    end = min(range(len(row)), key=lambda j: row[j][0])
    return row[end][0], got[row[end][1]:end]


def _wrong_names(text: str, heard: str) -> list[tuple[int, str]]:
    """The names in `text` the voice said as something else, as _wrong_words gives them. The voices
    guess at a made-up name afresh each time, and now and then lose a syllable of it."""
    respelled, wrong = store.respellings(), []
    for i, w in enumerate(re.findall(r"[^\W\d_]+(?:['’][^\W\d_]+)?", text)):
        name = re.sub(r"['’]s$", "", w)
        if len(_sounds(name)) < 4 or not (name.lower() in respelled or name[0].isupper() and not name.isupper() and not _known(name.lower())):
            continue
        off, part = _name_distance(name, heard)
        if off >= NAME_OFF:
            wrong.append((i, part))
    return wrong


def intonation(text: str) -> str:
    """How the end of `text` should sound: "statement" (falls or stays level), "question" (rises), or
    "" (anything goes: a wh-question, a line trailing off)."""
    end = text.rstrip(CLOSERS + " ")
    if end.endswith("?"):
        sentences = re.split(r"(?<=[.!?…])\s+", end.replace(SPACED_DOTS, "…").strip(CLOSERS + "“‘ "))
        return "" if WH_QUESTION.match(sentences[-1].lstrip(CLOSERS + "“‘ ")) else "question"
    return "statement" if end.endswith((".", "!")) and not end.endswith(SPACED_DOTS) else ""


# Now and then the voice comes back from a pause with a croak, an octave too low, before it finds its
# pitch: it sounds like someone else for a moment ("sanctuary, | and that" in Dune). Of 1,200 pauses
# in 479 saved lines, 1.3% were followed by this much of it, and most by none.
CROAK_SECONDS = 0.06


def _croaks(samples: np.ndarray) -> int:
    """How many of the clip's pauses are followed by a croak (see CROAK_SECONDS)."""
    hop, size = SAMPLE_RATE // 100, SAMPLE_RATE // 20
    if len(samples) < size + hop:
        return 0
    frames = np.lib.stride_tricks.sliding_window_view(samples, size)[::hop]
    level = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-6)
    # Pitch by autocorrelation, at a quarter of the rate, between 70 and 450 Hz
    x = frames[:, ::4] - frames[:, ::4].mean(axis=1, keepdims=True)
    window, rate, n = np.hanning(x.shape[1]), SAMPLE_RATE // 4, 1024
    low, high = rate // 450, rate // 70 + 1
    own = np.fft.irfft(np.abs(np.fft.rfft(x * window, n, axis=1)) ** 2, axis=1)[:, :high]
    shape = np.fft.irfft(np.abs(np.fft.rfft(window, n)) ** 2)[:high]
    alike = own / (own[:, :1] + 1e-12) / (shape / shape[0])
    lag = low + alike[:, low:].argmax(axis=1)
    pitch, voiced = rate / lag, alike[np.arange(len(lag)), lag]
    clear = (voiced > 0.7) & (level > level.max() - 20)
    if clear.sum() < 20:
        return 0
    deep = (pitch < 0.66 * np.median(pitch[clear])) & (voiced > 0.4) & (level > np.median(level[clear]) - 9)
    loud = level > level.max() - 35
    found = quiet = 0
    for i in range(len(loud)):
        if not loud[i]:
            quiet += 1
            continue
        if 12 <= quiet < i:  # sound again after a pause, which isn't the clip's start
            run = longest = 0
            for d in deep[i:i + 22]:
                run = run + 1 if d else 0
                longest = max(longest, run)
            found += longest >= CROAK_SECONDS * 100
        quiet = 0
    return found


def _ending(samples: np.ndarray) -> float:
    """How loud the last 20 ms of speech are, in dB against the loudest 20 ms of the line. The model
    follows its last sound with a moment of silence, so this looks where the speech ends (the last
    20 ms above SPEECH_DB), not at the end of the clip."""
    frame = SAMPLE_RATE // 50
    n = len(samples) // frame
    if n < 2:
        return -100.0
    rms = np.sqrt(np.mean(samples[:n * frame].reshape(n, frame) ** 2, axis=1)) + 1e-9
    db = 20 * np.log10(rms / rms.max())
    speech = np.where(db > SPEECH_DB)[0]
    return float(db[speech[-1]]) if len(speech) else -100.0


def _pitch_track(samples: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The voice's pitch every 20 ms where it's voiced: (frame numbers, Hz). A jump to double or half
    between neighbouring frames is the pitch finder slipping an octave, and is folded back."""
    hop = SAMPLE_RATE // 50
    times, pitches = [], []
    for i in range(0, len(samples) - 2048, hop):
        p = _pitch(samples[i:i + 2048])
        if p <= 0:
            continue
        if pitches:
            while p / pitches[-1] > 1.8:
                p /= 2
            while p / pitches[-1] < 0.55:
                p *= 2
        times.append(i // hop)
        pitches.append(p)
    return np.array(times), np.array(pitches)


def _end_rise(samples: np.ndarray) -> float:
    """The pitch of a line's last 200 ms of voice over that of the 600 ms before (1 = level)."""
    t, p = _pitch_track(samples)
    if len(p) < 10:
        return 1.0
    last, before = p[t > t[-1] - 10], p[(t <= t[-1] - 10) & (t > t[-1] - 40)]
    return float(np.median(last) / np.median(before)) if len(before) >= 5 else 1.0


def _tail_lift(samples: np.ndarray) -> float:
    """The pitch of a line's last 800 ms of voice over that of the whole line (1 = level)."""
    t, p = _pitch_track(samples)
    if len(p) < 10:
        return 1.0
    return float(np.median(p[t > t[-1] - 40]) / np.median(p))


# "…" written as ". . ." stops the voice skipping the pause (a third of readings had none); it still
# doesn't pause for long, so the silence it leaves is lengthened. This beat reading the line in pieces
# in a blind test.
DOTS = re.compile(r"(?:\s*(?:…|\.\s?\.\s?\.)\.?\s*)+")
DASHES = re.compile(r"\s*(?:—|―|-{2,})\s*|\s+–\s+")  # a long dash stops the voice the same way; not "1914–1918"
SPACED_DOTS = ". . ."
# A dash before the last word or two of a line ("the familiar scrawl—Yueh’s.") reads as a comma: after
# a pause, so little is said loud and high, like a shout (3 takes in 6 of that line; with a comma, none).
SHORT_ENDING = re.compile(rf"(?:{DASHES.pattern})(?=(?:[\w’'-]+\s+)?[\w’'-]+[.!]?[{re.escape(CLOSERS)}]*\s*$)")


def dash_pauses(text: str) -> str:
    """`text` with its long dashes written as the pause the voice makes at "…" (see DOTS), or as a comma
    before a short ending (see SHORT_ENDING)."""
    text = SHORT_ENDING.sub(lambda m: ", " if text[:m.start()].strip() else m.group(0), text)
    return DASHES.sub("…", text)
DOTS_PAUSE, DOTS_TAIL = 0.65, 0.45  # seconds at dots in a line, and after dots ending one
DOTS_MIN_GAP = 0.16  # seconds; anything shorter can be a silence inside a word
PAUSES_VERSION = 2  # in the name of the audio of lines with dots: bump to make only those again


def spaced_dots(text: str) -> str:
    """`text` with its dots written the way the voice pauses at them. Dots starting a line aren't read."""
    if "…" not in text and ". ." not in text and "..." not in text:
        return text
    return DOTS.sub(SPACED_DOTS + " ", DOTS.sub("", text, count=1) if DOTS.match(text) else text).strip()


def _dots_gaps(samples: np.ndarray, text: str) -> tuple[list[tuple[int, int]], int]:
    """The silences (in 20 ms frames) where the voice paused for the dots in `text`, and how many dots
    it didn't pause at. Only a real pause counts: the silence inside a word, like before the k of
    "Harkon", is shorter, and lengthening that splits the word."""
    plain = text.replace(SPACED_DOTS, "…")
    frame = SAMPLE_RATE // 50
    n = len(samples) // frame
    marks = [m.start() / len(plain) for m in re.finditer("…", plain) if plain[m.end():].strip(" .?!\"”’')]")]
    if n < 5 or not marks:
        return [], 0
    rms = np.sqrt(np.mean(samples[:n * frame].reshape(n, frame) ** 2, axis=1))
    on = rms > rms.max() * 0.03
    voiced = np.where(on)[0]
    if not len(voiced):
        return [], len(marks)
    first, last = int(voiced[0]), int(voiced[-1])
    gaps: list[tuple[int, int]] = []
    i = first
    while i <= last:
        if on[i]:
            i += 1
            continue
        j = i
        while j <= last and not on[j]:
            j += 1
        if (j - i) * frame / SAMPLE_RATE >= DOTS_MIN_GAP:
            gaps.append((i, j))
        i = j
    reach = max(0.2 * (last - first), 25)  # on a short line, a word can take up much of it: half a second either way
    chosen: list[tuple[int, int]] = []
    missing = 0
    for mark in marks:
        want = first + mark * (last - first)
        near = [g for g in gaps if g not in chosen and abs((g[0] + g[1]) / 2 - want) < reach]
        if near:
            chosen.append(min(near, key=lambda g: abs((g[0] + g[1]) / 2 - want)))
        else:
            missing += 1
    return sorted(chosen), missing


def _longer_pauses(samples: np.ndarray, text: str) -> np.ndarray:
    """Lengthens the pauses the voice left at the dots in `text`, and adds one after dots ending it."""
    if SPACED_DOTS not in text:
        return samples
    frame = SAMPLE_RATE // 50
    parts, at = [], 0
    for gap in _dots_gaps(samples, text)[0]:
        add = DOTS_PAUSE - (gap[1] - gap[0]) * frame / SAMPLE_RATE
        if add > 0:
            middle = (gap[0] + gap[1]) // 2 * frame  # in silence, so it doesn't click
            parts += [samples[at:middle], np.zeros(int(add * SAMPLE_RATE), np.float32)]
            at = middle
    parts.append(samples[at:])
    if re.search(r"…\s*[\"”’')\]?!]*\s*$", text.replace(SPACED_DOTS, "…")):
        parts.append(np.zeros(int(DOTS_TAIL * SAMPLE_RATE), np.float32))
    return np.concatenate(parts)


def _tidy_ends(samples: np.ndarray) -> np.ndarray:
    """A short fade at each end and a moment of silence after: a line that stops dead clicks, and the
    audio encoder smears a click into noise at the end of the line."""
    samples = samples.astype(np.float32).copy()
    fin, fout = SAMPLE_RATE * FADE_IN_MS // 1000, min(len(samples) // 4, SAMPLE_RATE * FADE_OUT_MS // 1000)
    samples[:fin] *= np.linspace(0, 1, fin, dtype=np.float32)
    if fout:
        samples[-fout:] *= np.linspace(1, 0, fout, dtype=np.float32) ** 2
    return np.concatenate([samples, np.zeros(SAMPLE_RATE * TAIL_MS // 1000, np.float32)])


def synthesize(out: Path, text: str, voice: str, urgent: bool = True, style: str = "") -> None:
    """Render `text` in a designed voice to an audio file at `out` (designing the voice first if needed).
    `style` ("loud", "upset") reads it from the voice's sample designed that way."""
    global _last_line
    _last_line = time.monotonic()
    _submit(URGENT if urgent else PREFETCH, _speak, engine_of(voice), out, text, _key(voice), style).result()


def synthesize_many(voice: str, items: list[tuple[Path, str]]) -> None:
    """Render several lines in one designed voice, each (file, text). Not urgent."""
    _submit(PREFETCH, _speak_many, engine_of(voice), _key(voice), items).result()


def note_listening() -> None:
    global _last_listened
    _last_listened = time.monotonic()


def listening() -> bool:
    """Someone is waiting on lines: a group of lines would keep them waiting longer than one line."""
    return time.monotonic() - _last_listened < LISTENING_SECONDS


def warm_up(engine: Engine) -> None:
    """Load the reading model in the background, so the first line doesn't wait for it."""
    _submit(BACKGROUND, _model, engine, engine.read_role)


def _style_in_background(engine: Engine, name: str, style: str) -> None:
    if time.monotonic() - _last_line < QUIET_SECONDS:
        threading.Timer(1.0, _submit, args=(BACKGROUND, _style_in_background, engine, name, style)).start()
        return
    try:
        _design_style(engine, _key(name), style)
    finally:
        _queued_designs.discard(f"{name}-{style}")


def design_styles_ahead(wanted: list[tuple[str, str]]) -> None:
    """Design these (voice, style) samples in the background, before a shouted or upset line needs one."""
    if emotions.active():
        emotions.want(wanted)
        return
    for name, style in wanted:
        engine = engine_of(name)
        if (engine and style in engine.styles and not _style_path(engine, _key(name), style).exists()
                and f"{name}-{style}" not in _queued_designs):
            _queued_designs.add(f"{name}-{style}")
            _submit(BACKGROUND, _style_in_background, engine, name, style)


def design_ahead(voice_names: list[str]) -> None:
    """Design these voices in the background, so a character's first line doesn't wait for it."""
    for name in voice_names:
        engine = engine_of(name)
        if engine and not designed(name) and name not in _queued_designs:
            _queued_designs.add(name)
            _submit(BACKGROUND, _design_in_background, engine, name).add_done_callback(
                lambda f, n=name: f.exception() and _queued_designs.discard(n))
