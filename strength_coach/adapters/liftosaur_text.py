"""Adapter for Liftosaur's API history records ("Liftohistory" text format).

Each record is ``{"id": int, "text": str}``. Format::

    // Optional workout note
    2026-02-28T10:45:30Z / program: "5/3/1" / dayName: "Push Day" / week: 1 / duration: 1235s / exercises: {
      // Optional exercise note
      Bench Press, Barbell / 3x8 185lb @7, 1x6 185lb @9 / warmup: 1x10 95lb / target: 3x8-12 185lb @8 90s
      Pull Ups / 3x8|7 0lb / target: 3x10 0lb 60s
    }

The header date is either ISO ``...Z`` or ``YYYY-MM-DD HH:MM:SS +00:00``.
Only completed sets are read; ``target:`` (the programmed prescription) is
ignored. Source and ``source_session_key`` (str(record id)) deliberately match
liftosaur_json, so API records upsert onto sessions imported from the JSON
export (the upsert also keys on date and workout; see the date note below).
Canonical exercise aliases for ``Name, Equipment`` spellings live in data
(seeds), not here: exercise_raw is the name exactly as printed.
"""

import os
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from ..models import (
    NormalizedSession,
    NormalizedSet,
    ParsedImport,
    SET_TYPE_FAILURE,
    SET_TYPE_STANDARD,
    SET_TYPE_WARMUP,
    kg_to_lb,
)

SOURCE = "liftosaur"
# Session date = the date in the lifter's local zone (COACH_TZ, an IANA name).
# The JSON adapter uses the UTC date, so with a non-UTC zone an evening workout
# can land a day apart between the two; the poller reconciles by record id.
LOCAL_TZ = ZoneInfo(os.environ.get("COACH_TZ") or "UTC")

_NUM = r"\d+(?:\.\d+)?"
_GROUP_RE = re.compile(r"^(\d+)x(\d+\+?(?:\|\d+\+?)*)$")
_WEIGHT_RE = re.compile(rf"^({_NUM})(lb|kg)$")
_RPE_RE = re.compile(rf"^@({_NUM})\+?$")
_TIME_RE = re.compile(r"^\d+s(?:\|\d+s)*$")
_DATE_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?$")
_DAYNAME_RE = re.compile(r'dayName:\s*"((?:[^"\\]|\\.)*)"')
_DURATION_RE = re.compile(r"duration:\s*(\d+)s")


def _parse_date(raw: str) -> datetime:
    m = _DATE_RE.match(raw.strip())
    if not m:
        raise ValueError(f"unrecognized date header: {raw!r}")
    day, clock, off = m.groups()
    off = "+00:00" if off in (None, "Z") else (
        off if ":" in off else off[:3] + ":" + off[3:])
    return datetime.fromisoformat(f"{day}T{clock}{off}")


def _parse_groups(section: str, set_type: str, line: str) -> list:
    out = []
    for group in section.split(","):
        toks = group.split()
        if not toks:
            continue
        m = _GROUP_RE.match(toks[0])
        if not m:
            raise ValueError(f"unparseable set group {group.strip()!r} in line: {line}")
        count = int(m.group(1))
        sides = m.group(2).split("|")
        amrap = any(s.endswith("+") for s in sides)
        reps = min(int(s.rstrip("+")) for s in sides)
        weight = rir = None
        for tok in toks[1:]:
            w, r = _WEIGHT_RE.match(tok), _RPE_RE.match(tok)
            if w:
                weight = float(w.group(1))
                if w.group(2) == "kg":
                    weight = kg_to_lb(weight)
            elif r:
                rir = 10 - float(r.group(1))
            elif _TIME_RE.match(tok):
                continue  # timed durations are not tracked
            else:
                raise ValueError(f"unparseable token {tok!r} in line: {line}")
        stype = SET_TYPE_FAILURE if amrap and set_type == SET_TYPE_STANDARD else set_type
        for _ in range(count):
            out.append(NormalizedSet(
                exercise_raw="", seq=0, set_type=stype,
                weight_lb=weight, reps=reps, rir=rir))
    return out


def _parse_exercise_line(line: str) -> tuple:
    parts = [p.strip() for p in line.split(" / ")]
    name = parts[0]
    if not name:
        raise ValueError(f"exercise line has no name: {line}")
    warm, work = [], []
    for sec in parts[1:]:
        if sec.startswith("target:"):
            continue
        if sec.startswith("warmup:"):
            warm += _parse_groups(sec[len("warmup:"):], SET_TYPE_WARMUP, line)
        else:
            work += _parse_groups(sec, SET_TYPE_STANDARD, line)
    return name, warm, work


def parse_record(record: dict) -> NormalizedSession | None:
    """One record -> session, or None if it has no completed sets.
    Raises ValueError on anything unparseable."""
    rid = record.get("id")
    lines = str(record.get("text") or "").splitlines()
    header = None
    body = []
    in_block = False
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("//"):
            continue
        if header is None:
            header = s
            in_block = s.endswith("{")
            continue
        if in_block:
            if s == "}":
                in_block = False
                continue
            body.append(s)
    if header is None:
        raise ValueError(f"record {rid}: no header line")
    fields = header.split(" / ")
    when = _parse_date(fields[0])
    dn = _DAYNAME_RE.search(header)
    dur = _DURATION_RE.search(header)
    session = NormalizedSession(
        date=when.astimezone(LOCAL_TZ).strftime("%Y-%m-%d"),
        source=SOURCE,
        workout=dn.group(1) if dn and dn.group(1) else "Workout",
        source_session_key=str(rid),
        duration_s=int(dur.group(1)) if dur else None,
    )
    for ln in body:
        name, warm, work = _parse_exercise_line(ln)
        for s in warm + work:  # warmups first within each exercise
            s.exercise_raw = name
            s.seq = len(session.sets)
            session.sets.append(s)
    return session if session.sets else None


def parse_records(records: list) -> ParsedImport:
    """Strict: raises ValueError (naming the record id) on the first bad record.
    Callers wanting per-record isolation use parse_record."""
    sessions = []
    for rec in records:
        try:
            s = parse_record(rec)
        except ValueError as e:
            raise ValueError(f"record {rec.get('id')}: {e}") from e
        if s is not None:
            sessions.append(s)
    return ParsedImport(source=SOURCE, filename="liftosaur-api", sessions=sessions)
