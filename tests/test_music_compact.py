"""Tests for compact music contracts, range-judged computation and CAS music site bundles."""
import gzip
import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tests.test_music_site import LANGUAGE, snapshot
from updater import music_site, site
from updater.music_compact import (
    COMPACT_RECIPE,
    FACTS_FORMAT,
    MASTER_FORMAT,
    METRICS_FORMAT,
    build_music_facts,
    build_music_master,
    build_music_metrics,
    compute_range_judged,
    validate_music_facts,
    validate_music_master,
    validate_music_metrics,
)
from updater.publication import IntegrityError, Publication, digest, encode, object_key
from updater.scores import JSON, ScorePublication, ScoreUpdater
from updater.storage import LocalStore


SAMPLE_ROOT = Path("D:/Python_Project/moenotes-assets/artifacts/score-check")
DIFF = ["easy", "normal", "hard", "expert"]


def synthetic_doc():
    kinds = [
        {"id": 0, "effectType": 2004, "durationMs": 5000, "skillConditionGroup": 0},
        {"id": 1, "effectType": 2000, "durationMs": 5000, "skillConditionGroup": 0, "skillTargetIds": []},
        {"id": 2, "effectType": 2000, "durationMs": 5000, "skillConditionGroup": 15},
    ]
    # plainKind is kind id 1 (non-zero on purpose) with effectType 2000, no targets/conditions, 5000 ms.
    bonus_percents = [[250, 190, 160, 100, 100]] * 3

    def chart(sid, diff, missions, luck_mean, just_notes, unplayable=None):
        ranges = []
        for i, m in enumerate(missions):
            ranges.append({
                "index": i, "mission": m, "startMs": 1000 + i * 10000, "endMs": 9000 + i * 10000,
                "rankBonusPercent": bonus_percents[i][0], "rankBonusPercents": bonus_percents[i],
            })
        exp_ranges = []
        for i in range(3):
            lp = [luck_mean[i], 1.5] if missions[i] == 2 else [0, 0]
            exp_ranges.append({
                "rangeScore": [1000.0, 0.25], "rangeScorePerfect": [900.0, 0.5],
                "rankBonus": [100.0, 0.0], "rankBonusPerfect": [90.0, 0.0],
                "maxCombo": 50, "justCount": 48 if missions[i] == 3 else 0,
                "luckPoints": lp, "lotResults": [[0, 0]] * 4,
            })
        expectation = None if unplayable else {
            "score": [20000.0, 12.0], "scorePerfect": [19000.0, 3.0],
            "weights": [[0.01 * (k + 1)] * 4 for k in range(7)],
            "rangeWeights": [[[0.001 * (k + 1 + j) for j in range(3)] for k in range(4)] for _ in range(7)],
            "ranges": exp_ranges, "check": {"x": 1}, "rankCheck": {"y": 2}, "lotResults": None,
        }
        off_weights = [[round(0.1 * (k + 1) * (kind + 1), 6) for k in range(4)] for kind in range(7)]
        deck = dict(
            convertedNoteCount=200, skip=1.5 if not unplayable else None, positions=4,
            ranges=ranges, events=[[0, 1100], [1, 2100]], justNotes=just_notes,
            expectation=expectation, replaySeeds=[0], offSeeds=[{"seed": 0, "score": 5000, "weights": off_weights, "check": {}}],
            unplayable=unplayable, gekisouAptitude=None,
        )
        return {
            "scoreId": sid, "difficulty": diff, "level": 20, "displayLevel": 20.5,
            "notes": {"judged": 200, "total": 210, "byOperateType": {"1": 100, "40": 20, "20": 30, "60": 10, "120": 40}},
            "bpm": {"main": 180.12345, "min": 150.0, "max": 200.0, "changes": [{"timeMs": 0, "bpm": 180.12345}]},
            "firstNoteMs": 1000, "lastJudgedNoteMs": 51000, "lastNoteMs": 51200, "musicLengthMs": 52000,
            "skillEventsMs": [1100, 2100], "fevers": [[1000, 9000], [11000, 19000]], "asset": {"key": "k", "sha256": "0" * 64},
            "deck": deck,
        }

    song = dict(
        id=101, title={"ja": "タイトル", "zh-Hans": "标题"}, ruby=None, phonetic=None, lyricist=None, composer=None,
        arranger=None, bandName={"ja": "バンド"}, bandIds=[1], musicType=1, gekisouMissions=[3, 2, 1],
        jacket="cover", bgm=dict(length=dict(durationMs=100000, lengthMs=99000)),
        scoreRanks=[{"rank": "C", "requiredScore": 100, "battleRequiredScore": 120}],
        charts=[chart(10101, "easy", [3, 2, 1], [10.0, 20.0, 0], 30), chart(10103, "expert", [3, 1, 3], [0, 0, 0], 50)],
        master={"MasterLiveMusic": {}},
    )
    song2 = dict(song, id=102, gekisouMissions=[1, 1, 1],
                 charts=[chart(10201, "easy", [1, 1, 1], [0, 0, 0], 0)])
    return {
        "format": "nnnotes.music-data/2", "songs": [song, song2],
        "provenance": {"region": "tw", "deck": {"name": "ournotes-deck", "source": "https://example.test", "commit": "c" * 40},
                       "exporter": {"name": "nnnotes", "version": "0.2.7"}, "client": {"versionName": "1"}},
        "deck": {"model": {"power": 300000}, "kinds": kinds, "gekisouAptitude": None},
        "bands": [{"id": 1, "name": {"ja": "バンド"}, "mainColor": "#ff0000", "subColor": "#00ff00"}],
        "characters": [{"id": 1, "bandId": 1, "name": {"ja": "キャラ"}, "mainColor": "#112233"}],
        "gekisouCatalog": {
            "skills": [{"id": 1, "mission": 1, "maxLevel": 5, "name": {"ja": "スキル"}, "description": {"ja": "説明"}}],
            "supportSkills": [{"id": 2, "mission": 2, "maxLevel": 5, "name": {"ja": "サポ"}, "description": {"ja": "説明"}}],
            "members": [{"id": 3, "characterId": 1, "name": {"ja": "カード"}, "subtitle": {"ja": "副題"}, "rarity": 4}],
            "snaps": [{"id": 4, "name": {"ja": "スナップ"}, "subtitle": {"ja": "副題"}, "rarity": 4}],
        },
    }


