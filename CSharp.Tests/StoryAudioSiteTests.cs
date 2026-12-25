using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using MoenotesAssets;
using Xunit;
using static MoenotesAssets.AssetService;

namespace MoenotesAssets.Tests;

public sealed class StoryAudioSiteTests
{
    private static AdvStory.Episode Episode((long Id, string Name)[] sheets, (long Id, long SheetId, string Cue)[] sounds)
    {
        var cueRows = new PyObject();
        foreach (var (id, name) in sheets)
            cueRows[id.ToString(System.Globalization.CultureInfo.InvariantCulture)] = new PyObject
            {
                ["_id"] = id,
                ["_cueSheetName"] = name
            };
        var soundRows = new PyObject();
        foreach (var (id, sheetId, cue) in sounds)
            soundRows[id.ToString(System.Globalization.CultureInfo.InvariantCulture)] = new PyObject
            {
                ["_id"] = id,
                ["_soundCueSheetID"] = sheetId,
                ["_cueName"] = cue
            };
        var resources = sheets.Select(sheet => new AdvStory.Resource("audio", "Cri/Sound/" + sheet.Name, true)).ToArray();
        return new(1, "episode", [], new PyObject(), soundRows, cueRows, new PyObject(), resources, new PyObject(), null);
    }

    private static AdvStory.Episode OneCue(string cue = "voice_main", string sheet = "voice_sheet") =>
        Episode([(21, sheet)], [(11, 21, cue)]);

    private static PlayerStoryResourceExport Export(string sheet, params PlayerStoryArtifact[] artifacts) =>
        new(new AdvStory.Resource("audio", "Cri/Sound/" + sheet, true), artifacts);

    private static PlayerStoryArtifact Artifact(string[] cues, byte marker = 1, JsonObject? probe = null, string? name = null)
    {
        var bytes = new byte[] { 0, 0, 0, 16, 0x66, 0x74, 0x79, 0x70, 0x4d, 0x34, 0x41, 0x20, 0, 0, 0, marker };
        var cueNames = new JsonArray();
        foreach (var cue in cues) cueNames.Add(new JsonObject { ["id"] = cueNames.Count, ["name"] = cue });
        var metadata = new JsonObject { ["cues"] = cueNames, ["probe"] = probe ?? Probe() };
        using var document = JsonDocument.Parse(metadata.ToJsonString());
        var artifact = new Artifact(name ?? "worker-" + marker.ToString(System.Globalization.CultureInfo.InvariantCulture) + ".m4a",
            "synthetic AAC", "audio/mp4", bytes.LongLength,
            Convert.ToHexStringLower(SHA256.HashData(bytes)), document.RootElement.Clone());
        return new(artifact, bytes);
    }

    private static JsonObject Probe(bool valid = true) => new()
    {
        ["streams"] = new JsonArray(new JsonObject
        {
            ["codec_type"] = "audio",
            ["codec_name"] = "aac",
            ["sample_rate"] = "48000",
            ["channels"] = 2,
            ["time_base"] = "1/48000",
            ["duration_ts"] = valid ? 24000 : null
        })
    };

    [Fact]
    public void ProjectsSyntheticAacCueAndWritesContentAddressedLogicalFiles()
    {
        using var temp = new TempDirectory();
        var episode = OneCue();
        var ignored = new PlayerStoryResourceExport(new AdvStory.Resource("stage", "Adv/Stage/ignored", true), []);
        var result = BuildStoryAudioProjection(episode, [ignored, Export("voice_sheet", Artifact(["voice_main"]))],
            new AdvStory.SiteWriter(temp.Path));

        Assert.Equal("audio/voice_sheet", result.Audio["voice_sheet"]);
        Assert.Equal(new[] { "audio/voice_sheet/cues.json", "audio/voice_sheet/voice_main.m4a" },
            result.Files.Keys.Order(StringComparer.Ordinal).ToArray());
        var mediaDescriptor = UnityTree.Obj(result.Files["audio/voice_sheet/voice_main.m4a"]);
        Assert.StartsWith("assets/", (string)mediaDescriptor["asset"]!);
        Assert.Equal(16L, mediaDescriptor["size"]);
        var cueDescriptor = UnityTree.Obj(result.Files["audio/voice_sheet/cues.json"]);
        var cues = JsonNode.Parse(new AdvStory.SiteWriter(temp.Path).Read(cueDescriptor))!;
        Assert.Equal("voice_main.m4a", (string?)cues["voice_main"]!["file"]);
        Assert.True(result.Files.ContainsKey($"{result.Audio["voice_sheet"]}/{cues["voice_main"]!["file"]}"));
        Assert.Equal(48000, (int?)cues["voice_main"]!["sampleRate"]);
        Assert.Equal(2, (int?)cues["voice_main"]!["channels"]);
        Assert.Equal(24000, (long?)cues["voice_main"]!["samples"]);
    }

