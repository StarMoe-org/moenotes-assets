using System.Globalization;
using System.Numerics;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;

namespace MoenotesAssets;

public sealed partial class AssetService
{
    internal sealed record StoryAudioProjection(PyObject Files, PyObject Audio);
    private sealed record StoryAudioCueFile(string Cue, byte[] Bytes, int SampleRate, int Channels, long Samples);
    private sealed record StoryAudioSheetFiles(string Sheet, StoryAudioCueFile[] Cues);

    /// <summary>Projects complete CRI audio exports into the StoryStore's logical audio tree.</summary>
    internal static StoryAudioProjection BuildStoryAudioProjection(AdvStory.Episode episode,
        IReadOnlyList<PlayerStoryResourceExport> exports, AdvStory.SiteWriter writer)
    {
        var sheetsById = new Dictionary<string, string>(StringComparer.Ordinal);
        var sheetIdsByName = new Dictionary<string, string>(StringComparer.Ordinal);
        var cuesBySheet = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        foreach (var (key, value) in episode.Cuesheets)
        {
            Require(value is PyObject, $"Story {episode.AdvId} has an invalid cue-sheet row {key}");
            var row = (PyObject)value!;
            var id = StoryAudioId(row.Get("_id"));
            Require(id == key && sheetsById.TryAdd(id, ""), $"Story {episode.AdvId} has a duplicate or mismatched cue-sheet id {key}");
            var sheet = StoryAudioSegment(row.Get("_cueSheetName") as string, "cue-sheet name");
            Require(sheetIdsByName.TryAdd(sheet, id), $"Story {episode.AdvId} has duplicate cue-sheet name {sheet}");
            sheetsById[id] = sheet;
        }

        foreach (var (key, value) in episode.Sounds)
        {
            Require(value is PyObject, $"Story {episode.AdvId} has an invalid sound row {key}");
            var row = (PyObject)value!;
            Require(StoryAudioId(row.Get("_id")) == key, $"Story {episode.AdvId} has a mismatched sound id {key}");
            var sheetId = StoryAudioId(row.Get("_soundCueSheetID"));
            Require(sheetId != "0", $"Story {episode.AdvId} sound {key} has no cue-sheet id");
            if (!sheetsById.TryGetValue(sheetId, out var sheet))
                throw new InvalidDataException($"Story {episode.AdvId} sound {key} references a missing cue sheet {sheetId}");
            var cue = StoryAudioSegment(row.Get("_cueName") as string, "cue name");
            if (!cuesBySheet.TryGetValue(sheet, out var cues)) cuesBySheet[sheet] = cues = new(StringComparer.Ordinal);
            cues.Add(cue);
        }

        var audioExports = new Dictionary<string, PlayerStoryResourceExport>(StringComparer.Ordinal);
        foreach (var exported in exports.Where(item => item.Resource.Kind == "audio"))
        {
            Require(exported.Resource.Present, $"Story {episode.AdvId} has a missing audio resource {exported.Resource.Address}");
            var address = AdvStory.RequirePath(exported.Resource.Address);
            const string prefix = "Cri/Sound/";
            Require(address.StartsWith(prefix, StringComparison.Ordinal),
                $"Story {episode.AdvId} has an invalid audio resource address {address}");
            var sheet = StoryAudioSegment(address[prefix.Length..], "audio resource sheet");
            Require(sheetIdsByName.ContainsKey(sheet), $"Story {episode.AdvId} has an unowned audio resource {address}");
            Require(audioExports.TryAdd(sheet, exported), $"Story {episode.AdvId} has duplicate audio exports for {sheet}");
        }

        var preparedSheets = new List<StoryAudioSheetFiles>();
        foreach (var sheet in cuesBySheet.Keys.Order(StringComparer.Ordinal))
        {
            Require(audioExports.TryGetValue(sheet, out var exported),
                $"Story {episode.AdvId} is missing the audio export for cue sheet {sheet}");
            Require(exported!.Artifacts is { Length: > 0 }, $"Story {episode.AdvId} cue sheet {sheet} has no audio artifacts");
            var expectedCues = cuesBySheet[sheet];
            var mappedCues = new HashSet<string>(StringComparer.Ordinal);
            var artifactNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var cueFiles = new List<StoryAudioCueFile>();
            foreach (var item in exported.Artifacts)
            {
                var artifact = item.Artifact;
                var artifactName = artifact.Name;
                Require(!AdvStory.RequirePath(artifactName).Contains('/') && artifactNames.Add(artifactName) &&
                    artifactName.Length > 4 && artifactName.EndsWith(".m4a", StringComparison.OrdinalIgnoreCase),
                    $"Story {episode.AdvId} has an unsafe audio artifact filename {artifactName}");
                var bytes = item.Bytes;
                if (bytes is not { Length: >= 12 } || !bytes.AsSpan(4, 4).SequenceEqual("ftyp"u8))
                    throw new InvalidDataException($"Story {episode.AdvId} has an invalid M4A header {sheet}/{artifactName}");
                Require(artifact.MediaType == "audio/mp4" && artifact.Bytes > 0 && bytes.LongLength == artifact.Bytes &&
                    artifact.Sha256 == Convert.ToHexStringLower(SHA256.HashData(bytes)),
                    $"Story {episode.AdvId} has an invalid AAC artifact {sheet}/{artifactName}");

                var metadata = StoryAudioMetadata(artifact.Metadata, episode.AdvId, sheet, artifactName);
                var cueNames = metadata["cues"] as JsonArray ??
                    throw new InvalidDataException($"Story {episode.AdvId} AAC artifact has no cue list {sheet}/{artifactName}");
                Require(cueNames.Count > 0, $"Story {episode.AdvId} AAC artifact has an empty cue list {sheet}/{artifactName}");
                var probe = metadata["probe"] as JsonObject ??
                    throw new InvalidDataException($"Story {episode.AdvId} AAC artifact has no ffprobe data {sheet}/{artifactName}");
                var info = StoryAudioProbe(probe, episode.AdvId, sheet, artifactName);
                var artifactCues = new HashSet<string>(StringComparer.Ordinal);
                foreach (var cueValue in cueNames)
                {
                    // Worker serializes each Cue(Id, Name) as {id,name}; older exports used bare names.
                    var cueName = cueValue is JsonObject entry ? entry["name"] : cueValue;
                    var cue = StoryAudioSegment(cueName is JsonValue scalar && scalar.TryGetValue<string>(out var name) ? name : null,
                        "artifact cue name");
                    Require(artifactCues.Add(cue), $"Story {episode.AdvId} AAC artifact repeats cue {sheet}/{cue}");
                    Require(expectedCues.Contains(cue), $"Story {episode.AdvId} has an unowned AAC cue {sheet}/{cue}");
                    Require(mappedCues.Add(cue), $"Story {episode.AdvId} has duplicate AAC artifacts for cue {sheet}/{cue}");
                    cueFiles.Add(new(cue, bytes, info.SampleRate, info.Channels, info.Samples));
                }
            }
            Require(expectedCues.SetEquals(mappedCues),
                $"Story {episode.AdvId} cue sheet {sheet} has missing audio cues: {string.Join(",", expectedCues.Except(mappedCues, StringComparer.Ordinal).Order(StringComparer.Ordinal))}");
            preparedSheets.Add(new(sheet, [.. cueFiles.OrderBy(cue => cue.Cue, StringComparer.Ordinal)]));
        }
        Require(audioExports.Count == cuesBySheet.Count, $"Story {episode.AdvId} has an unprojected audio export");

        var files = new PyObject();
        var audio = new PyObject();
        foreach (var prepared in preparedSheets)
        {
            var cueDocument = new PyObject();
            foreach (var cue in prepared.Cues)
            {
                var logicalPath = $"audio/{prepared.Sheet}/{cue.Cue}.m4a";
                files[logicalPath] = writer.Put(logicalPath, cue.Bytes);
                cueDocument[cue.Cue] = new PyObject
                {
                    ["file"] = cue.Cue + ".m4a",
                    ["sampleRate"] = cue.SampleRate,
                    ["channels"] = cue.Channels,
                    ["samples"] = cue.Samples
                };
            }
            var cuePath = $"audio/{prepared.Sheet}/cues.json";
            files[cuePath] = writer.PutJson(cuePath, cueDocument);
            audio[prepared.Sheet] = $"audio/{prepared.Sheet}";
        }
        return new(files, audio);
    }

