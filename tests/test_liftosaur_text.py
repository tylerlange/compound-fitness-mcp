"""Liftohistory text adapter. All fixtures are fictional."""
import pytest

from strength_coach.adapters import liftosaur_json, liftosaur_text
from strength_coach.models import kg_to_lb

HDR = '2026-02-28T10:45:30Z / program: "Demo" / dayName: "Push Day" / week: 1 / dayInWeek: 5 / duration: 1235s / exercises: {'


def rec(body, hdr=HDR, rid=111):
    return {"id": rid, "text": f"{hdr}\n{body}\n}}"}


def one(body, **kw):
    out = liftosaur_text.parse_records([rec(body, **kw)]).sessions
    assert len(out) == 1
    return out[0]


def test_full_notation():
    text = (
        "// Felt strong\n" + HDR + "\n"
        "  // exercise note\n"
        "  Bench Press, Barbell / 3x8 185lb @7, 1x6+ 185lb @9 / warmup: 1x10 95lb, 1x5 135lb / target: 3x8-12 185lb @8 90s\n"
        "  OHP / 3x10 95lb / target: 3x10 95lb 60s\n"
        "  Pull Ups / 3x8|7 0lb / target: 3x10 0lb 60s\n"
        "  Wall Sit / 2x1 0kg 60s, 1x1 0kg 52s / target: 3x1 0kg 60s|45s\n"
        "}")
    s = liftosaur_text.parse_records([{"id": 7, "text": text}]).sessions[0]
    assert (s.source, s.source_session_key, s.workout, s.duration_s) == (
        "liftosaur", "7", "Push Day", 1235)
    bench = [x for x in s.sets if x.exercise_raw == "Bench Press, Barbell"]
    assert [x.set_type for x in bench] == [
        "warmup", "warmup", "standard", "standard", "standard", "failure"]
    assert [x.weight_lb for x in bench] == [95, 135, 185, 185, 185, 185]
    assert [x.reps for x in bench] == [10, 5, 8, 8, 8, 6]
    assert [x.rir for x in bench] == [None, None, 3, 3, 3, 1]
    assert [x.seq for x in s.sets] == list(range(len(s.sets)))
    assert len([x for x in s.sets if x.exercise_raw == "OHP"]) == 3
    assert all(x.reps == 7 for x in s.sets if x.exercise_raw == "Pull Ups")
    assert len([x for x in s.sets if x.exercise_raw == "Wall Sit"]) == 3  # timed ignored


def test_target_ignored_and_kg_converted():
    s = one("  Squat / 2x5 100kg @8.5 / target: 5x5 999lb")
    assert len(s.sets) == 2
    assert s.sets[0].weight_lb == kg_to_lb(100)
    assert s.sets[0].rir == 1.5


def test_logged_rpe_plus_and_bare_equal():
    s = one("  Row / 1x5 100lb @8+, 1x5 100lb @8")
    assert [x.rir for x in s.sets] == [2, 2]


def test_no_weight_set():
    s = one("  Pull Up / 4x5")
    assert len(s.sets) == 4 and s.sets[0].weight_lb is None


def test_exercise_without_completed_sets_contributes_nothing():
    s = one("  A / 1x5 10lb\n  B / target: 3x5 10lb")
    assert {x.exercise_raw for x in s.sets} == {"A"}


def test_space_separated_date_form():
    text = ('2026-04-02 14:20:00 +00:00 / program: "Demo" / dayName: "Day B" / week: 1 / '
            'dayInWeek: 2 / duration: 1800s / exercises: {\n'
            '  Chest Fly, Cable / 3x12 40lb / warmup: 1x5 20lb / target: 3x12 40lb\n'
            '  Pull Up / 3x6 0lb / target: 3x6\n}')
    s = liftosaur_text.parse_records([{"id": 1, "text": text}]).sessions[0]
    assert s.date == "2026-04-02"
    assert len(s.sets) == 7


def test_default_zone_is_utc():
    s = one("  A / 1x5 10lb", hdr='2026-02-28T23:30:00Z / dayName: "D" / exercises: {')
    assert s.date == "2026-02-28"


@pytest.mark.parametrize("hdr,expected", [
    ("2026-02-28T14:59:59Z", "2026-02-28"),   # 23:59:59 local
    ("2026-02-28T15:00:00Z", "2026-03-01"),   # local midnight, UTC date a day behind
])
def test_local_zone_date(monkeypatch, hdr, expected):
    from zoneinfo import ZoneInfo
    monkeypatch.setattr(liftosaur_text, "LOCAL_TZ", ZoneInfo("Asia/Tokyo"))
    s = one("  A / 1x5 10lb", hdr=hdr + ' / dayName: "D" / duration: 1s / exercises: {')
    assert s.date == expected


def test_empty_workout_skipped():
    r = {"id": 5, "text": '2026-02-28T10:00:00Z / program: "P" / dayName: "D" / duration: 0s / exercises: {\n}'}
    assert liftosaur_text.parse_records([r]).sessions == []


def test_upsert_key_matches_json_adapter(tmp_path):
    import json
    p = tmp_path / "x.json"
    p.write_text(json.dumps({"history": [{
        "id": 424242, "date": "2026-02-28T10:45:30Z", "dayName": "Push Day",
        "entries": [{"exercise": {"name": "Bench Press"}, "sets": [
            {"completedReps": 5, "completedWeight": {"value": 100, "unit": "lb"}}]}]}]}))
    j = liftosaur_json.parse(str(p)).sessions[0]
    t = one("  Bench Press / 1x5 100lb", rid=424242)
    assert (t.source, t.source_session_key, t.date, t.workout) == (
        j.source, j.source_session_key, j.date, j.workout)


@pytest.mark.parametrize("line", [
    "  Bench / threexfive 100lb",
    "  Bench / 3x5 100stone",
    "  Bench / 3x5 100lb @@",
])
def test_unparseable_raises_with_line(line):
    with pytest.raises(ValueError) as e:
        liftosaur_text.parse_records([rec(line)])
    assert "Bench" in str(e.value) and "111" in str(e.value)


def test_bad_date_raises():
    with pytest.raises(ValueError):
        liftosaur_text.parse_records([{"id": 1, "text": "yesterday / exercises: {\n}"}])
