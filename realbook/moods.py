"""How each line of a book is said: its mood, and how strongly, from what is happening around it.

Three things are put together. What the narration says outright ("he whispered", "Paul barked") counts
most (heuristic.line_styles). For the rest, the local AI reads the scene, if it's installed: “My son is
dead,” Paul said, needs somebody who understands it. A stronger AI does it better, for the whole book:
moods in an AI review (review.py) replace both. Then moods are smoothed over the scene, as people don't
go from a shout to small talk in one line: each builds up and fades, through a milder version of itself.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading

from . import heuristic, store

log = logging.getLogger(__name__)
VERSION = 2  # bump when the question changes, so chapters are read again

PROMPT = """You are directing the actors of an audiobook. In the scene below each spoken line is marked with an id like [Q12] and its speaker. Decide how each line should be performed, from what is happening in the scene around it: the events, what the speaker is feeling, and what was said just before. The words "said" and "asked" tell you nothing; the situation does.

Moods:
calm - ordinary conversation, thinking aloud, explaining, polite talk
tense - urgent, under pressure, arguing, in danger or in action, giving orders in a crisis
shout - shouting or screaming
afraid - frightened, panicking
sad - grief, tears, despair, hurt
cold - threatening, contemptuous, icy anger
whisper - whispering or speaking so as not to be overheard

Strength: 1 = a trace of it in the voice, 2 = clearly, 3 = overwhelming. calm is always 0.
Judge only the person SPEAKING, never the listener or the reader: when a cruel man gloats over a frightened prisoner, his lines are cold, not afraid; the prisoner's are afraid. Someone in power who is enjoying himself is calm or cold.
Most lines in a novel are calm. A mood rises and fades gradually: it doesn't jump from shouting to calm in the next line unless something changes.

SCENE:
{scene}

Reply with JSON only, mapping every marked id to [mood, strength], like {{"Q12": ["tense", 2], "Q13": ["calm", 0]}}."""
STYLE_OF = {"tense": "tense", "shout": "loud", "afraid": "afraid", "sad": "upset", "cold": "menace", "whisper": "quiet"}
WINDOW_QUOTES = 20  # lines asked about at once
CONTEXT_PARAS = 6

MILD = "mild"  # "upset-mild": a trace of it in the voice
FULL, SOME = 2.0, 0.8  # how strong a mood is for a line to be read in it fully, or mildly
# A mood halves over this many words of the scene. In a fight or a chase, others' shouts count too.
FADE_WORDS = {"loud": 60, "tense": 60, "afraid": 60, "upset": 90, "menace": 60, "quiet": 40}
BUILD_WORDS = 40  # and builds up over this many before its first strong line
SCENE_WORDS = 120
EASE_WORDS = 25  # after a strong line, a review's calm line this near is eased into
WHISPERED = re.compile(r"\bwhisper|\bhiss|\blowered (?:his|her|their|my) voice|\bin a (?:low|hushed) voice", re.IGNORECASE)


def _path(book_id: str):
    return store.book_dir(book_id) / "moods.json"


_lock = threading.Lock()
_read: dict[str, tuple[float, dict]] = {}


def _all(book_id: str) -> dict:
    path = _path(book_id)
    try:
        at = path.stat().st_mtime_ns
    except OSError:
        return {}
    if _read.get(book_id, (0,))[0] != at:
        try:
            _read[book_id] = (at, json.loads(path.read_text()))
        except (OSError, ValueError):
            return {}
    return _read[book_id][1]


def _sign(segments: list[dict]) -> str:
    """Changes when the chapter's words or who says them do."""
    parts = [(s["text"], s.get("speaker")) for s in segments]
    return hashlib.sha1(json.dumps([VERSION, parts], ensure_ascii=False).encode()).hexdigest()[:16]


