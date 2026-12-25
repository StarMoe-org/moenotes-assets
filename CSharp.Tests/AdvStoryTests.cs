using System.Collections;
using System.IO.Compression;
using System.Security.Cryptography;
using System.Text;
using Xunit;

namespace MoenotesAssets.Tests;

public sealed class AdvStoryTests
{
    private static byte[] Json(string value) => Encoding.UTF8.GetBytes(value);
    private static PyObject Obj(object? value) => UnityTree.Obj(value);
    private static PyObject Row(long id, params (string Key, object? Value)[] fields)
    {
        var row = new PyObject { ["_id"] = id };
        foreach (var (key, value) in fields) row[key] = value;
        return row;
    }
    private static AdvStory.Shard Shard(params PyObject[] rows) => new([], rows);
    private static AdvStory.Shards Shards(AdvStory.Shard? text = null, AdvStory.Shard? sound = null,
        AdvStory.Shard? cues = null, AdvStory.Shard? video = null) =>
        new(text ?? AdvStory.Shard.Empty, sound ?? AdvStory.Shard.Empty, cues ?? AdvStory.Shard.Empty, video ?? AdvStory.Shard.Empty);
    private static byte[] Gzip(byte[] input)
    {
        using var output = new MemoryStream();
        using (var gzip = new GZipStream(output, CompressionLevel.Optimal, true)) gzip.Write(input);
        return output.ToArray();
    }

    [Fact]
    public void ParsePayloadAcceptsPlainGzipAndUtf8BomAndEnforcesLimit()
    {
        var plain = Json("{\"日本語\":\"音声\",\"n\":1}");
        var expected = "{\"日本語\":\"音声\",\"n\":1}";
        Assert.Equal(expected, PyJson.Dumps(AdvStory.ParsePayload(plain)));
        Assert.Equal(expected, PyJson.Dumps(AdvStory.ParsePayload(Gzip(plain))));
        Assert.Equal(expected, PyJson.Dumps(AdvStory.ParsePayload([0xEF, 0xBB, 0xBF, .. plain])));
        Assert.ThrowsAny<Exception>(() => AdvStory.ParsePayload(Json("{bad")));
        Assert.ThrowsAny<Exception>(() => AdvStory.ParsePayload(plain, plain.Length - 1));
    }

    [Fact]
    public void ParseShardDefaultsMissingCollectionsAndRejectsInvalidRows()
    {
        var empty = AdvStory.ParseShard(null);
        Assert.Empty(empty.Header); Assert.Empty(empty.Rows);
        Assert.Empty(AdvStory.ParseShard(Json("  \n\t ")).Rows);

        var shard = AdvStory.ParseShard(Json("{\"_header\":[{\"name\":\"h\"}],\"_allData\":[{\"_id\":1,\"text\":\"x\"}]}"));
        Assert.Equal("h", shard.Header[0]["name"]);
        Assert.Equal(1L, shard.Rows[0]["_id"]);
        Assert.Empty(AdvStory.ParseShard(Json("{}")).Header);
        Assert.Throws<InvalidDataException>(() => AdvStory.ParseShard(Json("{\"_allData\":{}}")));
        Assert.Throws<InvalidDataException>(() => AdvStory.ParseShard(Json("{\"_allData\":[1]}")));
    }

    [Fact]
    public void ParseShardsKeepsAllFourShardKindsIndependent()
    {
        var payloads = new AdvStory.ShardPayloads(
            Text: Json("{\"_allData\":[{\"_id\":1,\"kind\":\"text\"}]}"),
            Sound: Gzip(Json("{\"_allData\":[{\"_id\":2,\"kind\":\"sound\"}]}")),
            SoundCueSheet: Json("{\"_allData\":[{\"_id\":3,\"kind\":\"cue\"}]}"),
            Video: Json("{\"_allData\":[{\"_id\":4,\"kind\":\"video\"}]}"));
        var shards = AdvStory.ParseShards(payloads);
        Assert.Equal("text", shards.Text.Rows[0]["kind"]);
        Assert.Equal("sound", shards.Sound.Rows[0]["kind"]);
        Assert.Equal("cue", shards.CueSheets.Rows[0]["kind"]);
        Assert.Equal("video", shards.Video.Rows[0]["kind"]);
    }

