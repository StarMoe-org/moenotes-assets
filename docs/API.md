# HTTP API — C# edition

Base URL: `http://127.0.0.1:8091`. JSON uses snake_case. No `/v1` prefix
or built-in browser UI; `/` returns 404. An external frontend
can use `cors_origins = ["http://localhost:3000"]` in TOML (exact origins), or
`cors_origins = ["*"]` to allow any origin without cross-origin credentials.

## Authentication

Set `MOENOTES_API_KEY` in the server environment (Zeabur service variables, or
Docker `-e MOENOTES_API_KEY`). It is read at startup, not stored in TOML/SQLite.
All POST routes, `/tasks/{id}` and `/storage` require the header
`Authorization: Bearer <key>`. Other mutations are also denied without a key.
Missing/incorrect credentials return 401 with `WWW-Authenticate: Bearer`;
an unset/blank environment variable disables protected routes with 503.
Protected responses use `Cache-Control: no-store`. Keys in query strings or
cookies are not accepted. Change the environment variable and restart to rotate.

Catalog/asset/bundle/diff browsing, published manifests/files and health checks
remain public. CORS preflight accepts Authorization without requiring a key on
the OPTIONS request. CORS does not grant access to protected requests. Send the
key from a trusted backend/admin client over HTTPS, not public frontend code.

| Method | Path | Result |
|---|---|---|
| GET | /health, /ready | Liveness / SQLite and temporary storage readiness |
| GET | /regions | Configured IDs, default_locale and locales |
| POST | /catalog/refresh?region=tw&locale=en&version=main | 202 catalog task |
| GET | /catalogs?region=tw&locale=en | Retained snapshot statistics |
| GET | /bundles | BundlePage |
| GET | /bundles/{id} | Bundle descriptor and observed hashes |
| GET | /bundles/{id}/assets | AssetPage including transitive dependents |
| GET | /bundles/{id}/contents | Exact scanned UnityFS/container entries for one bundle |
| GET | /bundles/{id}/equivalents | Candidate/verified matches in retained snapshots |
| POST | /bundles/verify | 202 download/hash verification task |
| POST | /bundles/scan | 202 resumable content scan task for missing remote bundles |
| GET | /assets | AssetPage |
| GET | /browse | Direct folders and scanned files under an internal path |
| GET | /contents | Paginated scanned container paths across bundles |
| GET | /scan/status | Bundle scan progress for a snapshot |
| GET | /diffs?from=SNAPSHOT_A&to=SNAPSHOT_B | Bundle diff |
| POST | /versions/check?force=false | Check version_url now; queue releases (200 with actions) |
| GET | /versions/current_version.json, /versions/index.json | Latest completed release per region / all releases |
| GET | /versions/{region}/{resource_version}/release.json | One release: languages, snapshots, counts |
| GET | /versions/{region}/{resource_version}/diff/{locale}.json | Published-file diff against the previous release |
| GET | /storage | Index, output deduplication and temporary budget statistics |
| POST | /storage/compact | 202 task: after startup maintenance, `VACUUM` SQLite and truncate the WAL; writers wait meanwhile |
| POST | /exports | 202 export task |
| GET | /tasks/{id} | Persisted task state |
| POST | /tasks/{id}/cancel | Cancel; terminal tasks remain unchanged |
| GET | /exports/{id} | Published manifest |
| GET, HEAD | /files/{id} | File with Range, ETag and conditional requests |
| GET, HEAD | /{locale}/{key}/{label}.{ext} | Newest published file by asset path, default region (see Path routes) |
| GET | /{locale}/{key}/ | Files of a key's newest published export, with their paths |
| GET, HEAD | /{region}/{locale}/{key}/{label}.{ext} | The same for any configured region |
| GET | /{region}/{locale}/{key}/ | Listing for any configured region (adds `region`) |

## Path routes

Published files are also addressable by asset path, so a site can build URLs without
knowing IDs: `/{locale}/{key}/{label}{extension}`, for a configured locale of the
default region, and `/{region}/{locale}/{key}/{label}{extension}`, for a configured
locale of any configured region (the default one included). The label is the file's source label and the extension comes from the
published file (`.webp`, `.png`, `.json`, `.m4a`, `.mp4`, …). Movie labels are their
full asset key, so a label made of path segments contributes its last one, for example:

