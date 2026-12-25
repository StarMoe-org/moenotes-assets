using System.Text;
using System.Text.Json.Nodes;
using Xunit;
namespace MoenotesAssets.Tests;

public sealed class ModelSiteTests
{
    [Fact]
    public void WritesJsonLikePython()
    {
        var doc = new PyObject
        {
            ["b"] = 1L,
            ["a"] = 1.0,
            ["f"] = (double)0.3f,
            ["inf"] = double.PositiveInfinity,
            ["ninf"] = double.NegativeInfinity,
            ["neg0"] = -0.0,
            ["s"] = "é\"\\\n\u0001",
            ["l"] = new List<object?> { true, null, 1e-5, 123456789012345.0 },
            ["o"] = new PyObject(),
        };
        Assert.Equal("{\"b\":1,\"a\":1.0,\"f\":0.30000001192092896,\"inf\":1e999,\"ninf\":-1e999,\"neg0\":-0.0,\"s\":\"é\\\"\\\\\\n\\u0001\",\"l\":[true,null,1e-05,123456789012345.0],\"o\":{}}",
            PyJson.Dumps(doc));
        Assert.Contains("/x[1]", Assert.Throws<InvalidDataException>(() => PyJson.Dumps(new PyObject { ["x"] = new List<object?> { 1.0, double.NaN } })).Message);
        var parsed = UnityTree.Obj(PyJson.Parse(PyJson.Minified(doc)));
        Assert.Equal(PyJson.Dumps(doc), PyJson.Dumps(parsed));
        Assert.IsType<long>(parsed["b"]); Assert.IsType<double>(parsed["a"]); Assert.Equal(double.PositiveInfinity, parsed["inf"]);
        Assert.Equal(new[] { "b", "a", "f", "inf", "ninf", "neg0", "s", "l", "o" }, parsed.Keys);
    }

    [Fact]
    public void SplitsLargeObjectsByTopLevelKey()
    {
        Assert.Null(Live2DModel.Split(Encoding.UTF8.GetBytes("{\"a\":1,\"b\":2}")));
        var big = new string('x', 600 * 1024);
        var doc = new PyObject { ["key"] = "k", ["nodes"] = new List<object?> { new PyObject { ["s"] = big + "\",}]{" }, 1.5 }, ["canvas"] = new PyObject { ["w"] = 1.0 } };
        var text = PyJson.Minified(doc);
        var parts = Live2DModel.Split(text)!;
        Assert.Equal(new[] { "key", "nodes", "canvas" }, parts.Select(p => p.Key));
        Assert.Equal(PyJson.Dumps(doc["nodes"]), Encoding.UTF8.GetString(parts[1].Text));
        var joined = "{" + string.Join(",", parts.Select(p => $"\"{p.Key}\":{Encoding.UTF8.GetString(p.Text)}")) + "}";
        Assert.Equal(Encoding.UTF8.GetString(text), joined);
        Assert.Null(Live2DModel.Split(PyJson.Minified(new PyObject { ["bad key"] = big, ["b"] = 1L })));
        Assert.Null(Live2DModel.Split(PyJson.Minified(new List<object?> { big, big })));
    }

    [Fact]
    public void ReadsTheMocCanvas()
    {
        var moc = new byte[0x80]; "MOC3"u8.CopyTo(moc); moc[4] = 5;
        BitConverter.GetBytes(0x60u).CopyTo(moc, 0x44);
        foreach (var (i, v) in new[] { (0, 6000f), (1, 3000f), (2, 4500f), (3, 6000f), (4, 9000f) }) BitConverter.GetBytes(v).CopyTo(moc, 0x60 + 4 * i);
        Assert.Equal("{\"pixelsPerUnit\":6000,\"originX\":3000,\"originY\":4500,\"width\":6000,\"height\":9000,\"mocVersion\":5}", PyJson.Dumps(Live2DModel.Canvas(moc)));
        Assert.Throws<InvalidDataException>(() => Live2DModel.Canvas(new byte[0x80]));
    }

