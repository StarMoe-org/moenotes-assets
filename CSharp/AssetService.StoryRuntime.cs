using System.Collections;
using System.Collections.Concurrent;
using System.Security.Cryptography;
using static MoenotesAssets.Config;

namespace MoenotesAssets;

public sealed partial class AssetService
{
    internal sealed record PlayerStoryRuntimePrefab(string Key, PyObject Document, PlayerStoryArtifact[] Artifacts);
    internal sealed record PlayerStoryRuntime(PyObject Scene, PyObject Ui,
        Dictionary<string, PyObject> Fonts, Dictionary<string, PyObject> Languages,
        PlayerStoryRuntimePrefab[] Prefabs);

    private const string RuntimeCameraManagerKey = "EmbCommon/Prefab/CameraManager";
    private const string RuntimeCharacterFieldKey = "EmbCommon/Adv/Prefab/AdvCharacterField";
    private const string RuntimeBackgroundFieldKey = "EmbCommon/Adv/Prefab/AdvBackgroundField";
    private const string RuntimeGlobalVolumeKey = "EmbCommon/Adv/Prefab/AdvGlobalVolume";
    private const string RuntimeSceneKey = "EmbScene/Adv";
    private const string RuntimeWidgetKey = "EmbUI/Prefab/UIAdvWidget";
    private const string RuntimeUiManagerKey = "EmbCommon/Prefab/UIManager";
    private const string RuntimeDefaultTalkWindowName = "UIDefaultTalkWindow";
    private const string RuntimePlayerSettingsKey = "EmbCommon/Adv/Settings/AdvPlayerSettings";
    private const string RuntimeMasterIdSettingsKey = "EmbCommon/Adv/Settings/AdvMasterIdSettings";

    private async Task<PlayerStoryDocument[]> BuildProductionStoryRuntimes(IReadOnlyList<PlayerStoryDocument> documents,
        CancellationToken token)
    {
        var selected = new ConcurrentDictionary<(string Region, long AdvId), PlayerStoryRuntime>();
        var groups = documents.GroupBy(document => (document.Plan.Source.Region, document.Plan.AdvId)).ToArray();
        var primaryLocales = groups.ToDictionary(group => group.Key, group =>
        {
            var preferred = group.Key.Region == "jp" ? "ja" : "zh-Hant";
            return (group.FirstOrDefault(document => document.Plan.Source.Snapshot.Locale == preferred) ?? group.First())
                .Plan.Source.Snapshot.Locale;
        });
        await Parallel.ForEachAsync(groups, new ParallelOptions { MaxDegreeOfParallelism = Config.Workers, CancellationToken = token },
            async (group, ct) =>
            {
                var available = group.OrderBy(document => document.Plan.Source.Snapshot.Locale, StringComparer.Ordinal).ToArray();
                var preferred = group.Key.Region == "jp" ? "ja" : "zh-Hant";
                var primary = available.FirstOrDefault(document => document.Plan.Source.Snapshot.Locale == preferred) ?? available[0];
                try
                {
                    selected[group.Key] = await BuildProductionStoryRuntime(primary, ct);
                }
                catch (Exception error) when (!ct.IsCancellationRequested)
                {
                    throw PlayerFailure(primary.Plan.Source, $"story-runtime/{primary.Plan.AdvId}", error);
                }
            });

        return [.. documents.Select(document =>
            selected.TryGetValue((document.Plan.Source.Region, document.Plan.AdvId), out var runtime)
                && document.Plan.Source.Snapshot.Locale == primaryLocales[(document.Plan.Source.Region, document.Plan.AdvId)]
                ? document with { Runtime = runtime } : document)];
    }