def _words(segments: list[dict]) -> str:
    """Changes when the chapter's words do. A review's moods outlive changes to who speaks: its own
    later parts merge characters."""
    return hashlib.sha1(json.dumps([(s["q"], s["text"]) for s in segments if s["kind"] == "dialogue"], ensure_ascii=False).encode()).hexdigest()[:16]


def _save(book_id: str, chapters: dict[int, dict]) -> None:
    with _lock:
        saved = {**_all(book_id), **{str(c): v for c, v in chapters.items()}}
        path = _path(book_id)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(saved))
        tmp.replace(path)


def same_scene(book: dict, chapter: int, before: list[dict]) -> None:
    """The chapter's lines were only split differently (from `before`): what was read of it still holds."""
    now = book["chapters"][chapter]["segments"]
    saved = _all(book["id"]).get(str(chapter))
    if saved and (sign := {_words(before): _words(now)} if saved.get("by") == "review" else {_sign(before): _sign(now)}).get(saved["sign"]):
        _save(book["id"], {chapter: {**saved, "sign": sign[saved["sign"]]}})


def keep_review(book: dict, chapters: dict[int, dict[int, list]]) -> None:
    """Keeps a stronger AI's moods for these chapters: {chapter: {quote: [mood, strength]}}, calm lines left out."""
    _save(book["id"], {c: {"by": "review", "sign": _words(book["chapters"][c]["segments"]), "lines": lines}
                       for c, lines in chapters.items()})


def _reviewed(book: dict, chapter: int) -> bool:
    saved = _all(book["id"]).get(str(chapter), {})
    return saved.get("by") == "review" and saved["sign"] == _words(book["chapters"][chapter]["segments"])


def _reading(book: dict, chapter: int) -> dict[int, list] | None:
    """What the AI made of the chapter's lines: {quote: [mood, strength]}; None if it hasn't read it."""
    saved = _all(book["id"]).get(str(chapter))
    if not saved or not (_reviewed(book, chapter) or saved["sign"] == _sign(book["chapters"][chapter]["segments"])):
        return None
    return {int(q): v for q, v in saved["lines"].items()}


def needs_reading(book: dict, chapter: int) -> bool:
    from . import local_analyzer

    return (local_analyzer.installed() and any(s["kind"] == "dialogue" for s in book["chapters"][chapter]["segments"])
            and _reading(book, chapter) is None)


def read(book: dict, chapter: int, run) -> None:
    """Has the local AI read a chapter. `run(fn, *args)` calls it on the voices' thread."""
    from . import local_analyzer as ai

    ch = book["chapters"][chapter]
    _, names = ai.cast_list(book)
    who = {s["q"]: names.get(s.get("speaker"), "someone") for s in ch["segments"] if s["kind"] == "dialogue"}
    paras, got = ai.paragraphs(ch), {}

    def text(p: dict, marked: bool) -> str:
        return " ".join(part[1].strip() if part[0] == "n" else f"{f'[Q{part[1]}, {who[part[1]]}] ' if marked else ''}“{part[2]}”"
                        for part in p["parts"])

    i = 0
    while i < len(paras):
        j, ids = i, []
        while j < len(paras) and len(ids) < WINDOW_QUOTES:
            ids += [part[1] for part in paras[j]["parts"] if part[0] == "q"]
            j += 1
        if ids:
            scene = "\n".join([text(p, False) for p in paras[max(0, i - CONTEXT_PARAS):i]] + [text(p, True) for p in paras[i:j]])
            reply = run(ai.ask, ai.model_dir(), PROMPT.format(scene=scene), 18 * len(ids) + 60)
            for q, mood, n in re.findall(r'Q(\d+)"?\s*:\s*\[\s*"([a-z]+)"\s*,\s*(\d)', reply):
                if int(q) in who and (mood in STYLE_OF or mood == "calm"):
                    got[int(q)] = [mood, min(3, int(n)) if mood != "calm" else 0]
        i = j
    if not _reviewed(book, chapter):  # a review imported meanwhile knows better
        _save(book["id"], {chapter: {"sign": _sign(ch["segments"]), "lines": got}})


