"""Emotional readings for designed voices: shouted, upset, afraid, threatening and whispered lines.

Asked to act, the voice designer (Qwen3-TTS) acts well but as somebody else. So each character gets one
sample per emotion, made in three steps that won a series of blind listening tests:

1. the designer acts a passage in that mood, a few times, and the smoothest take is kept;
2. IndexTTS2 says the passage in the character's own voice with that take's emotion;
3. the top of the sample (above 10 kHz) is put back, since IndexTTS2 doesn't make it: the reader copies
   what it hears, and without it every line sounded muffled.

A line is then read from the character's usual sample followed by the emotional one. Hearing both keeps
it them; the emotional one alone came out rough, or as someone else.

IndexTTS2 is an optional add-on (its own Python, about 8.7 GB). Without it, or until a sample is made, or
when one can't be made well, lines are read as designed.py reads them without this.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import store, system

log = logging.getLogger(__name__)
RATE = 24000
VERSION = 1  # bump when samples or takes are made differently, so they and their lines are made again
MIN_MEMORY = 16 * 1024 ** 3
PER_RUN = 5  # samples before IndexTTS2 is started again: it leaks, and fails after about seven
MIN_FREE = 12  # % of memory: below this it's stopped rather than let the Mac swap
MIN_LINES = 2  # lines a character needs in a mood, in the whole book, to be worth a sample
MILD = "-mild"  # "upset-mild": the same acting, with less of its emotion
MILD_STRENGTH = 0.5  # of the full one's


@dataclass(frozen=True)
class Mood:
    endings: tuple[str, ...]  # ways of asking the designer to act it; one take each
    text: str
    strength: float = 0.65
    steps: int = 40


_COLD = ", speaking slowly in a low, cold, quietly threatening voice."
MOODS = {
    "loud": Mood((", shouting loudly and forcefully.", ", speaking loudly and sternly in an angry voice.",
                  ", barking an order in a forceful, commanding voice."),
                 "I have told you again and again that I will not stand for this, and I want every last one of you out of "
                 "here before I lose my temper completely!", strength=0.5, steps=25),
    # Not shouting, but not calm either: what's said between shouts, and by the others in a fight.
    "tense": Mood((", speaking urgently and firmly in a tense, raised voice.",) * 3,
                  "Listen to me carefully, we don't have much time. I need every one of you ready to move the moment I give "
                  "the word, and nobody stops until we are all safely through.", strength=0.5, steps=25),
    "upset": Mood((", speaking in a shaky, tearful voice, close to crying.",) * 3,
                  "Please, you have to listen to me. I gave everything I had for him, and now he is gone, and I don't know "
                  "how I am supposed to go on without him."),
    "afraid": Mood((", speaking fast and breathlessly, tense and frightened.",) * 3,
                   "We have to go right now, they are already inside the house and I can hear them coming up the stairs, so "
                   "please, just take my hand and run."),
    "menace": Mood((_COLD,) * 3,
                   "I know exactly what you did, and I want you to think very carefully about what you say to me next, "
                   "because I will not ask you a second time."),
    "quiet": Mood((", whispering softly and breathily.",) * 3,
                  "Stay close to me and don't make a sound. They are right outside the door, and if we are very quiet they "
                  "will walk past and never know we were here."),
}


# ------------------------------------------------------------------ the add-on


def home() -> Path:
    return store.DATA_DIR / "models" / "emotions"


def _python() -> Path:
    return home() / "python" / "bin" / "python"


def _index() -> Path:
    return home() / "index-tts"


def enough_memory() -> bool:
    return system.MAC and os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") >= MIN_MEMORY


def installed() -> bool:
    if not enough_memory():
        return False
    return _python().exists() and all((_index() / "checkpoints" / f).exists() for f in ("gpt.pth", "s2mel.pth", "hf_cache"))


_active = (float("-inf"), False)


def active() -> bool:
    """Installed, and not turned off in Settings. Looked up once a second: it's asked for every line."""
    global _active
    if time.monotonic() - _active[0] > 1:
        _active = (time.monotonic(), installed() and store.settings().get("emotions", True))
    return _active[1]


# ------------------------------------------------------------------ samples


def _dir() -> Path:
    return home() / "samples"


def _base(voice: str, style: str) -> Path:
    return _dir() / f"{voice.split(':', 1)[1]}-{style}{VERSION}"


