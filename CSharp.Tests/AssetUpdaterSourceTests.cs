using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using System.Text.Json.Nodes;
using VGAudio.Codecs.CriHca;
using VGAudio.Containers.Hca;
using VGAudio.Formats.Pcm16;
using Xunit;
namespace MoenotesAssets.Tests;

public class AssetUpdaterSourceTests
{
    private const string Prefix = "Live/MusicScore/";
    private const string Missing = Prefix + "missing";
    private static string Plan(string[]? keys, string? prefix = Prefix, string? converter = "text", string? known = null) =>
        Json.Write(new { action = "plan", scope = "assets", region = "tw", locale = "zh-Hans", prefix, converter, keys, known });
    private static string Extract(string key) => Json.Write(new { action = "extract", key });
    private static string CatalogPlan(bool skipStories = false, string? known = null) =>
        Json.Write(new { action = "plan", scope = "catalog", region = "tw", locale = "zh-Hans", skip_stories = skipStories, known });
    private static string Batch(params string[] keys) => Json.Write(new { action = "extract_batch", keys });

    private sealed class Replies : StringWriter
    {
        public List<JsonNode> Messages { get; } = [];
        public override Task WriteLineAsync(string? line)
        {
            var reply = JsonNode.Parse(line!)!;
            CheckFiles(reply);
            if (reply["items"] is JsonArray items)
                foreach (var item in items)
                    if (item?["result"] is { } result) CheckFiles(result);
            Messages.Add(reply);
            return Task.CompletedTask;
        }

        private static void CheckFiles(JsonNode reply)
        {
            if (reply["files"] is JsonArray files)
            {
                foreach (var file in files)
                {
                    var bytes = File.ReadAllBytes((string)file!["path"]!);
                    Assert.Equal(bytes.Length, (int)file["bytes"]!);
                    Assert.Equal(Crypto.Sha256(bytes), (string?)file["sha256"]);
                }
            }
        }
    }

    private static async Task<List<JsonNode>> Run(Config config, params string[] requests)
    {
        using var input = new StringReader(string.Join('\n', requests.Append(Json.Write(new { action = "finish" }))));
        using var output = new Replies();
        await AssetService.SupplyAssets(config, input, output);
        Assert.Equal(requests.Length + 1, output.Messages.Count);
        return output.Messages;
    }

