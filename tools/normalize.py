"""Tanglish normalizers.

The model passes along what Meena *said* ("naalaikku kaalaila 7 mani").
This module turns it into something a database understands. Dates and
times are resolved here, on the server, in IST. Never ask the model to do
date arithmetic.
"""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")

# ---------------------------------------------------------------- numbers
NUMBER_WORDS = {
    # English
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
    # Tamil (romanised, common spellings)
    "onnu": 1, "ondru": 1, "oru": 1, "rendu": 2, "irandu": 2, "moonu": 3, "munu": 3,
    "naalu": 4, "nalu": 4, "anju": 5, "ancha": 5, "aindhu": 5, "ainthu": 5,
    "aaru": 6, "ezhu": 7, "elu": 7, "ettu": 8, "onbadhu": 9, "onbathu": 9,
    "pathu": 10, "patthu": 10, "padhinonnu": 11, "pathinonnu": 11,
    "pannendu": 12, "panirendu": 12,
}

SPOKEN = {13: "thirteen", 30: "thirty", 14: "fourteen", 40: "forty", 15: "fifteen", 50: "fifty",
          16: "sixteen", 60: "sixty", 17: "seventeen", 70: "seventy", 18: "eighteen", 80: "eighty",
          19: "nineteen", 90: "ninety"}
# Pairs that sound alike, especially in accented English on a bad line.
CONFUSABLE = {a: b for a, b in [(13, 30), (14, 40), (15, 50), (16, 60), (17, 70), (18, 80), (19, 90)]}
CONFUSABLE.update({b: a for a, b in list(CONFUSABLE.items())})


def confusable_question(qty: int) -> str | None:
    """'Fifty-aa, fifteen-aa?' for numbers that are easy to mishear."""
    other = CONFUSABLE.get(qty)
    if other is None:
        return None
    first, second = sorted([qty, other], reverse=True)
    return f"{SPOKEN[first].capitalize()}-aa, {SPOKEN[second]}-aa?"


# ---------------------------------------------------------------- time words
DAY_AFTER = ("naalanikku", "naalanaikku", "nalanaiku", "naalanaiku", "naalanikki", "maruna")
TOMORROW = ("naalai", "nalai", "naliku", "naalaiku", "tomorrow", "tmrw", "tomoro")
TODAY = ("indru", "inniki", "innaiki", "innaikku", "inaiku", "today", "ippo")

PARTS = {
    "morning": ("kaalai", "kalai", "kaathaal", "morning", "breakfast"),
    "afternoon": ("madhiyam", "mathiyam", "madhyanam", "madiyam", "afternoon", "noon", "lunch"),
    "evening": ("saayang", "sayang", "saayank", "sayank", "saayanth", "saanthir", "evening", "tea"),
    "night": ("raathiri", "rathiri", "raatri", "iravu", "night", "dinner"),
}
HOUR_MARKERS = ("mani", "oclock", "o'clock", "am", "pm", "hrs", "hours")


@dataclass
class WhenResult:
    ok: bool
    when: datetime | None = None
    question: str | None = None
    assumptions: list[str] = field(default_factory=list)


def _tokens(text: str) -> list[str]:
    t = text.lower()
    t = t.replace("a.m.", "am").replace("p.m.", "pm").replace("o'clock", "oclock")
    t = re.sub(r"(\d)([a-z])", r"\1 \2", t)        # 7mani -> 7 mani, 7am -> 7 am
    t = re.sub(r"(\d)\.(\d\d)\b", r"\1:\2", t)       # 7.30 -> 7:30
    t = re.sub(r"[-,!?;/]", " ", t)                  # mani-ku -> mani ku
    return [w for w in t.split() if w]


def _starts(tok: str, stems) -> bool:
    return any(tok.startswith(s) for s in stems)


def _num(tok: str) -> int | None:
    if tok.isdigit():
        return int(tok)
    if tok in NUMBER_WORDS:
        return NUMBER_WORDS[tok]
    return None