    [Fact]
    public void ListsModelKeys()
    {
        var models = ModelSite.Models([
            "Character/Live2D/003_adv/adv_live2d_rana_003_casual_spring_01/model/adv_live2d_rana_003_casual_spring_01",
            "Character/Live2D/003_adv/adv_live2d_rana_003_casual_spring_01/common/motions/x",
            "Character/Live2D/mortis/live2d_mortis_01/model/live2d_mortis_01",
            "Character/Live2D/a/b/model/c",
        ]);
        Assert.Equal(new[] { "adv_live2d_rana_003_casual_spring_01", "live2d_mortis_01" }, models.Keys);
        Assert.Equal("003_adv", ModelSite.Group(models["adv_live2d_rana_003_casual_spring_01"]));
        Assert.Throws<InvalidDataException>(() => ModelSite.Models(["Character/Live2D/a/m/model/m", "Character/Live2D/b/m/model/m"]));
        Assert.Throws<InvalidDataException>(() => ModelSite.Models(["Character/Live2D/a/Big/model/Big"]));
    }

    [Fact]
    public void ModelBundlesTreatsJpRemoteAssetDirAsRemoteButRejectsOtherLocalInputs()
    {
        const string key = "Character/Live2D/003_adv/m/model/m";
        var options = new BundleOptions(new string('a', 32), "model", 1, 100);
        var catalog = new Catalog
        {
            Keys = new SortedDictionary<string, List<uint>>(StringComparer.Ordinal) { [key] = [1] },
            Locations = new Dictionary<uint, Location>
            {
                [1] = new(1, key, "https://cdn.example.invalid/model.bundle", Catalog.Crypt, "bundle", [2, 3], options),
                [2] = new(2, "jp-model-dependency", JpAssetSource.Placeholder + "character-live2d.bundle", Catalog.Crypt, "bundle", [], options),
                [3] = new(3, "apk-scripts", "{UnityEngine.AddressableAssets.Addressables.RuntimePath}/Android/shared_monoscripts.bundle", Catalog.Crypt, "bundle", [], options),
            },
        };

        Assert.Equal(new uint[] { 1, 2 }, AssetService.ModelBundles(catalog, key).Select(location => location.Id));

        catalog.Locations.Add(4, new(4, "other-local", "{UnityEngine.AddressableAssets.Addressables.RuntimePath}/Android/unsupported.bundle", Catalog.Crypt, "bundle", [], options));
        catalog.Locations[1] = catalog.Locations[1] with { Dependencies = [2, 3, 4] };
        var error = Assert.Throws<InvalidDataException>(() => AssetService.ModelBundles(catalog, key));
        Assert.Contains("Unsupported local dependency: {UnityEngine.AddressableAssets.Addressables.RuntimePath}/Android/unsupported.bundle", error.Message);
    }

    [Fact]
    public void NamesModelsFromMasterData()
    {
        var master = new Dictionary<string, JsonArray>
        {
            ["MasterCharacterCostume"] = [
                new JsonObject { ["_id"] = 1, ["_characterID"] = 3, ["_live2dPath"] = "003_adv/a/model/a" },
                new JsonObject { ["_id"] = 2, ["_characterID"] = 3, ["_live2dPath"] = "003_adv/a/model/a" },
                new JsonObject { ["_id"] = 3, ["_characterID"] = 3, ["_live2dPath"] = "shared/s/model/s" },
                new JsonObject { ["_id"] = 4, ["_characterID"] = 4, ["_live2dPath"] = "shared/s/model/s" },
                new JsonObject { ["_id"] = 5, ["_characterID"] = 5, ["_live2dPath"] = "005/n/model/n" },
                new JsonObject { ["_id"] = 6, ["_characterID"] = 3, ["_live2dPath"] = "" },
            ],
            ["MasterCharacter"] = [new JsonObject { ["_id"] = 3, ["_nameTextID"] = "chara_3" }, new JsonObject { ["_id"] = 4, ["_nameTextID"] = "chara_4" }, new JsonObject { ["_id"] = 5, ["_nameTextID"] = "none" }],
            ["MasterText"] = [new JsonObject { ["_id"] = "chara_3", ["_japanese"] = "要 楽奈", ["_traditionalChinese"] = "要樂奈", ["_english"] = "" }],
        };
        var names = ModelSite.Names(master, "zh-Hant");
        var entry = Assert.Single(names);
        Assert.Equal(ModelSite.Live2DPrefix + "003_adv/a/model/a", entry.Key);
        Assert.Equal("{\"character\":3,\"names\":{\"ja\":\"要 楽奈\",\"zh-Hant\":\"要樂奈\"},\"label\":\"要樂奈\"}", entry.Value.ToJsonString(new() { Encoder = System.Text.Encodings.Web.JavaScriptEncoder.UnsafeRelaxedJsonEscaping }));
        Assert.False(ModelSite.Names(master, "ko").Single().Value.ContainsKey("label"));
    }

