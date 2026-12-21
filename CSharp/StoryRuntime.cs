using System.Collections;

namespace MoenotesAssets;

/// <summary>
/// Pure C# aggregation and validation for the static StorySession documents.
/// This class deliberately does not export Unity assets or claim that the resulting documents are playable.
/// </summary>
public static class StoryRuntime
{
    public const string SceneFormat = "ournotes.story-scene/1";
    public const string UiFormat = "ournotes.story-ui/1";
    public const string LanguageFormat = "ournotes.story-language/1";
    public const string FontsFormat = "ournotes.story-fonts/1";

    const string DefaultTalkWindow = "UIDefaultTalkWindow";
    const string TalkWindowParent = "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView";
    static readonly string[] ResourceTables = ["sprites", "textures", "materials", "materialKeywords", "clips", "controllers", "transitions"];
    static readonly (string Locale, long Mode, string Field)[] Languages =
    [
        ("ja", 0L, "japanese"),
        ("en", 1L, "english"),
        ("zh-Hant", 2L, "traditionalChinese"),
        ("zh-Hans", 3L, "simplifiedChinese"),
        ("ko", 4L, "korean"),
    ];

    /// <summary>
    /// Aggregates already-exported scene prefabs and settings. No Camera/MainCamera node is synthesized here.
    /// </summary>
    internal static PyObject BuildScene(PyObject cameraManager, PyObject characterField, PyObject backgroundField,
        PyObject globalVolume, PyObject playerSettings, PyObject masterIdSettings,
        IReadOnlyDictionary<string, PyObject> stages, string shaderIndex, string[] cameraRenderers,
        PyObject? resources = null, PyObject? advScene = null)
    {
        Require(cameraManager != null, "scene cameraManager is required");
        Require(characterField != null, "scene characterField is required");
        Require(backgroundField != null, "scene backgroundField is required");
        Require(globalVolume != null, "scene globalVolume is required");
        Require(playerSettings != null, "scene playerSettings is required");
        Require(masterIdSettings != null, "scene masterIdSettings is required");
        Require(stages != null, "scene stages are required");
        Require(resources == null || resources is PyObject, "scene resources must be a PyObject");
        var index = SafePath(shaderIndex, "scene shader index");
        var renderers = UniqueSafePaths(cameraRenderers, "scene camera renderer");

        var stageObjects = new PyObject();
        foreach (var (name, prefab) in stages!.OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            SafePath(name, "scene stage name");
            Require(prefab != null, $"scene stage {name} is missing");
            stageObjects[name] = Clone(prefab);
        }

        var postTextures = new PyObject();
        foreach (var renderer in renderers)
            postTextures[renderer] = new PyObject { ["filmGrainTex"] = new List<object?>() };
        var shaderDocument = new PyObject
        {
            ["index"] = index,
            ["cameraRenderers"] = renderers.Cast<object?>().ToList(),
        };
        if (advScene != null)
        {
            Require(advScene.Get("postTextures") is PyObject && advScene.Get("shaders") is PyObject,
                "EmbScene/Adv lacks real postTextures/shaders data");
            postTextures = CloneObject((PyObject)advScene.Get("postTextures")!);
            shaderDocument = CloneObject((PyObject)advScene.Get("shaders")!);
            Require(shaderDocument.Get("index") is string && shaderDocument.Get("cameraRenderers") is IList,
                "EmbScene/Adv has invalid real shader data");
        }

        var result = new PyObject
        {
            ["format"] = SceneFormat,
            ["cameraManager"] = Clone(cameraManager),
            ["characterField"] = Clone(characterField),
            ["backgroundField"] = Clone(backgroundField),
            ["globalVolume"] = Clone(globalVolume),
            ["settings"] = new PyObject
            {
                ["playerSettings"] = Clone(playerSettings),
                ["masterIdSettings"] = Clone(masterIdSettings),
            },
            ["stages"] = stageObjects,
            ["postTextures"] = postTextures,
            ["shaders"] = shaderDocument,
        };
        if (resources != null) result["resources"] = Clone(resources);
        if (advScene != null)
        {
            result["advScene"] = Clone(advScene);
            if (advScene.Get("player") is PyObject player) result["player"] = Clone(player);
        }
        return result;
    }