```text
GET /zh-Hans/Character/Image/11/character_face_icon/character_face_icon.webp
GET /en/Adv/Episode/adv_script_mygo_001_1_01/adv_script_mygo_001_1_01-Text/adv_script_mygo_001_1_01-Text.json
GET /ja/Cri/Sound/A_Abracadabra/A_Abracadabra.m4a
GET /ja/Cri/Video/adv/adv_movie_hekiten_mygo_07/adv_movie_hekiten_mygo_07/adv_movie_hekiten_mygo_07.mp4
GET /ja/Cri/Sound/adv_voice_mygo_001_1_01/          (listing)
GET /jp/ja/Cri/Sound/A_Abracadabra/A_Abracadabra.m4a (the jp region)
GET /en/en/Cri/Sound/A_Abracadabra/A_Abracadabra.m4a (an "en" region; /en/... stays the default region)
```

A region ID may equal a locale. `/{region}/{locale}/` is matched first, and only when
the region is configured and lists that locale; otherwise the first segment is a locale
of the default region. Asset keys never start with a locale, so both forms stay
unambiguous. Region listings carry `region`; default-region listings are unchanged.

Paths are static file trees. Publishing an export links its files into
`/data/public/{locale}/{key}/{label}{extension}` (default region only) and
`/data/regions/{region}/{locale}/{key}/{label}{extension}` as hard links to the content-addressed
blobs (copies if the filesystem refuses links), so identical files in several languages
share one blob and requests are served by the static file middleware without SQLite.
Each link is created under a dot-prefixed temporary name and renamed into place; the
owning snapshot is recorded in the directory's `.export.json`. Dot files are never
served. A key's directory belongs to the newest snapshot that has published it, so a
catalog refresh does not hide files until the new snapshot is exported, and an older
export never overwrites a newer one.

Path responses carry `Cache-Control: public,max-age=600`, an ETag and Range/conditional
support from the static file middleware; `/files/{id}` stays immutable. Unknown
locales, keys without a published export and unknown names are 404 with
`Cache-Control: public,max-age=60`. Path routes never start downloads or exports.

A texture and a sprite cut from it can share a label. The first file in export order
owns `{label}{extension}`; a later file with different content is
`{label}__{seq}{extension}`, after its published name (`item_icon_star__00003.webp`);
a later identical file shares the first name. Every file therefore has a path.

`GET /{locale}/{key}/` returns `{locale,key,snapshot,files}` from SQLite (cached); each
file has `path` (null only for labels with a segment that cannot be a file name), `file` (`/files/{id}`), `label`, `media_type`,
`bytes`, `sha256` and `metadata`.

On first start after upgrading, and whenever a link fails, the service backfills the
tree from all published exports in the background (logged as `[paths] backfilled N
exports`). Until the backfill finishes, paths missing from the tree are resolved from
SQLite through an in-memory cache. Request reads that do use SQLite (`/files/{id}`,
`/exports/{id}`, listings) run on pooled read-only WAL connections, concurrently with
the writer.

## Selection and pagination

Bundle and asset routes accept `snapshot`, or `region` and `locale` to select the
current snapshot for that scope's configured version. If omitted, configuration
defaults apply. Explicit region/locale must agree with an explicit snapshot.
Current pointers are independent per region/locale/version. To browse a different
version, obtain its ID from `/catalogs` and pass `snapshot`. Pin that ID while
paginating; refreshing retains previous snapshots.

For tracked international releases, the configured `version`/`bili_version` is
the browsing scope, while `catalog_version` records the resource version used in
the downloaded catalog filename. Releases, snapshots and batches persist this
selector across restarts. `/versions/` documents include `catalog_version`;
an older successful release without it is corrected at the next version check.
A manual `/catalog/refresh` with no `version` follows the latest detected
release; an explicit `version` requests that catalog. New versioned catalogs
never fall back to `catalog_main` on failure.

