using System.Collections;
using System.Collections.Concurrent;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public sealed partial class AssetService
{
    internal static readonly string[] ProductionStoryMasterTables =
    [
        "MasterAdv", "MasterAdvChat", "MasterCharacterFriendship", "MasterHomeSpot", "MasterStoryChapter",
        "MasterStoryEpisode", "MasterStoryFriendshipEpisode", "MasterStoryHomeSpotTapTalkEpisode",
        "MasterStoryLiveResultEpisode"
    ];
    private static readonly (string Role, string Suffix)[] StoryShards =
    [
        ("text", "-Text"), ("sound", "-Sound"), ("cuesheets", "-SoundCueSheet"), ("video", "-Video")
    ];
    private static readonly string[] ProductionStoryLanguages = ["ja", "en", "zh-Hant", "zh-Hans", "ko"];

    internal sealed record PlayerStoryPlan(ChartSource Source, long AdvId, string Asset, string Key, Location Target,
        JsonObject Master, JsonObject? Title, string[] PresentKeys, Dictionary<string, string> ShardInternals, Location[] Locations);
    internal sealed record PlayerStoryArtifact(Artifact Artifact, byte[] Bytes);
    internal sealed record PlayerStoryResourceExport(AdvStory.Resource Resource, PlayerStoryArtifact[] Artifacts);
    internal sealed record PlayerStoryDocument(PlayerStoryPlan Plan, AdvStory.Episode Episode,
        PlayerStoryResourceExport[]? ResourceExports = null, PlayerStoryRuntime? Runtime = null);
    internal sealed record PlayerStorySiteResult(int StoryCount, int StoryModels);
    internal sealed record PlayerStoryBatch(PlayerStoryPlan[] Plans, long[] SelectedIds, long[] DeferredIds);
    private sealed record StorySourceRow(ChartSource Source, JsonObject Master, string Asset, string Key);

    private static PlayerStoryPlan CreateStoryPlan(StorySourceRow row, long id)
    {
        var source = row.Source;
        Require(source.Catalog.Keys.ContainsKey(row.Key),
            $"Missing story episode shard {source.Region}/{source.Snapshot.Locale}/{id}/{row.Key}");
        var target = source.Catalog.Target(row.Key);
        var locations = new Dictionary<uint, Location>();
        AddStoryBundles(source.Catalog, row.Key, locations);
        var internals = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (var (role, suffix) in StoryShards)
        {
            var sibling = row.Key + suffix;
            if (!source.Catalog.Keys.ContainsKey(sibling)) continue;
            var shard = source.Catalog.Target(sibling);
            Require(shard.ResourceType == "UnityEngine.TextAsset", $"Invalid ADV {role} shard type {source.Region}/{source.Snapshot.Locale}/{id}");
            Require(!string.IsNullOrWhiteSpace(shard.Internal) && internals.TryAdd(role, shard.Internal),
                $"Invalid ADV {role} shard internal id {source.Region}/{source.Snapshot.Locale}/{id}");
            AddStoryBundles(source.Catalog, sibling, locations);
        }
        Require(locations.Count > 0, $"No downloadable story episode bundles {source.Region}/{source.Snapshot.Locale}/{id}");
        return new(source, id, row.Asset, row.Key, target, row.Master, StoryTitle(source.Master, row.Master),
            [.. source.Catalog.Keys.Keys], internals, [.. locations.Values.OrderBy(l => l.Id)]);
    }

    private static Dictionary<long, List<StorySourceRow>> StorySourceRows(IReadOnlyList<ChartSource> sources)
    {
        var rows = new Dictionary<long, List<StorySourceRow>>();
        foreach (var source in sources)
        {
            foreach (var table in ProductionStoryMasterTables.Append("MasterText"))
                Require(source.Master.TryGetValue(table, out _), $"Missing story master table {source.Region}/{table}");
            Require(source.Master["MasterAdv"].Count > 0, $"No MasterAdv rows in {source.Region}/{source.Snapshot.Locale}");
            var seenIds = new HashSet<long>();
            var seenKeys = new HashSet<string>(StringComparer.Ordinal);
            foreach (var node in source.Master["MasterAdv"])
            {
                var master = node?.AsObject() ?? throw new InvalidDataException("Invalid MasterAdv row");
                var id = ChartSite.Integer(master["_id"]);
                Require(id > 0 && seenIds.Add(id), $"Invalid or duplicate MasterAdv id {source.Region}/{source.Snapshot.Locale}/{id}");
                var asset = master["_advEpisodeAsset"]?.GetValue<string>() ?? "";
                AdvStory.RequirePath(asset);
                var key = $"{AdvStory.EpisodePrefix}{asset}/{asset}";
                Require(seenKeys.Add(key), $"Missing story episode shard {source.Region}/{source.Snapshot.Locale}/{id}/{key}");
                if (!rows.TryGetValue(id, out var list)) rows[id] = list = [];
                list.Add(new(source, master, asset, key));
            }
        }
        return rows;
    }

    // C# does not yet emit ui/simple/ui.json or host/host.json for Overlay episodes; until it does (or an explicit
    // opt-in override is set), incremental/full selection defers them so partial manifests never reach the site.
    internal static bool OverlayStoriesSupported
    {
        get
        {
            var flag = Environment.GetEnvironmentVariable("MOENOTES_STORY_OVERLAY_ENABLED")?.Trim();
            return flag is not null && (flag.Equals("1", StringComparison.Ordinal) ||
                flag.Equals("true", StringComparison.OrdinalIgnoreCase) || flag.Equals("yes", StringComparison.OrdinalIgnoreCase));
        }
    }

    private static bool IsOverlayStoryMaster(JsonObject master) =>
        master["_playbackMode"] is { } mode && ChartSite.Integer(mode) == 1;

    /// <summary>Catalog scopes selected for story planning/build; null keeps all five player scopes.</summary>
    internal static (string Region, string Locale)[] StoryPlayerScopes(string[]? storyRegions)
    {
        if (storyRegions == null) return PlayerScopes;
        Require(storyRegions.Length > 0, "story_regions must not be empty");
        var regions = new HashSet<string>(StringComparer.Ordinal);
        foreach (var region in storyRegions)
            Require(region is "tw" or "en" or "kr" or "jp" && regions.Add(region), $"Invalid or duplicate story region {region}");
        return [.. PlayerScopes.Where(scope => regions.Contains(scope.Region))];
    }

    private static ChartSource[] FilterStorySources(IReadOnlyList<ChartSource> sources, string[]? storyRegions)
    {
        var scopes = StoryPlayerScopes(storyRegions).ToHashSet();
        return [.. sources.Where(source => scopes.Contains((source.Region, source.Snapshot.Locale)))];
    }

    /// <summary>Plans every MasterAdv episode against its own pinned region/locale catalog.</summary>
    internal static PlayerStoryPlan[] ProductionStories(IReadOnlyList<ChartSource> sources, string[]? storyRegions = null)
    {
        var rows = StorySourceRows(FilterStorySources(sources, storyRegions));
        var plans = new List<PlayerStoryPlan>();
        foreach (var (id, list) in rows)
        {
            if (!OverlayStoriesSupported && list.Any(row => IsOverlayStoryMaster(row.Master))) continue;
            foreach (var row in list) plans.Add(CreateStoryPlan(row, id));
        }
        return OrderStoryPlans(plans);
    }

    internal static PlayerStoryPlan[] OrderStoryPlans(IEnumerable<PlayerStoryPlan> plans) =>
        [.. plans.OrderBy(p => p.Source.Region, StringComparer.Ordinal).ThenBy(p => p.Source.Snapshot.Locale, StringComparer.Ordinal).ThenBy(p => p.AdvId)];

    /// <summary>Selects exact or incremental (missing + bounded) episodes while reporting unavailable shards.</summary>
    internal static PlayerStoryBatch SelectProductionStories(IReadOnlyList<ChartSource> sources,
        IReadOnlyList<long>? storyIds, IReadOnlyList<long>? skipIds, int? batchLimit, string[]? storyRegions = null)
    {
        var rows = StorySourceRows(FilterStorySources(sources, storyRegions));
        if (storyIds != null)
        {
            var wanted = storyIds.Distinct().Order().ToArray();
            Require(wanted.Length > 0 && wanted.All(id => id > 0), "Invalid story id selection");
            var selectedPlans = new List<PlayerStoryPlan>();
            foreach (var id in wanted)
            {
                Require(rows.ContainsKey(id), $"Unknown story id {id}");
                foreach (var row in rows[id]) selectedPlans.Add(CreateStoryPlan(row, id));
            }
            return new(OrderStoryPlans(selectedPlans), wanted, []);
        }
        var skip = skipIds?.ToHashSet() ?? [];
        var ready = new List<long>();
        var deferred = new List<long>();
        foreach (var id in rows.Keys.Order())
        {
            if (skip.Contains(id)) continue;
            if (!OverlayStoriesSupported && rows[id].Any(row => IsOverlayStoryMaster(row.Master)))
            {
                deferred.Add(id);
                continue;
            }
            if (rows[id].All(row => row.Source.Catalog.Keys.ContainsKey(row.Key))) ready.Add(id);
            else deferred.Add(id);
        }
        var limit = batchLimit is > 0 ? batchLimit.Value : int.MaxValue;
        var selected = ready.Take(limit).ToArray();
        var plans = new List<PlayerStoryPlan>();
        foreach (var id in selected)
            foreach (var row in rows[id]) plans.Add(CreateStoryPlan(row, id));
        return new(OrderStoryPlans(plans), selected, [.. deferred]);
    }

    private static bool IsApkProvidedStoryBundle(Location location) =>
        location.Internal.EndsWith("/shared_monoscripts.bundle", StringComparison.Ordinal) ||
        location.Internal.EndsWith("/embthirdparty_assets_embthirdparty_textmeshpro_shaders_tmp_sdf-mobile.bundle", StringComparison.Ordinal);

    private static bool IsDownloadableStoryLocation(Location location) =>
        !IsApkProvidedStoryBundle(location) &&
        (Catalog.IsRemote(location.Internal) || Catalog.IsAddressablesRuntime(location.Internal));

    private static void AddStoryBundles(Catalog catalog, string key, Dictionary<uint, Location> locations)
    {
        var closure = catalog.Closure(key);
        var local = closure.Where(location => !IsDownloadableStoryLocation(location)).ToArray();
        Require(local.All(IsApkProvidedStoryBundle), $"Unsupported local story dependency for {key}");
        foreach (var location in closure.Where(IsDownloadableStoryLocation)) locations.TryAdd(location.Id, location);
    }

    private static JsonObject? StoryTitle(Dictionary<string, JsonArray> master, JsonObject row)
    {
        var id = row.FirstOrDefault(pair => pair.Key.Equals("_titleTextID", StringComparison.OrdinalIgnoreCase)).Value;
        if (id == null) return null;
        return master["MasterText"].Select(item => item?.AsObject()).FirstOrDefault(text => text != null && JsonNode.DeepEquals(text["_id"], id))?.DeepClone().AsObject();
    }

    private async Task<byte[]> RunPlayerJsonWorker(ChartSource source, Location target, Location[] locations, string? mode,
        AdvStory.WorkerContext? adv, CancellationToken token)
    {
        Require(locations.Length > 0 && locations.Sum(location => location.Options?.Size ?? long.MaxValue) <= Config.ExpandedBytes,
            "Story dependency set budget");
        using var reservation = await Budget.ReserveAsync(locations.Sum(location => location.Options!.Size) + Config.InputBytes + Config.ExpandedBytes, token);
        var leases = new List<SharedWork<Download>.Lease>();
        var stage = Path.Combine(Config.DataDir, "tmp", "player-story-" + Guid.NewGuid().ToString("N"));
        try
        {
            foreach (var location in locations)
                leases.Add(await downloadWork.Join(source.Snapshot.Id + ":" + location.Id, ct => DownloadOne(source.Snapshot, location, ct), token));
            Directory.CreateDirectory(stage);
            var output = Path.Combine(stage, "out");
            Artifact[] files;
            await workers.WaitAsync(token);
            try
            {
                if (updaterSession != null) Interlocked.Increment(ref updaterSession.Extractions);
                files = await Processes.Worker(new(Config.ForSnapshot(source.Snapshot), target,
                    leases.Select(lease => lease.Value.Input).ToArray(), output, Mode: mode, Adv: adv), stage, token);
            }
            finally { workers.Release(); }
            Require(files.Length == 1 && files[0].MediaType == "application/json" && Path.GetFileName(files[0].Name) == files[0].Name,
                "ADV worker did not return one JSON episode");
            var path = Path.Combine(output, files[0].Name);
            var bytes = await File.ReadAllBytesAsync(path, token);
            Require(bytes.LongLength == files[0].Bytes && Convert.ToHexStringLower(SHA256.HashData(bytes)) == files[0].Sha256,
                "ADV worker artifact digest mismatch");
            return bytes;
        }
        finally
        {
            try { RemoveTree(stage); }
            finally { foreach (var lease in leases) await lease.DisposeAsync(); }
        }
    }

    private static Location[] PlayerStoryResourceLocations(ChartSource source, AdvStory.Resource resource)
    {
        _ = source.Catalog.Target(resource.Address);
        var closure = source.Catalog.Closure(resource.Address);
        var local = closure.Where(location => !IsDownloadableStoryLocation(location)).ToArray();
        Require(local.All(IsApkProvidedStoryBundle), $"Unsupported local story resource dependency {resource.Kind}/{resource.Address}");
        var locations = closure.Where(IsDownloadableStoryLocation).ToArray();
        Require(locations.Length > 0, $"No downloadable story resource bundles {resource.Kind}/{resource.Address}");
        return locations;
    }

    internal static PlayerStoryResourceExport EmbeddedStoryResourceExport(AdvStory.Resource resource, ApkData.StoryRuntimeEntry entry) =>
        new(resource, entry.Artifacts.Select(item => new PlayerStoryArtifact(
            new Artifact(item.Name, $"embedded APK story runtime {resource.Address}", item.MediaType, item.Bytes.LongLength, item.Sha256, null),
            item.Bytes)).ToArray());

    internal static string StoryResourceL1Key(Config config, string classDataIdentity, ChartSource source,
        AdvStory.Resource resource, Location target, IEnumerable<Location> locations, PlayerApk apk)
    {
        var sceneKind = resource.Kind is not ("audio" or "video");
        var locationIdentities = locations.Select(location => location.Options != null && BundleIdentity.Candidate(location) != null
            ? "b:" + BundleIdentity.Id(location)
            : $"s:{source.Snapshot.Id}:{location.Id}").Order(StringComparer.Ordinal);
        var parts = new List<string>
        {
            "story-resource-l1/1",
            source.Region,
            source.Snapshot.CdnRoot,
            source.Snapshot.Assets?.BundleRoot ?? "",
            resource.Kind,
            resource.Address,
            target.Internal,
            target.ResourceType,
            config.ForSnapshot(source.Snapshot).CriKey.ToString(System.Globalization.CultureInfo.InvariantCulture),
            classDataIdentity,
            sceneKind ? apk.Sha256 : ""
        };
        parts.AddRange(locationIdentities);
        return Crypto.Identity([.. parts]);
    }

    // Matches the Worker.cs CRI branch (Mode null -> CriMedia.Export) where target.Internal/ResourceType are unused.
    internal static bool IsCriStoryResource(AdvStory.Resource resource, Location target, IReadOnlyList<Location> locations) =>
        resource.Kind is ("audio" or "video") && locations.Count == 1 && locations[0].Provider == Catalog.Cri &&
        (target.Provider == Catalog.Cri || target.ResourceType.StartsWith("CriWare.", StringComparison.Ordinal));

    internal static string StoryResourceL2Key(Config config, string classDataIdentity, Snapshot snapshot,
        AdvStory.Resource resource, Location target, IEnumerable<string> plainHashes, PlayerApk apk, bool cri = false)
    {
        var sceneKind = resource.Kind is not ("audio" or "video");
        var parts = new List<string>
        {
            "story-resource-l2/1",
            resource.Kind,
            cri ? "cri" : target.Internal,
            cri ? "cri" : target.ResourceType,
            config.ForSnapshot(snapshot).CriKey.ToString(System.Globalization.CultureInfo.InvariantCulture),
            classDataIdentity,
            sceneKind ? apk.Sha256 : ""
        };
        parts.AddRange(plainHashes.Order(StringComparer.Ordinal));
        return Crypto.Identity([.. parts]);
    }

    private async Task<PlayerStoryResourceExport> ExportPlayerStoryResource(ChartSource source,
        AdvStory.Resource resource, PlayerApk apk, CancellationToken token,
        StoryResourceCache? cache = null, CancellationToken? buildToken = null)
    {
        Require(resource.Present, $"Story resource closure is missing {resource.Kind}/{resource.Address}");
        if (resource.Kind is not ("audio" or "video") &&
            apk.Data.StoryRuntime.TryGetValue(resource.Address, out var embedded))
            return EmbeddedStoryResourceExport(resource, embedded);
        var target = source.Catalog.Target(resource.Address);
        var locations = PlayerStoryResourceLocations(source, resource);
        Require(locations.Sum(location => location.Options?.Size ?? long.MaxValue) <= Config.ExpandedBytes,
            $"Story resource dependency set budget {resource.Kind}/{resource.Address}");

        cache ??= new StoryResourceCache();
        var sharedToken = buildToken ?? token;
        var sceneKind = resource.Kind is not ("audio" or "video");
        var l1Key = StoryResourceL1Key(Config, classDataIdentity, source, resource, target, locations, apk);
        // L1 lookup happens before Budget.ReserveAsync. The shared factory runs on the build's outer token,
        // while each waiter awaits with its own token so canceling one waiter never aborts unrelated waiters.
        return await cache.GetL1Async(l1Key, async () =>
        {
            var videoBudget = resource.Kind == "video" ? Config.OutputBytes : 0L;
            using var reservation = await Budget.ReserveAsync(checked(locations.Sum(location => location.Options!.Size) +
                Config.InputBytes + Config.ExpandedBytes + videoBudget), sharedToken);
            var leases = new List<SharedWork<Download>.Lease>();
            var stage = Path.Combine(Config.DataDir, "tmp", "player-story-resource-" + Guid.NewGuid().ToString("N"));
            try
            {
                foreach (var location in locations)
                    leases.Add(await downloadWork.Join(source.Snapshot.Id + ":" + location.Id, ct => DownloadOne(source.Snapshot, location, ct), sharedToken));

                var l2Key = StoryResourceL2Key(Config, classDataIdentity, source.Snapshot, resource, target,
                    leases.Select(lease => lease.Value.PlainHash), apk, IsCriStoryResource(resource, target, locations));
                var exported = await cache.GetL2Async(l2Key, async () =>
                {
                    // Runs only on L2 miss under the owning L1 caller's budget reservation and stage directory.
                    // Never reserve Budget here, and never dispose leases/stage before the L2 task completes.
                    Directory.CreateDirectory(stage);
                    var output = Path.Combine(stage, "out");
                    Artifact[] files;
                    await workers.WaitAsync(sharedToken);
                    try
                    {
                        if (updaterSession != null) Interlocked.Increment(ref updaterSession.Extractions);
                        files = await Processes.Worker(new(Config.ForSnapshot(source.Snapshot), target,
                            leases.Select(lease => lease.Value.Input).ToArray(), output,
                            Mode: sceneKind ? "adv-scene" : null, ApkData: sceneKind ? apk.Directory : null), stage, sharedToken);
                        if (resource.Kind == "video")
                            files = await PrepareStoryVideoAsync(Config.ForSnapshot(source.Snapshot), output, files, sharedToken);
                    }
                    finally { workers.Release(); }
                    Require(files.Length > 0, $"Story resource produced no artifacts {resource.Kind}/{resource.Address}");
                    var artifacts = new List<PlayerStoryArtifact>(files.Length);
                    foreach (var file in files)
                    {
                        var name = AdvStory.RequirePath(file.Name);
                        var nestedPng = IsRuntimePngArtifact(name);
                        Require(file.Bytes > 0 && !string.IsNullOrWhiteSpace(file.Label) &&
                            IsStoryArtifact(resource.Kind, name, file.MediaType),
                            $"Invalid story resource artifact {resource.Kind}/{resource.Address}/{name}");
                        var path = Path.GetFullPath(Path.Combine(output, file.Name.Replace('/', Path.DirectorySeparatorChar)));
                        var outputRoot = Path.GetFullPath(output) + Path.DirectorySeparatorChar;
                        Require(path.StartsWith(outputRoot, StringComparison.OrdinalIgnoreCase) && File.Exists(path) &&
                            !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint),
                            $"Missing story resource artifact {resource.Kind}/{resource.Address}/{file.Name}");
                        var bytes = await File.ReadAllBytesAsync(path, sharedToken);
                        var digest = Convert.ToHexStringLower(SHA256.HashData(bytes));
                        Require(bytes.LongLength == file.Bytes && digest == file.Sha256,
                            $"Story resource artifact digest mismatch {resource.Kind}/{resource.Address}/{file.Name}");
                        if (nestedPng) Require(file.Name == $"assets/{digest}.png",
                            $"Story resource PNG is not content-addressed {resource.Kind}/{resource.Address}/{file.Name}");
                        artifacts.Add(new(file, bytes));
                    }
                    return new PlayerStoryResourceExport(resource, [.. artifacts]);
                }, sharedToken);
                return exported.Resource == resource ? exported : exported with { Resource = resource };
            }
            finally
            {
                try { RemoveTree(stage); }
                finally { foreach (var lease in leases) await lease.DisposeAsync(); }
            }
        }, token);
    }

    internal async Task<PlayerStoryResourceExport[]> ExportPlayerStoryResources(ChartSource source,
        AdvStory.Resource[] resources, PlayerApk apk, CancellationToken token,
        StoryResourceCache? cache = null, CancellationToken? buildToken = null,
        Func<AdvStory.Resource, CancellationToken, Task<PlayerStoryResourceExport>>? exportOverride = null)
    {
        foreach (var resource in resources)
            Require(resource.Present, $"Story resource closure is missing {resource.Kind}/{resource.Address}");
        var exportable = resources.Where(resource => resource.Kind != "live2d").ToArray();
        var exports = new PlayerStoryResourceExport[exportable.Length];
        await Parallel.ForEachAsync(Enumerable.Range(0, exportable.Length),
            new ParallelOptions { MaxDegreeOfParallelism = Math.Max(1, Math.Min(Config.Workers, 4)), CancellationToken = token },
            async (index, ct) =>
            {
                var resource = exportable[index];
                exports[index] = exportOverride != null
                    ? await exportOverride(resource, ct)
                    : await ExportPlayerStoryResource(source, resource, apk, ct, cache, buildToken);
            });
        return exports;
    }

    private async Task<PlayerStoryDocument> BuildPlayerStoryDocument(PlayerStoryPlan plan, StorySettings settings,
        StoryResourceCache? cache, CancellationToken buildToken, CancellationToken token)
    {
        var presentKeys = plan.PresentKeys.Union(settings.Apk.Data.StoryRuntime.Keys, StringComparer.Ordinal).ToArray();
        var context = new AdvStory.WorkerContext(plan.AdvId, plan.Asset, presentKeys, plan.Master, plan.Title,
            [.. plan.Source.Master["MasterAdvChat"].Select(node => node?.DeepClone().AsObject() ?? throw new InvalidDataException("Invalid MasterAdvChat row"))],
            settings.DefaultTransition, plan.ShardInternals);
        var bytes = await RunPlayerJsonWorker(plan.Source, plan.Target, plan.Locations, "adv", context, token);
        var parsed = UnityTree.Obj(PyJson.Parse(bytes));
        var episode = AddStoryAudioResources(ParsePlayerStory(parsed), plan.Source.Catalog.Keys.ContainsKey);
        if (episode.Commands.Any(c => !UnityTree.Truthy(c.Get("IgnoreData")) && c.Get("cmd") as string == "Timeline"))
            throw new InvalidDataException($"Story {episode.AdvId}: Timeline is unsupported by the pinned StorySession");
        ValidatePlayerStoryDocument(episode, requireResourceExports: false);
        var exports = await ExportPlayerStoryResources(plan.Source, episode.Resources, settings.Apk, token, cache, buildToken);
        ValidatePlayerStoryDocument(episode, exports);
        return new(plan, episode, exports);
    }

    internal static AdvStory.Episode ParsePlayerStory(PyObject document)
    {
        var id = UnityTree.Long(document["advId"]);
        var asset = UnityTree.Str(document["asset"]);
        PyObject Object(string key) => UnityTree.Obj(document[key]);
        PyObject[] Rows(string key) => UnityTree.List(document[key]).Select(UnityTree.Obj).ToArray();
        var resources = Rows("resources").Select(resource => new AdvStory.Resource(UnityTree.Str(resource["kind"]),
            UnityTree.Str(resource["address"]), resource["present"] is bool present ? present : throw new InvalidDataException("Invalid story resource presence"))).ToArray();
        return new(id, asset, Rows("commands"), Object("text"), Object("sounds"), Object("cuesheets"), Object("videos"), resources,
            Object("master"), document.Get("title") is PyObject title ? title : null);
    }

    internal static AdvStory.Episode AddStoryAudioResources(AdvStory.Episode episode, Func<string, bool> has)
    {
        // StorySession resolves sound rows through episode.sounds -> episode.cuesheets (never TargetName, which often
        // names a speaker), preloads every episode.sounds row, and plays MISSING_CUE silence for a cue name that is not
        // in cues.json. nnnotes and ournotes-player validate-data require every episode cue sheet's audio directory.
        var resources = episode.Resources.ToDictionary(ResourceKey, StringComparer.Ordinal);
        var sheetsById = new Dictionary<string, string>(StringComparer.Ordinal);
        var sheetIdsByName = new HashSet<string>(StringComparer.Ordinal);
        foreach (var (key, value) in episode.Cuesheets)
        {
            if (value is not PyObject sheet || StoryId(sheet.Get("_id")) != key)
                throw new InvalidDataException($"Story {episode.AdvId} has an invalid cue sheet row {key}");
            var name = StoryAudioSegment(sheet.Get("_cueSheetName") as string, "cue-sheet name");
            if (!sheetIdsByName.Add(name))
                throw new InvalidDataException($"Story {episode.AdvId} has duplicate cue-sheet name {name}");
            sheetsById[key] = name;
            var address = "Cri/Sound/" + name;
            var resource = new AdvStory.Resource("audio", address, has(address));
            resources.TryAdd(ResourceKey(resource), resource);
        }
        foreach (var (id, value) in episode.Sounds)
        {
            if (value is not PyObject sound || sound.Get("_soundCueSheetID") is not { } rawSheetId)
                throw new InvalidDataException($"Story {episode.AdvId} has an invalid sound row {id}");
            var sheetId = StoryId(rawSheetId);
            if (sheetId == "0" || !sheetsById.ContainsKey(sheetId))
                throw new InvalidDataException($"Story {episode.AdvId} sound {id} has no valid cue sheet {sheetId}");
            _ = StoryAudioSegment(sound.Get("_cueName") as string, "cue name");
        }
        return episode with { Resources = [.. resources.OrderBy(p => p.Key, StringComparer.Ordinal).Select(p => p.Value)] };
    }

    private static string ResourceKey(AdvStory.Resource resource) => resource.Kind + "\0" + resource.Address;

    /// <summary>Rejects missing shard rows, duplicate resources and unresolved resource closure.</summary>
    internal static void ValidatePlayerStoryDocument(PyObject document, IReadOnlyList<PlayerStoryResourceExport>? exports = null) =>
        ValidatePlayerStoryDocument(ParsePlayerStory(document), exports);

    internal static void ValidatePlayerStoryDocument(AdvStory.Episode episode,
        IReadOnlyList<PlayerStoryResourceExport>? exports = null, bool requireResourceExports = true)
    {
        var text = episode.Text; var sounds = episode.Sounds; var cuesheets = episode.Cuesheets; var videos = episode.Videos;
        foreach (var command in episode.Commands)
        {
            if (UnityTree.Truthy(command.Get("IgnoreData"))) continue;
            if (command.Get("AdvTextID") is { } textId && StoryId(textId) != "0")
                Require(text.ContainsKey(StoryId(textId)), $"Story {episode.AdvId} is missing referenced text shard row {StoryId(textId)}");
            if (command.Get("VoiceIDs") is IList voiceIds)
                foreach (var voiceId in voiceIds)
                    Require(sounds.ContainsKey(StoryId(voiceId)), $"Story {episode.AdvId} is missing referenced sound shard row {StoryId(voiceId)}");
            var commandName = command.Get("cmd") as string;
            var soundId = commandName switch { "Bgm" => command.Get("BgmID"), "Se" => command.Get("SeID"), _ => null };
            if (soundId != null && UnityTree.Long(soundId) > 0)
                Require(sounds.ContainsKey(StoryId(soundId)), $"Story {episode.AdvId} is missing referenced sound shard row {soundId}");
            if (AdvStory.IsClipMarker(command)) continue;
            if (commandName is "Movie" or "Clip")
            {
                var videoId = command.Get("VideoID");
                Require(videoId != null && StoryId(videoId) != "0", $"Story {episode.AdvId} has a video command without a video shard id");
                Require(videos.TryGetValue(StoryId(videoId), out var video) && video is PyObject row && row.Get("_assetName") is string { Length: > 0 },
                    $"Story {episode.AdvId} is missing referenced video shard row {StoryId(videoId)}");
            }
            if (commandName is "ChatTalk" or "ChatStamp")
                Require(command.Get("TargetChatID") is { } chatId && UnityTree.Long(chatId) > 0,
                    $"Story {episode.AdvId} has a chat command without a MasterAdvChat id");
        }
        foreach (var (_, value) in sounds)
        {
            if (value is not PyObject sound || sound.Get("_soundCueSheetID") is not { } cueId || StoryId(cueId) == "0") continue;
            Require(cuesheets.ContainsKey(StoryId(cueId)), $"Story {episode.AdvId} is missing referenced sound-cue shard row {StoryId(cueId)}");
        }
        var seen = new HashSet<string>(StringComparer.Ordinal);
        var exportMap = new Dictionary<string, PlayerStoryResourceExport>(StringComparer.Ordinal);
        foreach (var export in exports ?? [])
            Require(export.Resource.Present && exportMap.TryAdd(ResourceKey(export.Resource), export),
                $"Story {episode.AdvId} has a missing or duplicate resource export {export.Resource.Address}");
        foreach (var resource in episode.Resources)
        {
            _ = AdvStory.RequirePath(resource.Address);
            _ = ResourceKindSegment(resource.Kind);
            Require(resource.Present, $"Story {episode.AdvId} resource closure is missing {resource.Kind}/{resource.Address}");
            Require(seen.Add(ResourceKey(resource)), $"Story {episode.AdvId} has duplicate resource {resource.Kind}/{resource.Address}");
            if (resource.Kind == "live2d" || !requireResourceExports) continue;
            PlayerStoryResourceExport? exported = null;
            Require(exportMap.TryGetValue(ResourceKey(resource), out exported),
                $"Story {episode.AdvId} resource has no complete export {resource.Kind}/{resource.Address}");
            Require(exported != null && exported.Artifacts.Length > 0,
                $"Story {episode.AdvId} resource has no complete export {resource.Kind}/{resource.Address}");
            Require(exported!.Artifacts.All(item => item.Artifact.Bytes > 0 && item.Bytes.LongLength == item.Artifact.Bytes),
                $"Story {episode.AdvId} resource export is empty {resource.Kind}/{resource.Address}");
        }
        if (exports != null)
            foreach (var exported in exports)
            {
                Require(exported.Resource.Kind != "live2d" && seen.Contains(ResourceKey(exported.Resource)) && exported.Artifacts.Length > 0,
                    $"Story {episode.AdvId} has an orphan or empty resource export {exported.Resource.Kind}/{exported.Resource.Address}");
            }
    }

    private static string StoryId(object? value) => value switch
    {
        string text => text,
        byte or sbyte or short or ushort or int or uint or long or ulong => Convert.ToString(value, System.Globalization.CultureInfo.InvariantCulture)!,
        _ => throw new InvalidDataException("Invalid story shard id")
    };

    private static string ResourceKindSegment(string kind)
    {
        Require(kind.Length is > 0 and <= 64 && kind.All(c => char.IsAsciiLetterOrDigit(c) || c is '_' or '-'),
            "Unsafe story resource kind");
        return kind.ToLowerInvariant();
    }

    private static string ResourceDescriptorPath(AdvStory.Resource resource)
    {
        var kind = ResourceKindSegment(resource.Kind);
        var id = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(ResourceKey(resource))));
        return $"resources/{kind}/{id}.json";
    }

    private static PyObject StoryResourceDescriptor(AdvStory.SiteWriter writer, PlayerStoryResourceExport exported)
    {
        var resource = exported.Resource;
        var kind = ResourceKindSegment(resource.Kind);
        var id = Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(ResourceKey(resource))));
        var names = new HashSet<string>(StringComparer.Ordinal);
        var artifacts = new List<object?>(exported.Artifacts.Length);
        foreach (var item in exported.Artifacts)
        {
            var artifact = item.Artifact;
            var name = AdvStory.RequirePath(artifact.Name);
            Require(IsStoryArtifact(kind, name, artifact.MediaType) && names.Add(name) && item.Bytes.LongLength == artifact.Bytes && artifact.Bytes > 0 &&
                artifact.Sha256 == Convert.ToHexStringLower(SHA256.HashData(item.Bytes)),
                $"Invalid story resource artifact descriptor {resource.Kind}/{resource.Address}/{name}");
            // Resource descriptor artifacts are fetched directly by content address without an AssetStore manifest
            // descriptor, so their bytes on disk must remain raw (never pre-encoded .gz).
            var stored = writer.Put(name.StartsWith("assets/", StringComparison.Ordinal)
                ? name : $"resource-blobs/{kind}/{id}/{name}", item.Bytes, compress: false);
            Require((string?)stored["asset"] is { Length: > 0 } asset &&
                asset.StartsWith("assets/", StringComparison.Ordinal) && asset[7..].StartsWith(artifact.Sha256, StringComparison.Ordinal) &&
                (!name.StartsWith("assets/", StringComparison.Ordinal) || asset == name),
                $"Story resource artifact content address mismatch {resource.Kind}/{resource.Address}/{name}");
            artifacts.Add(new PyObject
            {
                ["name"] = name,
                ["label"] = artifact.Label,
                ["mime"] = artifact.MediaType,
                ["bytes"] = artifact.Bytes,
                ["sha256"] = artifact.Sha256,
                ["asset"] = stored["asset"],
                ["metadata"] = artifact.Metadata == null ? null : PyJson.Parse(JsonSerializer.SerializeToUtf8Bytes(artifact.Metadata))
            });
        }
        Require(artifacts.Count > 0, $"Story {resource.Kind}/{resource.Address} has no resource artifacts");
        return new PyObject
        {
            ["kind"] = resource.Kind,
            ["address"] = resource.Address,
            ["present"] = resource.Present,
            ["artifacts"] = artifacts
        };
    }

    internal delegate Task StoryModelBuild(Snapshot snapshot, Catalog catalog, string id, string key, string inputs,
        string apkData, JsonObject? names, CancellationToken token, string siteRoot);

    internal async Task<PlayerModel[]> BuildProductionJpStoryModels(IReadOnlyList<PlayerStoryDocument> documents,
        PlayerApk japan, CancellationToken token, StoryModelBuild? buildModel = null, string? siteRootOverride = null,
        string? cacheRootOverride = null)
    {
        var plans = documents.Where(document => document.Plan.Source.Region == "jp")
            .SelectMany(document => document.Episode.Resources.Where(resource => resource.Kind == "live2d")
                .Select(resource => (document.Plan.Source, Resource: resource)))
            .GroupBy(item => item.Resource.Address, StringComparer.Ordinal)
            .Select(group => group.First()).OrderBy(item => item.Resource.Address, StringComparer.Ordinal).ToArray();
        if (plans.Length == 0) return [];
        var siteRoot = siteRootOverride ?? Path.Combine(ChartSiteRoot, "jp");
        Directory.CreateDirectory(siteRoot);
        var output = new PlayerModel[plans.Length];
        var built = 0;
        StoryModelBuild runBuild = buildModel ?? ((snapshot, catalog, id, key, inputs, apkData, names, ct, root) =>
            BuildModel(snapshot, catalog, id, key, inputs, apkData, names, ct, root));
        var cacheRoot = cacheRootOverride ?? Path.Combine(Config.DataDir, "model-site-cache", "jp");
        await Parallel.ForEachAsync(Enumerable.Range(0, plans.Length),
            new ParallelOptions { MaxDegreeOfParallelism = Config.Workers, CancellationToken = token }, async (index, ct) =>
            {
                var plan = plans[index];
                var id = ModelSite.Id(plan.Resource.Address) ?? throw new InvalidDataException("Invalid JP story model key");
                try
                {
                    var inputs = ModelSite.Inputs(japan.Sha256, plan.Source.Catalog.Target(plan.Resource.Address),
                        ModelBundles(plan.Source.Catalog, plan.Resource.Address));
                    var itemNames = ModelSite.Names(plan.Source.Master, plan.Source.Snapshot.Locale).GetValueOrDefault(plan.Resource.Address);
                    await ModelSite.EnsureBuiltAsync(siteRoot, cacheRoot, id, inputs, force: false,
                        buildToken => runBuild(plan.Source.Snapshot, plan.Source.Catalog, id, plan.Resource.Address, inputs, japan.Directory,
                            itemNames, buildToken, siteRoot), ct);
                    ModelSite.RefreshNames(siteRoot, id, itemNames);
                    output[index] = new(plan.Source, id, plan.Resource.Address, japan, ["jp"]);
                    var done = Interlocked.Increment(ref built);
                    if (done % 20 == 0) Console.Error.WriteLine($"[player] jp-models {done}/{plans.Length}");
                }
                catch (Exception error) when (!ct.IsCancellationRequested) { throw PlayerFailure(plan.Source, $"model/{id}", error); }
            });
        _ = ChartSite.WriteIndex(siteRoot);
        return output;
    }

    private const long StorySiteAssetBudget = 8L << 30;

    internal static PlayerStorySiteResult WriteProductionStories(string root, IReadOnlyList<PlayerStoryDocument> documents,
        IReadOnlyList<PlayerModel> models, IReadOnlyList<PlayerModel>? japaneseStoryModels = null)
    {
        Require(documents.Count > 0, "No extracted production stories");
        var allIndexRows = 0;
        var storyModels = new HashSet<string>(StringComparer.Ordinal);
        foreach (var (region, regional) in new[]
        {
            ("intl", documents.Where(document => document.Plan.Source.Region != "jp").ToArray()),
            ("jp", documents.Where(document => document.Plan.Source.Region == "jp").ToArray())
        })
        {
            if (regional.Length == 0) continue;
            var siteRoot = region == "jp" ? Path.Combine(root, "jp") : root;
            Directory.CreateDirectory(siteRoot);
            if (region == "jp")
            {
                if (!File.Exists(Path.Combine(siteRoot, ModelSite.IndexFile))) CopyModelSiteProjection(root, siteRoot);
                File.WriteAllBytes(Path.Combine(siteRoot, "charts.json"), ChartSite.Minify(new JsonObject
                {
                    ["format"] = ChartSite.Format,
                    ["charts"] = new JsonArray()
                }));
            }
            // SiteWriter's default limit bounds one story store; a batch regional site accumulates many unique
            // episode audio/resource blobs under content-addressed assets/. Per-blob/read bounds stay at limit
            // while the regional cumulative budget scales for story batches (companions enforces its own caps).
            var writer = new AdvStory.SiteWriter(siteRoot, totalLimit: StorySiteAssetBudget);
            var regionModels = region == "jp"
                ? models.Where(model => model.Source.Region == "jp").Concat(japaneseStoryModels ?? [])
                : models.Where(model => model.Source.Region != "jp");
            var modelsByKey = regionModels.GroupBy(model => model.Key, StringComparer.Ordinal)
                .ToDictionary(group => group.Key, group => group.First(), StringComparer.Ordinal);
            var regionStoryModels = new HashSet<string>(StringComparer.Ordinal);
            var indexRows = new List<(string Path, PyObject Row)>();
            foreach (var group in regional.GroupBy(document => document.Plan.AdvId).OrderBy(group => group.Key))
            {
                var available = group.OrderBy(document => document.Plan.Source.Snapshot.Locale, StringComparer.Ordinal).ToArray();
                var primary = PrimaryStory(available);
                var advId = group.Key;
                foreach (var document in available) ValidatePlayerStoryDocument(document.Episode, document.ResourceExports ?? []);
                var runtime = primary.Runtime ?? throw new InvalidDataException(
                    $"Story {advId} has no C# runtime producer output for {primary.Plan.Source.Region}/{primary.Plan.Source.Snapshot.Locale}");
                var episode = LocalizedStoryEpisode(primary.Episode, available);
                var common = PutProductionStoryRuntimeArtifacts(writer, runtime, primary.Episode.Resources);
                var media = PutStoryMedia(primary, runtime, writer, common);
                common["episode.json"] = writer.PutJson($"story/{advId}-episode.json", episode.Document());
                common[$"story/{advId}.json"] = writer.PutJson($"story/{advId}.json", primary.Episode.Document());
                common["scene.json"] = writer.PutJson("scene.json", runtime.Scene);
                var uiCommon = common.ContainsKey("ui/ui.json");
                var uiFiles = new Dictionary<string, PyObject>(StringComparer.Ordinal);
                Require(runtime.UiByLocale.Count == 0 || runtime.UiByLocale.Keys.ToHashSet(StringComparer.Ordinal).SetEquals(ProductionStoryLanguages),
                    $"Story {advId} has an incomplete set of localized UI documents");
                foreach (var language in ProductionStoryLanguages)
                {
                    var localizedUi = runtime.UiByLocale.GetValueOrDefault(language) ?? runtime.Ui;
                    uiFiles.Add(language, writer.PutJson("ui/ui.json", localizedUi));
                }
                // The player merges one group into common, but its validator rejects shadowing, even of identical data.
                var sharedUi = uiFiles.Values.Select(PyJson.Dumps).Distinct(StringComparer.Ordinal).Count() == 1;
                if (sharedUi) common["ui/ui.json"] = uiFiles[primary.Plan.Source.Snapshot.Locale];
                var resourceDocuments = new Dictionary<string, byte[]>(StringComparer.Ordinal);
                foreach (var document in available)
                {
                    var sourceTag = document.Plan.Source.Region + "-" + document.Plan.Source.Snapshot.Locale;
                    common[$"sources/{sourceTag}.json"] = writer.PutJson($"story/{advId}-{sourceTag}.json", document.Episode.Document());
                    foreach (var exported in document.ResourceExports ?? [])
                    {
                        var descriptor = StoryResourceDescriptor(writer, exported);
                        var path = ResourceDescriptorPath(exported.Resource);
                        var canonical = AdvStory.CanonicalJson(descriptor);
                        if (resourceDocuments.TryGetValue(path, out var previous))
                            Require(previous.AsSpan().SequenceEqual(canonical), $"Conflicting story resource descriptor {path}");
                        else
                        {
                            resourceDocuments[path] = canonical;
                            common[path] = writer.PutJson(path, descriptor);
                        }
                    }
                }
                var languageGroups = new PyObject();
                foreach (var language in ProductionStoryLanguages)
                {
                    var localized = available.FirstOrDefault(document => document.Plan.Source.Snapshot.Locale == language) ?? primary;
                    if (!runtime.Fonts.TryGetValue(language, out var fonts) ||
                        !runtime.Languages.TryGetValue(language, out var languageDocument))
                        throw new InvalidDataException($"Story {advId} runtime language producer output is incomplete for {language}");
                    var own = new PyObject
                    {
                        ["text.json"] = writer.PutJson($"story/{advId}-{language}-text.json",
                            ProductionStoryLanguage(localized.Episode, language, localized.Plan.Source.Snapshot.Locale)),
                        ["ui/fonts.json"] = writer.PutJson($"story/{advId}-{language}-fonts.json", fonts),
                        ["ui/languages.json"] = writer.PutJson($"story/{advId}-{language}-languages.json", languageDocument)
                    };
                    if (!sharedUi) own["ui/ui.json"] = uiFiles[language];
                    languageGroups[language] = new PyObject { ["files"] = own };
                }

                long modelBytes = 0;
                var modelRefs = new PyObject();
                var runtimeModelRefs = new PyObject();
                foreach (var document in available)
                    foreach (var resource in document.Episode.Resources)
                    {
                        if (resource.Kind != "live2d") continue;
                        Require(modelsByKey.TryGetValue(resource.Address, out var model), $"Story {advId} references a missing Live2D model {resource.Address}");
                        var modelPath = Path.Combine(siteRoot, ModelSite.ModelsDir, model!.Id + ".json");
                        Require(File.Exists(modelPath), $"Story {advId} references an unbuilt Live2D model {model.Id}");
                        var modelManifest = JsonNode.Parse(File.ReadAllBytes(modelPath))?.AsObject() ?? throw new InvalidDataException("Invalid story model manifest");
                        Require((string?)modelManifest["id"] == model.Id && (string?)modelManifest["key"] == resource.Address && modelManifest["files"]?[Live2DModel.Index] != null,
                            $"Story {advId} references a mismatched Live2D model {resource.Address}");
                        if (!modelRefs.ContainsKey(model.Id))
                            modelBytes = checked(modelBytes + modelManifest["files"]!.AsObject().Sum(p => ChartSite.Integer(p.Value?["size"])));
                        modelRefs[model.Id] = $"models/{model.Id}.json";
                        if (runtimeModelRefs.TryGetValue(resource.Address, out var existingModel))
                            Require((string?)existingModel == model.Id, $"Story {advId} maps a model address inconsistently {resource.Address}");
                        else runtimeModelRefs[resource.Address] = model.Id;
                        regionStoryModels.Add(model.Id);
                        storyModels.Add(region + ":" + model.Id);
                    }
                var audioProjection = BuildStoryAudioProjection(primary.Episode, primary.ResourceExports ?? [], writer);
                foreach (var (logicalPath, descriptor) in audioProjection.Files)
                {
                    if (common.TryGetValue(logicalPath, out var existing))
                        Require(AdvStory.CanonicalJson(existing).AsSpan().SequenceEqual(AdvStory.CanonicalJson(descriptor)),
                            $"Story {advId} has a conflicting logical audio file {logicalPath}");
                    else common[logicalPath] = descriptor;
                }
                var runtimeIndex = AdvStory.BuildStoryIndex(episode, runtimeModelRefs, audioProjection.Audio, media);
                common["story.json"] = writer.PutJson($"story/{advId}-index.json", runtimeIndex);
                Require(new[] { "story.json", "episode.json", "scene.json" }.All(common.ContainsKey),
                    $"Story {advId} common runtime file map is incomplete");
                foreach (var language in ProductionStoryLanguages)
                {
                    var groupFiles = UnityTree.Obj(languageGroups[language])["files"] as PyObject
                        ?? throw new InvalidDataException($"Story {advId} language files missing for {language}");
                    Require(new[] { "ui/fonts.json", "ui/languages.json" }.All(groupFiles.ContainsKey) &&
                        common.ContainsKey("ui/ui.json") != groupFiles.ContainsKey("ui/ui.json"),
                        $"Story {advId} runtime language file map is incomplete for {language}");
                    var localizedUi = runtime.UiByLocale.GetValueOrDefault(language) ?? runtime.Ui;
                    Require(runtime.Languages[language].Get("language") as string == language, $"Story {advId} locale mismatch {language}");
                    StoryRuntime.ValidateStoryRuntime(runtimeIndex, runtime.Scene, localizedUi, runtime.Fonts[language], runtime.Languages[language]);
                }
                var settings = UnityTree.Obj(UnityTree.Obj(runtime.Scene["settings"])["playerSettings"]);
                var facts = AdvStory.StoryFacts(episode, primary.Plan.Source.Snapshot.Locale, ProductionStoryLanguages,
                    StoryGroupFacts(available), PlayerSettingCommands(settings));
                var manifestPath = $"stories/{advId}.json";
                var regions = available.Select(d => d.Plan.Source.Region).Distinct(StringComparer.Ordinal).ToArray();
                var audio = audioProjection.Audio.Count > 0;
                var manifest = writer.WriteManifest(advId, facts, common, languageGroups, modelRefs,
                    new AdvStory.ManifestOptions(primary.Plan.Source.Snapshot.Locale, Audio: audio,
                        AudioFormat: audio ? "aac" : null, Regions: regions), motionSync: AdvStory.NeedsMotionSync(episode));
                static long Size(PyObject map) => map.Sum(pair => UnityTree.Long(UnityTree.Obj(pair.Value)["size"]));
                var languageSizes = new PyObject();
                foreach (var language in ProductionStoryLanguages)
                    languageSizes[language] = Size(UnityTree.Obj(UnityTree.Obj(languageGroups[language])["files"]));
                var row = new PyObject
                {
                    ["id"] = advId.ToString(System.Globalization.CultureInfo.InvariantCulture),
                    ["manifest"] = manifestPath,
                    ["size"] = new PyObject { ["common"] = Size(common), ["models"] = modelBytes, ["languages"] = languageSizes },
                };
                foreach (var key in new[] { "audio", "audioFormat", "fonts", "regions" }) row[key] = manifest[key];
                foreach (var (key, value) in facts) row[key] = value;
                indexRows.Add((manifestPath, row));
            }
            Require(indexRows.Count > 0, $"No production {region} story manifests");
            indexRows.Sort((left, right) => StringComparer.Ordinal.Compare(left.Path, right.Path));
            var index = new PyObject
            {
                ["format"] = "ournotes.stories/1",
                ["stories"] = indexRows.Select(pair => (object?)pair.Row).ToArray()
            };
            File.WriteAllBytes(Path.Combine(siteRoot, "stories.json"), AdvStory.CanonicalJson(index));
            VerifyProductionStorySite(siteRoot, writer, indexRows, regionStoryModels);
            Console.Error.WriteLine($"[player] story-site region={region} stories={indexRows.Count} asset_bytes={writer.TotalBytes}");
            allIndexRows += indexRows.Count;
        }
        Require(allIndexRows > 0, "No production story manifests");
        return new(allIndexRows, storyModels.Count);
    }

    private static void CopyModelSiteProjection(string source, string destination)
    {
        var sourceIndexPath = Path.Combine(source, ModelSite.IndexFile);
        if (!File.Exists(sourceIndexPath))
        {
            var empty = new JsonObject { ["format"] = ModelSite.Format, ["models"] = new JsonArray() };
            Directory.CreateDirectory(destination);
            File.WriteAllBytes(Path.Combine(destination, ModelSite.IndexFile), ChartSite.Minify(empty));
            return;
        }
        var sourceIndex = JsonNode.Parse(File.ReadAllBytes(sourceIndexPath))?.AsObject()
            ?? throw new InvalidDataException("Invalid C# model site index");
        Require((int?)sourceIndex["format"] == ModelSite.Format && sourceIndex["models"] is JsonArray,
            "Unsupported C# model site index");
        Directory.CreateDirectory(Path.Combine(destination, ModelSite.ModelsDir));
        var copied = new JsonArray();
        foreach (var rowNode in sourceIndex["models"]!.AsArray())
        {
            var row = rowNode?.AsObject() ?? throw new InvalidDataException("Invalid C# model index row");
            var id = (string?)row["id"] ?? throw new InvalidDataException("Model index row has no id");
            Require(id.Length > 0 && id.All(IsProjectedModelIdChar), "Invalid projected model id");
            var relative = (string?)row["manifest"] ?? "";
            Require(relative == $"models/{id}.json", "Invalid projected model manifest path");
            var sourceManifestPath = Path.Combine(source, relative.Replace('/', Path.DirectorySeparatorChar));
            var manifest = JsonNode.Parse(File.ReadAllBytes(sourceManifestPath))?.AsObject()
                ?? throw new InvalidDataException("Invalid projected model manifest");
            Require((string?)manifest["id"] == id && manifest["files"] is JsonObject,
                "Projected model manifest identity differs");
            var targetManifestPath = Path.Combine(destination, relative.Replace('/', Path.DirectorySeparatorChar));
            Directory.CreateDirectory(Path.GetDirectoryName(targetManifestPath)!);
            File.Copy(sourceManifestPath, targetManifestPath, true);
            foreach (var fileEntry in manifest["files"]!.AsObject().Select(pair => pair.Value?.AsObject()
                ?? throw new InvalidDataException("Invalid projected model file entry")))
            {
                if (fileEntry["asset"] is JsonValue assetNode && assetNode.TryGetValue<string>(out var asset))
                    CopyModelAsset(source, destination, asset);
                else if (fileEntry["parts"] is JsonArray parts)
                    foreach (var partNode in parts)
                    {
                        var part = partNode?.AsArray() ?? throw new InvalidDataException("Invalid projected model JSON part");
                        Require(part.Count is 3 or 4 && part[1] is JsonValue value && value.TryGetValue<string>(out _),
                            "Invalid projected model part identity");
                        CopyModelAsset(source, destination, part[1]!.GetValue<string>());
                    }
                else throw new InvalidDataException("Projected model file descriptor has no asset closure");
            }
            copied.Add(row.DeepClone());
        }
        var targetIndex = new JsonObject { ["format"] = ModelSite.Format, ["models"] = copied };
        File.WriteAllBytes(Path.Combine(destination, ModelSite.IndexFile), ChartSite.Minify(targetIndex));
    }

    private static bool IsProjectedModelIdChar(char value) => char.IsAsciiLetterLower(value) || char.IsAsciiDigit(value) || value == '_';

    private static void CopyModelAsset(string source, string destination, string asset)
    {
        Require(asset.StartsWith("assets/", StringComparison.Ordinal) && !asset.Contains('\\') &&
            !asset.Split('/').Any(part => part is "" or "." or ".."), "Unsafe projected model asset path");
        var sourcePath = Path.Combine(source, asset.Replace('/', Path.DirectorySeparatorChar));
        Require(File.Exists(sourcePath) && !File.GetAttributes(sourcePath).HasFlag(FileAttributes.ReparsePoint),
            "Projected model asset is missing or unsafe");
        var targetPath = Path.Combine(destination, asset.Replace('/', Path.DirectorySeparatorChar));
        Directory.CreateDirectory(Path.GetDirectoryName(targetPath)!);
        if (File.Exists(targetPath))
        {
            var sourceHash = Crypto.Sha256(File.ReadAllBytes(sourcePath));
            Require(Crypto.Sha256(File.ReadAllBytes(targetPath)) == sourceHash, "Projected model asset collision");
        }
        else File.Copy(sourcePath, targetPath);
    }

    // StorySession localizes from episode.json itself, not the sidecar text.json.
    private static AdvStory.Episode LocalizedStoryEpisode(AdvStory.Episode primary, PlayerStoryDocument[] available)
    {
        var text = new PyObject();
        var title = primary.Title == null ? null : new PyObject();
        foreach (var id in primary.Text.Keys) text[id] = new PyObject();
        foreach (var locale in ProductionStoryLanguages)
        {
            var localized = available.FirstOrDefault(d => d.Plan.Source.Snapshot.Locale == locale)?.Episode ?? primary;
            Require(localized.Asset == primary.Asset, $"Story {primary.AdvId} has incompatible {locale} episode assets");
            var field = LanguageField(locale);
            foreach (var (id, target) in text)
            {
                if (localized.Text.Get(id) is not PyObject row || row.Get(field) is not string value)
                    throw new InvalidDataException($"Story {primary.AdvId} is missing {locale} text {id}");
                UnityTree.Obj(target)[field] = value;
            }
            if (title != null) title[field] = localized.Title?.Get(field) ?? localized.Title?.Get("_" + field);
        }
        var master = UnityTree.Obj(PyJson.Parse(AdvStory.CanonicalJson(primary.Master)));
        if (!master.ContainsKey("_titleTextId") && master.Get("_titleTextID") is string titleId) master["_titleTextId"] = titleId;
        var commands = primary.Commands.Select(c =>
        {
            var row = new PyObject();
            foreach (var (key, value) in c) row[key] = value;
            if (c.Get("AdvTextID") is { } id)
            {
                row["AdvTextID"] = StoryId(id);
                if (c.ContainsKey("lines")) row["lines"] = text.Get(StoryId(id));
            }
            if (c.Get("TargetTextIDs") is IList ids) row["TargetTextIDs"] = ids.Cast<object?>().Select(StoryId).ToArray();
            return row;
        }).ToArray();
        return primary with { Text = text, Title = title, Master = master, Commands = commands };
    }
    private static PyObject ProductionStoryLanguage(AdvStory.Episode episode, string language, string sourceLocale)
    {
        var (lineField, titleField) = language switch
        {
            "ja" => ("japanese", "_japanese"),
            "en" => ("english", "_english"),
            "zh-Hant" => ("traditionalChinese", "_traditionalChinese"),
            "zh-Hans" => ("simplifiedChinese", "_simplifiedChinese"),
            "ko" => ("korean", "_korean"),
            _ => throw new InvalidDataException("Unknown production story language")
        };
        var lines = new PyObject();
        foreach (var (id, value) in episode.Text)
        {
            Require(value is PyObject, $"Story {episode.AdvId} has an invalid text row {id}");
            var text = ((PyObject)value!).Get(lineField);
            Require(text is string, $"Story {episode.AdvId} has no {language} text field for row {id}");
            lines[id] = text;
        }
        return new PyObject
        {
            ["advId"] = episode.AdvId,
            ["language"] = language,
            ["sourceLocale"] = sourceLocale,
            ["title"] = episode.Title?.Get(lineField) ?? episode.Title?.Get(titleField),
            ["text"] = lines
        };
    }

    private static PyObject[] StoryGroupFacts(IEnumerable<PlayerStoryDocument> documents)
    {
        var output = new List<PyObject>();
        var seen = new HashSet<(string, long)>();
        foreach (var document in documents)
        {
            var tables = document.Plan.Source.Master;
            foreach (var (table, kind) in new[] { ("MasterStoryEpisode", "chapter"), ("MasterStoryFriendshipEpisode", "friendship"),
                ("MasterStoryHomeSpotTapTalkEpisode", "spotTalk"), ("MasterStoryLiveResultEpisode", "liveResult"), ("MasterHomeSpot", "spot") })
                foreach (var row in tables[table].OfType<JsonObject>().OrderBy(r => ChartSite.Integer(r["_id"])))
                {
                    if (!JsonIdEquals(row["_advId"] ?? row["_advID"], document.Plan.AdvId)) continue;
                    var id = ChartSite.Integer(row["_id"]);
                    if (!seen.Add((kind, id))) continue;
                    var characters = new List<object?>();
                    void Character(JsonNode? value)
                    {
                        if (value == null || ChartSite.Integer(value) == 0) return;
                        var cid = ChartSite.Integer(value);
                        var source = tables["MasterCharacter"].OfType<JsonObject>().SingleOrDefault(r => JsonIdEquals(r["_id"], cid));
                        var text = source?["_nameTextID"] ?? source?["_nameTextId"];
                        var names = new PyObject();
                        if (text != null)
                        {
                            var nameRow = tables["MasterText"].OfType<JsonObject>().SingleOrDefault(r => JsonNode.DeepEquals(r["_id"], text));
                            foreach (var locale in ProductionStoryLanguages)
                                if (nameRow?["_" + LanguageField(locale)] is JsonValue v && v.TryGetValue<string>(out var name) && name.Length > 0)
                                    names[locale] = name;
                        }
                        characters.Add(new PyObject { ["id"] = cid, ["names"] = names });
                    }
                    if (row["_characterIds"] is JsonArray ids) foreach (var cid in ids) Character(cid);
                    else if (row["_characterFriendshipId"] is { } friendshipId)
                    {
                        var pair = tables["MasterCharacterFriendship"].OfType<JsonObject>().SingleOrDefault(r => JsonNode.DeepEquals(r["_id"], friendshipId));
                        Character(pair?["_masterCharacterIdA"]); Character(pair?["_masterCharacterIdB"]);
                    }
                    else Character(row["_characterId"]);
                    var entry = new PyObject { ["kind"] = kind, ["id"] = id, ["characters"] = characters };
                    if (row["_episodeNumber"] is { } number) entry["episodeNumber"] = ChartSite.Integer(number);
                    output.Add(entry);
                }
        }
        return [.. output];
    }

    private static bool JsonIdEquals(JsonNode? node, long id) => node is JsonValue value &&
        ((value.TryGetValue<long>(out var number) && number == id) || (value.TryGetValue<int>(out var small) && small == id));

    private static void VerifyProductionStorySite(string root, AdvStory.SiteWriter writer,
        IReadOnlyList<(string Path, PyObject Row)> expected, HashSet<string> storyModels)
    {
        var indexPath = Path.Combine(root, "stories.json");
        var index = JsonNode.Parse(File.ReadAllBytes(indexPath))?.AsObject() ?? throw new InvalidDataException("Invalid stories.json");
        Require((string?)index["format"] == "ournotes.stories/1", "Invalid production stories index");
        var rows = index["stories"] as JsonArray ?? throw new InvalidDataException("Missing production story rows");
        Require(rows.Count == expected.Count, "Invalid production stories index");
        var expectedPaths = expected.Select(item => item.Path).ToHashSet(StringComparer.Ordinal);
        var actualPaths = Directory.Exists(Path.Combine(root, "stories"))
            ? Directory.GetFiles(Path.Combine(root, "stories"), "*.json", SearchOption.AllDirectories)
                .Select(path => Path.GetRelativePath(root, path).Replace(Path.DirectorySeparatorChar, '/')).ToHashSet(StringComparer.Ordinal)
            : new HashSet<string>(StringComparer.Ordinal);
        Require(actualPaths.SetEquals(expectedPaths), "Production story manifests are missing or unindexed");
        var indexedPaths = new HashSet<string>(StringComparer.Ordinal);
        foreach (var row in rows)
        {
            var entry = row?.AsObject() ?? throw new InvalidDataException("Invalid stories.json row");
            var path = entry["manifest"]?.GetValue<string>() ?? "";
            var id = entry["advId"]?.GetValue<long>() ?? throw new InvalidDataException("Story index row has no advId");
            Require(expectedPaths.Contains(path) && indexedPaths.Add(path) && (string?)entry["id"] == id.ToString(System.Globalization.CultureInfo.InvariantCulture),
                "Story index row has an invalid manifest reference");
        }
        Require(indexedPaths.SetEquals(expectedPaths), "Story index does not cover every manifest");
        var actualModels = new HashSet<string>(StringComparer.Ordinal);
        foreach (var path in expectedPaths)
        {
            var manifest = JsonNode.Parse(File.ReadAllBytes(Path.Combine(root, path.Replace('/', Path.DirectorySeparatorChar))))?.AsObject()
                ?? throw new InvalidDataException("Invalid production story manifest");
            var expectedId = Path.GetFileNameWithoutExtension(path);
            var expectedRoot = path.Split('/').Length == 3 ? "../../" : "../";
            Require((string?)manifest["format"] == AdvStory.ManifestFormat && manifest["files"] is JsonObject
                && ChartSite.Integer(manifest["advId"]).ToString(System.Globalization.CultureInfo.InvariantCulture) == expectedId
                && (string?)manifest["root"] == expectedRoot,
                $"Invalid production story manifest {path}");
            var commonFiles = manifest["files"]!.AsObject();
            Require(new[] { "story.json", "episode.json", "scene.json" }.All(commonFiles.ContainsKey),
                $"Story common runtime files are incomplete {path}");
            VerifyStoryFileMap(writer, commonFiles);
            VerifyStoryResourceDescriptors(writer, commonFiles, expectedId);
            var languageNodes = manifest["languages"]?.AsObject() ?? throw new InvalidDataException($"Missing story language groups {path}");
            Require(ProductionStoryLanguages.All(languageNodes.ContainsKey), $"Story language group incomplete {path}");
            foreach (var language in ProductionStoryLanguages)
            {
                var group = languageNodes[language]?.AsObject() ?? throw new InvalidDataException("Invalid story language group");
                var languageFiles = group["files"]?.AsObject() ?? throw new InvalidDataException("Missing story language files");
                Require(new[] { "ui/fonts.json", "ui/languages.json" }.All(languageFiles.ContainsKey) &&
                    commonFiles.ContainsKey("ui/ui.json") != languageFiles.ContainsKey("ui/ui.json") &&
                    !languageFiles.Any(file => commonFiles.ContainsKey(file.Key)),
                    $"Story runtime language files are incomplete {path}/{language}");
                VerifyStoryFileMap(writer, languageFiles);
            }
            foreach (var (modelId, modelPath) in manifest["models"]?.AsObject() ?? new JsonObject())
            {
                var relative = modelPath?.GetValue<string>() ?? "";
                Require(relative == $"models/{modelId}.json" && File.Exists(Path.Combine(root, relative.Replace('/', Path.DirectorySeparatorChar))),
                    $"Story model reference is missing {modelId}");
                actualModels.Add(modelId);
            }
        }
        Require(actualModels.SetEquals(storyModels), "Production story model count mismatch");
        if (storyModels.Count > 0)
        {
            var modelIndex = JsonNode.Parse(File.ReadAllBytes(Path.Combine(root, ModelSite.IndexFile)))?.AsObject()
                ?? throw new InvalidDataException("Missing production model index for story references");
            var indexedModels = modelIndex["models"]?.AsArray().Select(row => (string?)row?["id"]).Where(id => id != null).ToHashSet(StringComparer.Ordinal)
                ?? throw new InvalidDataException("Invalid production model index");
            Require(storyModels.All(indexedModels.Contains), "Story references a model absent from ModelSite index");
        }
    }

    private static void VerifyStoryResourceDescriptors(AdvStory.SiteWriter writer, JsonObject files, string advId)
    {
        var sourcePaths = files.Where(pair => pair.Key == $"story/{advId}.json" || pair.Key.StartsWith("sources/", StringComparison.Ordinal))
            .Select(pair => pair.Key).ToArray();
        var expectedDescriptors = new HashSet<string>(StringComparer.Ordinal);
        foreach (var sourcePath in sourcePaths)
        {
            var storyEntry = UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(files[sourcePath]!.ToJsonString())));
            var story = UnityTree.Obj(PyJson.Parse(writer.Read(storyEntry)));
            var episode = ParsePlayerStory(story);
            foreach (var resource in episode.Resources.Where(resource => resource.Kind != "live2d"))
            {
                var descriptorPath = ResourceDescriptorPath(resource);
                expectedDescriptors.Add(descriptorPath);
                Require(files[descriptorPath] != null, $"Missing story resource descriptor {descriptorPath}");
                var descriptorEntry = UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(files[descriptorPath]!.ToJsonString())));
                var descriptor = UnityTree.Obj(PyJson.Parse(writer.Read(descriptorEntry)));
                Require((string?)descriptor.Get("kind") == resource.Kind && (string?)descriptor.Get("address") == resource.Address &&
                    descriptor.Get("present") is true && descriptor.Get("artifacts") is IList { Count: > 0 },
                    $"Invalid story resource descriptor {descriptorPath}");
                var artifactNames = new HashSet<string>(StringComparer.Ordinal);
                foreach (var item in (IList)descriptor["artifacts"]!)
                {
                    var artifact = UnityTree.Obj(item);
                    var name = AdvStory.RequirePath(UnityTree.Str(artifact["name"]));
                    var label = UnityTree.Str(artifact["label"]);
                    var mime = UnityTree.Str(artifact["mime"]);
                    var bytes = UnityTree.Long(artifact["bytes"]);
                    var sha256 = UnityTree.Str(artifact["sha256"]);
                    var asset = UnityTree.Str(artifact["asset"]);
                    var rootPng = IsRuntimePngArtifact(name);
                    Require(IsStoryArtifact(resource.Kind, name, mime) && artifactNames.Add(name) && label.Length > 0 &&
                        bytes > 0 && sha256.Length == 64 && sha256.All(char.IsAsciiHexDigitLower) &&
                        asset == $"assets/{sha256}{Path.GetExtension(name)}" && (!rootPng || asset == name),
                        $"Invalid story resource artifact descriptor {descriptorPath}");
                    var content = writer.Read(new PyObject { ["asset"] = asset, ["size"] = bytes });
                    Require(Convert.ToHexStringLower(SHA256.HashData(content)) == sha256,
                        $"Story resource artifact hash mismatch {descriptorPath}");
                }
            }
        }
        var actualDescriptors = files.Select(pair => pair.Key).Where(key => key.StartsWith("resources/", StringComparison.Ordinal))
            .ToHashSet(StringComparer.Ordinal);
        Require(actualDescriptors.SetEquals(expectedDescriptors), "Production story resource descriptors are missing or unreferenced");
    }

    private static void VerifyStoryFileMap(AdvStory.SiteWriter writer, JsonObject files)
    {
        foreach (var (_, entry) in files)
        {
            var parsed = UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(entry?.ToJsonString() ?? "null")));
            _ = writer.Read(parsed);
        }
    }

    internal static void VerifyNoRawPlayerApk(string root, params string[] apkDigests)
    {
        var hashes = apkDigests.ToHashSet(StringComparer.OrdinalIgnoreCase);
        foreach (var path in Directory.EnumerateFiles(root, "*", SearchOption.AllDirectories))
        {
            Require(!new[] { ".apk", ".apks", ".xapk" }.Contains(Path.GetExtension(path), StringComparer.OrdinalIgnoreCase),
                "Production player output contains a raw APK");
            using var stream = File.OpenRead(path);
            Require(!hashes.Contains(Convert.ToHexStringLower(SHA256.HashData(stream))), "Production player output contains raw APK bytes");
        }
    }
}

