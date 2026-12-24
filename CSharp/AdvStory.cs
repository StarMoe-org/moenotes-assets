using System.Collections;
using System.Globalization;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

/// <summary>
/// Offline ADV episode data, independent of Unity readers, master-data storage and nnnotes. The Unity seam accepts
/// <see cref="UnityTree.Read"/> values; TextAsset shards may contain plain or gzip-compressed UTF-8 JSON. Resource
/// discovery reports missing catalog keys rather than silently dropping them. Presentation/UI/media conversion is
/// intentionally separate: an episode document is not a playable story manifest on its own.
/// </summary>
public static partial class AdvStory
{
    public const long DefaultLimit = 64L << 20;
    public const int MaxRows = 100000;
    public const string EpisodePrefix = "Adv/Episode/";
    public const string PlayerSettingsKey = "EmbCommon/Adv/Settings/AdvPlayerSettings";
    public const string ManifestFormat = "ournotes.story-manifest/2";
    static readonly string[] Languages = ["japanese", "english", "traditionalChinese", "simplifiedChinese", "korean"];
    static readonly string[] LanguageCodes = ["ja", "en", "zh-Hant", "zh-Hans", "ko"];
    static readonly Dictionary<long, string> Commands = new()
    {
        [0] = "In",
        [1] = "Out",
        [2] = "Talk",
        [3] = "Delay",
        [4] = "Shake",
        [5] = "FadeOut",
        [6] = "FadeIn",
        [7] = "Focus",
        [9] = "Forward",
        [10] = "Back",
        [11] = "Flash",
        [12] = "Brightness",
        [13] = "MoveToRight",
        [14] = "MoveToLeft",
        [15] = "Bgm",
        [16] = "SoundVolume",
        [17] = "Expression",
        [18] = "Pause",
        [19] = "Resume",
        [20] = "Location",
        [21] = "Motion",
        [23] = "Character",
        [24] = "Costume",
        [25] = "Stage",
        [26] = "Movie",
        [27] = "Clip",
        [28] = "Subtitles",
        [29] = "Wait",
        [30] = "Still",
        [31] = "Se",
        [32] = "Angle",
        [33] = "Pan",
        [34] = "Tilt",
        [35] = "TalkWindow",
        [36] = "ChatWindow",
        [37] = "ChatTalk",
        [38] = "ChatStamp",
        [39] = "ChatRead",
        [40] = "ChoiceSet",
        [41] = "ChoiceShow",
        [42] = "GoTo",
        [43] = "PostEffect",
        [44] = "Frame",
        [45] = "Timeline",
        [46] = "Look",
        [47] = "Pedestal",
        [48] = "Track",
        [49] = "DoF",
        [50] = "Role",
        [51] = "CameraShake",
        [52] = "Voice",
        [53] = "Zoom",
        [54] = "Effect",
        [55] = "Alpha",
        [56] = "ForceAuto",
        [57] = "StageEnv",
        [58] = "RimLight",
        [59] = "CancelDelay",
        [60] = "MoveToUp",
        [61] = "MoveToDown",
        [62] = "MoveToForward",
        [63] = "MoveToBack",
        [64] = "MoveToDirection",
        [65] = "ChatTyping",
        [66] = "LookTarget",
        [67] = "PanV2",
        [68] = "MotionLoop",
        [69] = "EyeBlink",
    };
    static readonly Dictionary<string, (string Kind, string Prefix)> ResourcePrefixes = new(StringComparer.Ordinal)
    {
        ["Character"] = ("live2d", "Character/Live2D/"),
        ["Stage"] = ("stage", "Adv/Stage/"),
        ["Still"] = ("still", "Adv/Still/"),
        ["Frame"] = ("frame", "Adv/Frame/"),
        ["Effect"] = ("effect", "Adv/Effect/"),
        ["PostEffect"] = ("posteffect", "Adv/PostEffect/"),
        ["Timeline"] = ("timeline", "Adv/Timeline/"),
        ["ChatStamp"] = ("chatstamp", "Adv/Chat/Stamp/"),
    };

