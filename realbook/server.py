"""RealBook web server: a JSON API plus the single-page reader in static/."""

from __future__ import annotations

import os
import re
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import ahead, claude_analyzer, emotions, emotions_setup, importer, export, heuristic, lines, review, kokoro_tts, local_analyzer, model_finder, designed, remote, store, system, tts, voices

HERE = Path(__file__).resolve().parent
app = FastAPI(title="RealBook")
jobs: dict[str, dict] = {}

NOT_PAIRED = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>RealBook</title><body style="font:16px -apple-system,sans-serif;padding:40px 24px;text-align:center;color:#444">
<h2>RealBook</h2><p>To listen on this device, open RealBook on your Mac, go to Settings → Listen on Other Devices,
and scan the QR code with this device's camera.</p></body>"""


@app.middleware("http")
async def guard_remote(request: Request, call_next):
    """Requests from other devices need the pairing key, and can't change things on the Mac."""
    if remote.is_local(request.client.host if request.client else None) or request.url.path == "/api/hello":
        return await call_next(request)
    if remote.authorised(request.headers.get(remote.HEADER)):  # the iPhone app
        if remote.blocked(request.method, request.url.path):
            return JSONResponse({"detail": "Only possible on the Mac itself"}, status_code=403)
        if "/audio/" in request.url.path:
            remote.keep_awake()
        return await call_next(request)
    key = request.query_params.get("key")
    if key and remote.authorised(key):
        # Remember the key and drop it from the address bar.
        resp = RedirectResponse(request.url.remove_query_params("key"), status_code=303)
        resp.set_cookie(remote.COOKIE, key, max_age=365 * 86400, httponly=True, samesite="lax")
        return resp
    if not remote.authorised(request.cookies.get(remote.COOKIE)):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"detail": "This device isn't paired with RealBook"}, status_code=403)
        return HTMLResponse(NOT_PAIRED, status_code=403)
    if remote.blocked(request.method, request.url.path):
        return JSONResponse({"detail": "Only possible on the Mac itself"}, status_code=403)
    if "/audio/" in request.url.path:
        remote.keep_awake()
    return await call_next(request)


def _book(book_id: str) -> dict:
    try:
        b = store.load(book_id)
    except KeyError:
        raise HTTPException(404, "Book not found")
    if voices.follow(b):  # a voice from the author's other book changed there
        with store.lock(book_id):
            voices.cast_book(b)
            store.save(b)
    return b


def _chapter(book: dict, n: int) -> dict:
    if not 0 <= n < len(book["chapters"]):
        raise HTTPException(404, "Chapter not found")
    return book["chapters"][n]


# ------------------------------------------------------------------ library


@app.get("/api/config")
def config(request: Request = None):
    source = claude_analyzer.key_source()
    values = store.settings()
    return {
        "claude": source is not None,
        "key_source": source,
        "voice_engine": values.get("voice_engine", "kokoro"),
        "apple_for_accents": values.get("apple_for_accents", True),
        "kokoro": kokoro_tts.install_status(),
        **{name: designed.install_status(engine) for name, engine in designed.ENGINES.items()},
        "emotions": emotions.status(),
        "local_ai": local_analyzer.status(),
        "appearance": values.get("appearance", {}),
        "hide_voice_banner": values.get("hide_voice_banner", False),
        # On another device, the UI hides what only works on the Mac.
        "remote": bool(request and request.client and not remote.is_local(request.client.host)),
        "platform": "mac" if system.MAC else "windows" if system.WINDOWS else "linux",
        "system_voices": bool(voices.installed_voices()),
        "export": system.CAN_EXPORT,
    }


class SettingsUpdate(BaseModel):
    anthropic_api_key: str | None = None
    voice_engine: str | None = None  # "kokoro" | "apple" | "qwen"
    apple_for_accents: bool | None = None
    appearance: dict | None = None  # reader theme, font, size: kept here because the app's port changes each launch
    hide_voice_banner: bool | None = None
    emotions: bool | None = None  # with the emotions add-on: characters shout, plead and whisper


