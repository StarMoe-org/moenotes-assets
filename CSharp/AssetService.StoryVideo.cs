using System.Globalization;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;

namespace MoenotesAssets;

public sealed partial class AssetService
{
    private sealed record StoryVideoInfo(string Codec, int Width, int Height, int Frames, int Rate, int Scale, int Channels);

    // The worker hands off a single, already playable MP4. Neither the label nor the extension proves its tracks.
    internal static async Task<Artifact[]> PrepareStoryVideoAsync(Config config, string output, Artifact[] files, CancellationToken token)
    {
        token.ThrowIfCancellationRequested();
        Require(files.Length == 1, "Expected one story MP4 artifact");
        var file = files[0];
        if (file.MediaType == "video/webm") return await PassthroughAlphaWebmAsync(config, output, file, token);
        RequireStoryVideoName(file, webm: false);
        var root = Path.GetFullPath(output);
        var source = Path.Combine(root, file.Name);
        var name = AdvStory.RequirePath(Path.ChangeExtension(file.Name, ".webm"));
        var destination = Path.Combine(root, name);
        var limit = Math.Min(Array.MaxLength, Math.Min(config.OutputBytes, config.TempBytes - file.Bytes));
        Require(file.Bytes >= 12 && file.Bytes <= config.OutputBytes && limit > 0 &&
            File.Exists(source) && !File.GetAttributes(root).HasFlag(FileAttributes.ReparsePoint) &&
            !File.GetAttributes(source).HasFlag(FileAttributes.ReparsePoint) && !File.Exists(destination),
            "Missing, unsafe or oversized story MP4 artifact");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeout.CancelAfter(TimeSpan.FromSeconds(config.WorkerTimeoutSecs));
        var ct = timeout.Token;
        await using var input = File.OpenRead(source);
        Require(input.Length == file.Bytes, "Story MP4 size mismatch");
        var header = new byte[12];
        await input.ReadExactlyAsync(header, ct);
        Require(header.AsSpan(4, 4).SequenceEqual("ftyp"u8), "Invalid story MP4 header");
        input.Position = 0;
        Require(Convert.ToHexStringLower(await SHA256.HashDataAsync(input, ct)) == file.Sha256, "Story MP4 digest mismatch");
        var claimed = StoryVideoProbe(file.Metadata, file.Bytes, webm: false, worker: true);
        var stage = Path.Combine(root, ".story-video-" + Guid.NewGuid().ToString("N"));
        var scratch = Path.Combine(stage, name);
        var guard = new WorkerJob(config, new(0, file.Label, "", "", "", [], null), [], stage);
        var threads = config.FfmpegThreads.ToString(CultureInfo.InvariantCulture);
        async Task<JsonObject> Probe(string path, string format)
        {
            var json = await Processes.Run(config.Ffprobe, ["-v", "error", "-protocol_whitelist", "file", "-f", format,
                "-threads", threads, "-count_frames", "-show_streams", "-show_format", "-of", "json", path], ct, limits: guard);
            var probe = JsonNode.Parse(json) as JsonObject ?? throw new InvalidDataException("Invalid story video ffprobe result");
            (probe["format"] as JsonObject)?.Remove("filename");
            return probe;
        }
        var original = StoryVideoProbe(await Probe(source, "mov"), file.Bytes, webm: false);
        Require(original == claimed, "Story MP4 does not match worker probe");
        var args = new List<string> { "-nostdin", "-v", "error", "-xerror", "-n", "-protocol_whitelist", "file", "-threads", threads,
            "-f", "mov", "-i", source, "-map", "0:v:0", "-map_metadata", "-1", "-map_chapters", "-1" };
        if (original.Codec == "vp9") args.AddRange(["-c:v", "copy"]);
        else args.AddRange(["-c:v", "libvpx-vp9", "-threads", threads, "-row-mt", "1", "-cpu-used", "4", "-crf", "30", "-b:v", "0", "-pix_fmt", "yuv420p"]);
        if (original.Channels != 0) args.AddRange(["-map", "0:a:0", "-c:a", "libopus", "-b:a", original.Channels == 1 ? "96k" : "160k"]);
        args.AddRange(["-fflags", "+bitexact", "-fs", limit.ToString(CultureInfo.InvariantCulture), "-f", "webm", scratch]);
        Directory.CreateDirectory(stage);
        try
        {
            await Processes.Run(config.Ffmpeg, args, ct, limits: guard);
            var info = new FileInfo(scratch);
            Require(info.Exists && !info.Attributes.HasFlag(FileAttributes.ReparsePoint) && info.Length > 0 && info.Length <= limit,
                "Missing or oversized story WebM");
            var probe = await Probe(scratch, "matroska");
            var converted = StoryVideoProbe(probe, info.Length, webm: true);
            Require(converted == (original with { Codec = "vp9" }), "Story WebM tracks, dimensions, frames or frame rate changed");
            string digest;
            await using (var stream = File.OpenRead(scratch))
            {
                var prefix = new byte[Math.Min(64L, stream.Length)];
                await stream.ReadExactlyAsync(prefix, ct);
                Require(IsStoryWebm(prefix), "Invalid story WebM header");
                stream.Position = 0;
                digest = Convert.ToHexStringLower(await SHA256.HashDataAsync(stream, ct));
            }
            ct.ThrowIfCancellationRequested();
            File.Move(scratch, destination);
            return [new(name, file.Label, "video/webm", info.Length, digest, probe)];
        }
        finally
        {
            // The caller owns the original MP4 and its worker directory, including on cancellation.
            File.Delete(scratch);
            Directory.Delete(stage);
        }
    }