    public sealed record Shard(PyObject[] Header, PyObject[] Rows)
    {
        public static Shard Empty => new([], []);
    }
    public sealed record ShardPayloads(byte[]? Text = null, byte[]? Sound = null, byte[]? SoundCueSheet = null, byte[]? Video = null);
    public sealed record Shards(Shard Text, Shard Sound, Shard CueSheets, Shard Video);
    public sealed record Resource(string Kind, string Address, bool Present)
    {
        public PyObject Document() => new() { ["kind"] = Kind, ["address"] = Address, ["present"] = Present };
    }
    public sealed record Episode(long AdvId, string Asset, PyObject[] Commands, PyObject Text, PyObject Sounds,
        PyObject Cuesheets, PyObject Videos, Resource[] Resources, PyObject Master, PyObject? Title)
    {
        public PyObject Document() => new()
        {
            ["advId"] = AdvId,
            ["asset"] = Asset,
            ["commandCount"] = (long)Commands.Length,
            ["commands"] = Commands,
            ["text"] = Text,
            ["sounds"] = Sounds,
            ["cuesheets"] = Cuesheets,
            ["videos"] = Videos,
            ["resources"] = Resources.Select(r => (object?)r.Document()).ToArray(),
            ["master"] = Master,
            ["title"] = Title,
        };
    }

    /// <summary>
    /// Serializable worker inputs, supplied from one pinned catalog/master scope. ShardInternals maps Text, Sound,
    /// SoundCueSheet and Video to their catalog InternalIds; an omitted sibling is absent, never guessed from another
    /// TextAsset. PresentKeys is the catalog's known key set, not just the downloaded bundle keys. No network is used.
    /// </summary>
    public sealed record WorkerContext(long AdvId, string Asset, string[] PresentKeys, JsonObject? Master = null,
        JsonObject? Title = null, JsonObject[]? Chats = null, string? DefaultTransition = null,
        Dictionary<string, string>? ShardInternals = null);

    public static string CommandName(long value) => Commands.GetValueOrDefault(value) ?? "Cmd" + value.ToString(CultureInfo.InvariantCulture);

    /// <summary>A JSON TextAsset after bounded decompression; a UTF-8 BOM is accepted.</summary>
    public static object? ParsePayload(byte[] payload, long limit = DefaultLimit)
    {
        Require(limit > 0 && limit <= int.MaxValue, "Invalid ADV payload limit");
        return PyJson.Parse(Utf8(BinaryTools.DecodeText(payload, limit)));
    }
    static ReadOnlySpan<byte> Utf8(byte[] bytes) => bytes.AsSpan().StartsWith(new byte[] { 0xef, 0xbb, 0xbf }) ? bytes.AsSpan(3) : bytes;

    public static Shard ParseShard(byte[]? payload, long limit = DefaultLimit)
    {
        Require(limit > 0 && limit <= int.MaxValue, "Invalid ADV payload limit");
        if (payload == null) return Shard.Empty;
        var decoded = BinaryTools.DecodeText(payload, limit);
        var bytes = Utf8(decoded);
        var blank = true;
        foreach (var b in bytes) if (b is not ((byte)' ' or (byte)'\r' or (byte)'\n' or (byte)'\t')) { blank = false; break; }
        if (blank) return Shard.Empty;
        var document = UnityTree.Obj(PyJson.Parse(bytes));
        return new(Rows(document.Get("_header", new List<object?>()), "ADV shard header"),
            Rows(document.Get("_allData", new List<object?>()), "ADV shard rows"));
    }
    public static Shards ParseShards(ShardPayloads payloads, long limit = DefaultLimit) => new(
        ParseShard(payloads.Text, limit), ParseShard(payloads.Sound, limit),
        ParseShard(payloads.SoundCueSheet, limit), ParseShard(payloads.Video, limit));

    /// <summary>The serialized order is significant. Accepts the typetree root or its already-read Collection.</summary>
    public static PyObject[] CommandCollection(object? tree)
    {
        if (tree is PyObject root)
        {
            Require(root.ContainsKey("Collection"), "ADV episode has no Collection");
            tree = root["Collection"];
        }
        var collection = Rows(tree, "ADV Collection");
        foreach (var row in collection)
        {
            Require(row.ContainsKey("Index") && row.ContainsKey("Command"), "ADV command needs Index and Command");
            _ = UnityTree.Long(row["Index"]); _ = UnityTree.Long(row["Command"]);
        }
        return collection;
    }
    static PyObject[] Rows(object? value, string label)
    {
        Require(value is IList && value is not byte[], label + " must be an array");
        var list = (IList)value!;
        Require(list.Count <= MaxRows, label + " budget");
        var rows = new PyObject[list.Count];
        for (var i = 0; i < rows.Length; i++) rows[i] = UnityTree.Obj(list[i]);
        return rows;
    }