@app.put("/api/settings")
def update_settings(s: SettingsUpdate):
    values = store.settings()
    if s.anthropic_api_key is not None:
        key = s.anthropic_api_key.strip()
        if key and not key.startswith("sk-ant-"):
            raise HTTPException(400, "That doesn't look like an Anthropic API key (they start with sk-ant-)")
        if key:
            values["anthropic_api_key"] = key
        else:
            values.pop("anthropic_api_key", None)
    if s.appearance is not None:
        values["appearance"] = {**values.get("appearance", {}), **s.appearance}
    if s.hide_voice_banner is not None:
        values["hide_voice_banner"] = s.hide_voice_banner
    voice_change = False
    if s.voice_engine in designed.ENGINES and not designed.installed(designed.ENGINES[s.voice_engine]):
        raise HTTPException(400, "Download these voices first")
    if s.voice_engine in ("kokoro", "apple", *designed.ENGINES) and s.voice_engine != values.get("voice_engine", "kokoro"):
        values["voice_engine"] = s.voice_engine
        voice_change = True
    if s.apple_for_accents is not None and s.apple_for_accents != values.get("apple_for_accents", True):
        values["apple_for_accents"] = s.apple_for_accents
        voice_change = True
    store.save_settings(values)
    if s.emotions is not None:
        emotions.set_enabled(s.emotions)
    if voice_change:
        store.recast_all()
        if voices.designed_engine():
            designed.warm_up(voices.designed_engine())
    return config()


@app.post("/api/kokoro/install")
def install_kokoro():
    """Download the natural-voice model, then re-cast every book with it."""
    return kokoro_tts.install_async(on_done=store.recast_all)


class Agreement(BaseModel):
    agree: bool = False


@app.post("/api/emotions/install")
def install_emotions(a: Agreement):
    """Download the emotions add-on. Its makers' licences have to be accepted first."""
    if not a.agree:
        raise HTTPException(400, "IndexTTS2's licence has to be accepted first")
    if not emotions_setup.supported():
        raise HTTPException(400, "Emotions need a Mac with Apple silicon and 16 GB of memory")
    return emotions_setup.install_async(on_done=lambda: emotions.set_enabled(True))


@app.post("/api/emotions/stop")
def stop_emotions():
    return emotions_setup.stop()


@app.post("/api/{engine}/install")
def install_designed(engine: str):
    """Download a designed-voice engine's models, then switch to it and re-cast every book."""
    if engine not in designed.ENGINES:
        raise HTTPException(404, "Unknown voice engine")
    e = designed.ENGINES[engine]

    def use_them():
        store.save_settings({**store.settings(), "voice_engine": engine})
        store.recast_all()
        designed.warm_up(e)

    return designed.install_async(e, on_done=use_them)


@app.get("/api/remote")
def remote_status():
    return remote.status()


class RemoteToggle(BaseModel):
    enabled: bool


@app.post("/api/remote")
def set_remote(t: RemoteToggle):
    """Turn listening on other devices (phone, tablet, PC on the same Wi-Fi) on or off."""
    return remote.set_enabled(t.enabled)


@app.post("/api/remote/reset")
def reset_remote():
    return remote.reset_token()


@app.get("/api/models/search")
def search_models(q: str = "", sort: str = "trending", english: bool = True):
    """Text-to-speech models on Hugging Face, to spot a better voice engine when one comes out."""
    try:
        return model_finder.search(q.strip()[:100], sort, english)
    except RuntimeError as e:
        raise HTTPException(502, str(e))


class Link(BaseModel):
    url: str


@app.post("/api/open-link")
def open_link(link: Link):
    """Open a model page in the default browser (only Hugging Face pages)."""
    if not link.url.startswith("https://huggingface.co/"):
        raise HTTPException(400, "Only Hugging Face links can be opened")
    system.open_url(link.url)
    return {"ok": True}


@app.post("/api/open-voice-settings")
def open_voice_settings():
    """Open where the system offers more voices: VoiceOver Utility on a Mac, Speech settings on Windows."""
    if not system.open_voice_settings():
        raise HTTPException(500, "Couldn't open the voice settings")
    return {"ok": True}


@app.get("/api/books")
def books():
    return store.list_books()


@app.post("/api/books")
async def upload(request: Request, filename: str):
    data = await request.body()
    if not data:
        raise HTTPException(400, "Empty file")
    try:
        book = store.create(filename, data)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return store.summary(book)


class LocalPath(BaseModel):
    path: str


@app.post("/api/books/from-path")
def add_from_path(p: LocalPath):
    """A book file or EPUB folder on this Mac, picked in the native app's Open panel."""
    try:
        return store.summary(store.create(*importer.read_book_path(Path(p.path))))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/books/{book_id}/source-path")
