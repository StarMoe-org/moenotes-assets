from nnnotes import musicdata

from .pipeline import check_file, check_inputs
from .publication import IntegrityError, checked_hash


PREFIX = "Cri/Sound/"
ACB = "application/x-cri-acb"


def music_sounds(tables):
    sounds = {row["_id"]: row for row in tables["MasterSound"]}
    sheets = {row["_id"]: row["_cueSheetName"] for row in tables["MasterSoundCueSheet"]}
    required = {}
    for song in tables["MasterLiveMusic"]:
        sound = sounds[song["_musicSoundID"]]
        sheet, cue = sheets[sound["_soundCueSheetID"]], sound["_cueName"]
        if (not isinstance(sheet, str) or sheet in ("", ".", "..") or "/" in sheet or "\\" in sheet
                or not isinstance(cue, str) or not cue.strip()):
            raise IntegrityError("Invalid master cue sheet or cue")
        required[sound["_id"]] = sheet, cue
    return required


def check_length(length):
    ms = length["lengthMs"]
    if type(ms) is not int or ms <= 0:
        raise IntegrityError("Expected a positive ACB CueTable lengthMs")
    samples, rate, duration = length["samples"], length["sampleRate"], length["durationMs"]
    if any(value is not None and (type(value) is not int or value <= 0) for value in (samples, rate, duration)):
        raise IntegrityError("Invalid BGM stream metadata")
    if duration != (samples * 1000 // rate if samples and rate else None):
        raise IntegrityError("Inconsistent BGM stream duration")


def validate_bgm(pub, bgm, verify):
    if not bgm["sheets"]:
        raise IntegrityError("Missing BGM sheets")
    for sheet, asset in bgm["sheets"].items():
        if asset["key"] != PREFIX + sheet or asset["file"]["media_type"] != ACB or not bgm["lengths"][sheet]:
            raise IntegrityError("Unexpected BGM asset")
        for length in bgm["lengths"][sheet].values():
            check_length(length)
        if verify:
            pub.verify(asset)


class CueSheets:
    def __init__(self, pipeline):
        self.pipeline = pipeline
        self.assets = {}
        self.lengths = {}
        for scope in pipeline.pub.languages.values():
            if "bgm" not in scope:
                continue
            bgm = scope["bgm"]
            for sheet, asset in bgm["sheets"].items():
                self.assets[asset["identity"]] = asset
                if scope["recipe"]["facts"]["nnnotes"] == pipeline.encoder.recipe["nnnotes"]:
                    for cue, length in bgm["lengths"][sheet].items():
                        self.lengths[asset["file"]["sha256"], cue] = length

    def extract(self, source, item, sheet):
        if item.get("error"):
            raise IntegrityError("Unsupported BGM sheet")
        identity = checked_hash(item["identity"])
        asset = self.pipeline.cached("acb", identity, self.assets)
        if asset:
            check_inputs(item, asset)
            if asset["key"] != item["key"] or asset["profile"] != item["profile"]:
                raise IntegrityError("Mismatched ACB checkpoint")
            return asset
        result = source.extract(item["key"])
        inputs = check_inputs(item, result)
        files = result["files"]
        if len(files) != 1 or files[0]["name"] != sheet + ".acb" or files[0]["media_type"] != ACB:
            raise IntegrityError("Unexpected ACB output")
        pub = self.pipeline.pub
        record = dict(identity=identity, key=item["key"], profile=item["profile"], inputs=inputs,
                      file=pub.blob(check_file(files[0]), ACB))
        self.assets[identity] = pub.checkpoint("acb", identity, record)
        return record

    def prepare(self, source, origin, previous, snapshot):
        prior = previous.get("bgm")
        if prior and previous["source"] == origin and previous.get("master") == snapshot:
            keys = sorted(PREFIX + name for name in prior["sheets"])
            known = prior["probe"]
        else:
            known = None
            keys = sorted({PREFIX + name for name, _ in music_sounds(self.pipeline.master.load(origin).tables).values()})
        if source is None:
            if not prior:
                raise IntegrityError("Offline BGM requires a published cue sheet snapshot")
            sheets, probe = prior["sheets"], prior["probe"]
        else:
            plan = source.plan_bgm(origin["region"], origin["locale"], keys, known)
            if (plan.get("master_version"), plan.get("client_version")) != (origin["master_version"], origin["client_version"]):
                raise IntegrityError("BGM version differs from score plan")
            if plan.get("unchanged"):
                if not known or plan["metadata_region"] != origin["metadata_region"]:
                    raise IntegrityError("Missing or mismatched prior BGM plan")
                sheets, probe = prior["sheets"], known
            else:
                actual = plan["source"]
                for field in ("region", "locale", "metadata_region", "resource_version", "resource_hash", "catalog_sha256", "snapshot"):
                    if actual.get(field) != origin.get(field):
                        raise IntegrityError("BGM catalog differs from score catalog")
                if sorted(item["key"] for item in plan["items"]) != keys:
                    raise IntegrityError("BGM inventory differs from requested sheets")
                sheets = {}
                for item in plan["items"]:
                    sheet = item["key"][len(PREFIX):]
                    sheets[sheet] = self.extract(source, item, sheet)
                probe = actual.get("probe")
        if (prior and prior["sheets"] == sheets and previous.get("master") == snapshot
                and previous["recipe"]["facts"]["nnnotes"] == self.pipeline.encoder.recipe["nnnotes"]):
            return dict(prior, probe=probe)
        lengths = {}
        for sheet, cue in set(music_sounds(self.pipeline.master.load(origin).tables).values()):
            ref = sheets[sheet]["file"]
            key = ref["sha256"], cue
            if key not in self.lengths:
                length = musicdata.cue_length(self.pipeline.pub.load(ref), cue, sheet)
                check_length(length)
                self.lengths[key] = length
                self.pipeline.metrics["bgm_reads"] += 1
            lengths.setdefault(sheet, {})[cue] = self.lengths[key]
        return dict(probe=probe, sheets=sheets, lengths=lengths)