    [Fact]
    public void CommandCollectionAcceptsPyObjectAndRawCollection()
    {
        var a = new PyObject { ["Index"] = 2L, ["Command"] = 99L };
        var b = new PyObject { ["Index"] = 3L, ["Command"] = 1L };
        Assert.Same(a, AdvStory.CommandCollection(new PyObject { ["Collection"] = new List<object?> { a } })[0]);
        Assert.Same(b, AdvStory.CommandCollection(new List<object?> { b })[0]);
        Assert.ThrowsAny<Exception>(() => AdvStory.CommandCollection(new PyObject()));
    }

    [Fact]
    public void EnrichCommandsAddsStableDefaultsAndUsesLastDuplicateShardId()
    {
        var command = new PyObject
        {
            ["Index"] = 7L,
            ["Command"] = 999L,
            ["VoiceIDs"] = new List<object?> { 5L, 6L },
            ["AdvTextID"] = 8L,
            ["zero"] = 0L,
            ["false"] = false,
            ["empty"] = "",
            ["none"] = null,
            ["emptyList"] = new List<object?>(),
            ["emptyObject"] = new PyObject(),
            ["keep"] = "yes",
        };
        var shards = Shards(
            text: Shard(Row(8, ("_japanese", "日本語"), ("_english", "English"), ("_traditionalChinese", "繁體"), ("_simplifiedChinese", "简体"), ("_korean", "한국어"))),
            sound: Shard(Row(5, ("_cueName", "old")), Row(5, ("_cueName", "new"))));
        var result = AdvStory.EnrichCommands([command], shards);
        Assert.Single(result);
        var enriched = result[0];
        Assert.Equal(7L, enriched["i"]); Assert.Equal("Cmd999", enriched["cmd"]); Assert.Equal(999L, enriched["raw"]);
        Assert.False(enriched.ContainsKey("name"));
        Assert.False(enriched.ContainsKey("zero")); Assert.False(enriched.ContainsKey("false"));
        Assert.False(enriched.ContainsKey("empty")); Assert.False(enriched.ContainsKey("none")); Assert.False(enriched.ContainsKey("emptyList"));
        Assert.IsType<PyObject>(enriched["emptyObject"]); Assert.Equal("yes", enriched["keep"]);
        Assert.Equal(new object?[] { "new" }, ((IEnumerable<object?>)enriched["voiceCues"]!).ToArray());
        Assert.Equal("日本語", Obj(enriched["lines"])["japanese"]);
        Assert.Equal("English", Obj(enriched["lines"])["english"]);
        Assert.Equal("繁體", Obj(enriched["lines"])["traditionalChinese"]);
        Assert.Equal("简体", Obj(enriched["lines"])["simplifiedChinese"]);
        Assert.Equal("한국어", Obj(enriched["lines"])["korean"]);
    }

    [Fact]
    public void ClosureLoadsRealCommandResourcesSortsDeduplicatesAndKeepsMissingKeys()
    {
        var collection = new PyObject[]
        {
            new() { ["Command"] = 23L, ["TargetAssetName"] = "char/a" },
            new() { ["Command"] = 25L, ["TargetAssetName"] = "stage/a" },
            new() { ["Command"] = 23L, ["TargetAssetName"] = "char/a" },
            new() { ["Command"] = 54L, ["TargetAssetName"] = "fx/a", ["TargetName"] = "instance" },
            new() { ["Command"] = 54L, ["TargetAssetName"] = "fx/ignored" },
            new() { ["Command"] = 23L, ["TargetAssetName"] = "ignored", ["IgnoreData"] = true },
        };
        var resources = AdvStory.Closure(collection, address => address == "Adv/Stage/stage/a");
        Assert.Equal(3, resources.Length);
        Assert.Equal(resources.OrderBy(r => r.Kind, StringComparer.Ordinal).ThenBy(r => r.Address, StringComparer.Ordinal), resources);
        Assert.Equal(resources.Length, resources.Select(r => (r.Kind, r.Address)).Distinct().Count());
        Assert.Contains(resources, r => r.Kind == "live2d" && r.Address == "Character/Live2D/char/a" && !r.Present);
        Assert.Contains(resources, r => r.Kind == "stage" && r.Address == "Adv/Stage/stage/a" && r.Present);
        Assert.Contains(resources, r => r.Kind == "effect" && r.Address == "Adv/Effect/fx/a" && !r.Present);
    }