def _mood(style: str) -> Mood | None:
    return MOODS.get(style.removesuffix(MILD))


def _nearest(style: str) -> list[str]:
    """The moods to read a line in, its own first, then those closest to it."""
    full = style.removesuffix(MILD)
    if full == "loud":
        return ["loud", "tense", "tense" + MILD]
    if full == "quiet":
        return ["quiet"]
    order = [full, full + MILD] if style == full else [style, full]
    return order + (["loud"] if style == "tense" else [])


def ready(voice: str, style: str) -> bool:
    return bool(_mood(style)) and _base(voice, style).with_suffix(".json").exists()


def nearest(voice: str, style: str) -> str:
    """The mood a line can be read in now: its own, or the one closest to it. "" if there's neither."""
    return next((s for s in _nearest(style) if ready(voice, s)), "")


def _failed(voice: str, style: str) -> bool:
    return _base(voice, style).with_suffix(".failed").exists()


def tag(style: str) -> str:
    return f"{style}-feel{VERSION}"


def prune(in_use: set[str]) -> None:
    """Delete the samples of voices no book uses any more."""
    keys = {v.split(":", 1)[1] for v in in_use if ":" in v}
    for f in _dir().glob("*") if _dir().exists() else []:
        if "-" in f.name and f.name.split("-", 1)[0] not in keys:
            f.unlink(missing_ok=True)


def _asked(book: dict, seg: dict, chapter: int, styles: dict) -> tuple[str, str] | None:
    """The voice and mood of a line that's acted, or None."""
    from . import designed, lines

    style = lines.style_of(seg, styles)
    if not style or not _mood(style):
        return None
    voice = store.voice_for(book, seg, chapter)["voice"]
    return (voice, style) if designed.engine_of(voice) else None


def _counts(book: dict) -> dict[tuple[str, str], int]:
    """How many lines each voice has in each mood, in the whole book."""
    from . import moods

    count: dict[tuple[str, str], int] = {}
    for ci, ch in enumerate(book["chapters"]):
        styles = moods.styles(book, ch["segments"])
        for seg in ch["segments"]:
            if pair := _asked(book, seg, ci, styles):
                count[pair] = count.get(pair, 0) + 1
    return count


def _worth(count: dict[tuple[str, str], int], voice: str, style: str) -> tuple[str, str] | None:
    """The sample to make for a line. A mood a voice has only one line in, in the whole book, isn't worth
    one if there's a sample close to it; and one line that's only a little moved isn't worth one at all."""
    if count.get((voice, style), 0) < MIN_LINES:
        other = next((s for s in _nearest(style) if count.get((voice, s), 0) >= MIN_LINES), None)
        if other:
            return voice, other
        if style.endswith(MILD) or sum(count.get((voice, s), 0) for s in _nearest(style)) < MIN_LINES:
            return None
    return voice, style


def pairs(book: dict, chapters=None) -> list[tuple[str, str]]:
    """The (voice, style) samples the book's lines need, in the order they're needed: those of these
    chapters, or all."""
    from . import moods

    count = _counts(book)
    out: dict[tuple[str, str], None] = {}
    for ci, ch in enumerate(book["chapters"]):
        if chapters is not None and ci not in chapters:
            continue
        styles = moods.styles(book, ch["segments"])
        for seg in ch["segments"]:
            if (pair := _asked(book, seg, ci, styles)) and (sample := _worth(count, *pair)):
                out.setdefault(sample)
    return list(out)


def next_step(book: dict, places: list[tuple[int, int]], most: int) -> tuple[int, list[tuple[str, str]]]:
    """How many of these lines (chapter, segment) can be made after making at most `most` samples, and
    which samples: so the nearest lines don't wait for the samples of lines hours away."""
    from . import moods

    count = _counts(book)
    need: dict[tuple[str, str], None] = {}
    for n, (ci, i) in enumerate(places):
        segs = book["chapters"][ci]["segments"]
        pair = _asked(book, segs[i], ci, moods.styles(book, segs))
        sample = pair and _worth(count, *pair)
        if sample and sample not in need and _to_make(*sample):
            if len(need) >= most:
                return n, list(need)
            need[sample] = None
    return len(places), list(need)


