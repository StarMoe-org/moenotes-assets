using System.Collections;
using System.Collections.Concurrent;
using System.Security.Cryptography;
using System.Text.Json;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;

namespace MoenotesAssets;

public sealed partial class AssetService
{
    internal sealed record PlayerStoryRuntimePrefab(string Key, PyObject Document, PlayerStoryArtifact[] Artifacts);
    internal sealed record PlayerStoryRuntime(PyObject Scene, PyObject Ui,
        Dictionary<string, PyObject> Fonts, Dictionary<string, PyObject> Languages,
        PlayerStoryRuntimePrefab[] Prefabs)
    {
        internal PyObject? ChatShards { get; init; }
        internal Dictionary<string, PyObject> UiByLocale { get; init; } = new(StringComparer.Ordinal);
    }

    private const string RuntimeCameraManagerKey = "EmbCommon/Prefab/CameraManager";
    private const string RuntimeCharacterFieldKey = "EmbCommon/Adv/Prefab/AdvCharacterField";
    private const string RuntimeBackgroundFieldKey = "EmbCommon/Adv/Prefab/AdvBackgroundField";
    private const string RuntimeGlobalVolumeKey = "EmbCommon/Adv/Prefab/AdvGlobalVolume";
    private const string RuntimeSceneKey = "EmbScene/Adv";
    private const string RuntimeWidgetKey = "EmbUI/Prefab/UIAdvWidget";
    private const string RuntimeUiManagerKey = "EmbCommon/Prefab/UIManager";
    private const string RuntimeChatWidgetKey = "EmbUI/Prefab/UIAdvChatWidget";
    private const string RuntimeDefaultTalkWindowName = "UIDefaultTalkWindow";
    private const string RuntimePlayerSettingsKey = "EmbCommon/Adv/Settings/AdvPlayerSettings";
    private const string RuntimeMasterIdSettingsKey = "EmbCommon/Adv/Settings/AdvMasterIdSettings";

    private sealed record StorySettings(PlayerApk Apk, PlayerStoryRuntimePrefab Player, PlayerStoryRuntimePrefab MasterIds,
        string DefaultTransition)
    {
        // Shared only inside this build and this pinned catalog, never across regions or snapshots.
        internal readonly ConcurrentDictionary<string, Lazy<Task<PlayerStoryRuntimePrefab>>> Shared = new(StringComparer.Ordinal);
    }

    private async Task<StorySettings> LoadStorySettings(ChartSource source, PlayerApk apk, CancellationToken token)
    {
        async Task<PlayerStoryRuntimePrefab> ReadSetting(string key)
        {
            if (apk.Data.StoryRuntime.TryGetValue(key, out var embedded))
                return ParseApkStoryRuntimePrefab(key, embedded);
            var target = source.Catalog.Target(key);
            if (target.ResourceType != "UnityEngine.TextAsset")
                return await ExportRuntimeDocument(source, key, apk, token);
            var locations = new Dictionary<uint, Location>();
            AddStoryBundles(source.Catalog, key, locations);
            var bytes = await RunPlayerJsonWorker(source, target, [.. locations.Values.OrderBy(l => l.Id)], null, null, token);
            var doc = UnityTree.Obj(PyJson.Parse(bytes));
            Require(doc.Count > 0, $"Empty story settings: {key}");
            return new(key, doc, []);
        }
        var player = await ReadSetting(RuntimePlayerSettingsKey);
        var masterIds = await ReadSetting(RuntimeMasterIdSettingsKey);
        var transition = AdvStory.RequirePath(UnityTree.Str(player.Document.Get("_defaultTransitionAssetAddress")));
        return new(apk, player, masterIds, transition);
    }

    private static PlayerStoryDocument PrimaryStory(IReadOnlyList<PlayerStoryDocument> available)
    {
        var preferred = available[0].Plan.Source.Region == "jp" ? "ja" : "zh-Hant";
        return available.FirstOrDefault(d => d.Plan.Source.Snapshot.Locale == preferred) ?? available[0];
    }

    private async Task<PlayerStoryDocument[]> BuildProductionStoryRuntimes(IReadOnlyList<PlayerStoryDocument> documents,
        IReadOnlyDictionary<string, StorySettings> settings, CancellationToken token, StoryResourceCache? resourceCache = null)
    {
        var result = documents.ToArray();
        resourceCache ??= new StoryResourceCache();
        // Match the two independently published roots; the international root has one shared runtime per id.
        var groups = Enumerable.Range(0, result.Length).GroupBy(i => (result[i].Plan.Source.Region == "jp", result[i].Plan.AdvId)).ToArray();
        await Parallel.ForEachAsync(groups, new ParallelOptions { MaxDegreeOfParallelism = Config.Workers, CancellationToken = token },
            async (group, ct) =>
            {
                var available = group.Select(i => result[i]).OrderBy(d => d.Plan.Source.Snapshot.Locale, StringComparer.Ordinal).ToArray();
                var primary = PrimaryStory(available);
                try
                {
                    var runtime = await BuildProductionStoryRuntime(primary, available, settings[primary.Plan.Source.Snapshot.Id], resourceCache, token, ct);
                    result[group.Single(i => ReferenceEquals(result[i], primary))] = primary with { Runtime = runtime };
                }
                catch (Exception error) when (!ct.IsCancellationRequested)
                {
                    throw PlayerFailure(primary.Plan.Source, $"story-runtime/{primary.Plan.AdvId}", error);
                }
            });
        return result;
    }

