"""Abbreviations that end in a period but don't end a sentence ("Dr. Raman", "J. R. R. Tolkien").

Speech engines pause after a period, and the segmenter splits long passages at periods, so both
need to know these aren't sentence ends.
"""

from __future__ import annotations

import re
from typing import Iterable

# Spoken forms. Titles never end a sentence, so they are always expanded.
TITLES = {
    "Mr": "Mister", "Mrs": "Missus", "Ms": "Miz", "Messrs": "Messieurs", "Dr": "Doctor", "Prof": "Professor",
    "Capt": "Captain", "Col": "Colonel", "Gen": "General", "Lt": "Lieutenant", "Sgt": "Sergeant",
    "Cpl": "Corporal", "Maj": "Major", "Adm": "Admiral", "Cmdr": "Commander", "Rev": "Reverend",
    "Fr": "Father", "Hon": "Honourable", "Gov": "Governor", "Sen": "Senator", "Rep": "Representative",
    "Pres": "President", "Supt": "Superintendent", "Insp": "Inspector", "Det": "Detective", "Mt": "Mount",
    "Ft": "Fort", "vs": "versus", "approx": "approximately", "Dept": "Department", "Bros": "Brothers",
}
# Words that may or may not end the sentence: expanded, keeping the period only before a new sentence.
OTHERS = {"etc": "et cetera", "Jr": "Junior", "Sr": "Senior"}

_titles = "|".join(sorted(TITLES, key=len, reverse=True))
_TITLE = re.compile(rf"\b({_titles})\.(?=\s|$)")
_OTHER = re.compile(rf"\b({'|'.join(OTHERS)})\.")
_CAPITAL = "[A-ZÀ-ÖØ-Þ]"  # a name can be respelled with an accent: "St. Ália"
_SAINT = re.compile(rf"\bSt\.(?=\s+{_CAPITAL})")
_STREET = re.compile(r"\bSt\.")
_NUMBER = re.compile(r"\bNo\.(?=\s*\d)")
_ACRONYM = re.compile(r"\b(?:[A-Z]\.){2,}")
_INITIAL = re.compile(rf"\b([B-HJ-Z])\.(?=\s+{_CAPITAL})")  # "J. Smith"; not "A." or "I.", which are usually words
_EG_IE = [(re.compile(r"\be\.g\.,?", re.I), "for example,"), (re.compile(r"\bi\.e\.,?", re.I), "that is,")]

# A chunk of text that ends in one of these must not be treated as a finished sentence.
ENDS_WITH_ABBREVIATION = re.compile(
    rf"(?:\b(?:{_titles}|St|No|e\.g|i\.e)|\b[B-HJ-Z]|(?:\b[A-Z]\.){{2,}}[A-Z]?)\.[\"”’']?$"
)

# Roman numerals, which the voices guess at ("Shaddam IV" came out as "Shaddam Ivy"). Several letters
# of I, V and X are a number wherever they are; one alone only after a word that takes a number, as it
# can be "I" or an initial.
_ROMAN = re.compile(r"(?<![\w.'’-])(?:(?P<before>[^\W\d_][\w’'-]*)(?P<gap>\s+))?(?P<n>X{0,3}(?:IX|IV|V?I{0,3}))(?P<own>['’]s)?(?![\w'’-]|\.\w)")
_NUMBERED = {"appendix", "part", "law", "chapter", "book", "volume", "vol", "act", "scene", "section", "phase",
             "stage", "level", "figure", "table", "plate", "observance", "transgression", "type", "class", "grade", "mark"}
# People are "the Fourteenth" and things the plain number ("Appendix Three"). Real kings, queens and popes
# are known here; whether a book's own names are people is told from the book (see is_person).
_RULERS = set("""Louis Ludwig Charles Henry Henri Edward George William Richard James John Elizabeth Mary Philip Francis Napoleon
    Frederick Wilhelm Joseph Leopold Nicholas Alexander Peter Catherine Ivan Vasily Ptolemy Alfonso Ferdinand Pedro
    Clement Leo Julius Pius Urban Boniface Innocent Gregory Benedict Sixtus Cosimo Michael Chosroes Menelik João
    Darius Xerxes Ramses Mehmed Murad Selim Otto Gustav Christian""".split())
_ONES = "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
_ORDINALS = ("zeroth first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth "
             "fifteenth sixteenth seventeenth eighteenth nineteenth").split()


