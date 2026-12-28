import json
import os
import queue
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .diagnostics import emit


REQUEST_HEARTBEAT_SECS = 30
SLOW_REQUEST_MS = 20000
CATALOG_BATCH_SIZE = 64


class SourceError(RuntimeError):
    pass


class AssetSource:
    def __init__(self, process):
        self.process = process
        self.responses = queue.Queue()
        self.reader = threading.Thread(target=self._read_responses, daemon=True)
        self.reader.start()

    def _read_responses(self):
        try:
            for line in self.process.stdout:
                self.responses.put(line)
        except Exception as error:
            self.responses.put(error)
        finally:
            self.responses.put(None)

    def request(self, action, **args):
        started = time.monotonic()
        context = dict(action=action, scope=args.get("scope"), region=args.get("region"),
                       locale=args.get("locale"), key=args.get("key"), converter=args.get("converter"))
        if action == "plan":
            emit("source.plan.start", **context, count=len(args.get("keys") or []))
        try:
            self.process.stdin.write(json.dumps(dict(action=action, **args)) + "\n")
            self.process.stdin.flush()
            while True:
                try:
                    response = self.responses.get(timeout=REQUEST_HEARTBEAT_SECS)
                except queue.Empty:
                    emit("source.request.wait", **context,
                         elapsed_ms=int((time.monotonic() - started) * 1000))
                    continue
                if response is None:
                    raise RuntimeError("C# source exited before replying")
                if isinstance(response, Exception):
                    raise response
                reply = json.loads(response)
                break
        except Exception as error:
            emit("source.request.failed", **context, error_type=type(error).__name__,
                 elapsed_ms=int((time.monotonic() - started) * 1000))
            raise
        elapsed_ms = int((time.monotonic() - started) * 1000)
        if "error" in reply:
            emit("source.request.failed", **context, error_type="SourceError", elapsed_ms=elapsed_ms)
            raise SourceError(reply["error"])
        if action == "plan":
            count = len(reply.get("items", []))
            if context["scope"] == "catalog":
                count = sum(len(group.get("items", [])) for group in reply.get("groups", []))
            emit("source.plan.done", **context, count=count,
                 status="unchanged" if reply.get("unchanged") else "planned", elapsed_ms=elapsed_ms)
        elif action in ("extract", "extract_batch") and elapsed_ms >= SLOW_REQUEST_MS:
            emit("source.request.slow", **context, elapsed_ms=elapsed_ms)
        return reply

    def plan(self, region, locale, known=None):
        return self.request("plan", region=region, locale=locale, known=known)

    def plan_scores(self, region, locale, known=None):
        return self.request("plan", scope="scores", region=region, locale=locale, known=known)

    def plan_assets(self, region, locale, converter, prefix, keys, known=None):
        return self.request("plan", scope="assets", region=region, locale=locale, converter=converter,
                            prefix=prefix, keys=keys, known=known)

    def plan_catalog(self, region, locale, known=None, *, skip_stories=False):
        return self.request("plan", scope="catalog", region=region, locale=locale, known=known, skip_stories=skip_stories)

    def plan_bgm(self, region, locale, keys, known=None):
        return self.request("plan", scope="bgm", region=region, locale=locale, keys=keys, known=known)

    def build_player(self, *, skip_stories=False, prior_items=None):
        options = {"prior_items": prior_items} if prior_items else {}
        result = self.request("player", skip_stories=skip_stories, **options)
        if not isinstance(result.get("path"), str):
            raise SourceError("Player builder returned no local output")
        return result

    def build_stories(self, *, story_ids=None, story_skip_ids=None, story_batch_limit=None, story_regions=None,
                      isolate_story_errors=False):
        args = dict(skip_stories=False, stories_only=True)
        if story_ids is not None:
            args["story_ids"] = [int(value) for value in story_ids]
        if story_skip_ids is not None:
            args["story_skip_ids"] = [int(value) for value in story_skip_ids]
        if story_batch_limit is not None:
            args["story_batch_limit"] = int(story_batch_limit)
        if story_regions is not None:
            args["story_regions"] = [str(value) for value in story_regions]
        if isolate_story_errors:
            args["isolate_story_errors"] = True
        result = self.request("player", **args)
        count = result.get("story_count")
        if type(count) is not int or count < 0:
            raise SourceError("Story builder returned invalid counts")
        if count == 0:
            if result.get("story_models") not in (0, None) or result.get("path") not in (None, ""):
                raise SourceError("Story builder returned partial empty output")
            return result
        if not isinstance(result.get("path"), str):
            raise SourceError("Story builder returned no local output")
        return result

    @staticmethod
    def _read_files(result):
        files = list(result["files"])
        files.extend(result[k] for k in ("astc", "raw") if result.get(k))
        for file in files:
            file["data"] = Path(file.pop("path")).read_bytes()
        return result

    def extract(self, key):
        return self._read_files(self.request("extract", key=key))

    def extract_many(self, keys):
        # The response carries descriptors, not payloads. Validate all key bindings first,
        # then read one resource at a time so large media do not accumulate in Python.
        keys = list(keys)
        if not 1 <= len(keys) <= CATALOG_BATCH_SIZE or len(set(keys)) != len(keys):
            raise ValueError("Invalid catalog batch size or duplicate key")
        rows = self.request("extract_batch", keys=keys).get("items")
        if (not isinstance(rows, list) or len(rows) != len(keys)
                or any(not isinstance(row, dict) or row.get("key") != key
                       or not ((isinstance(row.get("result"), dict) and row.get("error") is None)
                               or (row.get("result") is None and isinstance(row.get("error"), str) and row["error"]))
                       for key, row in zip(keys, rows))):
            raise SourceError("Catalog batch response does not match requested keys")
        for row in rows:
            if row.get("error") is not None:
                result = SourceError(row["error"])
            else:
                try:
                    result = self._read_files(row.pop("result"))
                except (OSError, KeyError, TypeError, ValueError):
                    result = SourceError("Invalid catalog asset file response")
            yield row["key"], result
            del result

    def finish(self):
        result = self.request("finish")
        if self.process.wait(timeout=60):
            raise RuntimeError("C# source failed to close")
        return result


@contextmanager
def open_source(assembly, config):
    # The C# source process never receives publisher, Playfetch-account, or Mihomo subscription credentials.
    blocked = {"VERSION", "DEFAULT", "ACCOUNTS", "SUBSCRIBE_URL", "PLAYFETCH_CREDENTIALS",
               "PLAYFETCH_CREDENTIALS_B64", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"}
    prefixes = ("AWS_", "ACCOUNTS_", "MOENOTES_PLAYFETCH_")
    env = {k: v for k, v in os.environ.items()
           if k.upper() not in blocked and not k.upper().startswith(prefixes)}
    with subprocess.Popen(["dotnet", assembly, "asset-source", config], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8") as proc:
        try:
            yield AssetSource(proc)
        finally:
            proc.stdin.close()
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