    [Fact]
    public void SelectsTheShaderProgramsOfTheMaterials()
    {
        ShaderDump.Variant V(int n, params string[] keywords) => new($"S/gles3/s0p0_vertex_{n}.glsl", 0, 0, "vertex", [.. keywords], []);
        var dumps = new Dictionary<string, ShaderDump.Dump>
        {
            ["S"] = new("S", "CAB-x", new PyObject(), [V(0), V(1, "CUBISM_MASK_ON"), V(2, "CUBISM_INVERT_ON"), V(3, "CUBISM_INVERT_ON", "CUBISM_MASK_ON")]),
        };
        PyObject M(params string[] keywords) => new() { ["shader"] = new PyObject { ["shader"] = "S" }, ["keywords"] = keywords.Cast<object?>().ToList() };
        // keywords no program uses (a global keyword such as _ADDITIONAL_LIGHTS) are ignored
        Assert.Equal(new[] { "S.json", "S/gles3/s0p0_vertex_0.glsl", "S/gles3/s0p0_vertex_3.glsl" },
            ShaderDump.Files(dumps, [M(), M("CUBISM_MASK_ON", "CUBISM_INVERT_ON"), M("_OTHER")]));
        Assert.Throws<InvalidDataException>(() => ShaderDump.Files(dumps, [new PyObject { ["shader"] = new PyObject { ["shader"] = "T" }, ["keywords"] = new List<object?>() }]));
        var story = new Dictionary<string, ShaderDump.Dump>
        {
            ["S"] = new("S", "CAB-x", new PyObject(), [V(0), V(4, "_ADDITIONAL_LIGHTS_VERTEX")]),
        };
        Assert.Equal(new[] { "S.json", "S/gles3/s0p0_vertex_0.glsl", "S/gles3/s0p0_vertex_4.glsl" },
            ShaderDump.Files(story, [M()], Live2DModel.StoryKeywords));
        Assert.Equal(new[] { "S.json", "S/gles3/s0p0_vertex_0.glsl" }, ShaderDump.Files(story, [M()]));
    }

    [Fact]
    public void DetectsMotionSyncOnThePrefabRoot()
    {
        PyObject P(params (string Path, string Type, bool Class)[] nodes) => new()
        {
            ["nodes"] = nodes.Select(n => (object?)new PyObject
            {
                ["path"] = n.Path,
                ["components"] = new List<object?> { n.Class ? new PyObject { ["class"] = n.Type } : new PyObject { ["type"] = n.Type } },
            }).ToList(),
        };
        Assert.Equal(2, Live2DModel.Format);
        Assert.True(Live2DModel.HasMotionSync(P(
            ("root", "CubismMotionSyncController", true), ("root", "Live2DMotionSyncCriAudioInput", true), ("root/child", "Other", false))));
        Assert.False(Live2DModel.HasMotionSync(P(("root", "CubismMotionSyncController", true))));
        Assert.False(Live2DModel.HasMotionSync(P(
            ("root", "CubismMotionSyncController", true), ("root/child", "Live2DMotionSyncCriAudioInput", true))));
    }

