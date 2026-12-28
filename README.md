# moenotes-assets

C# / .NET 10 service and CLI for retrieving and exporting Our Notes Android assets.
It parses Addressables binary-v2 catalogs, downloads and decrypts dependencies,
and exports TextAsset content, PNG/WebP image pairs, AAC audio and VP9/H.264 MP4 video.

This is an independent interoperability project. The C# service runs without a game login,
player credentials, Unity Editor, Python, a Rust runtime or a proprietary CRI plugin.

The optional Python 3.13 updater publishes jackets, scores, music statistics, replays and all supported
general Catalog assets from the five canonical sources to an isolated store with `--scope all --replay`.
Use `--scope assets` with repeated `--asset` options for a deliberately limited selection. After building,
run
`python -B -m updater.release --store "$store"` to verify all languages and activate one root revision.
The root includes selected media when present. Export a local site with
`python -B -m updater.music_site --require-root --store "$store" --language zh-cn --output "$site"`.
For a single switch across languages, run `python -B -m updater.site --store "$store" --output "$combined"`.
To pin a format 2 chart and model site, add `--player "$chart_site"` to `updater.release` on each promotion.
Run `updater.site` without `--player` to export the stored files. Save the root revision for rollback.
`python -B -m updater.release --store "$store" --rollback "$revision"` restores a pinned player without its source directory.
Run the export again to switch the site. Read the outer `build.json` to locate the immutable `siteRoot`.
Use separate output directories outside the store for each export mode.
Local checks covered five-language music snapshots, rollback with synthetic player files and equal-size stage replacements in both local base formats.
Live2D checks covered local APK extraction and rebuild decisions after APK or catalog hash changes. The main-site replay engine completed all 2,020 five-language catalog entries. Rendering still needs a complete stage and model build.
See [通用资源导出器进度与接入方案](docs/ASSET_UPDATER.md) for the five-language acceptance results,
rollback commands, known limits and the integration roadmap.

## Build and run

Install the **.NET 10 SDK** and FFmpeg/ffprobe with AAC and libx264 on PATH.
Windows and Linux are supported targets.

```sh
dotnet restore MoenotesAssets.slnx --locked-mode
dotnet build MoenotesAssets.slnx -c Release
cp config.example.toml config.toml
# Set cdn_root to the authorized CDN root for your selected region.
dotnet run --project CSharp -c Release --no-build -- serve config.toml
```

The listener defaults to `127.0.0.1:8091`. All configuration fields are validated;
unknown TOML keys fail at startup. `cdn_root`, region, locale and resource version
are explicit. JP uses anonymous Version to obtain CDN download authentication; player login is not implemented.

Set the **`MOENOTES_API_KEY` environment variable** before starting the HTTP server.
All POST requests, task queries and storage statistics require
`Authorization: Bearer <key>`. Without a configured key these routes return 503;
missing/incorrect credentials return 401. Browsing, manifests, files and health
checks remain public. Use HTTPS and keep the key out of public frontend code.
CLI commands operate locally and do not require an API key.

## CLI

Commands operate on the configured local store. Only one service or CLI process
can own a data directory at a time. Use HTTP while the server is running.

```sh
dotnet run --project CSharp -- refresh config.toml
dotnet run --project CSharp -- update config.toml   # check version_url, unpack new releases
dotnet run --project CSharp -- list config.toml 'Live/MusicScore/'
dotnet run --project CSharp -- export config.toml 'Live/MusicScore/0007/0007_03'
dotnet run --project CSharp -- export config.toml --prefix 'Live/MusicScore/'
```

`refresh` and `export` wait for completion and print the final task as JSON.
Exit codes: 0 success, 1 failure/partial export, 2 usage, 130 cancelled export.
Ctrl+C cancels active CLI work. `list` returns up to 1000 entries; use HTTP for
pagination. `--version` prints the application version.

## HTTP

