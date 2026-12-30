using System.Collections.Concurrent;
using System.Text.Json.Nodes;
using System.Text.RegularExpressions;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public sealed partial class AssetService
{
    private static string LogField(string? value)
    {
        if (value is null) return "-";
        return new string(value.Take(192).Select(c => char.IsAsciiLetterOrDigit(c) || c is '/' or '_' or '-' or '.' ? c : '_').ToArray());
    }

    private sealed class UpdaterSession
    {
        public long Downloads, DownloadBytes, Extractions, ExtractRequests, FailedRequests, SkippedRequests;
        public bool FailureSummaryLogged;
        public string? Region, Locale, Scope, Converter;
        public ConcurrentDictionary<string, long> Failures { get; } = new(StringComparer.Ordinal);
    }

    private static string SafeReason(Exception error)
    {
        if (error is HttpRequestException http && http.StatusCode is { } status) return $"http_status_{(int)status}";
        if (error is TaskCanceledException) return "timeout_or_cancelled";
        if (error is FileNotFoundException) return "file_not_found";
        if (error is UnauthorizedAccessException) return "access_denied";
        if (error is OutOfMemoryException) return "out_of_memory";
        if (error is not InvalidDataException and not UnsupportedInputException and not InvalidOperationException) return "-";
        var reason = Regex.Replace(error.Message, @"https?://[^\s]+", "[url]", RegexOptions.IgnoreCase);
        reason = Regex.Replace(reason, @"(?i)\b(token|password|secret|authorization|api[_-]?key)\b\s*[:=]\s*[^\s,;]+", "$1=[redacted]");
        reason = Regex.Replace(reason, @"(?:/workspace|/tmp|/home)/[^\s,;]+|[A-Za-z]:\\[^\s,;]+", "[path]");
        reason = new string(reason.Take(160).Select(c => char.IsControl(c) ? '_' : c).ToArray());
        return reason.Length == 0 ? error.GetType().Name : reason;
    }

    private void LogSourceFailure(SourceRequest request, string stage, Exception error)
    {
        if (error is SourceStageException staged && staged.InnerException is { } inner)
        {
            stage = staged.Stage;
            error = inner;
        }
        var session = updaterSession;
        if (request.Action == "extract" && session != null)
        {
            Interlocked.Increment(ref session.ExtractRequests);
            Interlocked.Increment(ref session.FailedRequests);
        }
        var region = request.Region ?? session?.Region;
        var locale = request.Locale ?? session?.Locale;
        var scope = request.Action == "extract" ? session?.Scope ?? request.Scope : request.Scope;
        var converter = request.Converter ?? (request.Action == "extract" ? session?.Converter : null);
        var signature = string.Join("|", new[] { request.Action, scope, region, locale, converter, stage, error.GetType().Name });
        var count = session?.Failures.AddOrUpdate(signature, 1, static (_, previous) => previous + 1) ?? 1;
        if (count <= 3)
        {
            var key = request.Key ?? (request.Keys is { Length: 1 } ? request.Keys[0] : null);
            Console.Error.WriteLine($"[asset-source] request.failed action={LogField(request.Action)} stage={LogField(stage)} scope={LogField(scope)} region={LogField(region)} locale={LogField(locale)} converter={LogField(converter)} key={LogField(key)} key_count={request.Keys?.Length ?? 0} error_type={error.GetType().Name} reason={LogField(SafeReason(error))}");
        }
    }

    private void CountSourceExtraction()
    {
        var session = updaterSession!;
        var completed = Interlocked.Increment(ref session.ExtractRequests);
        if (completed % 100 == 0)
            Console.Error.WriteLine($"[asset-source] extract.progress scope={LogField(session.Scope)} region={LogField(session.Region)} locale={LogField(session.Locale)} completed={completed} failed={Interlocked.Read(ref session.FailedRequests)}");
    }

    private bool LogCatalogSkip(string? key, Exception error)
    {
        if (updaterSession?.Scope != "catalog" || error is not UnsupportedInputException) return false;
        Interlocked.Increment(ref updaterSession.SkippedRequests);
        Console.Error.WriteLine($"[asset-source] catalog.skipped key={LogField(key)} reason=unsupported_input detail={LogField(SafeReason(error))}");
        return true;
    }

    private void LogSourceFailureSummary()
    {
        if (updaterSession == null || updaterSession.FailureSummaryLogged) return;
        updaterSession.FailureSummaryLogged = true;
        foreach (var (signature, count) in updaterSession.Failures.Where(pair => pair.Value > 3))
            Console.Error.WriteLine($"[asset-source] request.failed.summary group={LogField(signature)} suppressed={count - 3}");
        Console.Error.WriteLine($"[asset-source] extract.summary requests={updaterSession.ExtractRequests} failed={updaterSession.FailedRequests} succeeded={updaterSession.ExtractRequests - updaterSession.FailedRequests - updaterSession.SkippedRequests} skipped={updaterSession.SkippedRequests}");
    }
    private UpdaterSession? updaterSession;
    private const string AcbProfile = "csharp-acb-v1";
    private const string CuePrefix = "Cri/Sound/";
    private const int CatalogBatchSize = 64;
    internal sealed record SourceRequest(string Action, string? Region = null, string? Locale = null, string? Key = null, string? Known = null,
        string Scope = "jackets", string[]? Keys = null, string? Prefix = null, string? Converter = null, bool SkipStories = false,
        long[]? StoryIds = null, long[]? StorySkipIds = null, int? StoryBatchLimit = null, bool StoriesOnly = false,
        string[]? StoryRegions = null, bool IsolateStoryErrors = false, Dictionary<string, string>? PriorItems = null);
    internal sealed record SourceAsset(string Key, string Identity, string[] Dependencies, string Profile, string? Converter = null);
    internal sealed record CatalogAssetGroup(string Converter, SourceAsset[] Items);
    internal sealed record CatalogInventory(Dictionary<string, int> Converters, Dictionary<string, List<string>> DelegatedKeys,
        Dictionary<string, List<string>> SkippedKeys, Dictionary<string, string> Types)
    {
        public int CatalogKeys => Types.Count;
        public int Assets => Converters.Values.Sum();
        public Dictionary<string, int> Delegated => DelegatedKeys.ToDictionary(pair => pair.Key, pair => pair.Value.Count);
        public Dictionary<string, int> Skipped => SkippedKeys.ToDictionary(pair => pair.Key, pair => pair.Value.Count);
    }
    private sealed class SourceStageException(string stage, Exception inner) : Exception(stage, inner)
    {
        public string Stage { get; } = stage;
    }

    // The updater owns publication. Never open the server's data directory or start its polling loop.
    public static async Task SupplyAssets(Config config, TextReader input, TextWriter output, bool jacketsOnly = false)
    {
        Require(config.VersionUrl.Length > 0, "asset-source requires version_url");
        var scratch = Directory.CreateTempSubdirectory("moenotes-updater-");
        try
        {
            await using var service = new AssetService(config with { DataDir = scratch.FullName });
            service.http.DefaultRequestHeaders.UserAgent.ParseAdd("MoeNotesAssets/0.2");
            await service.ReadSourceRequests(input, output, jacketsOnly);
        }
        finally { RemoveTree(scratch.FullName); }
    }

    private async Task ReadSourceRequests(TextReader input, TextWriter output, bool jacketsOnly)
    {
        updaterSession = new();
        var versions = await ReadSourceVersions();
        var planned = new Dictionary<string, VersionEntry>();
        var pinned = new Dictionary<(string Region, string Locale), Snapshot>();
        var reusedHashes = new Dictionary<(string Region, string Locale), string>();
        var changed = new HashSet<string>(StringComparer.Ordinal);
        var allowed = new Dictionary<string, SourceAsset>(StringComparer.Ordinal);
        var cueSheets = new Dictionary<string, object>(StringComparer.Ordinal);
        Snapshot? snapshot = null;
        Catalog? catalog = null;
        var scores = false;
        while (await input.ReadLineAsync() is { } line)
        {
            var request = Json.Read<SourceRequest>(line);
            object result;
            var stage = request.Action switch
            {
                "plan" => "plan.validate",
                "extract" or "extract_batch" => "extract.pinned_plan_check",
                "finish" => "source.verify",
                _ => "request"
            };
            var requestFailed = false;
            try
            {
                switch (request.Action)
                {
                    case "plan":
                        allowed.Clear();
                        snapshot = null;
                        catalog = null;
                        updaterSession!.Region = request.Region;
                        updaterSession.Locale = request.Locale;
                        updaterSession.Scope = request.Scope;
                        updaterSession.Converter = request.Converter;
                        stage = "plan.metadata";
                        Require(request.Scope == "jackets" || (!jacketsOnly && request.Scope is "scores" or "bgm" or "assets" or "catalog"), "Unknown scope");
                        scores = request.Scope == "scores";
                        var converter = request.Scope == "assets" ? request.Converter : null;
                        var selected = request.Scope switch
                        {
                            "assets" => AssetKeys(request),
                            "bgm" => CueSheetKeys(request.Keys),
                            _ => null
                        };
                        var region = request.Region ?? throw new InvalidDataException("Missing region");
                        var locale = request.Locale ?? throw new InvalidDataException("Missing locale");
                        var name = Config.MetadataRegionFor(region) ?? throw new InvalidDataException("Untracked region");
                        var entry = ParseEntry(versions[name] as JsonObject ?? throw new InvalidDataException("Missing metadata"));
                        Require((region == "jp") == (entry.Assets != null), "Unexpected asset provider");
                        planned[name] = entry;
                        var scope = Config.ForRegion(region, locale);
                        var profile = request.Scope == "bgm" ? AcbProfile : converter == "video" ? Worker.MovieProfile : Worker.Profile;
                        var conversion = converter == null ? null : AssetConversion(scope, converter);
                        // A full plan covers both worker profiles and every media conversion.
                        var planVersion = request.Scope switch
                        {
                            "assets" when converter == "cri" => Crypto.Identity("assets-plan/1", conversion!, request.Prefix!, Json.Write(selected), Worker.MovieProfile),
                            "assets" => Crypto.Identity("assets-plan/1", conversion!, request.Prefix!, Json.Write(selected)),
                            "catalog" => Crypto.Identity(CatalogPlanVersion(request.SkipStories),
                                Worker.MovieProfile, AssetConversion(scope, "cri")),
                            "bgm" => Crypto.Identity("bgm-plan/1", AcbProfile, Json.Write(selected)),
                            "scores" => "score-plan/1",
                            _ => "jacket-plan/2"
                        };
                        string? Probe(string remoteHash) => remoteHash.Length is 32 or 64 && remoteHash.All(char.IsAsciiHexDigit) && remoteHash.Any(c => c != '0')
                            ? Crypto.Identity(planVersion, region, locale, name, entry.ResourceVersion, entry.CdnRoot, remoteHash, profile, classDataIdentity)
                            : null;
                        var scopeKey = (region, locale);
                        pinned.TryGetValue(scopeKey, out var saved);
                        reusedHashes.TryGetValue(scopeKey, out var reusedHash);
                        if (request.Known != null)
                        {
                            var hash = saved?.RemoteHash ?? reusedHash ?? await SourceCatalogHash(scope, entry);
                            if (hash != null && request.Known == Probe(hash))
                            {
                                reusedHashes[scopeKey] = hash;
                                result = new { unchanged = true, metadata_region = name, entry.MasterVersion, entry.ClientVersion };
                                break;
                            }
                        }
                        if (saved == null)
                        {
                            stage = "plan.catalog_refresh";
                            saved = await RefreshSourceSnapshot(region, locale, entry);
                            pinned.Add(scopeKey, saved);
                        }
                        if (reusedHash != null && reusedHash != saved.RemoteHash)
                        {
                            changed.Add(name);
                            throw new InvalidDataException("Catalog changed after reusing a plan");
                        }
                        stage = "plan.catalog_lookup";
                        (snapshot, catalog) = GetSnapshot(saved.Id, region, locale);
                        stage = "plan.describe_assets";
                        var source = new
                        {
                            region,
                            locale,
                            metadata_region = name,
                            entry.ResourceVersion,
                            resource_hash = entry.Assets?.Hash,
                            snapshot = snapshot.Id,
                            catalog_sha256 = snapshot.ContentSha256,
                            probe = Probe(snapshot.RemoteHash)
                        };
                        if (request.Scope == "catalog")
                        {
                            var (inventory, groups) = DescribeCatalogAssets(snapshot, catalog, request.SkipStories);
                            foreach (var item in groups.SelectMany(g => g.Items)) allowed.Add(item.Key, item);
                            Console.Error.WriteLine($"[asset-source] catalog.inventory region={LogField(region)} locale={LogField(locale)} keys={inventory.CatalogKeys} assets={inventory.Assets} jackets={inventory.DelegatedKeys["jackets"].Count} scores={inventory.DelegatedKeys["scores"].Count} skipped={inventory.Skipped.Values.Sum()} story_deferred={inventory.SkippedKeys.GetValueOrDefault("story_deferred")?.Count ?? 0} workers={Config.Workers}");
                            result = new { source, entry.MasterVersion, entry.ClientVersion, catalog_keys = inventory.CatalogKeys, inventory, groups };
                            break;
                        }
                        var keys = selected ?? SpecializedKeys(catalog, request.Scope);
                        Require(keys.Length > 0 && keys.Length <= Config.MaxKeys, "Empty or excessive catalog");
                        var items = keys.Select(k => selected == null ? DescribeAsset(snapshot, catalog, k, request, conversion)
                            : DescribeSelectedAsset(snapshot, catalog, k, request, conversion)).ToArray();
                        foreach (var item in items.OfType<SourceAsset>()) allowed.Add(item.Key, item);
                        result = new { source, entry.MasterVersion, entry.ClientVersion, items };
                        break;
                    case "extract":
                        stage = "extract.pinned_plan_check";
                        var key = request.Key ?? "";
                        if (snapshot == null || catalog == null || !allowed.TryGetValue(key, out var asset))
                            throw new InvalidDataException("Asset outside the pinned plan");
                        updaterSession!.Converter = asset.Converter;
                        if (asset.Profile == AcbProfile)
                        {
                            stage = "extract.acb_worker";
                            if (!cueSheets.TryGetValue(asset.Identity, out var sheet))
                                cueSheets[asset.Identity] = sheet = await CueSheetOutput(snapshot, catalog, asset);
                            result = sheet;
                        }
                        else
                        {
                            stage = "extract.bundle_download_worker";
                            result = SourceOutput(await ExportKey(snapshot, catalog, key, CancellationToken.None), scores, asset.Converter);
                        }
                        break;
                    case "extract_batch":
                        if (updaterSession!.Scope != "catalog" || snapshot == null || catalog == null)
                            throw new InvalidDataException("Asset batch requires an active catalog plan");
                        var batch = ValidateCatalogBatch(request.Keys, allowed);
                        stage = "extract.bundle_download_worker";
                        result = new { items = await ExtractCatalogBatch(snapshot, catalog, batch, shutdown.Token) };
                        break;
                    case "player":
                        Require(!jacketsOnly && changed.Count == 0, "Player requires pinned catalogs");
                        allowed.Clear();
                        stage = "player.catalog_refresh";
                        Require(request.StoriesOnly || request.StoryRegions == null, "story_regions requires stories_only");
                        Require(!request.IsolateStoryErrors || request.StoriesOnly, "isolate_story_errors requires stories_only");
                        var playerScopes = StoryPlayerScopes(request.StoryRegions);
                        var reusedScopes = playerScopes.Where(scope => !pinned.ContainsKey(scope)).ToArray();
                        Require(reusedScopes.All(reusedHashes.ContainsKey), "Player requires every catalog plan");
                        foreach (var playerScope in reusedScopes)
                        {
                            var expectedHash = reusedHashes[playerScope];
                            var metadataRegion = Config.MetadataRegionFor(playerScope.Region)!;
                            var refreshed = await RefreshSourceSnapshot(playerScope.Region, playerScope.Locale, planned[metadataRegion]);
                            if (expectedHash != refreshed.RemoteHash)
                            {
                                changed.Add(metadataRegion);
                                throw new InvalidDataException("Catalog changed after reusing a plan");
                            }
                            pinned.Add(playerScope, refreshed);
                        }
                        stage = "player.build";
                        result = await BuildProductionPlayer(pinned, request.SkipStories, request.StoryIds,
                            request.StorySkipIds, request.StoryBatchLimit, request.StoriesOnly, request.StoryRegions,
                            request.IsolateStoryErrors, request.PriorItems);
                        break;
                    case "finish":
                        var current = await ReadSourceVersions();
                        var stable = planned.Where(pair => !changed.Contains(pair.Key) && current[pair.Key] is JsonObject node &&
                            (ParseEntry(node) with { VerifiedAt = null }) == (pair.Value with { VerifiedAt = null })).Select(pair => pair.Key);
                        result = new
                        {
                            stable = stable.ToArray(),
                            catalog_refreshes = pinned.Count,
                            updaterSession.Downloads,
                            updaterSession.DownloadBytes,
                            updaterSession.Extractions,
                            Skipped = updaterSession.SkippedRequests
                        };
                        break;
                    default: throw new InvalidDataException("Unknown source action");
                }
            }
            catch (Exception error) when (error is not OperationCanceledException)
            {
                // Do not persist exception text: it can contain private URLs or upstream response bodies.
                if (request.Action == "plan") allowed.Clear();
                var reported = error is SourceStageException { InnerException: { } inner } ? inner : error;
                if (request.Action != "extract" || !LogCatalogSkip(request.Key, reported))
                {
                    requestFailed = true;
                    LogSourceFailure(request, stage, error);
                }
                result = new { error = reported.GetType().Name };
            }
            if (request.Action == "extract" && !requestFailed) CountSourceExtraction();
            if (request.Action == "finish") LogSourceFailureSummary();
            await output.WriteLineAsync(Json.Write(result));
            await output.FlushAsync();
            if (request.Action == "finish") return;
        }
        LogSourceFailureSummary();
    }

    private static SourceAsset[] ValidateCatalogBatch(string[]? keys, Dictionary<string, SourceAsset> allowed)
    {
        if (keys is not { Length: > 0 and <= CatalogBatchSize } || keys.Distinct(StringComparer.Ordinal).Count() != keys.Length)
            throw new InvalidDataException("Invalid catalog batch size or duplicate key");
        var batch = new SourceAsset[keys.Length];
        for (var index = 0; index < keys.Length; index++)
        {
            if (keys[index] is not { } key || !allowed.TryGetValue(key, out var asset) || asset.Converter is null)
                throw new InvalidDataException("Asset outside the pinned catalog plan");
            batch[index] = asset;
        }
        return batch;
    }

    private sealed record BatchResult(string Key, object? Result = null, string? Error = null);

    private async Task<BatchResult[]> ExtractCatalogBatch(Snapshot snapshot, Catalog catalog, SourceAsset[] batch, CancellationToken token)
    {
        var results = new BatchResult[batch.Length];
        await Parallel.ForEachAsync(Enumerable.Range(0, batch.Length),
            new ParallelOptions { MaxDegreeOfParallelism = Config.Workers, CancellationToken = token }, async (index, ct) =>
            {
                var asset = batch[index];
                try
                {
                    var manifest = await ExportKey(snapshot, catalog, asset.Key, ct);
                    results[index] = new(asset.Key, SourceOutput(manifest, false, asset.Converter));
                    CountSourceExtraction();
                }
                catch (Exception error) when (!ct.IsCancellationRequested)
                {
                    var reported = error is SourceStageException { InnerException: { } inner } ? inner : error;
                    if (LogCatalogSkip(asset.Key, reported)) CountSourceExtraction();
                    else LogSourceFailure(new("extract", Key: asset.Key, Converter: asset.Converter), "extract.bundle_download_worker", error);
                    results[index] = new(asset.Key, Error: reported.GetType().Name);
                }
            });
        return results;
    }

    private async Task<Snapshot> RefreshSourceSnapshot(string region, string locale, VersionEntry entry)
    {
        var task = StartRefresh(region, locale, cdnRoots: entry.CdnRoot, assets: entry.Assets,
            catalogVersion: entry.Assets == null ? entry.ResourceVersion : null);
        var completed = await Wait(task.Id);
        Require(completed.State == "succeeded" && completed.Snapshot != null, "Catalog refresh failed");
        return ResolveSnapshot(completed.Snapshot, region, locale);
    }

    private async Task<string?> SourceCatalogHash(Config scope, VersionEntry entry)
    {
        if (entry.Assets != null) return entry.Assets.Hash;
        foreach (var root in entry.CdnRoot.Split('|'))
        {
            try
            {
                var uri = (scope with { CdnRoot = root }).CatalogUri("hash", entry.ResourceVersion);
                return System.Text.Encoding.UTF8.GetString(await Fetch(uri, 65536, shutdown.Token)).Trim();
            }
            catch (Exception error) when (error is HttpRequestException or InvalidDataException or TaskCanceledException) { }
        }
        return null;
    }
    private async Task<JsonObject> ReadSourceVersions()
    {
        var document = JsonNode.Parse(await Fetch(Config.VersionUri(), 4 << 20, shutdown.Token, maxAttempts: 5));
        return document?["regions"] as JsonObject ?? throw new InvalidDataException("Missing regions");
    }

    private static PublishedFile JacketTexture(Manifest manifest, string name)
    {
        var pngs = manifest.Files.Where(file => file.MediaType == "image/png");
        return pngs.FirstOrDefault(file => file.Label == name) ?? pngs.FirstOrDefault()
            ?? throw new InvalidDataException($"{manifest.Key}: no PNG");
    }

    private string[] AssetKeys(SourceRequest request)
    {
        var prefix = request.Prefix;
        var keys = request.Keys;
        Require(request.Converter is "image" or "text" or "audio" or "video" or "cri", "Unknown asset converter");
        Require(prefix != null && prefix.EndsWith('/') && prefix[..^1].Split('/').All(SafeSegment), "Invalid asset prefix");
        Require(keys is { Length: > 0 } && keys.Length <= Config.MaxKeys, "Empty or excessive asset keys");
        foreach (var key in keys!)
            Require(key != null && key.StartsWith(prefix!, StringComparison.Ordinal) && key.Split('/').All(SafeSegment), "Invalid asset key");
        Require(keys.Distinct(StringComparer.Ordinal).Count() == keys.Length, "Duplicate asset keys");
        return keys.Order(StringComparer.Ordinal).ToArray();
    }

    private string[] CueSheetKeys(string[]? keys)
    {
        Require(keys is { Length: > 0 } && keys.Length <= Config.MaxKeys, "Empty or excessive cue sheets");
        foreach (var key in keys!)
        {
            Require(key != null && key.StartsWith(CuePrefix, StringComparison.Ordinal), "Invalid cue sheet key");
            var name = key![CuePrefix.Length..];
            Require(SafeSegment(name) && SafeSegment(name + ".acb") && name.All(c => char.IsAsciiLetterOrDigit(c) || c is '_' or '-'), "Invalid cue sheet name");
        }
        Require(keys.Distinct(StringComparer.Ordinal).Count() == keys.Length, "Duplicate cue sheets");
        return keys.Order(StringComparer.Ordinal).ToArray();
    }

    private static object SourceInputs(Source[] sources) =>
        sources.Select(s => new { id = BundleIdentity.Id(s.Location), s.PlainSha256, s.DownloadSha256 }).ToArray();

    private async Task<object> CueSheetOutput(Snapshot snapshot, Catalog catalog, SourceAsset asset)
    {
        var (bytes, sources) = await ReadCueSheet(snapshot, catalog, asset.Key, shutdown.Token);
        Require(sources.Select(s => BundleIdentity.Id(s.Location)).Order(StringComparer.Ordinal).SequenceEqual(asset.Dependencies), "Cue sheet dependencies changed");
        var sha256 = Crypto.Sha256(bytes);
        var path = Path.Combine(Config.DataDir, "tmp", asset.Identity + ".acb");
        await File.WriteAllBytesAsync(path, bytes, shutdown.Token);
        var file = new { name = asset.Key[CuePrefix.Length..] + ".acb", media_type = "application/x-cri-acb", bytes = bytes.LongLength, sha256, path };
        return new { inputs = SourceInputs(sources), files = new[] { file } };
    }

    private static bool AssetMedia(string converter, string mediaType) => converter switch
    {
        "image" => mediaType is "image/png" or "image/webp",
        "text" => mediaType is "application/json" or "text/plain; charset=utf-8" or "application/octet-stream",
        "audio" => mediaType == "audio/mp4",
        "video" => mediaType is "video/mp4" or "video/webm",
        "cri" => mediaType is "audio/mp4" or "video/mp4" or "video/webm",
        _ => false
    };

    internal object SourceOutput(Manifest manifest, bool scores, string? converter)
    {
        var inputs = SourceInputs(manifest.Sources);
        object DescribeFile(PublishedFile f, string? name = null) => new
        {
            name,
            f.MediaType,
            f.Bytes,
            f.Sha256,
            f.Metadata,
            path = Blobs.PathFor(f.Sha256)
        };
        if (converter != null)
        {
            // Only the specialist pipelines consume these auxiliary outputs. A missing
            // address or an unexpected format on any other file must not truncate an atlas.
            var names = PathNamesById(manifest);
            var files = new Dictionary<string, object>(StringComparer.Ordinal);
            foreach (var file in manifest.Files)
            {
                if ((converter == "image" && file.MediaType == "application/x-unity-astc") ||
                    (converter == "text" && file.MediaType == "application/gzip")) continue;
                Require(AssetMedia(converter, file.MediaType) && names.ContainsKey(file.Id), "Invalid or unaddressable asset media");
                if (converter == "text" && file.Bytes == 0)
                    throw new UnsupportedInputException("Empty TextAsset");
                var name = names[file.Id];
                files.TryAdd(name, DescribeFile(file, name));
            }
            Require(files.Count > 0, "No addressable asset media");
            return new { inputs, files = files.Values };
        }
        if (scores)
        {
            var text = manifest.Files.Single(f => f.MediaType != "application/gzip");
            var gzip = manifest.Files.SingleOrDefault(f => f.MediaType == "application/gzip");
            Require(text.MediaType == "application/json" || (text.MediaType == "text/plain; charset=utf-8" && Path.GetExtension(text.Name) == ".sus"), "Unexpected score format");
            var name = PathName(text) ?? throw new InvalidDataException("Unaddressable score");
            Require(text.Label == manifest.Key.Split('/')[^1] && (gzip == null || gzip.Label == text.Label), "Score TextAsset name mismatch");
            return new { inputs, files = new[] { DescribeFile(text, name) }, raw = gzip == null ? null : DescribeFile(gzip) };
        }
        var raw = manifest.Files.SingleOrDefault(f => f.MediaType == "application/x-unity-astc");
        var png = raw == null ? JacketTexture(manifest, manifest.Key.Split('/')[^1])
            : manifest.Files.Single(f => f.Name == raw.Label && f.MediaType == "image/png");
        var images = manifest with { Files = manifest.Files.Where(f => f.MediaType is "image/png" or "image/webp").ToArray() };
        Require(PathNamesById(images).ContainsKey(png.Id), "Unaddressable jacket texture");
        return new
        {
            texture = png.Sha256,
            astc = raw == null ? null : DescribeFile(raw),
            inputs,
            files = PathFiles(images).Select(p => DescribeFile(p.Value, p.Key))
        };
    }

    private static string AssetConversion(Config scope, string converter) => Crypto.Identity("assets/1", converter,
        converter is "audio" or "video" or "cri" ? Json.Write(scope.CriKey) : "");

    private static bool CriAsset(Location target) => target.Provider == Catalog.Cri || target.ResourceType.StartsWith("CriWare.", StringComparison.Ordinal);

    private static string AssetConverter(Location target) => target.ResourceType switch
    {
        "UnityEngine.Texture2D" or "UnityEngine.Sprite" or "UnityEngine.U2D.SpriteAtlas" => "image",
        "UnityEngine.TextAsset" => "text",
        "CriWare.Assets.CriAtomAcbAsset" or Worker.SplitAcbType => "audio",
        "CriWare.Assets.CriManaUsmAsset" => "video",
        _ when CriAsset(target) => "cri",
        _ => throw new InvalidDataException("Supported catalog type has no updater converter")
    };

    private static string? Specialist(string key, string type) => type switch
    {
        "UnityEngine.Texture2D" or "UnityEngine.Sprite" when key.StartsWith("Image/Jacket/", StringComparison.Ordinal) => "jackets",
        "UnityEngine.TextAsset" when key.StartsWith("Live/MusicScore/", StringComparison.Ordinal) => "scores",
        _ => null
    };

    private static bool SafeCatalogKey(string key) => key.Split('/').All(part => SafeSegment(part)
        && part is not ("__proto__" or "prototype" or "constructor") && !part.Contains('='));

    // Collapse aliases across the entire catalog BEFORE filtering by prefix. Otherwise an
    // alias outside a specialist directory can cause the same target to be planned twice.
    internal static string[] SpecializedKeys(Catalog catalog, string scope)
    {
        var prefix = scope == "scores" ? "Live/MusicScore/" : "Image/Jacket/";
        return ExportSelection.UniqueKeys(catalog, catalog.Keys.Keys)
            .Where(key => key.StartsWith(prefix, StringComparison.Ordinal) && SafeCatalogKey(key)
                && ExportSelection.SkipReason(catalog, key) == null && Specialist(key, catalog.Target(key).ResourceType) == scope)
            .ToArray();
    }

    private static bool StoryCatalogKey(string key) => key.StartsWith("Adv/", StringComparison.Ordinal)
        || key.StartsWith("UI/Prefab/Parts/Adv/Talk/", StringComparison.Ordinal)
        || key.StartsWith("EmbUI/Prefab/Parts/Adv/Talk/", StringComparison.Ordinal)
        || key.StartsWith("EmbCommon/Adv/", StringComparison.Ordinal)
        || key.StartsWith("Cri/Sound/adv_", StringComparison.OrdinalIgnoreCase)
        || key.StartsWith("Cri/Video/adv/", StringComparison.OrdinalIgnoreCase)
        || key.StartsWith("cri_assets_cri/sound/adv_", StringComparison.OrdinalIgnoreCase)
        || key.StartsWith("cri_assets_cri/video/adv/", StringComparison.OrdinalIgnoreCase);

    private static readonly Regex StoryTextTableRegex = new(
        @"\AAdv/Episode/[A-Za-z0-9_]+/[A-Za-z0-9_]+-(Episode|Text|Sound|SoundCueSheet|Video)\z",
        RegexOptions.CultureInvariant);

    internal static bool StoryTextTableKey(string key) => StoryTextTableRegex.IsMatch(key);

    // Bump the no-story revision whenever deferral rules change so prior inventories with a matching
    // remote catalog hash cannot be reused via `unchanged` and fail the new audit rules.
    internal static string CatalogPlanVersion(bool skipStories) =>
        skipStories ? "assets-catalog-plan/2-no-story/4" : "assets-catalog-plan/2";

    internal (CatalogInventory Inventory, CatalogAssetGroup[] Groups) DescribeCatalogAssets(Snapshot snapshot, Catalog catalog, bool skipStories = false)
    {
        var keys = ExportSelection.UniqueKeys(catalog, catalog.Keys.Keys);
        Require(keys.Length > 0 && keys.Length <= Config.MaxKeys, "Empty or excessive catalog");
        var grouped = new SortedDictionary<string, List<SourceAsset>>(StringComparer.Ordinal);
        var delegated = new Dictionary<string, List<string>> { ["jackets"] = [], ["scores"] = [] };
        var skipped = new Dictionary<string, List<string>>(StringComparer.Ordinal);
        var types = new Dictionary<string, string>(StringComparer.Ordinal);
        var selectedConfig = Config.ForSnapshot(snapshot);
        foreach (var key in keys)
        {
            // Only explicit service skip reasons are nonfatal. Never expose dependency paths
            // or exception text, or treat malformed dependencies as an ambiguous label.
            var reason = ExportSelection.SkipReason(catalog, key) switch
            {
                null => null,
                "Ambiguous asset key" => "ambiguous_key",
                string message when message.StartsWith("Unsupported local dependency:", StringComparison.Ordinal) => "local_dependency",
                string message when message.StartsWith("Unsupported export type:", StringComparison.Ordinal) => "unsupported_type",
                _ => throw new InvalidDataException("Unrecognized catalog skip reason")
            };
            var target = reason == "ambiguous_key" ? null : catalog.Target(key);
            var type = target?.ResourceType ?? "Ambiguous";
            if (type.Length is 0 or > 255 || !Regex.IsMatch(type, @"\A[A-Za-z_][A-Za-z0-9_.+`]*\z")) type = "Redacted";
            var auditKey = key;
            if (!SafeCatalogKey(key))
            {
                auditKey = "redacted-" + Crypto.Sha256(System.Text.Encoding.UTF8.GetBytes(key));
                reason = "unsafe_key";
            }
            types.Add(auditKey, type);
            if (reason is null && skipStories && StoryCatalogKey(key)
                && !(type == "UnityEngine.TextAsset" && StoryTextTableKey(key)))
                reason = "story_deferred";
            if (reason != null)
            {
                (skipped.TryGetValue(reason, out var list) ? list : skipped[reason] = []).Add(auditKey);
                continue;
            }
            if (Specialist(key, type) is { } scope)
            {
                Require(ExportInputs(catalog, key).Locations.Length > 0, "Missing asset dependencies");
                delegated[scope].Add(key);
                continue;
            }
            var converter = AssetConverter(target!);
            var request = new SourceRequest("plan", Scope: "assets", Converter: converter);
            var item = DescribeAsset(snapshot, catalog, key, request, AssetConversion(selectedConfig, converter));
            (grouped.TryGetValue(converter, out var group) ? group : grouped[converter] = []).Add(item);
        }
        var inventory = new CatalogInventory(grouped.ToDictionary(pair => pair.Key, pair => pair.Value.Count), delegated, skipped, types);
        return (inventory, grouped.Select(pair => new CatalogAssetGroup(pair.Key, pair.Value.ToArray())).ToArray());
    }

    // Explicit selections retain per-key errors (including keys missing in this region).
    // Full-catalog and specialist discovery must instead abort on invalid export inputs.
    private object DescribeSelectedAsset(Snapshot snapshot, Catalog catalog, string key, SourceRequest request, string? conversion)
    {
        try
        {
            Require(ExportSelection.SkipReason(catalog, key) == null, "Unsupported asset");
            return DescribeAsset(snapshot, catalog, key, request, conversion);
        }
        catch (InvalidDataException) { return new { key, error = "unsupported" }; }
    }

    private SourceAsset DescribeAsset(Snapshot snapshot, Catalog catalog, string key, SourceRequest request, string? conversion)
    {
        var scope = request.Scope;
        var (target, profile, dependencies) = scope == "bgm"
            ? (catalog.Target(key), AcbProfile, CueSheetDependencies(catalog, key))
            : ExportInputs(catalog, key);
        Require(dependencies.Length > 0, "Missing asset dependencies");
        var version = scope switch
        {
            "assets" when (request.Converter == "cri" ? CriAsset(target) : request.Converter == AssetConverter(target)) => conversion!,
            "bgm" when target.ResourceType is "CriWare.Assets.CriAtomAcbAsset" or Worker.SplitAcbType => "bgm/1",
            "scores" when target.ResourceType == "UnityEngine.TextAsset" => "score/1",
            "jackets" when target.ResourceType is "UnityEngine.Texture2D" or "UnityEngine.Sprite" => "jacket/2",
            _ => throw new InvalidDataException("Unexpected asset type")
        };
        var ids = dependencies.OrderBy(l => l.Id).Select(BundleIdentity.Id).ToArray();
        if (scope == "bgm") Array.Sort(ids, StringComparer.Ordinal);
        var strong = Wanted(dependencies) != null;
        // Strong bundles carry a non-zero content hash + size (+ CRC) in `ids`, so they remain
        // content-addressed across versions (including JP's versioned BundleRoot). Weak bundles
        // without a content hash stay pinned to their exact BundleRoot and snapshot.
        var origin = strong ? snapshot.CdnRoot : (snapshot.Assets?.BundleRoot ?? snapshot.CdnRoot);
        var identity = Crypto.Identity(version, origin, key, target.Internal, target.Provider, target.ResourceType,
            profile, classDataIdentity, Json.Write(ids), strong ? "" : snapshot.Id);
        return new SourceAsset(key, identity, ids, profile, request.Scope == "assets" ? request.Converter : null);
    }
}
