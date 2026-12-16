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
        public long Downloads, DownloadBytes, Extractions, ExtractRequests, FailedRequests;
        public bool FailureSummaryLogged;
        public string? Region, Locale, Scope, Converter;
        public Dictionary<string, long> Failures { get; } = new(StringComparer.Ordinal);
    }

    private static string SafeReason(Exception error)
    {
        if (error is HttpRequestException http && http.StatusCode is { } status) return $"http_status_{(int)status}";
        if (error is TaskCanceledException) return "timeout_or_cancelled";
        if (error is FileNotFoundException) return "file_not_found";
        if (error is UnauthorizedAccessException) return "access_denied";
        if (error is OutOfMemoryException) return "out_of_memory";
        if (error is not InvalidDataException and not UnsupportedInputException) return "-";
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
            session.ExtractRequests++;
            session.FailedRequests++;
        }
        var region = request.Region ?? session?.Region;
        var locale = request.Locale ?? session?.Locale;
        var scope = request.Action == "extract" ? session?.Scope ?? request.Scope : request.Scope;
        var converter = request.Action == "extract" ? session?.Converter ?? request.Converter : request.Converter;
        var signature = string.Join("|", new[] { request.Action, scope, region, locale, converter, stage, error.GetType().Name });
        var count = 1L;
        if (session != null)
        {
            count = session.Failures.GetValueOrDefault(signature) + 1;
            session.Failures[signature] = count;
        }
        if (count <= 3)
        {
            var key = request.Key ?? (request.Keys is { Length: 1 } ? request.Keys[0] : null);
            Console.Error.WriteLine($"[asset-source] request.failed action={LogField(request.Action)} stage={LogField(stage)} scope={LogField(scope)} region={LogField(region)} locale={LogField(locale)} converter={LogField(converter)} key={LogField(key)} key_count={request.Keys?.Length ?? 0} error_type={error.GetType().Name} reason={LogField(SafeReason(error))}");
        }
    }

    private void LogSourceFailureSummary()
    {
        if (updaterSession == null || updaterSession.FailureSummaryLogged) return;
        updaterSession.FailureSummaryLogged = true;
        foreach (var (signature, count) in updaterSession.Failures.Where(pair => pair.Value > 3))
            Console.Error.WriteLine($"[asset-source] request.failed.summary group={LogField(signature)} suppressed={count - 3}");
        Console.Error.WriteLine($"[asset-source] extract.summary requests={updaterSession.ExtractRequests} failed={updaterSession.FailedRequests} succeeded={updaterSession.ExtractRequests - updaterSession.FailedRequests}");
    }
    private UpdaterSession? updaterSession;
    private const string AcbProfile = "csharp-acb-v1";
    private const string CuePrefix = "Cri/Sound/";
    private sealed record SourceRequest(string Action, string? Region = null, string? Locale = null, string? Key = null, string? Known = null,
        string Scope = "jackets", string[]? Keys = null, string? Prefix = null, string? Converter = null);
    private sealed record SourceAsset(string Key, string Identity, string[] Dependencies, string Profile);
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
        string? converter = null;
        var scores = false;
        while (await input.ReadLineAsync() is { } line)
        {
            var request = Json.Read<SourceRequest>(line);
            object result;
            var stage = request.Action switch { "plan" => "plan.validate", "extract" => "extract.lookup", "finish" => "source.verify", _ => "request" };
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
                        Require(request.Scope == "jackets" || (!jacketsOnly && request.Scope is "scores" or "bgm" or "assets"), "Unknown scope");
                        scores = request.Scope == "scores";
                        converter = request.Scope == "assets" ? request.Converter : null;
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
                        var conversion = converter == null ? null : Crypto.Identity("assets/1", converter,
                            converter is "audio" or "video" ? Json.Write(scope.CriKey) : "");
                        var planVersion = request.Scope switch
                        {
                            "assets" => Crypto.Identity("assets-plan/1", conversion!, request.Prefix!, Json.Write(selected)),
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
                            var refreshTask = StartRefresh(region, locale, cdnRoots: entry.CdnRoot, assets: entry.Assets,
                                catalogVersion: entry.Assets == null ? entry.ResourceVersion : null);
                            var completed = await Wait(refreshTask.Id);
                            Require(completed.State == "succeeded" && completed.Snapshot != null, "Catalog refresh failed");
                            saved = ResolveSnapshot(completed.Snapshot, region, locale);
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
                        var prefix = scores ? "Live/MusicScore/" : "Image/Jacket/";
                        var keys = selected ?? catalog.Keys.Keys.Where(k => k.StartsWith(prefix, StringComparison.Ordinal)).ToArray();
                        Require(keys.Length > 0 && keys.Length <= Config.MaxKeys, "Empty or excessive catalog");
                        var items = keys.Select(k => DescribeAsset(snapshot, catalog, k, request, conversion)).ToArray();
                        foreach (var item in items.OfType<SourceAsset>()) allowed.Add(item.Key, item);
                        result = new
                        {
                            source = new
                            {
                                region,
                                locale,
                                metadata_region = name,
                                entry.ResourceVersion,
                                resource_hash = entry.Assets?.Hash,
                                snapshot = snapshot.Id,
                                catalog_sha256 = snapshot.ContentSha256,
                                probe = Probe(snapshot.RemoteHash)
                            },
                            entry.MasterVersion,
                            entry.ClientVersion,
                            items
                        };
                        break;
                    case "extract":
                        stage = "extract.pinned_plan_check";
                        var key = request.Key ?? "";
                        if (snapshot == null || catalog == null || !allowed.TryGetValue(key, out var asset))
                            throw new InvalidDataException("Asset outside the pinned plan");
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
                            result = SourceOutput(await ExportKey(snapshot, catalog, key, CancellationToken.None), scores, converter);
                        }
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
                            updaterSession.Extractions
                        };
                        break;
                    default: throw new InvalidDataException("Unknown source action");
                }
            }
            catch (Exception error) when (error is not OperationCanceledException)
            {
                // Do not persist exception text: it can contain private URLs or upstream response bodies.
                requestFailed = true;
                var reported = error is SourceStageException { InnerException: { } inner } ? inner : error;
                LogSourceFailure(request, stage, error);
                result = new { error = reported.GetType().Name };
            }
            if (request.Action == "extract" && !requestFailed)
            {
                updaterSession!.ExtractRequests++;
                if (updaterSession.ExtractRequests % 100 == 0)
                    Console.Error.WriteLine($"[asset-source] extract.progress scope={LogField(updaterSession.Scope)} region={LogField(updaterSession.Region)} locale={LogField(updaterSession.Locale)} completed={updaterSession.ExtractRequests} failed={updaterSession.FailedRequests}");
            }
            if (request.Action == "finish") LogSourceFailureSummary();
            await output.WriteLineAsync(Json.Write(result));
            await output.FlushAsync();
            if (request.Action == "finish") return;
        }
        LogSourceFailureSummary();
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
        var document = JsonNode.Parse(await Fetch(Config.VersionUri(), 4 << 20, shutdown.Token));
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
        Require(request.Converter is "image" or "text" or "audio" or "video", "Unknown asset converter");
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
        "text" => mediaType is "application/json" or "text/plain; charset=utf-8",
        "audio" => mediaType == "audio/mp4",
        "video" => mediaType == "video/mp4",
        _ => false
    };

    private object SourceOutput(Manifest manifest, bool scores, string? converter)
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
            var files = PathFiles(manifest).Where(pair => AssetMedia(converter, pair.Value.MediaType))
                .Select(pair => DescribeFile(pair.Value, pair.Key)).ToArray();
            Require(files.Length > 0, "No addressable asset media");
            return new { inputs, files };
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

    private static bool AssetType(string? converter, string resourceType) => converter switch
    {
        "image" => resourceType is "UnityEngine.Texture2D" or "UnityEngine.Sprite" or "UnityEngine.U2D.SpriteAtlas",
        "text" => resourceType == "UnityEngine.TextAsset",
        "audio" => resourceType is "CriWare.Assets.CriAtomAcbAsset" or Worker.SplitAcbType,
        "video" => resourceType == "CriWare.Assets.CriManaUsmAsset",
        _ => false
    };

    private object DescribeAsset(Snapshot snapshot, Catalog catalog, string key, SourceRequest request, string? conversion)
    {
        try
        {
            var scope = request.Scope;
            Require(key.Split('/').All(SafeSegment) && ExportSelection.SkipReason(catalog, key) == null, "Unsupported asset");
            var (target, profile, dependencies) = scope == "bgm"
                ? (catalog.Target(key), AcbProfile, CueSheetDependencies(catalog, key))
                : ExportInputs(catalog, key);
            var version = scope switch
            {
                "assets" when AssetType(request.Converter, target.ResourceType) => conversion!,
                "bgm" when target.ResourceType is "CriWare.Assets.CriAtomAcbAsset" or Worker.SplitAcbType => "bgm/1",
                "scores" when target.ResourceType == "UnityEngine.TextAsset" => "score/1",
                "jackets" when target.ResourceType is "UnityEngine.Texture2D" or "UnityEngine.Sprite" => "jacket/2",
                _ => throw new InvalidDataException("Unexpected asset type")
            };
            var ids = dependencies.OrderBy(l => l.Id).Select(BundleIdentity.Id).ToArray();
            if (scope == "bgm") Array.Sort(ids, StringComparer.Ordinal);
            var strong = Wanted(dependencies) != null && dependencies.All(l => l.Options!.Crc != 0);
            // A JP placeholder is only a filename. Its version/hash-specific root must stay in the identity.
            var origin = snapshot.Assets?.BundleRoot ?? snapshot.CdnRoot;
            var identity = Crypto.Identity(version, origin, key, target.Internal, target.Provider, target.ResourceType,
                profile, classDataIdentity, Json.Write(ids), strong ? "" : snapshot.Id);
            return new SourceAsset(key, identity, ids, profile);
        }
        catch (InvalidDataException) { return new { key, error = "unsupported" }; }
    }
}