```sh
curl -X POST http://127.0.0.1:8091/catalog/refresh -H "Authorization: Bearer $MOENOTES_API_KEY"
curl http://127.0.0.1:8091/tasks/TASK_ID -H "Authorization: Bearer $MOENOTES_API_KEY"
curl 'http://127.0.0.1:8091/assets?prefix=Live%2FMusicScore%2F&limit=20'
curl -X POST http://127.0.0.1:8091/exports \
  -H "Authorization: Bearer $MOENOTES_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"keys":["Live/MusicScore/0007/0007_03"]}'
curl http://127.0.0.1:8091/tasks/TASK_ID -H "Authorization: Bearer $MOENOTES_API_KEY"
curl http://127.0.0.1:8091/exports/EXPORT_ID
curl http://127.0.0.1:8091/files/FILE_ID -o chart.json
curl http://127.0.0.1:8091/zh-Hant/Live/MusicScore/0007/0007_03/   # files by asset path
```

POST requests return `202` and a task ID. GET never starts downloads.
See [API](docs/API.md) for selection, cancellation, manifests and file ranges.

## Chart site

`chart-site CONFIG.toml [--force] [MUSIC_ID...]` (or `POST /chart-site/build`) publishes an
[ournotes-player](https://github.com/empty-sekai/ournotes-player) chart site at `/chart-site/` (consumed by ournotes-player 0.3.1, whose CI checkout pin is `MOENOTES_PLAYER_REF=v0.3.1`; the historical static-base zip `static-base-tw-1.0.1` is hosted under `StarMoe-org/ournotes-player` Releases): the static stage,
notes and effects of a static base package (downloaded from `chart_base_url`, checked against `chart_base_sha256`),
and for every song its own converted chart, BGM, sound definition and jacket from this service's exports.
`chart-base NNNOTES_SITE OUT.zip SOURCE` packs an nnnotes `web` site as such a package. See [Chart site](docs/CHART_SITE.md).

## Model site

`model-site CONFIG.toml [--force] [MODEL_ID...]` (or `POST /model-site/build`) publishes every Live2D model of the
catalog for the ournotes-player Live2D viewer into the same site (`/chart-site/models.json`, `models/<id>.json`, shared
`assets/`), built from the model's bundles as nnnotes `web --live2d` builds them. The script classes and Cubism mask
materials come from the game's `base.apk` (`apk`, or pulled by [playfetch](https://github.com/Exmeaning/playfetch) with
`playfetch`); models follow releases automatically. See [Model site](docs/MODEL_SITE.md).

## Export formats

| Input | Output |
|---|---|
| TextAsset (including gzip) | JSON, SUS, UTF-8 text, or binary payload |
| Texture2D, Sprite, populated SpriteAtlas | PNG + lossless WebP; sprite rectangle/rotation, triangle mask and split alpha |
| ACB with embedded HCA | AAC-LC M4A with cue-name metadata in its manifest |
| Full song (`Fwk.Sound.SplitAcbData`: XOR-masked ACB split across TextAssets) | Same as ACB |
| Supported USM MPEG-2 / IVF video with optional ADX/HCA | VP9 (copied) or H.264, with AAC, in MP4 |
| USM with CRI alpha stream (`@ALP` + `@SFV`) | VP9 alpha (`yuva420p` via `libvpx-vp9`, `alpha_mode=1`) in WebM |

Asset paths are resolved exactly through bundle containers. Original names are
labels, never output filesystem paths. Known unsupported types and ambiguous
labels are counted as skipped before download; decoder/data errors still fail.
Empty sprite atlases are only recognizable after download and are also skipped.
Skipped items are counted, not listed in results.
Raw resource containers are not advertised as successful exports.

Audio uses 96 kbps mono / 192 kbps stereo AAC without normalization. USM ADX/HCA
audio is decoded by VGAudio before AAC encoding. VP9 video is
copied without re-encoding when its IVF timing matches the USM header. Other video
uses libx264 CRF 20, medium, yuv420p and faststart; odd dimensions are padded to even.
Every output media file is probed and fully decoded before publication, except that
copied VP9 packets are counted because the source probe already decoded them. Video
frame counts/rates are checked, and available source durations are compared.