def update_from_path(book_id: str, p: LocalPath):
    _book(book_id)
    try:
        return store.update_source(book_id, *importer.read_book_path(Path(p.path)))
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/books/{book_id}/source")
async def update_source(book_id: str, request: Request, filename: str):
    """Re-read a book from its original file (adds a cover and chapter names, keeps your place)."""
    _book(book_id)
    data = await request.body()
    if not data:
        raise HTTPException(400, "Empty file")
    try:
        return store.update_source(book_id, filename, data)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/books/{book_id}")
def delete_book(book_id: str):
    _book(book_id)
    store.delete(book_id)
    return {"ok": True}


@app.get("/api/books/{book_id}")
def get_book(book_id: str):
    b = _book(book_id)
    if voices.designed_engine():
        talkers = sorted(b["characters"], key=lambda c: -c.get("lines", 0))[:12]
        designed.design_ahead([b["narrator"]["voice"]] + [c["voice"] for c in talkers]
                              + [st["voice"] for c in talkers for st in c.get("later", []) if st.get("voice")])
    return {
        **store.summary(b),
        "narrator": b["narrator"],
        "cast": b["characters"],
        "toc": [{"title": c["title"], "section": c.get("section", ""), "segments": len(c["segments"])} for c in b["chapters"]],
        "ai_done": b.get("ai_done", {}),
        "pronunciations": b.get("pronunciations", {}),
        "job": jobs.get(book_id),
    }


def _styles_needed(b: dict, ch: dict) -> set[tuple[str, str]]:
    styles = heuristic.line_styles(ch["segments"])
    voice_of = {c["id"]: c["voice"] for c in b["characters"]}
    return {(voice_of[s["speaker"]], styles[s["q"]]) for s in ch["segments"]
            if s["kind"] == "dialogue" and s.get("speaker") in voice_of and s["q"] in styles}


@app.get("/api/books/{book_id}/chapters/{n}")
def get_chapter(book_id: str, n: int):
    b = _book(book_id)
    ch = _chapter(b, n)
    if voices.designed_engine():
        # Shouted or upset lines are read from a second sample made that way: make those before they're
        # reached. The emotions add-on takes a minute or two over each, so the next chapter's too.
        if emotions.active():
            emotions.get_ready_later(b, [i for i in (n, n + 1) if i < len(b["chapters"])])
        else:
            designed.design_styles_ahead(sorted(_styles_needed(b, ch)))
    return ch


class Position(BaseModel):
    chapter: int
    segment: int
    # When the reader was there (Unix time). The iPhone app sends when it listened, which may be
    # before it could reach the Mac; an older position than the saved one is ignored.
    updated: float | None = None


@app.put("/api/books/{book_id}/position")
def set_position(book_id: str, pos: Position):
    b = _book(book_id)
    with store.lock(book_id):
        when = pos.updated or time.time()
        if when < b.get("position", {}).get("updated", 0):
            return {"ok": False, "position": b["position"]}
        b["position"] = {**pos.model_dump(), "updated": when}
        b["opened"] = max(b.get("opened", 0), when)
        if b.get("read") and pos.chapter < b["read"]["chapter"]:
            store.mark_read(b, False)  # listening to it again, from an earlier chapter
        store.save(b)
    return {"ok": True, "position": b["position"]}


class Read(BaseModel):
    read: bool


@app.put("/api/books/{book_id}/read")
def set_read(book_id: str, r: Read):
    """Mark a book as read, or not, wherever the reader is in it."""
    b = _book(book_id)
    with store.lock(book_id):
        store.mark_read(b, r.read)
        store.save(b)
    return store.summary(b)


@app.get("/api/books/{book_id}/cover")
def cover(book_id: str):
    b = _book(book_id)
    if not b.get("cover"):
        raise HTTPException(404, "No cover")
    return FileResponse(store.book_dir(book_id) / b["cover"], headers={"Cache-Control": "max-age=86400"})


# -------------------------------------------------------------- the cast


class VoiceSettings(BaseModel):
    voice: str
    rate: int
    pitch_shift: int = 0


@app.put("/api/books/{book_id}/narrator")
def set_narrator(book_id: str, v: VoiceSettings):
    b = _book(book_id)
    with store.lock(book_id):
        was = b["narrator"]
        b["narrator"] = {**v.model_dump(), "locked": True}
        if v.voice == was.get("voice"):  # kept as it is: still the voice from the author's other book
            b["narrator"].update({k: was[k] for k in ("voice_same", "voice_from", "designed_from") if k in was})
        elif was.get("voice_from"):
            b["own_voices"] = sorted(set(b.get("own_voices", [])) | {"narrator"})
        store.save(b)
    return b["narrator"]