    [Fact]
    public void ClosureAppliesTransitionTimelineAndTalkWindowFallbacks()
    {
        var rows = new PyObject[]
        {
            new() { ["Command"] = 5L },
            new() { ["Command"] = 6L, ["TargetAssetName"] = "fade/in" },
            new() { ["Command"] = 45L, ["TargetName"] = "timeline/main" },
            new() { ["Command"] = 35L },
        };
        var resources = AdvStory.Closure(rows, _ => false, defaultTransition: () => "default/fade");
        Assert.Equal(4, resources.Length);
        Assert.Contains(resources, r => r.Kind == "transition" && r.Address == "Adv/Transition/default/fade");
        Assert.Contains(resources, r => r.Kind == "transition" && r.Address == "Adv/Transition/fade/in");
        Assert.Contains(resources, r => r.Kind == "timeline" && r.Address == "Adv/Timeline/timeline/main");
        Assert.Contains(resources, r => r.Kind == "talkwindow" && r.Address == "EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow");
        Assert.Throws<InvalidDataException>(() => AdvStory.Closure([new PyObject { ["Command"] = 5L }], _ => false));
    }

    [Fact]
    public void ClosureResolvesVideoAndChatAndRejectsUnsafeTargets()
    {
        var rows = new PyObject[]
        {
            new() { ["Command"] = 26L, ["VideoID"] = 4L },
            new() { ["Command"] = 36L, ["TargetChatID"] = 7L },
            new() { ["Command"] = 37L, ["TargetChatID"] = 8L },
        };
        var chats = new Dictionary<long, PyObject>
        {
            [7] = new() { ["_chatWindowAssetName"] = "chat/window" },
            [8] = new() { ["_chatIconAssetName"] = "chat/icon" },
        };
        var video = Shard(Row(4, ("_assetName", "movie/opening")));
        var resources = AdvStory.Closure(rows, _ => true, video, id => chats[id]);
        Assert.Equal(3, resources.Length);
        Assert.Contains(resources, r => r.Kind == "video" && r.Address == "Cri/Video/movie/opening" && r.Present);
        Assert.Contains(resources, r => r.Kind == "chatwindow" && r.Address == "Adv/Chat/Prefabs/chat/window" && r.Present);
        Assert.Contains(resources, r => r.Kind == "chaticon" && r.Address == "Adv/Chat/Icon/chat/icon" && r.Present);
        Assert.Throws<InvalidDataException>(() => AdvStory.Closure([new PyObject { ["Command"] = 36L, ["TargetChatID"] = 7L }], _ => false));
        Assert.Throws<InvalidDataException>(() => AdvStory.Closure([new PyObject { ["Command"] = 23L, ["TargetAssetName"] = "https://evil" }], _ => false));
    }

    [Fact]
    public void RequirePathRejectsTraversalUrlsAndAmbiguousSegments()
    {
        foreach (var path in new[] { "../x", "a/../x", "./x", "/root/x", "https://host/x", "a:b", "a\\b", "a//b", "a/%2e%2e/b", "a?x", "a#x", "a\u0001b", "" })
            Assert.Throws<InvalidDataException>(() => AdvStory.RequirePath(path));
        const string safe = "Character/Live2D/model/file.bytes";
        Assert.Equal(safe, AdvStory.RequirePath(safe));
    }