    // An alpha USM already yields a playable VP9 alpha WebM; pass it through after checking format and size.
    private static async Task<Artifact[]> PassthroughAlphaWebmAsync(Config config, string output, Artifact file, CancellationToken token)
    {
        RequireStoryVideoName(file, webm: true);
        var root = Path.GetFullPath(output); var source = Path.Combine(root, file.Name);
        Require(file.Bytes > 0 && file.Bytes <= config.OutputBytes && File.Exists(source) && !File.GetAttributes(source).HasFlag(FileAttributes.ReparsePoint), "Invalid story alpha WebM");
        using var stream = File.OpenRead(source);
        var header = new byte[64]; var read = await stream.ReadAsync(header, token);
        Require(IsStoryWebm(header.AsSpan(0, read)), "Invalid story alpha WebM header");
        stream.Position = 0;
        var digest = Convert.ToHexStringLower(await SHA256.HashDataAsync(stream, token));
        Require(digest == file.Sha256 && new FileInfo(source).Length == file.Bytes, "Story alpha WebM digest mismatch");
        var info = StoryVideoProbe(file.Metadata, file.Bytes, webm: true);
        Require(info.Codec == "vp9" && info.Channels == 0, "Story alpha WebM must be VP9 without audio");
        return [file];
    }

    // ffprobe reports the same demuxer name for Matroska and WebM. Check the muxer's EBML DocType too.
    private static bool IsStoryWebm(ReadOnlySpan<byte> bytes) =>
        bytes.StartsWith(new byte[] { 0x1a, 0x45, 0xdf, 0xa3 }) &&
        bytes[..Math.Min(64, bytes.Length)].IndexOf(new byte[] { 0x42, 0x82, 0x84, (byte)'w', (byte)'e', (byte)'b', (byte)'m' }) >= 0;

    private static void RequireStoryVideoName(Artifact file, bool webm)
    {
        var suffix = webm ? ".webm" : ".mp4";
        Require(!AdvStory.RequirePath(file.Name).Contains('/') && file.Name.Length > suffix.Length &&
            file.Name.EndsWith(suffix, StringComparison.OrdinalIgnoreCase) && file.MediaType == (webm ? "video/webm" : "video/mp4"),
            "Invalid story video artifact name or MIME");
    }

