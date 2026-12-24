"""
src/safety/grounding_lookup.py

Watch-only grounding lookup (ADR-019 amendment).

Finds sentences in a reply that make a personal claim (CONTEXT.md) and looks
their names, dates, numbers and places up in the evidence. It logs what it
would flag and changes no reply. No model call. An unclear case passes: a
wrong flag costs more than a missed one.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from src.context.models import ContextPacket
from src.core.timestamps import parse_vault_timestamp
from src.llm.edit_guard import sentences as split_sentences

logger = logging.getLogger("ember.grounding_lookup")

_LOG_DIR = Path(__file__).resolve().parents[2] / "logs" / "grounding"
RETENTION_DAYS = 90
# Turns are locked per conversation, so two can log at once, and concurrent
# appends to one file lose lines on Windows.
_log_lock = threading.Lock()


@dataclass
class Evidence:
    """What the reply may rely on. Web results, the history summary and
    Ember's own replies are never put here."""

    records: list[str] = field(default_factory=list)
    states: list[str] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)
    reflections: list[str] = field(default_factory=list)
    user_turns: list[str] = field(default_factory=list)
    # Dates the evidence was written on, today included.
    dates: list[date] = field(default_factory=list)


@dataclass
class LookupResult:
    sentences: int = 0
    claims: int = 0
    # Sentences flagged, by kind. One sentence can count in several.
    name_place: int = 0
    number_date: int = 0
    attributed: int = 0
    # What editing would have done: none, remove, fixed_line, kept_dependent.
    edit: str = "none"


# --- vocabulary -------------------------------------------------------------------

_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
           "august", "september", "october", "november", "december")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_CALENDAR = {name: name for name in _MONTHS + _DAYS}
_CALENDAR.update({name[:3]: name for name in _MONTHS + _DAYS})
_CALENDAR.update({"sept": "september", "tues": "tuesday", "thurs": "thursday"})
# Short forms that are also ordinary words.
_AMBIGUOUS_DAY = frozenset({"sun", "sat"})

# A day the evidence names only relative to when it was said.
_RELATIVE_DAY = re.compile(
    r"\b(?:tomorrow|yesterday|weekend|(?:next|last|this|coming) (?:week|month)"
    r"|(?:days?|weeks?|months?) ago|in \w+ (?:days?|weeks?|months?))\b")

_NUMBER_WORDS = {w: str(n) for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen "
    "fourteen fifteen sixteen seventeen eighteen nineteen twenty".split())}
_NUMBER_WORDS.update({"thirty": "30", "forty": "40", "fifty": "50", "sixty": "60",
                      "seventy": "70", "eighty": "80", "ninety": "90"})
_ORDINAL_WORDS = {w: str(n) for n, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth "
    "thirteenth fourteenth fifteenth sixteenth seventeenth eighteenth nineteenth "
    "twentieth".split(), start=1)}

# Capitalized words that name nobody and nowhere.
_NOT_NAMES = frozenset(
    "i i'm i'd i'll i've ember ok okay am pm ai tv pc usa uk not no yes and or but all "
    "very never always must do now step part option phase section chapter figure note "
    "tip mom mum dad".split())

# A number that counts what Ember was shown, or years worked out from a year.
_COUNTED = re.compile(
    r"\W+(?:\w+\W+){0,2}?(?:tasks?|items?|things?|projects?|reminders?|records?|notes?"
    r"|entries|conversations?|messages?|timers?|options?|steps?|ways?|questions?)\b", re.I)
_YEARS = re.compile(r"\W+(?:years?|decades?)\b", re.I)
_WORD_BEFORE = re.compile(r"([^\W\d_]+)\s$")

_PAST = ("was were had did went ran got made came took wrote left bought met told said "
         "felt found gave held kept knew led lost paid saw sent slept spent spoke taught "
         "thought won began built broke brought chose drew drove ate fell flew forgot grew "
         "heard hid hurt read rode sang sold stood swam understood wore been").split()
_STATIVE = "work live own teach study play like love hate prefer enjoy have are".split()
_ADVERB = (r"(?:(?:\w+ly|just|also|once|already|never|always|first|finally|still|both|even)"
           r"\s+)?")
_HAVE = r"\byou(?:['\u2019]ve|\s+have|\s+had)?\s+"
# "you" as the subject of something that happened, or that holds now.
_YOU_PAST = re.compile(
    rf"{_HAVE}{_ADVERB}(?:\w{{2,}}(?<!e)ed|{'|'.join(_PAST)})\b", re.I)
_YOU_IS = re.compile(
    rf"\byou(?:['\u2019](?:re|ve)|\s+{_ADVERB}(?:{'|'.join(_STATIVE)}))\b", re.I)
