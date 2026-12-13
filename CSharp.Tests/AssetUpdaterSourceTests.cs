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

    private sealed class Replies : StringWriter
    {
        public List<JsonNode> Messages { get; } = [];
        public override Task WriteLineAsync(string? line)
        {
            var reply = JsonNode.Parse(line!)!;
            if (reply["files"] is JsonArray files)
            {
                foreach (var file in files)
                {
                    var bytes = File.ReadAllBytes((string)file!["path"]!);
                    Assert.Equal(bytes.Length, (int)file["bytes"]!);
                    Assert.Equal(Crypto.Sha256(bytes), (string?)file["sha256"]);
                }
            }
            Messages.Add(reply);
            return Task.CompletedTask;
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

    private static async Task WithCatalog(byte[] catalog, byte[] bundle, Func<Config, Task> test)
    {
        var builder = WebApplication.CreateBuilder(); builder.Logging.ClearProviders(); builder.WebHost.UseUrls("http://127.0.0.1:0");
        await using var app = builder.Build();
        string root = "";
        app.MapGet("/metadata", () => Results.Json(new
        {
            regions = new Dictionary<string, object> { ["hk-tw-mo"] = new { resource_version = "v1", server = new { cdnRoot = root } } }
        }));
        app.MapGet("/asset/Android/{file}", (string file) =>
        {
            if (file.EndsWith(".hash")) return Results.Text(Crypto.Sha256(catalog));
            if (file.EndsWith(".bin")) return Results.Bytes(catalog);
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

    [Theory]
    [InlineData("audio", "Cri/Sound/Test", "CriWare.Assets.CriAtomAcbAsset", "synthetic-tone.m4a")]
    [InlineData("video", "Cri/Video/Test", "CriWare.Assets.CriManaUsmAsset", "Test.mp4")]
    public async Task MediaUsesTheWorkerProfileAndPublicFileName(string converter, string key, string type, string name)
    {
        using var dir = new TempDirectory();
        var settings = new Config();
        byte[] data;
        if (converter == "audio")
        {
            var samples = Enumerable.Range(0, 24000).Select(i => (short)(Math.Sin(i * 0.08) * 6000)).ToArray();
            var hca = new HcaWriter().GetFile(new Pcm16FormatBuilder([samples], 48000).Build(), new HcaConfiguration { EncryptionKey = new CriHcaKey(settings.CriKey) });
            data = CriFixture.Acb(hca);
        }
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