    private static string StoryAudioId(object? value) => value switch
    {
        string text => text,
        byte or sbyte or short or ushort or int or uint or long or ulong => Convert.ToString(value, CultureInfo.InvariantCulture)!,
        _ => throw new InvalidDataException("Invalid story audio shard id")
    };

    private static string StoryAudioSegment(string? value, string label)
    {
        Require(value is { Length: > 0 }, $"Missing story audio {label}");
        _ = AdvStory.RequirePath(value!);
        Require(!value!.Contains('/'), $"Unsafe story audio {label}");
        return value;
    }

    private static JsonObject StoryAudioMetadata(object? value, long advId, string sheet, string artifact)
    {
        JsonNode? node;
        try { node = value as JsonNode ?? JsonSerializer.SerializeToNode(value, Json.Options); }
        catch (Exception error) when (error is JsonException or NotSupportedException)
        { throw new InvalidDataException($"Story {advId} has invalid AAC metadata {sheet}/{artifact}", error); }
        return node as JsonObject ?? throw new InvalidDataException($"Story {advId} has invalid AAC metadata {sheet}/{artifact}");
    }

    private static (int SampleRate, int Channels, long Samples) StoryAudioProbe(JsonObject probe,
        long advId, string sheet, string artifact)
    {
        var streams = probe["streams"] as JsonArray ??
            throw new InvalidDataException($"Story {advId} AAC probe has no streams {sheet}/{artifact}");
        Require(streams.Count == 1 && streams[0] is JsonObject,
            $"Story {advId} AAC probe must contain exactly one audio stream {sheet}/{artifact}");
        var stream = (JsonObject)streams[0]!;
        Require(stream["codec_type"] is JsonValue kind && kind.TryGetValue<string>(out var k) && k == "audio" &&
            stream["codec_name"] is JsonValue codec && codec.TryGetValue<string>(out var c) && c == "aac",
            $"Story {advId} AAC probe has an unsupported stream {sheet}/{artifact}");
        var sampleRate = StoryAudioPositiveInt(stream["sample_rate"], "sample rate", advId, sheet, artifact);
        var channels = StoryAudioPositiveInt(stream["channels"], "channel count", advId, sheet, artifact);
        Require(channels is 1 or 2, $"Story {advId} AAC probe has an unsupported channel count {sheet}/{artifact}");

        var durationTs = StoryAudioPositiveLong(stream["duration_ts"], "duration_ts", advId, sheet, artifact);
        var timeBase = stream["time_base"] is JsonValue timeValue && timeValue.TryGetValue<string>(out var text) ? text : null;
        var slash = timeBase?.IndexOf('/') ?? -1;
        long numerator = 0, denominator = 0;
        Require(slash > 0 && slash < timeBase!.Length - 1 && timeBase.IndexOf('/', slash + 1) < 0 &&
            long.TryParse(timeBase.AsSpan(0, slash), NumberStyles.None, CultureInfo.InvariantCulture, out numerator) && numerator > 0 &&
            long.TryParse(timeBase.AsSpan(slash + 1), NumberStyles.None, CultureInfo.InvariantCulture, out denominator) && denominator > 0,
            $"Story {advId} AAC probe has an invalid time base {sheet}/{artifact}");
        var sampleNumerator = (BigInteger)durationTs * numerator * sampleRate;
        var samples = BigInteger.DivRem(sampleNumerator, denominator, out var remainder);
        Require(remainder.IsZero && samples > 0 && samples <= long.MaxValue,
            $"Story {advId} AAC probe has no exact sample count {sheet}/{artifact}");
        return (sampleRate, channels, (long)samples);
    }

    private static int StoryAudioPositiveInt(JsonNode? node, string label, long advId, string sheet, string artifact)
    {
        var value = StoryAudioPositiveLong(node, label, advId, sheet, artifact);
        Require(value <= 768_000 && value <= int.MaxValue, $"Story {advId} AAC probe has an invalid {label} {sheet}/{artifact}");
        return (int)value;
    }

    private static long StoryAudioPositiveLong(JsonNode? node, string label, long advId, string sheet, string artifact)
    {
        var text = node is JsonValue scalar && scalar.TryGetValue<string>(out var stringValue) ? stringValue : node?.ToJsonString();
        long value = 0;
        Require(long.TryParse(text, NumberStyles.None, CultureInfo.InvariantCulture, out value) && value > 0,
            $"Story {advId} AAC probe has an invalid {label} {sheet}/{artifact}");
        return value;
    }
}