def _later(b: dict, who: str) -> tuple[dict, dict] | None:
    """For "paul@40" (Paul's voice from chapter 40 on): the character and that later voice."""
    cid, _, start = who.partition("@")
    char = next((c for c in b["characters"] if c["id"] == cid), None)
    stage = next((st for st in (char or {}).get("later", []) if st["id"] == who), None)
    return (char, stage) if stage else None


class Later(BaseModel):
    from_chapter: int
    age: str
    years: int | None = None


@app.post("/api/books/{book_id}/characters/{char_id}/later")
def add_later_voice(book_id: str, char_id: str, later: Later):
    """From this chapter on, the character is older (after a time jump) and has a voice for that age."""
    b = _book(book_id)
    if not 0 < later.from_chapter < len(b["chapters"]) or later.age not in voices.AGES or not (later.years is None or 1 <= later.years <= 120):
        raise HTTPException(400, "Choose a chapter after the first, an age group and an age from 1 to 120")
    with store.lock(book_id):
        char = next((c for c in b["characters"] if c["id"] == char_id), None)
        if char is None:
            raise HTTPException(404, "Character not found")
        ch = b["chapters"][later.from_chapter]
        stage = {"id": f"{char_id}@{later.from_chapter}", "name": char["name"], "from": later.from_chapter, "age": later.age,
                 "chapter": " · ".join(x for x in (ch.get("section"), ch["title"]) if x)}
        if later.years:
            stage["years"] = later.years
        char["later"] = sorted([st for st in char.get("later", []) if st["from"] != later.from_chapter] + [stage], key=lambda st: st["from"])
        voices.cast_book(b)
        store.save(b)
        char = next(c for c in b["characters"] if c["id"] == char_id)
    if voices.designed_engine():
        designed.design_ahead([st["voice"] for st in char["later"] if st.get("voice")])
    return char


@app.delete("/api/books/{book_id}/characters/{char_id}/later/{from_chapter}")
def remove_later_voice(book_id: str, char_id: str, from_chapter: int):
    b = _book(book_id)
    with store.lock(book_id):
        char = next((c for c in b["characters"] if c["id"] == char_id), None)
        if char is None:
            raise HTTPException(404, "Character not found")
        char["later"] = [st for st in char.get("later", []) if st["from"] != from_chapter]
        if not char["later"]:
            del char["later"]
        store.save(b)
    return char


@app.put("/api/books/{book_id}/characters/{char_id}")
def set_character_voice(book_id: str, char_id: str, v: VoiceSettings):
    b = _book(book_id)
    with store.lock(book_id):
        if found := _later(b, char_id):  # a later voice
            found[1].update(v.model_dump(), locked=True)
            store.save(b)
            return found[1]
        for c in b["characters"]:
            if c["id"] == char_id:
                if v.voice != c.get("voice"):
                    voices.own_voice(b, char_id)
                c.update(v.model_dump(), locked=True)
                store.save(b)
                return c
    raise HTTPException(404, "Character not found")


@app.post("/api/books/{book_id}/recast")
def recast(book_id: str):
    """Re-pick voices for every character the user has not set by hand."""
    b = _book(book_id)
    with store.lock(book_id):
        b["carry"] = 1  # a book from before this gets the voices of the author's other books too
        voices.cast_book(b)
        store.save(b)
    return {"narrator": b["narrator"], "cast": b["characters"]}


@app.post("/api/books/{book_id}/own-voice/{who}")
def own_voice(book_id: str, who: str):
    """The narrator or a character gets a voice of their own in this book, not the one they have in
    the author's other book."""
    b = _book(book_id)
    with store.lock(book_id):
        if who != "narrator" and not any(c["id"] == who for c in b["characters"]):
            raise HTTPException(404, "Character not found")
        voices.own_voice(b, who)
        voices.cast_book(b)
        store.save(b)
    return b["narrator"] if who == "narrator" else next(c for c in b["characters"] if c["id"] == who)


class Design(BaseModel):
    description: str | None = None  # None keeps it; "" goes back to the one written from the book
    new_take: bool = False  # design the same description again, for a different-sounding voice