class CompactContractTests(unittest.TestCase):
    def test_compute_range_judged_frame_and_operate_rules(self):
        # Frame rule: ms<0 -> 0 else (ms+39)//40. Window (fs, fe].
        # [0, 80] -> fs=0, fe=2: 40(f1), 80(f2), 79(f2), 60(f2) in; 81(f3) and -1(f0) out.
        # [39, 80] -> fs=1, fe=2: t=40 also has frame 1 so excluded by strict fs < tf.
        records = [{
            "scoreId": 11,
            "notes": {
                "op": [1, 1, 1, 1, 0, 80, 82, 100, 103, 121, 122, 123, 20, 40],
                "timeMs": [40, 80, 81, -1, 50, 50, 50, 50, 50, 50, 50, 50, 79, 60],
            },
        }]
        ranges = [{"startMs": 0, "endMs": 80}, {"startMs": 39, "endMs": 80}, [81, 120]]
        out = compute_range_judged(records, {"11": ranges})
        self.assertEqual(out, {11: [4, 3, 0]})

    def test_synthetic_projection_and_invariants(self):
        doc = synthetic_doc()
        doc["songs"][0]["charts"][0]["deck"]["unplayable"] = None
        # rangeJudged per chart for compute: craft deterministic arrays
        rj = {10101: [100, 90, 120], 10103: [200, 10, 150], 10201: [50, 60, 70]}
        m_raw = build_music_metrics(doc, rj)
        f_raw = build_music_facts(doc, rj)
        mm_raw = build_music_master(doc)
        self.assertTrue(validate_music_metrics(m_raw))
        self.assertTrue(validate_music_facts(f_raw))
        self.assertTrue(validate_music_master(mm_raw))

        m = json.loads(m_raw)
        self.assertEqual(m["format"], METRICS_FORMAT)
        rows = m["songs"][0][2]
        self.assertEqual([r[0] for r in rows], [10101, 10103])  # easy before expert
        r0 = rows[0]
        # Chart 10101: missions [3,2,1] -> Just range idx 0 judged 100; justNotes=30 -> justRate 0.3
        self.assertEqual(r0[11], 30)
        self.assertAlmostEqual(r0[12], 0.3, places=6)
        # Chart 10103: missions [3,1,3] -> Just ranges idx 0 & 2 -> justJudged 200+150=350, justNotes=50 -> 50/350
        self.assertAlmostEqual(rows[1][12], round(min(1.0, 50 / 350), 6), places=6)
        # Song 10201 has no mission 3 and no mission 2 -> justNotes=0, justRate=0, luckPoints=None (never 0!)
        r102 = m["songs"][1][2][0]
        self.assertEqual(r102[11], 0)
        self.assertEqual(r102[12], 0)
        self.assertIsNone(r102[13])
        self.assertIsNotNone(r0[13])

        # Even if raw deck.justNotes > 0, without any mission==3 Just range, metrics.ts emits justNotes=0 and justRate=0
        doc_no_just_range = deepcopy(doc)
        doc_no_just_range["songs"][1]["charts"][0]["deck"]["justNotes"] = 25
        m_no_just = json.loads(build_music_metrics(doc_no_just_range, rj))
        self.assertEqual(m_no_just["songs"][1][2][0][11], 0)
        self.assertEqual(m_no_just["songs"][1][2][0][12], 0)
        # durationMs prefers bgm durationMs (100000) over lengthMs (99000) and musicLengthMs (52000).
        self.assertEqual(r0[2], 100000)
        self.assertEqual(r0[3], 180.123)  # bpm 3 decimals, integer-valued min 150 -> int
        self.assertEqual(r0[4], 150)
        # kinds5 sums: tap 100, flick 20, slide 30, trace 10, combo 40
        f = json.loads(f_raw)
        self.assertEqual(f["format"], FACTS_FORMAT)
        self.assertEqual(f["plainKind"], 1)  # non-zero plainKind resolved from deck.kinds rules
        c0 = f["songs"][0][7][0]
        self.assertEqual(c0[5], [100, 20, 30, 10, 40])
        self.assertEqual(len(c0), 17)
        dm, exp, off = c0[14], c0[15], c0[16]
        self.assertEqual(len(dm), 7)
        self.assertEqual(dm[4], None)  # eventPos identity [0,1] -> null
        # weightsPlainC comes from weights[1] (plainKind=1), not weights[0]
        self.assertEqual(exp[2], [0.02] * 4)
        self.assertEqual(len(exp[4][0]), 3)
        self.assertAlmostEqual(exp[4][0][0], 0.001)
        # score [c, r] and luckEst [mean, radius] keep full pairs
        self.assertEqual(exp[0], [20000, 12])
        luck_range_row = exp[3][1]  # mission 2 is range index 1 for [3,2,1]
        self.assertEqual(luck_range_row[6], [20, 1.5])
        self.assertEqual(off[1], [0.2, 0.4, 0.6, 0.8])  # offSeeds weights[1]
        # Stripped heavy/dead keys never appear anywhere in serialized compact bytes
        for needle in (b"gekisouAptitude", b"lotResults", b"replaySeeds", b"byOperateType", b'"master"', b"description", b'"check"'):
            self.assertNotIn(needle, f_raw + mm_raw)

        mm = json.loads(mm_raw)
        self.assertEqual(mm["format"], MASTER_FORMAT)
        self.assertEqual(set(mm["gekisouCatalog"]["skills"][0]), {"id", "mission", "maxLevel", "name"})
        self.assertEqual(set(mm["gekisouCatalog"]["members"][0]), {"id", "name", "subtitle"})
        self.assertEqual(set(mm["bands"][0]), {"id", "name", "mainColor"})

    def test_validators_reject_corrupt_contracts(self):
        doc = synthetic_doc()
        rj = {10101: [100, 90, 120], 10103: [200, 10, 150], 10201: [50, 60, 70]}
        m = json.loads(build_music_metrics(doc, rj))
        f = json.loads(build_music_facts(doc, rj))
        mm = json.loads(build_music_master(doc))

        bad_m = deepcopy(m)
        bad_m["songs"][0][2][0].pop()
        with self.assertRaises(IntegrityError):
            validate_music_metrics(bad_m)
        bad_m2 = deepcopy(m)
        bad_m2["songs"][0][2][0][12] = 1.5
        with self.assertRaises(IntegrityError):
            validate_music_metrics(bad_m2)

        bad_f = deepcopy(f)
        bad_f["songs"][0][7][0][15][0][1] = -0.1
        with self.assertRaises(IntegrityError):
            validate_music_facts(bad_f)
        bad_f2 = deepcopy(f)
        bad_f2["songs"][0][7][0][15][3][1][6][1] = -1
        with self.assertRaises(IntegrityError):
            validate_music_facts(bad_f2)
        bad_f3 = deepcopy(f)
        bad_f3["songs"][0][7][0][14][6] = 999
        with self.assertRaises(IntegrityError):
            validate_music_facts(bad_f3)

        bad_mm = deepcopy(mm)
        bad_mm["gekisouCatalog"]["skills"][0]["description"] = {"ja": "x"}
        with self.assertRaises(IntegrityError):
            validate_music_master(bad_mm)

    @unittest.skipUnless((SAMPLE_ROOT / "replay-ref" / "music-data.json").is_file(), "Local real sample not present")
    def test_real_sample_sizes_and_fields(self):
        root = SAMPLE_ROOT
        raw_doc = (root / "replay-ref" / "music-data.json").read_bytes()
        doc = json.loads(raw_doc)
        deck_dirs = list((root / "replay-ref" / "replay").iterdir())
        deck_data = json.loads((deck_dirs[0] / "deck-data.json").read_bytes())
        records = deck_data["charts"]
        deck_ranges = {c["scoreId"]: c["deck"]["ranges"] for s in doc["songs"] for c in s["charts"]}
        rj = compute_range_judged(records, deck_ranges)

        m_raw = build_music_metrics(doc, rj)
        f_raw = build_music_facts(doc, rj)
        self.assertLess(len(m_raw), 50_000)
        self.assertLess(len(gzip.compress(m_raw, compresslevel=6)), 15_000)
        self.assertLess(len(f_raw), 300_000)
        self.assertLess(len(gzip.compress(f_raw, compresslevel=6)), 80_000)

        m = json.loads(m_raw)
        f = json.loads(f_raw)
        m_rows = {r[0]: (s, r) for s in m["songs"] for r in s[2]}
        f_rows = {c[0]: c for s in f["songs"] for c in s[7]}
        pk = f["plainKind"]
        nonzero_luck_radius_checked = False
        nonzero_score_radius_checked = False
        just_checked = 0
        for song in doc["songs"]:
            for chart in song["charts"]:
                sid = chart["scoreId"]
                dk = chart["deck"]
                mr = m_rows[sid][1]
                fc = f_rows[sid]
                # Just notes / justRate consistency with compute_range_judged
                just_indices = [i for i, r in enumerate(dk["ranges"]) if r["mission"] == 3]
                if just_indices and mr[11] is not None:
                    jjudged = sum(rj[sid][i] for i in just_indices)
                    expected_jr = round(min(1.0, dk["justNotes"] / jjudged), 6) if jjudged > 0 else None
                    self.assertEqual(mr[12], expected_jr)
                    just_checked += 1
                # luckPoints None iff no mission 2 range or unplayable
                has_luck = any(r["mission"] == 2 for r in dk["ranges"])
                if not has_luck or dk["unplayable"]:
                    self.assertIsNone(mr[13])
                else:
                    self.assertIsNotNone(mr[13])
                # exp score [c,r] and luckEst [mean,radius] match source estimates
                self.assertEqual(fc[15][0][0], int(dk["expectation"]["score"][0]) if float(dk["expectation"]["score"][0]).is_integer() else dk["expectation"]["score"][0])
                self.assertAlmostEqual(fc[15][0][1], dk["expectation"]["score"][1], places=9)
                if dk["expectation"]["score"][1] != 0:
                    nonzero_score_radius_checked = True
                for i, er in enumerate(dk["expectation"]["ranges"]):
                    if dk["ranges"][i]["mission"] == 2 and er["luckPoints"][1] != 0:
                        self.assertAlmostEqual(fc[15][3][i][6][1], er["luckPoints"][1], places=9)
                        nonzero_luck_radius_checked = True
                # off weights correspond to plainKind row
                expected_off_w = dk["offSeeds"][0]["weights"][pk]
                for a, b in zip(fc[16][1], expected_off_w):
                    self.assertAlmostEqual(a, b, places=12)
        self.assertTrue(nonzero_score_radius_checked)
        self.assertTrue(nonzero_luck_radius_checked)
        self.assertGreater(just_checked, 100)

        # intl four languages share byte-identical music-master; JA differs and parses cleanly
        intl_names = ("music-cn", "music-tw", "music-en-us", "music-ko-kr")
        masters = []
        for name in intl_names:
            folder = root / name
            build = json.loads((folder / "build.json").read_bytes())
            p = folder / build["file"]
            lang_doc = json.loads(p.read_bytes())
            masters.append(build_music_master(lang_doc))
        self.assertEqual(len(set(masters)), 1)
        jp_build = json.loads((root / "music-ja-jp" / "build.json").read_bytes())
        jp_master = build_music_master(json.loads((root / "music-ja-jp" / jp_build["file"]).read_bytes()))
        self.assertNotEqual(jp_master, masters[0])
        validate_music_master(jp_master)


class CompactPublicationAndSiteTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        self.root, self.output = base / "store", base / "site"
        self.store = LocalStore(self.root)
        self.scores, self.jackets = snapshot(self.store)
        self.activate(ScorePublication, self.scores)
        self.activate(Publication, self.jackets)

    def activate(self, cls, scope):
        pub = cls(self.store)
        pub.activate(pub.stage({LANGUAGE: scope}))

    def attach_compact(self):
        raw = self.store.read(object_key(self.scores["document"]["file"]))[0]
        doc = json.loads(raw)
        compact = {
            "recipe": COMPACT_RECIPE,
            "metrics": ScorePublication(self.store).blob(build_music_metrics(doc, {}), JSON),
            "facts": ScorePublication(self.store).blob(build_music_facts(doc), JSON),
            "master": ScorePublication(self.store).blob(build_music_master(doc), JSON),
        }
        self.scores["compact"] = compact
        self.activate(ScorePublication, self.scores)
        return compact

    def test_scores_validate_compact_blobs(self):
        self.attach_compact()
        pub_now = ScorePublication(self.store)
        scope = pub_now.languages[LANGUAGE]
        pub_now.validate({LANGUAGE: scope}, verify=True, changed=False)

        missing_blob = deepcopy(scope)
        missing_blob["compact"]["facts"] = dict(scope["compact"]["facts"], sha256="0" * 64)
        with self.assertRaises(IntegrityError):
            pub_now.validate({LANGUAGE: missing_blob}, verify=True, changed=False)
        with self.assertRaises(IntegrityError):
            pub_now.validate({LANGUAGE: missing_blob}, verify=True, changed=False)
        bad_ref = deepcopy(scope)
        bad_ref["compact"]["facts"] = dict(scope["compact"]["facts"], bytes=-1)
        with self.assertRaises(IntegrityError):
            pub_now.validate({LANGUAGE: bad_ref}, verify=False, changed=False)
        bad_recipe = deepcopy(scope)
        bad_recipe["compact"]["recipe"] = "wrong"
        with self.assertRaises(IntegrityError):
            pub_now.validate({LANGUAGE: bad_recipe}, verify=False, changed=False)

    def test_compact_refs_from_score_updater(self):
        pub = ScorePublication(self.store)
        scope = pub.languages[LANGUAGE]
        doc_raw = pub.load(scope["document"]["file"])
        doc = json.loads(doc_raw)
        updater = ScoreUpdater.__new__(ScoreUpdater)
        updater.pub = pub
        updater.records = {}
        updater.compacts = {}
        facts = {}
        # runtime() needs scope["entries"][key]["asset"] and original() file; use real scope entries by patching pub.load for chart text?
        # Simpler: mock runtime to return chart records matching doc charts.
        records = [{"scoreId": c["scoreId"], "notes": {"op": [1] * 10, "timeMs": [i * 1000 for i in range(10)]}}
                   for s in doc["songs"] for c in s["charts"]]
        with patch.object(ScoreUpdater, "runtime", return_value=records):
            compact = ScoreUpdater.compact_refs(updater, doc_raw, scope, facts)
        self.assertEqual(compact["recipe"], COMPACT_RECIPE)
        for field, validator in (("metrics", validate_music_metrics), ("facts", validate_music_facts), ("master", validate_music_master)):
            validator(pub.load(compact[field]))
        # Memoized per document sha
        again = ScoreUpdater.compact_refs(updater, doc_raw, scope, facts)
        self.assertEqual(again, compact)

    def test_site_music_bundle_links_and_site_dual_vs_legacy(self):
        compact = self.attach_compact()
        bundle = music_site.site_music_bundle(ScorePublication(self.store), Publication(self.store), LANGUAGE, "a" * 64)
        self.assertIn(f"music/shared/music-facts-{compact['facts']['sha256']}.json", bundle["links"])
        self.assertIn(f"music/shared/music-metrics-{compact['metrics']['sha256']}.json", bundle["links"])
        self.assertIn(f"music/shared/music-master-{compact['master']['sha256']}.json", bundle["links"])
        self.assertIn("music/zh-tw/music-data.json", bundle["links"])
        self.assertFalse(any("jackets/" in k or ".br" in k or ".gz" in k or "archive/" in k or "/charts/" in k
                             for k in bundle["links"]))
        self.assertEqual(list(bundle["data"]), ["music/zh-tw/build.json"])
        marker = json.loads(bundle["data"]["music/zh-tw/build.json"])
        self.assertEqual(marker["facts"]["file"], f"../shared/music-facts-{compact['facts']['sha256']}.json")
        self.assertEqual(marker["metrics"]["sha256"], compact["metrics"]["sha256"])

        # Memoized cover validation: repeat calls never re-decode WebP (covered by cache + sha memo).
        with patch("updater.music_site.Image.open", side_effect=AssertionError("unexpected PIL decode")):
            music_site.site_music_bundle(ScorePublication(self.store), Publication(self.store), LANGUAGE, "a" * 64)
            music_site.site_music_bundle(ScorePublication(self.store), Publication(self.store), LANGUAGE, "b" * 64)
        self.assertIs(bundle["links"][f"music/shared/music-facts-{compact['facts']['sha256']}.json"], bundle["links"][f"music/shared/music-facts-{compact['facts']['sha256']}.json"])

        # Full-copy site publish in dual mode: music physical files are build.json + CAS-copied links, no .br/archive.
        from updater import release
        release.publish(self.store)
        marker_site = site.publish(self.root, self.output, music_site_mode="dual")
        version_dir = self.output / marker_site["siteRoot"]
        music_files = [p.relative_to(version_dir).as_posix() for p in (version_dir / "music").rglob("*") if p.is_file()]
        self.assertFalse(any(x.endswith((".br", ".gz")) or "/archive/" in x or "/jackets/" in x or "/charts/" in x for x in music_files), music_files)
        self.assertIn("music/zh-tw/build.json", music_files)
        self.assertIn("music/zh-tw/music-data.json", music_files)
        self.assertIn(f"music/shared/music-facts-{compact['facts']['sha256']}.json", music_files)

        # link_manifest mode: replay + music-data + shared compact files go into links.json, only build.json in data.
        delta_out = self.output.parent / "delta"
        link_marker = site.publish(self.root, delta_out, link_manifest=True, music_site_mode="dual")
        links_doc = json.loads((delta_out / site.LINKS_FILE).read_bytes())["links"]
        site_root = link_marker["siteRoot"]
        music_links = {k for k in links_doc if k.startswith(f"{site_root}/music/")}
        self.assertTrue(any(k.endswith("music-data.json") for k in music_links))
        self.assertTrue(any("/music/shared/music-facts-" in k for k in music_links))
        self.assertFalse(any(k.endswith("/build.json") for k in music_links))
        self.assertFalse(any(k.endswith(".br") or ".json.gz" in k for k in music_links))
        physical_music = [p for p in (delta_out / site_root / "music").rglob("*") if p.is_file()]
        self.assertEqual([p.relative_to(delta_out / site_root).as_posix() for p in physical_music], ["music/zh-tw/build.json"])

        # Legacy rollback mode still emits legacy outputs() into data.
        legacy_out = self.output.parent / "legacy"
        legacy_marker = site.publish(self.root, legacy_out, music_site_mode="legacy")
        legacy_dir = legacy_out / legacy_marker["siteRoot"]
        self.assertTrue((legacy_dir / "music/zh-tw/music-data.json.br").is_file())
        self.assertTrue((legacy_dir / "music/zh-tw/archive/m1").is_dir())

    def test_compact_only_site_mode_omits_legacy_music_data_links(self):
        compact = self.attach_compact()
        pub = ScorePublication(self.store)
        scope = pub.languages[LANGUAGE]

        # Cache key distinguishes the switch, and the default keeps legacy music-data links.
        dual_bundle = music_site.site_music_bundle(pub, Publication(self.store), LANGUAGE, "c" * 64)
        compact_bundle = music_site.site_music_bundle(pub, Publication(self.store), LANGUAGE, "c" * 64,
                                                     include_legacy_music_data=False)
        self.assertIn(f"music/{LANGUAGE}/music-data.json", dual_bundle["links"])
        self.assertNotIn(f"music/{LANGUAGE}/music-data.json", compact_bundle["links"])
        self.assertEqual(compact_bundle["links"], {k: v for k, v in dual_bundle["links"].items()
                                                 if not k.endswith("/music-data.json")})

        from updater import release
        release.publish(self.store)
        link_out = self.output.parent / "compact-links"
        link_marker = site.publish(self.root, link_out, link_manifest=True, music_site_mode="compact-only")
        links = json.loads((link_out / site.LINKS_FILE).read_bytes())["links"]
        prefix = f"{link_marker['siteRoot']}/"
        music_links = {k[len(prefix):] for k in links if k.startswith(f"{prefix}music/")}
        self.assertFalse(any(k.endswith("music-data.json") for k in music_links), music_links)
        self.assertFalse(any(k.endswith((".br", ".gz")) for k in music_links), music_links)
        self.assertIn(f"music/shared/music-facts-{compact['facts']['sha256']}.json", music_links)
        self.assertIn(f"music/shared/music-metrics-{compact['metrics']['sha256']}.json", music_links)
        self.assertIn(f"music/shared/music-master-{compact['master']['sha256']}.json", music_links)
        replay_links = {k for k in music_links if k.startswith(f"music/{LANGUAGE}/replay/")}
        expected_replay = {k for k in dual_bundle["links"] if k.startswith(f"music/{LANGUAGE}/replay/")}
        # Fixture has 3 metadata refs; full recipes also link the 6 replay engine files (9 total).
        self.assertEqual(replay_links, expected_replay)
        self.assertTrue(replay_links)
        self.assertFalse(any(k.endswith("build.json") for k in music_links))
        physical_music = sorted(p.relative_to(link_out / link_marker["siteRoot"]).as_posix()
                                for p in (link_out / link_marker["siteRoot"] / "music").rglob("*") if p.is_file())
        self.assertEqual(physical_music, [f"music/{LANGUAGE}/build.json"])

        # Full-copy compact-only site also contains no music-data or .br/.gz files.
        full_out = self.output.parent / "compact-full"
        full_marker = site.publish(self.root, full_out, music_site_mode="compact-only")
        version_dir = full_out / full_marker["siteRoot"]
        full_music = [p.relative_to(version_dir).as_posix() for p in (version_dir / "music").rglob("*") if p.is_file()]
        self.assertIn(f"music/{LANGUAGE}/build.json", full_music)
        self.assertFalse(any(k.endswith(("music-data.json", ".br", ".gz")) for k in full_music), full_music)
        self.assertTrue(any(k.startswith(f"music/{LANGUAGE}/replay/") for k in full_music))

        # Internal ScorePublication checkpoint document and validators remain intact.
        checkpoint = json.loads(pub.load(scope["document"]["file"]))
        self.assertTrue(checkpoint["songs"])
        pub.validate({LANGUAGE: scope}, verify=True, changed=False)
        build_doc = json.loads((version_dir / "music" / LANGUAGE / "build.json").read_bytes())
        self.assertEqual(build_doc["sha256"], scope["document"]["file"]["sha256"])


if __name__ == "__main__":
    unittest.main()
