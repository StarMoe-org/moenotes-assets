using System.Security.Cryptography;
using System.Text;
using System.Text.Json;
using System.Text.Json.Nodes;
using Xunit;
using static MoenotesAssets.AssetService;
namespace MoenotesAssets.Tests;

public sealed partial class ProductionPlayerTests
{
    private static Dictionary<(string Region, string Locale), Snapshot> Pinned() =>
        new[] { ("jp", "ja"), ("kr", "ko"), ("en", "en"), ("tw", "zh-Hans"), ("tw", "zh-Hant") }
            .ToDictionary(s => s, s => new Snapshot(s.Item2, "digest", s.Item1, s.Item2, "main", "https://cdn.example.invalid", "hash", 1));

    [Fact]
    public void RequiresAllFivePinnedScopesAndUsesStablePriority()
    {
        var pinned = Pinned();
        Assert.Equal(new[] { "zh-Hant", "zh-Hans", "en", "ko", "ja" }, ProductionSnapshots(pinned).Select(s => s.Locale));
        foreach (var scope in pinned.Keys)
        {
            var incomplete = Pinned();
            incomplete.Remove(scope);
            Assert.Contains(scope.Locale, Assert.Throws<InvalidDataException>(() => ProductionSnapshots(incomplete)).Message);
        }
        pinned[("tw", "zh-Hans")] = pinned[("tw", "zh-Hant")];
        Assert.Throws<InvalidDataException>(() => ProductionSnapshots(pinned));
    }