_lock = threading.Lock()
_waiting: dict[tuple[str, str], None] = {}
_first: set[tuple[str, str]] = set()  # of those waiting: someone needs them before the rest
_done = threading.Condition(_lock)
_making: set[tuple[str, str]] = set()
_gave_up: set[tuple[str, str]] = set()  # couldn't be made this time (out of memory, say): not tried again until the next start
_thread: threading.Thread | None = None


def _to_make(voice: str, style: str) -> bool:
    return bool(_mood(style)) and (voice, style) not in _gave_up and not ready(voice, style) and not _failed(voice, style)


def want(wanted: list[tuple[str, str]], first: bool = False) -> list[tuple[str, str]]:
    """Make these samples in the background, before those already waiting if `first`. Returns those still to be made."""
    global _thread
    if not active():
        return []
    todo = [p for p in wanted if _to_make(*p)]
    with _lock:
        for p in todo:
            if p not in _making:
                _waiting.setdefault(p)
        if first:
            _first.update(todo)
        if _waiting and _thread is None:
            _thread = threading.Thread(target=_run, daemon=True, name="emotions")
            _thread.start()
    return todo


def prepare(wanted: list[tuple[str, str]], cancelled=lambda: False, progress=lambda left: None, first: bool = False) -> None:
    """Make these samples and wait for them (for work nobody is listening to: exports, the iPhone's hours)."""
    todo = set(want(wanted, first))
    with _done:
        while (left := todo & (_making | set(_waiting))) and not cancelled():
            system.keep_awake()  # nobody may be at the computer, and asleep it makes nothing
            progress(len(left))
            _done.wait(1)


def status() -> dict:
    """For Settings."""
    from . import emotions_setup

    with _lock:
        making = len(_making) + len(_waiting)
    return {**emotions_setup.status(), "installed": installed(), "enabled": active(), "making": making}


def set_enabled(on: bool) -> None:
    global _active
    store.save_settings({**store.settings(), "emotions": on})
    _active = (float("-inf"), False)


_reading = threading.Lock()
_later: set[tuple[str, int]] = set()


def read_moods(book: dict, chapters: list[int], cancelled=lambda: False, progress=lambda text: None) -> None:
    """Has the local AI read the moods of those of these chapters that haven't been."""
    from . import local_analyzer, moods

    todo = [c for c in chapters if moods.needs_reading(book, c)]
    for n, c in enumerate(todo, 1):
        with _reading:
            if cancelled():
                break
            progress(f"Reading the moods of the scenes… chapter {n} of {len(todo)}")
            if moods.needs_reading(book, c):  # not read by someone else meanwhile
                try:
                    moods.read(book, c, lambda fn, *args: (system.keep_awake(), _when_quiet(fn, *args))[1])
                except Exception:
                    log.exception("Couldn't read the moods of chapter %d", c)
                    break
    if todo:
        _when_quiet(local_analyzer.unload)


def get_ready(book: dict, chapters=None, cancelled=lambda: False, progress=lambda text: None, wait: bool = True) -> None:
    """Has the local AI read these chapters' moods (or all), then makes the samples they need."""
    chapters = list(range(len(book["chapters"])) if chapters is None else chapters)
    read_moods(book, chapters, cancelled, progress)
    wanted = pairs(book, set(chapters))
    if wait:
        prepare(wanted, cancelled, lambda left: progress(f"Making the characters’ emotional samples… {left} left, about a minute each"))
    else:
        want(wanted)


def get_ready_later(book: dict, chapters: list[int]) -> None:
    """get_ready in the background, for chapters about to be listened to."""
    new = [c for c in chapters if (book["id"], c) not in _later]
    if not new:
        return
    _later.update((book["id"], c) for c in new)

    def run() -> None:
        try:
            get_ready(book, new, wait=False)
        finally:
            _later.difference_update((book["id"], c) for c in new)

    threading.Thread(target=run, daemon=True, name="moods").start()


def _run() -> None:
    global _thread
    while True:
        with _lock:
            # On their own: a batch is only finished as a whole.
            batch = ([p for p in _waiting if p in _first] or list(_waiting))[:PER_RUN]
            if not batch:
                _thread = None
                return
            for p in batch:
                del _waiting[p]
                _first.discard(p)
            _making.update(batch)
        try:
            _make(batch)
        except Exception:
            log.exception("Couldn't make emotional samples")
            _gave_up.update(p for p in batch if not ready(*p))
        finally:
            with _done:
                _making.difference_update(batch)
                _done.notify_all()


ATTEMPTS = 2
MAX_WAIT = 120.0


