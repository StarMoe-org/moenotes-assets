"""S1 encoded player asset (`stored` + .gz) and four-tuple `parts` verification tests."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path

from updater import player_site
from updater.publication import IntegrityError, digest, encode
from updater.storage import LocalStore


def make_site(root: Path):
    (root / "assets").mkdir(parents=True)
    (root / "models").mkdir(parents=True)

    def put(raw: bytes, ext: str):
        sha = digest(raw)
        gz = gzip.compress(raw, mtime=0)
        if len(gz) < len(raw):
            name = f"assets/{sha}.{ext}.gz"
            (root / name).write_bytes(gz)
            return {"asset": name, "size": len(raw), "stored": len(gz)}, raw
        name = f"assets/{sha}.{ext}"
        (root / name).write_bytes(raw)
        return {"asset": name, "size": len(raw)}, raw

    inner_model = {
        "format": 2, "motionSync": True, "name": "m", "key": "Character/Live2D/g/m/model/m",
        "moc3": "m.moc3", "prefab": "m.prefab.json", "shaders": "shaders.json", "textures": ["textures/t.png"],
    }
    model_entry, _ = put(encode(inner_model), "json")
    moc_entry, _ = put(b"MOC3" + b"\x01\x02\x03\x04" * 4000, "moc3")
    shader_entry, _ = put(encode([{"name": "s", "code": "void main() {}" * 500}]), "json")
    tex_entry, _ = put(b"\x89PNG\r\n\x1a\n" + bytes(range(64)), "png")

    # Split JSON with multi-byte UTF-8 values and mixed compressed (4-tuple) / raw (3-tuple) parts.
    parts_doc = {"key": "模型キー", "nodes": ["あいうえお" * 40000], "slice": {"n": 1}}
    part_rows, raw_texts = [], []
    for key, value in parts_doc.items():
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        entry, _ = put(raw, "json")
        if "stored" in entry:
            part_rows.append([key, entry["asset"], entry["size"], entry["stored"]])
        else:
            part_rows.append([key, entry["asset"], entry["size"]])
        raw_texts.append((key, raw))
    rebuilt = b"{" + b",".join(json.dumps(k).encode("utf-8") + b":" + v for k, v in raw_texts) + b"}"
    prefab_entry = {"size": len(rebuilt), "parts": part_rows}

    files = {
        "model.json": model_entry, "m.moc3": moc_entry, "m.prefab.json": prefab_entry,
        "shaders.json": shader_entry, "textures/t.png": tex_entry,
    }
    manifest = {"format": 3, "id": "m", "key": "Character/Live2D/g/m/model/m", "files": files}
    (root / "models/m.json").write_bytes(json.dumps(manifest, separators=(",", ":")).encode("utf-8"))
    row = {
        "id": "m", "manifest": "models/m.json", "key": manifest["key"],
        "files": len(files), "bytes": sum(e["size"] for e in files.values()),
    }
    (root / "models.json").write_bytes(json.dumps({"format": 2, "models": [row]}, separators=(",", ":")).encode("utf-8"))


class PlayerSiteEncodedTests(unittest.TestCase):
    def test_gzip_stored_and_four_tuple_parts_verify_stage_and_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "site"
            make_site(root)
            hashes, counts = player_site.verify(root)
            self.assertEqual(counts["models"], 1)
            self.assertTrue(any(name.endswith(".moc3.gz") for name in hashes))
            self.assertTrue(any(name.endswith(".prefab.json") or ".json.gz" in name for name in hashes))
            store = LocalStore(Path(temp) / "store")
            revision = player_site.stage(store, root)
            self.assertEqual(player_site.restore(store, revision), (hashes, counts))
            self.assertEqual(player_site.restore(store, revision, verify_blobs=False), (hashes, counts))

    def test_rejects_bad_stored_wrong_gzip_hash_and_invalid_formats(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp) / "base"
            make_site(base)
            base_files = {p.relative_to(base).as_posix(): p.read_bytes() for p in base.rglob("*") if p.is_file()}

            def run(mutate):
                root = Path(temp) / "case"
                if root.exists():
                    import shutil
                    shutil.rmtree(root)
                for name, data in base_files.items():
                    target = root / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
                mutate(root)
                with self.assertRaises(IntegrityError):
                    player_site.verify(root)

            def manifest_mut(root, fn):
                doc = json.loads((root / "models/m.json").read_bytes())
                fn(doc)
                (root / "models/m.json").write_bytes(json.dumps(doc, separators=(",", ":")).encode("utf-8"))

            def bump_stored(doc):
                doc["files"]["model.json"]["stored"] += 1

            def drop_stored(doc):
                del doc["files"]["model.json"]["stored"]

            def bad_part_stored(doc):
                for row in doc["files"]["m.prefab.json"]["parts"]:
                    if len(row) == 4:
                        row[3] += 1
                        return

            def bad_manifest_format(doc):
                doc["format"] = 1

            def bad_part_length(doc):
                for row in doc["files"]["m.prefab.json"]["parts"]:
                    if len(row) == 4:
                        row[2] += 1
                        return

            for label, fn in [("stored+1", lambda r: manifest_mut(r, bump_stored)),
                              ("missing stored", lambda r: manifest_mut(r, drop_stored)),
                              ("part stored", lambda r: manifest_mut(r, bad_part_stored)),
                              ("part raw length", lambda r: manifest_mut(r, bad_part_length)),
                              ("model manifest format 1", lambda r: manifest_mut(r, bad_manifest_format)),
                              ("models.json format 3", lambda r: (r / "models.json").write_bytes(
                                  json.dumps({"format": 3, "models": json.loads((r / "models.json").read_bytes())["models"]}).encode())),
                              ("corrupt gz bytes", lambda r: _corrupt_asset(r))]:
                with self.subTest(case=label):
                    run(fn)

            # Format 2 model manifests with the exact same encoded files remain accepted too.
            root2 = Path(temp) / "fmt2"
            for name, data in base_files.items():
                target = root2 / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            manifest_mut(root2, lambda d: d.update(format=2))
            player_site.verify(root2)


def _corrupt_asset(root: Path):
    doc = json.loads((root / "models/m.json").read_bytes())
    asset = doc["files"]["model.json"]["asset"]
    path = root / asset
    data = bytearray(path.read_bytes())
    data[-5] ^= 0xFF
    path.write_bytes(bytes(data))


if __name__ == "__main__":
    unittest.main()