Not supported: arbitrary Unity versions/classes, models/scenes/animation, external
streaming AWB discovery, CPK, arbitrary cue playback, song-segment assembly,
multichannel audio, or multi-track video. Tight sprites require supported
triangle/float-position geometry. Unsupported geometry fails explicitly.
HCA 3.0 full-band mono/stereo with noise reconstruction is supported; HCA 3.0
HFR/joint-stereo/MS/ATH modes remain explicitly unsupported. USM header frame
counts and frame rates control video timing instead of raw MPEG duration estimates.
The embedded class database can be overridden with `class_data = "/path/classdata.tpk"`.

## Storage and migration

Use a **new data directory** for this C# release. It stores `csharp.sqlite`, retained
catalog binaries, immutable exports, and temporary jobs. A directory containing
the old Rust `index.sqlite` is rejected before cleanup; automatic migration of
old tasks/exports is not implemented. The previous Rust implementation remains available
in Git history. Keep the Python updater's publication store separate from the C# data directory.
The new API omits the old `/v1` prefix; see the API document for exact routes.

Concurrent requests share downloads and exports. A cancelled caller does not
cancel another consumer. Successful outputs are reused; temporary source files
are removed when no consumer needs them. Each resource publishes atomically;
batches can partially succeed. Restart marks unfinished tasks failed and removes
unfinished temporary/unindexed publications. Resubmit to retry.

Queue, input, expansion, output, temporary storage, worker count and timeout budgets
are configurable. A worker runs in a separate process; cancellation kills its
process tree. A sampled watchdog checks worker resident memory, staging/output
sizes and parent liveness. These sampled checks can overshoot and are **not a hard
OS sandbox**. Use container memory/CPU limits and filesystem quotas for strict
boundaries. `memory_threshold` is accepted for old configuration compatibility;
AssetsTools.NET controls its own file-backed/memory behavior. Final exports have
no automatic eviction. Downloads do not implement byte-range resume or retries.

## Container

```sh
docker build -t moenotes-assets:local .
docker volume create moenotes-assets-data
docker run --rm -p 127.0.0.1:8091:8091 \
  -e MOENOTES_API_KEY \
  -v moenotes-assets-data:/data \
  -v "$PWD/config.toml:/etc/moenotes-assets/config.toml:ro" \
  moenotes-assets:local
```

Set `listen = "0.0.0.0:8091"` and `data_dir = "/data"` in container configuration.
Export `MOENOTES_API_KEY` in the host shell before running Docker. On Zeabur, add
`MOENOTES_API_KEY` as a service environment variable and redeploy. Use a long
random secret (for example, `openssl rand -hex 32`), not a TOML setting. Changing
the key requires restarting the service and invalidates the old key.
The application process runs as UID/GID 65532; bind mounts must be writable by
UID/GID 65532.
`/health` reports liveness; `/ready` checks SQLite and writable temporary storage.

If a trusted JP1 Version broker is configured, the service uses it only to obtain
a 60-second credential lease bound to the pinned client/resource version. Set
`jp_version_broker_url` and inject the shared high-entropy
`MOENOTES_JP_VERSION_BROKER_TOKEN` from the trusted build secret store; do not put
the token in TOML, logs or artifacts. Broker mode fails closed and makes the JP
CDN client direct, so catalog/bundle downloads do not traverse JP1 or Mihomo.

Without broker mode, if the server's normal egress gets HTTP 403 from the JP
service, run Mihomo or another HTTP proxy on the host and configure only JP
traffic to use it. The application keeps ordinary metadata and other-region
requests on the direct route. The proxy must listen on an address reachable from
the container, not only on the host's `127.0.0.1`; Mihomo's `mixed-port` works
with the HTTP URL below. `jp_proxy` accepts only an HTTP(S) proxy origin without
credentials or a path; a `socks5://` URL is intentionally rejected.

