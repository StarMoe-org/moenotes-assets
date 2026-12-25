"""Compact music contracts: moenotes.music-metrics/1, moenotes.music-facts/1, moenotes.music-master/1.

Pure projections of the full internal ``nnnotes.music-data/2`` document (plus runtime chart records for
per-range judged-note counts).  The full internal document is still produced, validated and stored by
``updater.scores``; these three compact JSON documents are the small language-independent / sidecar
payloads published alongside it.

Transports stay uncompressed raw JSON bytes with original ``.json`` extensions: Nginx HTTP gzip
handles wire compression so browser ``arrayBuffer()`` SHA-256 checks keep working.
"""
from __future__ import annotations

import json
import math

from .publication import IntegrityError


METRICS_FORMAT = "moenotes.music-metrics/1"
FACTS_FORMAT = "moenotes.music-facts/1"
MASTER_FORMAT = "moenotes.music-master/1"
COMPACT_RECIPE = "moenotes.music-compact/1"

DIFFICULTIES = ("easy", "normal", "hard", "expert")
# Same grouping as moenotes src/lib/chart-data/catalog.ts NOTE_KINDS.
NOTE_KINDS = (
    ("tap", (1, 101)),
    ("flick", (40, 41, 42, 102)),
    ("slide", (20, 21, 22)),
    ("trace", (60, 61, 62, 63, 104, 105)),
    ("combo", (120,)),
)
# nnnotes score.is_judgement_note: op not in (0, 80, 82, 100, 103, 121, 122, 123).
NON_JUDGEMENT_OPS = frozenset((0, 80, 82, 100, 103, 121, 122, 123))
JUST_MISSION = 3
LUCK_MISSION = 2
MISSION_MEASURE = {1: "maxCombo", 2: "luckPoints", 3: "justCount"}
METRICS_SKILLS = (1, 1, 1, 1, 1)
METRICS_OVERHEAD_MS = 30_000
DEFAULT_POWER = 300_000
PLAIN_MS = 5000

PRECISION_BPM = 3
PRECISION_NPS = 4
PRECISION_SHARE = 6       # skillCoverage / rate / justRate
PRECISION_PER_MINUTE = 5
PRECISION_LUCK = 3

TEXT_FIELDS = ("title", "ruby", "phonetic", "lyricist", "composer", "arranger", "bandName")


def _finite(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _num(value, digits: int | None = None):
    """Finite number with optional decimal rounding; integral values become JSON ints (never -0.0)."""
    if value is None:
        return None
    if not _finite(value) and not isinstance(value, str):
        raise IntegrityError(f"Non-finite compact number: {value!r}")
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError) as error:
        raise IntegrityError(f"Non-numeric compact value: {value!r}") from error
    if not math.isfinite(out):
        raise IntegrityError("Non-finite compact number")
    if digits is not None:
        out = round(out, digits)
    if abs(out) < 1e15 and out == int(out):
        return int(out)
    return out


def _center(value):
    return value[0] if isinstance(value, (list, tuple)) and value else value


def _is_estimate(value) -> bool:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return False
    if not (_finite(value[0]) or _is_num_str(value[0])) or not (_finite(value[1]) or _is_num_str(value[1])):
        return False
    try:
        c, r = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return False
    return math.isfinite(c) and math.isfinite(r) and r >= 0


def _is_num_str(value) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() not in ("nan", "inf", "-inf")


