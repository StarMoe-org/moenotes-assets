using System.Text.Json.Nodes;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public sealed partial class AssetService
{
    private sealed class UpdaterSession
    {
        public long Downloads, DownloadBytes, Extractions;
    }
    private UpdaterSession? updaterSession;
    private sealed record SourceRequest(string Action, string? Region = null, string? Locale = null, string? Key = null, string? Known = null, string Scope = "jackets");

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
        var allowed = new HashSet<string>(StringComparer.Ordinal);
        Snapshot? snapshot = null;
        Catalog? catalog = null;
        var scores = false;
        while (await input.ReadLineAsync() is { } line)
        {
            var request = Json.Read<SourceRequest>(line);
            object result;
            try
            {
                switch (request.Action)
                {
                    case "plan":
                        allowed.Clear();
                        snapshot = null;
                        catalog = null;
                        Require(request.Scope == "jackets" || (!jacketsOnly && request.Scope == "scores"), "Unknown scope");
                        scores = request.Scope == "scores";
                        var region = request.Region ?? throw new InvalidDataException("Missing region");
                        var locale = request.Locale ?? throw new InvalidDataException("Missing locale");
                        var name = Config.MetadataRegionFor(region) ?? throw new InvalidDataException("Untracked region");
                        var entry = ParseEntry(versions[name] as JsonObject ?? throw new InvalidDataException("Missing metadata"));
                        Require((region == "jp") == (entry.Assets != null), "Unexpected asset provider");
                        planned[name] = entry;
                        var scope = Config.ForRegion(region, locale);
                        string? Probe(string remoteHash) => remoteHash.Length is 32 or 64 && remoteHash.All(char.IsAsciiHexDigit) && remoteHash.Any(c => c != '0')
                            ? Crypto.Identity(scores ? "score-plan/1" : "jacket-plan/2", region, locale, name, entry.ResourceVersion, entry.CdnRoot, remoteHash, Worker.Profile, classDataIdentity)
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
                        (snapshot, catalog) = GetSnapshot(saved.Id, region, locale);
                        var prefix = scores ? "Live/MusicScore/" : "Image/Jacket/";
                        var keys = catalog.Keys.Keys.Where(k => k.StartsWith(prefix, StringComparison.Ordinal)).ToArray();
                        Require(keys.Length > 0 && keys.Length <= Config.MaxKeys, "Empty or excessive catalog");
                        var items = keys.Select(k => DescribeAsset(snapshot, catalog, k, scores, allowed)).ToArray();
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
                        var key = request.Key ?? "";
                        Require(snapshot != null && catalog != null && allowed.Contains(key), "Asset outside the pinned plan");
                        var manifest = await ExportKey(snapshot!, catalog!, key, CancellationToken.None);
                        result = SourceOutput(manifest, scores);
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
                // Persist only a category. A transport exception can contain a private URL.
                result = new { error = error.GetType().Name };
            }
            await output.WriteLineAsync(Json.Write(result));
            await output.FlushAsync();
            if (request.Action == "finish") return;
        }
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

    private object SourceOutput(Manifest manifest, bool scores)
    {
        var inputs = manifest.Sources.Select(s => new { id = BundleIdentity.Id(s.Location), s.PlainSha256, s.DownloadSha256 });
        object DescribeFile(PublishedFile f, string? name = null) => new
        {
            name,
            f.MediaType,
            f.Bytes,
            f.Sha256,
            f.Metadata,
            path = Blobs.PathFor(f.Sha256)
        };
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

    private object DescribeAsset(Snapshot snapshot, Catalog catalog, string key, bool scores, HashSet<string> allowed)
    {
        try
        {
            Require(key.Split('/').All(SafeSegment) && ExportSelection.SkipReason(catalog, key) == null, "Unsupported asset");
            var (target, profile, dependencies) = ExportInputs(catalog, key);
            Require(scores ? target.ResourceType == "UnityEngine.TextAsset" : target.ResourceType is "UnityEngine.Texture2D" or "UnityEngine.Sprite", "Unexpected asset type");
            var ids = dependencies.OrderBy(l => l.Id).Select(BundleIdentity.Id).ToArray();
            var strong = Wanted(dependencies) != null && dependencies.All(l => l.Options!.Crc != 0);
            // A JP placeholder is only a filename. Its version/hash-specific root must stay in the identity.
            var origin = snapshot.Assets?.BundleRoot ?? snapshot.CdnRoot;
            var identity = Crypto.Identity(scores ? "score/1" : "jacket/2", origin, key, target.Internal, target.Provider, target.ResourceType,
                profile, classDataIdentity, Json.Write(ids), strong ? "" : snapshot.Id);
            allowed.Add(key);
            return new { key, identity, dependencies = ids, profile };
        }
        catch (InvalidDataException) { return new { key, error = "unsupported" }; }
    }
}