    [Fact]
    public void CanonicalJsonSortsObjectKeysWithoutMutatingInputOrReorderingArrays()
    {
        var nested = new PyObject { ["z"] = 1L, ["a"] = new PyObject { ["β"] = 2.5, ["a"] = "é" } };
        var input = new PyObject { ["z"] = new List<object?> { "second", "first" }, ["a"] = nested };
        var before = PyJson.Dumps(input);
        var bytes = AdvStory.CanonicalJson(input);
        Assert.Equal("{\"a\":{\"a\":{\"a\":\"é\",\"β\":2.5},\"z\":1},\"z\":[\"second\",\"first\"]}", Encoding.UTF8.GetString(bytes));
        Assert.Equal(before, PyJson.Dumps(input));
        Assert.Equal(bytes, AdvStory.CanonicalJson(input));
    }

    [Fact]
    public void SiteWriterContentAddressesDeduplicatesAndSplitsJsonDeterministically()
    {
        using var temp = new TempDirectory();
        var writer = new AdvStory.SiteWriter(temp.Path);
        var first = writer.Put("assets/one.bin", [1, 2, 3]);
        var same = writer.Put("assets/two.bin", [1, 2, 3]);
        Assert.Equal(first["asset"], same["asset"]);
        Assert.Equal(3L, first["size"]);
        var digest = Convert.ToHexString(SHA256.HashData([1, 2, 3])).ToLowerInvariant();
        Assert.Contains(digest, (string)first["asset"]!);

        var doc = new PyObject { ["scene"] = new PyObject { ["value"] = "x" }, ["ui"] = new PyObject { ["value"] = "y" } };
        var split = writer.PutJson("scene.json", doc, splitAlways: true);
        Assert.True(split.ContainsKey("parts"));
        Assert.Equal(AdvStory.CanonicalJson(doc), writer.Read(split));

        var blob = Path.Combine(temp.Path, ((string)first["asset"]!).Replace('/', Path.DirectorySeparatorChar));
        File.WriteAllBytes(blob, [9, 9, 9]);
        Assert.Throws<InvalidDataException>(() => writer.Read(first));
        Assert.Equal(first["asset"], writer.Put("assets/repaired.bin", [1, 2, 3])["asset"]);
        Assert.Equal(new byte[] { 1, 2, 3 }, writer.Read(first));
    }

    [Fact]
    public void SiteWriterSeparatesPerBlobLimitFromCumulativeTotalBudget()
    {
        using var temp = new TempDirectory();
        Assert.Throws<InvalidDataException>(() => new AdvStory.SiteWriter(temp.Path, limit: 100, totalLimit: 50));
        var writer = new AdvStory.SiteWriter(temp.Path, limit: 3000, totalLimit: 4096);
        var a = new byte[2000];
        var b = Enumerable.Repeat((byte)1, 1800).ToArray();
        var c = Enumerable.Repeat((byte)2, 300).ToArray();
        var first = writer.Put("a.bin", a);
        Assert.Equal(2000L, writer.TotalBytes);
        _ = writer.Put("alias.bin", a);
        Assert.Equal(2000L, writer.TotalBytes);
        _ = writer.Put("b.bin", b);
        Assert.Equal(3800L, writer.TotalBytes);

        var budgetError = Assert.Throws<InvalidDataException>(() => writer.Put("c.bin", c));
        Assert.Equal("Story output budget", budgetError.Message);
        Assert.Equal(3800L, writer.TotalBytes);
        Assert.False(File.Exists(Path.Combine(temp.Path, "assets",
            Convert.ToHexStringLower(SHA256.HashData(c)) + ".bin")));
        Assert.Throws<InvalidDataException>(() => writer.Put("per-blob.bin", new byte[3001]));
        Assert.Equal(3800L, writer.TotalBytes);

        Assert.Throws<InvalidDataException>(() => writer.Read(new PyObject { ["asset"] = first["asset"], ["size"] = 3001L }));
        Assert.Equal(a, writer.Read(first));
    }