    /// <summary>
    /// Aggregates only nodes and resource tables present in the supplied exported prefabs.
    /// </summary>
    internal static PyObject BuildUi(PyObject widget, PyObject defaultTalkWindow,
        IReadOnlyDictionary<string, PyObject> talkWindows, PyObject? uiManager,
        string shaderIndex, string[] talkWindowNames)
    {
        Require(widget != null, "ui widget is required");
        Require(defaultTalkWindow != null, "ui default talk window is required");
        Require(talkWindows != null, "ui talk windows are required");
        Require(uiManager == null || uiManager is PyObject, "uiManager must be a PyObject");
        var index = SafePath(shaderIndex, "ui shader index");
        var widgetNodes = PrefabNodes(widget!, "UIAdvWidget", null);
        Require(widgetNodes.Any(node => NodePath(node) == "UIAdvWidget/FrontCanvas"),
            "UIAdvWidget/FrontCanvas is missing from widget nodes");
        Require(widgetNodes.Any(node => NodePath(node) == "UIAdvWidget/AdvLetterBoxCanvas"),
            "UIAdvWidget/AdvLetterBoxCanvas is missing from widget nodes");

        var names = UniqueWindowNames(talkWindowNames);
        if (!names.Contains(DefaultTalkWindow, StringComparer.Ordinal)) names = [DefaultTalkWindow, .. names];
        foreach (var (name, prefab) in talkWindows!.OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            ValidateWindowName(name, "talk window map key");
            Require(name != DefaultTalkWindow, "default talk window must not be repeated in talkWindows");
            Require(names.Contains(name, StringComparer.Ordinal), $"unknown talk window {name}");
            Require(prefab != null, $"talk window {name} is missing");
        }
        foreach (var name in names)
            if (name == DefaultTalkWindow)
                _ = PrefabNodes(defaultTalkWindow!, "default talk window", DefaultTalkWindow);
            else
            {
                Require(talkWindows!.TryGetValue(name, out var prefab) && prefab != null, $"unknown talk window {name}");
                _ = PrefabNodes(prefab!, $"talk window {name}", name);
            }

        var aggregate = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var order = new List<string>();
        foreach (var node in widgetNodes)
        {
            var path = NodePath(node);
            if (path == "UIAdvWidget") continue;
            AddNode(aggregate, order, CloneObject(node), path);
        }
        var talkViewIndex = order.IndexOf(TalkWindowParent);
        Require(talkViewIndex >= 0, $"UIAdvWidget is missing the real talk-view node {TalkWindowParent}");
        var windowNodes = new List<(string Path, PyObject Node)>();
        foreach (var name in names)
        {
            var prefab = name == DefaultTalkWindow ? defaultTalkWindow! : talkWindows![name];
            foreach (var source in PrefabNodes(prefab, $"talk window {name}", name))
            {
                var copy = CloneObject(source);
                var path = NodePath(source);
                var rebased = $"{TalkWindowParent}/{path}";
                SafePath(rebased, $"talk window {name} node path");
                copy["path"] = rebased;
                windowNodes.Add((rebased, copy));
            }
        }
        var seen = new HashSet<string>(order, StringComparer.Ordinal);
        foreach (var (path, _) in windowNodes)
            Require(seen.Add(path), $"duplicate aggregated ui node path {path}");
        order.InsertRange(talkViewIndex + 1, windowNodes.Select(item => item.Path));
        foreach (var (path, node) in windowNodes) aggregate.Add(path, node);

        var allPrefabs = new List<(string Name, PyObject Prefab)> { ("widget", widget!), ("default", defaultTalkWindow!) };
        allPrefabs.AddRange(talkWindows!.OrderBy(pair => pair.Key, StringComparer.Ordinal)
            .Select(pair => (pair.Key, pair.Value)));
        if (uiManager != null) allPrefabs.Add(("uiManager", uiManager!));

        var tables = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var table in ResourceTables) tables[table] = MergeTables(allPrefabs, table);