def resolve_when(phrase: str, now: datetime | None = None) -> WhenResult:
    """Turn 'naalaikku kaalaila 7 mani-ku' into an IST datetime, or ask."""
    now = (now or datetime.now(IST)).astimezone(IST)
    toks = _tokens(phrase or "")
    text = " ".join(toks)

    day_offset: int | None = None
    if "day after" in text or any(_starts(t, DAY_AFTER) for t in toks):
        day_offset = 2
    elif any(_starts(t, TOMORROW) for t in toks):
        day_offset = 1
    elif any(_starts(t, TODAY) for t in toks):
        day_offset = 0

    part = None
    for name, stems in PARTS.items():
        if any(_starts(t, stems) and t not in ("am", "pm") for t in toks):
            part = name
            break
    ampm = "am" if "am" in toks else "pm" if "pm" in toks else None

    hour = minute = None
    for i, t in enumerate(toks):                     # 7:30
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", t)
        if m:
            hour, minute = int(m.group(1)), int(m.group(2))
            break
    if hour is None:                                 # "7 mani", "seven oclock", "ezhu mani"
        for i, t in enumerate(toks):
            n = _num(t)
            if n is not None and 0 <= n <= 23:
                nxt = toks[i + 1] if i + 1 < len(toks) else ""
                if _starts(nxt, HOUR_MARKERS):
                    hour, minute = n, 0
                    break
    if hour is None:                                 # a lone number: "by 7"
        nums = [_num(t) for t in toks if _num(t) is not None and 0 <= _num(t) <= 23]
        if len(nums) == 1:
            hour, minute = nums[0], 0
    if hour is not None and minute == 0:             # "seven thirty", "ezharai"
        if "thirty" in toks or "arai" in toks or any(t.endswith("arai") for t in toks):
            minute = 30

    if hour is None:
        return WhenResult(False, question="Ethana mani-ku ready pannanum? (What time should it be ready?)")

    if ampm == "am":
        h = 0 if hour == 12 else hour
    elif ampm == "pm":
        h = hour if hour == 12 else hour + 12
    elif hour >= 13:
        h = hour
    elif part == "morning":
        h = hour % 12
    elif part == "afternoon":
        h = hour + 12 if hour <= 6 else hour
    elif part in ("evening", "night"):
        h = hour if hour == 12 else hour + 12
    else:
        return WhenResult(False, question=f"{hour} mani: kaalaila-aa, saayangaalam-aa? (morning or evening?)")

    assumptions = []
    if day_offset is None:
        candidate = now.replace(hour=h, minute=minute, second=0, microsecond=0)
        day_offset = 0 if candidate > now else 1
        assumptions.append("day not said; assumed " + ("today" if day_offset == 0 else "tomorrow"))
    date = (now + timedelta(days=day_offset)).date()
    when = datetime(date.year, date.month, date.day, h, minute, tzinfo=IST)
    if when <= now:
        return WhenResult(False, question="Antha time already pochu. Vera time sollunga? (That time has passed.)")
    return WhenResult(True, when=when, assumptions=assumptions)


def speak_when(when: datetime, now: datetime | None = None) -> str:
    """'naalaikku kaalaila 7 mani' for read-backs."""
    now = (now or datetime.now(IST)).astimezone(IST)
    delta = (when.date() - now.date()).days
    day = {0: "innaikku", 1: "naalaikku", 2: "naalanikku"}.get(delta, when.strftime("%d %b"))
    h = when.hour
    part = "kaalaila" if h < 12 else "madhiyam" if h < 16 else "saayangaalam" if h < 20 else "raathiri"
    h12 = h % 12 or 12
    clock = f"{h12}" if when.minute == 0 else f"{h12}:{when.minute:02d}"
    return f"{day} {part} {clock} mani"


# ---------------------------------------------------------------- names
HONORIFICS = ("anna", "akka", "amma", "ayya", "sir", "madam", "mam", "thambi", "thangachi", "aunty", "uncle")


def clean_name(name: str) -> str:
    toks = [t for t in re.split(r"[\s\-]+", (name or "").lower()) if t]
    toks = [t for t in toks if t not in HONORIFICS]
    out = []
    for t in toks:
        for suf in ("kku", "ku"):                     # "rameshku" -> "ramesh"
            if t.endswith(suf) and len(t) > len(suf) + 2:
                t = t[: -len(suf)]
                break
        out.append(t)
    return " ".join(out).strip()


@dataclass
class NameMatch:
    status: str            # "match" | "ambiguous" | "unknown"
    contact: dict | None = None
    question: str | None = None
    candidates: list[str] = field(default_factory=list)


def match_contact(said: str, contacts: list[dict]) -> NameMatch:
    """Fuzzy-match what she said against her own contact list."""
    target = clean_name(said)
    if not target:
        return NameMatch("unknown", question="Yaarukku intha order? (Who is this order for?)")
    scored = []
    for c in contacts:
        names = [c["name"]] + list(c.get("aliases", []))
        best = max(difflib.SequenceMatcher(None, target, clean_name(n)).ratio() for n in names)
        scored.append((best, c))
    scored.sort(key=lambda x: x[0], reverse=True)
    top_score, top = scored[0]
    if len(scored) > 1:
        second_score, second = scored[1]
        if top_score >= 0.7 and second_score >= 0.7 and top_score - second_score < 0.08:
            q = f"{top['name']}-aa, {second['name']}-aa?"
            return NameMatch("ambiguous", question=q, candidates=[top["name"], second["name"]])
    if top_score >= 0.7:
        return NameMatch("match", contact=top)
    return NameMatch("unknown", question=f"{said} yaaru? Puthu customer-aa? (New customer?)")