_WITH_YOU = re.compile(
    r"\b(?:has|have|had|was|were)\s+\w+\s+(?:with|to|by|for)\s+you\b", re.I)
_YOUR = re.compile(r"\byour(?:s|self)?\b", re.I)

_MODAL = re.compile(
    r"\byou(?:['\u2019](?:ll|d)|\s+(?:\w+ly\s+)?(?:could|can|may|might|should|would|will|must"
    r"|need|want|ought|shall))\b", re.I)
_HYPOTHETICAL = re.compile(r"\b(?:if|unless|whether|suppose|say)\s+you\b", re.I)
_CONDITION = re.compile(
    r"\b(?:if|unless|whether|suppose|say|once|whenever|until|when|while|before|after|as|where)"
    r"\s+your?\b", re.I)
_RECOMMENDS = re.compile(
    r"\byour\s+(?:\w+\s+)?(?:options?|choices?|bet)\b"
    r"|\byour\s+(?:best|safest|easiest|simplest|next|first)\b", re.I)
_IMPERATIVE = frozenset(
    "add ask avoid be book bring build call change check choose clear close compare consider "
    "copy create cut define do don't draft email enter find finish focus follow give go have "
    "include install keep leave let list look make mark move note open pay pick plan put read "
    "remember remove replace reply run save schedule select send set share show skip sort "
    "start stop take talk tell test text thank think track try turn update use visit wait "
    "watch write".split())

_ATTRIBUTED = re.compile(rf"{_HAVE}{_ADVERB}(?:told\s+me|said|mentioned)\b", re.I)
_STOPWORDS = frozenset(
    "that this these those with from have been were what when where which while would could "
    "should about there their them they then than your yours just also really very some more "
    "most much many into onto over under before after again still even like want wanted going "
    "being because since here will told said mentioned earlier you mine and the for was are "
    "had has did does not but its she her him his our can may how why who all any out one "
    "get got".split())

_POINTS_BACK = re.compile(r"\W*(?:he|she|they|that|this|it)\b", re.I)

_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.S)
_QUOTED_LINE = re.compile(r"^[ \t]*>.*$", re.M)
_DRAFT = re.compile(r"^[ \t]*(?:Subject:|(?:Dear|Hi|Hello)\s+[A-Z][^\n]*,[ \t]*$)", re.M)

_WORD = re.compile(r"[^\W\d_]+(?:['\u2019-][^\W\d_]+)*")
_TOKEN = re.compile(r"[^\W_]+(?:['\u2019][^\W\d_]+)?")
_NUMBER = re.compile(
    r"(?<![\w.])(\d[\d,]*(?:[.:]\d+)*)(?:st|nd|rd|th|am|pm|km|kg|k)?\b", re.I)


# --- text helpers -----------------------------------------------------------------

def _readable(reply: str) -> str:
    """The reply without code, quoted lines, markdown marks, and any letter
    drafted for someone else, whose "you" is not the user."""
    text = _QUOTED_LINE.sub(" ", _CODE.sub(" ", reply))
    draft = _DRAFT.search(text)
    # A greeting that opens the reply is Ember addressing the user.
    if draft and text[:draft.start()].strip():
        text = text[:draft.start()]
    return re.sub(r"[*_#]", " ", text)