    [Fact]
    public async Task RechecksApkContentWhenLengthAndTimestampAreUnchanged()
    {
        using var dir = new TempDirectory();
        var apk = Path.Combine(dir.Path, "base.apk");
        await using var service = new AssetService(new Config
        {
            DataDir = Path.Combine(dir.Path, "data"),
            Apk = apk,
            CdnRoot = "https://cdn.example.invalid/prod"
        });
        var stamp = new DateTime(2026, 1, 1, 0, 0, 0, DateTimeKind.Utc);
        foreach (var bytes in new[] { "one"u8.ToArray(), "two"u8.ToArray() })
        {
            File.WriteAllBytes(apk, bytes);
            File.SetLastWriteTimeUtc(apk, stamp);
            var hash = Crypto.Sha256(bytes);
            var cached = Path.Combine(service.ApkDataRoot, hash);
            Directory.CreateDirectory(cached);
            File.WriteAllText(Path.Combine(cached, ApkData.Manifest), new JsonObject
            {
                ["format"] = ApkData.Format,
                ["apk"] = new JsonObject { ["sha256"] = hash }
            }.ToJsonString());
            Assert.Equal((cached, hash), await service.EnsureApkData(CancellationToken.None));
            Assert.Equal((cached, hash), await service.EnsureApkData(CancellationToken.None));
        }
    }

    [Fact]
    public void ModelInputsTrackCatalogHashAndApkIndependentlyOfBundleOrder()
    {
        using var dir = new TempDirectory();
        var target = new Location(0, "Character/Live2D/003_adv/m/model/m", "m.prefab", "", "", [], null);
        var options = new BundleOptions(new string('a', 32), "model", 0, 100);
        var model = new Location(1, "model", "model.bundle", Catalog.Plain, "", [], options);
        var shared = model with { Id = 2, Internal = "shared.bundle" };
        var changed = model with { Options = options with { Hash = new string('b', 32) } };
        var apk = Crypto.Sha256("apk"u8);
        var inputs = ModelSite.Inputs(apk, target, [model, shared]);
        Directory.CreateDirectory(Path.Combine(dir.Path, "models"));
        File.WriteAllText(Path.Combine(dir.Path, "models", "m.json"), new JsonObject { ["inputs"] = inputs }.ToJsonString());
        Assert.False(ModelSite.NeedsBuild(dir.Path, "m", false, ModelSite.Inputs(apk, target, [shared, model])));
        Assert.True(ModelSite.NeedsBuild(dir.Path, "m", false, ModelSite.Inputs(Crypto.Sha256("new"u8), target, [model, shared])));
        Assert.True(ModelSite.NeedsBuild(dir.Path, "m", false, ModelSite.Inputs(apk, target, [changed, shared])));
    }