@app.put("/api/books/{book_id}/design/{who}")
def design_voice(book_id: str, who: str, d: Design):
    """Give the narrator or a character a designed voice: from a new description, or a new take."""
    if not voices.designed_engine():
        raise HTTPException(400, "Turn on designed voices in Settings first")
    b = _book(book_id)

    def find():
        if found := _later(b, who):
            return found[1]
        return b["narrator"] if who == "narrator" else next((c for c in b["characters"] if c["id"] == who), None)

    with store.lock(book_id):
        person = find()
        if person is None:
            raise HTTPException(404, "Character not found")
        same = person.get("voice_same")
        if same and d.description is not None and d.description.strip() == same["description"] and not d.new_take:
            d.description = None  # the description it has from the other book, unchanged: the same voice
        if same and (d.description is not None or d.new_take):
            voices.own_voice(b, who)  # a voice of their own in this book ("" goes back to this book's description)
            person = find()
        if d.description is not None:
            text = d.description.strip()[:600]
            own = {k: v for k, v in person.items() if k != "voice_description"}
            if found := _later(b, who):  # a later voice: who they are, at that age
                own = {k: v for k, v in voices.later_person(*found).items() if k != "voice_description"}
            automatic = designed.narrator_description(person) if who == "narrator" else designed.describe_character(own)
            if text and text != automatic:
                person["voice_description"] = text
            else:  # unchanged (or empty): keep following the book, so later improvements still apply
                person.pop("voice_description", None)
        if d.new_take:
            person["voice_take"] = person.get("voice_take", 0) + 1
        person.pop("locked", None)
        voices.cast_book(b)
        store.save(b)
        person = find()
    designed.design_ahead([person["voice"]])
    return person


class CharacterChange(BaseModel):
    name: str


class Pronunciations(BaseModel):
    words: dict[str, str]


@app.put("/api/books/{book_id}/pronunciations")
def set_pronunciations(book_id: str, req: Pronunciations):
    """How the voices should say this book's unusual names: {"Piter": "Peter"}."""
    b = _book(book_id)
    with store.lock(book_id):
        b["pronunciations"] = store.clean_pronunciations(req.words)
        store.save(b)
    return b["pronunciations"]


@app.patch("/api/books/{book_id}/characters/{char_id}")
def rename_character(book_id: str, char_id: str, change: CharacterChange):
    """Rename a character (e.g. "The old woman" to "Reverend Mother"); the old name stays an alias."""
    b = _book(book_id)
    name = " ".join(change.name.split())[:80]
    if not name:
        raise HTTPException(400, "A name is needed")
    with store.lock(book_id):
        for c in b["characters"]:
            if c["id"] == char_id:
                if c["name"] != name:
                    c["aliases"] = list(dict.fromkeys([*c.get("aliases", []), c["name"]]))
                    c["name"] = name
                store.save(b)
                return c
    raise HTTPException(404, "Character not found")


@app.delete("/api/books/{book_id}/characters/{char_id}")
def remove_character(book_id: str, char_id: str, into: str | None = None):
    """Remove a character. With `into`, their lines go to that character (merging a duplicate);
    otherwise the narrator reads them."""
    b = _book(book_id)
    with store.lock(book_id):
        gone = next((c for c in b["characters"] if c["id"] == char_id), None)
        if gone is None:
            raise HTTPException(404, "Character not found")
        target = next((c for c in b["characters"] if c["id"] == into), None) if into else None
        if into and (target is None or into == char_id):
            raise HTTPException(400, "Unknown character to merge into")
        moved = 0
        for ch in b["chapters"]:
            for seg in ch["segments"]:
                if seg.get("speaker") == char_id:
                    seg["speaker"] = into
                    moved += 1
        if target:
            target["aliases"] = list(dict.fromkeys([*target.get("aliases", []), gone["name"], *gone.get("aliases", [])]))
        b["characters"] = [c for c in b["characters"] if c["id"] != char_id]
        store.recount_lines(b)
        store.save(b)
    return {"moved": moved, "cast": b["characters"]}


class NewCharacter(BaseModel):
    name: str
    gender: str = "unknown"
    age: str = "adult"


@app.post("/api/books/{book_id}/characters")
def add_character(book_id: str, nc: NewCharacter):
    b = _book(book_id)
    with store.lock(book_id):
        base = heuristic._slug(nc.name)
        cid, i = base, 2
        while any(c["id"] == cid for c in b["characters"]):
            cid, i = f"{base}-{i}", i + 1
        char = {"id": cid, "name": nc.name, "aliases": [], "gender": nc.gender, "age": nc.age,
                "accent": "", "pitch": 0, "pace": 0, "summary": "added by hand", "evidence": [], "lines": 0}
        b["characters"].append(char)
        voices.cast_book(b)
        store.save(b)
    return next(c for c in b["characters"] if c["id"] == cid)


class Speaker(BaseModel):
    speaker: str | None


