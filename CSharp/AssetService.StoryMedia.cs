using System.Collections;
using System.Text.Json;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;

namespace MoenotesAssets;

public sealed partial class AssetService
{
    private static readonly (string Kind, string Field, string File, string Prefix, string Root)[] StoryMediaTypes =
    [
        ("frame", "frames", "frames.json", "Adv/Frame/", "AdvFrame"),
        ("effect", "effects", "effects.json", "Adv/Effect/", "AdvParticleEffect"),
        ("posteffect", "postEffects", "posteffects.json", "Adv/PostEffect/", "VolumeProfile"),
        ("still", "stills", "stills.json", "Adv/Still/", "AdvStill"),
        ("talkwindow", "talkWindows", "talkwindows.json", "UI/Prefab/Parts/Adv/Talk/", "UIAdvTalkWindow"),
    ];

    private static bool IsChatCommand(string? name) => name is "ChatWindow" or "ChatTalk" or "ChatStamp" or "ChatRead" or "ChatTyping";

    private static string StoryAssetName(string key, string prefix)
    {
        Require(key.StartsWith(prefix, StringComparison.Ordinal), $"Expected {prefix} resource, got {key}");
        return AdvStory.RequirePath(key[prefix.Length..]);
    }

    private static IEnumerable<PyObject> PlayerSettingCommands(PyObject settings)
    {
        foreach (var key in new[] { "_initializeEpisodes", "_finalizeEpisodes" })
        {
            if (settings.Get(key) is not IList rows) throw new InvalidDataException($"Player settings lack {key}");
            foreach (var row in rows.Cast<object?>().Select(UnityTree.Obj))
            {
                Require(row.Get("Command") is long or int, $"Invalid {key} command");
                yield return row;
            }
        }
    }

    private static IEnumerable<PyObject> StoryComponents(PyObject node) =>
        (node.Get("components") as IList ?? throw new InvalidDataException($"{node.Get("path")} has no components"))
        .Cast<object?>().Select(UnityTree.Obj);

    private static string StoryClass(PyObject component) => UnityTree.Str(component.Get("class") ?? component.Get("type"));

    private static HashSet<string> CheckMediaPrefab(PyObject prefab, string name, string rootClass)
    {
        if (prefab.Get("nodes") is not IList { Count: > 0 } nodes) throw new InvalidDataException($"{name}: no {rootClass} nodes");
        var byPath = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var texts = new HashSet<string>(StringComparer.Ordinal);
        foreach (var node in nodes.Cast<object?>().Select(UnityTree.Obj))
        {
            var path = AdvStory.RequirePath(UnityTree.Str(node.Get("path")));
            var cut = path.LastIndexOf('/');
            // Unity allows duplicate sibling GameObject names (e.g. decorative icons under one parent);
            // the root must remain unique and TMP text paths still fail closed on ambiguity below.
            Require((cut < 0 ? byPath.Count == 0 : byPath.ContainsKey(path[..cut])) &&
                path[(cut + 1)..] == node.Get("name") as string,
                $"{name}: duplicate root or out-of-order prefab node {path}");
            byPath.TryAdd(path, node);
            var isUiPrefab = rootClass is "AdvFrame" or "AdvStill" or "AdvChatWindow" or "UIAdvTalkWindow";
            var hasRect = node.Get("rect") is PyObject;
            if (isUiPrefab)
            {
                if (cut < 0) Require(hasRect, $"{name}: no RectTransform on {path}");
                else Require(node.Get("rect") is null or PyObject, $"{name}: invalid RectTransform on {path}");
            }
            foreach (var component in StoryComponents(node))
            {
                var type = StoryClass(component);
                if (isUiPrefab && (StoryRuntime.IsTmpText(type) || type is "Image" or "RawImage"))
                    Require(hasRect, $"{name}: no RectTransform on UI node {path}");
                if (StoryRuntime.IsTmpText(type)) Require(texts.Add(path), $"{name}: ambiguous TMP component on {path}");
                if (type == "Animator") Require(component.Get("m_Controller") is PyObject { Count: > 0 }, $"{name}: missing animation controller on {path}");
            }
        }
        var root = UnityTree.Obj(nodes[0]);
        var roots = StoryComponents(root).Where(c => StoryClass(c) == rootClass).ToArray();
        Require(roots.Length == 1, $"{name}: expected a unique {rootClass} on root");
        if (rootClass is "AdvFrame" or "AdvStill")
        {
            var group = UnityTree.Obj(roots[0].Get("_canvasGroup"));
            var target = UnityTree.Str(group.Get("gameObject"));
            Require(byPath.TryGetValue(target, out var node) && StoryComponents(node).Any(c =>
                StoryClass(c) == "CanvasGroup" && UnityTree.Truthy(c.Get("m_Enabled"))), $"{name}: unresolved CanvasGroup {target}");
        }
        if (rootClass == "AdvFrame") Require(!UnityTree.Truthy(roots[0].Get("_screenPadding")), $"{name}: unsupported frame screen padding");
        return texts;
    }