    private async Task<PlayerStoryRuntime> BuildProductionStoryRuntime(PlayerStoryDocument document,
        PlayerStoryDocument[] available, StorySettings settings, StoryResourceCache resourceCache,
        CancellationToken buildToken, CancellationToken token)
    {
        var source = document.Plan.Source;
        var apk = settings.Apk;
        var byKey = new Dictionary<string, PlayerStoryRuntimePrefab>(StringComparer.Ordinal);

        async Task<PlayerStoryRuntimePrefab> Prefab(string key)
        {
            if (byKey.TryGetValue(key, out var cached)) return cached;
            if (!apk.Data.StoryRuntime.ContainsKey(key))
                Require(source.Catalog.Keys.ContainsKey(key),
                    $"Missing Story runtime Catalog key {source.Region}/{source.Snapshot.Locale}/{key}");
            var result = await settings.Shared.GetOrAdd(key, id => new Lazy<Task<PlayerStoryRuntimePrefab>>(() =>
            {
                if (apk.Data.StoryRuntime.TryGetValue(id, out var embedded))
                    return Task.FromResult(ParseApkStoryRuntimePrefab(id, embedded));
                return ExportRuntimeDocument(source, id, apk, buildToken, resourceCache, buildToken);
            })).Value.WaitAsync(token);
            byKey.Add(key, result);
            return result;
        }

        var episode = document.Episode;
        var active = episode.Commands.Where(c => !UnityTree.Truthy(c.Get("IgnoreData"))).ToArray();
        var needsChatWidget = active.Any(c => IsChatCommand(c.Get("cmd") as string));
        foreach (var export in document.ResourceExports ?? [])
        {
            if (export.Resource.Kind is "audio" or "video") continue;
            var key = export.Resource.Address;
            Require(byKey.TryAdd(key, ParseProductionStoryRuntimePrefab(key, export.Artifacts)), $"Ambiguous story asset {key}");
        }
        var cameraManager = await Prefab(RuntimeCameraManagerKey);
        var characterField = await Prefab(RuntimeCharacterFieldKey);
        var backgroundField = await Prefab(RuntimeBackgroundFieldKey);
        var globalVolume = await Prefab(RuntimeGlobalVolumeKey);
        var advScene = await Prefab(RuntimeSceneKey);
        var widget = await Prefab(RuntimeWidgetKey);
        var uiManager = await Prefab(RuntimeUiManagerKey);
        var chatWidget = needsChatWidget ? await Prefab(RuntimeChatWidgetKey) : null;
        var chatShards = needsChatWidget ? await LoadChatShards(source, token) : null;

        var playerSettings = settings.Player.Document;
        var masterIdSettings = settings.MasterIds.Document;
        byKey.Add(settings.Player.Key, settings.Player);
        byKey.Add(settings.MasterIds.Key, settings.MasterIds);
        var transitions = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var addresses = new SortedSet<string>(StringComparer.Ordinal) { settings.DefaultTransition };
        foreach (var row in PlayerSettingCommands(playerSettings).Concat(active))
            if ((row.Get("cmd") as string is "FadeIn" or "FadeOut" || row.Get("Command") is 5L or 6L) &&
                row.Get("TargetAssetName") is string { Length: > 0 } address)
                addresses.Add(AdvStory.RequirePath(address));
        foreach (var address in addresses)
            transitions.Add(address, (await Prefab("Adv/Transition/" + address)).Document);
        var shaderInputs = StoryRuntime.SceneShaderInputs(advScene.Document, widget.Document, cameraManager.Document);
        var stages = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var resource in document.Episode.Resources.Where(resource => resource.Kind == "stage"))
        {
            Require(resource.Present, $"Story runtime stage closure is missing {resource.Address}");
            var stage = await Prefab(resource.Address);
            stages.Add(StoryAssetName(resource.Address, "Adv/Stage/"), stage.Document);
        }

        var sceneResources = new PyObject();
        foreach (var resource in document.Episode.Resources)
            sceneResources[resource.Kind + ":" + resource.Address] = resource.Document();
        var scene = StoryRuntime.BuildScene(cameraManager.Document, characterField.Document, backgroundField.Document,
            globalVolume.Document, playerSettings, masterIdSettings, stages, shaderInputs.ShaderIndex,
            shaderInputs.CameraRenderers, sceneResources, advScene.Document);