Lists accept `prefix`, `offset` (default 0), and `limit` (default 100, capped at
1000). Offset must be between 0 and 10000000; limit must be nonnegative.
`/assets` also accepts `resource_type` and `bundle` (bundle ID).
`/bundles/{id}/equivalents` accepts `limit`, not offset.

```text
GET /assets?region=tw&locale=en&prefix=Live%2FMusicScore%2F&limit=20
GET /bundles?region=tw&locale=zh-Hant&limit=20
GET /bundles/BUNDLE_ID/assets?snapshot=SNAPSHOT_ID
```

BundlePage: `{snapshot, offset, limit, total, bundles: [...]}`.
AssetPage: `{snapshot, offset, limit, total, assets: [...]}`.
Assets expose `key`, `resource_type`, `internal`, `ambiguous`. Ambiguous labels
remain visible; they are not silently discarded or guaranteed exportable.
Bundle membership includes dependency relationships, not just directly owned files.

`/browse` is the exact-content browser. It accepts `snapshot` (or `region` and
`locale`), `directory`, `query`, `offset`, `limit`, and `descending`. With no
query it returns immediate `folders` and paginated `files` under `directory`.
`query` searches descendants of that directory by case-insensitive path text.
Each file has `path`, `kind`, `source`, `path_id`, `bundle_id`, and `bundle_key`.
`path_id` is a decimal string (or null) to preserve Unity's 64-bit value.
`kind=asset` comes from the Unity AssetBundle `m_Container`; `kind=payload`
represents a raw CRI resource. The `source` of an asset is its serialized UnityFS
file. A path appears once per bundle: when `m_Container` maps it to several
objects (a sprite's `Texture2D` and `Sprite`), the file carries the first
entry's `source` and `path_id`, and `total` counts it once.
`/bundles/{id}/contents` lists every container entry and also includes
`kind=unity_file` entries from the outer UnityFS directory. These are actual
observed container entries, unlike
`/bundles/{id}/assets`, which lists all catalog assets depending on a bundle.

`/scan/status` returns `{snapshot,total,scanned,entries,local_bundles,failed}`. The
first three counts cover remote bundle IDs in the selected snapshot; local game
dependencies are counted separately because the server cannot download them.
Serving starts a background scan for missing remote bundle IDs. Interrupted work
continues on the next start; successfully scanned IDs are skipped. Administrators
can also call `POST /bundles/scan` or run `moenotes-assets scan CONFIG.toml`.
The first scan downloads and parses bundle bytes; it does not retain the raw
payloads or re-export assets. Catalog refreshes while serving schedule additional
missing bundles. Scan tasks retain at most 100 error details in task results.

Bundles expose `id`, stable `key`, `bundle_name`, `internal`, `provider`,
`resource_type`, `catalog_hash`, `crc`, `bytes`, `candidate_id`, `remote`,
`download_sha256`, `plain_sha256`. The last two are null before observation.
`remote=false` dependencies need local game files and cannot be downloaded here.
Catalog statistics expose `snapshot`, `region`, `locale`, `version`, `created`,
`current`, `content_sha256`, `bundles`, `assets`, `declared_bytes`,
`remote_bundles`, `verified_bundles`. Inventory is not a full remote availability check.

## Diffs and verification

`/diffs` accepts `prefix`, `offset`, `limit`, `include_unchanged` (default false).
Response: `{from, to, kind, summary, offset, limit, entries}`. Kind is `region`,
`locale`, or `version`, based on scope differences. Each entry contains `key`,
`change`, `evidence`, `from_id`, `to_id`, `from_count`, `to_count`.
Summary counts all matching stable-key groups before pagination or exclusion of
unchanged entries: `added`, `removed`, `changed`, `unchanged`, `ambiguous`, `unknown`.
Multiple descriptors sharing a key are ambiguous; representative IDs must not be
interpreted as a unique match. Query bundles by key prefix to inspect candidates.

Keys use the Android-relative path with the known catalog hash suffix removed
from bundle filenames. Hash128 + size + CRC + provider family supplies candidate
identity. This is metadata evidence, not proof that bytes match or a claim that
Hash128 is a raw-file MD5. Zero/empty catalog hashes cannot establish identity.
When both plaintext SHA256 observations exist they override candidate metadata.
Diff evidence is `verified_plain_sha256`, `catalog_metadata`, or `inventory`.
Equivalents return snapshot/region/locale/id/key/evidence; evidence is
`catalog_candidate`, `verified_plain_sha256`, or `conflicting_plain_sha256`.

```json
{"ids":["BUNDLE_ID"],"snapshot":"SNAPSHOT_ID"}
```

Send this body to `/bundles/verify` (1–1000 IDs). Alternatively select with
`region` and `locale`. Verification downloads and decrypts sources, records raw
and plaintext SHA256, then releases temporary files. It does not decode every
asset or keep a permanent raw-bundle cache. Filename-dependent encryption can
make raw hashes unsuitable for identifying equal plaintext across sources.

## Exports and tasks

`POST /exports` takes exactly one of nonempty `keys` or a `prefix` string, plus
optional `snapshot`, `region`, `locale`. Unknown JSON members are rejected.
An empty prefix selects the entire catalog. Prefix selections collapse aliases
for an exact target into one export, preferring readable addresses; the browsing
index still retains every alias. Known unsupported types and ambiguous labels
are skipped, not downloaded. Empty sprite atlases are detected after download
and also skipped. USM alpha video (`@ALP`) is exported as VP9 alpha WebM. `skipped` on the task counts them; export
task `results` list only successful and failed items, so a full-catalog task stays
small. Completed includes successful, skipped and failed items. A succeeded task can
contain skips; compare completed, skipped and results when checking export coverage. Missing keys
and actual download/decoder errors still fail individually.

```json
{"keys":["Live/MusicScore/0001/0001_00"],"region":"tw","locale":"en"}
```

POST work requests return the task and a Location header. Tasks expose `id`,
`kind`, `state`, `snapshot`, `total`, `completed`, `results`, `error`, `created`,
`updated`. Times are Unix seconds. States: queued, running, succeeded, partial,
failed, cancelled. Export results contain `key`, `export_id`, `error`.
Cancellation retains already published outputs. Restart fails unfinished tasks;
there is no automatic retry. Operational failures appear in task results.

Manifests contain `id`, `snapshot`, `region`, `key`, `profile`, `sources`, `files`.
Sources include `location`, `download_sha256`, `plain_sha256`. Files include
`id`, `name`, `label`, `media_type`, `bytes`, `sha256`, `metadata`. Labels preserve
source names; names are generated. Metadata includes image/cue/media information.
Separate snapshot manifests can point to the same content-addressed file bytes.
Each request has its own task; identical snapshot/key/profile exports are reused.
Profile: `csharp-json-png-webp-aac-h264-v3`; USM video uses its own profile,
`csharp-usm-mp4-vp9copy-h264-aac-v2`, so video codec changes leave other exports
reusable. Ordinary video files remain `video/mp4` (VP9 copied, others H.264, AAC
audio). USM files carrying a separate `@ALP` alpha stream merge it with `@SFV` into
a VP9 `yuva420p` WebM (`video/webm`, `alpha_mode=1`, Opus audio if present).
Version 2 decodes USM ADX audio with VGAudio instead of FFmpeg.

Missing records return 404; exhausted queue 429; invalid requests 400. Body limit
is 2 MiB. Files support 206/304/416; mismatched If-Range sends the full file.
Missing physical files return 404 before conditional processing. Successful files
have immutable cache headers. GET never enqueues downloads or reparses catalogs.
No deletion or automatic history/export eviction endpoints are provided.

`/storage` reports snapshots, unique_catalogs, indexed_bundle_rows,
unique_bundle_definitions, unique_asset_definitions, sqlite_main_bytes,
logical_output_bytes, referenced_output_bytes, deduplicated_output_bytes,
reserved_temp_bytes. SQLite main bytes exclude WAL/SHM; output counters exclude
catalogs and metadata. Temporary bytes are reservations, not a disk measurement.

## Version tracking

With `version_url` configured, the service reads that document (the metadata service's
`current_version.json`: `regions.{name}.resource_version`, `client_version`, `version`,
`verified_at`, `server.cdnRoot`) every `version_poll_secs` and on `POST /versions/check`.
Each configured region maps to the entry `metadata_region` (default: its ID; `""` opts out).
`resource_version` must be a safe path segment (letters, digits, `.`, `_`, `-`); every
`|`-separated cdnRoot must pass the `cdn_root` rules (HTTPS, no user info, query or fragment).

`version_url` must be HTTPS, except for a loopback host with `allow_loopback_http`, or any host with
`allow_insecure_version_url = true` — that flag is for a metadata service reachable only inside a cluster
network. It does not relax the CDN roots the document names, which are still HTTPS-only.

A region gets a new release, `{region}:{resource_version}`, when its entry's version or CDN
roots differ from its latest release, or that release failed; `force=true` also re-runs a
completed one. The release is a normal FIFO batch (`GET /tasks/batches/{id}`: refresh then
export of every configured language, prefix `""`), whose refreshes try the roots in order and
record the answering root in the snapshot. Manual refreshes of a tracked region use its latest
release's roots instead of `cdn_root`. Cancelled releases are not re-queued automatically.

To recover a cancelled release, use authenticated `POST /versions/check?force=true`,
then wait for the returned release batch to finish. This checks all configured regions;
already pending releases are not duplicated. Existing exports are reused when their inputs
are unchanged. Verify the region's `state`, `resource_version`, `catalog_version` and
per-language failures in `/versions/current_version.json` after completion.
Do not use a standalone `/tasks/batches` or `/catalog/refresh` request to repair release
status: those can successfully update resources without a `release` association and do
not finalize the cancelled release. In that case the current-version document continues
to report the previous completed release even though newer assets have been exported.

When the entry's `version` (master data) changes while its resource version and roots stay, nothing is
unpacked again: the latest release's `master_version` (and `client_version`, `verified_at`) is updated, the
version files are rewritten and, for the default region, the chart site rebuilds its stale charts
([Chart site](CHART_SITE.md#stale-charts-and-automatic-builds)); so does a completed release of the default region.

`POST /versions/check` returns `{url, checked, regions}`; each region has `action` (`queued`,
`pending` (already queued), `current`, `master` (master data changed), `cancelled`, `untracked`, `missing`, `invalid`, `error`
(for example a full batch queue; retried by the next check)),
`resource_version`, `release`, `batch` and `error`.

When the batch ends, each language records its snapshot, `catalog_sha256`, the export task's
`total`, `exported`, `skipped`, `failed` and `reused`, and a diff against the latest earlier
release that exported that language (none for a region's first release). The release is
`succeeded` (every language), `partial`, `failed` or `cancelled`. Files are rewritten
atomically and served with `Cache-Control: public,max-age=60`:

- `current_version.json`: `{schema_version, updated_at, regions, pending}`; `regions.{id}` is
  the latest `succeeded`/`partial` release, `pending.{id}` lists queued/running ones.
- `index.json`: `{schema_version, updated_at, regions: {id: [release, ...]}}`, newest first.
- `{region}/{resource_version}/release.json`: one release: `resource_version`,
  `client_version`, `master_version`, `metadata_region`, `cdn_root`, `state`, `detected_at`,
  `completed_at`, `verified_at`, `previous`, and `locales.{locale}` with the counts above and
  `diff` (`from`, `from_snapshot`, counts, `url`). Times are ISO 8601 UTC; null fields are omitted.
- `{region}/{resource_version}/diff/{locale}.json`: `{from, to, summary, added, changed,
  removed, failed}`. Keys are compared by the label, media type and sha256 of their published
  files, so a re-export with identical bytes is unchanged. `added`/`changed` entries list the
  new or changed `files` by path name (`/{region}/{locale}/{key}/{name}`, and `/{locale}/{key}/{name}` for the
  default region); `failed` entries carry the
  export error and are not also listed as removed. Unchanged keys are only counted.

## Chart site

`POST /chart-site/build` (administrative) takes optional `music` (MasterLiveMusic ids), `force` (rebuild built,
not base, charts), `snapshot`, `region`, `locale`, and returns a `chart_site` task with one result per chart id
(`<musicId>_<difficulty>`). It needs `chart_base_url` (or `chart_base`) and `master_root`. The site is public and read-only under
`/chart-site/` (`charts.json`, `charts/<id>.json`, `assets/<sha256>.<ext>`); assets are immutable, manifests and the
index are cached for 60 seconds. See [Chart site](CHART_SITE.md).

## Sequential all-language queue

Submit once to refresh and export every configured language in order:

```sh
curl -X POST https://YOUR_HOST/tasks/batches \
  -H "Authorization: Bearer $MOENOTES_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"region":"tw"}'
```

The response is 202 with a batch `id` and Location. Defaults: `locales` uses the
region's configured language list, `export=true`, `prefix=""` (all resources).
For catalog-only work, send `{"region":"tw","export":false}`. To limit export
scope, send e.g. `{"region":"tw","locales":["en","ja"],"prefix":"Live/MusicScore/"}`.
The request must be a JSON object; `{}` uses all defaults.

- `GET /tasks/batches?offset=0&limit=100`: summaries in FIFO sequence order,
  including active_task; pagination limit 1–1000.
- `GET /tasks/batches/{id}`: region/version/prefix/state and ordered steps with
  locale, phase, state, task_id, snapshot and error.
- `GET /tasks/{step.task_id}`: resource-level completed/total/results for a child.
- `POST /tasks/batches/{id}/cancel`: cancel pending steps and the active child;
  retain completed exports. Cancellation drains the child before the next batch.

All these routes require the administrative Bearer key. Batch states are queued,
running, succeeded, partial, failed, cancelled. Steps additionally use skipped.
One batch runs at a time; each language refreshes then exports before the next.
A failed refresh skips its export and continues to the next language. Resource
failures remain in child task results. Every configured language is included;
unsupported/local resources can still fail. Full exports may require substantial
network, CPU and output storage despite output deduplication.

The SQLite-backed FIFO survives restarts: completed steps are retained, interrupted
steps are retried, and completed outputs are reused. Export retries use the
snapshot selected by their refresh step. Explicitly cancelled batches do not
resume. This behavior is specific to batch submissions; standalone interrupted
tasks remain failed. Existing standalone endpoints can still run concurrently
within the same worker/download limits. Submit bulk work through this queue to
serialize it. `queue_limit` caps nonterminal batches; excess submissions return
429. Duplicate submissions create separate queued batches.

Zeabur/container logs include batch admission/start/step/end and child task status.
Export progress is checkpointed/logged after every 20 completed resources (at most
once per second), or on a
resource completion after at least 10 seconds since the last update. A single
long-running resource can therefore leave counts unchanged for longer than 10
seconds. Terminal task logs include final completed/total and failure counts.
Logs go to stderr so CLI JSON on stdout remains usable; API keys are never logged.

Image exports include both image/png and lossless image/webp files with the same
label and dimensions, each with its own file ID. The profile version changed so
new requests do not reuse older PNG-only manifests. Existing file URLs remain
valid. WebP encoding uses SkiaSharp in the worker, without an FFmpeg subprocess.

Tasks report `reused`, and item results report boolean `reused`. A manifest's
optional `reused_from` identifies the original conversion. Identical verified
plaintext dependencies, target, codec profile, CRI key and class database can
reuse decoding/transcoding across locales/regions while preserving scoped source
observations and manifests. This is independent of file-byte deduplication. Each
new source scope still downloads and verifies its inputs; catalog hashes alone
never skip downloads. Missing referenced output blobs trigger fresh conversion.

Raising `downloads` does not bypass temporary-space admission. Work waits when
`temp_bytes` reservations are occupied; the configured value is a byte budget,
not a measurement of disk free space or RAM. Existing terminal tasks are historical
records: after fixing a failed deployment, resubmit `/exports` with the same
snapshot and prefix (or failed keys). Already published exports are reused;
terminal failed results are not automatically erased or retried.