    private async Task<PlayerStoryRuntime> BuildProductionStoryRuntime(PlayerStoryDocument document,
        CancellationToken token)
    {
        var source = document.Plan.Source;
        var byKey = new Dictionary<string, PlayerStoryRuntimePrefab>(StringComparer.Ordinal);

        async Task<PlayerStoryRuntimePrefab> Prefab(string key)
        {
            Require(source.Catalog.Keys.ContainsKey(key),
                $"Missing Story runtime Catalog key {source.Region}/{source.Snapshot.Locale}/{key}");
            if (byKey.TryGetValue(key, out var cached)) return cached;

            var existing = document.ResourceExports?.FirstOrDefault(export =>
                StringComparer.Ordinal.Equals(export.Resource.Address, key) &&
                export.Artifacts.Any(item => item.Artifact.Name == "prefab.json"));
            var result = existing == null
                ? await ExportProductionStoryRuntimePrefab(source, key, token)
                : ParseProductionStoryRuntimePrefab(key, existing.Artifacts);
            byKey.Add(key, result);
            return result;
        }

        string RequiredKey(string key) =>
            source.Catalog.Keys.ContainsKey(key)
                ? key
                : throw new InvalidDataException($"Missing Story runtime Catalog key {source.Region}/{source.Snapshot.Locale}/{key}");

        var cameraManager = await Prefab(RequiredKey(RuntimeCameraManagerKey));
        var characterField = await Prefab(RequiredKey(RuntimeCharacterFieldKey));
        var backgroundField = await Prefab(RequiredKey(RuntimeBackgroundFieldKey));
        var globalVolume = await Prefab(RequiredKey(RuntimeGlobalVolumeKey));
        var advScene = await Prefab(RequiredKey(RuntimeSceneKey));
        var widget = await Prefab(RequiredKey(RuntimeWidgetKey));
        var uiManager = await Prefab(RequiredKey(RuntimeUiManagerKey));

        var playerSettings = await ExportProductionStoryRuntimeSettings(source,
            RequiredKey(RuntimePlayerSettingsKey), token);
        var masterIdSettings = await ExportProductionStoryRuntimeSettings(source,
            RequiredKey(RuntimeMasterIdSettingsKey), token);

        var shaderInputs = StoryRuntime.SceneShaderInputs(advScene.Document, widget.Document);
        var stages = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var resource in document.Episode.Resources.Where(resource => resource.Kind == "stage"))
        {
            Require(resource.Present, $"Story runtime stage closure is missing {resource.Address}");
            var stage = await Prefab(resource.Address);
            stages[resource.Address] = stage.Document;
        }

        var sceneResources = new PyObject();
        foreach (var resource in document.Episode.Resources)
            sceneResources[resource.Kind + ":" + resource.Address] = resource.Document();
        var scene = StoryRuntime.BuildScene(cameraManager.Document, characterField.Document, backgroundField.Document,
            globalVolume.Document, playerSettings, masterIdSettings, stages, shaderInputs.ShaderIndex,
            shaderInputs.CameraRenderers, sceneResources, advScene.Document);

        var talkKeys = new Dictionary<string, string>(StringComparer.Ordinal)
        {
            [RuntimeDefaultTalkWindowName] = ResolveTalkWindowKey(source, RuntimeDefaultTalkWindowName)
        };
        foreach (var resource in document.Episode.Resources.Where(resource => resource.Kind == "talkwindow"))
        {
            Require(resource.Present, $"Story runtime talk-window closure is missing {resource.Address}");
            var key = ResolveTalkWindowKey(source, resource.Address);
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
        var ui = StoryRuntime.BuildUi(widget.Document, defaultTalkWindow.Document, talkWindows, uiManager.Document,
            shaderInputs.UiShaderIndex, [.. talkWindows.Keys.Order(StringComparer.Ordinal)]);

        var fonts = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var languages = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var locale in ProductionStoryLanguages)
        {
            var texts = RuntimeTextBindings(document.Episode, locale);
            fonts[locale] = StoryRuntime.BuildOpenFonts(locale, texts);
            languages[locale] = StoryRuntime.BuildLanguage(locale, LanguageField(locale));
        }