    private static void CheckMediaTexts(PlayerStoryRuntime runtime, string field, Dictionary<string, HashSet<string>> expected)
    {
        foreach (var locale in ProductionStoryLanguages)
        {
            if (!runtime.Fonts.TryGetValue(locale, out var fonts)) throw new InvalidDataException($"Missing fonts for {locale}");
            var groups = UnityTree.Obj(fonts.Get(field, new PyObject()));
            Require(expected.Keys.ToHashSet(StringComparer.Ordinal).SetEquals(groups.Keys), $"{locale}: {field} groups differ from media");
            foreach (var (name, paths) in expected)
                Require(paths.SetEquals(UnityTree.Obj(groups.Get(name)).Keys), $"{locale}: {field}.{name} has missing or extra TMP paths");
        }
    }

    // Logical media are independent of the diagnostic resources/<kind> descriptors. Only the primary catalog's
    // exported records can supply them; a secondary locale must never complete a missing primary dependency.
    internal static PyObject PutStoryMedia(PlayerStoryDocument document, PlayerStoryRuntime runtime,
        AdvStory.SiteWriter writer, PyObject common)
    {
        var episode = document.Episode;
        var active = episode.Commands.Where(c => !UnityTree.Truthy(c.Get("IgnoreData"))).ToArray();
        var assets = new Dictionary<string, PlayerStoryRuntimePrefab>(StringComparer.Ordinal);
        foreach (var prefab in runtime.Prefabs)
            Require(assets.TryAdd(prefab.Key, prefab), $"Duplicate runtime resource {prefab.Key}");
        var exports = document.ResourceExports ?? [];
        var records = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var export in exports)
        {
            var (kind, address, present) = export.Resource;
            if (kind is "audio" or "video") continue;
            Require(present && (kind is "stage" or "transition" or "chatwindow" or "chaticon" or "chatstamp" ||
                StoryMediaTypes.Any(m => m.Kind == kind)), $"Unsupported StorySession resource {kind}/{address}");
            if (!assets.TryGetValue(address, out var asset)) throw new InvalidDataException($"Missing runtime asset {address}");
            Require(asset.Artifacts.Length == export.Artifacts.Length && asset.Artifacts.Select(a => (a.Artifact.Name, a.Artifact.Sha256))
                .ToHashSet().SetEquals(export.Artifacts.Select(a => (a.Artifact.Name, a.Artifact.Sha256))), $"Mismatched runtime asset {address}");
            Require(records.TryAdd(address, asset.Document), $"Duplicate story resource address {address}");
        }
        var paths = new PyObject();
        void Add(string field, string file, PyObject data)
        {
            Require(!common.ContainsKey(file) && !paths.ContainsKey(field), $"Duplicate story media file {file}");
            common[file] = writer.PutJson(file, data);
            paths[field] = file;
        }
        var frames = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        foreach (var (kind, field, file, prefix, root) in StoryMediaTypes)
        {
            var table = new PyObject();
            foreach (var resource in episode.Resources.Where(r => r.Kind == kind).OrderBy(r => r.Address, StringComparer.Ordinal))
            {
                var name = kind == "talkwindow" ? TalkWindowName(resource.Address) : StoryAssetName(resource.Address, prefix);
                if (!records.TryGetValue(resource.Address, out var data)) throw new InvalidDataException($"No {field} export for {name}");
                Require(!table.ContainsKey(name), $"Duplicate {field} entry {name}");
                if (kind == "posteffect")
                {
                    Require(data.Get("asset") as string == root && data.Get("name") is string { Length: > 0 } &&
                        data.Get("components") is IList components && components.Cast<object?>().All(c =>
                            c is PyObject item && item.Get("asset") is string { Length: > 0 } && item.ContainsKey("active")),
                        $"Invalid {root} {name}");
                }
                else
                {
                    var textPaths = CheckMediaPrefab(data, name, root);
                    if (kind == "frame" && textPaths.Count > 0) frames.Add(name, textPaths);
                }
                table[name] = data;
            }
            var rows = active.Where(c => string.Equals(c.Get("cmd") as string, kind, StringComparison.OrdinalIgnoreCase)).ToArray();
            var wanted = new HashSet<string>(StringComparer.Ordinal);
            var instances = new PyObject();
            foreach (var row in rows)
            {
                var target = row.Get("TargetAssetName") as string;
                if (string.IsNullOrWhiteSpace(target))
                {
                    if (kind == "talkwindow") wanted.Add(RuntimeDefaultTalkWindowName);
                    continue;
                }
                if (kind == "effect")
                {
                    var instance = row.Get("TargetName") as string;
                    if (string.IsNullOrWhiteSpace(instance)) continue;
                    if (!instances.ContainsKey(instance)) instances[instance] = target;
                }
                wanted.Add(target);
            }
            Require(wanted.SetEquals(table.Keys), $"Story {episode.AdvId} {file} differs from active commands");
            if (table.Count == 0 && !(kind == "effect" && rows.Length > 0)) continue;
            var doc = new PyObject { [field] = table };
            if (kind == "effect") doc["instances"] = instances;
            Add(field, file, doc);
        }
        CheckMediaTexts(runtime, "frameTexts", frames);
        var chats = active.Where(c => IsChatCommand(c.Get("cmd") as string)).ToArray();
        var windows = new Dictionary<string, HashSet<string>>(StringComparer.Ordinal);
        if (chats.Length > 0)
        {
            var chat = StoryChatDocument(document, runtime, records, chats, windows);
            Add("chat", "chat.json", chat);
        }
        else Require(!episode.Resources.Any(r => r.Kind.StartsWith("chat", StringComparison.Ordinal)), "Orphan story chat resource");
        CheckMediaTexts(runtime, "chatTexts", windows);
        var videos = PutStoryVideos(episode, exports, writer);
        foreach (var (file, descriptor) in videos)
        {
            Require(!common.ContainsKey(file), $"Duplicate video file {file}");
            common[file] = descriptor;
        }
        if (videos.ContainsKey("videos/videos.json")) paths["videos"] = "videos/videos.json";
        return paths;
    }

    private static PyObject StoryChatDocument(PlayerStoryDocument document, PlayerStoryRuntime runtime,
        Dictionary<string, PyObject> assets, PyObject[] commands, Dictionary<string, HashSet<string>> textPaths)
    {
        Require(runtime.Ui.Get("chatWidget") is PyObject, "Chat commands require a projected chat widget");
        var shards = runtime.ChatShards ?? throw new InvalidDataException("Chat commands have no catalog chat shards");
        var chats = new PyObject();
        var windows = new PyObject();
        var icons = new PyObject();
        var stamps = new PyObject();
        var used = new HashSet<string>(StringComparer.Ordinal);
        var master = document.Plan.Source.Master["MasterAdvChat"].OfType<JsonObject>().ToLookup(row => ChartSite.Integer(row["_id"]));
        void Include(PyObject table, string prefix, string name)
        {
            if (table.ContainsKey(name)) return;
            var key = prefix + AdvStory.RequirePath(name);
            if (!assets.TryGetValue(key, out var data)) throw new InvalidDataException($"Missing chat asset {key}");
            if (table == windows) textPaths.Add(name, CheckMediaPrefab(data, name, "AdvChatWindow"));
            else
            {
                Require(data.Get("sprite") is string { Length: > 0 } && data.Get("texture") is PyObject texture &&
                    texture.Get("texture") is string png && IsRuntimePngArtifact(png) && data.Get("rect") is PyObject &&
                    data.Get("textureRect") is PyObject && data.Get("textureRectOffset") is PyObject && data.Get("border") is PyObject &&
                    data.Get("pivot") is PyObject && data.ContainsKey("pixelsToUnits") &&
                    (UnityTree.Long(data.Get("settingsRaw")) & 60) == 0, $"Invalid or unsupported chat sprite {key}");
            }
            used.Add(key);
            table[name] = data;
        }
        foreach (var c in commands)
        {
            var id = UnityTree.Long(c.Get("TargetChatID", 0L));
            var cmd = c.Get("cmd") as string;
            if (id > 0)
            {
                var matches = master[id].ToArray();
                Require(matches.Length == 1, $"Missing or duplicate MasterAdvChat {id}");
                var row = matches[0];
                chats[StoryId(id)] = PyJson.Parse(JsonSerializer.SerializeToUtf8Bytes(row));
                if (cmd == "ChatWindow" && row["_chatWindowAssetName"]?.GetValue<string>() is { Length: > 0 } name)
                    Include(windows, "Adv/Chat/Prefabs/", name);
                if (cmd is "ChatTalk" or "ChatStamp" && row["_chatIconAssetName"]?.GetValue<string>() is { Length: > 0 } icon)
                    Include(icons, "Adv/Chat/Icon/", icon);
            }
            if (cmd == "ChatStamp" && c.Get("TargetAssetName") is string { Length: > 0 } stamp)
                Include(stamps, "Adv/Chat/Stamp/", stamp);
        }
        Require(used.SetEquals(document.Episode.Resources.Where(r => r.Kind.StartsWith("chat", StringComparison.Ordinal)).Select(r => r.Address)),
            "Story chat resources are missing or orphaned");
        var chat = new PyObject { ["chats"] = chats, ["windows"] = windows, ["icons"] = icons, ["stamps"] = stamps };
        foreach (var field in new[] { "text", "sounds", "cueSheets" })
        {
            Require(shards.Get(field) is IList rows && rows.Cast<object?>().All(row => row is PyObject), $"Missing or invalid chat shard {field}");
            chat[field] = shards[field];
        }
        return chat;
    }
}
