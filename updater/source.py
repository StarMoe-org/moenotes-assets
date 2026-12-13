import json
import os
import subprocess
from contextlib import contextmanager
from pathlib import Path


class SourceError(RuntimeError):
    pass


class AssetSource:
    def __init__(self, process):
        self.process = process

    def request(self, action, **args):
        self.process.stdin.write(json.dumps(dict(action=action, **args)) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("C# source exited before replying")
        reply = json.loads(line)
        if "error" in reply:
            raise SourceError(reply["error"])
        return reply

    def plan(self, region, locale, known=None):
        return self.request("plan", region=region, locale=locale, known=known)

    def plan_scores(self, region, locale, known=None):
        return self.request("plan", scope="scores", region=region, locale=locale, known=known)

    def plan_assets(self, region, locale, converter, prefix, keys, known=None):
        return self.request("plan", scope="assets", region=region, locale=locale, converter=converter,
                            prefix=prefix, keys=keys, known=known)

    def plan_bgm(self, region, locale, keys, known=None):
        return self.request("plan", scope="bgm", region=region, locale=locale, keys=keys, known=known)

    def extract(self, key):
        result = self.request("extract", key=key)
        files = list(result["files"])
        files.extend(result[k] for k in ("astc", "raw") if result.get(k))
        for file in files:
            file["data"] = Path(file.pop("path")).read_bytes()
        return result

    def finish(self):
        result = self.request("finish")
        if self.process.wait(timeout=60):
            raise RuntimeError("C# source failed to close")
        return result


@contextmanager
def open_source(assembly, config):
    # The extraction worker needs no access to the publisher's AWS environment.
    env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AWS_")}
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
