"""M8 Mode B Stage 2: adv-field-map and thin story media-map artifacts + C# parity reference.

Working artifacts live under ``<pool_dir>/story-pool/internal/`` and browser-readable mirrors under
``<pool_dir>/story-pool/meta/`` (served read-only by Nginx, never ``internal/``):
  meta/adv-field-map.json
  meta/media-maps/<region>/<advId>.json

No S3 / object storage SDK is used. Public immutable blobs follow the existing
content-addressed ``story-pool/assets/<sha>.<ext>`` convention.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
import gzip
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Callable, Iterable, Mapping

if __package__ in (None, ""):  # Direct script invocation support.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from updater.story_pool import (  # noqa: E402
    MODEL_ID_RE,
    MODEL_PATH_RE,
    StoryPoolError,
    atomic_write_json,
    is_bloat_logical_path,
    sanitize_descriptor,
    sanitize_files,
    validate_region,
)

ADV_FIELD_MAP_FORMAT = "moenotes.adv-field-map/1"
STORY_MEDIA_MAP_FORMAT = "moenotes.story-media-map/1"

STORY_LANGUAGES = ("ja", "en", "zh-Hant", "zh-Hans", "ko")
LANGUAGE_FIELDS: dict[str, str] = {
    "ja": "japanese",
    "en": "english",
    "zh-Hant": "traditionalChinese",
    "zh-Hans": "simplifiedChinese",
    "ko": "korean",
}

# Exact serialized fields of Unity AdvEpisode (AdvSystem.Asset.AdvEpisode) plus AdvID,
# which the MonoBehaviour TypeTree may carry in addition to the base fields.
DEFAULT_PASCAL_KEYS: tuple[str, ...] = (
    "Index",
    "Command",
    "TargetName",
    "TargetAssetName",
    "TargetAssetIndex",
    "TargetStatus",
    "TargetTextIDs",
    "TargetTextColors",
    "TargetChatID",
    "CameraDistance",
    "PositionType",
    "MotionWait",
    "MotionName",
    "ExpressionName",
    "MotionFadeIn",
    "AdvTextID",
    "CanvasLayers",
    "Duration",
    "Parameter1",
    "Parameter2",
    "Parameter3",
    "Parameter4",
    "DelaySeconds",
    "IsNoWait",
    "IgnoreLipSync",
    "VoiceIDs",
    "BgmID",
    "SeID",
    "VideoID",
    "Key",
    "IgnoreData",
    "HiddenParameter1",
    "AdvID",
)

COMMANDS_DICT_RE = re.compile(
    r"Dictionary<\s*long\s*,\s*string\s*>\s+Commands\s*=\s*new\s*\(\s*\)\s*\{(?P<body>.*?)\n\s*\};",
    re.S,
)
COMMAND_ENTRY_RE = re.compile(r'^\s*\[(\d+)\]\s*=\s*"([A-Za-z][A-Za-z0-9]*)"\s*,?\s*$')
COMMAND_ID_KEY_RE = re.compile(r"^[A-Z][A-Za-z0-9]*$")

DYNAMIC_ASSEMBLED_FILES = frozenset(
    {"episode.json", "story.json", "scene.json", "ui/ui.json", "ui/languages.json"}
)
# Logical keys in `manifest.languages[lang].files` that are already emitted by other Stage 2
# media-map fields (dynamic assembled docs, baseTemplates, or overlay templates). Everything else
# per language (font atlas PNGs under `ui/fonts/`, `ui/simple/` font atlases, `text.json`, localized
# assets, ...) MUST be preserved in `languageFilesByLang`.
DYNAMIC_LANGUAGE_FILE_KEYS = frozenset(
    {
        "episode.json",
        "story.json",
        "scene.json",
        "ui/ui.json",
        "ui/languages.json",
        "ui/fonts.json",
        "ui/simple/ui.json",
        "ui/simple/fonts.json",
        "host/host.json",
    }
)
MEDIA_PATH_FIELDS = (
    "frames",
    "effects",
    "postEffects",
    "stills",
    "talkWindows",
    "chat",
    "videos",
    "crilips",
)
STORY_INDEX_FIELDS = ("frames", "effects", "postEffects", "stills", "talkWindows", "chat", "videos")
AUDIO_FORMAT_DEFAULT = "aac"


def _pascal_to_text_key(pascal: str) -> str:
    return "_" + pascal[0].lower() + pascal[1:]


def _normalized_text_key(text_key: str) -> str:
    return text_key[1:].lower()


def _parse_csharp_commands(csharp_adv_story_path: str | Path) -> dict[str, str]:
    path = Path(csharp_adv_story_path)
    try:
        source = path.read_text(encoding="utf-8-sig")
    except OSError as error:
        raise StoryPoolError(f"cannot read C# AdvStory source {path}: {error}") from error

    match = COMMANDS_DICT_RE.search(source)
    if not match:
        raise StoryPoolError(f"Commands dictionary not found in {path}")
    body = match.group("body")
    lines = []
    for raw_line in body.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if line:
            lines.append(raw_line)

    commands_by_id: dict[int, str] = {}
    names_seen: set[str] = set()
    for raw_line in lines:
        entry = COMMAND_ENTRY_RE.match(raw_line)
        if not entry:
            raise StoryPoolError(f"unrecognized entry in Commands dictionary: {raw_line.strip()!r}")
        cmd_id = int(entry.group(1))
        name = entry.group(2)
        if cmd_id in commands_by_id or name in names_seen:
            raise StoryPoolError(f"duplicate command id or name in Commands: {cmd_id} {name}")
        commands_by_id[cmd_id] = name
        names_seen.add(name)

    if len(commands_by_id) != 68:
        raise StoryPoolError(f"expected 68 ADV commands, parsed {len(commands_by_id)}")
    return {str(cmd_id): commands_by_id[cmd_id] for cmd_id in sorted(commands_by_id)}


def build_adv_field_map(
    csharp_adv_story_path: str | Path,
    pascal_keys: Iterable[str] | None = None,
    text_asset_keys: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build deterministic moenotes.adv-field-map/1 from C# AdvStory.cs Commands and field keys."""
    commands = _parse_csharp_commands(csharp_adv_story_path)

    pascal_list = list(pascal_keys) if pascal_keys is not None else list(DEFAULT_PASCAL_KEYS)
    text_list = (
        list(text_asset_keys)
        if text_asset_keys is not None
        else [_pascal_to_text_key(key) for key in pascal_list]
    )

    pascal_by_norm: dict[str, str] = {}
    for key in pascal_list:
        if not isinstance(key, str) or not COMMAND_ID_KEY_RE.fullmatch(key):
            raise StoryPoolError(f"invalid PascalCase player key: {key!r}")
        norm = key.lower()
        if norm in pascal_by_norm and pascal_by_norm[norm] != key:
            raise StoryPoolError(
                f"PascalCase key collision after lowercasing: {pascal_by_norm[norm]!r} vs {key!r}"
            )
        pascal_by_norm[norm] = key

    text_seen_norm: dict[str, str] = {}
    mapping: dict[str, str] = {}
    for text_key in text_list:
        if not isinstance(text_key, str) or len(text_key) < 2 or not text_key.startswith("_"):
            raise StoryPoolError(f"invalid TextAsset key: {text_key!r}")
        norm = _normalized_text_key(text_key)
        if norm in text_seen_norm:
            raise StoryPoolError(
                f"TextAsset key collision after underscore/lowercase: "
                f"{text_seen_norm[norm]!r} vs {text_key!r}"
            )
        text_seen_norm[norm] = text_key
        pascal = pascal_by_norm.get(norm)
        if pascal is None:
            raise StoryPoolError(f"TextAsset key {text_key!r} has no matching PascalCase player field")
        mapping[text_key] = pascal

    if len(set(mapping.values())) != len(mapping):
        raise StoryPoolError("textAssetToPlayer is not a bijection")

    return {
        "format": ADV_FIELD_MAP_FORMAT,
        "commands": commands,
        "textAssetToPlayer": {key: mapping[key] for key in sorted(mapping)},
    }