        var talkKeys = new Dictionary<string, string>(StringComparer.Ordinal)
        {
            [RuntimeDefaultTalkWindowName] = ResolveTalkWindowKey(source, apk.Data, RuntimeDefaultTalkWindowName)
        };
        foreach (var resource in document.Episode.Resources.Where(resource => resource.Kind == "talkwindow"))
        {
            Require(resource.Present, $"Story runtime talk-window closure is missing {resource.Address}");
            var key = ResolveTalkWindowKey(source, apk.Data, resource.Address);
            var name = TalkWindowName(key);
            if (talkKeys.TryGetValue(name, out var previous))
                Require(StringComparer.Ordinal.Equals(previous, key), $"Story runtime talk-window key conflict {name}");
            else talkKeys.Add(name, key);
        }

        var defaultTalkWindow = await Prefab(talkKeys[RuntimeDefaultTalkWindowName]);
        var talkWindows = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var (name, key) in talkKeys.OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            if (name == RuntimeDefaultTalkWindowName) continue;
            talkWindows.Add(name, (await Prefab(key)).Document);
        }
        var chatWindowPrefabs = episode.Resources.Where(r => r.Kind == "chatwindow").Select(r => byKey[r.Address]).ToArray();
        var framePrefabs = episode.Resources.Where(r => r.Kind == "frame").ToDictionary(
            r => StoryAssetName(r.Address, "Adv/Frame/"), r => byKey[r.Address].Document, StringComparer.Ordinal);
        var chatWindowsForUi = chatWindowPrefabs.ToDictionary(
            p => StoryAssetName(p.Key, "Adv/Chat/Prefabs/"), p => p.Document, StringComparer.Ordinal);
        var ui = StoryRuntime.BuildUi(widget.Document, defaultTalkWindow.Document, talkWindows, uiManager.Document,
            shaderInputs.UiShaderIndex, [.. talkWindows.Keys.Order(StringComparer.Ordinal)],
            apk.Data.RuntimeSettings.Get("dotweenSettings") as PyObject,
            apk.Data.Shaders.ContainsKey("UI/Default"), chatWidget?.Document,
            auxiliaryPrefabs: chatWindowsForUi, framePrefabs: framePrefabs, transitionAssets: transitions);

        var uiByLocale = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var fonts = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var languages = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var locale in ProductionStoryLanguages)
        {
            var local = available.FirstOrDefault(d => d.Plan.Source.Snapshot.Locale == locale) ?? document;
            var localeUi = new PyObject();
            foreach (var (key, value) in ui) localeUi[key] = value;
            localeUi["chatStatusTexts"] = RuntimeChatStatusTexts(chatWindowPrefabs, local.Plan.Source.Master, locale);
            uiByLocale[locale] = localeUi;
            var resolveText = StoryTextResolver(local.Episode, local.Plan.Source.Master, locale);
            var texts = RuntimeTextBindings(local.Episode, locale, localeUi, resolveText);
            fonts[locale] = StoryRuntime.BuildOpenFonts(locale, localeUi, texts, framePrefabs: framePrefabs, resolveText: resolveText);
            languages[locale] = StoryRuntime.BuildLanguage(locale, LanguageField(locale));
        }
        ui = uiByLocale[document.Plan.Source.Snapshot.Locale];

        var runtimePrefabs = byKey.Values.OrderBy(item => item.Key, StringComparer.Ordinal).ToList();
        if (apk.Data.Shaders.TryGetValue("UI/Default", out var builtinUiDefault))
        {
            var shaderOutput = AdvScene.BuildShaderOutput([builtinUiDefault]);
            var shaderArtifacts = shaderOutput.Files.Select(pair =>
            {
                var digest = Convert.ToHexStringLower(SHA256.HashData(pair.Value.Bytes));
                return new PlayerStoryArtifact(new Artifact(pair.Key, builtinUiDefault.Name, pair.Value.MediaType,
                    pair.Value.Bytes.LongLength, digest, null), pair.Value.Bytes);
            }).ToArray();
            var shaderPrefab = new PyObject
            {
                ["shaders"] = new PyObject { ["index"] = "shaders/shaders.json" },
            };
            runtimePrefabs.Add(new($"apk/{apk.Sha256}/ui-default-shader", shaderPrefab, shaderArtifacts));
        }
        return new(scene, ui, fonts, languages, [.. runtimePrefabs]) { UiByLocale = uiByLocale, ChatShards = chatShards };
    }

    private async Task<PlayerStoryRuntimePrefab> ExportRuntimeDocument(ChartSource source, string key, PlayerApk apk, CancellationToken token,
        StoryResourceCache? resourceCache = null, CancellationToken? buildToken = null)
    {
        var export = await ExportPlayerStoryResource(source, new AdvStory.Resource("runtime-prefab", key, true), apk, token, resourceCache, buildToken);
        return ParseProductionStoryRuntimePrefab(key, export.Artifacts);
    }

    internal async Task<PlayerStoryDocument[]> BuildStoryRuntimesFromApk(IReadOnlyList<PlayerStoryDocument> documents, PlayerApk apk, CancellationToken token)
    {
        var settings = new Dictionary<string, StorySettings>(StringComparer.Ordinal);
        foreach (var source in documents.Select(document => document.Plan.Source).DistinctBy(source => source.Snapshot.Id))
            settings.Add(source.Snapshot.Id, await LoadStorySettings(source, apk, token));
        return await BuildProductionStoryRuntimes(documents, settings, token);
    }

    private static PlayerStoryRuntimePrefab ParseApkStoryRuntimePrefab(string key, ApkData.StoryRuntimeEntry entry)
    {
        var artifacts = entry.Artifacts.Select(item => new PlayerStoryArtifact(
            new Artifact(item.Name, $"embedded APK story runtime {key}", item.MediaType, item.Bytes.LongLength, item.Sha256, null),
            item.Bytes)).ToArray();
        return ParseProductionStoryRuntimePrefab(key, artifacts);
    }

    internal static PlayerStoryRuntimePrefab ParseProductionStoryRuntimePrefab(string key, IReadOnlyList<PlayerStoryArtifact> artifacts)
    {
        var asset = AdvScene.ExpectedContainerType(key) != "GameObject";
        var expected = asset ? "asset.json" : "prefab.json";
        var files = new Dictionary<string, PlayerStoryArtifact>(StringComparer.Ordinal);
        foreach (var item in artifacts)
        {
            var file = item.Artifact;
            var name = AdvStory.RequirePath(file.Name);
            Require(files.TryAdd(name, item) && (name == expected || IsRuntimeShaderArtifact(name) || IsRuntimePngArtifact(name)) &&
                IsStoryArtifact("runtime-prefab", name, file.MediaType) && file.Bytes > 0 && file.Bytes == item.Bytes.LongLength &&
                file.Sha256 == Convert.ToHexStringLower(SHA256.HashData(item.Bytes)), $"Invalid story artifact {key}/{name}");
        }
        if (!files.TryGetValue(expected, out var record)) throw new InvalidDataException($"Story asset {key} has no {expected}");
        var document = UnityTree.Obj(PyJson.Parse(record.Bytes));
        Require(document.Count > 0 && (asset || document.Get("key") as string == key && document.Get("nodes") is IList { Count: > 0 }),
            $"Story asset {key} has a mismatched or empty {expected}");
        var references = new HashSet<string>(StringComparer.Ordinal);
        CollectRuntimeAssetReferences(document, references);
        Require(references.SetEquals(files.Keys.Where(IsRuntimePngArtifact)), $"Story asset {key} has incomplete PNG artifact closure");
        if (!asset) StoryAnimationRecords.Project(document, ui: key == RuntimeWidgetKey || key.Contains("/Parts/Adv/Talk/", StringComparison.Ordinal));
        return new(key, document, [.. artifacts]);
    }

    private async Task<PyObject> LoadChatShards(ChartSource source, CancellationToken token)
    {
        var shards = new PyObject();
        foreach (var (name, suffix) in new[] { ("text", "Text"), ("sounds", "Sound"), ("cueSheets", "SoundCueSheet") })
        {
            var key = "Adv/Chat/AdvChat-" + suffix;
            Require(source.Catalog.Keys.ContainsKey(key), $"Missing chat shard {key} in {source.Snapshot.Locale}");
            var target = source.Catalog.Target(key);
            Require(target.ResourceType == "UnityEngine.TextAsset", $"Expected chat TextAsset {key}");
            var inputs = new Dictionary<uint, Location>();
            AddStoryBundles(source.Catalog, key, inputs);
            var bytes = await RunPlayerJsonWorker(source, target, [.. inputs.Values.OrderBy(l => l.Id)], null, null, token);
            var data = UnityTree.Obj(PyJson.Parse(bytes));
            Require(data.Get("_allData") is IList, $"Invalid chat shard {key}");
            shards[name] = AdvStory.ParseShard(bytes).Rows;
        }
        return shards;
    }
    private static string ResolveTalkWindowKey(ChartSource source, ApkData apk, string value)
    {
        var name = value.Contains('/') ? TalkWindowName(value) : value;
        var ui = $"UI/Prefab/Parts/Adv/Talk/{AdvStory.RequirePath(name)}";
        var emb = $"EmbUI/Prefab/Parts/Adv/Talk/{AdvStory.RequirePath(name)}";
        bool Has(string key) => apk.StoryRuntime.ContainsKey(key) || source.Catalog.Keys.ContainsKey(key);
        if (Has(value) && IsTalkWindowPath(value, name)) return value;
        if (Has(ui)) return ui;
        if (Has(emb)) return emb;
        throw new InvalidDataException($"Missing Story runtime talk-window Catalog key {source.Region}/{source.Snapshot.Locale}/{name}");
    }

    private static bool IsTalkWindowPath(string key, string name) =>
        key == $"UI/Prefab/Parts/Adv/Talk/{name}" || key == $"EmbUI/Prefab/Parts/Adv/Talk/{name}";

    private static string TalkWindowName(string key)
    {
        var prefix = key.StartsWith("EmbUI/Prefab/Parts/Adv/Talk/", StringComparison.Ordinal)
            ? "EmbUI/Prefab/Parts/Adv/Talk/" : "UI/Prefab/Parts/Adv/Talk/";
        Require(key.StartsWith(prefix, StringComparison.Ordinal), $"Invalid Story runtime talk-window key {key}");
        var name = key[prefix.Length..];
        AdvStory.RequirePath(name);
        Require(!name.Contains('/'), $"Invalid Story runtime talk-window name {name}");
        return name;
    }

    internal static PyObject RuntimeTextBindings(AdvStory.Episode episode, Dictionary<string, JsonArray> master,
        string locale, PyObject ui) => RuntimeTextBindings(episode, locale, ui, StoryTextResolver(episode, master, locale));

    private static Func<string, string> StoryTextResolver(AdvStory.Episode episode, Dictionary<string, JsonArray> master, string locale)
    {
        var field = LanguageField(locale);
        var rows = new Dictionary<string, JsonObject>(StringComparer.Ordinal);
        foreach (var row in master.GetValueOrDefault("MasterText")?.OfType<JsonObject>() ?? [])
        {
            if (row["_id"] is not JsonValue key) continue;
            var id = key.TryGetValue<string>(out var s) ? s : key.ToJsonString();
            Require(rows.TryAdd(id, row), $"Ambiguous MasterText id {id}");
        }
        return id =>
        {
            if (episode.Text.Get(id) is PyObject text && text.Get(field) is string translated) return translated;
            if (rows.TryGetValue(id, out var row) && row["_" + field] is JsonValue value && value.TryGetValue<string>(out var localized))
                return localized;
            throw new InvalidDataException($"Story {episode.AdvId} has no {locale} episode or MasterText localization row {id}");
        };
    }

    private static PyObject RuntimeTextBindings(AdvStory.Episode episode, string locale, PyObject ui, Func<string, string> resolveText)
    {
        var nodes = ui.Get("nodes") as IList ?? throw new InvalidDataException("Story runtime UI nodes are missing");
        var texts = new PyObject();
        foreach (var value in nodes.Cast<object?>())
        {
            var node = value as PyObject ?? throw new InvalidDataException("Story runtime UI contains a non-object node");
            if (node.Get("textMeshPro") is not PyObject fields) continue;
            var path = node.Get("path") as string ?? throw new InvalidDataException("Story runtime TMP node has no path");
            var id = StoryRuntime.UiTextBindingId(node);
            string localized;
            if (id is null)
            {
                localized = fields.Get("m_text") as string ?? throw new InvalidDataException($"{path} has no serialized static TMP text");
                id = "0";
            }
            else localized = resolveText(id);
            texts[path] = new PyObject { ["id"] = id, ["text"] = localized };
        }
        Require(texts.Count > 0, $"Story {episode.AdvId} has no projected TMP text nodes for {locale}");
        return texts;
    }

    private static PyObject RuntimeChatStatusTexts(PlayerStoryRuntimePrefab[] chatWindows,
        Dictionary<string, JsonArray> master, string locale)
    {
        var field = "_" + LanguageField(locale);
        var rows = master.GetValueOrDefault("MasterText")?.OfType<JsonObject>().ToArray() ?? [];
        var output = new PyObject();
        foreach (var prefab in chatWindows)
        {
            var nodes = prefab.Document.Get("nodes") as IList
                ?? throw new InvalidDataException($"Chat window {prefab.Key} has no real node list");
            foreach (var nodeValue in nodes.Cast<object?>())
            {
                var node = nodeValue as PyObject ?? throw new InvalidDataException($"Chat window {prefab.Key} has a non-object node");
                var components = node.Get("components") as IList
                    ?? throw new InvalidDataException($"Chat window {prefab.Key} node {node.Get("path")} has no component list");
                foreach (var componentValue in components.Cast<object?>())
                {
                    var component = componentValue as PyObject;
                    var className = component?.Get("class") as string;
                    if (className?.Split('.').Last() != "AdvChatWindow") continue;
                    var fields = component!.Get("fields") as PyObject ?? component;
                    foreach (var key in new[] { "_incomingCallStatusTextKey", "_lockScreenStatusTextKey" })
                    {
                        var rawId = fields.Get(key) ?? component.Get(key);
                        if (rawId == null || StoryId(rawId) is "0" or "")
                        {
                            Require(fields.Get(key[..^3]) == null, $"Chat window {prefab.Key} has a status node without {key}");
                            continue;
                        }
                        var serializedId = JsonSerializer.Serialize(rawId);
                        var matches = rows.Where(row => row["_id"]?.ToJsonString() == serializedId).ToArray();
                        Require(matches.Length == 1,
                            $"Chat window {prefab.Key} {key} text id {StoryId(rawId)} has {matches.Length} MasterText rows");
                        var textNode = matches[0][field];
                        Require(textNode is JsonValue scalar && scalar.TryGetValue<string>(out _),
                            $"Chat window {prefab.Key} {key} has no {locale} MasterText value for {StoryId(rawId)}");
                        var text = ((JsonValue)textNode!).GetValue<string>();
                        var textId = StoryId(rawId);
                        if (output.TryGetValue(textId, out var previous))
                            Require(StringComparer.Ordinal.Equals(previous as string, text),
                                $"Chat status text id {textId} has conflicting values in {locale}");
                        else output[textId] = text;
                    }
                }
            }
        }
        return output;
    }

    private static string LanguageField(string locale) => locale switch
    {
        "ja" => "japanese",
        "en" => "english",
        "zh-Hant" => "traditionalChinese",
        "zh-Hans" => "simplifiedChinese",
        "ko" => "korean",
        _ => throw new InvalidDataException($"Unknown Story runtime locale {locale}")
    };

    private static bool IsRuntimePngArtifact(string name) =>
        name.StartsWith("assets/", StringComparison.Ordinal) && name.Length == "assets/".Length + 64 + 4 &&
        name.EndsWith(".png", StringComparison.Ordinal) && name[7..^4].All(char.IsAsciiHexDigitLower);

    private static bool IsRuntimeShaderArtifact(string name) =>
        name.StartsWith("shaders/", StringComparison.Ordinal) && !name.Contains('\\') &&
        !name.Split('/').Any(part => part is "" or "." or "..") &&
        (name.EndsWith(".glsl", StringComparison.Ordinal) ||
            name.EndsWith(".json", StringComparison.Ordinal) && name.LastIndexOf('/') == 7);

    private static bool IsStoryArtifact(string kind, string name, string mime) => kind switch
    {
        "audio" => !name.Contains('/') && name.EndsWith(".m4a", StringComparison.Ordinal) && mime == "audio/mp4",
        "video" => !name.Contains('/') && name.EndsWith(".webm", StringComparison.Ordinal) && mime == "video/webm",
        _ when IsRuntimePngArtifact(name) => mime == "image/png",
        _ when IsRuntimeShaderArtifact(name) => mime == (name.EndsWith(".json", StringComparison.Ordinal)
            ? "application/json" : "text/plain; charset=utf-8"),
        _ => name is "asset.json" or "prefab.json" && mime == "application/json",
    };

    private static PyObject PutProductionStoryRuntimeArtifacts(AdvStory.SiteWriter writer, PlayerStoryRuntime runtime,
        IReadOnlyCollection<AdvStory.Resource> resources)
    {
        var files = new PyObject();
        var shaderClosures = new SortedDictionary<string, (PyObject Row, Dictionary<string, PlayerStoryArtifact> Blobs, string ParsedSha)>(StringComparer.Ordinal);
        var uiPngs = new HashSet<string>(StringComparer.Ordinal);
        CollectRuntimeAssetReferences(runtime.Ui, uiPngs);
        var rootPngs = new HashSet<string>(StringComparer.Ordinal);
        CollectRuntimeAssetReferences(runtime.Scene, rootPngs);
        // Only prefabs serialized into root-level scene/media documents own root-relative PNGs. UI-embedded prefabs
        // (the default talk window, transitions, widget) resolve their textures under ui/ instead.
        var rootPrefabKeys = resources.Where(resource => resource.Kind is not ("live2d" or "audio" or "video" or "transition"))
            .Select(resource => resource.Address).ToHashSet(StringComparer.Ordinal);
        var images = new Dictionary<string, PlayerStoryArtifact>(StringComparer.Ordinal);
        foreach (var prefab in runtime.Prefabs)
        {
            var references = new HashSet<string>(StringComparer.Ordinal);
            CollectRuntimeAssetReferences(prefab.Document, references);
            if (rootPrefabKeys.Contains(prefab.Key)) rootPngs.UnionWith(references);
            var artifacts = prefab.Artifacts.Where(item => item.Artifact.Name.StartsWith("assets/", StringComparison.Ordinal))
                .ToDictionary(item => item.Artifact.Name, StringComparer.Ordinal);
            Require(references.SetEquals(artifacts.Keys), $"Story runtime prefab asset closure is incomplete {prefab.Key}");
            foreach (var (name, item) in artifacts)
            {
                var digest = Convert.ToHexStringLower(SHA256.HashData(item.Bytes));
                Require(item.Artifact.Bytes == item.Bytes.LongLength && item.Artifact.Sha256 == digest &&
                    item.Artifact.MediaType == "image/png" && name == $"assets/{digest}.png" &&
                    item.Bytes.AsSpan().StartsWith(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }),
                    $"Story runtime PNG artifact digest or header mismatch {prefab.Key}/{name}");
                images.TryAdd(name, item);
            }

            var shaderFiles = prefab.Artifacts.Where(item => item.Artifact.Name.StartsWith("shaders/", StringComparison.Ordinal))
                .ToDictionary(item => item.Artifact.Name, StringComparer.Ordinal);
            var indexItems = shaderFiles.Where(pair => pair.Key == "shaders/shaders.json").Select(pair => pair.Value).ToArray();
            if (indexItems.Length == 0)
            {
                Require(shaderFiles.Count == 0, $"Story runtime prefab {prefab.Key} has shader files without an index");
                continue;
            }
            Require(indexItems.Length == 1, $"Story runtime prefab {prefab.Key} has duplicate shader indexes");
            var indexItem = indexItems[0];
            Require(indexItem.Artifact.MediaType == "application/json" && indexItem.Artifact.Bytes == indexItem.Bytes.LongLength &&
                indexItem.Artifact.Sha256 == Convert.ToHexStringLower(SHA256.HashData(indexItem.Bytes)), $"Invalid shader index for {prefab.Key}");
            var localNames = new HashSet<string>(StringComparer.Ordinal);
            var index = UnityTree.List(PyJson.Parse(indexItem.Bytes));
            var referenced = new HashSet<string>(StringComparer.Ordinal) { "shaders/shaders.json" };
            foreach (var (blobName, item) in shaderFiles.Where(pair => pair.Key != "shaders/shaders.json"))
            {
                var digest = Convert.ToHexStringLower(SHA256.HashData(item.Bytes));
                Require(item.Artifact.Bytes == item.Bytes.LongLength && item.Artifact.Sha256 == digest &&
                    IsStoryArtifact("runtime-prefab", blobName, item.Artifact.MediaType),
                    $"Story runtime shader artifact digest/MIME mismatch {prefab.Key}/{blobName}");
            }
            var prefabClosures = new List<(string Name, PyObject Row, Dictionary<string, PlayerStoryArtifact> Blobs, string ParsedSha)>();
            foreach (var value in index)
            {
                Require(value is PyObject, $"Story runtime prefab {prefab.Key} has an invalid shader row");
                var row = (PyObject)value!;
                var name = UnityTree.Str(row["name"]);
                var parsed = AdvStory.RequirePath(UnityTree.Str(row["parsed"]));
                var variantRows = UnityTree.List(row["variants"]);
                Require(localNames.Add(name) && parsed == ShaderDump.SafeName(name) + ".json" &&
                    referenced.Add("shaders/" + parsed) && variantRows.Count > 0 &&
                    shaderFiles.TryGetValue("shaders/" + parsed, out var summary) &&
                    UnityTree.Obj(PyJson.Parse(summary.Bytes)).Get("name") as string == name, $"Invalid or incomplete shader {name}");
                var summaryBlob = shaderFiles["shaders/" + parsed];
                var rowBlobs = new Dictionary<string, PlayerStoryArtifact>(StringComparer.Ordinal)
                {
                    ["shaders/" + parsed] = summaryBlob,
                };
                foreach (var variantValue in variantRows)
                {
                    var variant = UnityTree.Obj(variantValue);
                    var file = AdvStory.RequirePath(UnityTree.Str(variant["file"]));
                    Require(file.EndsWith(".glsl", StringComparison.Ordinal) && referenced.Add("shaders/" + file) &&
                        shaderFiles.ContainsKey("shaders/" + file) &&
                        variant.Get("platform") as string == ShaderDump.Platform && variant.Get("type") as string == ShaderDump.ProgramType,
                        $"Invalid shader variant {name}/{file}");
                    rowBlobs["shaders/" + file] = shaderFiles["shaders/" + file];
                }
                prefabClosures.Add((name, row, rowBlobs, summaryBlob.Artifact.Sha256));
            }
            Require(referenced.SetEquals(shaderFiles.Keys), $"Story runtime prefab {prefab.Key} has incomplete shader file closure");
            // Different Unity bundles (e.g. APK vs CDN AssetBundles) can strip different keyword subsets from the same
            // shader name (such as Universal Render Pipeline/2D/Sprite-Unlit-Default). Match nnnotes' single-winner-per-name
            // behavior deterministically, preferring the richest variant closure and keeping each shader's files atomic.
            foreach (var (name, row, rowBlobs, parsedSha) in prefabClosures)
            {
                if (!shaderClosures.TryGetValue(name, out var previous))
                {
                    shaderClosures.Add(name, (row, rowBlobs, parsedSha));
                    continue;
                }
                var newCount = UnityTree.List(row["variants"]).Count;
                var prevCount = UnityTree.List(previous.Row["variants"]).Count;
                var sourceCmp = StringComparer.Ordinal.Compare(UnityTree.Str(row["source"]), UnityTree.Str(previous.Row["source"]));
                var shaCmp = StringComparer.Ordinal.Compare(parsedSha, previous.ParsedSha);
                if (newCount > prevCount || (newCount == prevCount && (sourceCmp < 0 || (sourceCmp == 0 && shaCmp < 0))))
                    shaderClosures[name] = (row, rowBlobs, parsedSha);
            }
        }

        var shaderRecords = new SortedDictionary<string, PyObject>(StringComparer.Ordinal);
        var shaderBlobs = new Dictionary<string, PlayerStoryArtifact>(StringComparer.Ordinal);
        foreach (var (name, closure) in shaderClosures)
        {
            shaderRecords.Add(name, closure.Row);
            foreach (var (blobName, item) in closure.Blobs)
            {
                if (shaderBlobs.TryGetValue(blobName, out var previous))
                    Require(previous.Artifact.Sha256 == item.Artifact.Sha256 && previous.Bytes.AsSpan().SequenceEqual(item.Bytes),
                        $"Story runtime shader artifact collision {blobName}");
                else shaderBlobs.Add(blobName, item);
            }
        }

        foreach (var (set, prefix) in new[] { (rootPngs, ""), (uiPngs, "ui/") })
            foreach (var path in set.Order(StringComparer.Ordinal))
            {
                if (!images.TryGetValue(path, out var png)) throw new InvalidDataException($"Missing story PNG {prefix}{path}");
                AddLogical(prefix + path, png, "Story texture");
            }
        Require(shaderRecords.Count > 0, "Missing story shader index");
        foreach (var (key, item) in UnityTree.Obj(runtime.Ui["materials"]))
        {
            var shader = UnityTree.Str(UnityTree.Obj(UnityTree.Obj(item).Get("shader")).Get("shader"));
            if (!shaderRecords.TryGetValue(shader, out var data)) throw new InvalidDataException($"Missing shader {shader} for UI material {key}");
            var variants = UnityTree.List(data["variants"]).Select(UnityTree.Obj)
                .Where(v => UnityTree.Long(v["pass"]) == 0 && UnityTree.Long(v["subShader"]) == 0)
                .Select(v => UnityTree.List(v["keywords"]).Select(UnityTree.Str).ToHashSet(StringComparer.Ordinal)).ToArray();
            var wanted = ((IList)UnityTree.Obj(runtime.Ui["materialKeywords"])[key]!).Cast<object?>().Select(UnityTree.Str).ToHashSet(StringComparer.Ordinal);
            wanted.IntersectWith(variants.SelectMany(k => k));
            Require(variants.Any(v => v.SetEquals(wanted)), $"Missing GLES3 variant for {key}");
        }
        if (shaderRecords.Count > 0)
        {
            foreach (var (name, item) in shaderBlobs.OrderBy(pair => pair.Key, StringComparer.Ordinal))
            {
                AddLogical(name, item, $"Story runtime scene shader artifact {name}");
                AddLogical("ui/" + name, item, $"Story runtime UI shader artifact {name}");
            }
            var merged = shaderRecords.OrderBy(pair => pair.Key, StringComparer.Ordinal).Select(pair => (object?)pair.Value).ToList();
            var indexDocument = PyJson.Minified(merged);
            files["shaders/shaders.json"] = writer.Put("shaders/shaders.json", indexDocument);
            files["ui/shaders/shaders.json"] = writer.Put("ui/shaders/shaders.json", indexDocument);
            foreach (var doc in runtime.UiByLocale.Values.Append(runtime.Scene).Append(runtime.Ui))
            {
                var shaders = UnityTree.Obj(doc["shaders"]);
                shaders["index"] = "shaders/shaders.json";
                shaders["names"] = shaderRecords.Keys.ToArray();
            }
        }
        return files;

        void AddLogical(string name, PlayerStoryArtifact item, string label)
        {
            var stored = writer.Put(name, item.Bytes);
            Require((string?)stored["asset"] is string asset && asset.StartsWith("assets/", StringComparison.Ordinal) &&
                UnityTree.Long(stored["size"]) == item.Bytes.LongLength,
                $"{label} was not stored as a content-addressed local asset");
            if (files.TryGetValue(name, out var previous))
                Require(AdvStory.CanonicalJson(previous).AsSpan().SequenceEqual(AdvStory.CanonicalJson(stored)),
                    $"{label} collision {name}");
            else files[name] = stored;
        }
    }

    private static void CollectRuntimeAssetReferences(object? value, HashSet<string> output)
    {
        switch (value)
        {
            case string text when IsRuntimePngArtifact(text): output.Add(text); break;
            case PyObject obj:
                foreach (var (_, child) in obj) CollectRuntimeAssetReferences(child, output);
                break;
            case IList list:
                foreach (var child in list.Cast<object?>()) CollectRuntimeAssetReferences(child, output);
                break;
        }
    }
}
