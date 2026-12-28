using System.Security.Cryptography;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public sealed partial class AssetService
{
    // Priority is independent of the order in which Python planned the five catalogs.
    private static readonly (string Region, string Locale)[] PlayerScopes =
        [("tw", "zh-Hant"), ("tw", "zh-Hans"), ("en", "en"), ("kr", "ko"), ("jp", "ja")];

    internal static Snapshot[] ProductionSnapshots(IReadOnlyDictionary<(string Region, string Locale), Snapshot> pinned,
        string[]? storyRegions = null)
    {
        var snapshots = new List<Snapshot>();
        foreach (var scope in StoryPlayerScopes(storyRegions))
        {
            if (!pinned.TryGetValue(scope, out var snapshot) || string.IsNullOrEmpty(snapshot.Id) || (snapshot.Region, snapshot.Locale) != scope)
                throw new InvalidDataException($"Missing or mismatched player snapshot: {scope.Region}/{scope.Locale}");
            snapshots.Add(snapshot);
        }
        Require(storyRegions != null || pinned.Count == snapshots.Count, "Unexpected player snapshot scope");
        return [.. snapshots];
    }

    private static string PlayerDirectory(string variable)
    {
        var value = Environment.GetEnvironmentVariable(variable);
        Require(!string.IsNullOrWhiteSpace(value) && Directory.Exists(value), $"Missing player directory: {variable}");
        return Path.GetFullPath(value!);
    }

    // The updater already validates this sparse checkout against the live version document. Re-check every
    // required raw table here and never fall back to an unpinned master endpoint.
    internal static async Task<Dictionary<string, JsonArray>> ProductionMaster(string root, string region, CancellationToken token, bool skipStories = false)
    {
        var path = Path.GetFullPath(root);
        var index = JsonNode.Parse(await File.ReadAllBytesAsync(Path.Combine(path, "current_version.json"), token))?.AsObject()
            ?? throw new InvalidDataException("Invalid local player master index");
        var slug = region switch { "tw" => "hk-tw-mo", "en" => "en", "kr" => "kr", "jp" => "jp", _ => throw new InvalidDataException("Unknown player master region") };
        var entry = index["regions"]?[slug]?.AsObject() ?? throw new InvalidDataException($"Missing local player master {slug}");
        var folderName = (string?)entry["data_path"] ?? (string?)entry["snapshot_path"] ?? slug;
        Require(!string.IsNullOrWhiteSpace(folderName) && !folderName.StartsWith('/') && !folderName.Contains('\\')
            && folderName.Split('/').All(part => part is not ("" or "." or "..")), "Invalid local player master path");
        var folder = Path.GetFullPath(Path.Combine(path, folderName.Replace('/', Path.DirectorySeparatorChar)));
        Require(folder.StartsWith(path.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase),
            "Player master path escapes clone");
        var manifestBytes = await File.ReadAllBytesAsync(Path.Combine(folder, "MasterManifest.json"), token);
        if (entry["manifest_sha256"] is JsonValue manifestHashNode && manifestHashNode.TryGetValue<string>(out var expectedManifestHash))
        {
            Require(expectedManifestHash.Length == 64 && expectedManifestHash.All(char.IsAsciiHexDigit),
                $"Invalid local player master manifest digest {slug}");
            var actualManifestHash = Convert.ToHexStringLower(SHA256.HashData(manifestBytes));
            Require(actualManifestHash == expectedManifestHash.ToLowerInvariant(),
                $"Local player master manifest hash mismatch {slug}");
        }
        var manifest = JsonNode.Parse(manifestBytes)?.AsObject()
            ?? throw new InvalidDataException($"Invalid local player master manifest {slug}");
        var hashRows = manifest["files"]?.AsArray()
            ?? throw new InvalidDataException($"Invalid local player master file index {slug}");
        var hashes = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (var node in hashRows)
        {
            if (node is not JsonObject row || row["name"] is not JsonValue nameNode ||
                !nameNode.TryGetValue<string>(out var name) || row["hash"] is not JsonValue hashNode ||
                !hashNode.TryGetValue<string>(out var hash) || hash.Length != 64 || !hash.All(char.IsAsciiHexDigit))
                throw new InvalidDataException($"Invalid local player master file entry {slug}");
            if (!hashes.TryAdd(name, hash.ToLowerInvariant()))
                throw new InvalidDataException($"Duplicate local player master file entry {slug}");
        }
        var tables = new Dictionary<string, JsonArray>(StringComparer.Ordinal);
        var requiredTables = MasterTables.Union(ModelSite.MasterTables, StringComparer.Ordinal);
        if (!skipStories) requiredTables = requiredTables.Union(ProductionStoryMasterTables, StringComparer.Ordinal);
        foreach (var name in requiredTables)
        {
            var relative = name + ".json";
            var binRelative = name + ".bin";
            var hasJsonHash = hashes.TryGetValue(relative, out var expected) && expected.Length == 64;
            var hasBinHash = hashes.TryGetValue(binRelative, out var binExpected) && binExpected.Length == 64;
            Require(hasJsonHash || hasBinHash,
                $"Master manifest does not index {slug}/{relative}");
            var file = new FileInfo(Path.Combine(folder, relative));
            Require(file.Exists && !file.Attributes.HasFlag(FileAttributes.ReparsePoint) && file.Length is > 0 and <= (256 << 20),
                $"Missing or invalid player master: {slug}/{relative}");
            if (hasJsonHash)
            {
                await using var stream = file.OpenRead();
                var actual = Convert.ToHexStringLower(await SHA256.HashDataAsync(stream, token));
                Require(actual == expected, $"Player master hash mismatch: {slug}/{relative}");
            }
            var rows = MasterRows(name, JsonNode.Parse(await File.ReadAllBytesAsync(file.FullName, token)));
            Require(rows.Count > 0, $"Empty player master: {slug}/{relative}");
            tables.Add(name, rows);
        }
        return tables;
    }

    internal sealed record PlayerApk(string Directory, string Sha256, ApkData Data);

    internal static PlayerApk ProductionApk(string directory)
    {
        var data = ApkData.Load(directory);
        Require(data.Sha256.Length == 64 && data.Sha256.All(char.IsAsciiHexDigitLower), "Invalid player APK digest");
        Require(data.Scripts.Count > 0 && data.Shaders.Count > 0, "Incomplete player APK data");
        return new(directory, data.Sha256, data);
    }

    internal sealed record PlayerChart(ChartSource Source, ChartMaster.Chart Chart, ChartMaster.SongRows Song, string[] Regions);
    internal sealed record PlayerModel(ChartSource Source, string Id, string Key, PlayerApk Apk, string[] Regions);

    // A published master can list a song ahead of its bundles. Select one complete catalog per chart,
    // never mix a score from one region with another region's sound or jacket. No retry on build errors.
    internal static PlayerChart[] ProductionCharts(IReadOnlyList<ChartSource> sources)
    {
        var locale = sources[0].Snapshot.Locale;
        var charts = sources.DistinctBy(s => s.Region).ToDictionary(s => s.Region, s => ChartMaster.Charts(s.Master, strict: true));
        var songs = new Dictionary<(string Region, int MusicId), ChartMaster.SongRows>();
        var available = new List<(string Region, List<ChartMaster.Chart> Charts)>();
        foreach (var source in sources)
        {
            var keys = source.Catalog.Keys;
            var candidates = new List<ChartMaster.Chart>();
            foreach (var group in charts[source.Region].GroupBy(c => c.MusicId))
            {
                var key = (source.Region, group.Key);
                if (!songs.TryGetValue(key, out var song)) songs[key] = song = ChartMaster.Song(source.Master, group.Key, locale);
                if (keys.ContainsKey($"Image/Jacket/{song.Jacket}") && keys.ContainsKey($"Cri/Sound/{song.Sheet}"))
                    candidates.AddRange(group.Where(c => keys.ContainsKey($"Live/MusicScore/{c.ScoreFile}")));
            }
            var scope = $"{source.Region}/{source.Snapshot.Locale}";
            Require(candidates.Count > 0, $"No complete player charts in {scope}");
            if (candidates.Count != charts[source.Region].Count)
                Console.Error.WriteLine($"[player] {scope}: {charts[source.Region].Count - candidates.Count} charts lack catalog keys; checking other sources");
            available.Add((source.Region, candidates));
        }
        var merged = ChartMaster.Merge(available);
        var present = merged.Select(c => (c.Chart.MusicId, c.Chart.Difficulty)).ToHashSet();
        foreach (var chart in charts.Values.SelectMany(c => c))
            Require(present.Contains((chart.MusicId, chart.Difficulty)), $"Missing player chart {chart.MusicId}_{chart.Difficulty} across catalogs");
        return [.. merged.Select(c => new PlayerChart(sources[c.Source], c.Chart,
            songs[(sources[c.Source].Region, c.Chart.MusicId)], [.. c.Regions.Distinct(StringComparer.Ordinal)]))];
    }

    internal static PlayerModel[] ProductionModels(IReadOnlyList<ChartSource> sources, PlayerApk international, PlayerApk japan)
    {
        var models = sources.SelectMany(source =>
        {
            var catalog = ModelSite.Models(source.Catalog.Keys.Keys.Where(k => k.StartsWith(ModelSite.Live2DPrefix, StringComparison.Ordinal)));
            Require(catalog.Count > 0, $"No Live2D models in {source.Region}/{source.Snapshot.Locale}");
            return catalog.Select(p => (Source: source, Id: p.Key, Key: p.Value));
        });
        return [.. models.GroupBy(m => m.Id, StringComparer.Ordinal).OrderBy(g => g.Key, StringComparer.Ordinal).Select(group =>
        {
            var owner = group.First();
            var apk = owner.Source.Region == "jp" ? japan : international;
            return new PlayerModel(owner.Source, owner.Id, owner.Key, apk, [.. group.Select(m => m.Source.Region).Distinct(StringComparer.Ordinal)]);
        })];
    }

    private static void PlayerOrigin(JsonObject facts, ChartSource source, string[] regions)
    {
        facts["sourceRegion"] = source.Region;
        facts["sourceLocale"] = source.Snapshot.Locale;
        facts["regions"] = new JsonArray([.. regions.Select(r => (JsonNode?)r)]);
    }

    // ModelSite copies the manifest's model fields into models.json. This root is private until the entire build succeeds.
    internal static void RecordModelOrigin(string root, PlayerModel item)
    {
        var path = Path.Combine(root, ModelSite.ModelsDir, item.Id + ".json");
        var manifest = JsonNode.Parse(File.ReadAllBytes(path))!.AsObject();
        Require((string?)manifest["id"] == item.Id && (string?)manifest["key"] == item.Key && manifest["files"]?[Live2DModel.Index] != null,
            $"Missing or mismatched Live2D model {item.Id}");
        var model = manifest["model"]!.AsObject();
        PlayerOrigin(model, item.Source, item.Regions);
        model["apkSha256"] = item.Apk.Sha256;
        File.WriteAllBytes(path, ChartSite.Minify(manifest));
    }

    private static SourceStageException PlayerFailure(ChartSource source, string item, Exception error)
    {
        var stage = $"player/{source.Region}/{source.Snapshot.Locale}/{item}";
        return error is SourceStageException { InnerException: { } cause } nested
            ? new($"{stage}/{nested.Stage}", cause) : new(stage, error);
    }

    internal sealed record PlayerStoryFailure(long Id, string Region, string Error);

    private async Task<(List<PlayerStoryDocument> Documents, List<PlayerStoryFailure> Failures)> BuildProductionStoryDocuments(
        IReadOnlyList<ChartSource> sources, PlayerStoryPlan[] storyPlans, PlayerApk international, PlayerApk japan,
        CancellationToken token, bool isolateStoryErrors = false)
    {
        var settings = new Dictionary<string, StorySettings>(StringComparer.Ordinal);
        foreach (var source in sources)
            settings.Add(source.Snapshot.Id, await LoadStorySettings(source, source.Region == "jp" ? japan : international, token));
        var resourceCache = new StoryResourceCache();
        // Group by published story identity (jp vs intl root and advId): all locales of a failed episode are dropped together.
        var orderedGroups = storyPlans.GroupBy(p => (IsJp: p.Source.Region == "jp", p.AdvId))
            .Select(g => g.OrderBy(p => p.Source.Snapshot.Locale, StringComparer.Ordinal).ToArray())
            .OrderBy(g => g[0].Source.Region, StringComparer.Ordinal).ThenBy(g => g[0].AdvId).ToArray();
        var result = await ExecuteStoryGroupsAsync(orderedGroups, storyPlans.Length, async (groupPlans, ct) =>
        {
            var docs = new List<PlayerStoryDocument>(groupPlans.Length);
            foreach (var plan in groupPlans)
            {
                try { docs.Add(await BuildPlayerStoryDocument(plan, settings[plan.Source.Snapshot.Id], resourceCache, token, ct)); }
                catch (Exception error) when (!ct.IsCancellationRequested) { throw PlayerFailure(plan.Source, $"story/{plan.AdvId}", error); }
            }
            var primary = PrimaryStory(docs);
            try
            {
                var runtime = await BuildProductionStoryRuntime(primary, docs.ToArray(), settings[primary.Plan.Source.Snapshot.Id], resourceCache, token, ct);
                docs[docs.FindIndex(d => ReferenceEquals(d, primary))] = primary with { Runtime = runtime };
            }
            catch (Exception error) when (!ct.IsCancellationRequested) { throw PlayerFailure(primary.Plan.Source, $"story-runtime/{primary.Plan.AdvId}", error); }
            return docs.ToArray();
        }, isolateStoryErrors, Config.Workers, token);
        Console.Error.WriteLine($"[player] story-resources total={resourceCache.Total} misses={resourceCache.Misses} l1_hits={resourceCache.L1Hits} l2_hits={resourceCache.L2Hits}");
        return result;
    }

    internal static async Task<(List<PlayerStoryDocument> Documents, List<PlayerStoryFailure> Failures)> ExecuteStoryGroupsAsync(
        IReadOnlyList<PlayerStoryPlan[]> groups, int totalPlans,
        Func<PlayerStoryPlan[], CancellationToken, Task<PlayerStoryDocument[]>> buildGroup,
        bool isolateStoryErrors, int maxParallelism, CancellationToken token)
    {
        var documents = new List<PlayerStoryDocument>(); var failures = new List<PlayerStoryFailure>();
        var completedPlans = 0;
        await Parallel.ForEachAsync(groups, new ParallelOptions { MaxDegreeOfParallelism = maxParallelism, CancellationToken = token }, async (group, ct) =>
        {
            try
            {
                var built = await buildGroup(group, ct);
                lock (documents) documents.AddRange(built);
            }
            catch (Exception error) when (isolateStoryErrors && !ct.IsCancellationRequested)
            {
                var inner = error is SourceStageException { InnerException: { } cause } ? cause : error;
                var reason = SafeReason(inner); var id = group[0].AdvId;
                var preferred = group[0].Source.Region == "jp" ? "ja" : "zh-Hant";
                var region = group.FirstOrDefault(p => p.Source.Snapshot.Locale == preferred)?.Source.Region ?? group[0].Source.Region;
                lock (failures) failures.Add(new(id, region, reason));
                Console.Error.WriteLine($"[player] story.failed region={LogField(region)} id={id} reason={LogField(reason)}");
            }
            var done = Interlocked.Add(ref completedPlans, group.Length);
            if (done % 10 == 0 || done == totalPlans)
                Console.Error.WriteLine($"[player] story-docs {done}/{totalPlans}");
        });
        var orderedDocuments = documents.OrderBy(d => d.Plan.Source.Region, StringComparer.Ordinal)
            .ThenBy(d => d.Plan.Source.Snapshot.Locale, StringComparer.Ordinal).ThenBy(d => d.Plan.AdvId).ToList();
        var orderedFailures = failures.OrderBy(f => f.Region, StringComparer.Ordinal).ThenBy(f => f.Id).ToList();
        return (orderedDocuments, orderedFailures);
    }

    private async Task<PlayerModel[]> BuildSelectedStoryModels(IReadOnlyList<ChartSource> sources,
        IReadOnlyCollection<string> addresses, PlayerApk apk,
        IReadOnlyDictionary<string, Dictionary<string, JsonObject>> names, CancellationToken token)
    {
        if (addresses.Count == 0) return [];
        var selected = sources.SelectMany(source => addresses
            .Where(address => source.Catalog.Keys.ContainsKey(address))
            .SelectMany(address => ModelSite.Models([address]).Select(pair => (Source: source, Id: pair.Key, Key: pair.Value))))
            .GroupBy(item => item.Id, StringComparer.Ordinal)
            .OrderBy(group => group.Key, StringComparer.Ordinal)
            .Select(group =>
            {
                var owner = group.First();
                return new PlayerModel(owner.Source, owner.Id, owner.Key, apk,
                    [.. group.Select(item => item.Source.Region).Distinct(StringComparer.Ordinal)]);
            }).ToArray();
        var cacheRoot = Path.Combine(Config.DataDir, "model-site-cache", "intl");
        await Parallel.ForEachAsync(selected, new ParallelOptions { MaxDegreeOfParallelism = Config.Workers, CancellationToken = token }, async (item, ct) =>
        {
            try
            {
                var source = item.Source;
                var inputs = ModelSite.Inputs(item.Apk.Sha256, source.Catalog.Target(item.Key), ModelBundles(source.Catalog, item.Key));
                var itemNames = names.TryGetValue(source.Region, out var regional) ? regional.GetValueOrDefault(item.Key) : null;
                await ModelSite.EnsureBuiltAsync(ChartSiteRoot, cacheRoot, item.Id, inputs, force: false,
                    buildToken => BuildModel(source.Snapshot, source.Catalog, item.Id, item.Key, inputs, item.Apk.Directory,
                        itemNames, buildToken, ChartSiteRoot), ct);
                ModelSite.RefreshNames(ChartSiteRoot, item.Id, itemNames);
                RecordModelOrigin(ChartSiteRoot, item);
            }
            catch (Exception error) when (!ct.IsCancellationRequested) { throw PlayerFailure(item.Source, $"model/{item.Id}", error); }
        });
        return selected;
    }

    private async Task<object> BuildProductionPlayer(IReadOnlyDictionary<(string Region, string Locale), Snapshot> pinned, bool skipStories,
        long[]? storyIds = null, long[]? storySkipIds = null, int? storyBatchLimit = null, bool storiesOnly = false,
        string[]? storyRegions = null, bool isolateStoryErrors = false, Dictionary<string, string>? priorItems = null)
    {
        Require(priorItems == null || skipStories && !storiesOnly, "Partial player receipts require a base-only build");
        Require(!storiesOnly || !skipStories, "Stories-only build conflicts with skip_stories");
        Require(storiesOnly || storyRegions == null, "story_regions requires stories_only");
        Require(!isolateStoryErrors || storiesOnly, "isolate_story_errors requires stories_only");
        var snapshots = ProductionSnapshots(pinned, storyRegions);
        var token = shutdown.Token;
        await chartGate.WaitAsync(token);
        try
        {
            if (storiesOnly)
            {
                if (Path.Exists(ChartSiteRoot)) RemoveTree(ChartSiteRoot);
            }
            else Require(!Path.Exists(ChartSiteRoot), "Player build needs a fresh updater workspace");
            var masterRoot = PlayerDirectory("MOENOTES_PLAYER_MASTER_ROOT");
            var apkRoot = PlayerDirectory("MOENOTES_PLAYER_APK_DATA");
            var international = ProductionApk(apkRoot);
            var japan = ProductionApk(Path.Combine(apkRoot, "jp"));
            var sources = new List<ChartSource>();
            var masters = new Dictionary<string, Dictionary<string, JsonArray>>();
            foreach (var snapshot in snapshots)
            {
                var (stored, catalog) = GetSnapshot(snapshot.Id, snapshot.Region, snapshot.Locale);
                Require(stored == snapshot, $"Player snapshot changed: {snapshot.Region}/{snapshot.Locale}");
                if (!masters.TryGetValue(snapshot.Region, out var master))
                    masters[snapshot.Region] = master = await ProductionMaster(masterRoot, snapshot.Region, token, skipStories && !storiesOnly);
                sources.Add(new(snapshot.Region, snapshot, catalog, master));
            }
            var names = sources.DistinctBy(s => s.Region).ToDictionary(s => s.Region, s => ModelSite.Names(s.Master, s.Snapshot.Locale));
            if (storiesOnly)
            {
                var batch = SelectProductionStories(sources, storyIds, storySkipIds, storyBatchLimit, storyRegions);
                Console.Error.WriteLine($"[player] selected {batch.SelectedIds.Length} stories, deferred {batch.DeferredIds.Length} (stories_only=True)");
                if (batch.Plans.Length == 0)
                {
                    return new
                    {
                        path = (string?)null,
                        charts = 0,
                        models = 0,
                        story_count = 0,
                        story_models = 0,
                        story_ids = batch.SelectedIds,
                        story_deferred = batch.DeferredIds,
                        apk_sha256 = international.Sha256,
                        jp_apk_sha256 = japan.Sha256,
                        story_failures = Array.Empty<object>()
                    };
                }
                Directory.CreateDirectory(ChartSiteRoot);
                var (documents, storyFailures) = await BuildProductionStoryDocuments(sources, batch.Plans, international, japan, token, isolateStoryErrors);
                object[] failureRows = storyFailures.Select(f => (object)new { id = f.Id, region = f.Region, error = f.Error }).ToArray();
                if (documents.Count == 0)
                    return new
                    {
                        path = (string?)null,
                        charts = 0,
                        models = 0,
                        story_count = 0,
                        story_models = 0,
                        story_ids = batch.SelectedIds,
                        story_deferred = batch.DeferredIds,
                        apk_sha256 = international.Sha256,
                        jp_apk_sha256 = japan.Sha256,
                        story_failures = failureRows
                    };
                var addresses = documents.Where(d => d.Plan.Source.Region != "jp")
                    .SelectMany(d => d.Episode.Resources).Where(r => r.Kind == "live2d")
                    .Select(r => r.Address).ToHashSet(StringComparer.Ordinal);
                var subsetModels = await BuildSelectedStoryModels(sources.Where(s => s.Region != "jp").ToArray(),
                    addresses, international, names, token);
                Directory.CreateDirectory(Path.Combine(ChartSiteRoot, ModelSite.ModelsDir));
                _ = ModelSite.WriteIndex(ChartSiteRoot);
                File.WriteAllBytes(Path.Combine(ChartSiteRoot, "charts.json"), ChartSite.Minify(new JsonObject
                {
                    ["format"] = ChartSite.Format,
                    ["charts"] = new JsonArray()
                }));
                var subsetJapanModels = await BuildProductionJpStoryModels(documents, japan, token);
                var subsetStories = WriteProductionStories(ChartSiteRoot, documents, subsetModels, subsetJapanModels);
                VerifyNoRawPlayerApk(ChartSiteRoot, international.Sha256, japan.Sha256);
                Console.Error.WriteLine($"[player] story subset {subsetStories.StoryCount} stories, {subsetStories.StoryModels} model references");
                return new
                {
                    path = ChartSiteRoot,
                    charts = 0,
                    models = subsetModels.Length,
                    story_count = subsetStories.StoryCount,
                    story_models = subsetStories.StoryModels,
                    story_ids = batch.SelectedIds,
                    story_deferred = batch.DeferredIds,
                    apk_sha256 = international.Sha256,
                    jp_apk_sha256 = japan.Sha256,
                    story_failures = failureRows
                };
            }
            var charts = ProductionCharts(sources);
            var models = ProductionModels(sources, international, japan);
            PlayerStoryPlan[] storyPlans = skipStories ? [] : ProductionStories(sources);
            Console.Error.WriteLine($"[player] planned {charts.Length} charts, {models.Length} models and {storyPlans.Length} story episodes (skip_stories={skipStories})");

            // A pinned package's content hash is available before download. Local templates
            // have no external identity and must be inspected even on a complete hit.
            var remoteBase = Config.ChartBaseUrl.Length > 0;
            ChartSite? site = remoteBase ? null : new ChartSite(ChartSiteRoot, await EnsureChartBase(token), HardLink.TryCreate);
            var baseIdentity = remoteBase ? Config.ChartBaseSha256 : site!.LocalBaseIdentity();
            var locale = snapshots[0].Locale;
            var plan = PlanPlayerItems(charts, models, priorItems,
                item => PlayerChartIdentity(item, baseIdentity, locale, classDataIdentity,
                    Config.ForSnapshot(item.Source.Snapshot).CriKey.ToString(System.Globalization.CultureInfo.InvariantCulture)),
                item => PlayerModelIdentity(item, names[item.Source.Region].GetValueOrDefault(item.Key), classDataIdentity));
            var changedCharts = charts.Where(item => !plan.Reused.Contains(ChartPath(item))).ToArray();
            var changedModels = models.Where(item => !plan.Reused.Contains(ModelPath(item))).ToArray();
            Console.Error.WriteLine($"[player] building charts={changedCharts.Length}/{charts.Length} models={changedModels.Length}/{models.Length} reused={plan.Reused.Count}");
            if (changedCharts.Length > 0)
            {
                site ??= new ChartSite(ChartSiteRoot, await EnsureChartBase(token), HardLink.TryCreate);
                if (site.IsPackage) site.ImportBase();
            }
            int builtCharts = 0, builtModels = 0;
            foreach (var group in changedCharts.GroupBy(c => (c.Source, c.Chart.MusicId)))
            {
                token.ThrowIfCancellationRequested();
                var source = group.Key.Source;
                try
                {
                    var song = group.First().Song;
                    var selected = group.Select(c => c.Chart).ToList();
                    var inputs = await ChartInputs(source.Snapshot, source.Catalog, source.Master, selected, baseIdentity, locale, token, song);
                    foreach (var input in await SongInputs(source.Snapshot, source.Catalog, source.Master, selected, locale, token, song))
                    {
                        var id = ChartSite.ChartId(input.MusicId, input.Difficulty);
                        PlayerOrigin(input.Facts, source, group.Single(c => c.Chart.Difficulty == input.Difficulty).Regions);
                        site!.Build(input with { Inputs = inputs[id] });
                        if (++builtCharts % 20 == 0) Console.Error.WriteLine($"[player] charts {builtCharts}/{changedCharts.Length}");
                    }
                }
                catch (Exception error) when (!token.IsCancellationRequested) { throw PlayerFailure(source, $"music/{group.Key.MusicId}", error); }
            }
            await Parallel.ForEachAsync(changedModels, new ParallelOptions { MaxDegreeOfParallelism = Config.Workers, CancellationToken = token }, async (item, ct) =>
            {
                var source = item.Source;
                try
                {
                    var inputs = ModelSite.Inputs(item.Apk.Sha256, source.Catalog.Target(item.Key), ModelBundles(source.Catalog, item.Key));
                    await BuildModel(source.Snapshot, source.Catalog, item.Id, item.Key, inputs, item.Apk.Directory, names[source.Region].GetValueOrDefault(item.Key), ct);
                    RecordModelOrigin(ChartSiteRoot, item);
                    var done = Interlocked.Increment(ref builtModels);
                    if (done % 20 == 0) Console.Error.WriteLine($"[player] models {done}/{changedModels.Length}");
                }
                catch (Exception error) when (!ct.IsCancellationRequested) { throw PlayerFailure(source, $"model/{item.Id}", error); }
            });
            // The response carries live totals, but the temporary tree contains only the
            // freshly built rows. The caller merges it with verified prior manifests.
            Directory.CreateDirectory(Path.Combine(ChartSiteRoot, ModelSite.ModelsDir));
            var index = ChartSite.WriteIndex(ChartSiteRoot);
            Require(charts.Length > 0 && (int)index["charts"]! == changedCharts.Length, "Incomplete player chart index");
            Require(models.Length > 0 && (int)index["models"]! == changedModels.Length, "Incomplete player model index");
            if (skipStories)
            {
                VerifyNoRawPlayerApk(ChartSiteRoot, international.Sha256, japan.Sha256);
                return new
                {
                    path = ChartSiteRoot,
                    charts = charts.Length,
                    models = models.Length,
                    item_inputs = plan.Inputs,
                    reused_items = plan.Reused.Order(StringComparer.Ordinal).ToArray(),
                    story_count = 0,
                    story_models = 0,
                    apk_sha256 = international.Sha256,
                    jp_apk_sha256 = japan.Sha256
                };
            }
            var (storyDocuments, _) = await BuildProductionStoryDocuments(sources, storyPlans, international, japan, token);
            var japanStoryModels = await BuildProductionJpStoryModels(storyDocuments, japan, token);
            var stories = WriteProductionStories(ChartSiteRoot, storyDocuments, models, japanStoryModels);
            VerifyNoRawPlayerApk(ChartSiteRoot, international.Sha256, japan.Sha256);
            Console.Error.WriteLine($"[player] story index {stories.StoryCount} stories, {stories.StoryModels} model references");
            return new
            {
                path = ChartSiteRoot,
                charts = charts.Length,
                models = models.Length,
                story_count = stories.StoryCount,
                story_models = stories.StoryModels,
                apk_sha256 = international.Sha256,
                jp_apk_sha256 = japan.Sha256
            };
        }
        finally { chartGate.Release(); }
    }
}