    private static StoryVideoInfo StoryVideoProbe(object? metadata, long size, bool webm, bool worker = false)
    {
        static string Text(JsonNode? node) => node is JsonValue value && value.TryGetValue<string>(out var text) ? text : "";
        static int Positive(string? text, int max, string label)
        {
            Require(int.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out var result) && result > 0 && result <= max,
                $"Invalid story video {label}");
            return result;
        }
        var probe = (metadata as JsonObject ?? JsonSerializer.SerializeToNode(metadata, Json.Options) as JsonObject)
            ?? throw new InvalidDataException("Invalid story video probe");
        var format = probe["format"] as JsonObject ?? throw new InvalidDataException("Missing story video format");
        Require(Text(format["format_name"]).Split(',').Contains(webm ? "webm" : "mp4", StringComparer.Ordinal) &&
            format["size"]?.ToString() == size.ToString(CultureInfo.InvariantCulture), "Story video format or size mismatch");
        var streams = probe["streams"] as JsonArray ?? throw new InvalidDataException("Missing story video streams");
        Require(streams.Count is 1 or 2 && Positive(format["nb_streams"]?.ToString(), 2, "track count") == streams.Count,
            "Invalid story video track count");
        JsonObject? video = null;
        var channels = 0;
        foreach (var stream in streams)
        {
            if (stream is not JsonObject track) throw new InvalidDataException("Invalid story video track");
            switch (Text(track["codec_type"]))
            {
                case "video" when video == null:
                    video = track;
                    break;
                case "audio" when channels == 0:
                    Require(Text(track["codec_name"]) == (webm ? "opus" : "aac"), "Invalid story video audio codec");
                    channels = Positive(track["channels"]?.ToString(), 2, "audio channels");
                    _ = Count(track);
                    break;
                default: throw new InvalidDataException("Unexpected or duplicate story video track");
            }
        }
        if (video == null) throw new InvalidDataException("Missing story video track");
        var codec = Text(video["codec_name"]);
        Require(codec == "vp9" || !webm && codec == "h264", "Invalid story video codec");
        var width = Positive(video["width"]?.ToString(), 16384, "width");
        var height = Positive(video["height"]?.ToString(), 16384, "height");
        Require((long)width * height <= 8192L * 4320, "Story video dimensions exceed budget");
        var frames = Count(video);
        if (video["nb_frames"] is { } declared) Require(Positive(declared.ToString(), int.MaxValue, "declared frames") == frames,
            "Story video frame count mismatch");
        var rate = Text(video["r_frame_rate"]).Split('/');
        Require(rate.Length == 2, "Invalid story video frame rate");
        var n = Positive(rate[0], int.MaxValue, "frame rate numerator");
        var d = Positive(rate[1], int.MaxValue, "frame rate denominator");
        Require(n <= 240L * d && n >= d, "Story video frame rate outside budget");
        var divisor = (int)System.Numerics.BigInteger.GreatestCommonDivisor(n, d);
        return new(codec, width, height, frames, n / divisor, d / divisor, channels);