def _when_quiet(fn, *args):
    """Runs this on the voices' thread once no line has been asked for in a moment: it takes several
    seconds, and would hold up a line someone is waiting for."""
    from . import designed

    until = time.monotonic() + MAX_WAIT
    while time.monotonic() - designed._last_line < designed.QUIET_SECONDS and time.monotonic() < until:
        time.sleep(0.5)
    return designed._submit(designed.BACKGROUND, fn, *args).result()


def _make(batch: list[tuple[str, str]]) -> None:
    from . import designed

    _dir().mkdir(parents=True, exist_ok=True)
    todo = list(batch)
    for attempt in range(ATTEMPTS):
        jobs = []
        for voice, style in todo:
            mood, full = _mood(style), style.removesuffix(MILD)
            made = _base(voice, style).with_suffix(".made.wav")
            acted = _base(voice, full).with_suffix(".acted.wav")  # kept: the mild and the full one share it
            ref = _when_quiet(_usual, voice)
            if attempt or not acted.exists():
                takes = [_when_quiet(_act, voice, full, ending) for ending in mood.endings]
                designed._write_wav(acted, min(takes, key=lambda t: t[0])[1])
            jobs.append({"voice": str(ref), "emotion": str(acted), "text": mood.text, "out": str(made),
                         "strength": mood.strength * (MILD_STRENGTH if style.endswith(MILD) else 1), "steps": mood.steps, "seed": attempt})
        _index_tts(jobs)
        again = []
        for (voice, style), job in zip(todo, jobs):
            made = Path(job["out"])
            if made.exists() and _when_quiet(_finish, voice, style, made):
                made.unlink(missing_ok=True)
            else:
                again.append((voice, style, made.exists()))
                made.unlink(missing_ok=True)
        todo = [(v, s) for v, s, _ in again]
        if not todo:
            return
    for voice, style, came_out in again:
        base = _base(voice, style)
        if came_out:  # made, but not good: their lines are read in the usual voice
            base.with_suffix(".failed").write_text("")
        else:
            _gave_up.add((voice, style))
        log.warning("No %s sample for %s", style, voice)


def _index_tts(jobs: list[dict]) -> None:
    """Runs IndexTTS2 until the jobs are made: twice at most, as it can run out of memory partway."""
    path = _dir() / "jobs.json"
    for _ in range(2):
        left = [j for j in jobs if not Path(j["out"]).exists()]
        if not left:
            break
        path.write_text(json.dumps(left))
        env = {**os.environ, "HF_HUB_OFFLINE": "1", "PYTORCH_ENABLE_MPS_FALLBACK": "1", "PYTHONDONTWRITEBYTECODE": "1"}
        for k in ("PYTHONHOME", "PYTHONPATH", "DYLD_LIBRARY_PATH"):  # the app's own Python's
            env.pop(k, None)
        with open(_dir() / "worker.log", "w") as out:
            proc = subprocess.Popen(["/usr/bin/nice", "-n", "10", str(_python()), str(Path(__file__).with_name("emotion_worker.py")),
                                     str(_index()), str(path)], stdout=out, stderr=out, env=env)
            try:
                while proc.poll() is None:
                    if _free() < MIN_FREE:
                        log.warning("Stopped IndexTTS2: the Mac is short of memory")
                        break
                    time.sleep(2)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
    path.unlink(missing_ok=True)


def _free() -> int:
    try:
        text = subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True, timeout=10).stdout
        return int(re.search(r"(\d+)%", text).group(1))
    except (OSError, subprocess.SubprocessError, AttributeError):
        return 100


# On the designed voices' thread (MLX), from here on.


def _semitones(a: np.ndarray, b: np.ndarray) -> float:
    from . import designed

    x, y = designed._median_pitch(a), designed._median_pitch(b)
    return float(12 * np.log2(x / y)) if x and y else 0.0


def _usual(voice: str) -> Path:
    from . import designed as d

    return d._design(d.engine_of(voice), d._key(voice))