    [Fact]
    public void PublishesModelsNextToCharts()
    {
        using var dir = new TempDirectory(); var root = Path.Combine(dir.Path, "site"); var work = Path.Combine(dir.Path, "work");
        Directory.CreateDirectory(Path.Combine(work, "textures"));
        var prefab = PyJson.Minified(new PyObject { ["key"] = "k", ["nodes"] = new List<object?> { new string('n', 600 * 1024) }, ["canvas"] = new PyObject() });
        File.WriteAllBytes(Path.Combine(work, "m.prefab.json"), prefab);
        File.WriteAllBytes(Path.Combine(work, "model.json"), "{\"format\":1}"u8.ToArray());
        File.WriteAllBytes(Path.Combine(work, "textures", "t.png"), [1, 2, 3]);
        File.WriteAllBytes(Path.Combine(work, Live2DModel.SummaryFile), PyJson.Minified(new PyObject
        {
            ["canvas"] = new PyObject { ["width"] = 6000.0 },
            ["textures"] = new List<object?> { "textures/t.png" },
            ["nodes"] = 3L,
        }));
        var key = "Character/Live2D/003_adv/m/model/m";
        var names = new JsonObject { ["character"] = 3, ["names"] = new JsonObject { ["ja"] = "x" }, ["label"] = "x" };
        var result = ModelSite.Ingest(root, "m", key, work, ["model.json", "m.prefab.json", "textures/t.png"], names, "inputs-1");
        Assert.Equal(3, (int)result["files"]!);
        Directory.CreateDirectory(Path.Combine(root, "assets")); File.WriteAllBytes(Path.Combine(root, "assets", "0000.json"), [0]);
        var index = ChartSite.WriteIndex(root);
        Assert.Equal((0, 1, 1), ((int)index["charts"]!, (int)index["models"]!, (int)index["removedAssets"]!));   // the orphan only
        var models = JsonNode.Parse(File.ReadAllText(Path.Combine(root, "models.json")))!["models"]!.AsArray();
        var item = Assert.Single(models)!;
        Assert.Equal(("m", "models/m.json", "003_adv", 3, "x", 1), ((string)item["id"]!, (string)item["manifest"]!, (string)item["group"]!, (int)item["nodes"]!, (string)item["label"]!, (int)item["textures"]!));
        var manifest = JsonNode.Parse(File.ReadAllText(Path.Combine(root, "models", "m.json")))!;
        var parts = manifest["files"]!["m.prefab.json"]!["parts"]!.AsArray();
        Assert.Equal(new[] { "key", "nodes", "canvas" }, parts.Select(p => (string)p![0]!));
        Assert.All(parts, p => Assert.True(File.Exists(Path.Combine(root, (string)p![1]!))));
        Assert.Equal("6000.0", manifest["model"]!["canvas"]!["width"]!.ToJsonString());
        Assert.False(ModelSite.NeedsBuild(root, "m", false, "inputs-1"));
        Assert.True(ModelSite.NeedsBuild(root, "m", false, "inputs-2"));
        Assert.True(ModelSite.NeedsBuild(root, "m", true, "inputs-1"));
        Assert.False(ModelSite.RefreshNames(root, "m", names));
        Assert.True(ModelSite.RefreshNames(root, "m", null));
        Assert.Null(JsonNode.Parse(File.ReadAllText(Path.Combine(root, "models", "m.json")))!["model"]!["label"]);
    }