@app.put("/api/books/{book_id}/chapters/{n}/segments/{sid}/speaker")
def set_speaker(book_id: str, n: int, sid: int, sp: Speaker):
    """Reassign a quote (every segment of it) to another character, or to nobody."""
    b = _book(book_id)
    ch = _chapter(b, n)
    if not 0 <= sid < len(ch["segments"]) or ch["segments"][sid]["kind"] != "dialogue":
        raise HTTPException(400, "Not a line of dialogue")
    if sp.speaker and not any(c["id"] == sp.speaker for c in b["characters"]):
        raise HTTPException(400, "Unknown character")
    with store.lock(book_id):
        q = ch["segments"][sid]["q"]
        changed = []
        for seg in ch["segments"]:
            if seg["kind"] == "dialogue" and seg["q"] == q:
                seg["speaker"] = sp.speaker
                seg["by_hand"] = True  # the local AI's speaker pass leaves these alone
                changed.append(seg["id"])
        store.recount_lines(b)
        store.save(b)
    return {"changed": changed, "cast": b["characters"]}


@app.post("/api/books/{book_id}/chapters/{n}/segments/{sid}/again")
def read_again(book_id: str, n: int, sid: int):
    """Throw away how this line was read; it's read anew the next time it's asked for."""
    b = _book(book_id)
    ch = _chapter(b, n)
    if not 0 <= sid < len(ch["segments"]):
        raise HTTPException(404, "Segment not found")
    seg = ch["segments"][sid]
    if not tts.can_vary(store.voice_for(b, seg, n)["voice"]):
        raise HTTPException(400, "This voice reads a line the same way every time."
                            + (" Give the character a designed voice to hear it differently." if system.MAC else ""))
    with store.lock(book_id):
        old = lines.path(b, ch["segments"], seg)
        seg["take"] = seg.get("take", 0) + 1
        store.save(b)
    old.unlink(missing_ok=True)
    return {"take": seg["take"]}


# ---------------------------------------------------------------- analysis


class AnalyzeRequest(BaseModel):
    engine: str  # "claude" | "heuristic" | "local" (profiles only, from a small model on this Mac)


@app.post("/api/books/{book_id}/analyze")
def analyze(book_id: str, req: AnalyzeRequest):
    b = _book(book_id)
    if jobs.get(book_id, {}).get("state") == "running":
        raise HTTPException(409, "Already analysing this book")
    if req.engine == "claude" and not claude_analyzer.available():
        raise HTTPException(400, "Add an Anthropic API key in Settings to use Claude")
    if req.engine in ("local", "local-speakers") and not designed.supported():
        raise HTTPException(400, "The local AI needs a Mac with Apple silicon")

    if req.engine == "local-speakers":
        def run_speakers():
            job = jobs[book_id]
            try:
                if not local_analyzer.installed():
                    local_analyzer.install(lambda msg: job.update(message=msg))
                import copy

                if not any("other_names" in c for c in store.load(book_id)["characters"]):
                    # Characters' other names ("the Reverend Mother") help it tell who "she" is.
                    snapshot = copy.deepcopy(store.load(book_id))
                    results = local_analyzer.profile_book(snapshot, local_analyzer.model_dir(),
                                                          progress=lambda msg: job.update(message="First, " + msg[0].lower() + msg[1:]))
                    with store.lock(book_id):
                        book = store.load(book_id)
                        local_analyzer.apply(book, results)
                        store.save(book)
                n = local_analyzer.find_speakers(book_id, progress=lambda msg: job.update(message=msg))
                # With the corrected lines, the AI knows the characters better: describe them again.
                snapshot = copy.deepcopy(store.load(book_id))
                results = local_analyzer.profile_book(
                    snapshot, local_analyzer.model_dir(),
                    progress=lambda msg: job.update(message="Updating descriptions with the corrected lines: " + msg[0].lower() + msg[1:]))
                with store.lock(book_id):
                    book = store.load(book_id)
                    local_analyzer.apply(book, results)
                    store.save(book)
                with store.lock(book_id):
                    book = store.load(book_id)
                    book.setdefault("ai_done", {}).update(speakers=time.time(), describe=time.time())
                    store.save(book)
                job.update(state="done", message=f"Changed the speaker of {n} lines, and updated the descriptions")
            except Exception as e:  # surfaced to the UI
                job.update(state="error", message=str(e))

        jobs[book_id] = {"state": "running", "message": "Starting…", "engine": "local-speakers"}
        threading.Thread(target=run_speakers, daemon=True).start()
        return jobs[book_id]

    if req.engine == "local":
        def run_local():
            job = jobs[book_id]
            try:
                if not local_analyzer.installed():
                    local_analyzer.install(lambda msg: job.update(message=msg))
                import copy

                snapshot = copy.deepcopy(store.load(book_id))
                results = local_analyzer.profile_book(snapshot, local_analyzer.model_dir(),
                                                      progress=lambda msg: job.update(message=msg))
                with store.lock(book_id):
                    book = store.load(book_id)
                    n = local_analyzer.apply(book, results)
                    book.setdefault("ai_done", {})["describe"] = time.time()
                    store.save(book)
                job.update(state="done", message=f"Described {n} characters from what the book says about them")
            except Exception as e:  # surfaced to the UI
                job.update(state="error", message=str(e))

        jobs[book_id] = {"state": "running", "message": "Starting…", "engine": "local"}
        threading.Thread(target=run_local, daemon=True).start()
        return jobs[book_id]

    def run():
        job = jobs[book_id]
        try:
            # Work on a copy so the book stays readable while Claude runs.
            import copy

            chapters = copy.deepcopy(b["chapters"])
            if req.engine == "claude":
                result = claude_analyzer.analyze(chapters, lambda msg: job.update(message=msg))
            else:
                result = heuristic.analyze(chapters)
            with store.lock(book_id):
                b["chapters"] = chapters
                b["narrator"] = b.get("narrator") or {}
                store.apply_analysis(b, result, req.engine)
                store.save(b)
            job.update(state="done", message=f"Found {len(result['characters'])} speaking characters")
        except Exception as e:  # surfaced to the UI
            job.update(state="error", message=str(e))

    jobs[book_id] = {"state": "running", "message": "Starting…", "engine": req.engine}
    threading.Thread(target=run, daemon=True).start()
    return jobs[book_id]