    [Fact]
    public void ParseBuildsEpisodeWithDocumentAndManifestIsDeterministic()
    {
        using var temp = new TempDirectory();
        var shards = Shards(text: Shard(Row(10, ("_japanese", "本文"))));
        var collection = new List<object?> { new PyObject { ["Index"] = 0L, ["Command"] = 999L, ["AdvTextID"] = 10L } };
        var episode = AdvStory.Parse(123, "story/123.json", collection, shards, _ => true);
        var document = episode.Document();
        Assert.Equal(123L, document["advId"]);
        Assert.Equal("story/123.json", document["asset"]);
        Assert.Equal(1L, document["commandCount"]);
        Assert.Single((PyObject[])document["commands"]!);

        var writer = new AdvStory.SiteWriter(temp.Path);
        var descriptor = writer.PutJson("episode.json", document);
        var files = new PyObject { ["story/123.json"] = descriptor };
        var story = AdvStory.StoryFacts(episode);
        var options = new AdvStory.ManifestOptions(Language: "ja", Audio: true, AudioFormat: "ogg", Fonts: "open", Region: "jp");
        var a = AdvStory.BuildManifest(123, story, files, options: options);
        var b = AdvStory.BuildManifest(123, story, files, options: options);
        Assert.Equal("ournotes.story-manifest/2", a["format"]);
        Assert.Equal(AdvStory.CanonicalJson(a), AdvStory.CanonicalJson(b));
        writer.WriteManifest(123, story, files, options: options);
        Assert.True(File.Exists(Path.Combine(temp.Path, "stories", "jp", "123.json")));
    }

    [Fact]
    public void StoryManifestRejectsShadowingButAllowsPerLanguageUi()
    {
        using var temp = new TempDirectory();
        var writer = new AdvStory.SiteWriter(temp.Path);
        var commonUi = writer.PutJson("ui/ui.json", new PyObject { ["language"] = "ja", ["nodes"] = new List<object?>() });
        var englishUi = writer.PutJson("ui/en-ui.json", new PyObject { ["language"] = "en", ["nodes"] = new List<object?>() });
        var story = new PyObject { ["advId"] = 123L, ["commands"] = Array.Empty<object?>() };
        var files = new PyObject { ["ui/ui.json"] = commonUi, ["episode.json"] = commonUi };
        var languages = new PyObject
        {
            ["ja"] = new PyObject { ["files"] = new PyObject { ["ui/ui.json"] = commonUi } },
            ["en"] = new PyObject { ["files"] = new PyObject { ["ui/ui.json"] = englishUi } },
        };
        Assert.Throws<InvalidDataException>(() => AdvStory.BuildManifest(123, story, files, languages));
        var manifest = AdvStory.BuildManifest(123, story, new PyObject { ["episode.json"] = commonUi }, languages);
        var english = UnityTree.Obj(UnityTree.Obj(manifest["languages"])["en"]);
        Assert.Equal(englishUi["asset"], UnityTree.Obj(UnityTree.Obj(english["files"])["ui/ui.json"]).Get("asset"));
    }

    [Fact]
    public void StoryIndexUsesThePlayerLogicalFilesAndRejectsUnsafeReferences()
    {
        var episode = AdvStory.Parse(123, "story/123.json", Array.Empty<object?>(), Shards(), _ => true);
        var index = AdvStory.BuildStoryIndex(episode,
            new PyObject { ["Character/Live2D/tw/aya/model/aya"] = "aya_1" },
            new PyObject { ["sheet"] = "audio/sheet" });

        Assert.Equal(123L, index["advId"]);
        Assert.Equal("episode.json", index["episode"]);
        Assert.Equal("scene.json", index["scene"]);
        Assert.Equal("ui/ui.json", index["ui"]);
        Assert.Equal("aya_1", UnityTree.Obj(index["models"])["Character/Live2D/tw/aya/model/aya"]);
        Assert.Equal("audio/sheet", UnityTree.Obj(index["audio"])["sheet"]);
        foreach (var name in new[] { "frames", "effects", "postEffects", "stills", "talkWindows", "chat", "videos" })
            Assert.Null(index[name]);
        Assert.Throws<InvalidDataException>(() => AdvStory.BuildStoryIndex(episode, new PyObject(), new PyObject(),
            new PyObject { ["frames"] = "../escape.json" }));
        var frameEpisode = episode with { Commands = [new PyObject { ["cmd"] = "Frame", ["TargetAssetName"] = "panel" }] };
        Assert.Contains("frames.json", Assert.Throws<InvalidDataException>(() => AdvStory.BuildStoryIndex(
            frameEpisode, new PyObject(), new PyObject())).Message);
    }