```sh
docker run --rm --add-host=host.docker.internal:host-gateway \
  -e MOENOTES_API_KEY \
  -p 127.0.0.1:8091:8091 \
  -v moenotes-assets-data:/data \
  -v "$PWD/config.toml:/etc/moenotes-assets/config.toml:ro" \
  moenotes-assets:local
```

Then set this in the mounted `config.toml`:

```toml
jp_proxy = "http://host.docker.internal:7890"
```

Managed panels can set `MOENOTES_JP_PROXY=http://host.docker.internal:7890`
instead; the environment variable takes precedence over `jp_proxy`. For an
authenticated proxy, also set `MOENOTES_JP_PROXY_USER` and
`MOENOTES_JP_PROXY_PASSWORD`. Keep `MOENOTES_API_KEY` as the existing
administrative API key.

On platforms that do not provide `host-gateway` or do not expose the host
network to the container, use a reachable host/LAN address or a separately
reachable proxy service instead. Do not point the setting at `127.0.0.1` from
inside the container.

## Development

```sh
dotnet test MoenotesAssets.slnx -c Release
dotnet format MoenotesAssets.slnx --verify-no-changes
dotnet publish CSharp/MoenotesAssets.csproj -c Release -o artifacts/publish
```

Tests use generated resources and loopback HTTP, never publisher endpoints.
They cover text, PNG, sprites, atlas references, encrypted HCA/ACB and USM, shared
cancellation, restart recovery and HTTP file serving. Real publisher resources
are not included; synthetic coverage does not establish compatibility with every
live game revision. See [architecture](docs/ARCHITECTURE.md).

Project code is [MIT](LICENSE). Dependencies retain their licenses; GPL-enabled
FFmpeg/libx264 is not MIT-only. See [third-party notices](THIRD_PARTY_NOTICES.md).
No license here grants rights to game resources or trademarks.

## Bundle browser API and shared storage

The service is API-only; an external asset browser uses `/regions`, `/catalogs`,
`/browse`, `/scan/status`, `/bundles/{id}/contents`, `/bundles`, `/assets` and
`/diffs`. Catalogs are indexed in SQLite once. The exact-content browser scans
each remote bundle once to record UnityFS and AssetBundle container paths. Missing
bundles scan in the background when serving starts, and progress survives restarts.
The first scan downloads bundle bytes but does not retain them or re-export media.
During a release, exports scan the new bundles they download and the background
scan waits for the batch queue to drain, so a changed bundle is downloaded once.
Version/region/language catalog comparisons still use the metadata index. See
[API contract](docs/API.md) and [live acceptance](docs/LIVE_ACCEPTANCE.md).

Each region can advertise all languages; refreshing one region's five language
catalogs is enough to browse that region's complete language inventory. Other
regions' snapshots are required to prove actual region differences. No automatic
cross-region equality assumption is made.

CDN endpoints are configuration, not compiled defaults. `config.example.toml`
shows region settings. In this local checkout, `config.toml` and
`config.docker.toml` have already been populated from the supplied nnnotes.py;
these files are ignored by Git. No account or player token is needed for the
current catalog test. Relative `data_dir` is resolved against the config file.

Persist the **whole `/data` directory** in Docker: `csharp.sqlite` (including live
WAL/SHM), `catalogs/`, `blobs/`, `exports/` (legacy, non-content-addressed outputs only) and `public/`
(hard links to blobs; keep it on the same filesystem). `tmp/` is transient and cleaned;
keep staging on the same filesystem for atomic publication. Use the generated
`config.docker.toml` as the read-only configuration mount in the example above.
Region/language/version separation lives in SQLite and manifests, while identical
catalogs, descriptors and output bytes share physical storage. One volume allows
cross-region deduplication; separate region volumes duplicate common data. Only
one process may own a volume. Do not copy just the main SQLite file while live.