# -------------------------------------------------------------- AI review


@app.get("/api/books/{book_id}/review/export")
def review_export(book_id: str):
    """A ZIP for a stronger AI chat to check speakers and characters (see realbook/review.py)."""
    from fastapi.responses import Response

    b = _book(book_id)
    name = re.sub(r'[\\/:*?"<>|]+', " ", b["title"]).strip()[:60] or "Book"
    return Response(review.zip_bytes(b), media_type="application/zip",
                    headers={"Content-Disposition": f"attachment; filename*=utf-8''{urllib.parse.quote(name + ' - RealBook review.zip')}"})


@app.post("/api/books/{book_id}/review/save")
def review_save(book_id: str):
    """Save the review ZIP to Downloads and show it in Finder (the app has no download bar)."""
    b = _book(book_id)
    name = re.sub(r'[\\/:*?"<>|]+', " ", b["title"]).strip()[:60] or "Book"
    path = Path.home() / "Downloads" / f"{name} - RealBook review.zip"
    path.write_bytes(review.zip_bytes(b))
    system.reveal(path)
    return {"path": str(path), "parts": len(review.parts(b))}


class ReviewImport(BaseModel):
    text: str


@app.post("/api/books/{book_id}/review/import")
def review_import(book_id: str, r: ReviewImport):
    """Apply a stronger AI's corrections, pasted from the chat."""
    b = _book(book_id)
    with store.lock(book_id):
        try:
            result = review.apply(b, r.text)
        except ValueError as e:
            raise HTTPException(400, str(e))
        store.save(b)
    return {**result, "cast": b["characters"], "narrator": b["narrator"], "pronunciations": b.get("pronunciations", {})}


# ----------------------------------------------------------------- export


@app.get("/api/books/{book_id}/export")
def export_status(book_id: str):
    _book(book_id)
    return export.status(book_id)


@app.post("/api/books/{book_id}/export")
def start_export(book_id: str):
    """Make an .m4b audiobook of the whole book, with chapters, in the cast's voices."""
    _book(book_id)
    try:
        return export.start(book_id)
    except RuntimeError as e:
        raise HTTPException(400, str(e))


@app.post("/api/books/{book_id}/export/cancel")
def cancel_export(book_id: str):
    _book(book_id)
    return export.cancel(book_id)


@app.get("/api/books/{book_id}/export/timeline")
def export_timeline(book_id: str):
    b = _book(book_id)
    if not export.timeline_path(b).exists():
        raise HTTPException(404, "Export the audiobook first")
    return export.timeline(b)


# ------------------------------------------------------------------ iPhone app


@app.get("/api/phone/books")
def phone_books():
    """Every book with its reading position and whether its offline copy (the export) is ready."""
    return [{**s, "export": export.status(s["id"])} for s in store.list_books()]