        // Worker may count packets when copying VP9. Our own two probes always count decoded frames.
        int Count(JsonObject track) => Positive((track["nb_read_frames"] ?? (worker ? track["nb_read_packets"] : null))?.ToString(),
            int.MaxValue, "frame count");
    }

    internal static PyObject PutStoryVideos(AdvStory.Episode episode, IReadOnlyList<PlayerStoryResourceExport> exports,
        AdvStory.SiteWriter writer)
    {
        // Different video IDs may share media but carry their own playback flags and master size.
        const string prefix = "Cri/Video/";
        var required = new Dictionary<string, Dictionary<string, PyObject>>(StringComparer.Ordinal);
        foreach (var row in episode.Commands)
        {
            if (row.Get("cmd") is not ("Movie" or "Clip") || UnityTree.Truthy(row.Get("IgnoreData"))) continue;
            if (AdvStory.IsClipMarker(row)) continue;
            var id = StoryId(row.Get("VideoID"));
            Require(long.TryParse(id, NumberStyles.None, CultureInfo.InvariantCulture, out var number) && number is > 0 and <= 9007199254740991 &&
                number.ToString(CultureInfo.InvariantCulture) == id, $"Story {episode.AdvId} invalid VideoID {id}");
            var master = episode.Videos.Get(id) as PyObject ?? throw new InvalidDataException($"Story {episode.AdvId} missing video master {id}");
            var name = AdvStory.RequirePath(UnityTree.Str(master.Get("_assetName")));
            Require(StoryId(master.Get("_id")) == id, $"Story {episode.AdvId} invalid video master {id}");
            var address = AdvStory.RequirePath(prefix + name);
            if (!required.TryGetValue(address, out var ids)) required[address] = ids = new(StringComparer.Ordinal);
            ids.TryAdd(id, master);
        }
        var resources = new HashSet<string>(StringComparer.Ordinal);
        foreach (var resource in episode.Resources.Where(r => r.Kind == "video"))
            Require(resource.Present && required.ContainsKey(resource.Address) && resources.Add(resource.Address),
                $"Story {episode.AdvId} missing, orphan or duplicate video resource {resource.Address}");
        Require(resources.Count == required.Count, $"Story {episode.AdvId} incomplete video closure");
        var videos = new PyObject();
        var prepared = new Dictionary<string, byte[]>(StringComparer.OrdinalIgnoreCase);
        foreach (var export in exports.Where(e => e.Resource.Kind == "video"))
        {
            var address = export.Resource.Address;
            Require(export.Resource.Present && resources.Remove(address) && export.Artifacts is { Length: 1 },
                $"Story {episode.AdvId} missing, orphan or ambiguous video export {address}");
            var (file, bytes) = export.Artifacts[0];
            RequireStoryVideoName(file, webm: true);
            Require(bytes.LongLength == file.Bytes && IsStoryWebm(bytes) && file.Sha256 == Convert.ToHexStringLower(SHA256.HashData(bytes)),
                $"Story {episode.AdvId} invalid WebM {address}");
            var info = StoryVideoProbe(file.Metadata, file.Bytes, webm: true);
            var path = AdvStory.RequirePath($"videos/{address[prefix.Length..]}.webm");
            Require(prepared.TryAdd(path, bytes), $"Story {episode.AdvId} duplicate video filename {path}");
            foreach (var (id, master) in required[address])
            {
                var hasAudio = master.Get("_hasAudio") switch
                {
                    bool value => value,
                    0 or 0L => false,
                    1 or 1L => true,
                    _ => throw new InvalidDataException($"Story {episode.AdvId} invalid _hasAudio {id}")
                };
                Require(hasAudio == (info.Channels != 0), $"Story {episode.AdvId} audio track mismatch {id}");
                Require(!videos.ContainsKey(id), $"Story {episode.AdvId} ambiguous video ID {id}");
                videos[id] = new PyObject
                {
                    ["master"] = master,
                    ["file"] = path,
                    ["frames"] = info.Frames,
                    ["frameRate"] = new[] { info.Rate, info.Scale },
                    ["displayWidth"] = info.Width,
                    ["displayHeight"] = info.Height
                };
            }
        }
        Require(resources.Count == 0, $"Story {episode.AdvId} missing video export");
        var files = new PyObject();
        if (videos.Count == 0) return files;
        foreach (var (path, bytes) in prepared.OrderBy(item => item.Key, StringComparer.Ordinal)) files[path] = writer.Put(path, bytes);
        const string index = "videos/videos.json";
        files[index] = writer.PutJson(index, new PyObject { ["videos"] = videos });
        return files;
    }
}