def _in_words(n: int, ordinal: bool) -> str:
    ones, tens = _ORDINALS if ordinal else _ONES, {2: ("twenty", "twentieth"), 3: ("thirty", "thirtieth")}
    if n < 20:
        return ones[n]
    return tens[n // 10][ordinal] if n % 10 == 0 else f"{tens[n // 10][0]}-{ones[n % 10]}"


# Words around a numbered name that show whether it's a person ("his father, Elrood IX") or a place
# ("WALLACH IX: ninth planet of Laoujin").
_PERSON_NEAR = re.compile(r"\b(?:emperor|empress|king|queen|prince|princess|pope|duke|count|baron|lord|lady|sultan|tsar|czar|shah|padishah|khan|caliph|majesty|"
                          r"father|mother|son|daughter|brother|sister|uncle|aunt|grandfather|wife|husband|heir|he|she|him|"
                          r"who|whom|reign(?:ed)?|ruler|crowned|throne|succeeded|assassinated|died|born)\b", re.IGNORECASE)
_PLACE_NEAR = re.compile(r"\b(?:planet|world|moon|star|system|colony|station|base|orbit(?:s|ing)?|school|ship|site|"
                         r"grown|landed|(?:on|from|to|at|near)(?=\s+(?:the\s+)?$))\b", re.IGNORECASE)


def is_person(name: str, texts: Iterable[str]) -> bool:
    """Whether `name`, which has a Roman numeral after it somewhere in `texts`, is somebody."""
    if name.capitalize() in _RULERS:
        return True
    if name.lower() in _NUMBERED or name.lower() == "war":
        return False
    rx, score = re.compile(rf"\b{re.escape(name)}\s+[IVX]+\b", re.IGNORECASE), 0
    for text in texts:
        for m in rx.finditer(text):
            before, after = text[max(0, m.start() - 40):m.start()], text[m.end():m.end() + 40]
            for part in (before, after):
                score += bool(_PERSON_NEAR.search(part)) - 2 * bool(_PLACE_NEAR.search(part))
    return score > 0


def numbered_names(text: str) -> set[str]:
    """The names in `text` with a Roman numeral after them."""
    return {m["before"] for m in _ROMAN.finditer(text) if m["n"] and m["n"] != "I" and m["before"] and m["before"][0].isupper()
            and len(m["before"]) > 2}


def roman(text: str, people: Iterable[str] = ()) -> str:
    """`text` with its Roman numerals in words; `people` are names known to be somebody's."""
    people = {p.capitalize() for p in people} | _RULERS
    return _ROMAN.sub(lambda m: _roman(m, people), text)


def _roman(m: re.Match, people: set[str]) -> str:
    n, before = m["n"], m["before"] or ""
    if not n:
        return m[0]
    ruler = before.capitalize() in people
    if len(n) == 1:
        after = m.string[m.end():]
        if n != "I" and re.match(r"\.\s+[A-Z]", after) and before.lower() not in _NUMBERED:
            return m[0]  # an initial: "John V. Smith"
        # "Law I" and "Part I: …", not "in the part I read"; "Charles V", but "Charles I" only where "I" can't be the word
        ends = re.match(r"\s*(?:$|[^\w\s])", after)
        if not (before.lower() in _NUMBERED and before[0].isupper() and (n != "I" or ends)
                or ruler and (n != "I" or ends or re.match(r"\s+(?:of|and|was|had)\b", after))
                or before == "War" and n == "I"):
            return m[0]
    elif n == "IV" and before in ("a", "an", "the", "his", "her"):
        return m[0]  # the drip
    elif n == "IX" and (not before or before.lower() in ("of", "on", "from", "to", "and", "the")):
        return m[0]  # Ix, the planet in Dune, in capitals
    value = sum({"I": 1, "V": 5, "X": 10}[c] * (-1 if n[i:i + 2] in ("IV", "IX") else 1) for i, c in enumerate(n))
    words = _in_words(value, ruler)
    words = f"the {words.title()}" if ruler else words.capitalize() if before[:1].isupper() or not before else words
    return f"{before}{m['gap'] or ''}{words}{m['own'] or ''}"


def _sentence_follows(text: str, end: int) -> bool:
    rest = text[end:].lstrip()
    return not rest or rest[0].isupper()


def expand(text: str) -> str:
    """Rewrite abbreviations into words so speech engines don't pause after them."""
    for rx, spoken in _EG_IE:
        text = rx.sub(spoken, text)
    text = roman(text)
    text = _SAINT.sub("Saint", text)
    text = _STREET.sub("Street", text)
    text = _NUMBER.sub("Number", text)
    text = _TITLE.sub(lambda m: TITLES[m.group(1)], text)
    text = _OTHER.sub(lambda m: OTHERS[m.group(1)] + ("." if _sentence_follows(text, m.end()) else ""), text)
    text = _ACRONYM.sub(lambda m: " ".join(m.group(0).replace(".", "")), text)  # U.S.A. → "U S A"
    text = _INITIAL.sub(r"\1", text)
    return text
