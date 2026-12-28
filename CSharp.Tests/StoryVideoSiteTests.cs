using System.Security.Cryptography;
using System.Text.Json.Nodes;
using MoenotesAssets;
using Xunit;
using static MoenotesAssets.AssetService;

namespace MoenotesAssets.Tests;

public sealed class StoryVideoSiteTests
{
    private static readonly AdvStory.Resource Video = new("video", "Cri/Video/preview", true);
    private static readonly Config Config = new() { FfmpegThreads = 1, WorkerTimeoutSecs = 30 };

    private static AdvStory.Episode Episode(bool audio)
    {
        var commands = new PyObject[]
        {
            new() { ["cmd"] = "Movie", ["VideoID"] = 42L },
            new() { ["cmd"] = "Clip", ["VideoID"] = 42L },
            new() { ["cmd"] = "Movie", ["IgnoreData"] = true, ["VideoID"] = 73L }
        };
        var master = new PyObject { ["_id"] = 42L, ["_assetName"] = "preview", ["_hasAudio"] = audio, ["_autoStop"] = true };
        return new(1, "episode", commands, new(), new(), new(), new() { ["42"] = master }, [Video], new(), null);
    }

    private static async Task<Artifact> Generate(string output, bool vp9, bool audio, bool secondAudio = false)
    {
        var path = Path.Combine(output, "00000.mp4");
        var args = new List<string> { "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=30000/1001" };
        if (audio) args.AddRange(["-f", "lavfi", "-i", "sine=frequency=500:sample_rate=48000"]);
        args.AddRange(["-map", "0:v", "-t", "0.4", "-threads", "1", "-c:v", vp9 ? "libvpx-vp9" : "libx264"]);
        if (audio) args.AddRange(["-map", "1:a", "-c:a", "aac"]);
        if (secondAudio) args.AddRange(["-map", "1:a"]);
        args.Add(path);
        await Processes.Run(Config.Ffmpeg, args, CancellationToken.None);
        var text = await Processes.Run(Config.Ffprobe, ["-v", "error", vp9 ? "-count_packets" : "-count_frames", "-show_streams", "-show_format", "-of", "json", path], CancellationToken.None);
        var bytes = await File.ReadAllBytesAsync(path);
        return Json.Read<Artifact>(Json.Write(new Artifact("00000.mp4", Video.Address, "video/mp4", bytes.LongLength,
            Convert.ToHexStringLower(SHA256.HashData(bytes)), JsonNode.Parse(text))));
    }

    [Fact]
    public async Task PassesThroughAlphaWebmUnchanged()
    {
        using var temp = new TempDirectory();
        var path = Path.Combine(temp.Path, "00000.webm");
        await Processes.Run(Config.Ffmpeg, ["-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25",
            "-f", "lavfi", "-i", "gradients=size=64x48:rate=25", "-t", "0.4", "-filter_complex", "[1:v]format=gray[a];[0:v][a]alphamerge[v]",
            "-map", "[v]", "-c:v", "libvpx-vp9", "-b:v", "1M", "-pix_fmt", "yuva420p", "-auto-alt-ref", "0", "-metadata:s:v:0", "alpha_mode=1", path], CancellationToken.None);
        var bytes = await File.ReadAllBytesAsync(path);
        var probe = JsonNode.Parse(await Processes.Run(Config.Ffprobe, ["-v", "error", "-count_frames", "-show_streams", "-show_format", "-of", "json", path], CancellationToken.None))!;
        var artifact = new Artifact("00000.webm", Video.Address, "video/webm", bytes.LongLength, Convert.ToHexStringLower(SHA256.HashData(bytes)), probe);
        var result = Assert.Single(await PrepareStoryVideoAsync(Config, temp.Path, [artifact], CancellationToken.None));
        Assert.Equal(artifact, result);
    }