def write_adv_field_map(
    pool_dir: str | Path,
    field_map: dict[str, Any],
    *,
    publish_public_meta: bool = True,
) -> Path:
    if field_map.get("format") != ADV_FIELD_MAP_FORMAT:
        raise StoryPoolError("refusing to write adv-field-map with wrong format")
    pool_root = Path(pool_dir) / "story-pool"
    target = pool_root / "internal" / "adv-field-map.json"
    atomic_write_json(target, field_map)
    if publish_public_meta:
        atomic_write_json(pool_root / "meta" / "adv-field-map.json", field_map)
    return target


def _is_default_value(value: Any) -> bool:
    """Exact mirror of C# AdvStory.Default (keeps empty dictionaries `{}`)."""
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return len(value) == 0
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, (list, tuple)):
        return len(value) == 0
    return False


def _is_truthy(value: Any) -> bool:
    if _is_default_value(value):
        return False
    if isinstance(value, dict):
        return len(value) > 0
    return True


def _table_rows(rows: Iterable[dict[str, Any]] | dict[str, Any] | None) -> list[dict[str, Any]]:
    if rows is None:
        return []
    if isinstance(rows, dict):
        if isinstance(rows.get("_allData"), list):
            rows = rows["_allData"]
        elif isinstance(rows.get("allData"), list):
            rows = rows["allData"]
        else:
            rows = list(rows.values())
    result: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise StoryPoolError("script table rows must be objects")
        result.append(row)
    return result


def _row_id(row: dict[str, Any]) -> Any:
    for key in ("_id", "id"):
        if key in row:
            return row[key]
    return None


