"""Compact 3D chart livescene packing ($meshRef / $fontRef) with fail-closed expansion."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
from typing import Any

LIVESCENE_PACK_FORMAT = "moenotes.livescene-pack/1"


def _canonical_bytes(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _is_ref_object(obj: dict[str, Any]) -> bool:
    keys = set(obj.keys())
    return keys == {"$fontRef"} or keys == {"$meshRef"}


def pack_livescene_document(scene_doc: dict[str, Any]) -> dict[str, Any]:
    """Hoist m_fontAsset and m_Mesh subtrees into canonical-hash keyed tables.

    Replaces inline occurrences with {"$fontRef": key} / {"$meshRef": key} and stamps
    "$compact". Verifies lossless expansion before returning.
    """
    if not isinstance(scene_doc, dict):
        raise ValueError("scene_doc must be a JSON object")

    font_assets: dict[str, Any] = {}
    meshes: dict[str, Any] = {}

    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(item) for item in node]
        if not isinstance(node, dict):
            return node
        out: dict[str, Any] = {}
        for key, value in node.items():
            if key == "m_fontAsset" and isinstance(value, dict) and not _is_ref_object(value):
                digest = hashlib.sha256(_canonical_bytes(value)).hexdigest()
                font_assets[digest] = deepcopy(value)
                out[key] = {"$fontRef": digest}
            elif key == "m_Mesh" and isinstance(value, dict) and not _is_ref_object(value):
                digest = hashlib.sha256(_canonical_bytes(value)).hexdigest()
                meshes[digest] = deepcopy(value)
                out[key] = {"$meshRef": digest}
            else:
                out[key] = walk(value)
        return out

    packed = walk(scene_doc)
    packed["$compact"] = LIVESCENE_PACK_FORMAT
    packed["fontAssets"] = font_assets
    packed["meshes"] = meshes

    expanded = expand_livescene_document(packed)
    if expanded != scene_doc:
        raise ValueError("livescene pack round-trip verification failed")
    return packed


def expand_livescene_document(packed_doc: dict[str, Any]) -> dict[str, Any]:
    """Fail-closed expansion returning fresh deep-cloned inline objects (no aliasing)."""
    if not isinstance(packed_doc, dict):
        raise ValueError("packed livescene document must be an object")

    fonts = packed_doc.get("fontAssets", {})
    meshes = packed_doc.get("meshes", {})
    if fonts is None:
        fonts = {}
    if meshes is None:
        meshes = {}
    if not isinstance(fonts, dict) or not isinstance(meshes, dict):
        raise ValueError("livescene fontAssets/meshes tables must be objects")

    memo_fonts: dict[str, Any] = {}
    memo_meshes: dict[str, Any] = {}
    visiting: set[str] = set()

    def expand_entry(kind: str, key: str, value: Any) -> Any:
        memo = memo_fonts if kind == "font" else memo_meshes
        if key in memo:
            return memo[key]
        tag = f"{kind}:{key}"
        if tag in visiting:
            raise ValueError(f"cyclic livescene reference for {kind} key {key}")
        visiting.add(tag)
        try:
            resolved = expand_node(value, False)
            memo[key] = resolved
            return resolved
        finally:
            visiting.discard(tag)

    def expand_node(node: Any, is_root: bool) -> Any:
        if isinstance(node, list):
            return [expand_node(item, False) for item in node]
        if not isinstance(node, dict):
            return node

        has_font_ref = "$fontRef" in node
        has_mesh_ref = "$meshRef" in node
        if has_font_ref or has_mesh_ref:
            if len(node) != 1 or (has_font_ref and has_mesh_ref):
                raise ValueError(f"malformed livescene ref object: {node!r}")
            if has_font_ref:
                kind, table, key = "font", fonts, node["$fontRef"]
            else:
                kind, table, key = "mesh", meshes, node["$meshRef"]
            if not isinstance(key, str) or not key:
                raise ValueError(f"malformed {kind} ref key: {key!r}")
            if key not in table:
                raise ValueError(f"missing {kind} ref key in livescene pack: {key}")
            # deepcopy at the boundary so callers never share mutable runtime subtrees.
            return deepcopy(expand_entry(kind, key, table[key]))

        out: dict[str, Any] = {}
        for k, v in node.items():
            if is_root and k in ("$compact", "fontAssets", "meshes"):
                continue
            out[k] = expand_node(v, False)
        return out

    return expand_node(packed_doc, True)