    [Fact]
    public async Task StoryModelBuildReusesSiteAndPersistentCacheAndRebuildsOnInputChanges()
    {
        using var dir = new TempDirectory();
        var siteRoot = Path.Combine(dir.Path, "site");
        var cacheRoot = Path.Combine(dir.Path, "model-site-cache");
        var key = "Character/Live2D/003_adv/m/model/m";
        var workerCalls = 0;

        async Task RunWorker(string inputs, CancellationToken token)
        {
            workerCalls++;
            var work = Path.Combine(dir.Path, "work-" + workerCalls);
            Directory.CreateDirectory(Path.Combine(work, "textures"));
            var prefab = PyJson.Minified(new PyObject { ["key"] = "k", ["nodes"] = new List<object?> { new string('n', 600 * 1024) }, ["canvas"] = new PyObject() });
            File.WriteAllBytes(Path.Combine(work, "m.prefab.json"), prefab);
            File.WriteAllBytes(Path.Combine(work, "model.json"), Encoding.UTF8.GetBytes("{\"format\":1,\"rev\":" + workerCalls + "}"));
            File.WriteAllBytes(Path.Combine(work, "textures", "t.png"), [1, 2, 3]);
            File.WriteAllBytes(Path.Combine(work, Live2DModel.SummaryFile), PyJson.Minified(new PyObject
            {
                ["canvas"] = new PyObject { ["width"] = 6000.0 },
                ["textures"] = new List<object?> { "textures/t.png" },
                ["nodes"] = 3L,
            }));
            ModelSite.Ingest(siteRoot, "m", key, work, ["model.json", "m.prefab.json", "textures/t.png"], null, inputs);
            await Task.CompletedTask;
        }
        var inputs1 = ModelSite.Inputs(new string('a', 64), new Location(1, key, "m.prefab", "", "", [], null), []);
        var inputs2 = ModelSite.Inputs(new string('b', 64), new Location(1, key, "m.prefab", "", "", [], null), []);

        Assert.True(await ModelSite.EnsureBuiltAsync(siteRoot, cacheRoot, "m", inputs1, false, ct => RunWorker(inputs1, ct)));
        Assert.Equal(1, workerCalls);
        var firstManifest = File.ReadAllBytes(Path.Combine(siteRoot, "models", "m.json"));
        Assert.False(await ModelSite.EnsureBuiltAsync(siteRoot, cacheRoot, "m", inputs1, false, ct => RunWorker(inputs1, ct)));
        Assert.Equal(1, workerCalls);

        // stories_only wipes ChartSiteRoot: the persistent cache restores manifest and every direct/parts asset without a worker.
        Directory.Delete(siteRoot, recursive: true);
        Assert.True(ModelSite.NeedsBuild(siteRoot, "m", false, inputs1));
        Assert.False(await ModelSite.EnsureBuiltAsync(siteRoot, cacheRoot, "m", inputs1, false, ct => RunWorker(inputs1, ct)));
        Assert.Equal(1, workerCalls);
        Assert.Equal(firstManifest, File.ReadAllBytes(Path.Combine(siteRoot, "models", "m.json")));
        Assert.False(ModelSite.NeedsBuild(siteRoot, "m", false, inputs1));
        var restored = JsonNode.Parse(firstManifest)!["files"]!.AsObject();
        foreach (var (name, entry) in restored)
        {
            if (entry!["asset"] != null)
                Assert.True(File.Exists(Path.Combine(siteRoot, ((string)entry["asset"]!).Replace('/', Path.DirectorySeparatorChar))), name);
            foreach (var part in entry["parts"]?.AsArray() ?? new JsonArray())
                Assert.True(File.Exists(Path.Combine(siteRoot, ((string)part![1]!).Replace('/', Path.DirectorySeparatorChar))), name);
        }
        var (count, _) = ModelSite.WriteIndex(siteRoot);
        Assert.Equal(1, count);

        // A changed input hash misses both caches and invokes the worker again.
        Assert.True(await ModelSite.EnsureBuiltAsync(siteRoot, cacheRoot, "m", inputs2, false, ct => RunWorker(inputs2, ct)));
        Assert.Equal(2, workerCalls);
        Assert.False(ModelSite.NeedsBuild(siteRoot, "m", false, inputs2));
        Assert.True(ModelSite.NeedsBuild(siteRoot, "m", false, inputs1));
    }

    /// With MOENOTES_MODEL_ORACLE=<an nnnotes `web --live2d` site> and MOENOTES_MODEL_SITE=<a site built here>: every model of
    /// the oracle stores the same files, and the same assets apart from PNG encodings.
    [Fact]
    public void MatchesTheReferenceSite()
    {
        var oracle = Environment.GetEnvironmentVariable("MOENOTES_MODEL_ORACLE"); var site = Environment.GetEnvironmentVariable("MOENOTES_MODEL_SITE");
        if (string.IsNullOrEmpty(oracle) || string.IsNullOrEmpty(site)) return;
        var failures = new List<string>(); var count = 0;
        foreach (var path in Directory.GetFiles(Path.Combine(oracle, "models"), "*.json").Order(StringComparer.Ordinal))
        {
            count++;
            var expected = JsonNode.Parse(File.ReadAllText(path))!["files"]!.AsObject();
            var ours = Path.Combine(site, "models", Path.GetFileName(path));
            if (!File.Exists(ours)) { failures.Add($"{Path.GetFileName(path)}: missing"); continue; }
            var actual = JsonNode.Parse(File.ReadAllText(ours))!["files"]!.AsObject();
            if (!expected.Select(p => p.Key).Order(StringComparer.Ordinal).SequenceEqual(actual.Select(p => p.Key).Order(StringComparer.Ordinal))) { failures.Add($"{Path.GetFileName(path)}: other files"); continue; }
            foreach (var (file, entry) in expected)
                if (!file.EndsWith(".png", StringComparison.Ordinal) && entry!.ToJsonString() != actual[file]!.ToJsonString()) failures.Add($"{Path.GetFileName(path)}: {file}");
        }
        Assert.True(count > 0, "no models in the oracle site");
        Assert.True(failures.Count == 0, $"{failures.Count} differences in {count} models:\n" + string.Join("\n", failures.Take(20)));
    }