    public static PyObject[] EnrichCommands(IEnumerable<PyObject> collection, Shards shards)
    {
        var text = RowIndex(shards.Text); var sounds = RowIndex(shards.Sound);
        var output = new List<PyObject>();
        foreach (var row in collection)
        {
            Require(output.Count < MaxRows, "ADV Collection budget");
            Require(row.ContainsKey("Index") && row.ContainsKey("Command"), "ADV command needs Index and Command");
            var command = UnityTree.Long(row["Command"]);
            var item = new PyObject { ["i"] = UnityTree.Long(row["Index"]), ["cmd"] = CommandName(command), ["raw"] = command };
            foreach (var (key, value) in row)
                if (key is not ("Index" or "Command") && !Default(value)) item[key] = Clone(value);
            if (Truthy(row.Get("VoiceIDs")))
            {
                var cues = new List<object?>();
                foreach (var id in UnityTree.List(row["VoiceIDs"]))
                    if (sounds.TryGetValue(RowId(id), out var sound)) cues.Add(Clone(sound.Get("_cueName")));
                item["voiceCues"] = cues;
            }
            var tid = row.Get("AdvTextID");
            if (Truthy(tid) && text.TryGetValue(RowId(tid), out var line)) item["lines"] = Lines(line);
            output.Add(item);
        }
        return [.. output];
    }
    // The game's/Python's defaults include false and every numeric zero, but not an empty object.
    static bool Default(object? value) => value switch
    {
        null => true,
        false => true,
        string s => s.Length == 0,
        byte or sbyte or short or ushort or int or uint or long or ulong or float or double or decimal => Convert.ToDouble(value, CultureInfo.InvariantCulture) == 0,
        IList a => a.Count == 0,
        _ => false,
    };
    static bool Truthy(object? value) => !Default(value) && (value is not PyObject o || o.Count > 0);
    static PyObject Lines(PyObject row)
    {
        var output = new PyObject();
        foreach (var language in Languages) output[language] = Clone(row.Get("_" + language, ""));
        return output;
    }
    readonly record struct Id(bool Number, string Text);
    static Id RowId(object? value) => value switch
    {
        string s => new(false, s),
        sbyte or byte or short or ushort or int or uint or long or ulong => new(true, Convert.ToString(value, CultureInfo.InvariantCulture)!),
        _ => throw new InvalidDataException("ADV shard _id must be a string or integer"),
    };
    // Identical ids intentionally use the last row, matching the shard oracle. String and numeric ids stay distinct.
    static Dictionary<Id, PyObject> RowIndex(Shard shard)
    {
        Require(shard.Rows.Length <= MaxRows, "ADV shard rows budget");
        var output = new Dictionary<Id, PyObject>();
        foreach (var row in shard.Rows) if (row.TryGetValue("_id", out var id)) output[RowId(id)] = row;
        return output;
    }
    static PyObject IndexDocument(Shard shard, bool text = false)
    {
        var output = new PyObject(); var kinds = new Dictionary<string, bool>(StringComparer.Ordinal);
        foreach (var (id, row) in RowIndex(shard).OrderBy(p => p.Key.Text, StringComparer.Ordinal))
        {
            Require(!kinds.TryGetValue(id.Text, out var numeric) || numeric == id.Number, "ADV shard ids collide as JSON keys");
            kinds[id.Text] = id.Number;
            output[id.Text] = text ? Lines(row) : Clone(row);
        }
        return output;
    }