    [Theory]
    [InlineData(true, true)]
    [InlineData(false, false)]
    public async Task ConvertsOrdinaryMp4AndProjectsRealVideoIds(bool vp9, bool audio)
    {
        using var temp = new TempDirectory();
        var source = await Generate(temp.Path, vp9, audio);
        var webm = Assert.Single(await PrepareStoryVideoAsync(Config, temp.Path, [source], CancellationToken.None));
        Assert.Equal("video/webm", webm.MediaType);
        Assert.Equal("00000.webm", webm.Name);
        var path = Path.Combine(temp.Path, webm.Name);
        var probe = JsonNode.Parse(await Processes.Run(Config.Ffprobe,
            ["-v", "error", "-show_streams", "-of", "json", path], CancellationToken.None))!;
        var streams = probe["streams"]!.AsArray();
        Assert.Equal(audio ? 2 : 1, streams.Count);
        Assert.Equal("vp9", (string?)streams[0]!["codec_name"]);
        if (audio) Assert.Equal("opus", (string?)streams[1]!["codec_name"]);
        if (vp9)
        {
            Task<string> VideoHash(string input) => Processes.Run(Config.Ffmpeg,
                ["-v", "error", "-i", input, "-map", "0:v", "-c:v", "copy", "-f", "hash", "-"], CancellationToken.None);
            Assert.Equal(await VideoHash(Path.Combine(temp.Path, source.Name)), await VideoHash(path));
        }
        var bytes = await File.ReadAllBytesAsync(path);
        var export = new PlayerStoryResourceExport(Video, [new(webm, bytes)]);
        var writer = new AdvStory.SiteWriter(temp.Path);
        var files = PutStoryVideos(Episode(audio), [export], writer);
        Assert.Equal(2, files.Count);
        var doc = JsonNode.Parse(writer.Read(UnityTree.Obj(files["videos/videos.json"])))!;
        var rec = Assert.Single(doc["videos"]!.AsObject());
        Assert.Equal("42", rec.Key);
        var item = rec.Value!;
        Assert.Equal("videos/preview.webm", (string?)item["file"]);
        Assert.Equal(bytes, writer.Read(UnityTree.Obj(files[(string)item["file"]!])));
        Assert.Equal(audio, (bool?)item["master"]!["_hasAudio"]);
        Assert.True((bool?)item["master"]!["_autoStop"]);
        Assert.Equal(64, (int?)item["displayWidth"]);
        Assert.Equal(48, (int?)item["displayHeight"]);
        Assert.Equal(12, (int?)item["frames"]);
        Assert.Equal("[30000,1001]", item["frameRate"]!.ToJsonString());
        var shared = Episode(audio);
        shared.Commands[1]["VideoID"] = 73L;
        UnityTree.Obj(shared.Videos["42"])["_assetName"] = "movie/opening";
        shared.Videos["73"] = new PyObject { ["_id"] = 73L, ["_assetName"] = "movie/opening", ["_hasAudio"] = audio };
        var resource = Video with { Address = "Cri/Video/movie/opening" };
        var nested = PutStoryVideos(shared with { Resources = [resource] }, [export with { Resource = resource }], writer);
        Assert.Equal(2, nested.Count);
        var entries = JsonNode.Parse(writer.Read(UnityTree.Obj(nested["videos/videos.json"])))!["videos"]!;
        foreach (var id in new[] { "42", "73" })
            Assert.Equal("videos/movie/opening.webm", (string?)entries[id]!["file"]);
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(Episode(!audio), [export], writer));
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(Episode(audio), [export, export], writer));
        var altered = JsonNode.Parse(Json.Write(webm.Metadata))!;
        altered["streams"]![0]!["r_frame_rate"] = "30/0";
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(Episode(audio),
            [new(Video, [new(webm with { Metadata = altered }, bytes)])], writer));
        var badBytes = bytes.ToArray(); badBytes[0] = 0;
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(Episode(audio),
            [new(Video, [new(webm with { Sha256 = Convert.ToHexStringLower(SHA256.HashData(badBytes)) }, badBytes)])], writer));
    }

    [Fact]
    public async Task VerifiesTheActualInputTracksAndRejectsTamperedDescriptorsBeforeConversion()
    {
        using var temp = new TempDirectory();
        var source = await Generate(temp.Path, vp9: false, audio: true, secondAudio: true);
        var forged = JsonNode.Parse(Json.Write(source.Metadata))!;
        forged["streams"]!.AsArray().RemoveAt(2);
        forged["format"]!["nb_streams"] = 2;
        foreach (var file in new[] { source, source with { Metadata = forged }, source with { Name = "../00000.mp4" },
            source with { Bytes = 1 }, source with { Sha256 = "bad" }, source with { MediaType = "video/webm" } })
            await Assert.ThrowsAsync<InvalidDataException>(() => PrepareStoryVideoAsync(Config, temp.Path, [file], CancellationToken.None));
        Assert.Single(Directory.GetFileSystemEntries(temp.Path));
    }

    [Fact]
    public async Task CleansStagingOnFailedConversionAndHonorsCancellationAndBudgets()
    {
        using var temp = new TempDirectory();
        var source = await Generate(temp.Path, vp9: false, audio: false);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => PrepareStoryVideoAsync(Config, temp.Path, [source], new(true)));
        await Assert.ThrowsAsync<InvalidDataException>(() => PrepareStoryVideoAsync(Config with { OutputBytes = source.Bytes - 1 }, temp.Path, [source], CancellationToken.None));
        await Assert.ThrowsAsync<InvalidDataException>(() => PrepareStoryVideoAsync(Config with { TempBytes = source.Bytes + 16 }, temp.Path, [source], CancellationToken.None));
        Assert.Equal(source.Name, Path.GetFileName(Assert.Single(Directory.GetFileSystemEntries(temp.Path))));
    }

    [Fact]
    public void RejectsMissingAmbiguousAndOrphanVideosButSkipsIgnoredCommands()
    {
        using var temp = new TempDirectory();
        var writer = new AdvStory.SiteWriter(temp.Path);
        var episode = Episode(false);
        var ignored = episode with { Commands = [episode.Commands[2]], Resources = [] };
        Assert.Empty(PutStoryVideos(ignored, [], writer));
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(ignored, [new(Video, [])], writer));
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(episode, [], writer));
        episode.Commands[0]["VideoID"] = 73L;
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(episode, [], writer));
        episode.Videos["73"] = new PyObject { ["_id"] = 42L, ["_assetName"] = "other", ["_hasAudio"] = false };
        Assert.Contains("invalid video master", Assert.Throws<InvalidDataException>(() => PutStoryVideos(episode, [], writer)).Message);
        UnityTree.Obj(episode.Videos["73"])["_id"] = 73L;
        UnityTree.Obj(episode.Videos["73"])["_assetName"] = "../preview";
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(episode, [], writer));
    }

    [Fact]
    public void SkipsZeroVideoIdClipStopAndMovieNoopCommandsWhileRejectingNegativeIds()
    {
        using var temp = new TempDirectory();
        var writer = new AdvStory.SiteWriter(temp.Path);
        var episode = new AdvStory.Episode(10023, "episode10023",
            [
                new PyObject { ["cmd"] = "Clip", ["VideoID"] = 0L, ["Parameter1"] = "0.5" },
                new PyObject { ["cmd"] = "Clip", ["Parameter3"] = "SkipClipTarget" },
                new PyObject { ["cmd"] = "Movie", ["VideoID"] = 0L },
                new PyObject { ["cmd"] = "Movie" }
            ],
            new(), new(), new(), new(), [], new(), null);
        ValidatePlayerStoryDocument(episode, []);
        Assert.Empty(PutStoryVideos(episode, [], writer));
        var index = AdvStory.BuildStoryIndex(episode, new(), new());
        Assert.Null(index["videos"]);

        var invalid = episode with { Commands = [new PyObject { ["cmd"] = "Clip", ["VideoID"] = -1L }] };
        Assert.Throws<InvalidDataException>(() => ValidatePlayerStoryDocument(invalid, []));
        Assert.Throws<InvalidDataException>(() => PutStoryVideos(invalid, [], writer));
    }
}