_styles: dict[tuple, dict[int, str]] = {}


def styles(book: dict, segments: list[dict]) -> dict[int, str]:
    """How each of a chapter's lines is said: {quote: "loud", "tense-mild", …}. Calm lines are left out."""
    from . import emotions

    if not emotions.active():
        return heuristic.line_styles(segments)
    chapter = next((i for i, ch in enumerate(book["chapters"]) if ch["segments"] is segments), None)
    reading = _reading(book, chapter) if chapter is not None else None
    reviewed = chapter is not None and _reviewed(book, chapter)
    key = (book["id"], chapter, _sign(segments), json.dumps(reading), reviewed)
    if key not in _styles:
        if len(_styles) > 200:
            _styles.clear()
        _styles[key] = directed(segments, reading) if reviewed else smooth(segments, heuristic.line_styles(segments), reading or {})
    return _styles[key]


def directed(segments: list[dict], reading: dict[int, list]) -> dict[int, str]:
    """The moods of a review as they are: it was asked to build them up and fade them itself. Only a line
    it left calm right after the same speaker's strong one is eased, so a missed line isn't a jolt."""
    out: dict[int, str] = {}
    before: dict[str, tuple[int, str]] = {}  # speaker -> (where their last strong line ended, its style)
    at = 0
    for seg in segments:
        n = len(seg["text"].split())
        if seg["kind"] == "dialogue":
            q, who = seg["q"], seg.get("speaker")
            mood, strength = reading.get(q, ("calm", 0))
            style = STYLE_OF.get(mood, "")
            if style:
                full = strength >= FULL or style == "quiet"
                out[q] = style if full else f"{'tense' if style == 'loud' else style}-{MILD}"
            elif q not in out and who in before and at - before[who][0] <= EASE_WORDS:
                out[q] = f"{'tense' if before[who][1] == 'loud' else before[who][1]}-{MILD}"
            before.pop(who, None)
            if style and style != "quiet" and strength >= FULL:
                before[who] = (at + n, style)
        at += n
    return out


