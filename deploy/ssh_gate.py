#!/usr/bin/python3
"""Forced-command gate for rsync uploads and validated publication requests."""
from __future__ import annotations

import os
import re
import shutil
import sys


UPLOAD_ROOT = "/mnt/storage/moenotes-assets/incoming"
STORE_CACHE_ROOT = "/mnt/storage/moenotes-assets/store-cache"
POOL_ROOT = "/mnt/storage/moenotes-assets/pool"
RSYNC_PATH = "/usr/local/libexec/moenotes-assets/rrsync"
PUBLISHER = "/usr/local/sbin/moenotes-assets-publish"
SUDO = "/usr/bin/sudo"
_REVISION = re.compile(r"publish ([0-9a-f]{64})")
_DELTA = re.compile(r"publish-delta ([0-9a-f]{16,64}) ([A-Za-z0-9_.:/-]{1,128})")


def _exec_rrsync(mode: list[str], root: str, rewritten_command: str | None = None) -> int:
    if not os.path.isfile(RSYNC_PATH) or shutil.which("rsync") is None:
        return 126
    if rewritten_command is not None:
        os.environ["SSH_ORIGINAL_COMMAND"] = rewritten_command
    os.execv(RSYNC_PATH, [RSYNC_PATH, *mode, root])
    return 126


def main() -> int:
    original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if original.startswith("rsync --server "):
        return _exec_rrsync(["-wo", "-no-del"], UPLOAD_ROOT)
    if original.startswith("store-pull --server --sender "):
        return _exec_rrsync(["-ro"], STORE_CACHE_ROOT, "rsync" + original[len("store-pull"):])
    if original.startswith("store-push --server ") and " --sender " not in original:
        return _exec_rrsync(["-wo", "-no-del"], STORE_CACHE_ROOT, "rsync" + original[len("store-push"):])
    if original.startswith("pool-pull --server --sender "):
        return _exec_rrsync(["-ro"], POOL_ROOT, "rsync" + original[len("pool-pull"):])
    if original.startswith("pool-push --server ") and " --sender " not in original:
        return _exec_rrsync(["-wo", "-no-del"], POOL_ROOT, "rsync" + original[len("pool-push"):])
    match = _REVISION.fullmatch(original)
    if match:
        os.execv(SUDO, [SUDO, "-n", PUBLISHER, "publish", match.group(1),
                        "--upload-owner", "moenotes-assets-deploy", "--upload-group", "moenotes-assets-upload",
                        "--serve-group", "www-data"])
    delta = _DELTA.fullmatch(original)
    if delta:
        os.execv(SUDO, [SUDO, "-n", PUBLISHER, "publish-delta", delta.group(1),
                        "--source", delta.group(2),
                        "--upload-owner", "moenotes-assets-deploy", "--upload-group", "moenotes-assets-upload",
                        "--serve-group", "www-data"])
    print("unsupported deployment command", file=sys.stderr)
    return 126


if __name__ == "__main__":
    sys.exit(main())