    private static async Task WithCatalog(byte[] catalog, byte[] bundle, Func<Config, Task> test,
        Func<string, Task<IResult>>? getBundle = null)
    {
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        app.MapGet("/metadata", () => Results.Json(new
        {
            regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { resource_version = "v1", server = new { cdnRoot = root } } }
        }));
        app.MapGet("/asset/Android/{file}", async (string file) =>
        {
            if (file.EndsWith(".hash")) return Results.Text(Crypto.Sha256(catalog));
            if (file.EndsWith(".bin")) return Results.Bytes(catalog);
            if (getBundle != null) return await getBundle(file);
            return file == "fixture.bundle" ? Results.Bytes(bundle) : Results.NotFound();
        });
        await app.StartAsync();
        root = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        await test(new Config { Region = "tw", MetadataRegion = "hk-tw-mo", CdnRoot = root, VersionUrl = root + "/metadata", AllowLoopbackHttp = true, MaxKeys = 2 });
    }

    [Fact]
    public Task RejectsInvalidSelectionsBeforeCatalogRefresh() => WithCatalog([], [], async config =>
    {
        var replies = await Run(config, Plan(null), Plan([]), Plan([null!]), Plan([Fixture.Key, Fixture.Key]), Plan([Fixture.Key, Missing, Prefix + "third"]),
            Plan([Fixture.Key], null), Plan([Fixture.Key], ""), Plan([Fixture.Key], "Live"), Plan([Fixture.Key], "live/"), Plan([Fixture.Key], "Live/Music/"),
            Plan(["/Live/test"], "/Live/"), Plan(["Live/../test"], "Live/../"), Plan([Prefix]), Plan([Prefix + "../test"]), Plan([Prefix + "a\\b"]),
            Plan([Prefix + "/test"]), Plan([Prefix + "*"]), Plan([Fixture.Key], converter: null), Plan([Fixture.Key], converter: "unknown"));
        Assert.All(replies.SkipLast(1), Denied);
        Assert.Equal(0, (int)replies[^1]["catalog_refreshes"]!);
        using var input = new StringReader(Plan([Fixture.Key]));
        using var output = new Replies();
        await AssetService.SupplyAssets(config, input, output, jacketsOnly: true);
        Denied(Assert.Single(output.Messages));
    });

    private static void Denied(JsonNode reply) => Assert.Equal("InvalidDataException", (string?)reply["error"]);
    private static string Probe(JsonNode plan) => (string)plan["source"]!["probe"]!;

    [Fact]
    public async Task ProbeBindsSelectionAndOnlyAnActivePlanPermitsExtraction()
    {
        var (catalog, bundle) = Fixture.Create();
        await WithCatalog(catalog, bundle, async config =>
        {
            var extract = Extract(Fixture.Key);
            var cold = await Run(config, Plan([Fixture.Key, Missing]), Extract(Missing), extract, extract, Plan([Fixture.Key, "Other/key"]), extract);
            var items = cold[0]["items"]!.AsArray();
            Assert.Equal("unsupported", (string?)items[0]!["error"]);
            Assert.Equal(Fixture.Key, (string?)items[1]!["key"]);
            Denied(cold[1]); Denied(cold[4]); Denied(cold[5]);
            Assert.True(JsonNode.DeepEquals(cold[2], cold[3]));
            var input = Assert.Single(cold[2]["inputs"]!.AsArray())!;
            Assert.Equal((string?)Assert.Single(items[1]!["dependencies"]!.AsArray()), (string?)input["id"]);
            Assert.Equal(Crypto.Sha256(bundle), (string?)input["download_sha256"]);
            Assert.False(cold[2].AsObject().ContainsKey("raw"));
            var file = Assert.Single(cold[2]["files"]!.AsArray())!;
            Assert.Equal("fixture.json", (string?)file["name"]);
            Assert.Equal("application/json", (string?)file["media_type"]);
            Assert.Equal(Crypto.Sha256(Fixture.Body), (string?)file["sha256"]);
            Assert.Equal(1, (int)cold[^1]["downloads"]!);
            Assert.Equal(1, (int)cold[^1]["extractions"]!);
            var known = Probe(cold[0]);
            var warm = await Run(config, Plan([Missing, Fixture.Key], known: known), extract);
            Assert.True((bool)warm[0]["unchanged"]!);
            Denied(warm[1]);
            Assert.Equal(0, (int)warm[^1]["catalog_refreshes"]!);
            var changed = await Run(config, Plan([Fixture.Key], known: known), Plan([Fixture.Key, Missing], "Live/", known: known),
                Plan([Fixture.Key, Missing], converter: "image", known: known), extract, Plan([Fixture.Key]), Plan([Fixture.Key, Missing], known: known), extract);
            foreach (var plan in changed.Take(3)) Assert.NotEqual(known, Probe(plan));
            Assert.True(JsonNode.DeepEquals(items[1], changed[0]["items"]![0]));
            Assert.True(JsonNode.DeepEquals(items[1], changed[1]["items"]![1]));
            Assert.Equal("unsupported", (string?)changed[2]["items"]![1]!["error"]);
            Denied(changed[3]); Denied(changed[6]);
            Assert.True((bool)changed[5]["unchanged"]!);
            Assert.Equal(0, (int)changed[^1]["downloads"]!);
        });
    }

    [Fact]
    public async Task CatalogBatchOverlapsDownloadsAndReturnsResultsInRequestedOrder()
    {
        const string one = "Text/one", two = "Text/two", broken = "Text/broken";
        const string text = "UnityEngine.TextAsset", voice = "Cri/Sound/adv_voice_eventstory_fixture";
        var serialized = Fixture.Serialized();
        var bundle = Fixture.Bundle(serialized);
        var catalog = Fixture.CatalogAssets(bundle.Length, ~BinaryTools.Crc32(serialized),
            (one, "first.bundle", text), (two, "second.bundle", text), (broken, "broken.bundle", text),
            (voice, "voice.bundle", "CriWare.Assets.CriAtomAcbAsset"));
        var firstPair = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var requested = new System.Collections.Concurrent.ConcurrentQueue<string>();
        var started = 0;
        await WithCatalog(catalog, bundle, async config =>
        {
            var replies = await Run(config with { MaxKeys = 8, Workers = 2, Downloads = 2 },
                Batch(one), CatalogPlan(skipStories: true), Batch(one, voice), Batch(one, one), Batch([]),
                Batch([.. Enumerable.Range(0, 9).Select(i => $"Text/{i}")]), Batch(two, one, broken));
            Assert.All(new[] { 0, 2, 3, 4, 5 }, i => Denied(replies[i]));
            var inventory = replies[1]["inventory"]!;
            Assert.Equal(voice, (string?)Assert.Single(inventory["skipped_keys"]!["story_deferred"]!.AsArray()));
            var rows = replies[6]["items"]!.AsArray();
            Assert.Equal(new[] { two, one, broken }, rows.Select(row => (string?)row!["key"]));
            foreach (var row in rows.Take(2))
                Assert.Equal(Crypto.Sha256(Fixture.Body), (string?)row!["result"]!["files"]![0]!["sha256"]);
            Denied(rows[2]!);
            Assert.Equal(3, (int)replies[^1]["downloads"]!);
            Assert.Equal(1, (int)replies[^1]["extractions"]!); // identical plaintext retains conversion reuse
            Assert.Equal(new[] { "broken.bundle", "first.bundle", "second.bundle" }, requested.Order(StringComparer.Ordinal));
        }, async file =>
        {
            requested.Enqueue(file);
            if (file == "broken.bundle") return Results.NotFound();
            if (Interlocked.Increment(ref started) == 2) firstPair.TrySetResult();
            await firstPair.Task.WaitAsync(TimeSpan.FromSeconds(10));
            return Results.Bytes(bundle);
        });
    }

    [Fact]
    public async Task CatalogStoryPolicyDoesNotReuseUnfilteredProbeOrDisableExplicitSelection()
    {
        const string key = "Cri/Sound/adv_voice_example";
        var catalog = Fixture.Catalog(1, 1, Catalog.Plain, "CriWare.Assets.CriAtomAcbAsset", assetKey: key);
        await WithCatalog(catalog, [], async config =>
        {
            var full = (await Run(config, CatalogPlan()))[0];
            var preview = await Run(config, CatalogPlan(skipStories: true, known: Probe(full)),
                Plan([key], prefix: "Cri/Sound/", converter: "audio"));
            Assert.NotEqual(Probe(full), Probe(preview[0]));
            Assert.Empty(preview[0]["groups"]!.AsArray());
            Assert.Equal(key, (string?)preview[1]["items"]![0]!["key"]);
            Assert.Equal(0, (int)preview[^1]["downloads"]!);
        });
    }

    [Fact]
    public async Task CatalogBatchSkipsAnEmptyTextAssetAsUnsupportedInput()
    {
        const string key = "Text/empty";
        var serialized = Fixture.Serialized(body: []);
        var bundle = Fixture.Bundle(serialized);
        var catalog = Fixture.CatalogAssets(bundle.Length, ~BinaryTools.Crc32(serialized),
            (key, "fixture.bundle", "UnityEngine.TextAsset"));
        await WithCatalog(catalog, bundle, async config =>
        {
            var replies = await Run(config with { MaxKeys = 8 }, CatalogPlan(), Batch(key));
            Assert.Equal("UnsupportedInputException", (string?)replies[1]["items"]![0]!["error"]);
            Assert.Equal(1, (long)replies[^1]["skipped"]!);
        });
    }

    [Fact]
    public async Task CatalogSkipsOnlyPayloadFreeSplitAcbPlaceholdersAndKeepsExplicitRequestsStrict()
    {
        const string key = "Cri/Sound/placeholder";
        var payload = SyntheticTone(new Config()).Select(b => (byte)(b ^ 0x5A)).ToArray();
        var serialized = new Dictionary<string, byte[]>
        {
            [key] = Fixture.SplitAcb(new (int, long)[10]),
            ["Cri/Sound/valid"] = Fixture.SplitAcb([(0, 8)], payload),
            ["Cri/Sound/partial"] = Fixture.SplitAcb([(0, 8), (0, 0)], payload),
            ["Cri/Sound/dangling"] = Fixture.SplitAcb([(0, 42)]),
            ["Cri/Sound/external"] = Fixture.SplitAcb([(1, 0)]),
            ["Cri/Sound/empty"] = Fixture.SplitAcb([]),
            ["Cri/Sound/orphan"] = Fixture.SplitAcb([(0, 0)], payload),
            ["Cri/Sound/mixed"] = Fixture.SplitAcb([(0, 0), (0, 42)])
        };
        var bundles = serialized.ToDictionary(p => p.Key.Split('/')[^1] + ".bundle", p => Fixture.Bundle(p.Value));
        var catalog = Fixture.CatalogAssets(serialized.Select(p =>
        {
            var file = p.Key.Split('/')[^1] + ".bundle";
            return (p.Key, file, Worker.SplitAcbType, bundles[file].Length, ~BinaryTools.Crc32(p.Value));
        }));
        await WithCatalog(catalog, [], async config =>
        {
            var bgm = Json.Write(new { action = "plan", scope = "bgm", region = "tw", locale = "zh-Hans", keys = new[] { key } });
            var replies = await Run(config with { MaxKeys = 8 }, CatalogPlan(skipStories: true), Batch([.. serialized.Keys]),
                Plan([key], "Cri/Sound/", "audio"), Extract(key), bgm, Extract(key));
            var items = replies[1]["items"]!.AsArray();
            Assert.Equal(serialized.Keys, items.Select(item => (string?)item!["key"]));
            Assert.Equal("UnsupportedInputException", (string?)items[0]!["error"]);
            Assert.Equal("synthetic-tone.m4a", (string?)items[1]!["result"]!["files"]![0]!["name"]);
            Assert.All(items.Skip(2), item => Denied(item!));
            Denied(replies[3]);
            Denied(replies[5]);
            Assert.Equal(1, (long)replies[^1]["skipped"]!);
            Assert.Equal(serialized.Count + 2, (int)replies[^1]["extractions"]!);
        }, file => Task.FromResult(Results.Bytes(bundles[file])));
    }

    [Theory]
    [InlineData("UnityEngine.TextAsset", "text", "fixture.txt")]
    [InlineData("UnityEngine.Sprite", "image", null)]
    [InlineData("UnityEngine.U2D.SpriteAtlas", "image", null)]
    [InlineData(Worker.SplitAcbType, "audio", null)]
    public async Task CatalogAndExportMustBothMatchTheConverter(string type, string converter, string? expectedFile)
    {
        var serialized = Fixture.Serialized(body: "plain text"u8.ToArray());
        var bundle = Fixture.Bundle(serialized);
        var catalog = Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(serialized), Catalog.Plain, type);
        await WithCatalog(catalog, bundle, async config =>
        {
            var replies = await Run(config, Plan([Fixture.Key], converter: converter), Extract(Fixture.Key));
            Assert.Equal(Worker.Profile, (string?)replies[0]["items"]![0]!["profile"]);
            Assert.Equal(1, (int)replies[^1]["extractions"]!);
            if (expectedFile == null) Denied(replies[1]);
            else
            {
                var file = Assert.Single(replies[1]["files"]!.AsArray())!;
                Assert.Equal(expectedFile, (string?)file["name"]);
                Assert.Equal("text/plain; charset=utf-8", (string?)file["media_type"]);
            }
        });
    }

    private static readonly Snapshot Sample = new("fixture", "catalog", "tw", "zh-Hans", "v1", "https://cdn.invalid", "hash", 1);

    [Fact]
    public async Task OfflineInventoryUsesTheSameAliasesAndTypesAsSpecialists()
    {
        const string jacket = "Image/Jacket/cover", atlas = "Image/Jacket/atlas", text = "Text/regular";
        using var dir = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = Sample.CdnRoot });
        var catalog = Catalog.Parse(Fixture.Catalog(1, 1, Catalog.Plain, jacketKey: jacket));
        var score = catalog.Target(Fixture.Key);
        var image = catalog.Target(jacket);
        catalog.Keys["0000-guid"] = [score.Id];
        catalog.Keys[atlas] = [1];
        catalog.Locations[1] = image with { Id = 1, Key = atlas, Internal = "atlas", ResourceType = "UnityEngine.U2D.SpriteAtlas" };
        catalog.Keys["Image/Jacket/sprite"] = [2];
        catalog.Locations[2] = image with { Id = 2, Key = "Image/Jacket/sprite", Internal = "sprite", ResourceType = "UnityEngine.Sprite" };
        catalog.Keys[text] = [3];
        catalog.Locations[3] = score with { Id = 3, Key = text, Internal = "text" };
        catalog.Keys["Live/MusicScore/alias"] = [3];
        catalog.Keys["all"] = [score.Id, image.Id];
        var (inventory, groups) = service.DescribeCatalogAssets(Sample, catalog);
        Assert.Equal(6, inventory.CatalogKeys);
        Assert.Equal(2, inventory.Assets);
        Assert.Equal(new[] { "all" }, inventory.SkippedKeys["ambiguous_key"]);
        Assert.Equal("Ambiguous", inventory.Types["all"]);
        Assert.Equal("UnityEngine.U2D.SpriteAtlas", inventory.Types[atlas]);
        Assert.Equal(new[] { atlas, text }, groups.SelectMany(g => g.Items).Select(item => item.Key));
        Assert.Equal(new[] { jacket, "Image/Jacket/sprite" }, inventory.DelegatedKeys["jackets"]);
        Assert.Equal(new[] { Fixture.Key }, inventory.DelegatedKeys["scores"]);
        foreach (var (scope, keys) in inventory.DelegatedKeys)
            Assert.Equal(keys, AssetService.SpecializedKeys(catalog, scope));
    }

    [Fact]
    public async Task OfflineStoryDeferralKeepsOrdinaryMusicModelsAndCatalogAudit()
    {
        const string audio = "CriWare.Assets.CriAtomAcbAsset", movie = "CriWare.Assets.CriManaUsmAsset";
        const string text = "UnityEngine.TextAsset", image = "UnityEngine.Texture2D";
        string[] deferred = ["Adv/Episode/demo/demo", "Cri/Sound/adv_voice_demo", "Cri/Sound/Adv_Script_anotherstory",
            "Cri/Video/adv/clip/movie", "UI/Prefab/Parts/Adv/Talk/image", "EmbCommon/Adv/image", "EmbUI/Prefab/Parts/Adv/Talk/image",
            "cri_assets_cri/sound/adv_voice_demo_digest", "cri_assets_cri/video/adv/clip_digest"];
        string[] retained = ["Cri/Sound/Bgm", "Cri/Sound/Se", "Cri/Video/live/movie", "Character/Live2D/character/texture",
            "cri_assets_cri/sound/bgm_digest", "cri_assets_cri/video/live/clip_digest"];
        string[] types = [text, audio, audio, movie, image, image, image, audio, movie, audio, audio, movie, image, audio, movie];
        var catalog = Catalog.Parse(Fixture.CatalogAssets(1, 1,
            deferred.Concat(retained).Select((key, i) => (key, $"input{i}.bundle", types[i])).ToArray()));
        using var dir = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = Sample.CdnRoot });
        var (inventory, groups) = service.DescribeCatalogAssets(Sample, catalog, skipStories: true);
        Assert.Equal(deferred.Order(StringComparer.Ordinal), inventory.SkippedKeys["story_deferred"]);
        Assert.Equal(retained.Order(StringComparer.Ordinal), groups.SelectMany(g => g.Items).Select(item => item.Key).Order(StringComparer.Ordinal));
        Assert.Equal(deferred.Length + retained.Length, inventory.CatalogKeys);
    }

    [Fact]
    public void SkipStoryCatalogPlanVersionInvalidatesLegacyDeferredInventories()
    {
        Assert.Equal("assets-catalog-plan/2", AssetService.CatalogPlanVersion(skipStories: false));
        Assert.StartsWith("assets-catalog-plan/2-no-story/", AssetService.CatalogPlanVersion(skipStories: true));
        Assert.NotEqual("assets-catalog-plan/2-no-story/2", AssetService.CatalogPlanVersion(skipStories: true));
        Assert.NotEqual("assets-catalog-plan/2-no-story/3", AssetService.CatalogPlanVersion(skipStories: true));
    }

    [Fact]
    public async Task OfflineStoryTextTablesAreExemptOnlyForTextAssets()
    {
        const string text = "UnityEngine.TextAsset", mono = "UnityEngine.MonoBehaviour";
        string[] tables = new[] { "Episode", "Text", "Sound", "SoundCueSheet", "Video" }
            .Select(suffix => $"Adv/Episode/adv_script_demo_001/adv_script_demo_001-{suffix}").ToArray();
        string[] deferred = [
            "Adv/Episode/adv_script_demo_001/adv_script_demo_001",
            "Adv/Episode/other_tex/other_tex-Text",
            "Adv/Episode/other_image/other_image-Episode",
            "Adv/Stage/adv_stage_001/adv_stage_001-Text",
            "Adv/Episode/adv_script_demo_001/adv_script_demo_001-EpisodeExtra",
            "Adv/Episode/adv_script_demo_001/sub/adv_script_demo_001-Text",
            "Cri/Sound/adv_voice_demo"
        ];
        string[] deferredTypes = [text, "UnityEngine.Texture2D", "UnityEngine.Texture2D", text, text, text, "CriWare.Assets.CriAtomAcbAsset"];
        string[] monoKeys = ["Adv/Episode/mono_only/mono_only", "Adv/Episode/mono_name/mono_name-Text"];
        var assets = tables.Select(key => (key, $"{key[4..].Replace('/', '_')}.bundle", text))
            .Concat(deferred.Select((key, i) => (key, $"deferred{i}.bundle", deferredTypes[i])))
            .Concat(monoKeys.Select((key, i) => (key, $"mono{i}.bundle", mono))).ToArray();
        var catalog = Catalog.Parse(Fixture.CatalogAssets(1, 1, assets));
        using var dir = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = Sample.CdnRoot });

        var (inventory, groups) = service.DescribeCatalogAssets(Sample, catalog, skipStories: true);
        Assert.Equal(tables.Length + deferred.Length + monoKeys.Length, inventory.CatalogKeys);
        Assert.Equal(deferred.Order(StringComparer.Ordinal), inventory.SkippedKeys["story_deferred"]);
        Assert.Equal(monoKeys.Order(StringComparer.Ordinal), inventory.SkippedKeys["unsupported_type"].Order(StringComparer.Ordinal));
        Assert.Equal(tables.Order(StringComparer.Ordinal),
            groups.Where(g => g.Converter == "text").SelectMany(g => g.Items).Select(i => i.Key).Order(StringComparer.Ordinal));
        Assert.DoesNotContain(groups, g => g.Converter != "text");
        Assert.All(tables, key => Assert.Equal(text, inventory.Types[key]));

        // Without skipStories every entry is planned and nothing is story_deferred.
        var (fullInventory, fullGroups) = service.DescribeCatalogAssets(Sample, catalog, skipStories: false);
        Assert.False(fullInventory.SkippedKeys.ContainsKey("story_deferred"));
        Assert.Equal(tables.Length + deferred.Length + monoKeys.Length, fullGroups.SelectMany(g => g.Items).Count() + fullInventory.DelegatedKeys.Values.Sum(l => l.Count) + fullInventory.SkippedKeys.Values.Sum(l => l.Count));
        Assert.True(fullInventory.SkippedKeys["unsupported_type"].Count >= monoKeys.Length);

        Assert.True(AssetService.StoryTextTableKey(tables[0]));
        Assert.False(AssetService.StoryTextTableKey("Adv/Episode/a/a-Text\n"));
        Assert.False(AssetService.StoryTextTableKey("Adv/Episode/a-b/a-b-Text"));
        Assert.False(AssetService.StoryTextTableKey("Adv/Episode/a/a"));
    }

    [Fact]
    public async Task OfflineInventoryRedactsUnsafeKeysAndOnlySkipsExplicitReasons()
    {
        using var dir = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = Sample.CdnRoot });
        const string local = "Text/local", unsafeKey = "https://example.invalid/private?value=fixture";
        var catalog = Catalog.Parse(Fixture.Catalog(1, 1, Catalog.Plain, internalId: "local/hidden.bundle", assetKey: local));
        var target = catalog.Target(local);
        catalog.Keys[unsafeKey] = [1];
        catalog.Locations[1] = target with { Id = 1, Key = unsafeKey, Internal = "different", ResourceType = unsafeKey };
        var (inventory, groups) = service.DescribeCatalogAssets(Sample, catalog);
        Assert.Empty(groups);
        Assert.Equal(new[] { local }, inventory.SkippedKeys["local_dependency"]);
        var alias = Assert.Single(inventory.SkippedKeys["unsafe_key"]);
        Assert.Matches("^redacted-[0-9a-f]{64}$", alias);
        Assert.Equal("Redacted", inventory.Types[alias]);
        Assert.DoesNotContain("private", Json.Write(inventory));
        Assert.DoesNotContain("hidden.bundle", Json.Write(inventory));
        Assert.DoesNotContain("://", Json.Write(inventory));

        var dependency = catalog.Locations[Assert.Single(target.Dependencies)];
        catalog.Locations[dependency.Id] = dependency with { Provider = "Broken.Provider" };
        Assert.Throws<InvalidDataException>(() => service.DescribeCatalogAssets(Sample, catalog));
        catalog.Locations[dependency.Id] = dependency with { Internal = "{UnityEngine.AddressableAssets.Addressables.RuntimePath}/Android/shared_monoscripts.bundle" };
        Assert.Throws<InvalidDataException>(() => service.DescribeCatalogAssets(Sample, catalog));
        catalog.Keys[local] = [];
        Assert.Throws<InvalidDataException>(() => service.DescribeCatalogAssets(Sample, catalog));
    }

    [Fact]
    public async Task OfflineInventoryExportsBinaryTextAndRejectsTruncatedOutput()
    {
        const string key = "Text/binary";
        using var dir = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = Sample.CdnRoot });
        byte[] body = [0xff, 0xfe, 0, 1];
        var serialized = Fixture.Serialized(body: body);
        var bundle = Fixture.Bundle(serialized);
        var catalog = Catalog.Parse(Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(serialized), Catalog.Plain, assetKey: key));
        var input = Path.Combine(dir.Path, "fixture.bundle");
        await File.WriteAllBytesAsync(input, bundle);
        var dependency = Assert.Single(catalog.Closure(key));
        var result = await Worker.Run(new WorkerJob(service.Config, catalog.Target(key), [new(dependency, input)], Path.Combine(dir.Path, "out")));
        var file = Assert.Single(result);
        Assert.Equal(Crypto.Sha256(body), file.Sha256);
        var published = new PublishedFile("binary", file.Name, file.Label, file.MediaType, file.Bytes, file.Sha256, null);
        var manifest = new Manifest("fixture", Sample.Id, key, Worker.Profile, [], [published]);
        var output = JsonNode.Parse(Json.Write(service.SourceOutput(manifest, false, "text")))!;
        var binary = Assert.Single(output["files"]!.AsArray())!;
        Assert.Equal("fixture.bin", (string?)binary["name"]);
        Assert.Equal("application/octet-stream", (string?)binary["media_type"]);
        var broken = published with { Id = "broken", Label = "../invalid" };
        Assert.Throws<InvalidDataException>(() => service.SourceOutput(manifest with { Files = [published, broken] }, false, "text"));
    }

    [Fact]
    public async Task CatalogInventoryPlansGenericAssetsWithConverterAndProvenance()
    {
        const string key = "Text/catalog";
        var bundle = Fixture.Bundle(Fixture.Serialized());
        var catalog = Fixture.Catalog(bundle.Length, 0, Catalog.Plain, "UnityEngine.TextAsset", assetKey: key);
        await WithCatalog(catalog, bundle, async config =>
        {
            var request = Json.Write(new { action = "plan", scope = "catalog", region = "tw", locale = "zh-Hans" });
            var replies = await Run(config, request, Extract(key));
            var plan = replies[0];
            var inventory = plan["inventory"]!;
            Assert.Equal(1, (int)plan["catalog_keys"]!);
            Assert.Equal(1, (int)inventory["assets"]!);
            Assert.Equal(1, (int)inventory["converters"]!["text"]!);
            Assert.Equal(0, (int)inventory["delegated"]!["jackets"]!);
            Assert.Equal(0, (int)inventory["delegated"]!["scores"]!);
            Assert.Empty(inventory["delegated_keys"]!["jackets"]!.AsArray());
            Assert.Empty(inventory["skipped_keys"]!.AsObject());
            Assert.Equal("UnityEngine.TextAsset", (string?)inventory["types"]![key]);
            Assert.DoesNotContain("://", Json.Write(plan));
            var group = Assert.Single(plan["groups"]!.AsArray())!;
            Assert.Equal("text", (string?)group["converter"]);
            var item = Assert.Single(group["items"]!.AsArray())!;
            Assert.Equal(key, (string?)item["key"]);
            Assert.Equal("text", (string?)item["converter"]);
            Assert.Equal(1, (int)replies[^1]["extractions"]!);
            Assert.Equal("application/json", (string?)Assert.Single(replies[1]["files"]!.AsArray())!["media_type"]);
        });
    }

    [Fact]
    public async Task CatalogCrcZeroContentHashedMediaKeepsIdentitiesAcrossLocalesAndRevisions()
    {
        using var dir = new TempDirectory();
        const string audio = "Cri/Sound/reuse", video = "Cri/Video/reuse", cri = "Cri/Assets/reuse", added = "Text/added";
        const string audioType = "CriWare.Assets.CriAtomAcbAsset", videoType = "CriWare.Assets.CriManaUsmAsset", criType = "CriWare.Assets.CriSoundAsset";
        var assets = new (string Key, string Bundle, string Type, int Size, uint Crc)[]
        {
            (audio, "audio.bundle", audioType, 512, 0),
            (video, "video.bundle", videoType, 1024, 0),
            (cri, "cri.bundle", criType, 2048, 0)
        };
        var first = Catalog.Parse(Fixture.CatalogAssets(assets));
        var revised = Catalog.Parse(Fixture.CatalogAssets(assets.Append((added, "added.bundle", "UnityEngine.TextAsset", 64, 0u)).ToArray()));
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = Sample.CdnRoot });
        static Snapshot At(string locale, string id) => new(id, id, "tw", locale, "v1", Sample.CdnRoot, "catalog-hash", 1);
        string Identity(Snapshot snapshot, Catalog catalog, string key)
        {
            var (_, groups) = service.DescribeCatalogAssets(snapshot, catalog);
            return groups.SelectMany(group => group.Items).Single(item => item.Key == key).Identity;
        }
        var hans = At("zh-Hans", "catalog-zh-hans");
        var hant = At("zh-Hant", "catalog-zh-hant");
        var next = At("zh-Hans", "catalog-revised");
        foreach (var key in new[] { audio, video, cri })
        {
            var identity = Identity(hans, first, key);
            Assert.Equal(identity, Identity(hant, first, key));
            Assert.Equal(identity, Identity(next, revised, key));
        }
    }

    [Fact]
    public async Task CatalogInventoryAccountsForSpecializedAndUnsupportedKeys()
    {
        var bundle = Fixture.Bundle(Fixture.Serialized());
        var scoreKey = "Live/MusicScore/catalog";
        var scoreCatalog = Fixture.Catalog(bundle.Length, 0, Catalog.Plain, "UnityEngine.TextAsset", assetKey: scoreKey);
        await WithCatalog(scoreCatalog, bundle, async config =>
        {
            var request = Json.Write(new { action = "plan", scope = "catalog", region = "tw", locale = "zh-Hans" });
            var replies = await Run(config, request, Extract(scoreKey));
            var inventory = replies[0]["inventory"]!;
            Assert.Equal(1, (int)inventory["catalog_keys"]!);
            Assert.Equal(0, (int)inventory["assets"]!);
            Assert.Equal(1, (int)inventory["delegated"]!["scores"]!);
            Assert.Equal(scoreKey, (string?)Assert.Single(inventory["delegated_keys"]!["scores"]!.AsArray()));
            Assert.Empty(replies[0]["groups"]!.AsArray());
            Denied(replies[1]);
        });

        var unsupportedKey = "Prefab/not-exported";
        var unsupported = Fixture.Catalog(bundle.Length, 0, Catalog.Plain, "UnityEngine.GameObject", assetKey: unsupportedKey);
        await WithCatalog(unsupported, bundle, async config =>
        {
            var request = Json.Write(new { action = "plan", scope = "catalog", region = "tw", locale = "zh-Hans" });
            var replies = await Run(config, request);
            var inventory = replies[0]["inventory"]!;
            Assert.Equal(1, (int)inventory["catalog_keys"]!);
            Assert.Equal(0, (int)inventory["assets"]!);
            Assert.Equal(1, (int)inventory["skipped"]!["unsupported_type"]!);
            Assert.Equal(unsupportedKey, (string?)Assert.Single(inventory["skipped_keys"]!["unsupported_type"]!.AsArray()));
            Assert.Empty(replies[0]["groups"]!.AsArray());
        });
    }

    private static byte[] SyntheticTone(Config settings)
    {
        var samples = Enumerable.Range(0, 24000).Select(i => (short)(Math.Sin(i * 0.08) * 6000)).ToArray();
        var hca = new HcaWriter().GetFile(new Pcm16FormatBuilder([samples], 48000).Build(), new HcaConfiguration { EncryptionKey = new CriHcaKey(settings.CriKey) });
        return CriFixture.Acb(hca);
    }

    [Theory]
    [InlineData("audio", "Cri/Sound/Test", "CriWare.Assets.CriAtomAcbAsset", "synthetic-tone.m4a")]
    [InlineData("video", "Cri/Video/Test", "CriWare.Assets.CriManaUsmAsset", "Test.mp4")]
    public async Task MediaUsesTheWorkerProfileAndPublicFileName(string converter, string key, string type, string name)
    {
        using var dir = new TempDirectory();
        var settings = new Config();
        byte[] data;
        if (converter == "audio") data = SyntheticTone(settings);
        else
        {
            var path = Path.Combine(dir.Path, "source.m2v");
            await Processes.Run(settings.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-t", "0.4", "-c:v", "mpeg2video", "-f", "mpeg2video", path], CancellationToken.None);
            data = CriFixture.Usm(File.ReadAllBytes(path), settings.CriKey);
        }
        var catalog = Fixture.Catalog(data.Length, 0, Catalog.Cri, type, assetKey: key);
        await WithCatalog(catalog, data, async config =>
        {
            var plan = Plan([key], "Cri/", converter);
            var replies = await Run(config, plan, Extract(key), Plan([key], "Cri/", converter == "audio" ? "video" : "audio"), Extract(key));
            var item = Assert.Single(replies[0]["items"]!.AsArray())!;
            Assert.Equal(converter == "video" ? Worker.MovieProfile : Worker.Profile, (string?)item["profile"]);
            var file = Assert.Single(replies[1]["files"]!.AsArray())!;
            Assert.Equal(name, (string?)file["name"]);
            Assert.Equal(converter + "/mp4", (string?)file["media_type"]);
            Assert.Equal("unsupported", (string?)replies[2]["items"]![0]!["error"]);
            Denied(replies[3]);
            var changed = await Run(config with { CriKey = config.CriKey + 1 }, Plan([key], "Cri/", converter, Probe(replies[0])));
            Assert.NotEqual(Probe(replies[0]), Probe(changed[0]));
            Assert.NotEqual((string?)item["identity"], (string?)changed[0]["items"]![0]!["identity"]);
        });
    }

    [Fact]
    public async Task ImageAndJacketShareTheExportWithoutPublishingAstc()
    {
        const string key = "Image/Jacket/checker";
        var data = TextureTests.SerializedTexture(8, 8, 57, Convert.FromHexString("2ff3818108053243c13628181091dd18"));
        var bundle = Fixture.Bundle(data);
        var catalog = Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(data), Catalog.Plain, "UnityEngine.Texture2D", assetKey: key);
        await WithCatalog(catalog, bundle, async config =>
        {
            var jacket = Json.Write(new { action = "plan", region = "tw", locale = "zh-Hans" });
            var replies = await Run(config, Plan([key], "Image/", "image"), Extract(key), jacket, Extract(key));
            Assert.NotEqual(Probe(replies[0]), Probe(replies[2]));
            Assert.NotEqual((string?)replies[0]["items"]![0]!["identity"], (string?)replies[2]["items"]![0]!["identity"]);
            Assert.False(replies[1].AsObject().ContainsKey("astc"));
            var files = replies[1]["files"]!.AsArray();
            Assert.Equal(["checker.png", "checker.webp"], files.Select(f => (string)f!["name"]!));
            Assert.True(JsonNode.DeepEquals(files, replies[3]["files"]));
            Assert.NotNull(replies[3]["astc"]);
            Assert.Equal(1, (int)replies[^1]["extractions"]!);
        });
    }
}