        var frontCanvasOrder = widget!.TryGetValue("frontCanvasOrder", out var suppliedOrder)
            ? CloneArray(suppliedOrder, "ui frontCanvasOrder")
            : widgetNodes
                .Where(node => NodePath(node).StartsWith("UIAdvWidget/FrontCanvas/", StringComparison.Ordinal) &&
                    NodePath(node).Count(c => c == '/') == 2)
                .Select(node => node.Get("name") as string ?? NodePath(node)["UIAdvWidget/FrontCanvas/".Length..])
                .Distinct(StringComparer.Ordinal)
                .Order(StringComparer.Ordinal)
                .Cast<object?>()
                .ToList();

        var widgetRecord = OptionalObject(widget, "widget");
        var dotween = OptionalObject(uiManager, "dotween") ?? OptionalObject(widget, "dotween");
        var videoCamera = OptionalValue(widget, "videoAndStillCamera");
        var uiCamera = OptionalValue(uiManager, "uiCamera") ?? OptionalValue(widget, "uiCamera");
        var screenImage = OptionalValue(widget, "videoAndStillScreenImage");
        var letterBoxSprite = OptionalValue(widget, "letterBoxSprite");
        var dialogs = OptionalObject(uiManager, "dialogs") ?? OptionalObject(widget, "dialogs");