    [Fact]
    public void GzipEncodedModelsVerifyManifestFormatsAndSurviveCacheRoundTrip()
    {
        using var dir = new TempDirectory();
        var siteRoot = Path.Combine(dir.Path, "site");
        var cacheRoot = Path.Combine(dir.Path, "cache");
        var work = Path.Combine(dir.Path, "work");
        Directory.CreateDirectory(Path.Combine(work, "textures"));

        var modelDoc = new PyObject { ["format"] = 2L, ["name"] = "m", ["pad"] = new string('x', 4000) };
        File.WriteAllBytes(Path.Combine(work, "model.json"), PyJson.Minified(modelDoc));
        var prefabDoc = new PyObject
        {
            ["key"] = "模型キー",
            ["nodes"] = new List<object?> { new string('あ', 600 * 1024) },
            ["canvas"] = new PyObject { ["w"] = 0.2f },
        };
        var prefabRaw = PyJson.Minified(prefabDoc);
        File.WriteAllBytes(Path.Combine(work, "m.prefab.json"), prefabRaw);
        File.WriteAllBytes(Path.Combine(work, "tiny.json"), "{}"u8.ToArray());
        File.WriteAllBytes(Path.Combine(work, "m.moc3"), Encoding.UTF8.GetBytes(new string('m', 16000)));
        var png = new byte[2048]; new Random(7).NextBytes(png);
        File.WriteAllBytes(Path.Combine(work, "textures", "t.png"), png);
        File.WriteAllBytes(Path.Combine(work, Live2DModel.SummaryFile), PyJson.Minified(new PyObject
        {
            ["canvas"] = Live2DModel.Canvas(CanvasMoc()),
            ["textures"] = new List<object?> { "textures/t.png" },
            ["nodes"] = 1L,
        }));
        var key = "Character/Live2D/003_adv/m/model/m";
        ModelSite.Ingest(siteRoot, "m", key, work, ["model.json", "m.prefab.json", "tiny.json", "m.moc3", "textures/t.png"], null, "inputs-gz");

        var manifestPath = Path.Combine(siteRoot, "models", "m.json");
        var manifest = JsonNode.Parse(File.ReadAllBytes(manifestPath))!;
        Assert.Equal(ModelSite.ManifestFormat, (int)manifest["format"]!);
        Assert.Equal(3, ModelSite.ManifestFormat);
        Assert.Equal(2, ModelSite.Format);
        Assert.Contains("\"format\":2", Encoding.UTF8.GetString(ReadLogicalFile(siteRoot, manifest["files"]!["model.json"]!)));

        var (count, used) = ModelSite.WriteIndex(siteRoot);
        Assert.Equal(1, count);
        var index = JsonNode.Parse(File.ReadAllBytes(Path.Combine(siteRoot, "models.json")))!;
        Assert.Equal(2, (int)index["format"]!);
        Assert.NotEmpty(used);

        var files = manifest["files"]!.AsObject();
        var prefabParts = files["m.prefab.json"]!["parts"]!.AsArray();
        Assert.True(prefabParts.Count >= 2);
        Assert.Contains(prefabParts, p => p!.AsArray().Count == 4);
        Assert.Equal(prefabRaw.Length, (int)files["m.prefab.json"]!["size"]!);
        Assert.True((int)files["m.prefab.json"]!["size"]! > 0);
        Assert.Null(files["tiny.json"]!["stored"]);
        Assert.Null(files["textures/t.png"]!["stored"]);
        Assert.True(files["m.moc3"]!["stored"] != null);
        foreach (var entry in files.Select(p => p.Value)) VerifyEntry(siteRoot, entry!);

        Assert.True(ModelSite.SaveToCache(cacheRoot, siteRoot, "m", "inputs-gz"));
        Directory.Delete(siteRoot, recursive: true);
        Assert.True(ModelSite.TryRestoreFromCache(cacheRoot, siteRoot, "m", "inputs-gz"));
        Assert.False(ModelSite.NeedsBuild(siteRoot, "m", false, "inputs-gz"));
        Assert.Equal(File.ReadAllBytes(manifestPath), File.ReadAllBytes(Path.Combine(siteRoot, "models", "m.json")));
        foreach (var entry in files.Select(p => p.Value)) VerifyEntry(siteRoot, entry!);

        // A corrupted cached .gz blob must be rejected by verification instead of poisoning the site.
        var gzAsset = files["m.moc3"]!["asset"]!.GetValue<string>();
        var cachedGz = Path.Combine(cacheRoot, gzAsset.Replace('/', Path.DirectorySeparatorChar));
        File.WriteAllBytes(cachedGz, new byte[new FileInfo(cachedGz).Length]);
        Assert.False(ModelSite.TryRestoreFromCache(cacheRoot, Path.Combine(dir.Path, "site2"), "m", "inputs-gz"));

        static byte[] CanvasMoc()
        {
            var moc = new byte[0x80]; "MOC3"u8.CopyTo(moc); moc[4] = 5;
            BitConverter.GetBytes(0x60u).CopyTo(moc, 0x44);
            foreach (var (i, v) in new[] { (0, 6000f), (1, 0f), (2, 0f), (3, 12000f), (4, 9000f) }) BitConverter.GetBytes(v).CopyTo(moc, 0x60 + 4 * i);
            return moc;
        }
    }

