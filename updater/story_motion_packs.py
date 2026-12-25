"""S3 Live2D core prefab + per-motion pack splitting and reference reassembly.

Story playback stays 100% synchronous at runtime: callers pre-fetch the needed motion
packs and merge them back into a complete, standard Live2D prefab before AssetStore or
Live2DCharacter ever sees it. Only the Live2D Viewer lazy-loads packs via ensureMotion.
"""
from __future__ import annotations

from copy import deepcopy
import gzip
import hashlib
import json
from pathlib import Path
from typing import Any, Iterable

from updater.story_pool import atomic_write_bytes

MOTION_PACK_FORMAT = "moenotes.live2d-motion-pack/1"


def _is_record(value: Any) -> bool:
    return isinstance(value, dict)


def _is_default_value(value: Any) -> bool:
    """Mirror C# AdvStory.Default (empty dict {} is not a default value)."""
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


def _canonical_json_bytes(document: Any) -> bytes:
    return json.dumps(document, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _component_of(prefab: dict[str, Any], cls: str) -> dict[str, Any] | None:
    nodes = prefab.get("nodes")
    if isinstance(nodes, list):
        # Prefer the root node, then any node carrying the component.
        ordered = []
        root = next(
            (n for n in nodes if isinstance(n, dict) and isinstance(n.get("path"), str) and "/" not in n["path"]),
            None,
        )
        if root is not None:
            ordered.append(root)
        ordered.extend(n for n in nodes if isinstance(n, dict) and n is not root)
        for node in ordered:
            comps = node.get("components")
            if not isinstance(comps, list):
                continue
            for comp in comps:
                if isinstance(comp, dict) and (comp.get("class") == cls or comp.get("type") == cls):
                    return comp
    return None


def _motion_list_ref(prefab: dict[str, Any], *, create: bool = False) -> tuple[dict[str, Any], str]:
    comp = _component_of(prefab, "Live2DCharacter")
    target = comp if comp is not None else prefab
    if isinstance(target.get("_motionList"), list) or (create and "_motionList" not in target and "motions" not in target):
        if create and not isinstance(target.get("_motionList"), list):
            target["_motionList"] = []
        return target, "_motionList"
    if isinstance(target.get("motions"), list):
        return target, "motions"
    if create:
        target["_motionList"] = []
        return target, "_motionList"
    # Empty immutable fallback when prefab has no motion list yet.
    return target, "_motionList"


def _motion_list_get(prefab: dict[str, Any]) -> list[Any]:
    container, key = _motion_list_ref(prefab, create=False)
    value = container.get(key)
    return value if isinstance(value, list) else []


def _motion_list_set(prefab: dict[str, Any], items: list[Any]) -> None:
    container, key = _motion_list_ref(prefab, create=True)
    container[key] = items


def _fade_lists_get(prefab: dict[str, Any]) -> tuple[list[Any], list[Any]]:
    comp = _component_of(prefab, "CubismFadeController")
    if comp is not None:
        fl = comp.get("CubismFadeMotionList")
        if isinstance(fl, dict):
            ids = fl.get("MotionInstanceIds", fl.get("motionInstanceIds", []))
            objs = fl.get("CubismFadeMotionObjects", fl.get("fades", []))
            return (ids if isinstance(ids, list) else [], objs if isinstance(objs, list) else [])
        fades = comp.get("fades")
        if isinstance(fades, list):
            ids = comp.get("motionInstanceIds", comp.get("MotionInstanceIds", []))
            return (ids if isinstance(ids, list) else [], fades)
    fl = prefab.get("CubismFadeMotionList")
    if isinstance(fl, dict):
        ids = fl.get("MotionInstanceIds", fl.get("motionInstanceIds", []))
        objs = fl.get("CubismFadeMotionObjects", fl.get("fades", []))
        return (ids if isinstance(ids, list) else [], objs if isinstance(objs, list) else [])
    ids = prefab.get("motionInstanceIds", [])
    fades = prefab.get("fades", [])
    return (ids if isinstance(ids, list) else [], fades if isinstance(fades, list) else [])


def _fade_lists_set(prefab: dict[str, Any], ids: list[Any], objs: list[Any]) -> None:
    comp = _component_of(prefab, "CubismFadeController")
    if comp is not None:
        fl = comp.get("CubismFadeMotionList")
        if isinstance(fl, dict):
            ids_key = "MotionInstanceIds" if "MotionInstanceIds" in fl or "motionInstanceIds" not in fl else "motionInstanceIds"
            objs_key = (
                "CubismFadeMotionObjects"
                if "CubismFadeMotionObjects" in fl or "fades" not in fl
                else "fades"
            )
            fl[ids_key] = ids
            fl[objs_key] = objs
            return
        if isinstance(comp.get("fades"), list) or "CubismFadeMotionList" not in comp:
            if "fades" in comp and "motionInstanceIds" in comp:
                comp["motionInstanceIds"] = ids
                comp["fades"] = objs
                return
        comp["CubismFadeMotionList"] = {"MotionInstanceIds": ids, "CubismFadeMotionObjects": objs}
        return
    if isinstance(prefab.get("CubismFadeMotionList"), dict):
        fl = prefab["CubismFadeMotionList"]
        fl["MotionInstanceIds"] = ids
        fl["CubismFadeMotionObjects"] = objs
        return
    prefab["CubismFadeMotionList"] = {"MotionInstanceIds": ids, "CubismFadeMotionObjects": objs}


def _clip_instance_id(clip: Any) -> Any:
    if not isinstance(clip, dict):
        return None
    events = clip.get("events")
    if isinstance(events, list):
        for ev in reversed(events):
            if isinstance(ev, dict) and ev.get("functionName") == "InstanceId" and "intParameter" in ev:
                return ev["intParameter"]
    if "instanceId" in clip:
        return clip["instanceId"]
    return None


def _clip_name(clip: Any, pack: dict[str, Any] | None = None) -> str:
    if isinstance(clip, dict) and isinstance(clip.get("clip"), str) and clip["clip"]:
        return clip["clip"]
    if pack:
        for key in ("name", "motionName"):
            if isinstance(pack.get(key), str) and pack[key]:
                return pack[key]
    return ""


def _find_fade_for_clip(
    clip: dict[str, Any],
    index: int,
    ids: list[Any],
    objs: list[Any],
) -> Any | None:
    name = _clip_name(clip)
    cid = _clip_instance_id(clip)
    if 0 <= index < len(ids) and ids[index] == cid and index < len(objs) and isinstance(objs[index], dict):
        return objs[index]
    if cid is not None:
        for k, value in enumerate(ids):
            if value == cid and k < len(objs) and isinstance(objs[k], dict):
                return objs[k]
    target_obj_name = f"{name}.fade"
    for fade in objs:
        if isinstance(fade, dict) and fade.get("m_Name") == target_obj_name:
            return fade
    return None


def split_model_prefab_to_motion_packs(
    prefab_doc: dict[str, Any],
    *,
    default_motions: Iterable[str] | None = None,
    pool_assets_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Split a standard Live2D prefab into a core prefab and per-motion packs.

    The core prefab keeps all nodes/bindings/materials/physics/expressions, the model's
    DefaultMotionName (plus ``default_motions``), non-clip parameter-loop fades, a light
    ``motionNames`` list of all original clip names, and (when blobs are written)
    ``motionIndex``. ``pool_assets_dir`` is the pool's on-disk ``assets/`` directory;
    returned descriptor ``asset`` paths are pool-relative ``assets/<sha>.json.gz``.
    """
    if not isinstance(prefab_doc, dict):
        raise ValueError("prefab_doc must be an object")

    original_clips = [deepcopy(c) for c in _motion_list_get(prefab_doc) if isinstance(c, dict)]
    original_ids, original_objs = _fade_lists_get(prefab_doc)
    fade_ids = list(original_ids)
    fade_objs = list(original_objs)

    defaults = {d for d in (default_motions or ()) if isinstance(d, str) and d}
    ch_comp = _component_of(prefab_doc, "Live2DCharacter") or {}
    model_default = ch_comp.get("DefaultMotionName")
    if isinstance(model_default, str) and model_default:
        defaults.add(model_default)
    if not defaults and original_clips:
        # Never leave a Live2D prefab without a default clip.
        defaults.add(_clip_name(original_clips[0]))

    kept_clips: list[dict[str, Any]] = []
    kept_indices: list[int] = []
    packs: list[dict[str, Any]] = []
    kept_ids: set[Any] = set()

    for idx, clip in enumerate(original_clips):
        name = _clip_name(clip)
        if not name:
            continue
        if name in defaults:
            kept_clips.append(clip)
            kept_indices.append(idx)
            cid = _clip_instance_id(clip)
            if cid is not None:
                kept_ids.add(cid)
        else:
            cid = _clip_instance_id(clip)
            fade = _find_fade_for_clip(clip, idx, fade_ids, fade_objs)
            packs.append(
                {
                    "format": MOTION_PACK_FORMAT,
                    "name": name,
                    "clip": deepcopy(clip),
                    "fade": deepcopy(fade) if isinstance(fade, dict) else None,
                    "instanceId": cid,
                    "order": idx,
                }
            )

    removed_exclusive_ids = {
        p["instanceId"] for p in packs if p.get("instanceId") is not None and p["instanceId"] not in kept_ids
    }
    removed_names = {p["name"] for p in packs}
    removed_obj_names = {f"{n}.fade" for n in removed_names}

    next_fade_ids: list[Any] = []
    next_fade_objs: list[Any] = []
    pair_count = max(len(fade_ids), len(fade_objs))
    for k in range(pair_count):
        fid = fade_ids[k] if k < len(fade_ids) else None
        fobj = fade_objs[k] if k < len(fade_objs) else None
        fobj_name = fobj.get("m_Name") if isinstance(fobj, dict) else None
        is_removed_clip_fade = (fid is not None and fid in removed_exclusive_ids) or (
            fobj_name is not None and fobj_name in removed_obj_names and fid not in kept_ids
        )
        if not is_removed_clip_fade:
            next_fade_ids.append(fid)
            next_fade_objs.append(deepcopy(fobj))

    core_prefab = deepcopy(prefab_doc)
    _motion_list_set(core_prefab, deepcopy(kept_clips))
    _fade_lists_set(core_prefab, next_fade_ids, next_fade_objs)

    motion_names: list[str] = []
    seen_names: set[str] = set()
    for clip in original_clips:
        name = _clip_name(clip)
        if name and name not in seen_names:
            seen_names.add(name)
            motion_names.append(name)
    core_prefab["motionNames"] = motion_names

    motion_index: dict[str, dict[str, Any]] = {}
    if pool_assets_dir is not None:
        assets_dir = Path(pool_assets_dir)
        assets_dir.mkdir(parents=True, exist_ok=True)
        for pack in packs:
            raw = _canonical_json_bytes(pack)
            digest = hashlib.sha256(raw).hexdigest()
            stored_bytes = gzip.compress(raw, compresslevel=6, mtime=0)
            asset = f"assets/{digest}.json.gz"
            target = assets_dir / f"{digest}.json.gz"
            atomic_write_bytes(target, stored_bytes)
            if gzip.decompress(stored_bytes) != raw:
                raise ValueError(f"gzip round-trip failed for motion {pack['name']}")
            motion_index[pack["name"]] = {
                "asset": asset,
                "size": len(raw),
                "stored": len(stored_bytes),
            }
        core_prefab["motionIndex"] = deepcopy(motion_index)

    return {
        "core_prefab": core_prefab,
        "packs": packs,
        "motion_index": motion_index,
        "motion_names": motion_names,
    }


def _pack_sort_key(pack: dict[str, Any]) -> tuple[int, str]:
    order = pack.get("order")
    rank = order if isinstance(order, int) and not isinstance(order, bool) else 0x7FFFFFFF
    name = _clip_name(pack.get("clip"), pack)
    return (rank, name)


def merge_motion_packs_into_prefab(
    core_prefab: dict[str, Any],
    packs: Iterable[dict[str, Any]] | dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Reference mirror of TS mergeMotionPacksIntoPrefab (pure; never mutates inputs)."""
    if not isinstance(core_prefab, dict):
        raise ValueError("core_prefab must be an object")
    merged = deepcopy(core_prefab)
    if isinstance(packs, dict):
        pack_list = list(packs.values())
    else:
        pack_list = list(packs or [])
    pack_list = [p for p in pack_list if isinstance(p, dict)]
    if not pack_list:
        return merged
    pack_list.sort(key=_pack_sort_key)

    motion_list = [deepcopy(c) for c in _motion_list_get(merged)]
    existing_names = {_clip_name(c) for c in motion_list if _clip_name(c)}

    raw_ids, raw_objs = _fade_lists_get(merged)
    fade_ids = list(raw_ids)
    fade_objs = [deepcopy(o) for o in raw_objs]
    while len(fade_objs) < len(fade_ids):
        fade_objs.append(None)

    def add_fade(instance_id: Any, fade: Any) -> None:
        if not isinstance(fade, dict):
            return
        if instance_id is not None:
            for k, existing_id in enumerate(fade_ids):
                if existing_id == instance_id:
                    if k >= len(fade_objs) or not isinstance(fade_objs[k], dict):
                        fade_objs[k] = deepcopy(fade)
                    return
            fade_ids.append(instance_id)
            fade_objs.append(deepcopy(fade))
        else:
            fade_name = fade.get("m_Name")
            for existing in fade_objs:
                if isinstance(existing, dict) and fade_name is not None and existing.get("m_Name") == fade_name:
                    return
            fade_ids.append(None)
            fade_objs.append(deepcopy(fade))

    for pack in pack_list:
        raw_clip = pack.get("clip")
        clip_obj: dict[str, Any] | None = None
        if isinstance(raw_clip, dict):
            clip_obj = deepcopy(raw_clip)
        elif isinstance(pack.get("streamed"), dict) or isinstance(pack.get("bindings"), list):
            clip_obj = deepcopy({k: v for k, v in pack.items() if k not in ("fade", "instanceId", "format", "order")})

        name = _clip_name(clip_obj, pack) if clip_obj is not None else _clip_name(None, pack)
        cid = pack.get("instanceId")
        if cid is None and clip_obj is not None:
            cid = _clip_instance_id(clip_obj)

        if clip_obj is not None:
            if not clip_obj.get("clip") and name:
                clip_obj["clip"] = name
            if name and name not in existing_names:
                motion_list.append(clip_obj)
                existing_names.add(name)
            add_fade(cid, pack.get("fade"))
        else:
            add_fade(cid, pack.get("fade"))

    _motion_list_set(merged, motion_list)
    _fade_lists_set(merged, fade_ids, fade_objs)
    return merged


def extract_needed_motions(
    episode_commands: Any,
    *,
    default_motions: Iterable[str] = (),
) -> list[str]:
    """Non-ignored Motion / MotionLoop MotionName values union default_motions, sorted."""
    if isinstance(episode_commands, dict):
        rows = episode_commands.get("commands", [])
    elif isinstance(episode_commands, list):
        rows = episode_commands
    else:
        rows = []

    needed: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _is_truthy(row.get("IgnoreData", row.get("_ignoreData"))):
            continue
        cmd = row.get("cmd")
        if cmd is None:
            cmd = row.get("command", row.get("Command"))
        if cmd not in ("Motion", "MotionLoop"):
            continue
        name = row.get("MotionName", row.get("_motionName"))
        if isinstance(name, str) and name:
            needed.add(name)

    for name in default_motions or ():
        if isinstance(name, str) and name:
            needed.add(name)
    return sorted(needed)