def _act(voice: str, style: str, ending: str) -> tuple[float, np.ndarray]:
    """The designer acting the mood's passage once: (how unfit it is, the take)."""
    from . import designed as d

    engine, key, mood = d.engine_of(voice), d._key(voice), MOODS[style]
    calm = d._read_wav(_usual(voice))
    info = json.loads((d.voices_dir(engine) / f"{key}.json").read_text())
    who = info["description"].split(". ")[0].split(", speaking")[0].split(", reading")[0].rstrip(". ")
    s = d._generate(engine.design(d._model(engine, engine.design_role), who + ending, mood.text))
    d._last_design = time.monotonic()
    gaps, ms, _, _ = rhythm(s, mood.text)
    up = _semitones(s, calm)
    cost = gaps * 0.5 + ms / 600 + max(0, up - 7) * 0.6
    if style == "loud":  # must be an effort: in the voice's strain, or higher
        cost += 8 * (d._strain(s) - d._strain(calm) < 3 and up < 2.5)
    else:
        cost += (1 - d._likeness(engine, s, calm)) * 40
        cost += d._voiced(s) * 12 if style == "quiet" else max(0, up - 1) * 0.8 if style == "menace" else max(0, 1 - up) * 0.6
    return cost, s


MIN_SAMPLE_LIKENESS = 0.93


def _finish(voice: str, style: str, made: Path) -> bool:
    """Turns what IndexTTS2 made into the sample lines are read from. False if it isn't good enough."""
    from . import designed as d

    engine, key, mood = d.engine_of(voice), d._key(voice), _mood(style)
    calm = d._read_wav(d._design(engine, key))
    info = json.loads((d.voices_dir(engine) / f"{key}.json").read_text())
    calm_text = info.get("reference_text", d.CALM_REFERENCE_TEXT)
    s = _restore_top(_to_24k(made), calm)
    on = np.where(np.abs(s) > 0.02 * np.abs(s).max())[0]
    s = s[max(0, on[0] - 1200):on[-1] + 1200]
    k = np.arange(len(s))
    s = s * np.minimum(1, np.minimum(k, k[::-1]) / 600)
    level = 0.05 if style == "quiet" else 0.1
    s = np.clip(s / _level(s) * level, -0.99, 0.99)
    # Silence at the end, or a breath at the end of the sample starts every line.
    s = np.concatenate([s, np.zeros(7200)]).astype(np.float32)
    alike = d._likeness(engine, s, calm)
    _, wrong = d._listen(engine, s, mood.text)
    if alike < MIN_SAMPLE_LIKENESS or len(wrong) > 2:
        log.warning("%s %s sample turned down: likeness %.3f, wrong words %s", voice, style, alike, wrong)
        return False
    both = np.concatenate([calm / _level(calm) * level, np.zeros(6000), s])
    base = _base(voice, style)
    d._write_wav(base.with_suffix(".wav"), both)
    d._write_wav(base.with_suffix(".one.wav"), s)
    _, _, pace, swing = rhythm(calm, calm_text)
    base.with_suffix(".json").write_text(json.dumps({  # last: it says the sample is ready
        "text": f"{calm_text.strip()} {mood.text}", "likeness": round(alike, 3), "pace": pace, "swing": swing,
        "usual": 0.7 if d._median_pitch(calm) < DEEP_HZ else 0.5}))
    return True


DEEP_HZ = 111.5  # deep voices hold together better with more of their usual voice print


def _level(s: np.ndarray) -> float:
    return float(np.sqrt(np.mean(s[np.abs(s) > 0.01] ** 2)) + 1e-9)


def _to_24k(path: Path) -> np.ndarray:
    """IndexTTS2's 22,050 Hz clip at 24 kHz, keeping everything up to its limit."""
    import wave

    import scipy.signal as sg

    with wave.open(str(path)) as w:
        rate = w.getframerate()
        x = np.frombuffer(w.readframes(w.getnframes()), "<i2").reshape(-1, w.getnchannels())[:, 0] / 32768
    if rate == RATE:
        return x
    assert rate == 22050, rate
    return sg.resample_poly(x, 160, 147, window=sg.firwin(2 * 160 * 64 + 1, 10950 / (rate * 80), window=("kaiser", 9)))


def _band(x: np.ndarray, lo: float, hi: float) -> float:
    """Level in dB between two frequencies, over the louder part of the clip."""
    import scipy.signal as sg

    f, _, z = sg.stft(x, RATE, nperseg=2048)
    p = np.abs(z) ** 2
    e = p.sum(0)
    return float(10 * np.log10(p[:, e > np.percentile(e, 40)].mean(1)[(f >= lo) & (f < hi)].mean() + 1e-14))


TOP = 10300