/// <summary>
/// Build-scoped two-level cache for exported story resources. L1 deduplicates by download source + catalog bundle
/// identity before download/budget/worker; L2 deduplicates by verified decrypted bundle hashes after download.
/// Failed or canceled entries are evicted by exact key/lazy pair so transient failures are never cached.
/// Total = misses + l1_hits (L1 lookups; misses equal CDN download passes). l2_hits is the subset of misses
/// that skipped worker conversion after download, so worker conversions = misses - l2_hits.
/// </summary>
internal sealed class StoryResourceCache
{
    private readonly ConcurrentDictionary<string, Lazy<Task<AssetService.PlayerStoryResourceExport>>> l1 = new(StringComparer.Ordinal);
    private readonly ConcurrentDictionary<string, Lazy<Task<AssetService.PlayerStoryResourceExport>>> l2 = new(StringComparer.Ordinal);
    private long l1Hits, l2Hits, misses;

    internal long L1Hits => Interlocked.Read(ref l1Hits);
    internal long L2Hits => Interlocked.Read(ref l2Hits);
    internal long Misses => Interlocked.Read(ref misses);
    internal long Total => L1Hits + Misses;

    internal Task<AssetService.PlayerStoryResourceExport> GetL1Async(string key,
        Func<Task<AssetService.PlayerStoryResourceExport>> factory, CancellationToken waitToken = default)
    {
        var (lazy, creator) = GetOrAddLazy(l1, key, factory);
        if (creator) Interlocked.Increment(ref misses);
        else Interlocked.Increment(ref l1Hits);
        return AwaitSharedAsync(l1, key, lazy, waitToken);
    }

