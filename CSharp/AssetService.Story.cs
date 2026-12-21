using System.Collections;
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

    /// <summary>Plans every MasterAdv episode against its own pinned region/locale catalog.</summary>
    internal static PlayerStoryPlan[] ProductionStories(IReadOnlyList<ChartSource> sources)
    {
        var plans = new List<PlayerStoryPlan>();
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
                Require(seenKeys.Add(key) && source.Catalog.Keys.ContainsKey(key),
                    $"Missing story episode shard {source.Region}/{source.Snapshot.Locale}/{id}/{key}");
                var target = source.Catalog.Target(key);
                var locations = new Dictionary<uint, Location>();
                AddStoryBundles(source.Catalog, key, locations);
                var internals = new Dictionary<string, string>(StringComparer.Ordinal);
                foreach (var (role, suffix) in StoryShards)
                {
                    var sibling = key + suffix;
                    if (!source.Catalog.Keys.ContainsKey(sibling)) continue;
                    var shard = source.Catalog.Target(sibling);
                    Require(shard.ResourceType == "UnityEngine.TextAsset", $"Invalid ADV {role} shard type {source.Region}/{source.Snapshot.Locale}/{id}");
                    Require(!string.IsNullOrWhiteSpace(shard.Internal) && internals.TryAdd(role, shard.Internal),
                        $"Invalid ADV {role} shard internal id {source.Region}/{source.Snapshot.Locale}/{id}");
                    AddStoryBundles(source.Catalog, sibling, locations);
                }
                Require(locations.Count > 0, $"No downloadable story episode bundles {source.Region}/{source.Snapshot.Locale}/{id}");
                plans.Add(new(source, id, asset, key, target, master, StoryTitle(source.Master, master),
                    [.. source.Catalog.Keys.Keys], internals, [.. locations.Values.OrderBy(l => l.Id)]));
            }
        }
        return [.. plans.OrderBy(p => p.Source.Region, StringComparer.Ordinal).ThenBy(p => p.Source.Snapshot.Locale, StringComparer.Ordinal).ThenBy(p => p.AdvId)];
    }

    private static void AddStoryBundles(Catalog catalog, string key, Dictionary<uint, Location> locations)
    {
        var closure = catalog.Closure(key);
        static bool Downloadable(Location location) => Catalog.IsRemote(location.Internal) || Catalog.IsAddressablesRuntime(location.Internal);
        var local = closure.Where(location => !Downloadable(location)).ToArray();
        Require(local.All(location => location.Internal.EndsWith("/shared_monoscripts.bundle", StringComparison.Ordinal)),
            $"Unsupported local story dependency for {key}");
        foreach (var location in closure.Where(Downloadable)) locations.TryAdd(location.Id, location);
    }

    private static JsonObject? StoryTitle(Dictionary<string, JsonArray> master, JsonObject row)
    {
        var id = row.FirstOrDefault(pair => pair.Key.Equals("_titleTextID", StringComparison.OrdinalIgnoreCase)).Value;
        if (id == null) return null;
        return master["MasterText"].Select(item => item?.AsObject()).FirstOrDefault(text => text != null && JsonNode.DeepEquals(text["_id"], id))?.DeepClone().AsObject();
    }

    private async Task<string?> ProductionDefaultTransition(ChartSource source, CancellationToken token)
    {
        if (!source.Catalog.Keys.ContainsKey(AdvStory.PlayerSettingsKey)) return null;
        var target = source.Catalog.Target(AdvStory.PlayerSettingsKey);
        Require(target.ResourceType == "UnityEngine.TextAsset", $"Invalid AdvPlayerSettings type {source.Region}/{source.Snapshot.Locale}");
        var locations = new Dictionary<uint, Location>();
        AddStoryBundles(source.Catalog, AdvStory.PlayerSettingsKey, locations);
        var bytes = await RunPlayerJsonWorker(source, target, [.. locations.Values.OrderBy(l => l.Id)], null, null, token);
        var document = JsonNode.Parse(bytes) ?? throw new InvalidDataException("Invalid AdvPlayerSettings document");
        var preferred = new List<string>(); var candidates = new List<string>();
        CollectTransitionNames(document, false, preferred, candidates);
        var found = preferred.Count > 0 ? preferred.Distinct(StringComparer.Ordinal).ToArray() : candidates.Distinct(StringComparer.Ordinal).ToArray();
        Require(found.Length == 1, $"Missing or ambiguous AdvPlayerSettings default transition {source.Region}/{source.Snapshot.Locale}");
        return AdvStory.RequirePath(found[0]);
    }

    private static void CollectTransitionNames(JsonNode? node, bool inDefault, List<string> preferred, List<string> candidates)
    {
        if (node is JsonObject obj)
        {
            foreach (var (name, value) in obj)
            {
                var isDefault = inDefault || name.Contains("default", StringComparison.OrdinalIgnoreCase);
                if (name.Contains("transition", StringComparison.OrdinalIgnoreCase) && value is JsonValue scalar && scalar.TryGetValue<string>(out var text) && !string.IsNullOrWhiteSpace(text))
                {
                    candidates.Add(text);
                    if (isDefault) preferred.Add(text);
                }
                CollectTransitionNames(value, isDefault, preferred, candidates);
            }
        }
        else if (node is JsonArray array)
            foreach (var value in array) CollectTransitionNames(value, inDefault, preferred, candidates);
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
        static bool Downloadable(Location location) => Catalog.IsRemote(location.Internal) || Catalog.IsAddressablesRuntime(location.Internal);
        var local = closure.Where(location => !Downloadable(location)).ToArray();
        Require(local.All(location => location.Internal.EndsWith("/shared_monoscripts.bundle", StringComparison.Ordinal)),
            $"Unsupported local story resource dependency {resource.Kind}/{resource.Address}");
        var locations = closure.Where(Downloadable).ToArray();
        Require(locations.Length > 0, $"No downloadable story resource bundles {resource.Kind}/{resource.Address}");
        return locations;
    }

    private async Task<PlayerStoryResourceExport> ExportPlayerStoryResource(ChartSource source,
        AdvStory.Resource resource, CancellationToken token)
    {
        Require(resource.Present, $"Story resource closure is missing {resource.Kind}/{resource.Address}");
        var target = source.Catalog.Target(resource.Address);
        var locations = PlayerStoryResourceLocations(source, resource);
        Require(locations.Sum(location => location.Options?.Size ?? long.MaxValue) <= Config.ExpandedBytes,
            $"Story resource dependency set budget {resource.Kind}/{resource.Address}");
        using var reservation = await Budget.ReserveAsync(locations.Sum(location => location.Options!.Size) + Config.InputBytes + Config.ExpandedBytes, token);
        var leases = new List<SharedWork<Download>.Lease>();
        var stage = Path.Combine(Config.DataDir, "tmp", "player-story-resource-" + Guid.NewGuid().ToString("N"));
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
                var sceneKind = resource.Kind is "stage" or "still" or "frame" or "effect" or "posteffect" or
                    "timeline" or "chatwindow" or "chaticon" or "talkwindow" or "transition";
                files = await Processes.Worker(new(Config.ForSnapshot(source.Snapshot), target,
                    leases.Select(lease => lease.Value.Input).ToArray(), output,
                    Mode: sceneKind ? "adv-scene" : null), stage, token);
            }
            finally { workers.Release(); }
            Require(files.Length > 0, $"Story resource produced no artifacts {resource.Kind}/{resource.Address}");
            var artifacts = new List<PlayerStoryArtifact>(files.Length);
            foreach (var file in files)
            {
                var nestedPng = IsRuntimePngArtifact(file.Name);
                Require(file.Bytes > 0 && file.Name.Length > 0 &&
                    (nestedPng || file.Name == Path.GetFileName(file.Name) && !file.Name.Contains('/') && !file.Name.Contains('\\')) &&
                    file.Name is not "." and not "..",
                    $"Invalid story resource artifact {resource.Kind}/{resource.Address}");
                if (nestedPng) Require(file.MediaType == "image/png",
                    $"Invalid story resource PNG MIME {resource.Kind}/{resource.Address}/{file.Name}");
                var path = Path.GetFullPath(Path.Combine(output, file.Name.Replace('/', Path.DirectorySeparatorChar)));
                var outputRoot = Path.GetFullPath(output) + Path.DirectorySeparatorChar;
                Require(path.StartsWith(outputRoot, StringComparison.OrdinalIgnoreCase) && File.Exists(path) &&
                    !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint),
                    $"Missing story resource artifact {resource.Kind}/{resource.Address}/{file.Name}");
                var bytes = await File.ReadAllBytesAsync(path, token);
                var digest = Convert.ToHexStringLower(SHA256.HashData(bytes));
                Require(bytes.LongLength == file.Bytes && digest == file.Sha256,
                    $"Story resource artifact digest mismatch {resource.Kind}/{resource.Address}/{file.Name}");
                if (nestedPng) Require(file.Name == $"assets/{digest}.png",
                    $"Story resource PNG is not content-addressed {resource.Kind}/{resource.Address}/{file.Name}");
                artifacts.Add(new(file, bytes));
            }
            return new(resource, [.. artifacts]);
        }
        finally
        {
            try { RemoveTree(stage); }
            finally { foreach (var lease in leases) await lease.DisposeAsync(); }
        }
    }

    private async Task<PlayerStoryResourceExport[]> ExportPlayerStoryResources(ChartSource source,
        AdvStory.Resource[] resources, CancellationToken token)
    {
        var exports = new List<PlayerStoryResourceExport>();
        foreach (var resource in resources)
        {
            Require(resource.Present, $"Story resource closure is missing {resource.Kind}/{resource.Address}");
            if (resource.Kind == "live2d") continue;
            exports.Add(await ExportPlayerStoryResource(source, resource, token));
        }
        return [.. exports];
    }

    private async Task<PlayerStoryDocument> BuildPlayerStoryDocument(PlayerStoryPlan plan, string? defaultTransition, CancellationToken token)
    {
        var context = new AdvStory.WorkerContext(plan.AdvId, plan.Asset, plan.PresentKeys, plan.Master, plan.Title,
            [.. plan.Source.Master["MasterAdvChat"].Select(node => node?.DeepClone().AsObject() ?? throw new InvalidDataException("Invalid MasterAdvChat row"))],
            defaultTransition, plan.ShardInternals);
        var bytes = await RunPlayerJsonWorker(plan.Source, plan.Target, plan.Locations, "adv", context, token);
        var parsed = UnityTree.Obj(PyJson.Parse(bytes));
        var episode = AddStoryAudioResources(ParsePlayerStory(parsed), plan.Source.Catalog.Keys.ContainsKey);
        ValidatePlayerStoryDocument(episode, requireResourceExports: false);
        var exports = await ExportPlayerStoryResources(plan.Source, episode.Resources, token);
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

    private static AdvStory.Episode AddStoryAudioResources(AdvStory.Episode episode, Func<string, bool> has)
    {
        var resources = new List<AdvStory.Resource>(episode.Resources);
        var seen = resources.Select(ResourceKey).ToHashSet(StringComparer.Ordinal);
        void Add(string kind, string address)
        {
            address = AdvStory.RequirePath(address);
            var resource = new AdvStory.Resource(kind, address, has(address));
            if (seen.Add(ResourceKey(resource))) resources.Add(resource);
        }
        void AddCueSheet(PyObject row)
        {
            var cueId = row.Get("_soundCueSheetID");
            Require(cueId != null && StoryId(cueId) != "0", $"Story {episode.AdvId} audio row has no cue-sheet id");
            Require(episode.Cuesheets.TryGetValue(StoryId(cueId), out var cue) && cue is PyObject,
                $"Story {episode.AdvId} is missing referenced sound-cue shard row {StoryId(cueId)}");
            var cueRow = (PyObject)cue!;
            var sheet = cueRow.Get("_cueSheetName") as string;
            Require(sheet is { Length: > 0 }, $"Story {episode.AdvId} audio cue-sheet row has no name");
            Add("audio", "Cri/Sound/" + sheet);
        }
        bool AddAudioValue(object? value)
        {
            if (value is IList list)
            {
                var resolved = false;
                foreach (var item in list) resolved |= AddAudioValue(item);
                return resolved;
            }
            if (value is null) return false;
            if (value is string text && !long.TryParse(text, System.Globalization.NumberStyles.Integer,
                System.Globalization.CultureInfo.InvariantCulture, out _))
            {
                var address = text.StartsWith("Cri/", StringComparison.Ordinal) ? text : "Cri/Sound/" + text;
                Add("audio", address); return true;
            }
            var id = StoryId(value);
            if (id == "0") return false;
            if (episode.Sounds.TryGetValue(id, out var sound) && sound is PyObject soundRow)
            {
                AddCueSheet(soundRow); return true;
            }
            if (episode.Cuesheets.TryGetValue(id, out var cue) && cue is PyObject cueRow && cueRow.Get("_cueSheetName") is string { Length: > 0 } sheet)
            {
                Add("audio", "Cri/Sound/" + sheet); return true;
            }
            throw new InvalidDataException($"Story {episode.AdvId} is missing referenced audio shard row {id}");
        }
        bool AudioField(string key) => key.Equals("VoiceIDs", StringComparison.OrdinalIgnoreCase) ||
            (key.Contains("id", StringComparison.OrdinalIgnoreCase) &&
                (key.Contains("voice", StringComparison.OrdinalIgnoreCase) || key.Contains("sound", StringComparison.OrdinalIgnoreCase) ||
                 key.Contains("bgm", StringComparison.OrdinalIgnoreCase) || key.Equals("SeID", StringComparison.OrdinalIgnoreCase)));
        foreach (var command in episode.Commands)
        {
            var commandName = command.Get("cmd") as string;
            if (commandName is not ("Bgm" or "Se" or "Voice") && command.Get("VoiceIDs") is not IList { Count: > 0 }) continue;
            var resolved = false;
            foreach (var (key, value) in command)
                if (AudioField(key)) resolved |= AddAudioValue(value);
            foreach (var key in new[] { "TargetAssetName", "TargetName", "SoundName", "CueSheetName" })
                if (command.Get(key) is string { Length: > 0 } name) resolved |= AddAudioValue(name);
            Require(resolved, $"Story {episode.AdvId} has an unresolved audio resource closure for {commandName}");
        }
        return resources.Count == episode.Resources.Length ? episode : episode with { Resources = [.. resources] };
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
            if (command.Get("AdvTextID") is { } textId && StoryId(textId) != "0")
                Require(text.ContainsKey(StoryId(textId)), $"Story {episode.AdvId} is missing referenced text shard row {StoryId(textId)}");
            if (command.Get("VoiceIDs") is IList voiceIds)
                foreach (var voiceId in voiceIds)
                    Require(sounds.ContainsKey(StoryId(voiceId)), $"Story {episode.AdvId} is missing referenced sound shard row {StoryId(voiceId)}");
            var commandName = command.Get("cmd") as string;
            if (commandName is "Bgm" or "Se" or "Voice" || command.Get("VoiceIDs") is IList { Count: > 0 })
                Require(episode.Resources.Any(resource => resource.Kind == "audio"),
                    $"Story {episode.AdvId} has an unresolved audio resource closure");
            if (commandName is "Movie" or "Clip")
            {
                var videoId = command.Get("VideoID");
                Require(videoId != null && StoryId(videoId) != "0", $"Story {episode.AdvId} has a video command without a video shard id");
                Require(videos.TryGetValue(StoryId(videoId), out var video) && video is PyObject row && row.Get("_assetName") is string { Length: > 0 },
                    $"Story {episode.AdvId} is missing referenced video shard row {StoryId(videoId)}");
            }
            if (commandName is "ChatWindow" or "ChatTalk" or "ChatStamp")
                Require(command.Get("TargetChatID") is { } chatId && StoryId(chatId) != "0",
                    $"Story {episode.AdvId} has a chat command without a MasterAdvChat id");
        }
        foreach (var (_, value) in sounds)
        {
            if (value is not PyObject sound || sound.Get("_soundCueSheetID") is not { } cueId || StoryId(cueId) == "0") continue;
            Require(cuesheets.ContainsKey(StoryId(cueId)), $"Story {episode.AdvId} is missing referenced sound-cue shard row {StoryId(cueId)}");
        }
        var seen = new HashSet<string>(StringComparer.Ordinal);
        var exportMap = exports?.ToDictionary(item => ResourceKey(item.Resource), StringComparer.Ordinal);
        foreach (var resource in episode.Resources)
        {
            _ = AdvStory.RequirePath(resource.Address);
            _ = ResourceKindSegment(resource.Kind);
            Require(resource.Present, $"Story {episode.AdvId} resource closure is missing {resource.Kind}/{resource.Address}");
            Require(seen.Add(ResourceKey(resource)), $"Story {episode.AdvId} has duplicate resource {resource.Kind}/{resource.Address}");
            if (resource.Kind == "live2d" || !requireResourceExports) continue;
            PlayerStoryResourceExport? exported = null;
            Require(exportMap != null && exportMap.TryGetValue(ResourceKey(resource), out exported),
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
            Require(names.Add(name) && item.Bytes.LongLength == artifact.Bytes && artifact.Bytes > 0 &&
                artifact.Sha256 == Convert.ToHexStringLower(SHA256.HashData(item.Bytes)),
                $"Invalid story resource artifact descriptor {resource.Kind}/{resource.Address}/{name}");
            var stored = writer.Put(name.StartsWith("assets/", StringComparison.Ordinal)
                ? name : $"resource-blobs/{kind}/{id}/{name}", item.Bytes);
            Require((string?)stored["asset"] is { Length: > 0 } asset &&
                asset.StartsWith("assets/", StringComparison.Ordinal) && asset[7..].StartsWith(artifact.Sha256, StringComparison.Ordinal) &&
                (!name.StartsWith("assets/", StringComparison.Ordinal) || asset == name),
                $"Story resource artifact content address mismatch {resource.Kind}/{resource.Address}/{name}");
            artifacts.Add(new PyObject
            {
                ["name"] = name, ["label"] = artifact.Label, ["mime"] = artifact.MediaType,
                ["bytes"] = artifact.Bytes, ["sha256"] = artifact.Sha256, ["asset"] = stored["asset"],
                ["metadata"] = artifact.Metadata == null ? null : PyJson.Parse(JsonSerializer.SerializeToUtf8Bytes(artifact.Metadata))
            });
        }
        Require(artifacts.Count > 0, $"Story {resource.Kind}/{resource.Address} has no resource artifacts");
        return new PyObject
        {
            ["kind"] = resource.Kind, ["address"] = resource.Address, ["present"] = resource.Present,
            ["artifacts"] = artifacts
        };
    }

    private async Task<PlayerModel[]> BuildProductionJpStoryModels(IReadOnlyList<PlayerStoryDocument> documents,
        PlayerApk japan, CancellationToken token)
    {
        var plans = documents.Where(document => document.Plan.Source.Region == "jp")
            .SelectMany(document => document.Episode.Resources.Where(resource => resource.Kind == "live2d")
                .Select(resource => (document.Plan.Source, Resource: resource)))
            .GroupBy(item => item.Resource.Address, StringComparer.Ordinal)
            .Select(group => group.First()).OrderBy(item => item.Resource.Address, StringComparer.Ordinal).ToArray();
        if (plans.Length == 0) return [];
        var siteRoot = Path.Combine(ChartSiteRoot, "jp");
        Directory.CreateDirectory(siteRoot);
        var output = new List<PlayerModel>(plans.Length);
        foreach (var plan in plans)
        {
            var id = ModelSite.Id(plan.Resource.Address) ?? throw new InvalidDataException("Invalid JP story model key");
            var inputs = ModelSite.Inputs(japan.Sha256, plan.Source.Catalog.Target(plan.Resource.Address),
                ModelBundles(plan.Source.Catalog, plan.Resource.Address));
            await BuildModel(plan.Source.Snapshot, plan.Source.Catalog, id, plan.Resource.Address, inputs, japan.Directory,
                ModelSite.Names(plan.Source.Master, plan.Source.Snapshot.Locale).GetValueOrDefault(plan.Resource.Address), token,
                siteRoot);
            output.Add(new(plan.Source, id, plan.Resource.Address, japan, ["jp"]));
        }
        _ = ChartSite.WriteIndex(siteRoot);
        return [.. output];
    }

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
                    ["format"] = ChartSite.Format, ["charts"] = new JsonArray()
                }));
            }
            var writer = new AdvStory.SiteWriter(siteRoot);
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
                var preferredLocale = region == "jp" ? "ja" : "zh-Hant";
                var primary = available.FirstOrDefault(document => document.Plan.Source.Snapshot.Locale == preferredLocale) ?? available[0];
                var advId = group.Key;
                foreach (var document in available) ValidatePlayerStoryDocument(document.Episode, document.ResourceExports ?? []);
                var runtime = primary.Runtime ?? throw new InvalidDataException(
                    $"Story {advId} has no C# runtime producer output for {primary.Plan.Source.Region}/{primary.Plan.Source.Snapshot.Locale}");
                var common = new PyObject
                {
                    ["episode.json"] = writer.PutJson($"story/{advId}-episode.json", primary.Episode.Document()),
                    [$"story/{advId}.json"] = writer.PutJson($"story/{advId}.json", primary.Episode.Document()),
                    ["scene.json"] = writer.PutJson($"story/{advId}-scene.json", runtime.Scene),
                    ["ui/ui.json"] = writer.PutJson($"story/{advId}-ui.json", runtime.Ui)
                };
                foreach (var (logicalPath, descriptor) in PutProductionStoryRuntimeArtifacts(writer, runtime))
                    common[logicalPath] = descriptor;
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
                    languageGroups[language] = new PyObject { ["files"] = own };
                }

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
                var runtimeIndex = AdvStory.BuildStoryIndex(primary.Episode, runtimeModelRefs, audioProjection.Audio);
                common["story.json"] = writer.PutJson($"story/{advId}-index.json", runtimeIndex);
                var primaryLocale = primary.Plan.Source.Snapshot.Locale;
                if (!runtime.Fonts.TryGetValue(primaryLocale, out var primaryFonts) ||
                    !runtime.Languages.TryGetValue(primaryLocale, out var primaryLanguage))
                    throw new InvalidDataException($"Story {advId} has no primary runtime locale documents {primaryLocale}");
                StoryRuntime.ValidateStoryRuntime(runtimeIndex, runtime.Scene, runtime.Ui, primaryFonts, primaryLanguage);
                Require(new[] { "story.json", "episode.json", "scene.json", "ui/ui.json" }.All(common.ContainsKey),
                    $"Story {advId} common runtime file map is incomplete");
                foreach (var language in ProductionStoryLanguages)
                {
                    var groupFiles = UnityTree.Obj(languageGroups[language])["files"] as PyObject
                        ?? throw new InvalidDataException($"Story {advId} language files missing for {language}");
                    Require(new[] { "ui/fonts.json", "ui/languages.json" }.All(groupFiles.ContainsKey),
                        $"Story {advId} runtime language file map is incomplete for {language}");
                }
                var languages = ProductionStoryLanguages;
                var facts = AdvStory.StoryFacts(primary.Episode, primary.Plan.Source.Snapshot.Locale, languages,
                    StoryGroupFacts(available));
                var manifestPath = $"stories/{advId}.json";
                _ = writer.WriteManifest(advId, facts, common, languageGroups, modelRefs,
                    new AdvStory.ManifestOptions(primary.Plan.Source.Snapshot.Locale, Audio: audioProjection.Audio.Count > 0,
                        AudioFormat: audioProjection.Audio.Count > 0 ? "aac" : null), motionSync: AdvStory.NeedsMotionSync(primary.Episode));
                var titles = UnityTree.Obj(facts["titles"]);
                var commonBytes = common.Sum(pair => UnityTree.Long(UnityTree.Obj(pair.Value)["size"]));
                var languageSizes = new PyObject();
                foreach (var language in ProductionStoryLanguages)
                    languageSizes[language] = UnityTree.Obj(languageGroups[language])["files"] is PyObject languageFiles
                        ? languageFiles.Sum(pair => UnityTree.Long(UnityTree.Obj(pair.Value)["size"])) : 0L;
                var regions = available.Select(document => document.Plan.Source.Region).Distinct(StringComparer.Ordinal).ToArray();
                var row = new PyObject
                {
                    ["id"] = advId.ToString(System.Globalization.CultureInfo.InvariantCulture),
                    ["advId"] = advId,
                    ["manifest"] = manifestPath,
                    ["titles"] = titles,
                    ["languages"] = ProductionStoryLanguages,
                    ["language"] = primary.Plan.Source.Snapshot.Locale,
                    ["playbackMode"] = primary.Plan.Master["_playbackMode"] is { } playback ? UnityTree.Long(playback) : 0L,
                    ["audio"] = available.Any(document => document.Episode.Resources.Any(resource => resource.Kind == "audio")),
                    ["size"] = new PyObject { ["common"] = commonBytes, ["languages"] = languageSizes },
                    ["regions"] = regions
                };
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
                        Require(part.Count == 3 && part[1] is JsonValue value && value.TryGetValue<string>(out _),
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

    private static PyObject ProductionStoryLanguage(AdvStory.Episode episode, string language, string sourceLocale)
    {
        var (lineField, titleField) = language switch
        {
            "ja" => ("japanese", "_japanese"), "en" => ("english", "_english"),
            "zh-Hant" => ("traditionalChinese", "_traditionalChinese"), "zh-Hans" => ("simplifiedChinese", "_simplifiedChinese"),
            "ko" => ("korean", "_korean"), _ => throw new InvalidDataException("Unknown production story language")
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
            ["advId"] = episode.AdvId, ["language"] = language, ["sourceLocale"] = sourceLocale,
            ["title"] = episode.Title?.Get(titleField), ["text"] = lines
        };
    }

    private static PyObject[] StoryGroupFacts(IEnumerable<PlayerStoryDocument> documents)
    {
        var output = new List<PyObject>(); var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var document in documents)
        foreach (var table in ProductionStoryMasterTables.Where(name => name.StartsWith("MasterStory", StringComparison.Ordinal)))
        foreach (var node in document.Plan.Source.Master[table])
        {
            if (node is not JsonObject row || !row.Any(pair => pair.Key.Contains("adv", StringComparison.OrdinalIgnoreCase)
                && pair.Key.EndsWith("id", StringComparison.OrdinalIgnoreCase) && JsonIdEquals(pair.Value, document.Plan.AdvId))) continue;
            var id = row["_id"]?.ToJsonString() ?? "null";
            if (!seen.Add(table + ":" + id)) continue;
            var fact = new JsonObject { ["type"] = table, ["id"] = row["_id"]?.DeepClone() };
            output.Add(UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(fact.ToJsonString()))));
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
            Require(new[] { "story.json", "episode.json", "scene.json", "ui/ui.json" }.All(commonFiles.ContainsKey),
                $"Story common runtime files are incomplete {path}");
            VerifyStoryFileMap(writer, commonFiles);
            VerifyStoryResourceDescriptors(writer, commonFiles, expectedId);
            var languageNodes = manifest["languages"]?.AsObject() ?? throw new InvalidDataException($"Missing story language groups {path}");
            Require(ProductionStoryLanguages.All(languageNodes.ContainsKey), $"Story language group incomplete {path}");
            foreach (var language in ProductionStoryLanguages)
            {
                var group = languageNodes[language]?.AsObject() ?? throw new InvalidDataException("Invalid story language group");
                var languageFiles = group["files"]?.AsObject() ?? throw new InvalidDataException("Missing story language files");
                Require(new[] { "ui/fonts.json", "ui/languages.json" }.All(languageFiles.ContainsKey),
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
                    Require((rootPng || Path.GetFileName(name) == name) && artifactNames.Add(name) && label.Length > 0 && mime.Length > 0 &&
                        bytes > 0 && sha256.Length == 64 && sha256.All(c => char.IsAsciiHexDigit(c) && !char.IsAsciiLetterUpper(c)) &&
                        (!rootPng || asset == name && mime == "image/png"), $"Invalid story resource artifact descriptor {descriptorPath}");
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
