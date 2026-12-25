using System.Collections;
using System.Text;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public static partial class AdvStory
{
    public sealed record ManifestOptions(string Language = "ja", bool Audio = false, string? AudioFormat = null,
        string Fonts = "open", string? Region = null, string[]? Regions = null);

    public static bool NeedsMotionSync(Episode episode) => episode.Commands.Any(c => (string)c["cmd"]! == "Talk" &&
        Truthy(c.Get("TargetName")) && Truthy(c.Get("VoiceIDs")) && !Truthy(c.Get("IgnoreLipSync")) && !Truthy(c.Get("IgnoreData")));

    /// <summary>Listing facts for a manifest; caller supplies the optional story-group master-data projection.</summary>
    public static PyObject StoryFacts(Episode episode, string language = "ja", IEnumerable<string>? languages = null,
        PyObject[]? groups = null, IEnumerable<PyObject>? initializeAndFinalize = null)
    {
        Require(LanguageCodes.Contains(language, StringComparer.Ordinal), "Unknown story language");
        var offered = (languages ?? [language]).ToHashSet(StringComparer.Ordinal);
        Require(offered.Count > 0 && offered.All(l => LanguageCodes.Contains(l, StringComparer.Ordinal)) && offered.Contains(language), "Invalid story languages");
        var titles = new PyObject();
        for (var i = 0; i < Languages.Length; i++)
            if (episode.Title?.Get(Languages[i]) is string { Length: > 0 } title) titles[LanguageCodes[i]] = title;
        var commands = episode.Commands.Where(c => !Truthy(c.Get("IgnoreData"))).Select(c => UnityTree.Str(c["cmd"]))
            .Concat((initializeAndFinalize ?? []).Select(c => CommandName(UnityTree.Long(c["Command"])))).Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToArray();
        return new()
        {
            ["advId"] = episode.AdvId,
            ["asset"] = episode.Asset,
            ["sheetName"] = Clone(episode.Master.Get("_sheetName", "")),
            ["playbackMode"] = Clone(episode.Master.Get("_playbackMode", 0L)),
            ["titles"] = titles,
            ["groups"] = Clone(groups ?? []),
            ["commands"] = commands,
            ["commandCount"] = (long)episode.Commands.Length,
            ["language"] = language,
            ["languages"] = LanguageCodes.Where(offered.Contains).ToArray(),
        };
    }

    // Matches StorySession (Movie/Clip): VideoID == 0 (or omitted) stops/fades the active clip or no-ops without a video shard.
    internal static bool IsClipMarker(PyObject command) =>
        command.Get("cmd") as string is "Clip" or "Movie" &&
        command.Get("VideoID") is null or 0 or 0L or "0";
    /// <summary>Builds the StorySession file index; media document paths are supplied only when their exporters ran.</summary>
    public static PyObject BuildStoryIndex(Episode episode, PyObject models, PyObject audio, PyObject? mediaPaths = null)
    {
        Require(episode.AdvId > 0, "Invalid runtime story id");
        var modelRefs = new PyObject();
        foreach (var (address, value) in models.OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            _ = RequirePath(address);
            Require(address.StartsWith("Character/Live2D/", StringComparison.Ordinal) && value is string id &&
                id.Length > 0 && id.All(c => char.IsAsciiLetterLower(c) || char.IsAsciiDigit(c) || c == '_'),
                "Invalid runtime story model reference");
            modelRefs[address] = value;
        }
        var audioRefs = new PyObject();
        foreach (var (sheet, value) in audio.OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            Require(sheet.Length > 0 && !sheet.Contains('/') && value is string, "Invalid runtime story audio reference");
            var path = RequirePath(UnityTree.Str(value));
            audioRefs[sheet] = path;
        }
        var media = new PyObject();
        foreach (var field in new[] { "frames", "effects", "postEffects", "stills", "talkWindows", "chat", "videos" })
        {
            var value = mediaPaths?.Get(field);
            if (value is string path) media[field] = RequirePath(path);
            else
            {
                Require(value == null, $"Invalid runtime story media reference {field}");
                media[field] = null;
            }
        }
        var requiredMedia = new HashSet<string>(StringComparer.Ordinal);
        foreach (var command in episode.Commands)
        {
            if (Truthy(command.Get("IgnoreData")) || IsClipMarker(command)) continue;
            // Empty targets close the current frame/still or clear the active post effect.
            if (command.Get("cmd") as string is "Frame" or "Still" or "PostEffect" &&
                string.IsNullOrWhiteSpace(command.Get("TargetAssetName") as string)) continue;
            switch (command.Get("cmd") as string)
            {
                case "Frame": requiredMedia.Add("frames"); break;
                case "Effect": requiredMedia.Add("effects"); break;
                case "PostEffect": requiredMedia.Add("postEffects"); break;
                case "Still": requiredMedia.Add("stills"); break;
                case "ChatWindow":
                case "ChatTalk":
                case "ChatStamp":
                case "ChatRead":
                case "ChatTyping": requiredMedia.Add("chat"); break;
                case "Movie":
                case "Clip": requiredMedia.Add("videos"); break;
            }
        }
        foreach (var field in requiredMedia)
            Require(media[field] is string, $"Story command requires an exported {field}.json logical file");
        return new PyObject
        {
            ["advId"] = episode.AdvId,
            ["episode"] = "episode.json",
            ["scene"] = "scene.json",
            ["ui"] = "ui/ui.json",
            ["models"] = modelRefs,
            ["audio"] = audioRefs,
            ["frames"] = media["frames"],
            ["effects"] = media["effects"],
            ["postEffects"] = media["postEffects"],
            ["stills"] = media["stills"],
            ["talkWindows"] = media["talkWindows"],
            ["chat"] = media["chat"],
            ["videos"] = media["videos"],
            ["crilips"] = null,
        };
    }

    /// <summary>
    /// A story-site manifest from already-exported common/per-language files. This is deliberately not an exporter for
    /// scene/UI/CRI media: the caller must provide every playable document and must not label an episode-only worker
    /// result as a complete story. Every file descriptor and relative path is validated before a manifest is returned.
    /// </summary>
    public static PyObject BuildManifest(long advId, PyObject story, PyObject files, PyObject? languages = null,
        PyObject? models = null, ManifestOptions? options = null, PyObject? host = null, bool motionSync = false)
    {
        Require(advId > 0, "Invalid ADV id"); options ??= new();
        Require(LanguageCodes.Contains(options.Language, StringComparer.Ordinal), "Unknown story language");
        Require(options.Fonts is "open" or "game", "Unknown story font source");
        Require(!options.Audio || options.AudioFormat is { Length: > 0 } format && SafeToken(format), "Story audio needs a format");
        if (options.Region != null) Require(SafeToken(options.Region), "Invalid story region");
        Require(!story.ContainsKey("advId") || UnityTree.Long(story["advId"]) == advId, "Story manifest id mismatch");
        var common = FileMap(files);
        var per = new PyObject();
        foreach (var (language, value) in languages ?? new PyObject())
        {
            Require(LanguageCodes.Contains(language, StringComparer.Ordinal), "Unknown story language");
            var group = UnityTree.Obj(value);
            Require(group.Count == 1 && group.ContainsKey("files"), "Invalid story language group");
            var own = FileMap(UnityTree.Obj(group["files"]));
            Require(!own.Keys.Intersect(common.Keys, StringComparer.Ordinal).Any(), "Duplicate common and language story path");
            per[language] = new PyObject { ["files"] = own };
        }
        var refs = new PyObject();
        foreach (var (id, value) in models ?? new PyObject())
        {
            Require(id.Length > 0 && id.All(c => char.IsAsciiLetterLower(c) || char.IsAsciiDigit(c) || c == '_'), "Unsafe story model id");
            var path = RequirePath(UnityTree.Str(value));
            Require(path == $"models/{id}.json", "Story model manifest path mismatch");
            refs[id] = path;
        }
        var commands = story.Get("commands", Array.Empty<object?>());
        Require(commands is IList commandList && commandList.Cast<object?>().All(c => c is string), "Invalid story command requirements");
        var result = new PyObject
        {
            ["format"] = ManifestFormat,
            ["root"] = options.Region == null ? "../" : "../../",
            ["models"] = refs,
            ["advId"] = advId,
            ["story"] = Clone(story),
            ["language"] = options.Language,
            ["audio"] = options.Audio,
            ["audioFormat"] = options.Audio ? options.AudioFormat : null,
            ["fonts"] = options.Fonts,
            ["requires"] = new PyObject
            {
                ["commands"] = ((IList)commands!).Cast<string>().Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToArray(),
                ["cubismCore"] = true,
                ["motionSync"] = motionSync
            },
            ["files"] = common,
            ["languages"] = per,
        };
        if (host != null) result["host"] = Clone(host);
        if (options.Region != null) result["regions"] = new[] { options.Region };
        if (options.Regions is { } regions)
        {
            Require(options.Region == null && regions.Length > 0 && regions.All(SafeToken) &&
                regions.Distinct(StringComparer.Ordinal).Count() == regions.Length, "Invalid story regions");
            result["regions"] = regions.ToArray();
        }
        return result;
    }
    static bool SafeToken(string value) => value.Length is > 0 and <= 64 && value.All(c => char.IsAsciiLetterOrDigit(c) || c is '_' or '-');
    static bool SplitKey(string key) => key.Length > 0 && key.All(c => char.IsAsciiLetterOrDigit(c) || c is '_' or '$' or '.' or '-');
    static PyObject FileMap(PyObject source)
    {
        Require(source.Count <= MaxRows, "Story file budget");
        var output = new PyObject();
        foreach (var (path, value) in source.OrderBy(p => p.Key, StringComparer.Ordinal))
        {
            RequirePath(path); var entry = UnityTree.Obj(value); ValidateEntry(entry);
            output[path] = Clone(entry);
        }
        return output;
    }
    static string AssetName(object? value)
    {
        var path = RequirePath(UnityTree.Str(value));
        SiteEncoding.ValidateAssetPath(path);
        return path;
    }
    static long EntrySize(object? value)
    {
        var size = UnityTree.Long(value); Require(size >= 0, "Invalid story file size"); return size;
    }
    static long AddSize(long left, long right)
    {
        Require(right >= 0 && left <= long.MaxValue - right, "Story size overflow"); return left + right;
    }
    static void ValidateEntry(PyObject entry)
    {
        Require(entry.ContainsKey("size") && entry.ContainsKey("asset") != entry.ContainsKey("parts"), "Invalid story file descriptor");
        var size = EntrySize(entry["size"]);
        if (entry.ContainsKey("asset"))
        {
            Require(entry.Count == (entry.ContainsKey("stored") ? 3 : 2), "Invalid story file descriptor fields");
            var asset = AssetName(entry["asset"]);
            var stored = entry.TryGetValue("stored", out var st) ? EntrySize(st) : (long?)null;
            Require(SiteEncoding.IsGzipAsset(asset) == stored.HasValue, "Story stored size requires a .gz asset");
            return;
        }
        Require(entry.Count == 2 && entry["parts"] is IList parts && parts.Count is >= 2 and <= MaxRows, "Invalid story JSON parts");
        var keys = new HashSet<string>(StringComparer.Ordinal); long whole = 2; var index = 0;
        foreach (var item in (IList)entry["parts"]!)
        {
            Require(item is IList part && part.Count is 3 or 4, "Invalid story JSON part");
            var row = (IList)item!; var key = UnityTree.Str(row[0]);
            Require(SplitKey(key) && keys.Add(key), "Duplicate or unsafe story JSON part key");
            var asset = AssetName(row[1]); var length = EntrySize(row[2]);
            var stored = row.Count == 4 ? EntrySize(row[3]) : (long?)null;
            Require(SiteEncoding.IsGzipAsset(asset) == stored.HasValue, "Story part stored size requires a .gz asset");
            whole = AddSize(whole, AddSize(index++ > 0 ? 1 : 0, AddSize(PyJson.Minified(key).LongLength + 1, length)));
        }
        Require(whole == size, "Story JSON part sizes do not rejoin");
    }

    /// <summary>Content-addressed story assets, shared with ChartSite/ModelSite. Existing blobs are hash-verified.</summary>
    public sealed class SiteWriter
    {
        public string Root { get; }
        readonly long limit;
        readonly long totalLimit;
        readonly Dictionary<string, long> used = new(StringComparer.Ordinal);
        long total;
        public long TotalBytes => total;
        public SiteWriter(string root, long limit = 512L << 20, long? totalLimit = null)
        {
            Require(!string.IsNullOrWhiteSpace(root) && limit > 0 && (totalLimit == null || totalLimit >= limit),
                "Invalid story store");
            Root = Path.GetFullPath(root); this.limit = limit; this.totalLimit = totalLimit ?? limit;
        }
        public PyObject Put(string path, byte[] data, bool compress = true)
        {
            RequirePath(path);
            var extension = Path.GetExtension(path).TrimStart('.').ToLowerInvariant();
            Require(extension.Length == 0 || extension.Length is <= 16 && extension.All(char.IsAsciiLetterOrDigit), "Invalid story asset extension");
            var encoded = SiteEncoding.Encode(path, data, compress);
            var relative = $"assets/{encoded.Name}";
            var diskSize = encoded.DiskBytes.LongLength;
            if (!used.ContainsKey(relative))
                Require(data.LongLength <= limit && data.LongLength <= totalLimit - total, "Story output budget");
            var target = Local(relative);
            var matches = File.Exists(target) && new FileInfo(target).Length == diskSize &&
                File.ReadAllBytes(target).AsSpan().SequenceEqual(encoded.DiskBytes);
            if (!matches) WriteAtomic(relative, encoded.DiskBytes);
            if (used.TryAdd(relative, data.LongLength)) total += data.LongLength;
            return SiteEncoding.EntryPy(relative, data.LongLength, encoded.StoredSize);
        }
        public PyObject PutJson(string path, object? document, bool splitAlways = false, int splitMinBytes = 512 * 1024)
        {
            RequirePath(path); Require(splitMinBytes >= 0, "Invalid story JSON split limit");
            var data = CanonicalJson(document);
            if (!(splitAlways || path is "scene.json" or "ui/ui.json" || data.Length > splitMinBytes) ||
                PyJson.Parse(data) is not PyObject { Count: >= 2 } obj || !obj.Keys.All(SplitKey)) return Put(path, data);
            var parts = new List<object?>();
            foreach (var (key, value) in obj)
            {
                var text = CanonicalJson(value); var entry = Put("part.json", text);
                parts.Add(entry.TryGetValue("stored", out var stored)
                    ? new object?[] { key, entry["asset"], text.LongLength, stored }
                    : new object?[] { key, entry["asset"], text.LongLength });
            }
            var result = new PyObject { ["size"] = data.LongLength, ["parts"] = parts };
            ValidateEntry(result);
            return result;
        }
        /// <summary>Reads and verifies a descriptor from this local store, rejoining split objects without a network.</summary>
        public byte[] Read(PyObject entry)
        {
            ValidateEntry(entry);
            Require(EntrySize(entry["size"]) <= limit && EntrySize(entry["size"]) <= int.MaxValue, "Story read budget");
            if (entry.ContainsKey("asset"))
                return ReadAsset(entry["asset"], EntrySize(entry["size"]), entry.TryGetValue("stored", out var st) ? EntrySize(st) : null);
            using var output = new MemoryStream(); output.WriteByte((byte)'{'); var first = true;
            foreach (var item in (IList)entry["parts"]!)
            {
                var part = (IList)item!;
                if (!first) output.WriteByte((byte)','); first = false;
                output.Write(PyJson.Minified(part[0])); output.WriteByte((byte)':');
                output.Write(ReadAsset(part[1], EntrySize(part[2]), part.Count == 4 ? EntrySize(part[3]) : null));
            }
            output.WriteByte((byte)'}');
            Require(output.Length == EntrySize(entry["size"]), "Story JSON size mismatch");
            return output.ToArray();
        }
        byte[] ReadAsset(object? asset, long size, long? stored)
        {
            var relative = AssetName(asset); var target = Local(relative); var info = new FileInfo(target);
            var diskSize = stored ?? size;
            Require(info.Exists && info.Length == diskSize && diskSize <= limit && diskSize <= int.MaxValue && size <= limit, "Missing or wrong-sized story blob");
            return SiteEncoding.DecodeAndVerify(relative, File.ReadAllBytes(target), size, stored);
        }
        public PyObject WriteManifest(long advId, PyObject story, PyObject files, PyObject? languages = null,
            PyObject? models = null, ManifestOptions? options = null, PyObject? host = null, bool motionSync = false)
        {
            var manifest = BuildManifest(advId, story, files, languages, models, options, host, motionSync);
            foreach (var map in new[] { UnityTree.Obj(manifest["files"]) }.Concat(UnityTree.Obj(manifest["languages"]).Select(p => UnityTree.Obj(UnityTree.Obj(p.Value)["files"]))))
                foreach (var (_, value) in map) _ = Read(UnityTree.Obj(value));
            var relative = $"stories/{(options?.Region == null ? "" : options.Region + "/")}{advId.ToString(System.Globalization.CultureInfo.InvariantCulture)}.json";
            var data = CanonicalJson(manifest); Require(data.LongLength <= limit, "Story manifest budget");
            WriteAtomic(relative, data);
            return manifest;
        }
        string Local(string relative)
        {
            RequirePath(relative);
            var current = Root;
            RejectLink(current);
            foreach (var part in relative.Split('/')) { current = Path.Combine(current, part); RejectLink(current); }
            return current;
        }
        static void RejectLink(string path)
        {
            if (Path.Exists(path)) Require(!File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint), "Symlink story store path");
        }
        void WriteAtomic(string relative, byte[] data)
        {
            var path = Local(relative); var directory = Path.GetDirectoryName(path)!;
            Directory.CreateDirectory(directory);
            _ = Local(relative);
            var temporary = Path.Combine(directory, "." + Guid.NewGuid().ToString("N") + ".part");
            try { File.WriteAllBytes(temporary, data); File.Move(temporary, path, true); }
            finally { if (File.Exists(temporary)) File.Delete(temporary); }
        }
    }
}