def smooth(segments: list[dict], said: dict[int, str], reading: dict[int, list]) -> dict[int, str]:
    """Puts what the narration says and what the AI read together, and lets moods build and fade."""
    quotes: dict[int, dict] = {}
    at = 0
    for i, seg in enumerate(segments):
        n = len(seg["text"].split())
        if seg["kind"] == "dialogue":
            q = quotes.setdefault(seg["q"], {"start": at, "who": seg.get("speaker"), "para": seg["para"], "calmed": False, "whispered": False})
            q["end"], q["last"] = at + n, seg["para"]
            near = [segments[k]["text"] for k in (i - 1, i + 1) if 0 <= k < len(segments)
                    and segments[k]["kind"] != "dialogue" and segments[k]["para"] == seg["para"]]
            q["calmed"] |= any(heuristic.CALMED.search(t) or heuristic.CALM_TAG.search(heuristic._tag_start(t)) for t in near)
            q["whispered"] |= any(WHISPERED.search(t) for t in near)
        at += n
    order = list(quotes)
    level: dict[int, tuple[str, float]] = {}  # quote -> (mood, how strong, 0-3) from the text itself
    for q in order:
        mood, n = reading.get(q, ("calm", 0))
        style = STYLE_OF.get(mood, "")
        if q in said:
            level[q] = (said[q], 3.0)
        elif style == "loud":  # it isn't said to be shouted, so it's held back
            level[q] = ("tense", 3.0)
        elif style and (style == "menace" or not (quotes[q]["calmed"] and n < 3)):  # a cruel man threatens with a smile
            level[q] = (style, float(n))
        else:
            level[q] = ("", 0.0)
    gap = lambda a, b: max(0, quotes[b]["start"] - quotes[a]["end"])  # b after a, in words
    after = lambda s: "tense" if s == "loud" else s  # what a shout fades into
    # The AI can give a speaker the listener's fear: somebody cold in the rest of the scene isn't afraid in it.
    for i, q in enumerate(order):
        if q not in said and level[q][0] == "afraid":
            theirs = [level[p] for p in order[max(0, i - 8):i + 9] if quotes[p]["who"] == quotes[q]["who"]]
            total = lambda *moods: sum(s for m, s in theirs if m in moods)
            if total("menace") > total("afraid", "upset"):
                level[q] = ("menace", level[q][1])
    # One person doesn't go from fear to tears between two sentences: of two moods the AI gave their
    # neighbouring lines, the stronger counts for both (grief over fear, when they're as strong).
    rank = {"upset": 2, "afraid": 1}
    for _ in range(2):
        for i, q in enumerate(order):
            for p in order[i + 1:i + 3]:
                if quotes[p]["who"] == quotes[q]["who"]:
                    (m, s), (n, t) = level[q], level[p]
                    if m and n and after(m) != after(n) and gap(q, p) <= 40 and "quiet" not in (m, n):
                        first = (q in said, s, rank.get(m, 0)) >= (p in said, t, rank.get(n, 0))
                        if first and p not in said:
                            level[p] = (after(m), t)
                        elif not first and q not in said:
                            level[q] = (after(n), s)
                    break
    out = dict(level)
    for i, q in enumerate(order):
        if q in said:
            continue
        mood, strength = level[q]
        who = quotes[q]["who"]
        best = (strength, mood)
        # Their own mood, fading since their last lines…
        for p in reversed(order[max(0, i - 12):i]):
            if quotes[p]["who"] != who:
                continue
            m, s = out[p]
            if m == "quiet" and p in said and not quotes[p]["whispered"]:
                s = 1.0  # a mutter is one remark; a whisper goes on
            if m == "quiet" and any(level[o][0] not in ("", "quiet") and level[o][1] >= FULL for o in order[order.index(p) + 1:i]):
                m = ""  # someone has spoken up since: the whispering is over
            if m:
                if quotes[p]["last"] == quotes[q]["para"] and not quotes[q]["calmed"]:
                    left = s  # in one breath: it doesn't change within a paragraph
                else:
                    left = s * 0.5 ** ((gap(p, q) + 15) / FADE_WORDS[m]) * (0.3 if quotes[q]["calmed"] else 1)
                best = max(best, (left, after(m)))
            break
        # …or building up to their next strong line…
        for p in order[i + 1:i + 4]:
            if quotes[p]["who"] == who:
                m, s = level[p]
                if m and m != "quiet" and s >= FULL:
                    best = max(best, (s * 0.5 ** ((gap(q, p) + 15) / BUILD_WORDS), after(m)))
                break
        # …or the scene's: shouts and fear around them make anyone tense.
        heat = 0.0
        if not quotes[q]["calmed"]:
            heat = sum(0.5 ** (max(gap(p, q), gap(q, p)) / 50) * level[p][1] / 3 for p in order[max(0, i - 8):i + 9]
                       if p != q and level[p][0] in ("loud", "afraid", "tense") and level[p][1] >= 3
                       and max(gap(p, q), gap(q, p)) <= SCENE_WORDS)
            best = max(best, (min(2.4, heat * 1.1), "tense"))
        # What the line itself is about wins when it's clear, whatever faded into it.
        if mood in ("menace", "afraid", "upset") and strength < 3 and heat * 1.1 >= FULL:
            mood = "tense"  # a passing remark in the thick of it
        out[q] = (mood, strength) if mood and strength >= FULL else (best[1], best[0])
    found = {}
    for q in order:
        mood, strength = out[q]
        if mood and strength >= FULL:
            found[q] = mood
        elif mood and strength >= SOME:
            found[q] = mood if mood == "quiet" else f"{after(mood)}-{MILD}"
    return found