Downloaded and decrypted sources remain available while shared consumers need
them and are removed on the last release. Extraction staging is removed after
success, failure or cancellation; startup cleans crash leftovers and unreferenced
blobs. Referenced output files, manifests and catalog history are retained without
automatic eviction. Changed versions therefore still grow storage over time.
Content-addressed outputs deduplicate disk bytes. Manifests live only in SQLite; file records keep only what
`/files/{id}` needs (metadata stays in the manifest). Startup removes the `exports/{id}/manifest.json` copies and
file-record metadata of older versions in the background, and deletes finished tasks older than seven days except
the export tasks the next release diff compares against. Export progress checkpoints store counters and failures;
the full per-key results are written once at the end. The WAL is truncated to 64 MiB after checkpoints.
`POST /storage/compact` (administrative) then runs `VACUUM` to return the freed pages to the filesystem; writers wait
for its whole run, so use it outside a release. It needs free space for a temporary copy of the database. Verified plaintext dependencies
and matching conversion inputs also reuse decoding across snapshots. First
downloads are still required. Metadata candidate
hashes alone never authorize reusing unverified remote content.

Downloads can be skipped for previously verified identical bundle identities only
within the same region and download root. JP's version/hash bundle root is
part of that check. Output reuse and blob deduplication verify cached SHA256 values;
missing or damaged outputs fail explicitly and existing data is retained for repair.

## Static release deployment

[静态资源流水线：工程交接与验收账本](docs/ASSET_PIPELINE_STATUS.md)

Use [Release Static Assets](.github/workflows/release-assets.yml) on GitHub Actions, manually or via `repository_dispatch` (`assets-release`). Only one production writer is supported. GitHub serializes active runs; do not run separate cache writers. The five Catalog sources are TW Simplified, TW Traditional, EN, KR and JP. The runner builds replay, media, player and companion data; the storage host does not extract APKs or transcode assets. The original APK is not public.

Before enabling the workflow, update the server helper, SSH gate, sudoers and protocol together using [install-server.sh](deploy/install-server.sh) with the deployment public key. Verify the non-root deployment account can read and update `store-cache`, the cache and live tree share a filesystem, and the web server can read linked assets. Review [the Nginx snippet](deploy/moenotes-assets.nginx.conf) and validate the configuration before reload. Configure GitHub Actions secrets `MOENOTES_ASSET_DEPLOY_KEY_B64` and `MOENOTES_JP_VERSION_BROKER_TOKEN`. Independently verify the pinned `MOENOTES_ASSET_DEPLOY_HOST_KEY` before rollout.

The runner pulls only checkpoints, pointers and active manifests initially. Consumers request missing content by digest in batches, with logical byte counts and elapsed time per group. Recognition requests only selected thumbnails when rebuilding; verified matching recognition outputs are reused by reference. Each selected language runs once. Recognition waits for those producers and rejects absent new artwork rather than fetching it from storage. The separate `--player-only` stage reads the five saved catalog snapshots, leaving unselected language publications untouched. The cache is pushed once. A failed build before that push loses runner-local progress. `build_only` validates the local link manifest and exits before any upload. `skip_publish` still updates cache pointers, not the live site. Immutable objects and manifests precede the archive and mutable cache pointers. Checkpoints alternate between two archive slots with a digest-checked pointer; upgrade readers before enabling writes. Do not mix older single-slot clients. Missing archives referenced by a pointer, digest mismatches and failed merges stop the release. The cache is not a transaction spanning all collections.

`/moenotes-assets/current.json` points into `/moenotes-assets/current/` (including `chart-site/` and optional `packs.json`). The independent [story pool](.github/workflows/release-story-pool.yml) stays under `/moenotes-assets/pool/story-pool/`. Public site snapshots are not created; internal collection revisions and the service version API below are separate. In-place updates are atomic per file, **not across the whole site**. For the initial symlink migration schedule a maintenance window, retain the prior target until consumers are verified, and preserve untracked files. Keep `incoming/` and `.publish-pending.json` intact after interruption; rerun to resume the pending operation before applying a new release. No arbitrary live rollback is provided. The digest preflight skips matching releases without auditing every link. Use manual `force_repair` to reconcile missing or incorrect links, not to restore corrupt cache bytes.