def _index_by_string_id(rows: Iterable[dict[str, Any]] | dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    output: dict[str, dict[str, Any]] = {}
    for row in _table_rows(rows):
        row_id = _row_id(row)
        if row_id is not None:
            output[str(row_id)] = row
    return output


def _command_name(commands: dict[str, str], raw_command: Any) -> str:
    return commands.get(str(raw_command), f"Cmd{raw_command}")


def enrich_commands_reference(
    episode_rows: Iterable[dict[str, Any]] | dict[str, Any],
    sounds_rows: Iterable[dict[str, Any]] | dict[str, Any],
    field_map: dict[str, Any],
) -> list[dict[str, Any]]:
    """Python mirror of C# AdvStory.EnrichCommands on TextAsset camelCase rows (without lines).

    `episode_rows` are `-Episode` rows (`_index`, `_command`, `_advTextID`, ...); `sounds_rows` are
    `-Sound` rows or an already indexed map. Returns enriched command dicts matching C# minus lines.
    """
    commands = field_map.get("commands")
    text_asset_to_player = field_map.get("textAssetToPlayer")
    if not isinstance(commands, dict) or not isinstance(text_asset_to_player, dict):
        raise StoryPoolError("field_map requires commands and textAssetToPlayer objects")

    sounds_index = _index_by_string_id(sounds_rows)
    player_lookup: dict[str, str] = {}
    for text_key, player_key in text_asset_to_player.items():
        if not isinstance(text_key, str) or not isinstance(player_key, str):
            raise StoryPoolError("invalid textAssetToPlayer entry")
        player_lookup[text_key] = player_key
        if text_key.startswith("_"):
            player_lookup[text_key[1:]] = player_key
        player_lookup[player_key] = player_key

    output: list[dict[str, Any]] = []
    for row in _table_rows(episode_rows):
        index_value = row.get("_index", row.get("index", row.get("Index")))
        raw_command = row.get("_command", row.get("command", row.get("Command")))
        if index_value is None or raw_command is None:
            raise StoryPoolError("ADV command needs _index and _command")
        item: dict[str, Any] = {
            "i": index_value,
            "cmd": _command_name(commands, raw_command),
            "raw": raw_command,
        }
        for key, value in row.items():
            player_key = player_lookup.get(key)
            if player_key is None or player_key in ("Index", "Command", "lines"):
                continue
            if _is_default_value(value):
                continue
            item[player_key] = deepcopy(value)

        if _is_truthy(item.get("VoiceIDs")):
            voice_ids = item["VoiceIDs"]
            if not isinstance(voice_ids, list):
                raise StoryPoolError("VoiceIDs must be an array")
            cues: list[Any] = []
            for voice_id in voice_ids:
                sound = sounds_index.get(str(voice_id))
                if sound is not None:
                    cue_name = sound.get("_cueName", sound.get("cueName"))
                    cues.append(deepcopy(cue_name))
            item["voiceCues"] = cues
        output.append(item)
    return output


def _canonical_json_bytes(document: Any) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _put_pool_json_blob(pool_dir: Path, document: Any) -> dict[str, Any]:
    data = _canonical_json_bytes(document)
    digest = hashlib.sha256(data).hexdigest()
    asset = f"assets/{digest}.json"
    target = pool_dir / "story-pool" / asset
    if target.is_file():
        if target.read_bytes() != data:
            raise StoryPoolError(f"existing pool blob content mismatch for {asset}")
    else:
        from updater.story_pool import atomic_write_bytes

        atomic_write_bytes(target, data)
    return {"asset": asset, "size": len(data)}


def _clean_descriptor(entry: Any, label: str) -> dict[str, Any]:
    try:
        return sanitize_descriptor(entry)
    except StoryPoolError as error:
        raise StoryPoolError(f"invalid {label} descriptor: {error}") from error


def _lang_group_files(manifest: dict[str, Any], extra_languages: dict[str, Any] | None = None) -> dict[str, dict[str, Any]]:
    files_by_lang: dict[str, dict[str, Any]] = {}
    for source in (manifest.get("languages"), extra_languages):
        if not isinstance(source, dict):
            continue
        for lang, group in source.items():
            if isinstance(group, dict) and isinstance(group.get("files"), dict):
                files_by_lang.setdefault(lang, {}).update(group["files"])
    return files_by_lang


def extract_language_files_by_lang(
    lang_files: Mapping[str, Any],
    common_media_files: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """Extract non-dynamic, non-duplicated per-language descriptors for `languageFilesByLang`.

    Shared single source of truth for `build_story_media_map` and `story_pack.backfill_language_files`.
    """
    common = common_media_files if isinstance(common_media_files, Mapping) else {}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for lang in sorted(key for key in lang_files if isinstance(key, str) and key):
        raw_files = lang_files.get(lang)
        if not isinstance(raw_files, Mapping):
            continue
        kept: dict[str, dict[str, Any]] = {}
        for logical_key in sorted(raw_files):
            if not isinstance(logical_key, str) or logical_key in DYNAMIC_LANGUAGE_FILE_KEYS:
                continue
            if is_bloat_logical_path(logical_key):
                continue
            cleaned = _clean_descriptor(raw_files[logical_key], f"languages[{lang}].files[{logical_key}]")
            if logical_key in common and common[logical_key] == cleaned:
                continue
            kept[logical_key] = cleaned
        if kept:
            out[lang] = kept
    return out


def _resolve_commands_for_base(
    commands_map: dict[str, str],
    scene: dict[str, Any],
    manifest: dict[str, Any],
) -> list[str]:
    found: set[str] = set()
    requires = manifest.get("requires")
    if isinstance(requires, dict) and isinstance(requires.get("commands"), list):
        for value in requires["commands"]:
            if isinstance(value, str) and value:
                found.add(value)

    settings = scene.get("settings") if isinstance(scene, dict) else None
    player_settings = settings.get("playerSettings") if isinstance(settings, dict) else None
    if isinstance(player_settings, dict):
        for key in ("_initializeEpisodes", "_finalizeEpisodes"):
            rows = player_settings.get(key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_cmd = row.get("Command", row.get("command", row.get("_command")))
                cmd_name = row.get("cmd") if isinstance(row.get("cmd"), str) else None
                if cmd_name is None and raw_cmd is not None:
                    cmd_name = _command_name(commands_map, raw_cmd)
                if cmd_name:
                    found.add(cmd_name)
    return sorted(found)


def build_story_media_map(
    manifest: dict[str, Any],
    episode: dict[str, Any] | None = None,
    story: dict[str, Any] | None = None,
    scene: dict[str, Any] | None = None,
    ui: dict[str, Any] | None = None,
    languages: dict[str, Any] | None = None,
    *,
    region: str = "tw",
    pool_dir: str | Path | None = None,
    host: dict[str, Any] | None = None,
    simple: dict[str, Any] | None = None,
    simple_fonts: dict[str, Any] | None = None,
    ui_by_lang: dict[str, dict[str, Any]] | None = None,
    stage_descriptors: dict[str, Any] | None = None,
    stages: dict[str, Any] | None = None,
    base_templates: dict[str, Any] | None = None,
    chat_status_texts_by_lang: dict[str, Any] | None = None,
    titles_by_lang: dict[str, str] | None = None,
    adv_field_map: dict[str, Any] | None = None,
    commands_map: dict[str, str] | None = None,
    write: bool = True,
    publish_public_meta: bool = True,
) -> dict[str, Any]:
    """Extract moenotes.story-media-map/1 from a verified story's runtime documents.

    Dynamic assembled JSONs are excluded from `commonMediaFiles`; working output is written to
    `story-pool/internal/media-maps/<region>/<advId>.json` and mirrored to `story-pool/meta/media-maps/...`
    when `publish_public_meta` is enabled.
    """
    # Allow a single bundle object {manifest, episode, story, scene, ui, languages, host, simple} as arg 1.
    if episode is None and "manifest" in manifest and "story" in manifest:
        bundle = manifest
        manifest = bundle["manifest"]
        episode = bundle.get("episode")
        story = bundle.get("story")
        scene = bundle.get("scene")
        ui = bundle.get("ui")
        languages = bundle.get("languages", languages)
        host = bundle.get("host", host)
        simple = bundle.get("simple", simple)
        simple_fonts = bundle.get("simple_fonts", simple_fonts)
        ui_by_lang = bundle.get("ui_by_lang", ui_by_lang)

    if not isinstance(manifest, dict):
        raise StoryPoolError("story manifest must be an object")
    validate_region(region)
    episode = episode if isinstance(episode, dict) else {}
    story = story if isinstance(story, dict) else {}
    scene = scene if isinstance(scene, dict) else {}
    ui = ui if isinstance(ui, dict) else {}

    story_facts = manifest.get("story") if isinstance(manifest.get("story"), dict) else {}
    raw_adv_id = manifest.get("advId", episode.get("advId", story_facts.get("advId")))
    if type(raw_adv_id) is not int or raw_adv_id <= 0:
        raise StoryPoolError(f"invalid advId in media-map source: {raw_adv_id!r}")
    adv_id = raw_adv_id

    raw_asset = manifest.get("asset") or story_facts.get("asset") or episode.get("asset")
    if not isinstance(raw_asset, str) or not raw_asset.strip() or "\\" in raw_asset or ".." in raw_asset.split("/"):
        raise StoryPoolError(f"invalid story asset name: {raw_asset!r}")

    raw_mode = manifest.get("playbackMode", story_facts.get("playbackMode"))
    if raw_mode is None:
        master_for_mode = episode.get("master") if isinstance(episode.get("master"), dict) else {}
        raw_mode = master_for_mode.get("_playbackMode", story.get("playbackMode", 0))
    playback_mode = 1 if raw_mode == 1 else 0

    master = deepcopy(episode.get("master")) if isinstance(episode.get("master"), dict) else {}
    master.setdefault("_id", adv_id)
    master.setdefault("_advEpisodeAsset", raw_asset)
    title_id = master.get("_titleTextId")
    if title_id is None:
        title_id = master.get("_titleTextID", "0")
    master["_titleTextId"] = str(title_id)
    master["_playbackMode"] = playback_mode

    resources = deepcopy(episode.get("resources")) if isinstance(episode.get("resources"), list) else []

    raw_models = manifest.get("models") if isinstance(manifest.get("models"), dict) else {}
    models: dict[str, str] = {}
    for model_id, model_path in sorted(raw_models.items()):
        if (
            isinstance(model_id, str)
            and MODEL_ID_RE.fullmatch(model_id)
            and isinstance(model_path, str)
            and MODEL_PATH_RE.fullmatch(model_path)
        ):
            models[model_id] = model_path
        else:
            raise StoryPoolError(f"invalid model reference in manifest: {model_id!r} -> {model_path!r}")

    story_models_raw = story.get("models")
    story_models = deepcopy(story_models_raw) if isinstance(story_models_raw, dict) else {}

    audio_index_raw = story.get("audio")
    audio_index = deepcopy(audio_index_raw) if isinstance(audio_index_raw, dict) else {}

    media: dict[str, Any] = {}
    for field in MEDIA_PATH_FIELDS:
        value = story.get(field)
        media[field] = value if isinstance(value, (str, dict)) else None

    common_raw = sanitize_files(manifest.get("files", {}))
    common_media_files: dict[str, dict[str, Any]] = {}
    for logical_key, descriptor in sorted(common_raw.items()):
        if logical_key in DYNAMIC_ASSEMBLED_FILES:
            continue
        if is_bloat_logical_path(logical_key):
            continue
        common_media_files[logical_key] = descriptor

    lang_files = _lang_group_files(manifest, languages if isinstance(languages, dict) else None)
    template_overrides = base_templates if isinstance(base_templates, dict) else {}

    scene_base = template_overrides.get("sceneBase") or manifest.get("files", {}).get("scene.json")
    if scene_base is None and scene and pool_dir is not None:
        scene_base = _put_pool_json_blob(Path(pool_dir), scene)
    if scene_base is None:
        raise StoryPoolError("media-map missing sceneBase descriptor")

    ui_base = (
        template_overrides.get("uiBase")
        or common_raw.get("ui/ui.json")
        or next((files["ui/ui.json"] for files in lang_files.values() if "ui/ui.json" in files), None)
    )
    if ui_base is None and ui and pool_dir is not None:
        ui_base = _put_pool_json_blob(Path(pool_dir), ui)
    if ui_base is None:
        raise StoryPoolError("media-map missing uiBase descriptor")

    fonts_override = template_overrides.get("fontsByLang") if isinstance(template_overrides.get("fontsByLang"), dict) else {}
    fonts_by_lang: dict[str, dict[str, Any]] = {}
    for lang in STORY_LANGUAGES:
        descriptor = (
            fonts_override.get(lang)
            or lang_files.get(lang, {}).get("ui/fonts.json")
            or common_raw.get("ui/fonts.json")
        )
        if descriptor is not None:
            fonts_by_lang[lang] = _clean_descriptor(descriptor, f"fontsByLang[{lang}]")

    if stage_descriptors is None and isinstance(stages, dict):
        stage_descriptors = stages
    resolved_stages: dict[str, dict[str, Any]] = {}
    if isinstance(stage_descriptors, dict):
        for name, descriptor in sorted(stage_descriptors.items()):
            resolved_stages[str(name)] = _clean_descriptor(descriptor, f"stages[{name}]")
    elif isinstance(template_overrides.get("stages"), dict):
        for name, descriptor in sorted(template_overrides["stages"].items()):
            resolved_stages[str(name)] = _clean_descriptor(descriptor, f"stages[{name}]")
    else:
        scene_stages = scene.get("stages")
        if isinstance(scene_stages, dict) and scene_stages:
            for name, value in sorted(scene_stages.items()):
                if isinstance(value, dict) and ("asset" in value or "parts" in value):
                    resolved_stages[str(name)] = _clean_descriptor(value, f"stages[{name}]")
                elif isinstance(value, dict) and pool_dir is not None:
                    resolved_stages[str(name)] = _put_pool_json_blob(Path(pool_dir), value)

    overlay: dict[str, Any] | None = None
    if playback_mode == 1:
        host_meta = manifest.get("host") if isinstance(manifest.get("host"), dict) else {}
        host_kind = (host or {}).get("kind") or host_meta.get("kind") or "afterlive"
        if not isinstance(host_kind, str) or not host_kind:
            raise StoryPoolError("Overlay media-map requires non-empty hostKind")

        host_doc = template_overrides.get("hostDoc") or common_raw.get("host/host.json")
        if host_doc is None and host and pool_dir is not None:
            host_doc = _put_pool_json_blob(Path(pool_dir), host)
        if host_doc is not None:
            host_doc = _clean_descriptor(host_doc, "hostDoc")

        simple_ui_by_lang: dict[str, dict[str, Any]] = {}
        simple_fonts_by_lang: dict[str, dict[str, Any]] = {}
        for lang in STORY_LANGUAGES:
            simple_ui_desc = (
                lang_files.get(lang, {}).get("ui/simple/ui.json")
                or common_raw.get("ui/simple/ui.json")
            )
            if simple_ui_desc is None and simple and pool_dir is not None:
                simple_ui_desc = _put_pool_json_blob(Path(pool_dir), simple)
            if simple_ui_desc is not None:
                simple_ui_by_lang[lang] = _clean_descriptor(simple_ui_desc, f"simpleUiByLang[{lang}]")

            simple_font_desc = (
                lang_files.get(lang, {}).get("ui/simple/fonts.json")
                or common_raw.get("ui/simple/fonts.json")
            )
            if simple_font_desc is None and simple_fonts and pool_dir is not None:
                simple_font_desc = _put_pool_json_blob(Path(pool_dir), simple_fonts)
            if simple_font_desc is not None:
                simple_fonts_by_lang[lang] = _clean_descriptor(
                    simple_font_desc, f"simpleFontsByLang[{lang}]"
                )

        if not simple_ui_by_lang or not simple_fonts_by_lang:
            raise StoryPoolError("Overlay media-map requires simpleUiByLang and simpleFontsByLang")
        overlay = {
            "hostKind": host_kind,
            "hostDoc": host_doc,
            "simpleUiByLang": simple_ui_by_lang,
            "simpleFontsByLang": simple_fonts_by_lang,
        }

    if commands_map is None and isinstance(adv_field_map, dict) and isinstance(adv_field_map.get("commands"), dict):
        commands_map = adv_field_map["commands"]
    commands_for_base = commands_map or {}
    base_commands = _resolve_commands_for_base(commands_for_base, scene, manifest)

    manifest_requires = manifest.get("requires") if isinstance(manifest.get("requires"), dict) else {}
    requires = {
        "cubismCore": bool(manifest_requires.get("cubismCore", True)),
        "motionSync": bool(manifest_requires.get("motionSync", False)),
        "baseCommands": base_commands,
    }

    resolved_titles: dict[str, str] = {}
    raw_titles = titles_by_lang if isinstance(titles_by_lang, dict) else story_facts.get("titles")
    if isinstance(raw_titles, dict):
        for lang in STORY_LANGUAGES:
            value = raw_titles.get(lang)
            if isinstance(value, str) and value.strip():
                resolved_titles[lang] = value

    resolved_chat_status: dict[str, Any] = {}
    if isinstance(chat_status_texts_by_lang, dict):
        for lang in STORY_LANGUAGES:
            value = chat_status_texts_by_lang.get(lang)
            resolved_chat_status[lang] = deepcopy(value) if isinstance(value, dict) else {}
    else:
        for lang in STORY_LANGUAGES:
            localized_ui = (ui_by_lang or {}).get(lang) if isinstance(ui_by_lang, dict) else None
            source_ui = localized_ui if isinstance(localized_ui, dict) else ui
            status = source_ui.get("chatStatusTexts") if isinstance(source_ui, dict) else None
            resolved_chat_status[lang] = deepcopy(status) if isinstance(status, dict) else {}

    audio = manifest["audio"] if isinstance(manifest.get("audio"), bool) else bool(audio_index)
    raw_audio_format = manifest.get("audioFormat")
    audio_format = raw_audio_format if isinstance(raw_audio_format, str) and raw_audio_format else (
        AUDIO_FORMAT_DEFAULT if audio else None
    )

    media_map: dict[str, Any] = {
        "format": STORY_MEDIA_MAP_FORMAT,
        "advId": adv_id,
        "asset": raw_asset,
        "playbackMode": playback_mode,
        "master": master,
        "resources": resources,
        "models": models,
        "storyModels": story_models,
        "audioIndex": audio_index,
        "media": media,
        "stages": resolved_stages,
        "baseTemplates": {
            "sceneBase": _clean_descriptor(scene_base, "sceneBase"),
            "uiBase": _clean_descriptor(ui_base, "uiBase"),
            "fontsByLang": fonts_by_lang,
        },
        "commonMediaFiles": common_media_files,
        "requires": requires,
        "titlesByLang": resolved_titles,
        "chatStatusTextsByLang": resolved_chat_status,
        "audio": audio,
        "audioFormat": audio_format if audio else None,
    }
    if overlay is not None:
        media_map["overlay"] = overlay

    # Frozen Stage 1 episode descriptor: its text table is the exact snapshot subsetted into `fontsByLang`.
    # Stage 2 must prefer this immutable pool copy over mutable `releaseRoot` script tables so text additions
    # after pool ingestion (e.g. speaker label edits introducing new CJK glyphs) cannot outrun font subsets.
    episode_file_desc = (manifest.get("files") or {}).get("episode.json") if isinstance(manifest.get("files"), dict) else None
    if episode_file_desc is not None:
        media_map["episodeFile"] = _clean_descriptor(episode_file_desc, "episodeFile")

    language_files_by_lang = extract_language_files_by_lang(lang_files, common_media_files)
    if language_files_by_lang:
        media_map["languageFilesByLang"] = language_files_by_lang

    if write and pool_dir is not None:
        pool_root = Path(pool_dir) / "story-pool"
        target = pool_root / "internal" / "media-maps" / region / f"{adv_id}.json"
        atomic_write_json(target, media_map)
        if publish_public_meta:
            atomic_write_json(pool_root / "meta" / "media-maps" / region / f"{adv_id}.json", media_map)
        if adv_field_map is not None:
            write_adv_field_map(pool_dir, adv_field_map, publish_public_meta=publish_public_meta)

    return media_map


def extract_story_media_map_from_pool(
    pool_dir: str | Path,
    region: str,
    adv_id: int,
    *,
    adv_field_map: dict[str, Any] | None = None,
    publish_public_meta: bool = True,
) -> dict[str, Any]:
    """Build and persist a Stage 2 media map from an already verified pool thin manifest + CAS blobs."""
    validate_region(region)
    if type(adv_id) is not int or adv_id <= 0:
        raise StoryPoolError(f"invalid advId for pool media-map: {adv_id!r}")
    pool_root = Path(pool_dir) / "story-pool"
    manifest_path = pool_root / "internal" / "manifests" / region / f"{adv_id}.json"
    if not manifest_path.is_file():
        manifest_path = pool_root / "meta" / "manifests" / region / f"{adv_id}.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        raise StoryPoolError(f"cannot read pool thin manifest for {region}/{adv_id}: {error}") from error

    def read_asset(asset: str) -> bytes:
        from updater.story_pool import ASSET_PATH_RE

        if not isinstance(asset, str) or not ASSET_PATH_RE.fullmatch(asset):
            raise StoryPoolError(f"unsafe pool asset reference: {asset!r}")
        try:
            return (pool_root / asset).read_bytes()
        except OSError as error:
            raise StoryPoolError(f"missing pool blob {asset}: {error}") from error

    files = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
    lang_groups = manifest.get("languages") if isinstance(manifest.get("languages"), dict) else {}

    def optional_doc(desc: Any) -> dict[str, Any] | None:
        if not isinstance(desc, dict) or not ("asset" in desc or "parts" in desc):
            return None
        try:
            doc = read_logical_document(desc, read_asset)
        except (StoryPoolError, OSError, ValueError, UnicodeDecodeError):
            # Descriptors themselves remain authoritative for templates; inline extraction is best-effort.
            return None
        return doc if isinstance(doc, dict) else None

    episode = optional_doc(files.get("episode.json"))
    story = optional_doc(files.get("story.json"))
    scene = optional_doc(files.get("scene.json"))
    ui_desc = files.get("ui/ui.json") or next(
        (group.get("files", {}).get("ui/ui.json") for group in lang_groups.values()
         if isinstance(group, dict) and isinstance(group.get("files"), dict) and "ui/ui.json" in group["files"]),
        None,
    )
    ui = optional_doc(ui_desc)
    host_doc = optional_doc(files.get("host/host.json"))
    ui_by_lang: dict[str, dict[str, Any]] = {}
    for lang in STORY_LANGUAGES:
        group = lang_groups.get(lang) if isinstance(lang_groups.get(lang), dict) else {}
        lang_ui = optional_doc((group.get("files") or {}).get("ui/ui.json") if isinstance(group.get("files"), dict) else None)
        if lang_ui is not None:
            ui_by_lang[lang] = lang_ui

    return build_story_media_map(
        manifest,
        episode,
        story,
        scene,
        ui,
        lang_groups,
        region=region,
        pool_dir=pool_dir,
        host=host_doc if host_doc is not None else (manifest.get("host") if isinstance(manifest.get("host"), dict) else None),
        ui_by_lang=ui_by_lang or None,
        adv_field_map=adv_field_map,
        write=True,
        publish_public_meta=publish_public_meta,
    )


def assemble_story_documents(
    media_map: Mapping[str, Any],
    lang: str,
    *,
    languages_templates: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Python reference assembler for one language's runtime `files` map from a media-map.

    Per-language extras from `languageFilesByLang[lang]` are merged BEFORE the templated
    `ui/ui.json`, `ui/languages.json`, `ui/fonts.json` and Overlay `ui/simple/*.json` descriptors
    so template entries always win over colliding static names.
    """
    files: dict[str, Any] = {}
    common = media_map.get("commonMediaFiles")
    if isinstance(common, Mapping):
        for key, desc in sorted(common.items()):
            files[key] = deepcopy(desc)

    lang_extra = media_map.get("languageFilesByLang")
    if isinstance(lang_extra, Mapping) and isinstance(lang_extra.get(lang), Mapping):
        for key, desc in sorted(lang_extra[lang].items()):
            files[key] = deepcopy(desc)

    base = media_map.get("baseTemplates") if isinstance(media_map.get("baseTemplates"), Mapping) else {}
    if isinstance(base.get("uiBase"), dict):
        files["ui/ui.json"] = deepcopy(base["uiBase"])

    languages_source = languages_templates if isinstance(languages_templates, Mapping) else base.get("languagesByLang")
    if isinstance(languages_source, Mapping) and isinstance(languages_source.get(lang), dict):
        files["ui/languages.json"] = deepcopy(languages_source[lang])

    fonts = base.get("fontsByLang") if isinstance(base.get("fontsByLang"), Mapping) else {}
    if isinstance(fonts.get(lang), dict):
        files["ui/fonts.json"] = deepcopy(fonts[lang])

    overlay = media_map.get("overlay")
    if isinstance(overlay, Mapping):
        if isinstance(overlay.get("hostDoc"), dict):
            files["host/host.json"] = deepcopy(overlay["hostDoc"])
        simple_ui = overlay.get("simpleUiByLang") if isinstance(overlay.get("simpleUiByLang"), Mapping) else {}
        simple_fonts = (
            overlay.get("simpleFontsByLang") if isinstance(overlay.get("simpleFontsByLang"), Mapping) else {}
        )
        if isinstance(simple_ui.get(lang), dict):
            files["ui/simple/ui.json"] = deepcopy(simple_ui[lang])
        if isinstance(simple_fonts.get(lang), dict):
            files["ui/simple/fonts.json"] = deepcopy(simple_fonts[lang])

    return files


def assemble_story_manifest(
    media_map: Mapping[str, Any],
    languages: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Reconstruct a thin-manifest-shaped document with `languages[lang].files` from a media-map."""
    lang_names = list(languages) if languages is not None else list(STORY_LANGUAGES)
    common = deepcopy(dict(media_map.get("commonMediaFiles") or {}))
    base = media_map.get("baseTemplates") if isinstance(media_map.get("baseTemplates"), Mapping) else {}
    if isinstance(base.get("uiBase"), dict):
        common["ui/ui.json"] = deepcopy(base["uiBase"])
    manifest: dict[str, Any] = {
        "format": "ournotes.story-manifest/2",
        "advId": media_map.get("advId"),
        "asset": media_map.get("asset"),
        "playbackMode": media_map.get("playbackMode", 0),
        "models": deepcopy(media_map.get("models") or {}),
        "audio": bool(media_map.get("audio", False)),
        "audioFormat": media_map.get("audioFormat"),
        "files": common,
        "languages": {
            lang: {"files": assemble_story_documents(media_map, lang)} for lang in lang_names
        },
    }
    return manifest


def _decode_pool_bytes(wire: bytes, asset: str) -> bytes:
    if wire.startswith(b"\x1f\x8b"):
        try:
            return gzip.decompress(wire)
        except OSError as error:
            raise StoryPoolError(f"gzip decompress failed for {asset}: {error}") from error
    return wire


def read_logical_document(
    descriptor: dict[str, Any],
    read_bytes: Callable[[str], bytes],
) -> Any:
    """Read a logical JSON document from a pool/source `{asset}` or `{parts}` descriptor."""
    if not isinstance(descriptor, dict):
        raise StoryPoolError("descriptor must be an object")
    if isinstance(descriptor.get("asset"), str):
        asset = descriptor["asset"]
        raw = _decode_pool_bytes(read_bytes(asset), asset)
        return json.loads(raw.decode("utf-8"))
    parts = descriptor.get("parts")
    if isinstance(parts, list) and parts:
        chunks: list[str] = []
        for part in parts:
            if not isinstance(part, (list, tuple)) or len(part) < 2:
                raise StoryPoolError("invalid descriptor part")
            key, asset = part[0], part[1]
            raw = _decode_pool_bytes(read_bytes(asset), asset)
            chunks.append(f"{json.dumps(key, ensure_ascii=False)}:{raw.decode('utf-8')}")
        return json.loads("{" + ",".join(chunks) + "}")
    raise StoryPoolError("descriptor has neither asset nor parts")


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="M8 adv-field-map and story media-map generator.")
    parser.add_argument("--csharp", help="Path to CSharp/AdvStory.cs (writes adv-field-map.json when --pool-dir is set)")
    parser.add_argument("--pool-dir", help="Pool root directory containing story-pool/")
    parser.add_argument("--field-map-out", help="Explicit output path for adv-field-map.json")
    parser.add_argument("--region", default="tw", help="Story region for media-map storage (default: tw)")
    parser.add_argument("--site-dir", help="Built story site directory to extract a media-map from")
    parser.add_argument("--adv-id", type=int, help="Story advId to extract with --site-dir")
    parser.add_argument("--write", action="store_true", help="Persist media-map/adv-field-map to disk")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    if not args.csharp and not (args.site_dir and args.adv_id):
        raise SystemExit("provide --csharp and/or --site-dir with --adv-id")
    if args.pool_dir and (args.csharp or args.write):
        args.write = True

    field_map = None
    if args.csharp:
        field_map = build_adv_field_map(args.csharp)
        if args.field_map_out:
            atomic_write_json(Path(args.field_map_out), field_map)
        if args.pool_dir and (args.write or not args.site_dir):
            write_adv_field_map(args.pool_dir, field_map)

    if args.site_dir and args.adv_id:
        if not args.pool_dir:
            raise SystemExit("--pool-dir is required with --site-dir")
        site_dir = Path(args.site_dir)
        read_local: Callable[[str], bytes] = lambda rel: (site_dir / rel).read_bytes()
        manifest = read_logical_document({"asset": f"stories/{args.adv_id}.json"}, read_local)
        files = manifest.get("files", {})
        lang_groups = manifest.get("languages", {})
        first_lang_files = next(iter(lang_groups.values())).get("files", {}) if lang_groups else {}
        episode = read_logical_document(files["episode.json"], read_local)
        story = read_logical_document(files["story.json"], read_local)
        scene = read_logical_document(files["scene.json"], read_local)
        ui_desc = files.get("ui/ui.json") or first_lang_files.get("ui/ui.json")
        ui = read_logical_document(ui_desc, read_local)
        host_doc = read_logical_document(files["host/host.json"], read_local) if "host/host.json" in files else None
        simple_desc = first_lang_files.get("ui/simple/ui.json") or files.get("ui/simple/ui.json")
        simple_doc = read_logical_document(simple_desc, read_local) if simple_desc else None
        simple_font_desc = first_lang_files.get("ui/simple/fonts.json") or files.get("ui/simple/fonts.json")
        simple_font_doc = read_logical_document(simple_font_desc, read_local) if simple_font_desc else None
        ui_by_lang = {}
        for lang in STORY_LANGUAGES:
            desc = lang_groups.get(lang, {}).get("files", {}).get("ui/ui.json") or ui_desc
            ui_by_lang[lang] = read_logical_document(desc, read_local)
        media_map = build_story_media_map(
            manifest,
            episode,
            story,
            scene,
            ui,
            lang_groups,
            region=args.region,
            pool_dir=args.pool_dir,
            host=host_doc,
            simple=simple_doc,
            simple_fonts=simple_font_doc,
            ui_by_lang=ui_by_lang,
            adv_field_map=field_map,
            write=args.write or not args.field_map_out,
        )
        print(json.dumps({"advId": media_map["advId"], "playbackMode": media_map["playbackMode"]}, ensure_ascii=False))
        return 0

    if field_map is not None:
        print(json.dumps(field_map, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