    internal static byte[] DecodeAsset(string root, string asset, long size, long? stored)
    {
        var disk = File.ReadAllBytes(Path.Combine(root, asset.Replace('/', Path.DirectorySeparatorChar)));
        return SiteEncoding.DecodeAndVerify(asset, disk, size, stored);
    }

    static byte[] ReadLogicalFile(string root, JsonNode entry)
    {
        if (entry["asset"] is { } asset)
            return DecodeAsset(root, asset.GetValue<string>(), ChartSite.Integer(entry["size"]), entry["stored"] is { } st ? ChartSite.Integer(st) : null);
        using var output = new MemoryStream(); output.WriteByte((byte)'{'); var first = true;
        foreach (var partNode in entry["parts"]!.AsArray())
        {
            var part = partNode!.AsArray();
            if (!first) output.WriteByte((byte)','); first = false;
            var keyBytes = System.Text.Json.JsonSerializer.SerializeToUtf8Bytes(part[0]!.GetValue<string>());
            output.Write(keyBytes); output.WriteByte((byte)':');
            output.Write(DecodeAsset(root, part[1]!.GetValue<string>(), ChartSite.Integer(part[2]), part.Count > 3 ? ChartSite.Integer(part[3]) : null));
        }
        output.WriteByte((byte)'}'); return output.ToArray();
    }

    internal static void VerifyEntry(string root, JsonNode entryNode)
    {
        var entry = entryNode.AsObject();
        if (entry["asset"] is { } assetNode)
        {
            var asset = assetNode.GetValue<string>();
            var size = ChartSite.Integer(entry["size"]);
            long? stored = entry["stored"] is { } st ? ChartSite.Integer(st) : null;
            if (stored.HasValue) Assert.EndsWith(".gz", asset);
            var raw = DecodeAsset(root, asset, size, stored);
            Assert.Equal(size, raw.Length);
            return;
        }
        var rebuilt = ReadLogicalFile(root, entry);
        Assert.Equal(ChartSite.Integer(entry["size"]), rebuilt.LongLength);
        Assert.NotNull(System.Text.Json.Nodes.JsonNode.Parse(rebuilt));
    }

}