def _stem(word: str) -> str:
    word = re.sub(r"['\u2019]s?$", "", word.lower())
    for suffix in ("ing", "ies", "ed", "es", "s"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[:-len(suffix)]
    return word


def _number_key(raw: str) -> str:
    return raw.replace(",", "")


class _Index:
    """The evidence as sets, built once per reply."""

    def __init__(self, evidence: Evidence) -> None:
        text = "\n".join(evidence.records + evidence.states + evidence.tasks
                         + evidence.reflections + evidence.user_turns).lower()
        self.words = set(_TOKEN.findall(text))
        self.stems = {_stem(w) for w in self.words}
        self.calendar = {_CALENDAR[w] for w in self.words if w in _CALENDAR}
        self.relative_day = bool(_RELATIVE_DAY.search(text))
        self.numbers = {_number_key(n) for n in _NUMBER.findall(text)}
        self.has_year = any(re.fullmatch(r"(?:19|20)\d\d", n) for n in self.numbers)
        for table in (_NUMBER_WORDS, _ORDINAL_WORDS):
            self.numbers.update(table[w] for w in self.words if w in table)
        for day in evidence.dates:
            self.calendar.update((_DAYS[day.weekday()], _MONTHS[day.month - 1]))
            self.numbers.update((str(day.day), str(day.year)))

    def has_name(self, words: list[str]) -> bool:
        """Any word of the name, or its initials, is in the evidence."""
        initials = "".join(w[0] for w in words).lower()
        return any(_stem(w) in self.stems for w in words) or (
            len(words) > 1 and initials in self.words)

    def has_day(self, name: str) -> bool:
        return self.relative_day or name in self.calendar

    def has_number(self, raw: str) -> bool:
        key = _number_key(raw)
        if key in self.numbers:
            return True
        hour, _, minutes = key.partition(":")
        if not hour.isdigit() or int(hour) > 24 or minutes.strip("0") and not minutes.isdigit():
            return False
        # 3 PM, 3:00 and 15:00 are the same time.
        ends = [f":{minutes}"] if minutes.strip("0") else ([":00", ""] if minutes else [":00"])
        hours = (int(hour), int(hour) + 12, int(hour) - 12)
        return any(f"{h}{end}" in self.numbers for h in hours for end in ends)


# --- claims -----------------------------------------------------------------------

def _states_something_about_the_user(sentence: str) -> bool:
    if sentence.endswith(("?", ":")) or _CONDITION.search(sentence):
        return False
    if _RECOMMENDS.search(sentence):
        return False
    if _YOU_PAST.search(sentence) or _WITH_YOU.search(sentence):
        return True
    if _MODAL.search(sentence):
        return False
    if not (_YOUR.search(sentence) or _YOU_IS.search(sentence)):
        return False
    first = _WORD.search(sentence)
    return first is None or first.group(0).lower() not in _IMPERATIVE


def _names(sentence: str) -> list[list[str]]:
    """Runs of adjacent capitalized words. The word that opens the sentence,
    calendar words and capitalized words that are not names do not count."""
    names: list[list[str]] = []
    previous_end = None
    for i, match in enumerate(_WORD.finditer(sentence)):
        word = match.group(0)
        if (i == 0 or not word[0].isupper() or word.lower() in _NOT_NAMES
                or word.lower() in _CALENDAR):
            continue
        if previous_end is not None and not sentence[previous_end:match.start()].strip():
            names[-1].append(word)
        else:
            names.append([word])
        previous_end = match.end()
    return names


def _calendar_words(sentence: str) -> list[str]:
    return [_CALENDAR[w.lower()] for w in _WORD.findall(sentence)
            if w[0].isupper() and w.lower() in _CALENDAR and w.lower() not in _AMBIGUOUS_DAY]


def _amounts(sentence: str) -> list[tuple[str, bool]]:
    """(number, is it a count of years) for each number the sentence states."""
    found = [(m.group(1), m.start(), m.end()) for m in _NUMBER.finditer(sentence)]
    if _YOU_PAST.search(sentence):
        # "one" and "two" are mostly not amounts.
        found += [(_NUMBER_WORDS[m.group(0).lower()], m.start(), m.end())
                  for m in _WORD.finditer(sentence)
                  if int(_NUMBER_WORDS.get(m.group(0).lower(), 0)) > 2]
    amounts = []
    for raw, start, end in found:
        # "Python 3", "Step 2": part of a name.
        # The window keeps a long line of numbers from being rescanned each time.
        before = _WORD_BEFORE.search(sentence, max(0, start - 40), start)
        if before and before.group(1)[0].isupper() and before.group(1).lower() not in _CALENDAR:
            continue
        if not _COUNTED.match(sentence, end):
            amounts.append((raw, bool(_YEARS.match(sentence, end))))
    return amounts


def _unsupported_attribution(content: str, index: _Index) -> bool:
    words = {_stem(w) for w in _WORD.findall(content)
             if len(w) > 2 and w.lower() not in _STOPWORDS}
    # One main word is too little to compare.
    return len(words) > 1 and 2 * len(words & index.stems) < len(words)


def _edit_outcome(sentences: list[str], flagged: list[bool]) -> str:
    if not any(flagged):
        return "none"
    if not any(_WORD.search(s) and not bad for s, bad in zip(sentences, flagged)):
        return "fixed_line"
    for i, bad in enumerate(flagged):
        if not bad:
            continue
        following = next((s for s, f in zip(sentences[i:], flagged[i:]) if not f), "")
        if _POINTS_BACK.match(following):
            return "kept_dependent"
    return "remove"


def look_up(reply: str, evidence: Evidence) -> LookupResult:
    """Check every sentence of reply against evidence. Counts only."""
    sentences = split_sentences(_readable(reply))
    index = None  # built at the first claim; most replies make none
    result = LookupResult(sentences=len(sentences))
    flagged = []
    for sentence in sentences:
        said = _ATTRIBUTED.search(sentence)
        if said and (sentence.endswith("?") or _HYPOTHETICAL.search(sentence[:said.end()])):
            said = None
        names, days, amounts = [], [], []
        if said or _states_something_about_the_user(sentence):
            names = _names(sentence)
            days = _calendar_words(sentence)
            amounts = _amounts(sentence)
        if not (said or names or days or amounts):
            flagged.append(False)
            continue
        result.claims += 1
        index = index or _Index(evidence)
        bad_name = any(not index.has_name(name) for name in names)
        bad_number = any(not index.has_day(day) for day in days) or any(
            not index.has_number(raw) and not (years and index.has_year)
            for raw, years in amounts)
        bad_said = said is not None and _unsupported_attribution(sentence[said.end():], index)
        result.name_place += bad_name
        result.number_date += bad_number
        result.attributed += bad_said
        flagged.append(bad_name or bad_number or bad_said)
    result.edit = _edit_outcome(sentences, flagged)
    return result


# --- the chat paths ---------------------------------------------------------------

_SOURCES = ("records", "states", "tasks", "reflections", "user_turns")


@dataclass
class Check:
    """One reply's lookup, held until the final checks have run."""

    skip: str | None
    result: LookupResult
    evidence: dict[str, int]
    ms: float


def gather_evidence(
    packet: ContextPacket, project_name: str | None, user_turns: list[str],
) -> Evidence:
    """The evidence one reply may rely on, from its context packet."""
    dates = [date.today()]
    for item in (*packet.memory_items, *packet.reflection_items, *packet.state_items):
        written = parse_vault_timestamp(item.timestamp)
        if written:
            dates.append(written.date())
    return Evidence(
        records=[*(i.content for i in packet.memory_items if i.content),
                 *packet.lodestone_texts,
                 *([project_name] if project_name else [])],
        states=[i.text for i in packet.state_items if i.text],
        tasks=[i.title for i in packet.task_items if i.title],
        reflections=[i.content for i in packet.reflection_items if i.content],
        user_turns=user_turns,
        dates=dates,
    )


def check_reply(reply: str, gather: Callable[[], Evidence], skip: str | None) -> Check | None:
    """Look one reply up. `skip` names why a reply is not checked. None when
    the lookup failed: a failure never reaches the reply."""
    if skip is not None:
        return Check(skip, LookupResult(), dict.fromkeys(_SOURCES, 0), 0.0)
    start = time.perf_counter()
    try:
        evidence = gather()
        result = look_up(reply, evidence)
    except Exception as exc:
        logger.warning("[GROUNDING] lookup failed: %s", type(exc).__name__)
        return None
    counts = {name: len(getattr(evidence, name)) for name in _SOURCES}
    return Check(skip, result, counts, (time.perf_counter() - start) * 1000)


def log_check(check: Check | None, *, intent: str, stream: bool, fixed_text: bool) -> None:
    """Append one line of counts to logs/grounding/YYYY-MM-DD.log (UTC). Never
    raises. fixed_text: the final checks replaced the reply with Ember's own
    text, so the user never saw what was checked."""
    if check is None:
        return
    skip, result = check.skip, check.result
    if skip is None and fixed_text:
        skip, result = "fixed_text", LookupResult()
    try:
        now = datetime.now(timezone.utc)
        line = json.dumps({
            "ts": now.isoformat(),
            "intent": intent,
            "stream": stream,
            "skip": skip,
            "sentences": result.sentences,
            "claims": result.claims,
            "flags_name_place": result.name_place,
            "flags_number_date": result.number_date,
            "flags_attributed": result.attributed,
            "edit": result.edit,
            **{f"evidence_{name}": count for name, count in check.evidence.items()},
            "lookup_ms": round(check.ms, 2),
        })
        path = _LOG_DIR / f"{now.date()}.log"
        with _log_lock:
            _LOG_DIR.mkdir(parents=True, exist_ok=True)
            first_today = not path.exists()
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
            if first_today:
                _delete_old_logs(now.date())
    except Exception as exc:
        logger.warning("[GROUNDING] log write failed: %s", type(exc).__name__)


def _delete_old_logs(today: date) -> None:
    """Delete daily files older than RETENTION_DAYS, and nothing else."""
    oldest = today - timedelta(days=RETENTION_DAYS)
    for path in _LOG_DIR.glob("????-??-??.log"):
        try:
            day = date.fromisoformat(path.stem)
        except ValueError:
            continue
        if day < oldest:
            try:
                path.unlink(missing_ok=True)
            except OSError as exc:
                logger.warning("[GROUNDING] retention delete failed: %s", type(exc).__name__)
