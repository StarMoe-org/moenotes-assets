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
                ["_id"] = id, ["_cueSheetName"] = name
            };
        var soundRows = new PyObject();
        foreach (var (id, sheetId, cue) in sounds)
            soundRows[id.ToString(System.Globalization.CultureInfo.InvariantCulture)] = new PyObject
            {
                ["_id"] = id, ["_soundCueSheetID"] = sheetId, ["_cueName"] = cue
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
        var bytes = new byte[] { 0x4d, 0x34, 0x41, marker };
        var cueNames = new JsonArray();
        foreach (var cue in cues) cueNames.Add(cue);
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
            ["codec_type"] = "audio", ["codec_name"] = "aac", ["sample_rate"] = "48000", ["channels"] = 2,
            ["time_base"] = "1/48000", ["duration_ts"] = valid ? 24000 : null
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
        Assert.Equal(4L, mediaDescriptor["size"]);
        var cueDescriptor = UnityTree.Obj(result.Files["audio/voice_sheet/cues.json"]);
        var cues = JsonNode.Parse(new AdvStory.SiteWriter(temp.Path).Read(cueDescriptor))!;
        Assert.Equal("audio/voice_sheet/voice_main.m4a", (string?)cues["voice_main"]!["file"]);
        Assert.Equal(48000, (int?)cues["voice_main"]!["sampleRate"]);
        Assert.Equal(2, (int?)cues["voice_main"]!["channels"]);
        Assert.Equal(24000, (long?)cues["voice_main"]!["samples"]);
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
    public void RejectsMissingCueSheetAndUnownedOrMissingArtifacts()
    {
        using var temp = new TempDirectory();
        var missingSheet = Episode([(21, "voice_sheet")], [(11, 99, "voice_main")]);
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(missingSheet,
            [Export("voice_sheet", Artifact(["voice_main"]))], new AdvStory.SiteWriter(temp.Path)));

        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["other_cue"]))], new AdvStory.SiteWriter(temp.Path)));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(), [], new AdvStory.SiteWriter(temp.Path)));
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet")], new AdvStory.SiteWriter(temp.Path)));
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
    public void RejectsProbeWithoutAnExactSampleCount()
    {
        using var temp = new TempDirectory();
        Assert.Throws<InvalidDataException>(() => BuildStoryAudioProjection(OneCue(),
            [Export("voice_sheet", Artifact(["voice_main"], probe: Probe(valid: false)))],
            new AdvStory.SiteWriter(temp.Path)));
    }
}