        return new PyObject
        {
            ["format"] = UiFormat,
            ["nodes"] = order.Select(path => (object?)aggregate[path]).ToList(),
            ["sprites"] = tables["sprites"],
            ["textures"] = tables["textures"],
            ["materials"] = tables["materials"],
            ["materialKeywords"] = tables["materialKeywords"],
            ["clips"] = tables["clips"],
            ["controllers"] = tables["controllers"],
            ["transitions"] = tables["transitions"],
            ["shaders"] = new PyObject { ["index"] = index },
            ["letterBoxSprite"] = letterBoxSprite,
            ["dotween"] = dotween,
            ["widget"] = widgetRecord,
            ["videoAndStillCamera"] = videoCamera,
            ["uiCamera"] = uiCamera,
            ["videoAndStillScreenImage"] = screenImage,
            ["chatWidget"] = OptionalValue(uiManager, "chatWidget") ?? OptionalValue(widget, "chatWidget"),
            ["dialogs"] = dialogs,
            ["frontCanvasOrder"] = frontCanvasOrder,
        };
    }

    internal static (string ShaderIndex, string UiShaderIndex, string[] CameraRenderers) SceneShaderInputs(
        PyObject advScene, PyObject? uiPrefab = null)
    {
        Require(advScene != null, "EmbScene/Adv output is required");
        var shaderIndexes = new HashSet<string>(StringComparer.Ordinal);
        var uiShaderIndexes = new HashSet<string>(StringComparer.Ordinal);
        var renderers = new List<string[]>();
        void Visit(object? value, bool uiContext)
        {
            switch (value)
            {
                case PyObject obj:
                    foreach (var (key, child) in obj)
                    {
                        if (child is string text && key is "shaderIndex" or "shaderIndexPath" or "shaderIndexFile")
                            (uiContext ? uiShaderIndexes : shaderIndexes).Add(SafePath(text,
                                uiContext ? "UIAdvWidget shader index" : "EmbScene/Adv shader index"));
                        if (child is string uiText && key is "uiShaderIndex" or "uiShaderIndexPath" or "uiShaderIndexFile")
                            uiShaderIndexes.Add(SafePath(uiText, "Story UI shader index"));
                        if (key == "shaders" && child is PyObject shaders && shaders.Get("index") is string index)
                            (uiContext ? uiShaderIndexes : shaderIndexes).Add(SafePath(index,
                                uiContext ? "UIAdvWidget shader index" : "EmbScene/Adv shader index"));
                        if (key == "uiShaders" && child is PyObject uiShaders && uiShaders.Get("index") is string uiIndex)
                            uiShaderIndexes.Add(SafePath(uiIndex, "Story UI shader index"));
                        if (!uiContext && key == "cameraRenderers" && child is IList list)
                        {
                            var values = list.Cast<object?>().Select(item => item as string ??
                                throw new InvalidDataException("EmbScene/Adv camera renderer must be a string")).ToArray();
                            renderers.Add(UniqueSafePaths(values, "EmbScene/Adv camera renderer"));
                        }
                        Visit(child, uiContext);
                    }
                    break;
                case IList list:
                    foreach (var child in list.Cast<object?>()) Visit(child, uiContext);
                    break;
            }
        }
        Visit(advScene, false);
        if (uiPrefab != null) Visit(uiPrefab, true);
        Require(shaderIndexes.Count == 1, "EmbScene/Adv has no unique real shader index");
        Require(uiShaderIndexes.Count == 1, "Story UI has no unique real shader index");
        Require(renderers.Count == 1, "EmbScene/Adv has no unique real camera renderer list");
        return (shaderIndexes.Single(), uiShaderIndexes.Single(), renderers.Single());
    }

    internal static PyObject BuildLanguage(string locale, string field, string fonts = "open")
    {
        var language = Language(locale);
        Require(StringComparer.Ordinal.Equals(field, language.Field),
            $"language field {field} does not match locale {locale}");
        Require(fonts is "open" or "game", "invalid story language fonts source");
        return new PyObject
        {
            ["format"] = LanguageFormat,
            ["language"] = locale,
            ["mode"] = language.Mode,
            ["field"] = field,
            ["lineSpacing"] = 0L,
            ["fonts"] = fonts,
            ["roles"] = new PyObject(),
        };
    }

    internal static PyObject BuildOpenFonts(string locale, PyObject texts, string fonts = "open")
    {
        _ = Language(locale);
        Require(fonts == "open", "open fonts document requires fonts=\"open\"");
        Require(texts != null, "story font texts are required");
        foreach (var (key, _) in texts!)
            SafePath(key, "story font text binding path");

        var characters = new HashSet<int>();
        CollectScalars(texts!, characters);
        return new PyObject
        {
            ["format"] = FontsFormat,
            ["language"] = locale,
            ["source"] = "open",
            ["fonts"] = new PyObject(),
            ["textures"] = new PyObject(),
            ["materials"] = new PyObject(),
            ["materialKeywords"] = new PyObject(),
            ["texts"] = Clone(texts),
            ["coverage"] = new PyObject
            {
                ["characters"] = (long)characters.Count,
                ["missing"] = new List<object?>(),
            },
        };
    }

    /// <summary>Strictly validates the fields required for a StorySession static document set.</summary>
    internal static void ValidateStoryRuntime(PyObject story, PyObject scene, PyObject ui, PyObject fonts, PyObject language)
    {
        Require(story != null, "story document is required");
        Require(scene != null, "scene document is required");
        Require(ui != null, "ui document is required");
        Require(fonts != null, "fonts document is required");
        Require(language != null, "language document is required");
        Require((string?)scene!["format"] == SceneFormat, "scene format is invalid");
        Require((string?)ui!["format"] == UiFormat, "ui format is invalid");
        Require((string?)fonts!["format"] == FontsFormat, "fonts format is invalid");
        Require((string?)language!["format"] == LanguageFormat, "language format is invalid");

        foreach (var key in new[] { "episode", "scene", "ui" })
        {
            var path = RequiredString(story!, key, $"story.{key}");
            SafePath(path, $"story.{key}");
        }

        var settings = RequiredObject(scene!, "settings", "scene settings");
        _ = RequiredObject(settings, "playerSettings", "scene.settings.playerSettings");
        _ = RequiredObject(settings, "masterIdSettings", "scene.settings.masterIdSettings");

        var cameraManager = RequiredObject(scene!, "cameraManager", "scene cameraManager");
        var cameraNodes = RequiredNodes(cameraManager, "scene.cameraManager.nodes");
        var main = cameraNodes.FirstOrDefault(node => NodeLabel(node) == "CameraManager/MainCamera");
        Require(main != null, "scene.cameraManager.nodes is missing CameraManager/MainCamera");
        Require(HasCameraComponent(main!), "CameraManager/MainCamera node has no Camera component");

        var shaders = RequiredObject(scene!, "shaders", "scene shaders");
        var renderers = RequiredList(shaders, "cameraRenderers", "scene.shaders.cameraRenderers");
        Require(renderers.Count > 0, "scene.shaders.cameraRenderers is empty");
        var firstRenderer = renderers[0] as string;
        Require(firstRenderer is { Length: > 0 }, "scene.shaders.cameraRenderers[0] must be a string");
        SafePath(firstRenderer!, "scene.shaders.cameraRenderers[0]");
        var postTextures = RequiredObject(scene!, "postTextures", "scene postTextures");
        Require(postTextures.ContainsKey(firstRenderer!),
            $"scene.postTextures is missing renderer {firstRenderer}");

        var uiNodes = RequiredNodes(ui!, "ui.nodes");
        Require(uiNodes.Any(node => NodeLabel(node) is "UIAdvWidget/FrontCanvas" or "FrontCanvas"),
            "ui.nodes is missing FrontCanvas");
        Require(uiNodes.Any(node => NodeLabel(node) is "UIAdvWidget/AdvLetterBoxCanvas" or "AdvLetterBoxCanvas" or "LetterBoxCanvas"),
            "ui.nodes is missing LetterBoxCanvas");

        var fontTexts = RequiredObject(fonts!, "texts", "fonts.texts");
        var fontAssets = RequiredObject(fonts!, "fonts", "fonts.fonts");
        var fontMaterials = RequiredObject(fonts!, "materials", "fonts.materials");
        foreach (var (path, value) in fontTexts)
        {
            var binding = value as PyObject ?? throw new InvalidDataException($"fonts.texts.{path} must be an object binding");
            foreach (var key in new[] { "class", "enabled", "fontAsset", "material", "localized", "m_fontSize", "m_text" })
                Require(binding.ContainsKey(key), $"fonts.texts.{path} lacks {key}");
            var fontAsset = binding.Get("fontAsset") as string;
            var material = binding.Get("material") as string;
            Require(fontAsset is { Length: > 0 } && fontAssets.ContainsKey(fontAsset),
                $"fonts.texts.{path} references a missing font asset");
            Require(material is { Length: > 0 } && fontMaterials.ContainsKey(material),
                $"fonts.texts.{path} references a missing font material");
            Require(binding.Get("localized") is PyObject localized && localized.ContainsKey("fontAsset") &&
                localized.ContainsKey("material") && localized.ContainsKey("lineSpacing"),
                $"fonts.texts.{path} has an invalid localized binding");
        }
        var mode = RequiredInteger(language!, "mode", "language.mode");
        Require(mode is >= 0 and <= 4, $"language.mode {mode} is invalid");
    }

    static (long Mode, string Field) Language(string locale)
    {
        var index = Array.FindIndex(Languages, item => item.Locale == locale);
        Require(index >= 0, $"invalid story locale {locale}");
        var language = Languages[index];
        return (language.Mode, language.Field);
    }

    static string[] UniqueSafePaths(IEnumerable<string>? values, string label)
    {
        Require(values != null, $"{label}s are required");
        var result = new List<string>();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var value in values!)
        {
            var path = SafePath(value, label);
            Require(seen.Add(path), $"duplicate {label} {path}");
            result.Add(path);
        }
        Require(result.Count > 0, $"{label}s are empty");
        return result.Order(StringComparer.Ordinal).ToArray();
    }

    static string[] UniqueWindowNames(IEnumerable<string>? values)
    {
        Require(values != null, "talk window names are required");
        var result = new List<string>();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var value in values!)
        {
            var name = ValidateWindowName(value, "talk window name");
            Require(seen.Add(name), $"duplicate talk window {name}");
            result.Add(name);
        }
        return result.Order(StringComparer.Ordinal).ToArray();
    }

    static string ValidateWindowName(string name, string label)
    {
        Require(!string.IsNullOrEmpty(name) && !name.Contains('/'), $"invalid {label} {name}");
        return SafePath(name, label);
    }

    static List<PyObject> PrefabNodes(PyObject prefab, string label, string? expectedRoot)
    {
        Require(prefab != null, $"{label} is required");
        var list = RequiredList(prefab!, "nodes", $"{label}.nodes");
        Require(list.Count > 0, $"{label}.nodes is empty");
        var result = new List<PyObject>(list.Count);
        var paths = new HashSet<string>(StringComparer.Ordinal);
        foreach (var item in list)
        {
            Require(item is PyObject, $"{label}.nodes contains a non-object");
            var node = (PyObject)item!;
            var path = RequiredString(node, "path", $"{label} node path");
            SafePath(path, $"{label} node path");
            Require(paths.Add(path), $"duplicate {label} node path {path}");
            result.Add(node);
        }
        if (expectedRoot != null)
        {
            var roots = result.Where(node => NodePath(node) == expectedRoot).ToList();
            Require(roots.Count == 1, $"{label} root node {expectedRoot} must be unique");
            foreach (var node in result)
                Require(NodePath(node) == expectedRoot || NodePath(node).StartsWith(expectedRoot + "/", StringComparison.Ordinal),
                    $"{label} node {NodePath(node)} is outside root {expectedRoot}");
        }
        return result;
    }

    static void AddNode(Dictionary<string, PyObject> nodes, List<string> order, PyObject node, string path)
    {
        Require(nodes.TryAdd(path, node), $"duplicate aggregated ui node path {path}");
        order.Add(path);
    }

    static PyObject MergeTables(IEnumerable<(string Name, PyObject Prefab)> prefabs, string field)
    {
        var output = new PyObject();
        foreach (var (name, prefab) in prefabs.OrderBy(pair => pair.Name, StringComparer.Ordinal))
        {
            if (!prefab.TryGetValue(field, out var value)) continue;
            Require(value is PyObject, $"{name}.{field} must be an object");
            foreach (var (key, item) in ((PyObject)value!).OrderBy(pair => pair.Key, StringComparer.Ordinal))
            {
                Require(!string.IsNullOrEmpty(key) && !key.Any(char.IsControl), $"invalid {field} key {key}");
                var copy = Clone(item);
                if (output.TryGetValue(key, out var existing))
                    Require(PyJson.Dumps(existing) == PyJson.Dumps(copy), $"conflicting {field} entry {key}");
                else output[key] = copy;
            }
        }
        return SortObject(output);
    }

    static object? OptionalValue(PyObject? source, string key)
    {
        if (source == null || !source.TryGetValue(key, out var value)) return null;
        return Clone(value);
    }

    static PyObject? OptionalObject(PyObject? source, string key)
    {
        if (source == null || !source.TryGetValue(key, out var value)) return null;
        Require(value is PyObject, $"{key} must be an object");
        return CloneObject((PyObject)value!);
    }

    static List<object?> CloneArray(object? value, string label)
    {
        Require(value is IList, $"{label} must be an array");
        return ((IList)value!).Cast<object?>().Select(Clone).ToList();
    }

    static List<PyObject> RequiredNodes(PyObject parent, string label)
    {
        var list = RequiredList(parent, "nodes", label);
        Require(list.Count > 0, $"{label} is empty");
        var result = new List<PyObject>(list.Count);
        var paths = new HashSet<string>(StringComparer.Ordinal);
        foreach (var value in list)
        {
            Require(value is PyObject, $"{label} contains a non-object");
            var node = (PyObject)value!;
            var path = NodePath(node);
            SafePath(path, $"{label} node path");
            Require(paths.Add(path), $"duplicate {label} node {path}");
            result.Add(node);
        }
        return result;
    }

    static string NodePath(PyObject node)
    {
        if (node.Get("path") is string path && path.Length > 0) return path;
        if (node.Get("name") is string name && name.Length > 0) return name;
        throw new InvalidDataException("UI node has no path");
    }

    static string NodeLabel(PyObject node) => node.Get("path") as string ?? node.Get("name") as string ?? "";

    static bool HasCameraComponent(PyObject node)
    {
        var list = RequiredList(node, "components", $"{NodeLabel(node)}.components");
        return list.Cast<object?>().Any(value => value is PyObject component && component.Get("type") as string == "Camera");
    }

    static PyObject RequiredObject(PyObject parent, string key, string label)
    {
        Require(parent.TryGetValue(key, out var value), $"{label} is missing");
        Require(value is PyObject, $"{label} must be a PyObject");
        return (PyObject)value!;
    }

    static string RequiredString(PyObject parent, string key, string label)
    {
        if (!parent.TryGetValue(key, out var value)) throw new InvalidDataException($"{label} is missing");
        if (value is not string text) throw new InvalidDataException($"{label} must be a string");
        return text;
    }

    static long RequiredInteger(PyObject parent, string key, string label)
    {
        Require(parent.TryGetValue(key, out var value), $"{label} is missing");
        return value switch
        {
            long number => number,
            int number => number,
            short number => number,
            byte number => number,
            ulong number when number <= long.MaxValue => (long)number,
            uint number => number,
            ushort number => number,
            _ => throw new InvalidDataException($"{label} must be an integer"),
        };
    }

    static IList RequiredList(PyObject parent, string key, string label)
    {
        Require(parent.TryGetValue(key, out var value), $"{label} is missing");
        Require(value is IList, $"{label} must be an array");
        return (IList)value!;
    }

    static string SafePath(string? path, string label)
    {
        Require(path != null, $"{label} is missing");
        try { return AdvStory.RequirePath(path!); }
        catch (InvalidDataException error) { throw new InvalidDataException($"{label}: {error.Message}", error); }
    }

    static void CollectScalars(object? value, HashSet<int> output)
    {
        switch (value)
        {
            case string text:
                for (var i = 0; i < text.Length; i++)
                {
                    var current = text[i];
                    if (char.IsHighSurrogate(current))
                    {
                        Require(i + 1 < text.Length && char.IsLowSurrogate(text[i + 1]), "story font text contains an unpaired surrogate");
                        output.Add(char.ConvertToUtf32(current, text[++i]));
                    }
                    else
                    {
                        Require(!char.IsLowSurrogate(current), "story font text contains an unpaired surrogate");
                        output.Add(current);
                    }
                }
                break;
            case PyObject obj:
                foreach (var (_, child) in obj) CollectScalars(child, output);
                break;
            case IList list:
                foreach (var child in list.Cast<object?>()) CollectScalars(child, output);
                break;
        }
    }

    static PyObject CloneObject(PyObject source) => (PyObject)Clone(source)!;

    static PyObject SortObject(PyObject source)
    {
        var output = new PyObject();
        foreach (var (key, value) in source.OrderBy(pair => pair.Key, StringComparer.Ordinal)) output[key] = Clone(value);
        return output;
    }

    static object? Clone(object? value) => value switch
    {
        PyObject obj => SortObject(obj),
        byte[] bytes => bytes.Select(item => (object?)(long)item).ToArray(),
        IList list => list.Cast<object?>().Select(Clone).ToArray(),
        _ => value,
    };

    static void Require(bool condition, string message)
    {
        if (!condition) throw new InvalidDataException(message);
    }
}