    [Fact]
    public void SiteWriterWritesStoredGzipAndFourTuplePartsAndRejectsTampering()
    {
        using var dir = new TempDirectory();
        var writer = new AdvStory.SiteWriter(dir.Path);
        var text = new PyObject
        {
            ["title"] = "テキスト — é",
            ["body"] = new string('日', 4000),
        };
        var whole = writer.Put("episode.json", AdvStory.CanonicalJson(text));
        Assert.NotNull(whole["stored"]);
        Assert.EndsWith(".gz", UnityTree.Str(whole["asset"]));
        Assert.Equal(AdvStory.CanonicalJson(text), writer.Read(whole));

        var split = writer.PutJson("scene.json", new PyObject
        {
            ["nodes"] = new List<object?> { new string('ノ', 600 * 1024) },
            ["n"] = 1L,
        }, splitAlways: true);
        var parts = (IList)split["parts"]!;
        Assert.Contains(parts.Cast<IList>(), part => part.Count == 4);
        Assert.Equal(AdvStory.CanonicalJson(new PyObject
        {
            ["nodes"] = new List<object?> { new string('ノ', 600 * 1024) },
            ["n"] = 1L,
        }), writer.Read(split));
        Assert.Equal(AdvStory.CanonicalJson(new PyObject
        {
            ["nodes"] = new List<object?> { new string('ノ', 600 * 1024) },
            ["n"] = 1L,
        }).LongLength, UnityTree.Long(split["size"]));

        // Binary moc3 compresses; PNG / random bytes do not.
        var moc = writer.Put("m.moc3", Encoding.UTF8.GetBytes(new string('m', 8192)));
        Assert.EndsWith(".moc3.gz", UnityTree.Str(moc["asset"]));
        var pngBytes = new byte[4096]; new Random(42).NextBytes(pngBytes);
        var png = writer.Put("t.png", pngBytes);
        Assert.Null(png.Get("stored"));
        Assert.EndsWith(".png", UnityTree.Str(png["asset"]));
        Assert.Equal(pngBytes, writer.Read(png));

        var story = new PyObject { ["advId"] = 321L, ["commands"] = new[] { "Talk" } };
        var files = new PyObject { ["scene.json"] = split, ["episode.json"] = whole, ["m.moc3"] = moc, ["t.png"] = png };
        var manifest = writer.WriteManifest(321, story, files);
        Assert.Equal("ournotes.story-manifest/2", manifest["format"]);

        // Tampering with on-disk gzip bytes is caught by length/hash verification.
        var relative = UnityTree.Str(whole["asset"]);
        var diskPath = Path.Combine(dir.Path, relative.Replace('/', Path.DirectorySeparatorChar));
        var originalDisk = File.ReadAllBytes(diskPath);
        try
        {
            var corrupted = (byte[])originalDisk.Clone();
            corrupted[^1] ^= 0xFF;
            File.WriteAllBytes(diskPath, corrupted);
            Assert.Throws<InvalidDataException>(() => writer.Read(whole));

            var wrongStored = new PyObject { ["asset"] = relative, ["size"] = whole["size"], ["stored"] = originalDisk.LongLength + 1 };
            Assert.Throws<InvalidDataException>(() => writer.Read(wrongStored));
            var missingStored = new PyObject { ["asset"] = relative, ["size"] = whole["size"] };
            Assert.Throws<InvalidDataException>(() => writer.Read(missingStored));
        }
        finally { File.WriteAllBytes(diskPath, originalDisk); }

        // Malformed 4-tuples on uncompressed assets or non-UTF-8-rejoining sizes are rejected.
        var rawAsset = UnityTree.Str(png["asset"]);
        Assert.Throws<InvalidDataException>(() => AdvStory.BuildManifest(321, story, new PyObject
        {
            ["a.json"] = new PyObject
            {
                ["size"] = 10L,
                ["parts"] = new List<object?> { new object?[] { "x", rawAsset, 2L, 2L }, new object?[] { "y", rawAsset, 2L } },
            },
        }));
    }

}