def _dumps(doc) -> bytes:
    return json.dumps(doc, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def get_frame(ms) -> int:
    """ournotes-sim live/score.rs get_frame: 0 for negative ms, ceil(ms / 40) otherwise."""
    value = float(ms)
    if value < 0:
        return 0
    if value == int(value):
        return (int(value) + 39) // 40
    return math.ceil(value / 40.0)


def compute_range_judged(records, deck_ranges) -> dict[int, list[int]]:
    """Per-range judged note counts using get_frame(startMs) < get_frame(t) <= get_frame(endMs).

    ``records`` are ``deckdata.chart_record`` dicts (``scoreId`` + ``notes.op``/``notes.timeMs``).
    ``deck_ranges`` maps ``scoreId`` (int or str) to that chart's ``deck.ranges`` list (or is a sequence
    aligned with ``records``).  Non-judgement operate types are excluded exactly as in score.py.
    """
    import bisect

    result: dict[int, list[int]] = {}
    for index, record in enumerate(records or ()):
        sid = int(record["scoreId"])
        notes = record.get("notes") or {}
        times = notes.get("timeMs") or []
        ops = notes.get("op")
        if ops is not None:
            judged_times = [t for op, t in zip(ops, times) if int(op) not in NON_JUDGEMENT_OPS]
        else:
            judged_times = list(times)
        frames = sorted(get_frame(t) for t in judged_times)
        if isinstance(deck_ranges, dict):
            ranges = deck_ranges.get(sid, deck_ranges.get(str(sid), []))
        else:
            ranges = deck_ranges[index] if index < len(deck_ranges) else []
        counts = []
        for r in ranges or ():
            start = r["startMs"] if isinstance(r, dict) else r[0]
            end = r["endMs"] if isinstance(r, dict) else r[1]
            fs, fe = get_frame(start), get_frame(end)
            counts.append(bisect.bisect_right(frames, fe) - bisect.bisect_right(frames, fs))
        result[sid] = counts
    return result


def plain_kind(doc) -> int | None:
    deck = doc.get("deck") or {}
    for kind in deck.get("kinds") or ():
        if not isinstance(kind, dict):
            continue
        duration = kind.get("durationMs")
        if (kind.get("effectType") == 2000
                and not (kind.get("skillTargetIds") or [])
                and not kind.get("skillConditionGroup")
                and not kind.get("skillReleaseConditionGroup")
                and not kind.get("effectLimitCount")
                and not kind.get("effectExecuteLimitCount")
                and (PLAIN_MS if duration is None else duration) == PLAIN_MS):
            return kind.get("id")
    return None


def model_power(doc) -> float:
    deck = doc.get("deck") or {}
    power = (deck.get("model") or {}).get("power")
    try:
        p = float(power)
        if math.isfinite(p) and p > 0:
            return p
    except (TypeError, ValueError):
        pass
    return float(DEFAULT_POWER)


def bgm_length_ms(song) -> float | None:
    length = ((song.get("bgm") or {}).get("length")) or {}
    value = length.get("durationMs")
    if value is None:
        value = length.get("lengthMs")
    if value is not None and not isinstance(value, bool):
        try:
            number = float(value)
            if math.isfinite(number) and number > 0:
                return number
        except (TypeError, ValueError):
            pass
    return None


def positive_ms(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def has_nominal_stats(deck) -> bool:
    return isinstance(deck, dict) and ("expectation" in deck or "replaySeeds" in deck)


def _battle_rank1_figures(deck, kind, power):
    """chartFigures(deck, kind, power) for the default battle scenario (rank 1, Just 1, Great 0)."""
    if not isinstance(deck, dict) or not has_nominal_stats(deck):
        return None
    if deck.get("unplayable") or kind is None or not _finite(kind) or not (power > 0):
        return None
    exp = deck.get("expectation")
    ranges = deck.get("ranges")
    if not isinstance(exp, dict) or not isinstance(ranges, list):
        return None
    exp_ranges = exp.get("ranges")
    weights = exp.get("weights")
    if not isinstance(exp_ranges, list) or len(exp_ranges) != len(ranges):
        return None
    if any(not isinstance(r, dict) for r in ranges) or any(not isinstance(r, dict) for r in exp_ranges):
        return None
    if not _is_estimate(exp.get("score")):
        return None
    if not isinstance(weights, list) or kind < 0 or kind >= len(weights) or not isinstance(weights[kind], list):
        return None
    row = weights[kind]
    if not all(_is_estimate(w) for w in row):
        return None
    positions = deck.get("positions")
    if positions is not None and len(row) != positions:
        return None
    score = float(exp["score"][0])
    w_values = [float(w[0]) for w in row]
    base = score / power
    if not math.isfinite(base) or not all(math.isfinite(w) for w in w_values):
        return None
    return {"base": base, "weights": w_values, "skip": deck.get("skip")}


def _free_figures(deck, kind, power):
    """chartFigures(deck, kind, power, FREE): mean over offSeeds."""
    if not isinstance(deck, dict) or kind is None:
        return None
    seeds = deck.get("offSeeds")
    if not isinstance(seeds, list) or not seeds:
        return None
    done = []
    for seed in seeds:
        if not isinstance(seed, dict):
            return None
        w_all = seed.get("weights")
        score = seed.get("score")
        if not isinstance(w_all, list) or kind < 0 or kind >= len(w_all) or not isinstance(w_all[kind], list):
            return None
        if score is None or not _finite(score):
            return None
        done.append((float(score), [float(v) if v is not None else 0.0 for v in w_all[kind]]))
    bases = [s / power for s, _ in done]
    base = sum(bases) / len(bases)
    n = deck.get("positions")
    n = int(n) if n is not None else len(done[0][1])
    weights = [sum(w[k] if k < len(w) else 0.0 for _, w in done) / len(done) for k in range(n)]
    if not math.isfinite(base) or not all(math.isfinite(w) for w in weights):
        return None
    return {"base": base, "weights": weights, "skip": deck.get("skip")}


def _density(chart, judged) -> float | None:
    first = chart.get("firstNoteMs")
    last = chart.get("lastJudgedNoteMs")
    span = (0 if last is None else float(last)) - (0 if first is None else float(first))
    if span > 0 and judged:
        return float(judged) / (span / 1000.0)
    return None


def _mean(values):
    return sum(values) / len(values)


def _luck_points(deck, ranges) -> float | None:
    """rangeMeasures(deck) luckPoints means summed over luck-mission ranges (None without such a range)."""
    if not isinstance(deck, dict) or deck.get("unplayable"):
        return None
    luck_indices = [i for i, r in enumerate(ranges) if isinstance(r, dict) and r.get("mission") == LUCK_MISSION]
    if not luck_indices:
        return None
    values = []
    if has_nominal_stats(deck):
        exp = deck.get("expectation") or {}
        exp_ranges = exp.get("ranges") if isinstance(exp, dict) else None
        if not isinstance(exp_ranges, list) or len(exp_ranges) != len(ranges):
            return None
        for i in luck_indices:
            row = exp_ranges[i]
            v = row.get("luckPoints") if isinstance(row, dict) else None
            if _is_estimate(v):
                values.append(float(v[0]))
            elif v is not None and _finite(v):
                values.append(float(v))
            else:
                return None
    else:
        seeds = deck.get("seeds") or []
        for i in luck_indices:
            vals = []
            for s in seeds:
                sr = (s.get("ranges") or [])[i] if isinstance(s, dict) and i < len(s.get("ranges") or []) else None
                v = sr.get("luckPoints") if isinstance(sr, dict) else None
                if not _finite(v):
                    return None
                vals.append(float(v))
            if not vals:
                return None
            values.append(_mean(vals))
    return sum(values)


def _metric_row(doc, song, chart, kind, power, range_judged_by_score) -> list:
    deck = chart.get("deck")
    deck_dict = deck if isinstance(deck, dict) else None
    bgm_ms = bgm_length_ms(song)
    chart_ms = positive_ms(chart.get("musicLengthMs"))
    duration_ms = bgm_ms if bgm_ms is not None else chart_ms
    best = _battle_rank1_figures(deck, kind, power)
    free = _free_figures(deck, kind, power) or best

    rate = None
    skill_coverage = None
    per_minute = None
    if best is not None:
        w_sum = sum(best["weights"])
        n = len(best["weights"])
        mean_skill = (sum(METRICS_SKILLS[:n]) / n) if n > 0 else 0
        rate = best["base"] + mean_skill * w_sum
        if free is not None and free["base"] > 0:
            skill_coverage = sum(free["weights"]) / free["base"]
        length = bgm_ms if bgm_ms is not None else chart_ms
        if length is not None:
            per_minute = rate / ((length + METRICS_OVERHEAD_MS) / 60000.0)

    notes_obj = chart.get("notes") or {}
    judged = notes_obj.get("judged") if _finite(notes_obj.get("judged")) else None
    bpm = chart.get("bpm") or {}
    ranges = (deck_dict.get("ranges") or []) if deck_dict else []
    just_indices = [i for i, r in enumerate(ranges) if isinstance(r, dict) and r.get("mission") == JUST_MISSION]

    raw_just = deck_dict.get("justNotes") if deck_dict and not deck_dict.get("unplayable") else None
    base_just = float(raw_just) if _finite(raw_just) else None
    if base_just is None:
        just_notes_out, just_rate = None, None
    elif not just_indices:
        just_notes_out, just_rate = 0, 0
    else:
        just_notes_out = _num(base_just)
        sid = chart.get("scoreId")
        per_range = (range_judged_by_score or {}).get(int(sid)) if sid is not None else None
        if per_range is None:
            per_range = (range_judged_by_score or {}).get(str(sid)) if sid is not None else None
        just_judged = sum(per_range[i] for i in just_indices if per_range is not None and i < len(per_range))
        just_rate = min(1.0, base_just / just_judged) if just_judged > 0 else None

    diff = chart.get("difficulty")
    diff_idx = DIFFICULTIES.index(diff) if diff in DIFFICULTIES else 0
    luck = _luck_points(deck_dict, ranges)
    return [
        int(chart["scoreId"]), diff_idx, _num(duration_ms),
        _num(bpm.get("main"), PRECISION_BPM) if _finite(bpm.get("main")) else None,
        _num(bpm.get("min"), PRECISION_BPM) if _finite(bpm.get("min")) else None,
        _num(bpm.get("max"), PRECISION_BPM) if _finite(bpm.get("max")) else None,
        int(judged) if judged is not None and float(judged).is_integer() else _num(judged),
        _num(_density(chart, judged), PRECISION_NPS),
        _num(skill_coverage, PRECISION_SHARE),
        _num(rate, PRECISION_SHARE),
        _num(per_minute, PRECISION_PER_MINUTE),
        just_notes_out,
        _num(just_rate, PRECISION_SHARE),
        _num(luck, PRECISION_LUCK),
    ]


def build_music_metrics(doc: dict, range_judged_by_score=None) -> bytes:
    songs = []
    for song in sorted(doc.get("songs") or (), key=lambda s: s["id"]):
        missions = [int(m) for m in (song.get("gekisouMissions") or ()) if _finite(m)][:3]
        charts = sorted(song.get("charts") or (), key=lambda c: DIFFICULTIES.index(c["difficulty"]) if c.get("difficulty") in DIFFICULTIES else 99)
        rows = [_metric_row(doc, song, c, plain_kind(doc), model_power(doc), range_judged_by_score) for c in charts]
        songs.append([int(song["id"]), missions, rows])
    out = {"format": METRICS_FORMAT, "songs": songs}
    validate_music_metrics(out)
    return _dumps(out)


def _bonus_key(ranges) -> tuple:
    return tuple(tuple(r.get("rankBonusPercents") or ()) for r in ranges)


def build_music_facts(doc: dict, range_judged_by_score=None) -> bytes:
    deck_doc = doc.get("deck") or {}
    power = model_power(doc)
    pk = plain_kind(doc)
    pk_idx = int(pk) if pk is not None else 0
    power_out = _num(power)

    bonus: list = []
    bonus_map: dict = {}

    def bonus_index(ranges) -> int:
        key = _bonus_key(ranges)
        if key not in bonus_map:
            bonus_map[key] = len(bonus)
            bonus.append([[_num(v) for v in row] for row in key])
        return bonus_map[key]

    songs_out = []
    for song in sorted(doc.get("songs") or (), key=lambda s: s["id"]):
        song_bonus_idx = None
        charts_out = []
        ordered = sorted(song.get("charts") or (),
                         key=lambda c: DIFFICULTIES.index(c["difficulty"]) if c.get("difficulty") in DIFFICULTIES else 99)
        for chart in ordered:
            dk = chart.get("deck") if isinstance(chart.get("deck"), dict) else {}
            ranges = dk.get("ranges") or []
            bi = bonus_index(ranges)
            if song_bonus_idx is None:
                song_bonus_idx = bi
            bpm = chart.get("bpm") or {}
            notes = chart.get("notes") or {}
            by_op = notes.get("byOperateType") or {}
            kinds5 = [sum(int(by_op.get(str(op)) or 0) for op in ops) for _, ops in NOTE_KINDS]
            events = dk.get("events") or []
            positions_ev = [e[0] for e in events]
            event_pos = None if all(p == i for i, p in enumerate(positions_ev)) else [_num(p) for p in positions_ev]
            deck_meta = [
                int(dk.get("positions") or 0),
                _num(dk.get("skip")),
                _num(dk.get("justNotes")) if dk.get("justNotes") is not None else None,
                dk.get("unplayable"),
                event_pos,
                len(ranges),
                bi,
            ]
            exp_src = dk.get("expectation") if isinstance(dk.get("expectation"), dict) else None
            if exp_src is not None:
                sc = exp_src.get("score") or [0, 0]
                score_est = [_num(sc[0]), _num(sc[1])]
                sp_c = _num(_center(exp_src.get("scorePerfect")))
                weights_all = exp_src.get("weights") or []
                weights_row = weights_all[pk_idx] if len(weights_all) > pk_idx and weights_all[pk_idx] is not None else []
                wp_c = [_num(_center(w)) for w in weights_row]
                range_rows = []
                for r in exp_src.get("ranges") or ():
                    luck = r.get("luckPoints")
                    luck_est = [_num(_center(luck)), _num(luck[1])] if isinstance(luck, (list, tuple)) and len(luck) >= 2 else [_num(_center(luck)), 0]
                    range_rows.append([
                        _num(_center(r.get("rangeScore"))),
                        _num(_center(r.get("rangeScorePerfect"))),
                        _num(_center(r.get("rankBonus"))),
                        _num(_center(r.get("rankBonusPerfect"))),
                        _num(_center(r.get("maxCombo"))),
                        _num(_center(r.get("justCount"))),
                        luck_est,
                    ])
                rw_all = exp_src.get("rangeWeights")
                rw_p = ([[_num(_center(v)) for v in row] for row in rw_all[pk_idx]]
                        if rw_all and len(rw_all) > pk_idx and rw_all[pk_idx] is not None else None)
                exp_row = [score_est, sp_c, wp_c, range_rows, rw_p]
            else:
                exp_row = None

            off_seeds = dk.get("offSeeds") or []
            if off_seeds:
                os0 = off_seeds[0]
                w_all = os0.get("weights") or []
                off_w = [_num(v) for v in w_all[pk_idx]] if len(w_all) > pk_idx and w_all[pk_idx] is not None else []
                off_row = [_num(os0.get("score")), off_w]
            else:
                off_row = None

            diff = chart.get("difficulty")
            diff_idx = DIFFICULTIES.index(diff) if diff in DIFFICULTIES else 0
            judged = notes.get("judged")
            charts_out.append([
                int(chart["scoreId"]), diff_idx,
                _num(chart.get("level")), _num(chart.get("displayLevel")),
                int(judged) if judged is not None and _finite(judged) and float(judged).is_integer() else (_num(judged) if judged is not None else None),
                kinds5,
                [_num(bpm.get("main")), _num(bpm.get("min")), _num(bpm.get("max"))],
                [[_num(ch.get("timeMs")), _num(ch.get("bpm"))] for ch in (bpm.get("changes") or ())],
                _num(chart.get("firstNoteMs")), _num(chart.get("lastJudgedNoteMs")),
                _num(chart.get("lastNoteMs")), _num(chart.get("musicLengthMs")),
                [_num(x) for x in (chart.get("skillEventsMs") or ())],
                [[_num(a), _num(b)] for a, b in (chart.get("fevers") or ())],
                deck_meta, exp_row, off_row,
            ])
        if song_bonus_idx is None:
            song_bonus_idx = bonus_index([])
        missions = [_num(m) for m in (song.get("gekisouMissions") or ())][:3]
        band_ids = [int(b) for b in (song.get("bandIds") or ())]
        songs_out.append([
            int(song["id"]), _num(bgm_length_ms(song)), band_ids, _num(song.get("musicType")),
            song_bonus_idx, missions, song.get("jacket"), charts_out,
        ])

    if not bonus:
        bonus.append([])

    p = doc.get("provenance") or {}
    prov = {}
    deck_p = {k: p["deck"][k] for k in ("name", "source") if isinstance(p.get("deck"), dict) and k in p["deck"]}
    exp_p = {k: p["exporter"][k] for k in ("name", "version") if isinstance(p.get("exporter"), dict) and k in p["exporter"]}
    if deck_p:
        prov["deck"] = deck_p
    if exp_p:
        prov["exporter"] = exp_p

    out = {
        "format": FACTS_FORMAT,
        "power": power_out,
        "plainKind": pk_idx,
        "bonus": bonus,
        "provenance": prov,
        "songs": songs_out,
    }
    validate_music_facts(out)
    return _dumps(out)


def build_music_master(doc: dict) -> bytes:
    cat = doc.get("gekisouCatalog") or {}

    def pick(rows, fields):
        return [{k: row.get(k) for k in fields} for row in (rows or ())]

    songs = []
    for s in sorted(doc.get("songs") or (), key=lambda x: x["id"]):
        row = {"id": int(s["id"])}
        for field in TEXT_FIELDS:
            row[field] = s.get(field)
        row["scoreRanks"] = s.get("scoreRanks") or []
        songs.append(row)
    out = {
        "format": MASTER_FORMAT,
        "songs": songs,
        "bands": pick(doc.get("bands"), ("id", "name", "mainColor")),
        "characters": pick(doc.get("characters"), ("id", "name", "mainColor")),
        "gekisouCatalog": {
            "skills": pick(cat.get("skills"), ("id", "mission", "maxLevel", "name")),
            "supportSkills": pick(cat.get("supportSkills"), ("id", "mission", "maxLevel", "name")),
            "members": pick(cat.get("members"), ("id", "name", "subtitle")),
            "snaps": pick(cat.get("snaps"), ("id", "name", "subtitle")),
        },
    }
    validate_music_master(out)
    return _dumps(out)


# ---------------------------------------------------------------- validators


def _parse(data):
    if isinstance(data, (bytes, bytearray)):
        data = bytes(data).decode("utf-8")
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except ValueError as error:
            raise IntegrityError("Compact music JSON is not valid JSON") from error
    if not isinstance(data, dict):
        raise IntegrityError("Compact music document must be an object")
    return data


def _require(cond, message="Invalid compact music contract"):
    if not cond:
        raise IntegrityError(message)


def _num_ok(v) -> bool:
    return _finite(v)


def _num_or_null(v) -> bool:
    return v is None or _finite(v)


def _int_or_null(v) -> bool:
    return v is None or (type(v) is int)


def validate_music_metrics(data) -> bool:
    doc = _parse(data)
    _require(doc.get("format") == METRICS_FORMAT, "Wrong music-metrics format")
    songs = doc.get("songs")
    _require(isinstance(songs, list), "music-metrics songs must be a list")
    seen_songs, seen_scores = set(), set()
    for s in songs:
        _require(isinstance(s, list) and len(s) == 3, "music-metrics song tuple must have 3 slots")
        mid, missions, rows = s
        _require(type(mid) is int and mid > 0 and mid not in seen_songs, "Invalid or duplicate musicId")
        seen_songs.add(mid)
        _require(isinstance(missions, list) and len(missions) <= 3 and all(type(m) is int for m in missions))
        _require(isinstance(rows, list), "music-metrics rows must be a list")
        for r in rows:
            _require(isinstance(r, list) and len(r) == 14, "ChartMetricRow must have 14 slots")
            _require(type(r[0]) is int and r[0] > 0 and r[0] not in seen_scores, "Invalid or duplicate scoreId")
            seen_scores.add(r[0])
            _require(type(r[1]) is int and r[1] in (0, 1, 2, 3), "Invalid diffIdx")
            _require(r[2] is None or (type(r[2]) in (int, float) and r[2] > 0 and _num_ok(r[2])), "Invalid durationMs")
            for idx in (3, 4, 5, 7, 8, 9, 10, 13):
                _require(_num_or_null(r[idx]), f"Non-finite metric slot {idx}")
            _require(_int_or_null(r[6]), "Invalid notes slot")
            _require(_int_or_null(r[11]), "Invalid justNotes slot")
            _require(r[12] is None or (_num_ok(r[12]) and 0 <= r[12] <= 1), "Invalid justRate")
    return True


def validate_music_facts(data) -> bool:
    doc = _parse(data)
    _require(doc.get("format") == FACTS_FORMAT, "Wrong music-facts format")
    _require(_num_ok(doc.get("power")) and doc["power"] > 0, "Invalid facts power")
    pk = doc.get("plainKind")
    _require(type(pk) is int and pk >= 0, "Invalid plainKind")
    bonus = doc.get("bonus")
    _require(isinstance(bonus, list) and len(bonus) > 0, "Invalid bonus dictionary")
    for combo in bonus:
        _require(isinstance(combo, list) and all(isinstance(row, list) and all(_num_ok(x) for x in row) for row in combo),
                 "Invalid bonus combination")
    songs = doc.get("songs")
    _require(isinstance(songs, list), "facts songs must be a list")
    seen_scores = set()
    for s in songs:
        _require(isinstance(s, list) and len(s) == 8, "SongFactRow must have 8 slots")
        _require(type(s[0]) is int and s[0] > 0)
        _require(_num_or_null(s[1]))
        _require(isinstance(s[2], list) and all(type(b) is int for b in s[2]))
        _require(_int_or_null(s[3]))
        _require(type(s[4]) is int and 0 <= s[4] < len(bonus))
        _require(isinstance(s[5], list) and len(s[5]) <= 3 and all(_num_ok(m) for m in s[5]))
        _require(s[6] is None or isinstance(s[6], str))
        _require(isinstance(s[7], list), "facts charts must be a list")
        for c in s[7]:
            _require(isinstance(c, list) and len(c) == 17, "ChartFactRow must have 17 slots")
            _require(type(c[0]) is int and c[0] > 0 and c[0] not in seen_scores, "Invalid or duplicate scoreId")
            seen_scores.add(c[0])
            _require(type(c[1]) is int and c[1] in (0, 1, 2, 3))
            for idx in (2, 3, 8, 9, 10, 11):
                _require(_num_or_null(c[idx]), f"Non-finite chart fact slot {idx}")
            _require(c[4] is None or _int_or_null(c[4]), "Invalid judgedNotes")
            _require(isinstance(c[5], list) and len(c[5]) == 5 and all(_num_ok(x) for x in c[5]), "Invalid kinds5")
            _require(isinstance(c[6], list) and len(c[6]) == 3 and all(_num_or_null(x) for x in c[6]), "Invalid bpm tuple")
            _require(isinstance(c[7], list) and all(isinstance(x, list) and len(x) == 2 and all(_num_ok(v) for v in x) for x in c[7]),
                     "Invalid bpmChanges")
            _require(isinstance(c[12], list) and all(_num_ok(x) for x in c[12]))
            _require(isinstance(c[13], list) and all(isinstance(x, list) and len(x) == 2 and all(_num_ok(v) for v in x) for x in c[13]))
            dm = c[14]
            _require(isinstance(dm, list) and len(dm) == 7, "deckMeta must have 7 slots")
            positions, skip, just_notes, unplayable, event_pos, range_count, bi = dm
            _require(type(positions) is int and positions >= 0)
            _require(_num_or_null(skip))
            _require(_num_or_null(just_notes))
            _require(unplayable is None or isinstance(unplayable, str))
            _require(event_pos is None or (isinstance(event_pos, list) and all(type(p) is int for p in event_pos)))
            _require(type(range_count) is int and range_count >= 0)
            _require(type(bi) is int and 0 <= bi < len(bonus) and range_count <= len(bonus[bi]))

            exp = c[15]
            if exp is not None:
                _require(isinstance(exp, list) and len(exp) == 5, "exp must be null or a 5-slot tuple")
                sc, sp_c, wp_c, range_rows, rw_p = exp
                _require(isinstance(sc, list) and len(sc) == 2 and all(_num_ok(x) for x in sc) and sc[1] >= 0,
                         "Invalid scoreEst [center, radius]")
                _require(_num_ok(sp_c), "Invalid scorePerfect center")
                _require(isinstance(wp_c, list) and len(wp_c) == positions and all(_num_ok(x) for x in wp_c),
                         "weightsPlainC length must match positions")
                _require(isinstance(range_rows, list) and len(range_rows) == range_count,
                         "rangeRows length must match rangeCount")
                for rr in range_rows:
                    _require(isinstance(rr, list) and len(rr) == 7, "rangeRow must have 7 slots")
                    for x in rr[:4]:
                        _require(_num_ok(x))
                    _require(_num_ok(rr[4]) and _num_ok(rr[5]))
                    luck = rr[6]
                    _require(isinstance(luck, list) and len(luck) == 2 and all(_num_ok(x) for x in luck) and luck[1] >= 0,
                             "luckEst must keep [mean, radius] with radius >= 0")
                if rw_p is not None:
                    _require(isinstance(rw_p, list) and len(rw_p) == positions
                             and all(isinstance(row, list) and len(row) == range_count and all(_num_ok(v) for v in row) for row in rw_p),
                             "Invalid rwPlainC dimensions")

            off = c[16]
            if off is not None:
                _require(isinstance(off, list) and len(off) == 2 and _num_ok(off[0])
                         and isinstance(off[1], list) and all(_num_ok(w) for w in off[1]), "Invalid off tuple")
    return True


def validate_music_master(data) -> bool:
    doc = _parse(data)
    _require(doc.get("format") == MASTER_FORMAT, "Wrong music-master format")
    _require(isinstance(doc.get("songs"), list) and all(isinstance(s, dict) and type(s.get("id")) is int for s in doc["songs"]))
    for key in ("bands", "characters"):
        _require(isinstance(doc.get(key), list) and all(isinstance(x, dict) and "id" in x and "name" in x for x in doc[key]))
    cat = doc.get("gekisouCatalog")
    _require(isinstance(cat, dict))
    for key in ("skills", "supportSkills"):
        rows = cat.get(key)
        _require(isinstance(rows, list) and all(isinstance(r, dict) and set(r) <= {"id", "mission", "maxLevel", "name"} for r in rows),
                 "gekisouCatalog skills must be slim")
    for key in ("members", "snaps"):
        rows = cat.get(key)
        _require(isinstance(rows, list) and all(isinstance(r, dict) and set(r) <= {"id", "name", "subtitle"} for r in rows),
                 "gekisouCatalog cards must be slim")
    return True


VALIDATORS = {
    "metrics": validate_music_metrics,
    "facts": validate_music_facts,
    "master": validate_music_master,
}