    private static Dictionary<string, JsonArray> Master() => new()
    {
        ["MasterLiveMusic"] = [new JsonObject { ["_id"] = 1, ["_easyID"] = 10, ["_hardID"] = 11, ["_expertID"] = 12,
            ["_vocalCharacterIDs"] = new JsonArray(5), ["_musicSoundID"] = 7, ["_jacketAssetName"] = "pic" }],
        ["MasterLiveMusicScore"] = new JsonArray([.. new[] { 10, 11, 12 }.Select(i => (JsonNode)new JsonObject
            { ["_id"] = i, ["_musicScoreTextFileName"] = $"score{i}", ["_fullComboCount"] = 42 })]),
        ["MasterSound"] = [new JsonObject { ["_id"] = 7, ["_soundCueSheetID"] = 8, ["_cueName"] = "cue" }],
        ["MasterSoundCueSheet"] = [new JsonObject { ["_id"] = 8, ["_cueSheetName"] = "sheet" }],
        ["MasterCharacter"] = [new JsonObject { ["_id"] = 5, ["_bandID"] = 1 }],
        ["MasterBand"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterText"] = [new JsonObject { ["_id"] = "title", ["_japanese"] = "title", ["_english"] = "title" }],
        ["MasterCharacterCostume"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterAdv"] = [new JsonObject { ["_id"] = 1, ["_advEpisodeAsset"] = "episode", ["_titleTextID"] = "title" }],
        ["MasterAdvChat"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterCharacterFriendship"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterHomeSpot"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterStoryChapter"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterStoryEpisode"] = [new JsonObject { ["_id"] = 1, ["_advID"] = 1 }],
        ["MasterStoryFriendshipEpisode"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterStoryHomeSpotTapTalkEpisode"] = [new JsonObject { ["_id"] = 1 }],
        ["MasterStoryLiveResultEpisode"] = [new JsonObject { ["_id"] = 1 }],
    };

    private static ChartSource[] Sources() => [.. ProductionSnapshots(Pinned()).Select(snapshot =>
    {
        var catalog = new Catalog();
        foreach (var key in new[] { "Image/Jacket/pic", "Cri/Sound/sheet", "Live/MusicScore/score10", $"Character/Live2D/{snapshot.Region}/shared/model/shared" })
            catalog.Keys.Add(key, [1]);
        if (snapshot.Locale == "zh-Hans") catalog.Keys.Add("Live/MusicScore/score11", [2]);
        if (snapshot.Region == "jp") catalog.Keys.Add("Live/MusicScore/score12", [3]);
        var id = snapshot.Locale.Replace('-', '_').ToLowerInvariant();
        catalog.Keys.Add($"Character/Live2D/group/{id}/model/{id}", [4]);
        return new ChartSource(snapshot.Region, snapshot, catalog, Master());
    })];

    private static ChartSource StorySource(string region, string locale, long advId = 1)
    {
        var snapshot = Pinned()[(region, locale)];
        var master = Master();
        var asset = "episode" + advId;
        master["MasterAdv"] = [new JsonObject { ["_id"] = advId, ["_advEpisodeAsset"] = asset, ["_titleTextID"] = "title" }];
        var catalog = new Catalog();
        const uint bundleId = 100;
        catalog.Locations.Add(bundleId, new Location(bundleId, "fixture.bundle", "https://cdn.example.invalid/fixture.bundle", Catalog.Plain,
            "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource", [], new BundleOptions(new string('a', 32), "fixture.bundle", 0, 128)));
        uint next = 1;
        void Add(string key, string internalId, string type)
        {
            var id = next++;
            catalog.Keys.Add(key, [id]);
            catalog.Locations.Add(id, new Location(id, key, internalId, "UnityEngine.ResourceManagement.ResourceProviders.BundledAssetProvider", type, [bundleId], null));
        }
        var episodeKey = $"Adv/Episode/{asset}/{asset}";
        Add(episodeKey, "Assets/" + asset, "UnityEngine.MonoBehaviour");
        Add(episodeKey + "-Text", "Assets/" + asset + "-Text", "UnityEngine.TextAsset");
        Add(episodeKey + "-Sound", "Assets/" + asset + "-Sound", "UnityEngine.TextAsset");
        Add(episodeKey + "-SoundCueSheet", "Assets/" + asset + "-SoundCueSheet", "UnityEngine.TextAsset");
        Add(episodeKey + "-Video", "Assets/" + asset + "-Video", "UnityEngine.TextAsset");
        return new ChartSource(region, snapshot, catalog, master);
    }

    private static PlayerStoryDocument StoryDocument(PlayerStoryPlan plan)
    {
        var commands = new[] { new PyObject { ["i"] = 0L, ["cmd"] = "Talk", ["raw"] = 2L, ["AdvTextID"] = 9L } };
        var text = new PyObject
        {
            ["9"] = new PyObject { ["japanese"] = "本文", ["english"] = "Text", ["traditionalChinese"] = "繁體", ["simplifiedChinese"] = "简体", ["korean"] = "한국어" }
        };
        var episode = new AdvStory.Episode(plan.AdvId, plan.Asset, commands, text, new PyObject(), new PyObject(), new PyObject(), [],
            new PyObject { ["_id"] = plan.AdvId, ["_advEpisodeAsset"] = plan.Asset, ["_titleTextID"] = "title", ["_playbackMode"] = 0L },
            new PyObject { ["_japanese"] = "Story", ["_english"] = "Story" });
        return new(plan, episode, null, RuntimeDocuments(episode));
    }

    [Fact]
    public void SelectsCompleteChartSourcesAndRejectsAnUnresolvableBinding()
    {
        var sources = Sources();
        var charts = ProductionCharts(sources);
        Assert.Equal(new[] { "zh-Hant", "zh-Hans", "ja" }, charts.Select(c => c.Source.Snapshot.Locale));
        Assert.Equal(new[] { "tw", "en", "kr", "jp" }, charts[0].Regions);
        Assert.Equal(new[] { "jp" }, charts[2].Regions);
        // No JP jacket: the score cannot be combined with another region's jacket.
        sources[^1].Catalog.Keys.Remove("Image/Jacket/pic");
        Assert.Contains("jp/ja", Assert.Throws<InvalidDataException>(() => ProductionCharts(sources)).Message);
        sources[^1].Catalog.Keys.Add("Image/Jacket/pic", [1]);
        sources[^1].Catalog.Keys.Remove("Live/MusicScore/score12");
        Assert.Contains("1_expert", Assert.Throws<InvalidDataException>(() => ProductionCharts(sources)).Message);
        sources[0].Master["MasterLiveMusic"][0]!["_normalID"] = 999;
        Assert.Contains("MasterLiveMusicScore 999", Assert.Throws<InvalidDataException>(() => ProductionCharts(sources)).Message);
    }

    [Fact]
    public async Task LocalMasterRequiresEveryChartModelAndStoryTableInEachRegion()
    {
        using var dir = new TempDirectory();
        var path = Directory.CreateDirectory(Path.Combine(dir.Path, "kr")).FullName;
        var names = new JsonArray();
        foreach (var (name, rows) in Master())
        {
            var bytes = JsonSerializer.SerializeToUtf8Bytes(name == "MasterText" ? rows : (JsonNode)new JsonObject { ["_allData"] = rows });
            File.WriteAllBytes(Path.Combine(path, name + ".json"), bytes);
            names.Add(new JsonObject { ["name"] = name + ".json", ["hash"] = Convert.ToHexStringLower(SHA256.HashData(bytes)) });
        }
        File.WriteAllText(Path.Combine(path, "MasterManifest.json"), new JsonObject { ["version"] = "master-kr", ["files"] = names }.ToJsonString());
        File.WriteAllText(Path.Combine(dir.Path, "current_version.json"), new JsonObject
        {
            ["schema_version"] = 1,
            ["regions"] = new JsonObject { ["kr"] = new JsonObject { ["version"] = "master-kr", ["resource_version"] = "1.3.0.200", ["data_path"] = "kr" } }
        }.ToJsonString());
        var tables = await ProductionMaster(dir.Path, "kr", CancellationToken.None);
        Assert.Equal(17, tables.Count);
        Assert.Equal(3, ChartMaster.Charts(tables).Count);
        var chatPath = Path.Combine(path, "MasterAdvChat.json");
        var chatBytes = File.ReadAllBytes(chatPath);
        File.Delete(chatPath);
        var storyError = await Assert.ThrowsAsync<InvalidDataException>(() => ProductionMaster(dir.Path, "kr", CancellationToken.None));
        Assert.Contains("kr/MasterAdvChat", storyError.Message);
        var withoutStories = await ProductionMaster(dir.Path, "kr", CancellationToken.None, skipStories: true);
        Assert.Equal(8, withoutStories.Count);
        Assert.DoesNotContain("MasterAdv", withoutStories.Keys);
        Assert.Equal(3, ChartMaster.Charts(withoutStories).Count);
        File.WriteAllBytes(chatPath, chatBytes);
        File.Delete(Path.Combine(path, "MasterCharacterCostume.json"));
        var error = await Assert.ThrowsAsync<InvalidDataException>(() => ProductionMaster(dir.Path, "kr", CancellationToken.None));
        Assert.Contains("kr/MasterCharacterCostume", error.Message);
        await Assert.ThrowsAsync<InvalidDataException>(() => ProductionMaster(dir.Path, "jp", CancellationToken.None));
    }

    [Fact]
    public async Task LocalMasterAcceptsUpstreamBinIndexedManifestWithVerifiedManifestHash()
    {
        using var dir = new TempDirectory();
        var path = Directory.CreateDirectory(Path.Combine(dir.Path, "hk-tw-mo")).FullName;
        var names = new JsonArray();
        foreach (var (name, rows) in Master())
        {
            var bytes = JsonSerializer.SerializeToUtf8Bytes(name == "MasterText" ? rows : (JsonNode)new JsonObject { ["_allData"] = rows });
            File.WriteAllBytes(Path.Combine(path, name + ".json"), bytes);
            // Real moenotes-masterdata manifests record the upstream .bin SHA-256 alongside decoded .json files.
            names.Add(new JsonObject { ["name"] = name + ".bin", ["hash"] = new string('a', 64), ["size"] = 128 });
        }
        var manifestBytes = JsonSerializer.SerializeToUtf8Bytes(new JsonObject { ["version"] = "master-tw", ["files"] = names });
        File.WriteAllBytes(Path.Combine(path, "MasterManifest.json"), manifestBytes);
        var manifestSha = Convert.ToHexStringLower(SHA256.HashData(manifestBytes));
        File.WriteAllText(Path.Combine(dir.Path, "current_version.json"), new JsonObject
        {
            ["schema_version"] = 1,
            ["regions"] = new JsonObject
            {
                ["hk-tw-mo"] = new JsonObject
                {
                    ["version"] = "master-tw",
                    ["resource_version"] = "1.3.0.200",
                    ["data_path"] = "hk-tw-mo",
                    ["manifest_sha256"] = manifestSha
                }
            }
        }.ToJsonString());
        var tables = await ProductionMaster(dir.Path, "tw", CancellationToken.None, skipStories: true);
        Assert.Equal(8, tables.Count);
        Assert.Equal(3, ChartMaster.Charts(tables).Count);
    }

    private static PlayerApk WriteApkData(string path, char digest)
    {
        Directory.CreateDirectory(Path.Combine(path, "shaders"));
        File.WriteAllText(Path.Combine(path, "shaders", "mask.json"), "{}");
        File.WriteAllText(Path.Combine(path, ApkData.Manifest), $$"""
            {"format":1,"apk":{"sha256":"{{new string(digest, 64)}}","bytes":12,"unityVersion":"test"},
             "scripts":{"file":"test","classes":[[1,"test","ns","class"]]},"resources":{},
             "shaders":[{"name":"mask","parsed":"mask.json","source":"test","variants":[]}]}
            """);
        return ProductionApk(path);
    }

    [Fact]
    public void StoryRegionsFilterScopesSnapshotsAndSelectedStories()
    {
        Assert.Equal(5, StoryPlayerScopes(null).Length);
        Assert.Equal(new[] { ("jp", "ja") }, StoryPlayerScopes(["jp"]));
        Assert.Equal(new[] { ("tw", "zh-Hant"), ("tw", "zh-Hans") }, StoryPlayerScopes(["tw"]));
        Assert.Throws<InvalidDataException>(() => StoryPlayerScopes([]));
        Assert.Throws<InvalidDataException>(() => StoryPlayerScopes(["xx"]));
        Assert.Throws<InvalidDataException>(() => StoryPlayerScopes(["jp", "jp"]));

        var pinned = Pinned();
        Assert.Equal("ja", Assert.Single(ProductionSnapshots(pinned, ["jp"])).Locale);
        var jpOnly = new Dictionary<(string Region, string Locale), Snapshot> { [("jp", "ja")] = pinned[("jp", "ja")] };
        Assert.Equal("jp", Assert.Single(ProductionSnapshots(jpOnly, ["jp"])).Region);
        Assert.Throws<InvalidDataException>(() => ProductionSnapshots(jpOnly, ["jp", "tw"]));

        var sources = new[]
        {
            StorySource("tw", "zh-Hant", 101), StorySource("tw", "zh-Hans", 102),
            StorySource("en", "en", 103), StorySource("jp", "ja", 201),
        };
        Assert.Equal(4, SelectProductionStories(sources, null, null, null).Plans.Length);
        var jpBatch = SelectProductionStories(sources, null, null, null, ["jp"]);
        Assert.Equal(201, Assert.Single(jpBatch.Plans).AdvId);
        Assert.Equal(new long[] { 201 }, jpBatch.SelectedIds);
        Assert.All(ProductionStories(sources, ["jp"]), plan => Assert.Equal("jp", plan.Source.Region));

        var wire = Json.Read<SourceRequest>("{\"action\":\"player\",\"stories_only\":true,\"story_regions\":[\"jp\"]}");
        Assert.True(wire.StoriesOnly);
        Assert.Equal(new[] { "jp" }, wire.StoryRegions);
    }

    [Fact]
    public void ProductionStoryPlanRejectsAMissingEpisodeShardAndReferencedTextRowsFailClosed()
    {
        var source = StorySource("tw", "zh-Hant");
        var plan = Assert.Single(ProductionStories([source]));
        Assert.Equal("Assets/episode1-Text", plan.ShardInternals["text"]);
        Assert.Equal("Assets/episode1-Sound", plan.ShardInternals["sound"]);

        source.Catalog.Keys.Remove(plan.Key);
        Assert.Contains("Missing story episode shard", Assert.Throws<InvalidDataException>(() => ProductionStories([source])).Message);

        var document = StoryDocument(plan).Episode.Document();
        document["text"] = new PyObject();
        var parsed = UnityTree.Obj(PyJson.Parse(AdvStory.CanonicalJson(document)));
        Assert.Contains("missing referenced text shard row 9", Assert.Throws<InvalidDataException>(() => ValidatePlayerStoryDocument(parsed)).Message);

        var missingResource = StoryDocument(plan).Episode with
        {
            Resources = [new AdvStory.Resource("stage", "Adv/Stage/scene", false)]
        };
        var missingDocument = UnityTree.Obj(PyJson.Parse(AdvStory.CanonicalJson(missingResource.Document())));
        Assert.Contains("resource closure is missing", Assert.Throws<InvalidDataException>(() => ValidatePlayerStoryDocument(missingDocument)).Message);
        var presentResource = missingResource with { Resources = [new AdvStory.Resource("stage", "Adv/Stage/scene", true)] };
        var presentDocument = UnityTree.Obj(PyJson.Parse(AdvStory.CanonicalJson(presentResource.Document())));
        Assert.Contains("no complete export", Assert.Throws<InvalidDataException>(() => ValidatePlayerStoryDocument(presentDocument)).Message);
    }

    [Fact]
    public void ProductionStoryPlanExcludesApkProvidedRuntimeBundlesFromDownloads()
    {
        var source = StorySource("tw", "zh-Hant");
        const uint monoId = 101;
        const uint tmpShaderId = 102;
        source.Catalog.Locations.Add(monoId, new Location(
            monoId,
            "shared_monoscripts.bundle",
            Catalog.AddressablesRuntimePath + "Android/shared_monoscripts.bundle",
            Catalog.Crypt,
            "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource",
            [],
            new BundleOptions(new string('b', 32), "shared_monoscripts.bundle", 0, 128)));
        source.Catalog.Locations.Add(tmpShaderId, new Location(
            tmpShaderId,
            "embthirdparty_assets_embthirdparty_textmeshpro_shaders_tmp_sdf-mobile.bundle",
            Catalog.AddressablesRuntimePath + "Android/embthirdparty_assets_embthirdparty_textmeshpro_shaders_tmp_sdf-mobile.bundle",
            Catalog.Crypt,
            "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource",
            [],
            new BundleOptions(new string('c', 32), "embthirdparty_assets_embthirdparty_textmeshpro_shaders_tmp_sdf-mobile.bundle", 0, 128)));
        source.Catalog.Locations[1].Dependencies.Add(monoId);
        source.Catalog.Locations[1].Dependencies.Add(tmpShaderId);

        var plan = Assert.Single(ProductionStories([source]));
        Assert.DoesNotContain(plan.Locations, location => location.Id == monoId);
        Assert.DoesNotContain(plan.Locations, location => location.Id == tmpShaderId);
        Assert.Contains(plan.Locations, location => location.Id == 100);
    }

    [Fact]
    public void ProductionStoryRejectsMissingRuntimeProducerOutput()
    {
        using var dir = new TempDirectory();
        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant")]));
        var document = StoryDocument(plan) with { Runtime = null };
        var error = Assert.Throws<InvalidDataException>(() => WriteProductionStories(dir.Path, [document], []));
        Assert.Contains("no C# runtime producer output", error.Message);
    }

    [Fact]
    public void StorySelectionSkipsExactIdsAndDefersUnavailableShards()
    {
        var source = StorySource("tw", "zh-Hant");
        var batch = SelectProductionStories([source], [1], null, null);
        Assert.Equal(new long[] { 1 }, batch.SelectedIds);
        Assert.Single(batch.Plans);
        Assert.Empty(batch.DeferredIds);
        Assert.Contains("Unknown story id 9", Assert.Throws<InvalidDataException>(() =>
            SelectProductionStories([source], [9], null, null)).Message);
        var skipped = SelectProductionStories([source], null, [1], 5);
        Assert.Empty(skipped.Plans);
        Assert.Empty(skipped.SelectedIds);
        source.Catalog.Keys.Remove("Adv/Episode/episode1/episode1");
        var deferred = SelectProductionStories([source], null, null, 5);
        Assert.Empty(deferred.Plans);
        Assert.Equal(new long[] { 1 }, deferred.DeferredIds);
        Assert.Contains("Missing story episode shard", Assert.Throws<InvalidDataException>(() =>
            SelectProductionStories([source], [1], null, null)).Message);
    }

    [Fact]
    public void OverlayStoriesAreDeferredByDefaultAndOnlyBuiltOnExplicitOptIn()
    {
        var source = StorySource("tw", "zh-Hant", 1);
        source.Master["MasterAdv"][0]!["_playbackMode"] = 0;
        source.Master["MasterAdv"].Add(new JsonObject
        {
            ["_id"] = 2L,
            ["_advEpisodeAsset"] = "episode2",
            ["_titleTextID"] = "title",
            ["_playbackMode"] = 1L,
        });
        uint next = 500;
        foreach (var suffix in new[] { "", "-Text", "-Sound", "-SoundCueSheet", "-Video" })
        {
            var key = $"Adv/Episode/episode2/episode2{suffix}";
            var locationId = next++;
            source.Catalog.Keys.Add(key, [locationId]);
            source.Catalog.Locations.Add(locationId, new Location(locationId, key, "Assets/episode2" + suffix,
                "UnityEngine.ResourceManagement.ResourceProviders.BundledAssetProvider",
                suffix == "" ? "UnityEngine.MonoBehaviour" : "UnityEngine.TextAsset", [100], null));
        }

        var previous = Environment.GetEnvironmentVariable("MOENOTES_STORY_OVERLAY_ENABLED");
        try
        {
            Environment.SetEnvironmentVariable("MOENOTES_STORY_OVERLAY_ENABLED", null);
            var batch = SelectProductionStories([source], null, null, null);
            Assert.Equal(new long[] { 1 }, batch.SelectedIds);
            Assert.Equal(new long[] { 2 }, batch.DeferredIds);
            Assert.All(batch.Plans, plan => Assert.Equal(1, plan.AdvId));
            Assert.All(ProductionStories([source]), plan => Assert.Equal(1, plan.AdvId));

            using var dir = new TempDirectory();
            var documents = batch.Plans.Select(StoryDocument).ToArray();
            WriteProductionStories(dir.Path, documents, []);
            Assert.True(File.Exists(Path.Combine(dir.Path, "stories", "1.json")));
            Assert.False(File.Exists(Path.Combine(dir.Path, "stories", "2.json")));
            var index = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories.json")))!;
            Assert.Single(index["stories"]!.AsArray());

            // An exact storyIds selection is an explicit request and bypasses the deferred filter.
            var explicitBatch = SelectProductionStories([source], [2], null, null);
            Assert.Equal(new long[] { 2 }, explicitBatch.SelectedIds);
            Assert.Single(explicitBatch.Plans);

            Environment.SetEnvironmentVariable("MOENOTES_STORY_OVERLAY_ENABLED", "1");
            var enabled = SelectProductionStories([source], null, null, null);
            Assert.Equal(new long[] { 1, 2 }, enabled.SelectedIds);
            Assert.Empty(enabled.DeferredIds);
        }
        finally { Environment.SetEnvironmentVariable("MOENOTES_STORY_OVERLAY_ENABLED", previous); }
    }

    [Fact]
    public void ProductionStoriesWriteContentAddressedEpisodesAndDeterministicIndex()
    {
        using var dir = new TempDirectory();
        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant")]));
        var result = WriteProductionStories(dir.Path, [StoryDocument(plan)], []);

        Assert.Equal(new PlayerStorySiteResult(1, 0), result);
        var index = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories.json")))!;
        Assert.Equal("ournotes.stories/1", (string?)index["format"]);
        Assert.Equal("stories/1.json", (string?)index["stories"]![0]!["manifest"]);
        var manifest = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories", "1.json")))!;
        Assert.Equal(5, manifest["languages"]!.AsObject().Count);
        var episode = manifest["files"]!["story/1.json"]!;
        var asset = (string)episode["asset"]!;
        Assert.StartsWith("assets/", asset);
        Assert.True(File.Exists(Path.Combine(dir.Path, asset.Replace('/', Path.DirectorySeparatorChar))));
        Assert.True(manifest["files"]!["episode.json"] != null);
        Assert.True(manifest["files"]!["scene.json"] != null);
        Assert.True(manifest["files"]!["ui/ui.json"] != null);
        foreach (var locale in new[] { "ja", "en", "zh-Hant", "zh-Hans", "ko" })
        {
            Assert.True(manifest["languages"]![locale]!["files"]!["ui/fonts.json"] != null);
            Assert.True(manifest["languages"]![locale]!["files"]!["ui/languages.json"] != null);
        }
        var storyEntry = manifest["files"]!["story.json"]!;
        var storyPath = (string)storyEntry["asset"]!;
        var writer = new AdvStory.SiteWriter(dir.Path);
        var runtimeStory = JsonNode.Parse(writer.Read(UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(storyEntry.ToJsonString())))))!;
        Assert.Equal("episode.json", (string?)runtimeStory["episode"]);
        Assert.Equal("scene.json", (string?)runtimeStory["scene"]);
        Assert.Equal("ui/ui.json", (string?)runtimeStory["ui"]);
        var englishAsset = (string)manifest["languages"]!["en"]!["files"]!["text.json"]!["asset"]!;
        var english = JsonNode.Parse(writer.Read(UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(manifest["languages"]!["en"]!["files"]!["text.json"]!.ToJsonString())))))!;
        Assert.Equal("en", (string?)english["language"]);
        Assert.Equal("zh-Hant", (string?)english["sourceLocale"]);
        Assert.Equal("Text", (string?)english["text"]!["9"]);
    }

    [Fact]
    public void ProductionStoryPublishesPresentStageResourceAsContentAddressedDescriptor()
    {
        using var dir = new TempDirectory();
        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant")]));
        var document = StoryDocument(plan);
        var resource = new AdvStory.Resource("stage", "Adv/Stage/scene/main", true);
        var episode = document.Episode with { Resources = [resource], Commands = [new PyObject { ["i"] = 0L, ["cmd"] = "Stage", ["raw"] = 25L, ["TargetAssetName"] = "scene/main" }] };
        var pngBytes = FixturePng();
        var pngName = $"assets/{Convert.ToHexStringLower(SHA256.HashData(pngBytes))}.png";
        var stage = Prefab(resource.Address, TestNode("main", new PyObject { ["class"] = "AdvStage", ["texture"] = pngName }));
        var bytes = AdvStory.CanonicalJson(stage);
        var artifact = new Artifact("prefab.json", "main-stage", "application/json", bytes.LongLength,
            Convert.ToHexStringLower(SHA256.HashData(bytes)), new { source = "synthetic" });
        var exported = new PlayerStoryResourceExport(resource, [new(artifact, bytes), TestArtifact(pngName, pngBytes, "image/png")]);
        var runtime = document.Runtime!;
        UnityTree.Obj(runtime.Scene["stages"])["scene/main"] = stage;
        runtime = runtime with { Prefabs = [.. runtime.Prefabs, new(resource.Address, stage, exported.Artifacts)] };
        var result = WriteProductionStories(dir.Path, [document with { Episode = episode, Runtime = runtime, ResourceExports = [exported] }], []);

        Assert.Equal(new PlayerStorySiteResult(1, 0), result);
        var manifest = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories", "1.json")))!;
        var files = manifest["files"]!.AsObject();
        var descriptorPair = Assert.Single(files, pair => pair.Key.StartsWith("resources/stage/", StringComparison.Ordinal));
        var descriptorAsset = (string)descriptorPair.Value!["asset"]!;
        var descriptor = JsonNode.Parse(new AdvStory.SiteWriter(dir.Path).Read(
            UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(descriptorPair.Value!.ToJsonString())))))!;
        Assert.Equal(resource.Address, (string?)descriptor["address"]);
        Assert.Equal("stage", (string?)descriptor["kind"]);
        var artifactRow = descriptor["artifacts"]![0]!;
        Assert.Equal("main-stage", (string?)artifactRow["label"]);
        Assert.Equal("application/json", (string?)artifactRow["mime"]);
        Assert.Equal(bytes.LongLength, (long)artifactRow["bytes"]!);
        Assert.Equal(artifact.Sha256, (string?)artifactRow["sha256"]);
        var content = (string)artifactRow["asset"]!;
        Assert.StartsWith("assets/", content);
        Assert.True(File.Exists(Path.Combine(dir.Path, content.Replace('/', Path.DirectorySeparatorChar))));
        var pngRow = descriptor["artifacts"]![1]!;
        Assert.Equal(pngName, (string?)pngRow["name"]);
        Assert.Equal(pngName, (string?)pngRow["asset"]);
        Assert.DoesNotContain("https://", descriptor.ToJsonString(), StringComparison.OrdinalIgnoreCase);
        VerifyNoRawPlayerApk(dir.Path);
    }

    [Fact]
    public void ProductionStoryRejectsMissingAndUnexportablePresentResources()
    {
        using var dir = new TempDirectory();
        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant")]));
        var document = StoryDocument(plan);
        var missing = document.Episode with { Resources = [new AdvStory.Resource("stage", "Adv/Stage/scene", false)] };
        Assert.Contains("resource closure is missing", Assert.Throws<InvalidDataException>(() =>
            ValidatePlayerStoryDocument(missing, [])).Message);

        var present = document.Episode with { Resources = [new AdvStory.Resource("stage", "Adv/Stage/scene", true)] };
        var unsupportedDocument = document with { Episode = present };
        Assert.Contains("no complete export", Assert.Throws<InvalidDataException>(() =>
            WriteProductionStories(dir.Path, [unsupportedDocument], [])).Message);
        var emptyExport = new PlayerStoryResourceExport(present.Resources[0], []);
        Assert.Contains("no complete export", Assert.Throws<InvalidDataException>(() =>
            WriteProductionStories(dir.Path, [unsupportedDocument with { ResourceExports = [emptyExport] }], [])).Message);
    }

    [Fact]
    public async Task ProductionStoryAudioWritesAllCueSheetsAndSilencesShardCuesAbsentFromAcb()
    {
        var config = new Config();
        using var dir = new TempDirectory();
        using var audioDir = new TempDirectory();

        static PyObject CopyRow(PyObject source)
        {
            var copy = new PyObject();
            foreach (var (key, value) in source) copy[key] = value;
            return copy;
        }

        async Task<PlayerStoryResourceExport> AudioExport(string sheet, params (string[] Cues, int Freq)[] specs)
        {
            var artifacts = new List<PlayerStoryArtifact>();
            for (var i = 0; i < specs.Length; i++)
            {
                var (cueNames, freq) = specs[i];
                var path = Path.Combine(audioDir.Path, $"{sheet}-{i}.m4a");
                await Processes.Run(config.Ffmpeg, ["-nostdin", "-hide_banner", "-v", "error", "-xerror", "-y",
                    "-f", "lavfi", "-i", $"sine=frequency={freq}:sample_rate=48000:duration=0.5",
                    "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", path], CancellationToken.None);
                var probe = await CriMedia.Probe(config, path, CancellationToken.None);
                var bytes = await File.ReadAllBytesAsync(path);
                var metadata = new { cues = cueNames.Select((name, index) => new { id = (long)index, name }), probe };
                var artifact = new Artifact($"{i:D5}.m4a", cueNames[0], "audio/mp4", bytes.LongLength,
                    Convert.ToHexStringLower(SHA256.HashData(bytes)), JsonSerializer.SerializeToElement(metadata, Json.Options));
                artifacts.Add(new PlayerStoryArtifact(artifact, bytes));
            }
            return new PlayerStoryResourceExport(new AdvStory.Resource("audio", "Cri/Sound/" + sheet, true), [.. artifacts]);
        }

        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant", 10014)]));
        var seed = StoryDocument(plan);
        var voiceSheet = "adv_voice_mygo_001_1_15";
        var cueSheets = new PyObject
        {
            ["21"] = new PyObject { ["_id"] = 21L, ["_cueSheetName"] = voiceSheet },
            ["22"] = new PyObject { ["_id"] = 22L, ["_cueSheetName"] = "se_common_unused" }
        };
        var sounds = new PyObject
        {
            ["11"] = new PyObject { ["_id"] = 11L, ["_soundCueSheetID"] = 21L, ["_cueName"] = voiceSheet + "_035" },
            ["12"] = new PyObject { ["_id"] = 12L, ["_soundCueSheetID"] = 21L, ["_cueName"] = voiceSheet + "_036" },
            ["13"] = new PyObject { ["_id"] = 13L, ["_soundCueSheetID"] = 21L, ["_cueName"] = voiceSheet + "_099" }
        };
        var command = new PyObject();
        foreach (var (key, value) in seed.Episode.Commands[0]) command[key] = value;
        command["VoiceIDs"] = new List<object?> { 12L };
        var episode = seed.Episode with
        {
            Commands = [command],
            Sounds = sounds,
            Cuesheets = cueSheets,
            Resources = []
        };
        episode = AddStoryAudioResources(episode, key => key.StartsWith("Cri/Sound/", StringComparison.Ordinal));
        Assert.Equal(2, episode.Resources.Count(r => r.Kind == "audio"));

        var badSheetSound = CopyRow(sounds);
        badSheetSound["12"] = new PyObject { ["_id"] = 12L, ["_soundCueSheetID"] = 99L, ["_cueName"] = voiceSheet + "_036" };
        Assert.Throws<InvalidDataException>(() => AddStoryAudioResources(episode with { Sounds = badSheetSound }, _ => true));
        var unsafeCueSound = CopyRow(sounds);
        unsafeCueSound["12"] = new PyObject { ["_id"] = 12L, ["_soundCueSheetID"] = 21L, ["_cueName"] = "../escape" };
        Assert.Throws<InvalidDataException>(() => AddStoryAudioResources(episode with { Sounds = unsafeCueSound }, _ => true));
        var duplicateSheetNames = CopyRow(cueSheets);
        duplicateSheetNames["23"] = new PyObject { ["_id"] = 23L, ["_cueSheetName"] = voiceSheet };
        Assert.Throws<InvalidDataException>(() => AddStoryAudioResources(episode with { Cuesheets = duplicateSheetNames }, _ => true));

        var export1 = await AudioExport(voiceSheet, (new[] { voiceSheet + "_035" }, 440), (new[] { voiceSheet + "_extra" }, 660));
        var export2 = await AudioExport("se_common_unused", (new[] { "se_common_test" }, 330));
        ValidatePlayerStoryDocument(episode, [export1, export2]);
        var document = seed with { Episode = episode, Runtime = RuntimeDocuments(episode), ResourceExports = [export1, export2] };
        var result = WriteProductionStories(dir.Path, [document], []);
        Assert.Equal(new PlayerStorySiteResult(1, 0), result);

        var writer = new AdvStory.SiteWriter(dir.Path);
        var manifest = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories", "10014.json")))!.AsObject();
        var files = manifest["files"]!.AsObject();
        byte[] ReadCommon(string logical) => writer.Read(UnityTree.Obj(PyJson.Parse(Encoding.UTF8.GetBytes(files[logical]!.ToJsonString()))));
        var story = UnityTree.Obj(PyJson.Parse(ReadCommon("story.json")));
        var storyAudio = UnityTree.Obj(story["audio"]);
        Assert.Equal(2, storyAudio.Count);
        Assert.Equal("audio/" + voiceSheet, storyAudio[voiceSheet]);
        Assert.Equal("audio/se_common_unused", storyAudio["se_common_unused"]);
        Assert.True(manifest["audio"]!.GetValue<bool>());

        var cues = UnityTree.Obj(PyJson.Parse(ReadCommon($"audio/{voiceSheet}/cues.json")));
        Assert.Equal(2, cues.Count);
        Assert.True(cues.ContainsKey(voiceSheet + "_035"));
        Assert.True(cues.ContainsKey(voiceSheet + "_extra"));
        Assert.False(cues.ContainsKey(voiceSheet + "_036"));
        Assert.False(cues.ContainsKey(voiceSheet + "_099"));
        foreach (var cue in new[] { voiceSheet + "_035", voiceSheet + "_extra" })
        {
            Assert.Equal(cue + ".m4a", (string)UnityTree.Obj(cues[cue])["file"]!);
            Assert.True(files.ContainsKey($"audio/{voiceSheet}/{cue}.m4a"));
            Assert.True(ReadCommon($"audio/{voiceSheet}/{cue}.m4a").Length > 100);
        }
        var unusedCues = UnityTree.Obj(PyJson.Parse(ReadCommon("audio/se_common_unused/cues.json")));
        Assert.True(unusedCues.ContainsKey("se_common_test"));

        if (Environment.GetEnvironmentVariable("MOENOTES_AUDIO_E2E_DIR") is { Length: > 0 } keepDir)
        {
            foreach (var file in Directory.GetFiles(dir.Path, "*", SearchOption.AllDirectories))
            {
                var destination = Path.Combine(keepDir, Path.GetRelativePath(dir.Path, file));
                Directory.CreateDirectory(Path.GetDirectoryName(destination)!);
                File.Copy(file, destination, true);
            }
        }
    }

    [Fact]
    public void ProductionStoryCountsCoverAllFivePinnedLocaleDocumentsAndJapaneseRoot()
    {
        using var dir = new TempDirectory();
        var sources = new[]
        {
            StorySource("tw", "zh-Hant"), StorySource("tw", "zh-Hans"), StorySource("en", "en"),
            StorySource("kr", "ko"), StorySource("jp", "ja")
        };
        var plans = ProductionStories(sources);
        Assert.Equal(5, plans.Length);
        var documents = plans.Select(StoryDocument).ToArray();
        var result = WriteProductionStories(dir.Path, documents, []);

        Assert.Equal(new PlayerStorySiteResult(2, 0), result);
        var paths = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories.json")))!["stories"]!.AsArray()
            .Select(row => (string?)row!["manifest"]).Order(StringComparer.Ordinal).ToArray();
        Assert.Equal(new[] { "stories/1.json" }, paths);
        var intlRow = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories.json")))!["stories"]![0]!;
        Assert.Equal("zh-Hant", (string?)intlRow["language"]);
        Assert.Equal(new[] { "ja", "en", "zh-Hant", "zh-Hans", "ko" }, intlRow["languages"]!.AsArray().Select(node => (string?)node));
        Assert.Equal("stories/1.json", (string?)intlRow["manifest"]);
        var jpRoot = Path.Combine(dir.Path, "jp");
        Assert.True(File.Exists(Path.Combine(jpRoot, "charts.json")));
        var jpPaths = JsonNode.Parse(File.ReadAllBytes(Path.Combine(jpRoot, "stories.json")))!["stories"]!.AsArray()
            .Select(row => (string?)row!["manifest"]).ToArray();
        Assert.Equal(new[] { "stories/1.json" }, jpPaths);
        Assert.Equal("jp", (string?)JsonNode.Parse(File.ReadAllBytes(Path.Combine(jpRoot, "stories.json")))!["stories"]![0]!["regions"]![0]);
        Assert.Equal("../", (string?)JsonNode.Parse(File.ReadAllBytes(Path.Combine(jpRoot, "stories/1.json")))!["root"]);
    }

    [Fact]
    public void ModelUnionUsesRegionalApksAndPublishesProvenanceInBothManifestsAndIndex()
    {
        using var dir = new TempDirectory();
        var international = WriteApkData(dir.Path, 'a');
        var japan = WriteApkData(Path.Combine(dir.Path, "jp"), 'b');
        var sources = Sources();
        var models = ProductionModels(sources, international, japan);
        Assert.Equal(new[] { "en", "ja", "ko", "shared", "zh_hans", "zh_hant" }, models.Select(m => m.Id));
        Assert.All(models.Where(m => m.Id != "ja"), item => Assert.Equal(international, item.Apk));
        Assert.Equal(japan, models.Single(item => item.Id == "ja").Apk);
        var shared = models.Single(item => item.Id == "shared");
        Assert.Equal("zh-Hant", shared.Source.Snapshot.Locale);
        Assert.Equal("Character/Live2D/tw/shared/model/shared", shared.Key);
        var site = Path.Combine(dir.Path, "site");
        File.WriteAllText(Path.Combine(dir.Path, Live2DModel.SummaryFile), """{"canvas":{},"textures":[],"nodes":1}""");
        File.WriteAllText(Path.Combine(dir.Path, Live2DModel.Index), "{}");
        ModelSite.Ingest(site, shared.Id, shared.Key, dir.Path, [Live2DModel.Index], null, "inputs");
        RecordModelOrigin(site, shared);
        Assert.Equal(1, (int)ChartSite.WriteIndex(site)["models"]!);
        var manifest = JsonNode.Parse(File.ReadAllText(Path.Combine(site, "models", "shared.json")))!["model"]!;
        var row = JsonNode.Parse(File.ReadAllText(Path.Combine(site, ModelSite.IndexFile)))!["models"]![0]!;
        foreach (var facts in new[] { manifest, row })
        {
            Assert.Equal("tw", (string?)facts["sourceRegion"]);
            Assert.Equal("zh-Hant", (string?)facts["sourceLocale"]);
            Assert.Equal(new[] { "tw", "en", "kr", "jp" }, facts["regions"]!.AsArray().Select(r => (string?)r));
            Assert.Equal(international.Sha256, (string?)facts["apkSha256"]);
        }
        sources[^1].Catalog.Keys.Clear();
        Assert.Contains("jp/ja", Assert.Throws<InvalidDataException>(() => ProductionModels(sources, international, japan)).Message);
        File.Delete(Path.Combine(japan.Directory, "shaders", "mask.json"));
        Assert.Throws<FileNotFoundException>(() => ProductionApk(japan.Directory));
        Assert.Throws<InvalidDataException>(() => WriteApkData(japan.Directory, 'x'));
    }
}