    internal Task<AssetService.PlayerStoryResourceExport> GetL2Async(string key,
        Func<Task<AssetService.PlayerStoryResourceExport>> factory, CancellationToken waitToken = default)
    {
        var (lazy, creator) = GetOrAddLazy(l2, key, factory);
        if (!creator) Interlocked.Increment(ref l2Hits);
        return AwaitSharedAsync(l2, key, lazy, waitToken);
    }

    private static (Lazy<Task<T>> Lazy, bool Creator) GetOrAddLazy<T>(ConcurrentDictionary<string, Lazy<Task<T>>> dictionary,
        string key, Func<Task<T>> factory)
    {
        Lazy<Task<T>>? self = null;
        self = new Lazy<Task<T>>(() =>
        {
            var task = factory();
            _ = task.ContinueWith(completed =>
            {
                _ = completed.Exception;
                ((ICollection<KeyValuePair<string, Lazy<Task<T>>>>)dictionary).Remove(new(key, self!));
            }, CancellationToken.None, TaskContinuationOptions.ExecuteSynchronously | TaskContinuationOptions.NotOnRanToCompletion, TaskScheduler.Default);
            return task;
        }, LazyThreadSafetyMode.ExecutionAndPublication);
        var winner = dictionary.GetOrAdd(key, self);
        return (winner, ReferenceEquals(winner, self));
    }

    private static async Task<T> AwaitSharedAsync<T>(ConcurrentDictionary<string, Lazy<Task<T>>> dictionary, string key,
        Lazy<Task<T>> lazy, CancellationToken waitToken)
    {
        Task<T> task;
        try
        {
            task = lazy.Value;
        }
        catch
        {
            ((ICollection<KeyValuePair<string, Lazy<Task<T>>>>)dictionary).Remove(new(key, lazy));
            throw;
        }
        try
        {
            return await task.WaitAsync(waitToken).ConfigureAwait(false);
        }
        catch
        {
            if (task.IsFaulted || task.IsCanceled)
                ((ICollection<KeyValuePair<string, Lazy<Task<T>>>>)dictionary).Remove(new(key, lazy));
            throw;
        }
    }
}