    /// <summary>
    /// The resource-loading closure of the raw commands, in ordinal (kind,address) order. Missing keys remain in the
    /// result with Present=false. Missing chat/settings input is an error only when a command actually needs it.
    /// </summary>
    public static Resource[] Closure(IEnumerable<PyObject> collection, Func<string, bool> has, Shard? videos = null,
        Func<long, PyObject>? chat = null, Func<string>? defaultTransition = null)
    {
        var index = RowIndex(videos ?? Shard.Empty);
        var found = new SortedDictionary<string, Resource>(StringComparer.Ordinal);
        var chats = new Dictionary<long, PyObject>(); string? transition = null; var count = 0;
        void Add(string kind, string address)
        {
            RequirePath(address);
            var key = kind + "\0" + address;
            if (!found.ContainsKey(key)) found[key] = new(kind, address, has(address));
        }
        PyObject Chat(long id)
        {
            if (chats.TryGetValue(id, out var row)) return row;
            Require(chat != null, $"Missing MasterAdvChat row {id}");
            return chats[id] = chat!(id) ?? throw new InvalidDataException($"Missing MasterAdvChat row {id}");
        }
        string Transition()
        {
            if (transition != null) return transition;
            Require(defaultTransition != null, "Missing AdvPlayerSettings default transition");
            transition = Name(defaultTransition!()) ?? throw new InvalidDataException("Empty AdvPlayerSettings default transition");
            return transition;
        }
        foreach (var row in collection)
        {
            Require(++count <= MaxRows, "ADV Collection budget");
            if (Truthy(row.Get("IgnoreData"))) continue;
            var name = CommandName(UnityTree.Long(row["Command"]));
            var target = Name(row.Get("TargetAssetName"));
            if (ResourcePrefixes.TryGetValue(name, out var resource))
            {
                if (name == "Timeline") target ??= Name(row.Get("TargetName"));
                if (name == "Effect" && Name(row.Get("TargetName")) == null) target = null;
                if (target != null) Add(resource.Kind, resource.Prefix + RequirePath(target));
            }
            if (name is "FadeOut" or "FadeIn") Add("transition", "Adv/Transition/" + RequirePath(target ?? Transition()));
            else if (name == "TalkWindow")
            {
                var address = "UI/Prefab/Parts/Adv/Talk/" + RequirePath(target ?? "UIDefaultTalkWindow");
                Add("talkwindow", has(address) ? address : "Emb" + address);
            }
            else if (name is "Movie" or "Clip" && Positive(row.Get("VideoID")) is { } video &&
                index.TryGetValue(RowId(video), out var vr) && Name(vr.Get("_assetName")) is { } asset)
                Add("video", "Cri/Video/" + RequirePath(asset));
            if (Positive(row.Get("TargetChatID")) is { } chatId)
            {
                if (name == "ChatWindow" && Name(Chat(chatId).Get("_chatWindowAssetName")) is { } window)
                    Add("chatwindow", "Adv/Chat/Prefabs/" + RequirePath(window));
                else if (name is "ChatTalk" or "ChatStamp" && Name(Chat(chatId).Get("_chatIconAssetName")) is { } icon)
                    Add("chaticon", "Adv/Chat/Icon/" + RequirePath(icon));
            }
        }
        return [.. found.Values];
    }
    static string? Name(object? value) => value is string s && !string.IsNullOrWhiteSpace(s) ? s : null;
    static long? Positive(object? value)
    {
        if (value == null) return null;
        var number = UnityTree.Long(value);
        return number > 0 ? number : null;
    }

    public static Episode Parse(long advId, string asset, object? collection, Shards shards, Func<string, bool> has,
        PyObject? master = null, PyObject? title = null, Func<long, PyObject>? chat = null, Func<string>? defaultTransition = null)
    {
        Require(advId > 0, "Invalid ADV id"); RequirePath(asset);
        var rows = CommandCollection(collection);
        if (master != null)
        {
            Require(!master.ContainsKey("_id") || UnityTree.Long(master["_id"]) == advId, "ADV master id mismatch");
            Require(!master.ContainsKey("_advEpisodeAsset") || UnityTree.Str(master["_advEpisodeAsset"]) == asset, "ADV master asset mismatch");
        }
        return new(advId, asset, EnrichCommands(rows, shards), IndexDocument(shards.Text, true), IndexDocument(shards.Sound),
            IndexDocument(shards.CueSheets), IndexDocument(shards.Video), Closure(rows, has, shards.Video, chat, defaultTransition),
            (PyObject)Clone(master ?? new PyObject { ["_id"] = advId, ["_advEpisodeAsset"] = asset })!, (PyObject?)Clone(title));
    }

    /// <summary>
    /// A logical resource/file path, never a URL or filesystem absolute path. Percent escapes are refused instead of
    /// normalized: browser URL decoding and Windows path normalization must not give a logical name another meaning.
    /// </summary>
    public static string RequirePath(string path)
    {
        Require(!string.IsNullOrEmpty(path) && path.Length <= 4096 && !path.Contains('\\') &&
            !path.Any(c => char.IsControl(c) || c is ':' or '%' or '?' or '#' or '"' or '<' or '>' or '|' or '*' or '\u007f'), "Unsafe ADV path");
        foreach (var part in path.Split('/'))
        {
            Require(part.Length is > 0 and <= 255 && part is not ("." or "..") && part == part.Trim() && !part.EndsWith('.'), "Unsafe ADV path");
            var stem = part.Split('.')[0];
            Require(!new[] { "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
                "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9" }.Contains(stem, StringComparer.OrdinalIgnoreCase), "Unsafe ADV path");
        }
        return path;
    }

    /// <summary>Canonical, UTF-8 JSON: ordinal object keys, serialized array order, no timestamps or machine paths.</summary>
    public static byte[] CanonicalJson(object? document) => PyJson.Minified(Clone(document, sorted: true));
    static object? Clone(object? value, bool sorted = false) => value switch
    {
        PyObject o => ObjectCopy(o, sorted),
        byte[] bytes => bytes.Select(b => (object?)(long)b).ToArray(),
        IList list => list.Cast<object?>().Select(v => Clone(v, sorted)).ToArray(),
        JsonNode node => Clone(PyJson.Parse(System.Text.Encoding.UTF8.GetBytes(node.ToJsonString())), sorted),
        _ => value,
    };
    static PyObject ObjectCopy(PyObject source, bool sorted)
    {
        var output = new PyObject();
        foreach (var (key, value) in sorted ? source.OrderBy(p => p.Key, StringComparer.Ordinal) : source.AsEnumerable()) output[key] = Clone(value, sorted);
        return output;
    }