    [Fact]
    public async Task ProjectsOrdinaryAacUsingWorkerSerializedMetadataAndExactProbeTiming()
    {
        using var temp = new TempDirectory();
        var config = new Config();
        var path = Path.Combine(temp.Path, "00000.m4a");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i",
            "sine=frequency=440:sample_rate=48000:duration=0.5", "-c:a", "aac", "-movflags", "+faststart", path], CancellationToken.None);
        var probe = JsonNode.Parse(await Processes.Run(config.Ffprobe,
            ["-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", path], CancellationToken.None));
        var bytes = await File.ReadAllBytesAsync(path);
        var artifact = Json.Read<Artifact>(Json.Write(new Artifact("00000.m4a", "voice_main", "audio/mp4", bytes.LongLength,
            Convert.ToHexStringLower(SHA256.HashData(bytes)), new { cues = new[] { new { Id = 0L, Name = "voice_main" } }, probe })));
        var writer = new AdvStory.SiteWriter(temp.Path);
        var result = BuildStoryAudioProjection(OneCue(), [Export("voice_sheet", new PlayerStoryArtifact(artifact, bytes))], writer);
        var cue = JsonNode.Parse(writer.Read(UnityTree.Obj(result.Files["audio/voice_sheet/cues.json"])))!["voice_main"]!;
        Assert.Equal(24000, (int?)cue["samples"]);
        Assert.Equal(48000, (int?)cue["sampleRate"]);
        Assert.Equal(bytes, writer.Read(UnityTree.Obj(result.Files[$"audio/voice_sheet/{cue["file"]}"])));
    }

    [Fact]
    public void DeduplicatesRepeatedSoundRowsAndRejectsDuplicateArtifactCueOwnership()
    {
        using var temp = new TempDirectory();
        var duplicateRows = Episode([(21, "voice_sheet")], [(11, 21, "voice_main"), (12, 21, "voice_main")]);
        var projected = BuildStoryAudioProjection(duplicateRows,
            [Export("voice_sheet", Artifact(["voice_main"]))], new AdvStory.SiteWriter(temp.Path));
        Assert.Equal(2, projected.Files.Count);

        var duplicateArtifacts = OneCue();
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(duplicateArtifacts,
            [Export("voice_sheet", Artifact(["voice_main"], 1), Artifact(["voice_main"], 2))],
            new AdvStory.SiteWriter(temp.Path)));
    }

    [Fact]
    public void RejectsMissingCueSheetAndUnownedOrMissingOrDuplicateExports()
    {
        using var temp = new TempDirectory();
        var missingSheet = Episode([(21, "voice_sheet")], [(11, 99, "voice_main")]);
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(missingSheet,
            [Export("voice_sheet", Artifact(["voice_main"]))], new AdvStory.SiteWriter(temp.Path)));

        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("other_sheet", Artifact(["other_cue"]))], new AdvStory.SiteWriter(temp.Path)));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(), [], new AdvStory.SiteWriter(temp.Path)));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet")], new AdvStory.SiteWriter(temp.Path)));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["voice_main"], 1)), Export("voice_sheet", Artifact(["other"], 2))],
            new AdvStory.SiteWriter(temp.Path)));
    }

    [Fact]
    public void ProjectsAllCueSheetsAndAcbCuesWhenSoundShardCuesAreMissingFromAcb()
    {
        using var temp = new TempDirectory();
        // Models Story 10014 / adv_voice_mygo_001_1_15: _036 and an unreferenced row are in -Sound, but absent
        // from the ACB's exported waveforms; extra ACB cues and an unreferenced -SoundCueSheet row still project.
        var episode = Episode([(21, "adv_voice_mygo_001_1_15"), (22, "se_unused")],
            [(11, 21, "adv_voice_mygo_001_1_15_035"), (12, 21, "adv_voice_mygo_001_1_15_036"), (13, 21, "unreferenced_row_cue")]);
        var writer = new AdvStory.SiteWriter(temp.Path);
        var aliasArtifact = Artifact(["adv_voice_mygo_001_1_15_035", "alias_take"], 1);
        var baseArtifact = Artifact(["ignored"], 2);
        var bareCueArtifact = baseArtifact with
        {
            Artifact = baseArtifact.Artifact with
            {
                Metadata = new JsonObject
                {
                    ["cues"] = new JsonArray("extra_acb_cue"),
                    ["probe"] = Probe()
                }
            }
        };
        var result = BuildStoryAudioProjection(episode,
            [Export("adv_voice_mygo_001_1_15", aliasArtifact, bareCueArtifact), Export("se_unused", Artifact(["se_common_test"], 3))],
            writer);

        Assert.Equal(2, result.Audio.Count);
        Assert.Equal("audio/adv_voice_mygo_001_1_15", result.Audio["adv_voice_mygo_001_1_15"]);
        Assert.Equal("audio/se_unused", result.Audio["se_unused"]);

        var voiceCues = JsonNode.Parse(writer.Read(UnityTree.Obj(result.Files["audio/adv_voice_mygo_001_1_15/cues.json"])))!.AsObject();
        Assert.Equal(new[] { "adv_voice_mygo_001_1_15_035", "alias_take", "extra_acb_cue" }, voiceCues.Select(p => p.Key).ToArray());
        Assert.False(voiceCues.ContainsKey("adv_voice_mygo_001_1_15_036"));
        Assert.False(voiceCues.ContainsKey("unreferenced_row_cue"));
        Assert.Equal("adv_voice_mygo_001_1_15_035.m4a", (string?)voiceCues["adv_voice_mygo_001_1_15_035"]!["file"]);
        Assert.Equal("alias_take.m4a", (string?)voiceCues["alias_take"]!["file"]);
        Assert.Equal(UnityTree.Obj(result.Files["audio/adv_voice_mygo_001_1_15/adv_voice_mygo_001_1_15_035.m4a"])["asset"],
            UnityTree.Obj(result.Files["audio/adv_voice_mygo_001_1_15/alias_take.m4a"])["asset"]);
        Assert.True(result.Files.ContainsKey("audio/adv_voice_mygo_001_1_15/extra_acb_cue.m4a"));

        var unusedCues = JsonNode.Parse(writer.Read(UnityTree.Obj(result.Files["audio/se_unused/cues.json"])))!.AsObject();
        Assert.Equal("se_common_test", Assert.Single(unusedCues).Key);
        Assert.Equal("se_common_test.m4a", (string?)unusedCues["se_common_test"]!["file"]);
        Assert.True(result.Files.ContainsKey("audio/se_unused/se_common_test.m4a"));
    }

    [Fact]
    public void RejectsEmptyDuplicateOrUnsafeArtifactCuesAndTamperedMetadata()
    {
        using var temp = new TempDirectory();
        var writer = new AdvStory.SiteWriter(temp.Path);
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact([]))], writer));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["voice_main"], 1), Artifact(["voice_main"], 2))], writer));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["../escape"]))], writer));

        var valid = Artifact(["voice_main"]);
        var wrongSha = valid with { Artifact = valid.Artifact with { Sha256 = new string('0', 64) } };
        var wrongSize = valid with { Artifact = valid.Artifact with { Bytes = valid.Artifact.Bytes + 1 } };
        var badTimeBase = new JsonObject
        {
            ["cues"] = new JsonArray(new JsonObject { ["id"] = 0, ["name"] = "voice_main" }),
            ["probe"] = new JsonObject
            {
                ["streams"] = new JsonArray(new JsonObject
                {
                    ["codec_type"] = "audio",
                    ["codec_name"] = "aac",
                    ["sample_rate"] = "44100",
                    ["channels"] = 2,
                    ["time_base"] = "1/13",
                    ["duration_ts"] = "3"
                })
            }
        };
        var inexactSamples = valid with { Artifact = valid.Artifact with { Metadata = badTimeBase } };
        foreach (var invalid in new[] { wrongSha, wrongSize, inexactSamples })
            Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(), [Export("voice_sheet", invalid)], writer));
    }

    [Fact]
    public void RejectsUnsafeCueOrSheetPaths()
    {
        using var temp = new TempDirectory();
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue("../escape"),
            [Export("voice_sheet", Artifact(["../escape"]))], new AdvStory.SiteWriter(temp.Path)));
        var unsafeSheet = OneCue(sheet: "../escape");
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(unsafeSheet,
            [Export("../escape", Artifact(["voice_main"]))], new AdvStory.SiteWriter(temp.Path)));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["voice_main"], name: "../escape.m4a"))],
            new AdvStory.SiteWriter(temp.Path)));
    }

    [Fact]
    public void RejectsForgedHeaderEvenWhenDigestMatchesAndRequiresCueName()
    {
        using var temp = new TempDirectory();
        var writer = new AdvStory.SiteWriter(temp.Path);
        var item = Artifact(["voice_main"]);
        var bytes = item.Bytes.ToArray();
        bytes[4] = 0;
        var corrupt = item with { Artifact = item.Artifact with { Sha256 = Convert.ToHexStringLower(SHA256.HashData(bytes)) }, Bytes = bytes };
        var unnamed = item with { Artifact = item.Artifact with { Metadata = new { cues = new[] { new { id = 1 } }, probe = Probe() } } };
        foreach (var invalid in new[] { corrupt, unnamed })
            Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(), [Export("voice_sheet", invalid)], writer));
    }

    [Fact]
    public void AcceptsWorkerCueAliasesSharingOneWaveform()
    {
        using var temp = new TempDirectory();
        var episode = Episode([(21, "voice_sheet")], [(11, 21, "a"), (12, 21, "b")]);
        var projection = BuildStoryAudioProjection(episode, [Export("voice_sheet", Artifact(["a", "b"]))], new AdvStory.SiteWriter(temp.Path));
        Assert.Equal(3, projection.Files.Count);
        Assert.Equal(UnityTree.Obj(projection.Files["audio/voice_sheet/a.m4a"])["asset"],
            UnityTree.Obj(projection.Files["audio/voice_sheet/b.m4a"])["asset"]);
    }

    [Fact]
    public void RejectsProbeWithoutAnExactSampleCount()
    {
        using var temp = new TempDirectory();
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["voice_main"], probe: Probe(valid: false)))],
            new AdvStory.SiteWriter(temp.Path)));
    }
}