def _restore_top(x: np.ndarray, calm: np.ndarray) -> np.ndarray:
    """Fills in the sound above 10.3 kHz from the band just below it, as strong as the usual voice has it."""
    import scipy.signal as sg

    cut = lambda s, kind, hz, order: sg.sosfiltfilt(sg.butter(order, hz, kind, fs=RATE, output="sos"), s)
    below = cut(x, "bandpass", [TOP - 1750, TOP - 50], 8)
    top = np.real(sg.hilbert(below) * np.exp(2j * np.pi * 1700 * np.arange(len(x)) / RATE))
    top = cut(top, "high", TOP, 8)
    want = _band(x, 8500, 10000) + _band(calm, 10500, 11500) - _band(calm, 8500, 10000)
    return cut(x, "low", TOP, 10) + top * 10 ** ((want - _band(top, 10500, 11500)) / 20)


# ------------------------------------------------------------------ lines


def rhythm(s: np.ndarray, text: str) -> tuple[int, int, float, float]:
    """(pauses inside the line, their total ms, syllables a second, how much loudness swings in dB)."""
    s = s / (np.abs(s).max() + 1e-9)
    e = 20 * np.log10(np.sqrt(np.array([np.mean(s[i:i + 480] ** 2) for i in range(0, max(1, len(s) - 480), 240)])) + 1e-5)
    on = e > e.max() - 32
    v = np.where(on)[0]
    on, e = on[v[0]:v[-1] + 1], e[v[0]:v[-1] + 1]
    gaps, run = [], 0
    for x in on:
        if x:
            if run >= 6:
                gaps.append(run * 10)
            run = 0
        else:
            run += 1
    syllables = sum(max(1, len(re.findall(r"[aeiouy]+", w.lower()))) for w in re.findall(r"[A-Za-z’']+", text))
    smooth = np.convolve(e, np.ones(12) / 12, "same")
    return len(gaps), sum(gaps), syllables / (len(on) * 0.01), float(np.std(smooth[on]))


def roughness(s: np.ndarray) -> float:
    """The share of a voice's loud moments where one period of its sound isn't like the next (a rasp in
    the throat, or a robot's buzz)."""
    s = s / _level(s) * 0.1
    spec, f = np.fft.rfft(s), np.fft.rfftfreq(len(s), 1 / RATE)
    spec[(f < 60) | (f > 1000)] = 0
    s = np.fft.irfft(spec, len(s))
    n, lags = 900, np.arange(70, 330, 2)
    rough = voiced = 0
    for i in range(0, len(s) - 1300, 240):
        x = s[i:i + 1240]
        if np.mean(x ** 2) < 0.002:
            continue
        a, b = x[:n], np.lib.stride_tricks.sliding_window_view(x, n)[lags]
        voiced += 1
        rough += np.max(b @ a / np.sqrt((a @ a) * (b * b).sum(1) + 1e-12)) < 0.75
    return rough / max(1, voiced)


GOOD_ENOUGH = 5.0  # a take this good is kept at once
TAKES, MORE_TAKES = 4, 8  # otherwise the best of this many; of more, when the best is still poor
POOR = 9.0
SAME_VOICE = 0.006  # takes this near the closest one count as equally close
CLOSE = 0.955  # a short line keeps trying, up to SHORT_MOST takes, until one is this close
SHORT_MOST = 16
SHORT_WORDS, SHORT_TAKES = 4, 8  # a line this short always gets this many takes: they're quick, and the
# voice has too little to go on, so now and then one comes out as somebody else ("What? Oh….")