Run `python -B -m unittest tests.test_deploy tests.test_deploy_incremental tests.test_store_cache tests.test_workflow_routing` locally. Compare rsync transfer statistics, metadata calls and actual disk I/O separately; a no-change run still reads metadata. The independent [GHCR image workflow](.github/workflows/deploy.yml) runs on GitHub Actions and updates downstream Git manifests hosted on CNB. It does not release static assets.

## Version tracking

Set `version_url` to the metadata service's `current_version.json` (for example
`https://metadata.bdon.moe/current_version.json`). While serving, the service checks it
every `version_poll_secs` (default 600, `0` disables polling). Each configured region is
matched to the document entry `metadata_region` (default: the region ID, so TW needs
`metadata_region = "hk-tw-mo"`; `""` leaves a region untracked). When an entry's
`resource_version` or `server.cdnRoot` differs from the region's last release, or that
release failed, a release is queued: one all-language batch that refreshes each catalog
from the entry's CDN roots (`a|b` mirrors are tried in order) and exports it. Later manual
refreshes of that region also use those roots instead of `cdn_root`.

For TW/EN/KR, the release pins both the roots and `resource_version` when queuing
its batch. Catalog requests use
`<cdnRoot>/asset/Android/catalog_<resource_version>_<locale>.bin` (and `.hash`;
omit the locale suffix for an empty locale). `catalog_main` is a separate,
potentially old catalog: a missing versioned catalog fails explicitly instead
of falling back to it. `cdnRoot` itself does not need to change for an update.
The configured `bili_version` remains the browsing scope, so existing default
asset/path/chart routes continue to resolve the new snapshot. The actual catalog
selector is recorded as `catalog_version` on batches, snapshots and releases.
An explicit standalone refresh `version` still selects that catalog directly.

On upgrade, completed international releases without `catalog_version` are
queued again once by the next version check, even at the same resource version.
Already queued batches finish first; cancelled releases remain cancelled unless
forced. Retained snapshots and exports are kept. Services with version polling
disabled need `POST /versions/check` or the `update` CLI to start this correction.
JP keeps its version/hash-specific `catalog_main.bin` path.

When the batch ends the release is finalized and public JSON under `/versions/` is
rewritten: `current_version.json` (latest completed release per region, plus pending ones),
`index.json` (every release), and per release `{region}/{resource_version}/release.json`
and `diff/{locale}.json`, which compares published files with the previous release.
`POST /versions/check[?force=true]` (administrative) checks at once;
`update CONFIG.toml [--force]` does the same from the CLI and waits for queued releases.
With the chart site configured, a completed release of the default region, or a master data change at the same
resource version, also rebuilds the charts whose score, BGM, jacket or master rows changed (and adds new songs).
The first detection on an empty store unpacks every tracked region in full.

## One-request all-language processing

`POST /tasks/batches` with `{"region":"tw"}` and the administrative Bearer key
queues refresh + export for every configured language. Batches run FIFO, one at
a time. Use `{"region":"tw","export":false}` for catalog-only indexing.
Inspect `/tasks/batches/{id}` and its child `/tasks/{task_id}` progress; cancel at
`POST /tasks/batches/{id}/cancel`. All queue routes require `MOENOTES_API_KEY`.

Queue state lives in SQLite under `/data`; unfinished batch steps resume after
restart while completed steps/exports are reused. Failed languages do not stop
the remaining languages. Direct single-language endpoints retain their existing
concurrency behavior. Zeabur logs show batch language/phase and throttled export
progress with success/failure counts. See [API](docs/API.md) for limits and details.

## JP assets

The metadata service's JP entry supplies the selected Android resource version, hash,
client version and public download paths. The unpacker calls anonymous
`MasterdataService/Version` itself and keeps the resulting CDN Basic credential in
memory. No player account or private metadata endpoint is needed. See
[JP integration](docs/JP_ASSETS.md) for configuration, version consistency and validation.