    /// <summary>
    /// Executes the Worker-facing pure episode seam from already downloaded bundle closure inputs. The caller pins
    /// master rows, key-presence facts and sibling TextAsset internal ids in <see cref="WorkerContext"/>; this method
    /// reads the Unity Collection and explicitly named shard TextAssets, never queries a catalog or network.
    /// </summary>
    internal static Artifact[] BuildWorker(WorkerJob job)
    {
        var context = job.Adv ?? throw new InvalidDataException("ADV worker needs an AdvStory context");
        var shardNames = new HashSet<string>(["text", "sound", "cuesheets", "video"], StringComparer.Ordinal);
        var internals = context.ShardInternals ?? new Dictionary<string, string>(StringComparer.Ordinal);
        Require(internals.Keys.All(shardNames.Contains), "Unknown ADV shard role");
        var manager = Worker.Manager(job.Config);
        try
        {
            var files = Worker.LoadBundles(manager, job);
            AssetExternal FindContainer(string internalId, int classId)
            {
                var matches = new Dictionary<(string File, long Id), AssetExternal>();
                foreach (var file in files)
                {
                    manager.LoadClassDatabaseFromPackage(file.file.Metadata.UnityVersion);
                    foreach (var info in file.file.GetAssetsOfType(AssetClassID.AssetBundle))
                    {
                        var field = manager.GetBaseField(file, info);
                        foreach (var item in field["m_Container"]["Array"].Children)
                        {
                            if (!item["first"].AsString.Equals(internalId, StringComparison.Ordinal)) continue;
                            var asset = Worker.Resolve(manager, file, item["second"]["asset"]);
                            matches[(asset.file.path, asset.info.PathId)] = asset;
                        }
                    }
                }
                Require(matches.Count == 1, $"ADV container {internalId}: {matches.Count} matches");
                var target = matches.Values.Single();
                Require(target.info.TypeId == classId, $"ADV container {internalId}: unexpected Unity class {target.info.TypeId}");
                return target;
            }
            var episodeObject = FindContainer(job.Target.Internal, (int)AssetClassID.MonoBehaviour);
            manager.LoadClassDatabaseFromPackage(episodeObject.file.file.Metadata.UnityVersion);
            var tree = UnityTree.Read(manager.GetBaseField(episodeObject.file, episodeObject.info));
            var collection = CommandCollection(tree);
            var shardLimit = Math.Min(job.Config.ExpandedBytes, DefaultLimit);
            byte[]? ReadShard(string role)
            {
                if (!internals.TryGetValue(role, out var internalId)) return null;
                Require(!string.IsNullOrWhiteSpace(internalId), $"Empty ADV {role} internal id");
                return Worker.TextAssetBytes(FindContainer(internalId, (int)AssetClassID.TextAsset), shardLimit).Bytes;
            }
            var shards = ParseShards(new(ReadShard("text"), ReadShard("sound"), ReadShard("cuesheets"), ReadShard("video")), shardLimit);
            var has = new HashSet<string>(context.PresentKeys ?? [], StringComparer.Ordinal);
            var chats = new Dictionary<long, PyObject>();
            foreach (var row in context.Chats ?? [])
                Require(chats.TryAdd(ChartSite.Integer(row["_id"]), ToTree(row)), "Duplicate MasterAdvChat id");
            var master = context.Master == null ? null : ToTree(context.Master);
            var title = context.Title == null ? null : ToTree(context.Title);
            var episode = Parse(context.AdvId, context.Asset, collection, shards, has.Contains, master, title,
                id => chats.TryGetValue(id, out var row) ? row : throw new InvalidDataException($"MasterAdvChat has no row {id}"),
                context.DefaultTransition == null ? null : () => context.DefaultTransition);
            var output = new Worker.Output(job);
            output.Bytes(CanonicalJson(episode.Document()), "json", context.Asset, "application/json");
            return output.Files.ToArray();
        }
        finally { manager.UnloadAll(true); }
    }
    static PyObject ToTree(JsonObject value) => UnityTree.Obj(PyJson.Parse(System.Text.Encoding.UTF8.GetBytes(value.ToJsonString())));
}