@app.post("/api/books/{book_id}/ahead")
def keep_ahead(book_id: str):
    """The iPhone is near: what to save for listening away from this Mac. Makes the next hours as well."""
    b = _book(book_id)
    ahead.want(book_id)
    return ahead.manifest(b)


@app.get("/api/ahead")
def ahead_status():
    s = ahead.status()
    if s["book"]:
        try:
            s["title"] = store.load(s["book"])["title"]
        except KeyError:
            pass
    return s


class AheadToggle(BaseModel):
    enabled: bool


@app.post("/api/ahead")
def set_ahead(t: AheadToggle):
    return ahead.set_enabled(t.enabled)


@app.get("/api/hello")
def hello(nonce: str = ""):
    """Proves to the iPhone that this is its Mac, before it sends the pairing key. Open to anyone."""
    return {"proof": remote.prove(nonce[:64]), "mac": remote.mac_name()}


@app.get("/api/books/{book_id}/export/file")
def export_file(book_id: str):
    path = export.output(_book(book_id))
    if not path.exists():
        raise HTTPException(404, "Export the audiobook first")
    return FileResponse(path, media_type="audio/mp4", filename=path.name)


@app.post("/api/books/{book_id}/export/reveal")
def reveal_export(book_id: str):
    path = export.output(_book(book_id))
    if not path.exists():
        raise HTTPException(404, "Export the audiobook first")
    system.reveal(path)
    return {"ok": True}


# ------------------------------------------------------------------ audio


@app.get("/api/voices")
def list_voices():
    return voices.selectable_voices() + kokoro_tts.blends()


@app.get("/api/books/{book_id}/audio/{n}/{sid}")
def segment_audio(book_id: str, n: int, sid: int, prefetch: int = 0):
    b = _book(book_id)
    ch = _chapter(b, n)
    if not 0 <= sid < len(ch["segments"]):
        raise HTTPException(404, "Segment not found")
    path = lines.make(b, ch["segments"], ch["segments"][sid], urgent=not prefetch)
    return FileResponse(path, media_type=system.AUDIO_TYPE, headers={"Cache-Control": "no-cache"})


@app.get("/api/preview")
def preview(voice: str, rate: int = voices.DEFAULT_RATE, pitch_shift: int = 0, text: str = ""):
    if voices.lookup(voice) is None:
        raise HTTPException(400, "Unknown voice")
    text = text[:300] or "Hello. This is how I will sound when I read your book."
    path = tts.synthesize(store.DATA_DIR / "previews", text, voice, rate, pitch_shift)
    return FileResponse(path, media_type=system.AUDIO_TYPE)


# ------------------------------------------------------------------ pages


class AppFiles(StaticFiles):
    """The app's own files: always checked for a newer copy, so an update shows at once."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", AppFiles(directory=HERE / "static"), name="static")


@app.get("/manifest.webmanifest")
def manifest(request: Request):
    """Lets phones add RealBook to the home screen. Home-screen apps on iPhone don't share Safari's
    cookies, so on a paired device the start address carries the pairing key."""
    start = "/"
    if request.client and not remote.is_local(request.client.host):
        start = f"/?key={remote.token()}"
    return JSONResponse({
        "name": "RealBook", "short_name": "RealBook", "start_url": start, "display": "standalone",
        "background_color": "#1e1e1e", "theme_color": "#1e1e1e",
        "icons": [{"src": "/static/icon-180.png", "sizes": "180x180", "type": "image/png"},
                  {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"}],
    }, media_type="application/manifest+json")


@app.get("/")
def index():
    return FileResponse(HERE / "static" / "index.html", headers={"Cache-Control": "no-cache"})


def prepare_library() -> None:
    """Update older libraries, and give an empty one the sample story."""
    store.prepare()
    if voices.designed_engine():
        designed.warm_up(voices.designed_engine())
    if remote.enabled():
        remote.start()
        ahead.resume()
    if store.list_books():
        return
    for sample in sorted((HERE / "samples").glob("*.txt")):
        store.create(sample.name, sample.read_bytes())


def main() -> None:
    """Browser mode (for development): serve the UI and open it in the default browser."""
    port = int(os.environ.get("REALBOOK_PORT", "8765"))
    prepare_library()
    url = f"http://127.0.0.1:{port}"
    print(f"RealBook is running at {url}  (Ctrl+C to stop)")
    if not claude_analyzer.available():
        print("Character analysis: free built-in analyzer. Add an Anthropic API key in Settings to enable Claude.")
    if not os.environ.get("REALBOOK_NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
