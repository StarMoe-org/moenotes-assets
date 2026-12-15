#!/usr/bin/python3
"""Forced-command gate for rsync uploads and validated publication requests."""
from __future__ import annotations

import os
import re
import shutil
import sys


UPLOAD_ROOT = "/mnt/storage/moenotes-assets/incoming"
RSYNC_PATH = "/usr/local/libexec/moenotes-assets/rrsync"
PUBLISHER = "/usr/local/sbin/moenotes-assets-publish"
SUDO = "/usr/bin/sudo"
_REVISION = re.compile(r"publish ([0-9a-f]{64})")


def main() -> int:
    original = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    if original.startswith("rsync --server "):
        if not os.path.isfile(RSYNC_PATH) or shutil.which("rsync") is None:
            return 126
        os.execv(RSYNC_PATH, [RSYNC_PATH, "-wo", "-no-del", UPLOAD_ROOT])
    match = _REVISION.fullmatch(original)
    if match:
        os.execv(SUDO, [SUDO, "-n", PUBLISHER, "publish", match.group(1),
                        "--upload-owner", "moenotes-assets-deploy", "--upload-group", "moenotes-assets-upload",
                        "--serve-group", "www-data"])
    print("unsupported deployment command", file=sys.stderr)
    return 126


if __name__ == "__main__":
    sys.exit(main())
