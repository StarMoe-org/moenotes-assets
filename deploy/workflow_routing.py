"""Resolve language list for a release workflow dispatch event.

``repository_dispatch`` payloads may carry ``changed_regions`` as a list or a
comma-separated string. Only when every region is known do we restrict the
update to the affected languages; anything missing, empty or unknown safely
falls back to all five languages. ``workflow_dispatch`` continues to use its
explicit ``languages`` input.
"""
from __future__ import annotations

import argparse
import json
import sys


ALL_LANGUAGES = ("zh-cn", "zh-tw", "en-us", "ko-kr", "ja-jp")
REGION_LANGUAGES = {
    "hk-tw-mo": ("zh-cn", "zh-tw"),
    "en": ("en-us",),
    "kr": ("ko-kr",),
    "jp": ("ja-jp",),
}


def parse_changed_regions(value):
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text == "null":
            return None
        try:
            parsed = json.loads(text)
        except (ValueError, TypeError):
            parsed = text
        value = parsed
    if value is None:
        return None
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, (list, tuple)):
        regions = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("changed_regions entries must be strings")
            item = item.strip()
            if item:
                regions.append(item)
        return regions
    raise ValueError("changed_regions must be a list or string")


def parse_languages(value):
    if value is None:
        return []
    if isinstance(value, str):
        items = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        items = [item.strip() if isinstance(item, str) else item for item in value]
    else:
        raise ValueError("languages must be a list or comma-separated string")
    selected = []
    for item in items:
        if not item:
            continue
        if not isinstance(item, str) or item not in ALL_LANGUAGES:
            raise ValueError(f"unknown language: {item}")
        if item not in selected:
            selected.append(item)
    return selected


def resolve_languages(event_name, input_languages=None, changed_regions=None):
    if event_name == "repository_dispatch":
        try:
            regions = parse_changed_regions(changed_regions)
        except (ValueError, TypeError):
            return list(ALL_LANGUAGES)
        if not regions or any(region not in REGION_LANGUAGES for region in regions):
            return list(ALL_LANGUAGES)
        selected = []
        for region in regions:
            for language in REGION_LANGUAGES[region]:
                if language not in selected:
                    selected.append(language)
        return selected or list(ALL_LANGUAGES)
    selected = parse_languages(input_languages)
    return selected or list(ALL_LANGUAGES)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event", default="workflow_dispatch")
    parser.add_argument("--input-languages", default="")
    parser.add_argument("--changed-regions", default="")
    args = parser.parse_args(argv)
    try:
        languages = resolve_languages(args.event, args.input_languages, args.changed_regions)
    except ValueError as error:
        print(f"language routing failed: {error}", file=sys.stderr)
        return 2
    print(",".join(languages))
    return 0


if __name__ == "__main__":
    sys.exit(main())