        return new(scene, ui, fonts, languages, [.. byKey.Values.OrderBy(item => item.Key, StringComparer.Ordinal)]);
    }

    private async Task<PlayerStoryRuntimePrefab> ExportProductionStoryRuntimePrefab(ChartSource source,
        string key, CancellationToken token)
    {
        var resource = new AdvStory.Resource("runtime-prefab", key, true);
        var target = source.Catalog.Target(key);
        var locations = PlayerStoryResourceLocations(source, resource);
        Require(locations.Sum(location => location.Options!.Size) <= Config.ExpandedBytes,
            $"Story runtime prefab dependency set budget {key}");
        using var reservation = await Budget.ReserveAsync(locations.Sum(location => location.Options!.Size) +
            Config.InputBytes + Config.ExpandedBytes, token);
        var leases = new List<SharedWork<Download>.Lease>();
        var stage = Path.Combine(Config.DataDir, "tmp", "player-story-runtime-" + Guid.NewGuid().ToString("N"));
        try
        {
            foreach (var location in locations)
                leases.Add(await downloadWork.Join(source.Snapshot.Id + ":" + location.Id,
                    ct => DownloadOne(source.Snapshot, location, ct), token));
            Directory.CreateDirectory(stage);
            var output = Path.Combine(stage, "out");
            Artifact[] files;
            await workers.WaitAsync(token);
            try
            {
                if (updaterSession != null) Interlocked.Increment(ref updaterSession.Extractions);
                files = await Processes.Worker(new(Config.ForSnapshot(source.Snapshot), target,
                    leases.Select(lease => lease.Value.Input).ToArray(), output, Mode: "adv-scene"), stage, token);
            }
            finally { workers.Release(); }

            var artifacts = new List<PlayerStoryArtifact>(files.Length);
            var names = new HashSet<string>(StringComparer.Ordinal);
            foreach (var file in files)
            {
                var name = AdvStory.RequirePath(file.Name);
                Require(names.Add(name) && file.Bytes > 0 && file.Label.Length > 0,
                    $"Invalid Story runtime prefab artifact {key}/{name}");
                Require(name == "prefab.json" || IsRuntimePngArtifact(name),
                    $"Unexpected Story runtime prefab artifact {key}/{name}");
                var path = Path.GetFullPath(Path.Combine(output, name.Replace('/', Path.DirectorySeparatorChar)));
                var outputRoot = Path.GetFullPath(output) + Path.DirectorySeparatorChar;
                Require(path.StartsWith(outputRoot, StringComparison.OrdinalIgnoreCase) && File.Exists(path) &&
                    !File.GetAttributes(path).HasFlag(FileAttributes.ReparsePoint),
                    $"Missing Story runtime prefab artifact {key}/{name}");
                var bytes = await File.ReadAllBytesAsync(path, token);
                var digest = Convert.ToHexStringLower(SHA256.HashData(bytes));
                Require(bytes.LongLength == file.Bytes && digest == file.Sha256,
                    $"Story runtime prefab artifact digest mismatch {key}/{name}");
                if (name == "prefab.json")
                    Require(file.MediaType == "application/json", $"Story runtime prefab JSON MIME mismatch {key}");
                else
                    Require(file.MediaType == "image/png" && name == $"assets/{digest}.png",
                        $"Story runtime prefab PNG is not content-addressed {key}/{name}");
                artifacts.Add(new(file, bytes));
            }
            return ParseProductionStoryRuntimePrefab(key, [.. artifacts]);
        }
        finally
        {
            try { RemoveTree(stage); }
            finally { foreach (var lease in leases) await lease.DisposeAsync(); }
        }
    }

    private static PlayerStoryRuntimePrefab ParseProductionStoryRuntimePrefab(string key,
        IReadOnlyList<PlayerStoryArtifact> artifacts)
    {
        var prefab = artifacts.Where(item => item.Artifact.Name == "prefab.json").ToArray();
        Require(prefab.Length == 1 && prefab[0].Artifact.MediaType == "application/json" && prefab[0].Bytes.Length > 0,
            $"Story runtime prefab {key} did not return one prefab.json artifact");
        var document = UnityTree.Obj(PyJson.Parse(prefab[0].Bytes));
        Require(document.Get("nodes") is IList { Count: > 0 }, $"Story runtime prefab {key} has no real nodes");
        var pngs = artifacts.Where(item => item.Artifact.Name.StartsWith("assets/", StringComparison.Ordinal))
            .Select(item => item.Artifact.Name).ToHashSet(StringComparer.Ordinal);
        var references = new HashSet<string>(StringComparer.Ordinal);
        CollectRuntimeAssetReferences(document, references);
        Require(references.SetEquals(pngs), $"Story runtime prefab {key} has incomplete PNG artifact closure");
        return new(key, document, [.. artifacts]);
    }

    private async Task<PyObject> ExportProductionStoryRuntimeSettings(ChartSource source, string key,
        CancellationToken token)
    {
        var target = source.Catalog.Target(key);
        Require(target.ResourceType == "UnityEngine.TextAsset",
            $"Story runtime setting is not a TextAsset {source.Region}/{source.Snapshot.Locale}/{key}");
        var locations = new Dictionary<uint, Location>();
        AddStoryBundles(source.Catalog, key, locations);
        var bytes = await RunPlayerJsonWorker(source, target, [.. locations.Values.OrderBy(location => location.Id)], null, null, token);
        var document = PyJson.Parse(bytes);
        Require(document is PyObject { Count: > 0 }, $"Story runtime setting JSON is empty {key}");
        return (PyObject)document!;
    }

    private static string ResolveTalkWindowKey(ChartSource source, string value)
    {
        var name = value.Contains('/') ? TalkWindowName(value) : value;
        var ui = $"UI/Prefab/Parts/Adv/Talk/{AdvStory.RequirePath(name)}";
        var emb = $"EmbUI/Prefab/Parts/Adv/Talk/{AdvStory.RequirePath(name)}";
        if (source.Catalog.Keys.ContainsKey(value) && IsTalkWindowPath(value, name)) return value;
        if (source.Catalog.Keys.ContainsKey(ui)) return ui;
        if (source.Catalog.Keys.ContainsKey(emb)) return emb;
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

    private static PyObject RuntimeTextBindings(AdvStory.Episode episode, string locale)
    {
        var field = LanguageField(locale);
        var texts = new PyObject();
        foreach (var (id, value) in episode.Text)
        {
            Require(value is PyObject, $"Story {episode.AdvId} has an invalid runtime text row {id}");
            var text = ((PyObject)value!).Get(field);
            Require(text is string, $"Story {episode.AdvId} has no {locale} runtime text for row {id}");
            texts[id] = text;
        }
        Require(texts.Count > 0, $"Story {episode.AdvId} has no runtime text bindings for {locale}");
        return texts;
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

    private static PyObject PutProductionStoryRuntimeArtifacts(AdvStory.SiteWriter writer, PlayerStoryRuntime runtime)
    {
        var files = new PyObject();
        foreach (var prefab in runtime.Prefabs)
        {
            var references = new HashSet<string>(StringComparer.Ordinal);
            CollectRuntimeAssetReferences(prefab.Document, references);
            var artifacts = prefab.Artifacts.Where(item => item.Artifact.Name.StartsWith("assets/", StringComparison.Ordinal))
                .ToDictionary(item => item.Artifact.Name, StringComparer.Ordinal);
            Require(references.SetEquals(artifacts.Keys), $"Story runtime prefab asset closure is incomplete {prefab.Key}");
            foreach (var (name, item) in artifacts)
            {
                var digest = Convert.ToHexStringLower(SHA256.HashData(item.Bytes));
                Require(item.Artifact.Bytes == item.Bytes.LongLength && item.Artifact.Sha256 == digest &&
                    name == $"assets/{digest}.png", $"Story runtime PNG artifact digest mismatch {prefab.Key}/{name}");
                var stored = writer.Put(name, item.Bytes);
                Require((string?)stored["asset"] == name && UnityTree.Long(stored["size"]) == item.Bytes.LongLength,
                    $"Story runtime PNG logical ref was rebased {prefab.Key}/{name}");
                if (files.TryGetValue(name, out var previous))
                    Require(AdvStory.CanonicalJson(previous).AsSpan().SequenceEqual(AdvStory.CanonicalJson(stored)),
                        $"Story runtime PNG collision {name}");
                else files[name] = stored;
            }
        }
        return files;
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
