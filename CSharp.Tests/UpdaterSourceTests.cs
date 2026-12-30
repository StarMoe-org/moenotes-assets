using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using System.Collections.Concurrent;
using System.Diagnostics;
using System.Text.Json.Nodes;
using Xunit;
using Xunit.Abstractions;
namespace MoenotesAssets.Tests;

public class UpdaterSourceTests(ITestOutputHelper log)
{
    private const string Key = "Image/Jacket/checker";
    private const string AstcBlock = "2ff3818108053243c13628181091dd18";

    private sealed class PythonFactAttribute : FactAttribute
    {
        public PythonFactAttribute()
        {
            if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("MOENOTES_UPDATER_PYTHON")))
                Skip = "Set MOENOTES_UPDATER_PYTHON to an interpreter with updater/requirements.txt installed";
        }
    }

    [PythonFact]
    public async Task VerifiesSharedChartAndModelSite()
    {
        using var dir = new TempDirectory();
        var root = Path.Combine(dir.Path, "site");
        ChartSiteTests.WriteBase(root);
        File.WriteAllText(Path.Combine(dir.Path, Live2DModel.SummaryFile), """{"canvas":{},"textures":[],"nodes":1}""");
        File.WriteAllText(Path.Combine(dir.Path, "model.json"), """
            {"format":1,"name":"m","key":"Character/Live2D/001_adv/m/model/m",
             "moc3":"m.moc3","prefab":"m.prefab.json","textures":[],"shaders":"shaders.json"}
            """);
        File.WriteAllText(Path.Combine(dir.Path, "m.moc3"), "fixture");
        File.WriteAllText(Path.Combine(dir.Path, "m.prefab.json"), "{}");
        File.WriteAllText(Path.Combine(dir.Path, "shaders.json"), "[]");
        ModelSite.Ingest(root, "m", "Character/Live2D/001_adv/m/model/m", dir.Path,
            ["model.json", "m.moc3", "m.prefab.json", "shaders.json"], null, "fixture");
        ChartSite.WriteIndex(root);
        var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("MOENOTES_UPDATER_PYTHON")!)
        {
            WorkingDirectory = Path.GetFullPath("../../../..", AppContext.BaseDirectory),
            UseShellExecute = false,
            RedirectStandardError = true
        };
        start.ArgumentList.Add("-B");
        start.ArgumentList.Add("-c");
        start.ArgumentList.Add("""
            import sys
            from pathlib import Path
            from updater.player_site import verify
            files, counts = verify(Path(sys.argv[1]))
            assert counts == {'charts': 2, 'models': 1}
            assert 'models/m.json' in files and 'charts/100001_expert.json' in files
            """);
        start.ArgumentList.Add(root);
        using var process = Process.Start(start)!;
        var stderr = process.StandardError.ReadToEndAsync();
        await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(30));
        Assert.True(process.ExitCode == 0, await stderr);
    }

    [Fact]
    public async Task RejectsUnplannedKeysAndPreservesServerData()
    {
        using var dir = new TempDirectory();
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        app.MapGet("/metadata", () => Results.Json(new { regions = new { } }));
        await app.StartAsync();
        var address = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var config = new Config { DataDir = dir.Path, CdnRoot = address, VersionUrl = address + "/metadata", AllowLoopbackHttp = true };
        File.WriteAllText(Path.Combine(dir.Path, "index.sqlite"), "untouched");
        var input = new StringReader("{\"action\":\"extract\",\"key\":\"Image/Jacket/checker\"}\n{\"action\":\"finish\"}\n");
        using var output = new StringWriter();
        await AssetService.SupplyAssets(config, input, output, jacketsOnly: true);
        var replies = output.ToString().Split('\n', StringSplitOptions.RemoveEmptyEntries);
        Assert.Equal("InvalidDataException", (string?)JsonNode.Parse(replies[0])!["error"]);
        Assert.Equal(0, (int)JsonNode.Parse(replies[1])!["downloads"]!);
        Assert.Equal("untouched", File.ReadAllText(Assert.Single(Directory.GetFiles(dir.Path))));
    }

    private sealed class ErrorCapture(TextWriter inner) : System.IO.TextWriter
    {
        private readonly object gate = new();
        private readonly System.Text.StringBuilder text = new();
        public override System.Text.Encoding Encoding => inner.Encoding;
        public override void Write(char value) { lock (gate) { text.Append(value); inner.Write(value); } }
        public override void Write(string? value) { lock (gate) { text.Append(value); inner.Write(value); } }
        public string Text { get { lock (gate) return text.ToString(); } }
    }

    [Theory]
    [InlineData(429)]
    [InlineData(503)]
    [InlineData(522)]
    public async Task RetriesTransientMetadataStatuses(int status)
    {
        using var dir = new TempDirectory();
        var catalog = Fixture.Catalog(512, 1234, jacketKey: Key);
        var hash = Crypto.Sha256(catalog);
        var metadataRequests = 0;
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        app.MapGet("/metadata", () =>
        {
            if (Interlocked.Increment(ref metadataRequests) <= 2) return Results.StatusCode(status);
            return Results.Json(new
            {
                regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { resource_version = "v1", server = new { cdnRoot = root } } }
            });
        });
        app.MapGet("/asset/Android/{file}", (string file) =>
        {
            if (file.EndsWith(".hash")) return Results.Text(hash);
            if (file.EndsWith(".bin")) return Results.Bytes(catalog);
            return Results.NotFound();
        });
        await app.StartAsync();
        root = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var config = new Config { DataDir = dir.Path, Region = "tw", MetadataRegion = "hk-tw-mo", CdnRoot = root, VersionUrl = root + "/metadata", AllowLoopbackHttp = true };
        using var input = new StringReader(string.Join('\n',
            Json.Write(new { action = "plan", region = "tw", locale = "zh-Hant", scope = "jackets" }),
            Json.Write(new { action = "finish" })));
        using var output = new StringWriter();
        await AssetService.SupplyAssets(config, input, output, jacketsOnly: true);
        var replies = output.ToString().Split('\n', StringSplitOptions.RemoveEmptyEntries).Select(line => JsonNode.Parse(line)!).ToArray();
        Assert.Equal(2, replies.Length);
        Assert.Null(replies[0]["error"]);
        Assert.Equal(Key, (string?)Assert.Single(replies[0]["items"]!.AsArray())!["key"]);
        Assert.Null(replies[1]["error"]);
        Assert.Equal(4, metadataRequests);
    }

    [Fact]
    public async Task FinishReportsInvalidDataAndSafeReasonWhenMetadataRetriesAreExhausted()
    {
        using var dir = new TempDirectory();
        var metadataRequests = 0;
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        app.MapGet("/metadata", () => Interlocked.Increment(ref metadataRequests) == 1
            ? Results.Json(new { regions = new { } })
            : Results.StatusCode(522));
        await app.StartAsync();
        var address = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var config = new Config { DataDir = dir.Path, CdnRoot = address, VersionUrl = address + "/metadata", AllowLoopbackHttp = true };
        var previous = Console.Error;
        var capture = new ErrorCapture(previous);
        Console.SetError(capture);
        try
        {
            using var input = new StringReader("{\"action\":\"finish\"}\n");
            using var output = new StringWriter();
            await AssetService.SupplyAssets(config, input, output, jacketsOnly: true);
            Assert.Equal("InvalidDataException", (string?)JsonNode.Parse(output.ToString())!["error"]);
        }
        finally { Console.SetError(previous); }
        Assert.Equal(6, metadataRequests);
        Assert.Contains("reason=CDN_HTTP_522", capture.Text);
    }

    [Fact]
    public async Task DoesNotRetryNonRetryableStatuses()
    {
        using var dir = new TempDirectory();
        var metadataRequests = 0;
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        app.MapGet("/metadata", () => { Interlocked.Increment(ref metadataRequests); return Results.StatusCode(404); });
        await app.StartAsync();
        var address = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var config = new Config { DataDir = dir.Path, CdnRoot = address, VersionUrl = address + "/metadata", AllowLoopbackHttp = true };
        var error = await Assert.ThrowsAsync<InvalidDataException>(() =>
            AssetService.SupplyAssets(config, new StringReader(""), new StringWriter(), jacketsOnly: true));
        Assert.Equal("CDN HTTP 404", error.Message);
        Assert.Equal(1, metadataRequests);
    }

    [Fact]
    public async Task SharesCatalogAndProbeButNeverTheOtherPlansKeys()
    {
        var catalog = Fixture.Catalog(512, 1234, jacketKey: Key);
        var hash = Crypto.Sha256(catalog);
        var requests = new ConcurrentQueue<string>();
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        var changeHash = false;
        app.MapGet("/metadata", () => Results.Json(new
        {
            regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { resource_version = "v1", server = new { cdnRoot = root } } }
        }));
        app.MapGet("/asset/Android/{file}", (string file) =>
        {
            requests.Enqueue(file);
            if (file.EndsWith(".hash")) return Results.Text(changeHash && requests.Count > 1 ? new string('a', 64) : hash);
            if (file.EndsWith(".bin")) return Results.Bytes(catalog);
            return Results.NotFound();
        });
        await app.StartAsync();
        root = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var config = new Config { Region = "tw", MetadataRegion = "hk-tw-mo", CdnRoot = root, VersionUrl = root + "/metadata", AllowLoopbackHttp = true };
        async Task<JsonNode[]> Plan(string? jacket = null, string? score = null)
        {
            requests.Clear();
            string Request(string scope, string? known) => Json.Write(new { action = "plan", region = "tw", locale = "zh-Hant", scope, known });
            using var input = new StringReader(string.Join('\n', Request("jackets", jacket), Request("scores", score),
                Json.Write(new { action = "extract", key = Key }), Json.Write(new { action = "finish" })));
            using var output = new StringWriter();
            await AssetService.SupplyAssets(config, input, output);
            var replies = output.ToString().Split('\n', StringSplitOptions.RemoveEmptyEntries).Select(line => JsonNode.Parse(line)!).ToArray();
            Assert.Equal(4, replies.Length);
            Assert.Equal("InvalidDataException", (string?)replies[2]["error"]);
            Assert.Equal(0, (int)replies[3]["downloads"]!);
            return replies;
        }
        var cold = await Plan();
        Assert.Equal(Key, (string?)Assert.Single(cold[0]["items"]!.AsArray())!["key"]);
        Assert.Equal(Fixture.Key, (string?)Assert.Single(cold[1]["items"]!.AsArray())!["key"]);
        Assert.Equal((string?)cold[0]["source"]!["snapshot"], (string?)cold[1]["source"]!["snapshot"]);
        Assert.Equal(1, (int)cold[3]["catalog_refreshes"]!);
        Assert.Single(requests, x => x.EndsWith(".bin"));
        Assert.Single(requests, x => x.EndsWith(".hash"));
        var jacketProbe = (string)cold[0]["source"]!["probe"]!;
        var scoreProbe = (string)cold[1]["source"]!["probe"]!;
        var parsed = Catalog.Parse(catalog);
        foreach (var (plan, key, version, probeVersion) in new[] { (cold[0], Key, "jacket/2", "jacket-plan/2"), (cold[1], Fixture.Key, "score/1", "score-plan/1") })
        {
            var target = parsed.Target(key);
            var ids = parsed.Closure(key).Select(BundleIdentity.Id).ToArray();
            var identity = Crypto.Identity(version, root, key, target.Internal, target.Provider, target.ResourceType, Worker.Profile, "embedded", Json.Write(ids), "");
            var probe = Crypto.Identity(probeVersion, "tw", "zh-Hant", "hk-tw-mo", "v1", root, hash, Worker.Profile, "embedded");
            Assert.Equal(identity, (string?)plan["items"]![0]!["identity"]);
            Assert.Equal(probe, (string?)plan["source"]!["probe"]);
        }
        var warm = await Plan(jacketProbe, scoreProbe);
        Assert.True((bool)warm[0]["unchanged"]! && (bool)warm[1]["unchanged"]!);
        Assert.Equal(0, (int)warm[3]["catalog_refreshes"]!);
        Assert.EndsWith(".hash", Assert.Single(requests));
        var mixed = await Plan(null, scoreProbe);
        Assert.True((bool)mixed[1]["unchanged"]!);
        Assert.Single(requests, x => x.EndsWith(".hash"));
        changeHash = true;
        var changed = await Plan(jacketProbe);
        Assert.Equal("InvalidDataException", (string?)changed[1]["error"]);
        Assert.Empty(changed[3]["stable"]!.AsArray());
    }

    [Fact]
    public async Task JpStrongIdentitiesSurviveBundleRootRotationWhileWeakIdentitiesStayPinned()
    {
        using var dir = new TempDirectory();
        const string sameKey = "Text/strong", rotatedKey = "Text/rotated", weakKey = "Text/weak";
        var strong = Catalog.Parse(Fixture.Catalog(512, 1234, Catalog.Plain, "UnityEngine.TextAsset",
            internalId: JpAssetSource.Placeholder + "strong.bundle", assetKey: sameKey));
        var rotatedFirst = Catalog.Parse(Fixture.Catalog(512, 1234, Catalog.Plain, "UnityEngine.TextAsset",
            internalId: JpAssetSource.Placeholder + "rotated.bundle", assetKey: rotatedKey));
        var rotatedSecond = Catalog.Parse(Fixture.Catalog(512, 1234, Catalog.Plain, "UnityEngine.TextAsset",
            internalId: JpAssetSource.Placeholder + "rotated.bundle", assetKey: rotatedKey,
            hash: Enumerable.Repeat((byte)2, 16).ToArray()));
        var weak = Catalog.Parse(Fixture.Catalog(512, 1234, Catalog.Plain, "UnityEngine.TextAsset",
            internalId: JpAssetSource.Placeholder + "weak.bundle", assetKey: weakKey, hash: new byte[16]));
        const string cdn = "https://static.bang-dream-on.jp";
        JpAssetSource Source(string version, string hash)
        {
            var root = cdn + "/asset/" + version + "/Android/" + hash;
            return new("jp", "Android", version, hash, root + "/catalog_main.bin", root, "https://api.bang-dream-on.jp", "1.0.4");
        }
        var firstHash = new string('a', 32); var secondHash = new string('b', 32);
        var first = new Snapshot("jp-first", "catalog", "jp", "ja", "v1", cdn, firstHash, 1, Source("1.0.0.100", firstHash));
        var second = new Snapshot("jp-second", "catalog", "jp", "ja", "v1", cdn, secondHash, 2, Source("1.0.0.101", secondHash));
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = "https://cdn.invalid" });
        string Identity(Snapshot snapshot, Catalog catalog, string key)
        {
            var (_, groups) = service.DescribeCatalogAssets(snapshot, catalog);
            return groups.SelectMany(group => group.Items).Single(item => item.Key == key).Identity;
        }
        Assert.NotEqual(first.Assets!.BundleRoot, second.Assets!.BundleRoot);
        Assert.Equal(Identity(first, strong, sameKey), Identity(second, strong, sameKey));
        Assert.NotEqual(Identity(first, rotatedFirst, rotatedKey), Identity(second, rotatedSecond, rotatedKey));
        Assert.NotEqual(Identity(first, weak, weakKey), Identity(second, weak, weakKey));
        // Even when the snapshot identity matches, the weak asset's BundleRoot stays in its identity.
        Assert.NotEqual(Identity(first, weak, weakKey), Identity(first with { Assets = second.Assets }, weak, weakKey));
    }

    private sealed class SourceReplies : StringWriter
    {
        public List<JsonNode> Messages { get; } = [];
        public override Task WriteLineAsync(string? line)
        {
            var reply = JsonNode.Parse(line!)!;
            if (reply["files"] is JsonArray files)
            {
                var file = Assert.Single(files)!;
                var data = File.ReadAllBytes((string)file["path"]!);
                Assert.Equal(data.Length, (int)file["bytes"]!);
                Assert.Equal(Crypto.Sha256(data), (string?)file["sha256"]);
            }
            Messages.Add(reply);
            return Task.CompletedTask;
        }
    }

    [Theory]
    [InlineData(1234, 1, false)]
    [InlineData(0, 1, false)]
    [InlineData(0, 2, true)]
    public async Task BgmSuppliesOnlyPinnedAcbAndReusesStrongInputsAcrossLocales(int crc, int extractions, bool weakHash)
    {
        const string key = "Cri/Sound/M_Test", missing = "Cri/Sound/Other";
        var acb = CriFixture.Acb([]);
        var catalog = Fixture.Catalog(acb.Length, (uint)crc, Catalog.Cri, "CriWare.Assets.CriAtomAcbAsset", assetKey: key, jacketKey: Key,
            hash: weakHash ? new byte[16] : null);
        var hash = Crypto.Sha256(catalog);
        var requests = new ConcurrentQueue<string>();
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        app.MapGet("/metadata", () => Results.Json(new
        {
            regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { resource_version = "v1", server = new { cdnRoot = root } } }
        }));
        app.MapGet("/asset/Android/{file}", (string file) =>
        {
            requests.Enqueue(file);
            if (file.EndsWith(".hash")) return Results.Text(hash);
            if (file.EndsWith(".bin")) return Results.Bytes(catalog);
            return file == "fixture.bundle" ? Results.Bytes(acb) : Results.NotFound();
        });
        await app.StartAsync();
        root = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var config = new Config { Region = "tw", MetadataRegion = "hk-tw-mo", CdnRoot = root, VersionUrl = root + "/metadata", AllowLoopbackHttp = true };
        async Task<List<JsonNode>> Run(bool jacketsOnly, params string[] lines)
        {
            requests.Clear();
            using var input = new StringReader(string.Join('\n', lines.Append(Json.Write(new { action = "finish" }))));
            using var output = new SourceReplies();
            await AssetService.SupplyAssets(config, input, output, jacketsOnly);
            Assert.Equal(lines.Length + 1, output.Messages.Count);
            return output.Messages;
        }
        static string Plan(string[]? keys, string locale = "zh-Hant", string? known = null) =>
            Json.Write(new { action = "plan", region = "tw", locale, scope = "bgm", keys, known });
        var extract = Json.Write(new { action = "extract", key });
        var jackets = Json.Write(new { action = "plan", region = "tw", locale = "zh-Hant" });
        var cold = await Run(false, jackets, Plan([key]), extract, Plan([key], "zh-Hans"), extract, Plan([missing]), extract, Plan([key, key]), extract);
        var origin = cold[1]["source"]!.AsObject();
        var probe = (string)origin["probe"]!;
        Assert.NotEqual((string?)cold[0]["source"]!["probe"], probe);
        origin.Remove("probe"); cold[0]["source"]!.AsObject().Remove("probe");
        Assert.True(JsonNode.DeepEquals(cold[0]["source"], origin));
        var item = Assert.Single(cold[1]["items"]!.AsArray())!;
        Assert.Equal(key, (string?)item["key"]);
        Assert.Equal("csharp-acb-v1", (string?)item["profile"]);
        Assert.Equal(extractions == 1, (string?)item["identity"] == (string?)cold[3]["items"]![0]!["identity"]);
        var input = Assert.Single(cold[2]["inputs"]!.AsArray())!;
        Assert.Equal((string?)Assert.Single(item["dependencies"]!.AsArray()), (string?)input["id"]);
        Assert.Equal(Crypto.Sha256(acb), (string?)input["download_sha256"]);
        Assert.Equal(Crypto.Sha256(acb), (string?)input["plain_sha256"]);
        var file = Assert.Single(cold[2]["files"]!.AsArray())!;
        Assert.Equal("M_Test.acb", (string?)file["name"]);
        Assert.Equal("application/x-cri-acb", (string?)file["media_type"]);
        Assert.Equal(Crypto.Sha256(acb), (string?)file["sha256"]);
        Assert.False(File.Exists((string)file["path"]!));
        Assert.Equal("unsupported", (string?)cold[5]["items"]![0]!["error"]);
        foreach (var index in new[] { 6, 7, 8 }) Assert.Equal("InvalidDataException", (string?)cold[index]["error"]);
        Assert.Equal(extractions, (int)cold[^1]["extractions"]!);
        Assert.Equal(extractions, (int)cold[^1]["downloads"]!);
        Assert.Equal(extractions * acb.Length, (int)cold[^1]["download_bytes"]!);
        Assert.Equal(2, (int)cold[^1]["catalog_refreshes"]!);
        var warm = await Run(false, Plan([key], known: probe), extract);
        Assert.True((bool)warm[0]["unchanged"]!);
        Assert.Equal("InvalidDataException", (string?)warm[1]["error"]);
        Assert.EndsWith(".hash", Assert.Single(requests));
        var changed = await Run(false, Plan([key, missing], known: probe));
        Assert.NotEqual(probe, (string?)changed[0]["source"]!["probe"]);
        Assert.Equal(2, changed[0]["items"]!.AsArray().Count);
        var invalid = await Run(false, Plan(null), Plan([]), Plan([Key]), Plan(["Cri/Sound/../M_Test"]), Plan(["Cri/Sound/A\\B"]), Plan(["Cri/Sound/"]));
        Assert.All(invalid.SkipLast(1), reply => Assert.Equal("InvalidDataException", (string?)reply["error"]));
        Assert.Empty(requests);
        var denied = await Run(true, Plan([key]));
        Assert.Equal("InvalidDataException", (string?)denied[0]["error"]);
        Assert.Empty(requests);

        catalog = Fixture.Catalog(512, 1234, Catalog.Plain, Worker.SplitAcbType, assetKey: key, jacketKey: missing);
        hash = Crypto.Sha256(catalog);
        var split = await Run(false, Plan([key, missing]), Json.Write(new { action = "extract", key = missing }));
        var splitItems = split[0]["items"]!.AsArray();
        var bundle = Assert.Single(Catalog.Parse(catalog).Closure(key));
        Assert.Equal(BundleIdentity.Id(bundle), (string?)Assert.Single(splitItems[0]!["dependencies"]!.AsArray()));
        Assert.Equal("unsupported", (string?)splitItems[1]!["error"]);
        Assert.Equal("InvalidDataException", (string?)split[1]["error"]);
        Assert.Equal(0, (int)split[^1]["downloads"]!);
    }

    [Fact]
    public async Task CompareAstcJacketPixels()
    {
        using var dir = new TempDirectory();
        // Synthetic 8x8 gradient encoded with astc-encoder-py; compare before WebP compression.
        var block = Convert.FromHexString(AstcBlock);
        var data = TextureTests.SerializedTexture(8, 8, 57, block);
        var bundle = Fixture.Bundle(data);
        var catalog = Catalog.Parse(Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(data), type: "UnityEngine.Texture2D", assetKey: Key));
        var path = Path.Combine(dir.Path, "texture.bundle"); File.WriteAllBytes(path, bundle);
        var job = new WorkerJob(new Config { CdnRoot = "https://cdn.invalid" }, catalog.Target(Key),
            [new(catalog.Closure(Key).Single(), path)], Path.Combine(dir.Path, "out"));
        var files = await Processes.Worker(job, dir.Path, CancellationToken.None);
        var png = files.Single(x => x.MediaType == "image/png");
        using var image = SkiaSharp.SKBitmap.Decode(File.ReadAllBytes(Path.Combine(job.Output, png.Name)));
        var rgba = image.Pixels.SelectMany(p => new[] { p.Red, p.Green, p.Blue, p.Alpha }).ToArray();
        Assert.Equal("a41798af55a99d783f1adebcdc4fb1e45824f1e842da50117cb2ce3328dd28f8", Crypto.Sha256(rgba));
        Assert.Equal(2, files.Length);
        var withTexture = job with { Output = Path.Combine(dir.Path, "music"), Mode = "jacket" };
        var exported = await Processes.Worker(withTexture, dir.Path, CancellationToken.None);
        Assert.Equal(files.Select(f => (f.Name, f.Sha256)), exported.Take(2).Select(f => (f.Name, f.Sha256)));
        var astc = Assert.Single(exported, f => f.MediaType == "application/x-unity-astc");
        Assert.Equal(png.Name, astc.Label);
        Assert.Equal(block, File.ReadAllBytes(Path.Combine(withTexture.Output, astc.Name)));
    }

    [Fact]
    public async Task StoryTextTablesEnterTextQueueWhileOtherStoryKeysStayDeferred()
    {
        const string text = "UnityEngine.TextAsset";
        var tables = new[] { "Episode", "Text", "Sound", "SoundCueSheet", "Video" }
            .Select(suffix => $"Adv/Episode/adv_script_x_01/adv_script_x_01-{suffix}").ToArray();
        string[] otherStory = ["Adv/Episode/adv_script_x_01/adv_script_x_01", "Adv/Stage/stage_1/stage_1", "Cri/Sound/adv_se_1"];
        var sources = tables.Select((key, i) => (key, $"table{i}.bundle", text))
            .Concat(otherStory.Select((key, i) => (key, $"other{i}.bundle", text))).ToArray();
        var catalog = Catalog.Parse(Fixture.CatalogAssets(1, 1,
            sources.Select(s => (s.Item1, s.Item2, s.Item3)).ToArray()));
        using var dir = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = dir.Path, CdnRoot = "https://cdn.invalid" });
        var snapshot = new Snapshot("fixture", "catalog", "tw", "zh-Hans", "v1", "https://cdn.invalid", "hash", 1);
        var (inventory, groups) = service.DescribeCatalogAssets(snapshot, catalog, skipStories: true);
        Assert.Equal(otherStory.Order(StringComparer.Ordinal), inventory.SkippedKeys["story_deferred"]);
        Assert.Equal(tables.Order(StringComparer.Ordinal),
            groups.Single(g => g.Converter == "text").Items.Select(i => i.Key).Order(StringComparer.Ordinal));
    }

    [PythonFact]
    public Task SharedTextureSurvivesAnEmptyRunner() => ReplayJacket(TextureTests.CheckerTexture(), false);

    [PythonFact]
    public Task SharedAstcTextureMatchesNnnotesOnAnEmptyRunner() =>
        ReplayJacket(TextureTests.SerializedTexture(8, 8, 57, Convert.FromHexString(AstcBlock)), true);

    [PythonFact]
    public async Task SharedGzipScoreFeedsTheMainJsonAndNnnotes()
    {
        using var dir = new TempDirectory();
        WriteMusicMaster(dir.Path);
        const string key = "Live/MusicScore/fixture";
        var data = """
            {"meta":{"version":100},"score":{"events":{"bpm":[{"t":0,"bpm":120.0}],"sig":[{"t":0,"sig":[4,4]}]},"notes":[{"t":480,"pos":5,"size":4},{"t":1440,"pos":3,"size":6}]}}
            """u8.ToArray();
        var index = await Replay(dir, Fixture.Serialized(body: data), key, "UnityEngine.TextAsset", "scores");
        var cn = index["languages"]!["zh-cn"]!;
        var tw = index["languages"]!["zh-tw"]!;
        Assert.True(JsonNode.DeepEquals(cn["entries"], tw["entries"]));
        Assert.True(JsonNode.DeepEquals(cn["facts"], tw["facts"]));
        var asset = cn["entries"]![key]!["asset"]!;
        var file = Assert.Single(asset["files"]!.AsObject());
        Assert.Equal("fixture.json", file.Key);
        Assert.Equal(Crypto.Sha256(data), (string?)file.Value!["sha256"]);
        var raw = (string)asset["raw"]!["sha256"]!;
        byte[] Blob(string sha, string ext) => File.ReadAllBytes(Path.Combine(dir.Path, "store", "store", sha[..2], sha + ext));
        Assert.Equal(data, BinaryTools.DecodeText(Blob(raw, ".gz"), data.Length * 2));
        var doc = JsonNode.Parse(Blob((string)cn["document"]!["file"]!["sha256"]!, ".json"))!;
        var chart = Assert.Single(Assert.Single(doc["songs"]!.AsArray())!["charts"]!.AsArray())!;
        Assert.Equal("nnnotes.music-data/2", (string?)doc["format"]);
        Assert.Equal(key, (string?)chart["asset"]!["key"]);
        Assert.Equal(raw, (string?)chart["asset"]!["sha256"]);
        Assert.NotEqual(Crypto.Sha256(data), raw);
        Assert.Equal(2, (int)chart["notes"]!["judged"]!);
        Assert.Equal(2500, (int)chart["musicLengthMs"]!);
        Assert.Null(chart["deck"]);
    }

    [PythonFact]
    public async Task NonStorySingleLanguageBuildUsesEightCatalogWorkers()
    {
        using var dir = new TempDirectory();
        WriteMusicMaster(dir.Path);
        const string text = "UnityEngine.TextAsset", image = "UnityEngine.Texture2D";
        var sources = Enumerable.Range(0, 8).Select(i => ($"Text/fixture{i}", $"generic{i}.bundle", text,
            Fixture.Serialized(body: System.Text.Encoding.UTF8.GetBytes($$"""{"id":{{i}}}""")))).ToList();
        sources.Add(("Live/MusicScore/fixture", "score.bundle", text, Fixture.Serialized(body: """
            {"meta":{"version":100},"score":{"events":{"bpm":[{"t":0,"bpm":120.0}],"sig":[{"t":0,"sig":[4,4]}]},"notes":[{"t":480,"pos":5,"size":4},{"t":1440,"pos":3,"size":6}]}}
            """u8.ToArray())));
        sources.Add((Key, "jacket.bundle", image, TextureTests.CheckerTexture()));
        sources.Add(("Cri/Sound/adv_voice_fixture", "story.bundle", "CriWare.Assets.CriAtomAcbAsset", Fixture.Serialized()));
        var bundles = sources.ToDictionary(item => item.Item2, item => Fixture.Bundle(item.Item4));
        var catalog = Fixture.CatalogAssets(sources.Select(item =>
            (item.Item1, item.Item2, item.Item3, bundles[item.Item2].Length, ~BinaryTools.Crc32(item.Item4))));
        var started = 0;
        var allDownloads = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        app.MapGet("/metadata", () => Results.Json(new
        {
            regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { version = "v1", resource_version = "1.3.0.102", server = new { cdnRoot = root } } }
        }));
        app.MapGet("/asset/Android/{file}", async (string file) =>
        {
            if (file == "catalog_1.3.0.102_zh-Hans.hash") return Results.Text(Crypto.Sha256(catalog));
            if (file == "catalog_1.3.0.102_zh-Hans.bin") return Results.Bytes(catalog);
            if (file == "story.bundle" || !bundles.TryGetValue(file, out var bytes)) return Results.NotFound();
            if (file.StartsWith("generic", StringComparison.Ordinal))
            {
                if (Interlocked.Increment(ref started) == 8) allDownloads.TrySetResult();
                await allDownloads.Task.WaitAsync(TimeSpan.FromSeconds(12));
            }
            return Results.Bytes(bytes);
        });
        await app.StartAsync();
        root = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var workspace = Path.GetFullPath("../../../..", AppContext.BaseDirectory);
        var config = Path.Combine(dir.Path, "source.toml");
        var runner = File.ReadAllLines(Path.Combine(workspace, "config.runner.toml"));
        var budgets = runner.TakeWhile(line => !line.StartsWith("[[", StringComparison.Ordinal))
            .Where(line => new[] { "downloads", "workers", "temp_bytes", "input_bytes", "output_bytes", "expanded_bytes", "worker_memory_bytes" }
                .Any(name => line.StartsWith(name + " =", StringComparison.Ordinal)));
        File.WriteAllLines(config, [.. budgets, "region = 'tw'", "metadata_region = 'hk-tw-mo'", "locale = 'zh-Hans'",
            $"cdn_root = '{root}'", $"version_url = '{root}/metadata'", "allow_loopback_http = true"]);
        var store = Path.Combine(dir.Path, "store");
        var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("MOENOTES_UPDATER_PYTHON")!)
        {
            WorkingDirectory = workspace,
            UseShellExecute = false,
            RedirectStandardOutput = true,
            RedirectStandardError = true
        };
        start.Environment["MOENOTES_ASSET_WORKERS"] = "8";
        foreach (var key in new[] { "MOENOTES_JP_VERSION_BROKER_URL", "MOENOTES_JP_VERSION_BROKER_TOKEN" }) start.Environment.Remove(key);
        foreach (var arg in new[] { "-B", "-m", "updater", "--assembly", typeof(AssetService).Assembly.Location,
            "--config", config, "--store", store, "--master-root", dir.Path, "--language", "zh-cn", "--scope", "all",
            "--skip-stories", "--skip-player", "--verify" }) start.ArgumentList.Add(arg);
        using var process = Process.Start(start)!;
        var stdout = process.StandardOutput.ReadToEndAsync();
        var stderr = process.StandardError.ReadToEndAsync();
        try { await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(90)); }
        catch (TimeoutException) { process.Kill(true); throw; }
        var reportText = await stdout;
        log.WriteLine(reportText);
        Assert.True(process.ExitCode == 0, reportText + await stderr);
        var report = JsonNode.Parse(reportText)!;
        var collections = report["collections"]!;
        Assert.Equal(8, started);
        Assert.Equal(10, (int)report["downloads"]!);
        Assert.Equal(10, (int)report["extractions"]!);
        Assert.Equal(8, (int)collections["assets"]!["assets"]!);
        Assert.Equal(1, (int)collections["assets"]!["catalog_batches"]!);
        Assert.Equal(1, (int)collections["assets"]!["catalog_skip_story_deferred"]!);
        Assert.Empty(report["failures"]!.AsArray());
        foreach (var collection in new[] { "jackets", "assets", "scores" })
            Assert.True(File.Exists(Path.Combine(store, "published", collection, "current.json")));
        Assert.False(File.Exists(Path.Combine(store, "published", "root", "current.json")));
    }

    [Theory]
    [InlineData("#TITLE \"test\"\r\n#ARTIST \"artist\"\r\n", "sus", "text/plain; charset=utf-8")]
    [InlineData("{\"score\":{}}", "json", "application/json")]
    public async Task ScoreWorkerPreservesPublicTextAndOnlySuppliesRawBytesInIsolation(string body, string extension, string mime)
    {
        using var dir = new TempDirectory();
        var data = System.Text.Encoding.UTF8.GetBytes(body);
        var serialized = Fixture.Serialized(body: data);
        var bundle = Fixture.Bundle(serialized);
        var catalog = Catalog.Parse(Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(serialized)));
        var path = Path.Combine(dir.Path, "score.bundle");
        File.WriteAllBytes(path, bundle);
        var job = new WorkerJob(new Config { CdnRoot = "https://cdn.invalid" }, catalog.Target(Fixture.Key),
            [new(catalog.Closure(Fixture.Key).Single(), path)], Path.Combine(dir.Path, "public"));
        var text = Assert.Single(await Processes.Worker(job, dir.Path, CancellationToken.None));
        Assert.Equal(mime, text.MediaType);
        Assert.Equal("00000." + extension, text.Name);
        Assert.Equal(Crypto.Sha256(data), text.Sha256);
        var isolated = job with { Output = Path.Combine(dir.Path, "isolated"), Mode = "score" };
        var files = await Processes.Worker(isolated, dir.Path, CancellationToken.None);
        Assert.Equal(2, files.Length);
        Assert.Equal(text, files[0]);
        Assert.Equal("application/gzip", files[1].MediaType);
        Assert.Equal(data, BinaryTools.DecodeText(File.ReadAllBytes(Path.Combine(isolated.Output, files[1].Name)), 4096));
    }

    private static void WriteMusicMaster(string root)
    {
        var folder = Directory.CreateDirectory(Path.Combine(root, "tw", "master")).FullName;
        var files = new Dictionary<string, string>();
        void Table(string name, string json)
        {
            var data = System.Text.Encoding.UTF8.GetBytes(json);
            File.WriteAllBytes(Path.Combine(folder, name), data);
            files[name] = Crypto.Sha256(data);
        }
        string[] names = ["MasterLiveMusic", "MasterLiveMusicScore", "MasterSound", "MasterSoundCueSheet", "MasterBand",
            "MasterText", "MasterCharacter", "MasterTag", "MasterLiveMusicCategory", "MasterLiveScoreRank", "MasterMemberCard",
            "MasterSupportCard", "MasterSupportCardRank", "MasterGekisouSkill", "MasterGekisouSkillEffect",
            "MasterGekisouSupportSkill", "MasterGekisouSupportSkillEffect"];
        foreach (var name in names)
        {
            var row = name switch
            {
                "MasterLiveMusic" => """{"_id":1,"_easyID":11,"_musicSoundID":2}""",
                "MasterLiveMusicScore" => """{"_id":11,"_musicScoreTextFileName":"fixture","_musicScoreLevel":3,"_fullComboCount":2}""",
                "MasterSound" => """{"_id":2,"_soundCueSheetID":3,"_cueName":"track"}""",
                "MasterSoundCueSheet" => """{"_id":3,"_cueSheetName":"sheet"}""",
                _ => ""
            };
            Table(name + ".json", "{\"_allData\":[" + row + "]}");
        }
        Table("MasterManifest.json", Json.Write(new { version = "v1", files = names.Select(n => new { name = n + ".bin", hash = files[n + ".json"] }) }));
        var entry = new { version = "v1", resource_version = "1.3.0.102" };
        var regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { path = "/tw/master/", entry, files } };
        File.WriteAllText(Path.Combine(root, "index.json"), Json.Write(new { schema_version = 1, regions }));
    }

    private async Task<JsonNode> Replay(TempDirectory dir, byte[] serialized, string key, string type, string collection)
    {
        var bundle = Fixture.Bundle(serialized);
        var catalog = Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(serialized), type: type, assetKey: key);
        var requests = new ConcurrentQueue<string>();
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        app.MapGet("/metadata", () => Results.Json(new
        {
            regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { version = "v1", resource_version = "1.3.0.102", server = new { cdnRoot = root } } }
        }));
        app.MapGet("/asset/Android/{file}", (string file) =>
        {
            requests.Enqueue(file);
            if (file == "fixture.bundle") return Results.Bytes(bundle);
            if (file is "catalog_1.3.0.102_zh-Hans.hash" or "catalog_1.3.0.102_zh-Hant.hash") return Results.Text(Crypto.Sha256(catalog));
            if (file is "catalog_1.3.0.102_zh-Hans.bin" or "catalog_1.3.0.102_zh-Hant.bin") return Results.Bytes(catalog);
            return Results.NotFound();
        });
        await app.StartAsync();
        root = app.Services.GetRequiredService<IServer>().Features.Get<IServerAddressesFeature>()!.Addresses.Single();
        var configuration = Path.Combine(dir.Path, "source.toml");
        File.WriteAllText(configuration, $"""
            region = "tw"
            metadata_region = "hk-tw-mo"
            cdn_root = "{root}"
            version_url = "{root}/metadata"
            locales = ["zh-Hans", "zh-Hant"]
            allow_loopback_http = true
            """);
        var store = Path.Combine(dir.Path, "store");
        async Task<JsonNode> Run()
        {
            var start = new ProcessStartInfo(Environment.GetEnvironmentVariable("MOENOTES_UPDATER_PYTHON")!)
            {
                WorkingDirectory = Path.GetFullPath("../../../..", AppContext.BaseDirectory),
                UseShellExecute = false,
                RedirectStandardOutput = true,
                RedirectStandardError = true
            };
            foreach (var argument in new[] { "-B", "-m", "updater", "--assembly", typeof(AssetService).Assembly.Location,
                "--config", configuration, "--store", store, "--language", "zh-cn", "--language", "zh-tw" })
                start.ArgumentList.Add(argument);
            if (collection == "scores")
                foreach (var argument in new[] { "--scope", "scores", "--master-root", dir.Path }) start.ArgumentList.Add(argument);
            using var process = Process.Start(start)!;
            var stdout = process.StandardOutput.ReadToEndAsync(); var stderr = process.StandardError.ReadToEndAsync();
            try { await process.WaitForExitAsync().WaitAsync(TimeSpan.FromSeconds(90)); }
            catch (TimeoutException) { process.Kill(true); throw; }
            var text = await stdout;
            log.WriteLine(text);
            Assert.True(process.ExitCode == 0, text + await stderr);
            return JsonNode.Parse(text)!;
        }
        var first = await Run();
        Assert.Equal(1, (int)first["downloads"]!); Assert.Equal(bundle.Length, (int)first["download_bytes"]!);
        Assert.Equal(1, (int)first["extractions"]!); Assert.Equal(1, (int)first["conversions"]!);
        Assert.True((bool)first["published"]!);
        var second = await Run();
        Assert.Equal((string?)first["revision"], (string?)second["revision"]);
        Assert.Equal(0, (int)second["downloads"]!); Assert.Equal(0, (int)second["extractions"]!);
        Assert.Equal(0, (int)second["conversions"]!); Assert.Equal(0, (int)second["puts"]!);
        Assert.Equal(2, (int)second["gets"]!);
        Assert.Single(requests, x => x == "fixture.bundle");
        Assert.Equal(2, requests.Count(x => x.EndsWith(".bin")));
        Assert.False(Directory.Exists(Path.Combine(dir.Path, "data")));
        return JsonNode.Parse(File.ReadAllBytes(Path.Combine(store, "published", collection, "versions", first["revision"] + ".json")))!;
    }

    private async Task ReplayJacket(byte[] serialized, bool astc)
    {
        using var dir = new TempDirectory();
        var index = await Replay(dir, serialized, Key, "UnityEngine.Texture2D", "jackets");
        var store = Path.Combine(dir.Path, "store");
        var entry = index["languages"]!["zh-cn"]!["entries"]![Key]!;
        var asset = entry["asset"]!;
        var music = entry["music"]!;
        Assert.Equal("0.2.7", (string?)music["recipe"]!["nnnotes"]);
        Assert.Equal(2, asset["files"]!.AsObject().Count);
        Assert.Equal(astc ? 4 : 3, Directory.GetFiles(Path.Combine(store, "store"), "*", SearchOption.AllDirectories).Length);
        Assert.DoesNotContain(Crypto.Sha256(Convert.FromHexString(AstcBlock)), index.ToJsonString());
        if (astc)
        {
            // Reference from musicdata.jacket_webp on UnityPy's decoded block, before any C# rounding.
            Assert.Equal("b3fad91bda0ef8f5a8bb16cfd8c31a654e2ec5a3d396b1d88403967b5cd56b59", (string?)music["file"]!["sha256"]);
            Assert.NotEqual((string?)asset["texture"], (string?)music["input"]);
            var texture = asset["music_texture"]!;
            Assert.Equal((string?)asset["texture"], (string?)texture["base"]);
            Assert.Equal((string?)texture["rgba_sha256"], (string?)music["input"]);
        }
        else Assert.Equal((string?)asset["texture"], (string?)music["input"]);
    }
}