def _spoken(s: np.ndarray, seconds: float = 4.0) -> np.ndarray:
    """Only the speech of a clip, repeated to this length: silence and shortness blur a fingerprint."""
    frames = s[: len(s) // 240 * 240].reshape(-1, 240)
    loud = np.sqrt((frames**2).mean(1))
    speech = frames[loud > 0.06 * loud.max()].ravel()
    n = int(seconds * RATE)
    return np.tile(speech, n // len(speech) + 1)[:n] if len(speech) else s


def speak(engine, text: str, key: str, style: str) -> np.ndarray:
    """The best take of a line in this mood."""
    import mlx.core as mx

    from . import designed as d

    base = _base(f"{engine.name}:{key}", style)
    info = json.loads(base.with_suffix(".json").read_text())
    calm, one = d._read_wav(d._design(engine, key)), d._read_wav(base.with_suffix(".one.wav"))
    model = d._model(engine, engine.read_role)
    fingerprint = model.extract_speaker_embedding
    a, b = (fingerprint(mx.array(c)) for c in (calm, one))
    na, nb, w = mx.linalg.norm(a), mx.linalg.norm(b), info["usual"]
    mixed = a / na * w + b / nb * (1 - w)
    mixed = mixed / mx.linalg.norm(mixed) * (na * w + nb * (1 - w))
    mx.eval(mixed)

    def take() -> np.ndarray:
        model.extract_speaker_embedding = lambda audio, sr=RATE: mixed
        try:
            return d._generate(engine.read(model, text, base.with_suffix(".wav"), info["text"]))
        finally:
            model.extract_speaker_embedding = fingerprint

    words = len(text.split())
    # Pauses to expect: one for each mark inside the line, and a breath now and then.
    pauses = len(re.findall(r"[,;:.!?…—](?=\s+\S)", text)) + words // 8
    short = words <= SHORT_WORDS
    calm_speech, one_speech = _spoken(calm), _spoken(one)
    low, high = sorted((0.0, _semitones(one, calm)))  # a line may be anywhere from calm to the whole emotion
    takes: list[tuple[float, np.ndarray]] = []
    heard: list[set] = []
    alike: list[float] = []  # of a short line's takes: how much each sounds like the speaker

    def cost(s: np.ndarray) -> float:
        peak = np.abs(s).max()
        if peak < 0.01 or len(s) < RATE // 5:
            return 99.0
        gaps, ms, pace, swing = rhythm(s, text)
        # A clean start is silent for its first moment; a take that begins mid-sound isn't.
        start = 20 * np.log10(np.sqrt(np.mean(s[:240] ** 2)) / peak + 1e-5)
        noise, wrong = d._listen(engine, s, text)
        heard.append(set(wrong))
        c = (1 - d._likeness(engine, s, one)) * 60 + (1 - d._likeness(engine, s, calm)) * 50
        if short:  # of a word or two every take scores lower, so they're only compared with each other
            speech = _spoken(s)
            alike[-1] = (d._likeness(engine, speech, one_speech) + d._likeness(engine, speech, calm_speech)) / 2
        c += max(0, gaps - pauses) + max(0, ms - 200 * pauses) / 120 + max(0, swing - info["swing"]) * 0.4
        c += max(0, start + (38 if style == "quiet" else 45)) * 0.8 + 4 * (pace < 0.5 * info["pace"]) + 4 * (pace > 1.9 * info["pace"] and words > 2)
        c += 8 * (noise > 0) + 3 * (d._ending(s) > d.CUT_DB)
        up = _semitones(s, calm)  # 0 for a true whisper, which has no pitch
        off = max(0, up - high - 1.5, low - 1.5 - up)
        c += off
        if short:  # too high or too low is another voice as well
            alike[-1] -= 0.003 * off
        if style != "quiet":
            c += roughness(s) * 22
        return c

    def judged() -> list[tuple[float, int]]:
        # A word every take gets "wrong" is one the listener mishears ("Thufir"), not the voice.
        always = set.intersection(*heard) if len(heard) > 1 else set()
        scores = [c + 8 * bool(h - always) for (c, _), h in zip(takes, heard)]
        if short:  # the voice comes first: only the takes closest to it, of those with the right words, can win
            right = [a for a, h in zip(alike, heard) if not h - always] or alike
            scores = [c + 50 * (a < max(right) - SAME_VOICE) for c, a in zip(scores, alike)]
        return sorted((c, i) for i, c in enumerate(scores))

    for n in range(1, (SHORT_MOST if short else MORE_TAKES) + 1):
        try:
            s = take()
        except d.NoAudio:
            continue
        before = len(heard)
        alike.append(0.0)
        c = cost(s)
        if len(heard) == before:
            heard.append(set())
        takes.append((c, s))
        best = judged()[0][0]
        close = max((a for a, h in zip(alike, heard) if not h), default=0) >= CLOSE
        if n >= SHORT_TAKES and close if short else best <= GOOD_ENOUGH or (n >= TAKES and best <= POOR):
            break
    if not takes:
        raise d.NoAudio("The voice made no sound for this line")
    best, i = judged()[0]
    log.info("%s line: take %d of %d, cost %.1f", style, i + 1, len(takes), best)
    return takes[i][1]
