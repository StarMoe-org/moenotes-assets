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
    static readonly Dictionary<string, (string Output, string[] Fields)> UiViews = new(StringComparer.Ordinal)
    {
        ["AdvVideoView"] = ("videoView", ["_video", "_maskArea", "_curtainCanvasGroup", "_videoCanvasGroup"]),
        ["AdvStillView"] = ("stillView", ["_overlay", "_background", "_target"]),
        ["AdvFrameView"] = ("frameView", []),
        ["AdvFlashView"] = ("flashView", ["_flash"]),
        ["AdvSubtitlesView"] = ("subtitlesView", ["_subtitles", "_subtitlesText"]),
        ["AdvFrontScreenView"] = ("frontScreenView", ["_nextButton", "_nextIndicator", "_cancelFullScreenButton", "_uiContainer"]),
        ["AdvTalkLogView"] = ("talkLogView", []),
        ["AdvChoiceView"] = ("choiceView", []),
        ["AdvChatView"] = ("chatView", []),
    };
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
            Require(advScene.Get("shaders") is PyObject,
                "EmbScene/Adv lacks real exported shader data");
            shaderDocument = CloneObject((PyObject)advScene.Get("shaders")!);
            shaderDocument["index"] = index;
            shaderDocument["cameraRenderers"] = renderers.Cast<object?>().ToList();
            if (advScene.Get("postTextures") is PyObject exportedPostTextures)
            {
                postTextures = CloneObject(exportedPostTextures);
                Require(renderers.All(postTextures.ContainsKey), "EmbScene/Adv postTextures omit a camera renderer");
            }
            else
            {
                // StorySession defaults film grain to disabled; no film-grain texture is sampled unless a caller opts in.
                // Do not manufacture textures when the pinned APK/scene exporter did not export them.
                Require(renderers.All(postTextures.ContainsKey), "Story postTextures lack a camera renderer entry");
            }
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
        string shaderIndex, string[] talkWindowNames, PyObject? dotweenSettings = null, bool hasBuiltInUiDefaultShader = false,
        PyObject? chatWidgetPrefab = null, PyObject? chatStatusTexts = null,
        IReadOnlyDictionary<string, PyObject>? auxiliaryPrefabs = null,
        IReadOnlyDictionary<string, PyObject>? framePrefabs = null, IReadOnlyDictionary<string, PyObject>? transitionAssets = null)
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
            // Unity allows duplicate sibling names (e.g. decorative separators); StoryUI addresses nodes by path.
            if (aggregate.ContainsKey(path)) continue;
            AddNode(aggregate, order, ProjectUiNode(CloneObject(node)), path);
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
                windowNodes.Add((rebased, ProjectUiNode(copy)));
            }
        }
        var seen = new HashSet<string>(order, StringComparer.Ordinal);
        foreach (var (path, _) in windowNodes)
            Require(seen.Add(path), $"duplicate aggregated ui node path {path}");
        order.InsertRange(talkViewIndex + 1, windowNodes.Select(item => item.Path));
        foreach (var (path, node) in windowNodes) aggregate.Add(path, node);

        var chatWidgetNodes = chatWidgetPrefab == null ? [] : ProjectChatWidgetNodes(chatWidgetPrefab);
        var allPrefabs = new List<(string Name, PyObject Prefab)> { ("widget", widget!), ("default", defaultTalkWindow!) };
        allPrefabs.AddRange(talkWindows!.OrderBy(pair => pair.Key, StringComparer.Ordinal)
            .Select(pair => (pair.Key, pair.Value)));
        if (uiManager != null) allPrefabs.Add(("uiManager", uiManager!));
        var auxiliaryNodes = new List<PyObject>();
        var chatTextStyles = new PyObject();
        foreach (var (windowName, prefab) in (auxiliaryPrefabs ?? new Dictionary<string, PyObject>())
                     .OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            SafePath(windowName, "chat window name");
            var projectedNodes = AuxiliaryTextNodes(prefab, $"ui chat window {windowName}").ToArray();
            auxiliaryNodes.AddRange(projectedNodes);
            var textNodes = new PyObject();
            foreach (var node in projectedNodes.Where(node => node.Get("textMeshPro") is PyObject))
            {
                var textPath = NodePath(node);
                textNodes[textPath] = new PyObject
                {
                    ["textMeshPro"] = node["textMeshPro"],
                    ["textStyle"] = node["textStyle"],
                    ["behaviours"] = node.Get("behaviours"),
                    ["path"] = textPath,
                };
            }
            chatTextStyles[windowName] = textNodes;
        }
        if (framePrefabs != null)
            foreach (var (frameName, prefab) in framePrefabs.OrderBy(pair => pair.Key, StringComparer.Ordinal))
            {
                SafePath(frameName, "frame name");
                auxiliaryNodes.AddRange(AuxiliaryTextNodes(prefab, $"frame {frameName}"));
            }
        if (chatWidgetPrefab != null) allPrefabs.Add(("chatWidget", chatWidgetPrefab));

        var tables = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var table in ResourceTables)
            tables[table] = table is "sprites" or "textures" or "materials" or "materialKeywords"
                ? new PyObject() : MergeTables(allPrefabs, table);
        var uiNodesInOrder = order.Select(path => aggregate[path]).ToArray();
        var resourceNodes = uiNodesInOrder.Concat(chatWidgetNodes).Concat(auxiliaryNodes).ToArray();
        var needsDefaultUiMaterial = resourceNodes.Any(node =>
            node.Get("image") is PyObject image && image.Get("material") is null ||
            node.Get("rawImage") is PyObject raw && raw.Get("material") is null);
        if (needsDefaultUiMaterial)
        {
            Require(hasBuiltInUiDefaultShader,
                "Story UI uses Default UI Material but the pinned APK did not provide its real UI/Default shader");
            AddResource(tables["materials"], "Default UI Material", new PyObject
            {
                ["material"] = "Default UI Material",
                ["shader"] = new PyObject { ["shader"] = "UI/Default" },
                ["keywords"] = new List<object?>(),
                ["textures"] = new PyObject(),
                ["floats"] = new PyObject(),
                ["ints"] = new PyObject(),
                ["colors"] = new PyObject(),
            }, "materials");
            AddResource(tables["materialKeywords"], "Default UI Material", new List<object?>(), "materialKeywords");
        }
        ProjectUiResources(resourceNodes, tables);
        if (transitionAssets != null)
            foreach (var (address, asset) in transitionAssets.OrderBy(pair => pair.Key, StringComparer.Ordinal))
            {
                SafePath(address, "story transition");
                Require(asset.Get("asset") as string == "RuleTransitionSettings" && asset.ContainsKey("_gradient"),
                    $"Invalid RuleTransitionSettings {address}");
                var curve = RequiredObject(asset, "_easingCurve", $"{address} easing curve");
                var keys = RequiredList(curve, "m_Curve", $"{address} easing keys");
                Require(keys.Count > 0 && keys.Cast<object?>().All(k => k is PyObject point && point.Get("weightedMode") is 0L or 0),
                    $"Invalid or unsupported weighted transition {address}");
                var texture = RequiredObject(asset, "_texture", $"{address} transition texture");
                var path = RequiredString(texture, "texture", $"{address} transition texture path");
                Require(texture.Get("mipCount") is 1 or 1L, $"Invalid mip count for transition {address}");
                AddResource(tables["textures"], path, TextureRecord(texture, path, ReferenceName(texture, "transition texture")), "textures");
                AddResource(tables["transitions"], address, asset, "transitions");
            }
        var frontCanvas = aggregate["UIAdvWidget/FrontCanvas"];
        Require(frontCanvas.Get("canvas") is PyObject && frontCanvas.Get("canvasScaler") is PyObject,
            "FrontCanvas is missing its real Canvas or CanvasScaler component");
        Require(aggregate["UIAdvWidget/AdvLetterBoxCanvas"].Get("canvas") is PyObject,
            "AdvLetterBoxCanvas is missing its real Canvas component");

        var frontCanvasOrder = widget!.TryGetValue("frontCanvasOrder", out var suppliedOrder)
            ? CloneArray(suppliedOrder, "ui frontCanvasOrder")
            : widgetNodes
                .Where(node => NodePath(node).StartsWith("UIAdvWidget/FrontCanvas/", StringComparison.Ordinal) &&
                    NodePath(node).Count(c => c == '/') == 2)
                .Select(node => node.Get("name") as string ?? NodePath(node)["UIAdvWidget/FrontCanvas/".Length..])
                .Distinct(StringComparer.Ordinal)
                .Cast<object?>()
                .ToList();

        var widgetRecord = OptionalObject(widget, "widget") ?? ProjectWidgetRecord(widget, aggregate);
        var dotween = OptionalObject(uiManager, "dotween") ?? OptionalObject(widget, "dotween") ?? dotweenSettings;
        Require(dotween?.Get("defaultEaseType") is long or int, "Story UI requires real Resources/DOTweenSettings.defaultEaseType");
        var videoCamera = OptionalValue(widget, "videoAndStillCamera") ?? ProjectReferencedCamera(widget, aggregate, "_videoAndStillCamera");
        var uiCamera = OptionalValue(uiManager, "uiCamera") ?? ProjectUiManagerCamera(uiManager
            ?? throw new InvalidDataException("Story UI requires a UIManager camera"));
        var screenImage = OptionalValue(widget, "videoAndStillScreenImage") ?? ProjectReferencePath(widget, "_videoAndStillScreenImage");
        var letterBoxSprite = OptionalValue(widget, "letterBoxSprite") ?? ProjectLetterboxSprite(widget, aggregate);
        var dialogs = OptionalObject(uiManager, "dialogs") ?? OptionalObject(widget, "dialogs");
        var chatWidgetRecord = chatWidgetPrefab != null ? ProjectChatWidgetRecord(chatWidgetNodes)
            : OptionalObject(uiManager, "chatWidget") ?? OptionalObject(widget, "chatWidget");
        foreach (var path in order)
        {
            var projected = new PyObject();
            foreach (var (key, value) in aggregate[path])
                if (key != "components") projected[key] = value;
            aggregate[path] = projected;
        }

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
            ["chatWidget"] = chatWidgetRecord,
            ["chatTexts"] = chatTextStyles,
            ["chatStatusTexts"] = chatStatusTexts == null ? new PyObject() : Clone(chatStatusTexts),
            ["dialogs"] = dialogs,
            ["frontCanvasOrder"] = frontCanvasOrder,
        };
    }

    static List<PyObject> ProjectChatWidgetNodes(PyObject prefab)
    {
        const string canvasPath = "UIAdvChatWidget/ChatCanvas";
        const string viewPath = "UIAdvChatWidget/ChatCanvas/AdvChatView";
        const string targetPath = "UIAdvChatWidget/ChatCanvas/AdvChatView/Target";
        var source = PrefabNodes(prefab, "UIAdvChatWidget", null);
        var byPath = source.ToDictionary(NodePath, StringComparer.Ordinal);
        var output = new List<PyObject>(3);
        foreach (var path in new[] { canvasPath, viewPath, targetPath })
        {
            Require(byPath.TryGetValue(path, out var node), $"UIAdvChatWidget is missing real node {path}");
            output.Add(ProjectUiNode(CloneObject(node!)));
        }
        return output;
    }

    static PyObject ProjectChatWidgetRecord(IReadOnlyList<PyObject> nodes)
    {
        const string canvasPath = "UIAdvChatWidget/ChatCanvas";
        const string viewPath = "UIAdvChatWidget/ChatCanvas/AdvChatView";
        const string targetPath = "UIAdvChatWidget/ChatCanvas/AdvChatView/Target";
        var byPath = nodes.ToDictionary(NodePath, StringComparer.Ordinal);
        var canvas = RequiredObject(byPath[canvasPath], "canvas", $"{canvasPath}.canvas");
        var scaler = RequiredObject(byPath[canvasPath], "canvasScaler", $"{canvasPath}.canvasScaler");
        Require(canvas.Get("m_Enabled") is true && RequiredInteger(canvas, "m_RenderMode", $"{canvasPath}.m_RenderMode") == 1 &&
            canvas.Get("m_PixelPerfect") is false && canvas.Get("m_OverrideSorting") is false,
            "ChatCanvas is not the real Screen Space - Camera Canvas mode");
        Require(scaler.Get("m_Enabled") is true && RequiredInteger(scaler, "m_UiScaleMode", $"{canvasPath}.m_UiScaleMode") == 1 &&
            RequiredInteger(scaler, "m_ScreenMatchMode", $"{canvasPath}.m_ScreenMatchMode") == 1,
            "ChatCanvas is not the real ScaleWithScreenSize / Expand CanvasScaler mode");
        var view = RequiredObject(byPath[viewPath], "chatView", $"{viewPath}.chatView");
        var target = RequiredString(view, "_windowParentRect", $"{viewPath} AdvChatView._windowParentRect");
        Require(target == targetPath && byPath[target].Get("rect") is PyObject,
            "ChatCanvas AdvChatView target is not the real Target RectTransform");
        Require(target[..target.LastIndexOf('/')] == viewPath,
            "ChatCanvas Target is not a direct child of AdvChatView");
        var records = new List<object?>(nodes.Count);
        foreach (var node in nodes)
        {
            var record = new PyObject();
            foreach (var (key, value) in node)
                if (key != "components") record[key] = Clone(value);
            records.Add(record);
        }
        return new PyObject { ["nodes"] = records };
    }

    static PyObject ProjectWidgetRecord(PyObject widget, IReadOnlyDictionary<string, PyObject> aggregate)
    {
        var fields = FindBehaviourFields(widget, "UIAdvWidget");
        var canvasSortOrder = RequiredInteger(fields, "_canvasSortOrder", "UIAdvWidget._canvasSortOrder");
        var canvases = RequiredList(fields, "_canvases", "UIAdvWidget._canvases");
        Require(canvases.Count > 0, "UIAdvWidget._canvases is empty");
        var rows = new List<object?>();
        var seen = new HashSet<string>(StringComparer.Ordinal);
        foreach (var value in canvases)
        {
            var reference = value as PyObject ?? throw new InvalidDataException("UIAdvWidget._canvases has an invalid GameObject PPtr");
            var path = RequiredString(reference, "gameObject", "UIAdvWidget canvas GameObject reference");
            SafePath(path, "UIAdvWidget canvas GameObject path");
            Require(seen.Add(path), $"UIAdvWidget._canvases has a duplicate canvas node {path}");
            Require(aggregate.TryGetValue(path, out var node), $"UIAdvWidget._canvases references an absent Canvas node {path}");
            var canvas = node!.Get("canvas") as PyObject
                ?? throw new InvalidDataException($"UIAdvWidget._canvases references a node without a Canvas component {path}");
            rows.Add(new PyObject { ["path"] = path, ["sortingOrder"] = RequiredInteger(canvas, "m_SortingOrder", $"Canvas {path} sorting order") });
        }
        return new PyObject { ["canvasSortOrder"] = canvasSortOrder, ["canvases"] = rows };
    }

    static PyObject FindBehaviourFields(PyObject prefab, string className)
    {
        var nodes = RequiredList(prefab, "nodes", $"{className} prefab nodes");
        var matches = new List<PyObject>();
        foreach (var value in nodes)
        {
            var node = value as PyObject ?? throw new InvalidDataException($"{className} prefab has an invalid node");
            foreach (var componentValue in RequiredList(node, "components", $"{NodePath(node)} components"))
            {
                var component = componentValue as PyObject;
                if (component?.Get("type") as string != "MonoBehaviour") continue;
                if ((component.Get("class") as string)?.Split('.').Last() != className) continue;
                matches.Add(component.Get("fields") as PyObject ?? throw new InvalidDataException($"{className} has no serialized fields"));
            }
        }
        Require(matches.Count == 1, $"{className}: expected one real component, found {matches.Count}");
        return matches[0];
    }

    static string ProjectReferencePath(PyObject prefab, string fieldName)
    {
        var fields = FindBehaviourFields(prefab, "UIAdvWidget");
        var value = fields.Get(fieldName) as PyObject ?? throw new InvalidDataException($"UIAdvWidget.{fieldName} is missing");
        var path = value.Get("gameObject") as string ?? throw new InvalidDataException($"UIAdvWidget.{fieldName} has no real node path");
        return SafePath(path, $"UIAdvWidget.{fieldName}");
    }

    static PyObject ProjectReferencedCamera(PyObject prefab, IReadOnlyDictionary<string, PyObject> nodes, string fieldName)
    {
        var path = ProjectReferencePath(prefab, fieldName);
        Require(nodes.TryGetValue(path, out var node), $"Camera reference points to an absent node {path}");
        return ProjectCameraNode(node!, path);
    }

    static PyObject ProjectUiManagerCamera(PyObject uiManager)
    {
        var managerFields = FindBehaviourFields(uiManager, "UIManager");
        var controllerReference = managerFields.Get("_cameraController") as PyObject
            ?? throw new InvalidDataException("UIManager has no real UICameraController reference");
        var controllerPath = RequiredString(controllerReference, "gameObject", "UIManager UICameraController path");
        SafePath(controllerPath, "UIManager UICameraController path");
        var nodes = RequiredList(uiManager, "nodes", "UIManager prefab nodes");
        var controllerNode = nodes.Cast<object?>().OfType<PyObject>().SingleOrDefault(node => NodePath(node) == controllerPath)
            ?? throw new InvalidDataException($"UIManager UICameraController node is missing: {controllerPath}");
        var controllerComponents = RequiredList(controllerNode, "components", $"{controllerPath} components")
            .Cast<object?>().OfType<PyObject>()
            .Where(component => component.Get("class") is string name && name.Split('.').Last() == "UICameraController").ToArray();
        Require(controllerComponents.Length == 1, $"{controllerPath} requires one UICameraController");
        var fields = controllerComponents[0].Get("fields") as PyObject
            ?? throw new InvalidDataException($"{controllerPath} UICameraController has no fields");
        var cameraRef = fields.Get("_uiCamera") as PyObject ?? throw new InvalidDataException("UICameraController._uiCamera missing");
        var cameraPath = RequiredString(cameraRef, "gameObject", "UICameraController._uiCamera path");
        SafePath(cameraPath, "UICameraController._uiCamera path");
        var dataRef = fields.Get("_uiCameraData") as PyObject ?? throw new InvalidDataException("UICameraController._uiCameraData missing");
        Require((string?)dataRef.Get("gameObject") == cameraPath, "UICameraController Camera and additional data target different nodes");
        var cameraNode = nodes.Cast<object?>().OfType<PyObject>().SingleOrDefault(node => NodePath(node) == cameraPath)
            ?? throw new InvalidDataException($"UIManager camera node is missing: {cameraPath}");
        return ProjectCameraNode(cameraNode, cameraPath);
    }

    static PyObject ProjectCameraNode(PyObject node, string path)
    {
        var components = RequiredList(node, "components", $"{path} components").Cast<object?>().OfType<PyObject>().ToArray();
        var cameras = components.Where(component => component.Get("type") as string == "Camera").ToArray();
        var additional = components.Where(component => component.Get("class") is string name &&
            name.Split('.').Last() == "UniversalAdditionalCameraData").ToArray();
        Require(cameras.Length == 1 && additional.Length == 1, $"{path} requires one Camera and UniversalAdditionalCameraData");
        static PyObject Select(PyObject fields, string[] keys, string label)
        {
            var output = new PyObject();
            foreach (var key in keys) output[key] = Clone(Required(fields, key, label));
            return output;
        }
        var cameraFields = Select(cameras[0], ["m_Enabled", "m_ClearFlags", "m_BackGroundColor", "m_NormalizedViewPortRect",
            "near clip plane", "far clip plane", "field of view", "orthographic", "orthographic size", "m_Depth",
            "m_CullingMask", "m_HDR", "m_AllowMSAA"], $"Camera {path}");
        var dataFields = Select(additional[0].Get("fields") as PyObject ?? throw new InvalidDataException($"{path} additional camera data has no fields"),
            ["m_RenderPostProcessing", "m_VolumeLayerMask", "m_RendererIndex", "m_Antialiasing", "m_AntialiasingQuality",
             "m_RenderShadows", "m_RequiresDepthTextureOption", "m_RequiresOpaqueTextureOption", "m_CameraType",
             "m_VolumeFrameworkUpdateModeOption", "m_Dithering", "m_StopNaN"], $"Additional camera data {path}");
        return new PyObject
        {
            ["path"] = path,
            ["active"] = node.Get("active"),
            ["camera"] = cameraFields,
            ["additionalCameraData"] = dataFields
        };
    }

    static string? ProjectLetterboxSprite(PyObject widget, IReadOnlyDictionary<string, PyObject> nodes)
    {
        var names = new List<string?>();
        foreach (var path in new[] { "UIAdvWidget/AdvLetterBoxCanvas/TopBand", "UIAdvWidget/AdvLetterBoxCanvas/BottomBand" })
        {
            Require(nodes.TryGetValue(path, out var node) && node!.Get("image") is PyObject, $"Real letterbox Image missing: {path}");
            names.Add(((PyObject)node!["image"]!).Get("sprite") as string);
        }
        if (names.All(name => name == null)) return null;
        Require(names.All(name => !string.IsNullOrWhiteSpace(name)) && names.Distinct(StringComparer.Ordinal).Count() == 1,
            "Letterbox bands do not share one Sprite");
        return names[0];
    }

    static PyObject ProjectDotweenSettings(PyObject settings)
    {
        var output = new PyObject();
        foreach (var key in new[] { "defaultEaseType", "defaultUpdateType", "defaultTimeScaleIndependent", "timeScale",
                     "defaultEaseOvershootOrAmplitude", "defaultEasePeriod" })
            output[key] = Clone(Required(settings, key, "Resources/DOTweenSettings"));
        _ = RequiredInteger(output, "defaultEaseType", "Resources/DOTweenSettings.defaultEaseType");
        return output;
    }

    internal static bool IsTmpText(string? name) => name?.Split('.').Last() is
        "TextMeshProUGUI" or "RubyTextMeshProUGUI" or "RubyEmojiTextMeshProUGUI";

    // Frames/chat canvases have their own draw and animation paths. Only their TMP inputs belong to StoryUI.
    static IEnumerable<PyObject> AuxiliaryTextNodes(PyObject prefab, string label)
    {
        foreach (var source in PrefabNodes(prefab, label, null))
        {
            var components = RequiredList(source, "components", label).Cast<object?>().Select(UnityTree.Obj).ToArray();
            string? Class(PyObject c) => ((c.Get("class") ?? c.Get("type")) as string)?.Split('.').Last();
            if (!components.Any(c => IsTmpText(Class(c)))) continue;
            var selected = components.Where(c => IsTmpText(Class(c)) || Class(c) is "LocalizeText" or "LocalizeKoreanAdjust" or "UIRubyText");
            yield return ProjectUiNode(new PyObject { ["path"] = NodePath(source), ["components"] = selected.Cast<object?>().ToArray() });
        }
    }

    static PyObject TextureRecord(PyObject source, string path, string name)
    {
        SafePath(path, "UI texture PNG path");
        var width = RequiredInteger(source, "width", $"{name} width");
        var height = RequiredInteger(source, "height", $"{name} height");
        Require(width is > 0 and <= 16384 && height is > 0 and <= 16384, $"UI texture {name} has invalid dimensions");
        // UISprite uses texture.name as the key into StoryUI.tex, which is keyed by the logical texture path.
        var record = new PyObject { ["texture"] = path, ["name"] = path, ["width"] = width, ["height"] = height };
        foreach (var field in new[] { "mipCount", "settings" })
            if (source.TryGetValue(field, out var serialized)) record[field] = Clone(serialized);
        return record;
    }
    static PyObject ProjectUiNode(PyObject node)
    {
        var components = RequiredList(node, "components", $"{NodePath(node)}.components");
        var behaviours = new PyObject();
        foreach (var value in components)
        {
            Require(value is PyObject, $"{NodePath(node)} has a non-object component");
            var component = (PyObject)value!;
            var type = RequiredString(component, "type", $"{NodePath(node)} component type");
            var className = component.Get("class") as string;
            var simpleName = (className ?? type).Split('.').Last();
            var fieldName = simpleName switch
            {
                "Canvas" => "canvas",
                "CanvasScaler" => "canvasScaler",
                "CanvasGroup" => "canvasGroup",
                "CanvasRenderer" => "canvasRenderer",
                "Image" => "image",
                "RawImage" => "rawImage",
                "Animator" => "animator",
                "TextMeshProUGUI" or "RubyTextMeshProUGUI" or "RubyEmojiTextMeshProUGUI" => "textMeshPro",
                "HorizontalLayoutGroup" or "VerticalLayoutGroup" => "layoutGroup",
                "ContentSizeFitter" => "contentSizeFitter",
                "LayoutElement" => "layoutElement",
                "AspectRatioFitter" => "aspectRatioFitter",
                "Mask" => "mask",
                "ScrollRect" => "scrollRect",
                _ => null,
            };
            if (fieldName == null && type.StartsWith("UnityEngine.UI.", StringComparison.Ordinal))
                throw new InvalidDataException($"{NodePath(node)} has unsupported Unity UI component {type}");
            if (fieldName == null && (className ?? type).StartsWith("TMPro.", StringComparison.Ordinal))
                throw new InvalidDataException($"{NodePath(node)} has unsupported TMP component {className ?? type}");
            if (fieldName != null)
            {
                Require(component.Get("fields") is PyObject,
                    $"{NodePath(node)} {simpleName} component has no serialized fields");
                Require(!node.ContainsKey(fieldName), $"{NodePath(node)} has duplicate {simpleName} components");
                var fields = CloneObject((PyObject)component.Get("fields")!);
                if (simpleName == "Image") fields = ProjectImage(fields, NodePath(node));
                else if (simpleName == "RawImage") fields = ProjectRawImage(fields, NodePath(node));
                else if (simpleName is "HorizontalLayoutGroup" or "VerticalLayoutGroup")
                {
                    fields["class"] = simpleName;
                }
                else if (simpleName == "Animator" && component.Get("uiAnimator") is PyObject animator)
                    fields = CloneObject(animator);
                else if (fieldName == "textMeshPro")
                {
                    fields["class"] = simpleName;
                    fields["enabled"] = fields.Get("m_Enabled");
                    var fontRef = fields.Get("m_fontAsset") as PyObject;
                    Require(fontRef != null && ReferenceType(fontRef) == "TMP_FontAsset",
                        $"{NodePath(node)} has no real TMP_FontAsset reference");
                    node["textStyle"] = new PyObject { ["fontRole"] = "role_" + ReferenceName(fontRef!, "TMP_FontAsset") };
                }
                node[fieldName] = fields;
            }

            if (type == "MonoBehaviour")
            {
                Require(!string.IsNullOrWhiteSpace(className),
                    $"{NodePath(node)} MonoBehaviour has no real class name");
                Require(component.Get("fields") is PyObject,
                    $"{NodePath(node)} {className} behaviour has no serialized fields");
                var sourceFields = (PyObject)component.Get("fields")!;
                var projectedFields = ProjectUiReferences(sourceFields, $"{NodePath(node)} {className}");
                var projected = new PyObject { ["class"] = className };
                foreach (var (key, item) in projectedFields) projected[key] = Clone(item);
                if (simpleName is "TalkWindow" or "UIAdvTalkWindow" or "UITypingTalkWindow")
                {
                    if (!node.ContainsKey("talkWindow")) node["talkWindow"] = CloneObject(projected);
                }
                if (UiViews.TryGetValue(simpleName, out var viewSpec))
                {
                    var enabled = sourceFields.Get("m_Enabled");
                    Require(enabled is bool, $"{NodePath(node)} {className} lacks a serialized enabled flag");
                    var view = new PyObject { ["enabled"] = enabled };
                    if (viewSpec.Fields.Length == 0)
                    {
                        foreach (var (key, item) in projectedFields)
                            if (key is not ("m_GameObject" or "m_Script" or "m_Enabled")) view[key] = Clone(item);
                    }
                    else foreach (var field in viewSpec.Fields)
                    {
                        var projectedValue = projectedFields.Get(field);
                        Require(projectedValue != null || sourceFields.Get(field) == null,
                            $"{NodePath(node)} {className} has an invalid {field} reference");
                        view[field] = Clone(projectedValue);
                    }
                    Require(!node.ContainsKey(viewSpec.Output), $"{NodePath(node)} has duplicate {viewSpec.Output} component");
                    node[viewSpec.Output] = view;
                }
                if (simpleName == "UIAdvRuleTransitionView")
                {
                    var material = projectedFields.Get("_material") as string;
                    Require(!string.IsNullOrWhiteSpace(material), $"{NodePath(node)} UIAdvRuleTransitionView has no real material");
                    node["ruleTransition"] = new PyObject { ["material"] = material };
                }
                if (!behaviours.TryGetValue(simpleName, out var behaviourList)) behaviours[simpleName] = behaviourList = new List<object?>();
                ((List<object?>)behaviourList!).Add(projected);
            }
        }
        if (behaviours.Count > 0) node["behaviours"] = behaviours;
        return node;
    }

    static PyObject ProjectUiReferences(PyObject source, string label)
    {
        object? Visit(object? value, string field)
        {
            if (value is PyObject obj)
            {
                if (obj.Get("$ref") is PyObject pointer)
                {
                    if (obj.Get("gameObject") is string gameObject) return SafePath(gameObject, $"{label}.{field} gameObject reference");
                    if (obj.Get("transform") is string transform) return SafePath(transform, $"{label}.{field} transform reference");
                    var type = pointer.Get("type") as string ?? "";
                    var name = pointer.Get("name") as string;
                    if (type.Split('.').Last() is "Sprite" or "Material" or "Texture2D" or "AnimatorController" or
                        "AnimatorOverrideController" or "RuntimeAnimatorController" or "AnimationClip" or "TMP_FontAsset")
                        return name is { Length: > 0 } ? name : throw new InvalidDataException($"{label}.{field} asset reference has no real name");
                    if (type.Split('.').Last() == "Shader")
                    {
                        var shaderName = obj.Get("shader") as string ?? name;
                        return shaderName is { Length: > 0 } ? shaderName : throw new InvalidDataException($"{label}.{field} shader reference has no real name");
                    }
                    if (type.Split('.').Last() == "MonoBehaviour" && obj.Get("script") is string script &&
                        script.Length > 0 && name is { Length: > 0 })
                        return name;
                    throw new InvalidDataException($"{label}.{field} has an unresolved UI PPtr of type {type}");
                }
                var output = new PyObject();
                foreach (var (key, child) in obj)
                {
                    if (key is "m_GameObject" or "m_Script") continue;
                    output[key] = Visit(child, field + "." + key);
                }
                return output;
            }
            if (value is IList list) return list.Cast<object?>().Select(child => Visit(child, field)).ToList();
            return value;
        }
        return (PyObject)Visit(source, label)!;
    }

    static PyObject ProjectImage(PyObject fields, string nodePath)
    {
        var output = CloneObject(fields);
        var sprite = fields.Get("m_Sprite");
        if (sprite == null) output["sprite"] = null;
        else
        {
            Require(ReferenceType(sprite) == "Sprite", $"{nodePath} Image m_Sprite is not a real Sprite PPtr");
            output["sprite"] = ReferenceName((PyObject)sprite!, "Sprite");
        }
        var material = fields.Get("m_Material");
        if (material == null) output["material"] = null;
        else
        {
            Require(ReferenceType(material) == "Material", $"{nodePath} Image m_Material is not a real Material PPtr");
            output["material"] = RequiredString((PyObject)material!, "material", $"{nodePath} Image material name");
        }
        foreach (var key in new[] { "m_Enabled", "m_Color", "m_Type", "m_PreserveAspect", "m_FillCenter", "m_FillMethod",
                     "m_FillAmount", "m_UseSpriteMesh", "m_PixelsPerUnitMultiplier", "m_Maskable" })
            Require(output.ContainsKey(key), $"{nodePath} Image is missing serialized {key}");
        return output;
    }

    static PyObject ProjectRawImage(PyObject fields, string nodePath)
    {
        var output = CloneObject(fields);
        var texture = fields.Get("m_Texture");
        if (texture == null) output["texture"] = null;
        else
        {
            Require(ReferenceType(texture) == "Texture2D", $"{nodePath} RawImage m_Texture is not a real Texture2D PPtr");
            output["texture"] = RequiredString((PyObject)texture!, "texture", $"{nodePath} RawImage texture path");
        }
        var material = fields.Get("m_Material");
        if (material == null) output["material"] = null;
        else
        {
            Require(ReferenceType(material) == "Material", $"{nodePath} RawImage m_Material is not a real Material PPtr");
            output["material"] = RequiredString((PyObject)material!, "material", $"{nodePath} RawImage material name");
        }
        foreach (var key in new[] { "m_Enabled", "m_Color", "m_UVRect", "m_RaycastTarget", "m_Maskable" })
            Require(output.ContainsKey(key), $"{nodePath} RawImage is missing serialized {key}");
        return output;
    }

    static void ProjectUiResources(IEnumerable<PyObject> nodes, Dictionary<string, PyObject> tables)
    {
        foreach (var node in nodes)
        {
            var components = RequiredList(node, "components", $"{NodePath(node)}.components");
            foreach (var value in components)
            {
                var component = value as PyObject ?? throw new InvalidDataException($"{NodePath(node)} has a non-object component");
                if (component.Get("fields") is PyObject fields)
                {
                    if (fields.TryGetValue("m_Sprite", out var sprite) && sprite != null)
                        Require(ReferenceType(sprite) == "Sprite", $"{NodePath(node)} m_Sprite is not a real Sprite PPtr");
                    if (fields.TryGetValue("m_Material", out var material) && material != null)
                        Require(ReferenceType(material) == "Material", $"{NodePath(node)} m_Material is not a real Material PPtr");
                    if (fields.TryGetValue("m_Texture", out var texture) && texture != null)
                        Require(ReferenceType(texture) == "Texture2D", $"{NodePath(node)} m_Texture is not a real Texture2D PPtr");
                    Visit(component.Get("fields"), NodePath(node));
                }
            }
            if (node.Get("image") is PyObject image)
            {
                var nodePath = NodePath(node);
                var materialName = image.Get("material") as string ?? "Default UI Material";
                Require(tables["materials"].ContainsKey(materialName),
                    $"{nodePath} Image material {materialName} is not in the closed material/shader table");
                if (image.Get("sprite") is string spriteName)
                {
                    Require(tables["sprites"].ContainsKey(spriteName),
                        $"{nodePath} Image sprite {spriteName} is not in the closed Sprite table");
                    var sprite = (PyObject)tables["sprites"][spriteName]!;
                    var border = (PyObject)sprite["border"]!;
                    var trimmed = ((PyObject)sprite["textureRectOffset"]!).Any(pair => RequiredFiniteNumber((PyObject)sprite["textureRectOffset"]!, pair.Key, $"{nodePath} sprite offset") != 0) ||
                        RequiredFiniteNumber((PyObject)sprite["textureRect"]!, "width", $"{nodePath} sprite texture width") != RequiredFiniteNumber((PyObject)sprite["rect"]!, "width", $"{nodePath} sprite width") ||
                        RequiredFiniteNumber((PyObject)sprite["textureRect"]!, "height", $"{nodePath} sprite texture height") != RequiredFiniteNumber((PyObject)sprite["rect"]!, "height", $"{nodePath} sprite height");
                    Require(!UnityTree.Truthy(image.Get("m_UseSpriteMesh")), $"{nodePath} Image uses unsupported SpriteMesh rendering");
                    var imageType = RequiredInteger(image, "m_Type", $"{nodePath} Image type");
                    Require(imageType is 0 or 1 or 3, $"{nodePath} Image type {imageType} is not supported");
                    var hasBorder = new[] { "x", "y", "z", "w" }.Any(key => RequiredFiniteNumber(border, key, $"{nodePath} sprite border") > 0);
                    if (imageType == 1 && hasBorder && trimmed)
                        throw new InvalidDataException($"{nodePath} uses a trimmed sliced Sprite that StoryUI does not implement");
                }
            }
            if (node.Get("rawImage") is PyObject rawImage)
            {
                var nodePath = NodePath(node);
                var materialName = rawImage.Get("material") as string ?? "Default UI Material";
                Require(tables["materials"].ContainsKey(materialName),
                    $"{nodePath} RawImage material {materialName} is not in the closed material/shader table");
                if (rawImage.Get("texture") is string texturePath)
                    Require(tables["textures"].ContainsKey(texturePath),
                        $"{nodePath} RawImage texture {texturePath} is not in the closed texture table");
            }
        }

        void Visit(object? value, string nodePath)
        {
            if (value is PyObject obj)
            {
                var type = ReferenceType(obj);
                switch (type)
                {
                    case "Sprite": AddSprite(obj); break;
                    case "Material": AddMaterial(obj); break;
                    case "Texture2D": AddTexture(obj); break;
                    case "AnimatorController":
                    case "AnimatorOverrideController":
                    case "RuntimeAnimatorController":
                        {
                            var name = ReferenceName(obj, type);
                            Require(tables["controllers"].Get(name) is PyObject { Count: > 0 },
                                $"{nodePath} references Animator controller {name} without a real projected controller record");
                            return; // Animator clips are validated and scoped by controller in StoryAnimationRecords.
                        }
                    case "AnimationClip":
                        {
                            var name = ReferenceName(obj, type);
                            Require(tables["clips"].Get(name) is PyObject { Count: > 0 },
                                $"{nodePath} references AnimationClip {name} without a real projected clip record");
                            break;
                        }
                }
                foreach (var (_, child) in obj) Visit(child, nodePath);
            }
            else if (value is IList list)
                foreach (var child in list.Cast<object?>()) Visit(child, nodePath);
        }

        void AddSprite(PyObject reference)
        {
            var name = ReferenceName(reference, "Sprite");
            var sprite = RequiredString(reference, "sprite", $"Sprite {name} exported image");
            var texture = RequiredObject(reference, "texture", $"Sprite {name} texture");
            var texturePath = RequiredString(texture, "path", $"Sprite {name} texture path");
            AddResource(tables["textures"], texturePath, TextureRecord(texture, texturePath,
                RequiredString(texture, "name", $"Sprite {name} texture name")), "textures");
            var vectors = new Dictionary<string, string[]>(StringComparer.Ordinal)
            {
                ["rect"] = ["x", "y", "width", "height"],
                ["border"] = ["x", "y", "z", "w"],
                ["pivot"] = ["x", "y"],
                ["textureRect"] = ["x", "y", "width", "height"],
                ["textureRectOffset"] = ["x", "y"],
            };
            foreach (var (field, members) in vectors)
            {
                var vector = RequiredObject(reference, field, $"Sprite {name} {field}");
                foreach (var member in members)
                    _ = RequiredFiniteNumber(vector, member, $"Sprite {name} {field}.{member}");
            }
            Require(RequiredFiniteNumber((PyObject)reference["rect"]!, "width", $"Sprite {name} rect.width") > 0 &&
                RequiredFiniteNumber((PyObject)reference["rect"]!, "height", $"Sprite {name} rect.height") > 0 &&
                RequiredFiniteNumber((PyObject)reference["textureRect"]!, "width", $"Sprite {name} textureRect.width") > 0 &&
                RequiredFiniteNumber((PyObject)reference["textureRect"]!, "height", $"Sprite {name} textureRect.height") > 0,
                $"Sprite {name} has non-positive geometry dimensions");
            var pixelsPerUnit = RequiredFiniteNumber(reference, "pixelsPerUnit", $"Sprite {name} pixelsPerUnit");
            Require(pixelsPerUnit > 0, $"Sprite {name} has invalid pixelsPerUnit");
            var record = new PyObject
            {
                ["sprite"] = sprite,
                ["texture"] = texturePath,
                ["rect"] = Clone(reference["rect"]),
                ["border"] = Clone(reference["border"]),
                ["pixelsPerUnit"] = pixelsPerUnit,
                ["pivot"] = Clone(reference["pivot"]),
                ["textureRect"] = Clone(reference["textureRect"]),
                ["textureRectOffset"] = Clone(reference["textureRectOffset"]),
                ["settingsRaw"] = Clone(reference.Get("settingsRaw")),
            };
            AddResource(tables["sprites"], name, record, "sprites");
        }

        void AddTexture(PyObject reference)
        {
            var path = RequiredString(reference, "texture", "Texture2D exported PNG");
            var name = ReferenceName(reference, "Texture2D");
            AddResource(tables["textures"], path, TextureRecord(reference, path, name), "textures");
        }

        void AddMaterial(PyObject reference)
        {
            var name = RequiredString(reference, "material", "Material PPtr name");
            var fields = RequiredObject(reference, "fields", $"Material {name} serialized record");
            var shaderRef = fields.Get("m_Shader") as PyObject;
            var shaderName = shaderRef?.Get("shader") as string;
            Require(shaderName is { Length: > 0 }, $"Material {name} has no real parsed shader reference");
            var keywords = MaterialKeywords(fields.Get("m_ValidKeywords") ?? fields.Get("m_ShaderKeywords"), name);
            var textures = new PyObject();
            var floats = new PyObject();
            var ints = new PyObject();
            var colors = new PyObject();
            var saved = fields.Get("m_SavedProperties") as PyObject;
            Require(saved != null, $"Material {name} has no serialized saved properties");
            foreach (var property in new[] { "m_TexEnvs", "m_Floats", "m_Ints", "m_Colors" })
                Require(saved!.Get(property) is IList, $"Material {name} has no serialized {property} table");
            ProjectTextureProperties(saved!.Get("m_TexEnvs"), name, textures);
            ProjectScalarProperties(saved.Get("m_Floats"), name, floats);
            ProjectScalarProperties(saved.Get("m_Ints"), name, ints);
            ProjectValueProperties(saved.Get("m_Colors"), name, colors);
            var record = new PyObject
            {
                ["material"] = name,
                ["shader"] = new PyObject { ["shader"] = shaderName },
                ["keywords"] = keywords.Cast<object?>().ToList(),
                ["textures"] = textures,
                ["floats"] = floats,
                ["ints"] = ints,
                ["colors"] = colors,
            };
            AddResource(tables["materials"], name, record, "materials");
            AddResource(tables["materialKeywords"], name, keywords.Cast<object?>().ToList(), "materialKeywords");
        }

        static (string Key, object? Value) PropertyPair(object? item, string materialName, string kind)
        {
            if (item is PyObject row)
            {
                var key = row.Get("first") as string ?? throw new InvalidDataException($"Material {materialName} has unnamed {kind} property");
                Require(row.ContainsKey("second"), $"Material {materialName} property {key} has no value");
                return (key, row["second"]);
            }
            if (item is IList pair && pair.Count == 2)
            {
                var key = pair[0] as string ?? throw new InvalidDataException($"Material {materialName} has unnamed {kind} property");
                return (key, pair[1]);
            }
            throw new InvalidDataException($"Material {materialName} has invalid {kind} property");
        }

        void ProjectTextureProperties(object? value, string materialName, PyObject output)
        {
            if (value is not IList list) return;
            foreach (var item in list.Cast<object?>())
            {
                var (key, rawSetting) = PropertyPair(item, materialName, "texture");
                var setting = rawSetting as PyObject ?? throw new InvalidDataException($"Material {materialName} texture {key} has no serialized value");
                var texture = setting.Get("m_Texture");
                if (texture == null) continue;
                Require(texture is PyObject && ReferenceType(texture) == "Texture2D",
                    $"Material {materialName} texture {key} is not a real Texture2D PPtr");
                AddTexture((PyObject)texture);
                output[key] = new PyObject
                {
                    ["texture"] = RequiredString((PyObject)texture, "texture", $"Material {materialName} texture {key}"),
                    ["scale"] = Clone(setting.Get("m_Scale")),
                    ["offset"] = Clone(setting.Get("m_Offset")),
                };
            }
        }

        void ProjectScalarProperties(object? value, string materialName, PyObject output)
        {
            if (value is not IList list) return;
            foreach (var item in list.Cast<object?>())
            {
                var (key, scalar) = PropertyPair(item, materialName, "scalar");
                output[key] = Clone(scalar);
            }
        }

        void ProjectValueProperties(object? value, string materialName, PyObject output)
        {
            if (value is not IList list) return;
            foreach (var item in list.Cast<object?>())
            {
                var (key, color) = PropertyPair(item, materialName, "color");
                Require(color is PyObject, $"Material {materialName} property {key} has no serialized color");
                output[key] = Clone(color);
            }
        }
    }

    static List<string> MaterialKeywords(object? value, string materialName)
    {
        if (value is string text)
            return text.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries).Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToList();
        if (value is IList list)
            return list.Cast<object?>().Select(item => item as string ?? throw new InvalidDataException($"Material {materialName} has a non-string keyword"))
                .Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToList();
        throw new InvalidDataException($"Material {materialName} has no serialized shader keywords");
    }

    static void AddResource(PyObject table, string key, object? value, string tableName)
    {
        Require(!string.IsNullOrWhiteSpace(key), $"invalid {tableName} resource name");
        if (table.TryGetValue(key, out var existing))
            Require(PyJson.Dumps(Clone(existing)) == PyJson.Dumps(Clone(value)), $"conflicting {tableName} resource entry {key}");
        else table[key] = Clone(value);
    }

    static string? ReferenceType(object? value)
    {
        if (value is not PyObject obj || obj.Get("$ref") is not PyObject pointer || pointer.Get("type") is not string type)
            return null;
        return type.Split('.').Last();
    }

    static string ReferenceName(PyObject reference, string label)
    {
        var pointer = reference.Get("$ref") as PyObject;
        var name = pointer?.Get("name") as string ?? reference.Get("name") as string;
        Require(!string.IsNullOrWhiteSpace(name), $"{label} PPtr has no real asset name");
        return name!;
    }

    static double RequiredFiniteNumber(PyObject parent, string key, string label)
    {
        Require(parent.TryGetValue(key, out var value), $"{label} is missing");
        var number = value switch
        {
            double d => d,
            float f => f,
            long l => l,
            int i => i,
            _ => throw new InvalidDataException($"{label} must be numeric"),
        };
        Require(double.IsFinite(number), $"{label} must be finite");
        return number;
    }

    internal static (string ShaderIndex, string UiShaderIndex, string[] CameraRenderers) SceneShaderInputs(
        PyObject advScene, PyObject? uiPrefab = null, PyObject? cameraManager = null)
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
        if (renderers.Count == 0 && cameraManager != null) renderers.Add(CameraRendererKeys(cameraManager));
        Require(shaderIndexes.Count == 1, "EmbScene/Adv has no unique real shader index");
        Require(uiShaderIndexes.Count == 1, "Story UI has no unique real shader index");
        Require(renderers.Count == 1, "EmbScene/Adv and MainCamera do not identify one real camera renderer list");
        return (shaderIndexes.Single(), uiShaderIndexes.Single(), renderers.Single());
    }

    static string[] CameraRendererKeys(PyObject cameraManager)
    {
        var nodes = RequiredNodes(cameraManager, "CameraManager prefab nodes");
        var main = nodes.Where(node => NodeLabel(node) == "CameraManager/MainCamera").ToArray();
        Require(main.Length == 1, "CameraManager prefab must contain one real MainCamera node");
        var components = RequiredList(main[0], "components", "CameraManager/MainCamera components");
        var rendererData = components.Cast<object?>().OfType<PyObject>()
            .Where(component => component.Get("class") is string className &&
                className.Split('.').Last() == "UniversalAdditionalCameraData")
            .ToArray();
        Require(rendererData.Length == 1, "MainCamera must contain one UniversalAdditionalCameraData renderer binding");
        var fields = rendererData[0].Get("fields") as PyObject ?? rendererData[0];
        var index = RequiredInteger(fields, "m_RendererIndex", "MainCamera renderer index");
        Require(index >= -1, "MainCamera renderer index is invalid");
        var key = index < 0 ? "renderer-default" : $"renderer-{index.ToString(System.Globalization.CultureInfo.InvariantCulture)}";
        return [SafePath(key, "MainCamera renderer key")];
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
            ["lineSpacing"] = locale switch { "ja" => 0.0, "en" => -100.0, "zh-Hant" or "zh-Hans" or "ko" => 5.0, _ => throw new InvalidDataException("invalid story line-spacing locale") },
            ["fonts"] = fonts,
            ["roles"] = new PyObject(),
        };
    }

    internal static string? UiTextBindingId(PyObject node)
    {
        var candidates = new List<string>();
        if (node.Get("textMeshPro") is PyObject textFields && TryTextId(textFields, out var direct)) candidates.Add(direct);
        if (node.Get("behaviours") is PyObject groups)
            foreach (var (_, group) in groups)
                if (group is IList items)
                    foreach (var item in items.Cast<object?>().OfType<PyObject>())
                        if (item.Get("m_Enabled") is not false && item.Get("_localizeEnabled") is not false &&
                            TryTextId(item, out var candidate)) candidates.Add(candidate);
        if (node.Get("behaviours") is IList behaviours)
            foreach (var value in behaviours.Cast<object?>())
                if (value is PyObject behaviour && TryTextId(behaviour, out var id)) candidates.Add(id);
        candidates = candidates.Distinct(StringComparer.Ordinal).ToList();
        Require(candidates.Count <= 1, $"{NodePath(node)} has ambiguous TMP localization IDs");
        return candidates.Count == 0 ? null : candidates[0];

        static bool TryTextId(PyObject value, out string id)
        {
            var fields = value.Get("fields") as PyObject ?? value;
            var raw = fields.Get("AdvTextID") ?? fields.Get("_masterTextID") ?? fields.Get("_masterTextId") ?? fields.Get("m_masterTextID") ?? fields.Get("_textID");
            id = raw switch
            {
                string text when text.Length > 0 && text != "0" => text,
                long number when number > 0 => number.ToString(System.Globalization.CultureInfo.InvariantCulture),
                int number when number > 0 => number.ToString(System.Globalization.CultureInfo.InvariantCulture),
                _ => "",
            };
            return id.Length > 0;
        }
    }

    internal static PyObject BuildOpenFonts(string locale, PyObject ui, PyObject localizedTexts, string fonts = "open",
        IReadOnlyDictionary<string, PyObject>? framePrefabs = null, Func<string, string>? resolveText = null)
    {
        _ = Language(locale);
        Require(fonts == "open", "open fonts document requires fonts=\"open\"");
        var nodes = RequiredNodes(ui, "ui.nodes");
        Require(localizedTexts != null, "localized Story UI text bindings are required");
        var fontAssets = new PyObject();
        var uiMaterials = RequiredObject(ui, "materials", "ui.materials");
        var keywords = RequiredObject(ui, "materialKeywords", "ui.materialKeywords");
        var materials = new PyObject();
        var textures = new PyObject();
        var materialKeywords = new PyObject();
        void BindMaterial(string name)
        {
            if (materials.ContainsKey(name)) return;
            var source = RequiredObject(uiMaterials, name, $"TMP material {name}");
            var material = CloneObject(source);
            // BrowserGlyphFont binds a dynamic _MainTex page at draw time. Do not publish a dangling game atlas.
            var staticMaps = RequiredObject(source, "textures", $"{name}.textures");
            Require(staticMaps.Keys.All(k => k == "_MainTex"), $"Unsupported browser TMP texture map for {name}");
            material["textures"] = new PyObject();
            materials[name] = material;
            materialKeywords[name] = Clone(RequiredList(keywords, name, $"keywords of {name}"));
        }
        var characters = new HashSet<int>();
        PyObject BuildTextBinding(string path, PyObject fields, string id, string localizedText)
        {
            var fontRef = fields.Get("m_fontAsset") as PyObject;
            Require(fontRef != null && ReferenceType(fontRef) == "TMP_FontAsset",
                $"{path} has no real TMP font asset PPtr");
            var fontName = ReferenceName(fontRef!, "TMP font asset");
            var sourceFontRecord = fontRef!.Get("fontRecord") as PyObject;
            Require(sourceFontRecord != null,
                $"{path} TMP font asset {fontName} lacks exported face/browser parameters; refusing placeholder font");
            ValidateBrowserFont(fontName, sourceFontRecord!);
            var fontRecord = new PyObject();
            foreach (var (key, value) in sourceFontRecord!)
                if (key != "materialRef") fontRecord[key] = Clone(value);
            AddResource(fontAssets, fontName, fontRecord, "fonts");

            var materialRef = fields.Get("m_sharedMaterial") as PyObject;
            Require(materialRef != null && ReferenceType(materialRef) == "Material",
                $"{path} has no real TMP shared material PPtr");
            var materialName = RequiredString(materialRef!, "material", $"{path} TMP material name");
            BindMaterial(materialName);
            BindMaterial(RequiredString(fontRecord, "material", $"font asset {fontName} material"));
            var lineSpacing = RequiredFiniteNumber(fields, "m_lineSpacing", $"{path} line spacing");
            Require(fields.Get("m_fontSize") is not null,
                $"{path} TMP component lacks real font size");
            var enabled = fields.Get("m_Enabled");
            Require(enabled is bool, $"{path} TMP component lacks its serialized enabled flag");
            var binding = new PyObject
            {
                ["class"] = fields.Get("class") as string ?? "TextMeshProUGUI",
                ["enabled"] = enabled,
                ["fontAsset"] = fontName,
                ["material"] = materialName,
                ["localized"] = new PyObject
                {
                    ["fontAsset"] = fontName,
                    ["material"] = materialName,
                    ["lineSpacing"] = Clone(lineSpacing),
                    ["textId"] = id,
                    ["text"] = localizedText,
                },
            };
            foreach (var key in new[] { "m_fontSize", "m_enableAutoSizing", "m_fontSizeMin", "m_fontSizeMax", "m_fontSizeBase",
                         "m_lineSpacingMax", "m_charWidthMaxAdj", "m_fontStyle", "m_HorizontalAlignment", "m_VerticalAlignment",
                         "m_characterSpacing", "m_wordSpacing", "m_paragraphSpacing", "m_TextWrappingMode", "m_overflowMode",
                         "m_isRichText", "m_parseCtrlCharacters", "m_overrideHtmlColors", "m_useMaxVisibleDescender", "m_margin",
                         "m_ActiveFontFeatures", "m_isOrthographic", "m_isRightToLeft", "m_enableVertexGradient",
                         "m_characterHorizontalScale", "m_horizontalMapping", "m_verticalMapping", "m_enableExtraPadding", "m_fontColor" })
            {
                Require(fields.ContainsKey(key), $"{path} TMP component lacks real serialized {key}");
                binding[key] = Clone(fields[key]);
            }
            binding["m_text"] = localizedText;
            return binding;
        }

        var texts = new PyObject();
        foreach (var node in nodes)
        {
            if (node.Get("textMeshPro") is not PyObject fields) continue;
            var path = NodePath(node);
            Require(localizedTexts!.Get(path) is PyObject, $"{path} has no locale-specific text binding");
            var translated = (PyObject)localizedTexts[path]!;
            var id = RequiredString(translated, "id", $"{path} localization id");
            var localizedText = RequiredString(translated, "text", $"{path} {locale} localized text");
            texts[path] = BuildTextBinding(path, fields, id, localizedText);
        }
        foreach (var (path, _) in localizedTexts!)
            Require(texts.ContainsKey(path), $"locale text binding {path} has no projected Story UI TMP node");

        var chatTexts = new PyObject();
        if (ui.Get("chatTexts") is PyObject chatUi)
        {
            foreach (var (windowName, value) in chatUi)
            {
                var nodesByPath = value as PyObject
                    ?? throw new InvalidDataException($"ui.chatTexts.{windowName} must be an object");
                var bindings = new PyObject();
                foreach (var (path, nodeValue) in nodesByPath)
                {
                    var node = nodeValue as PyObject
                        ?? throw new InvalidDataException($"ui.chatTexts.{windowName}.{path} must be an object");
                    var fields = node.Get("textMeshPro") as PyObject
                        ?? throw new InvalidDataException($"ui.chatTexts.{windowName}.{path} has no real TMP component");
                    var sourceText = RequiredString(fields, "m_text", $"chat window {windowName} text {path}");
                    var id = UiTextBindingId(node) ?? "0";
                    bindings[path] = BuildTextBinding($"chat window {windowName}:{path}", fields, id,
                        id != "0" && resolveText != null ? resolveText(id) : sourceText);
                }
                chatTexts[windowName] = bindings;
            }
        }
        var frameTexts = new PyObject();
        foreach (var (frameName, prefab) in (framePrefabs ?? new Dictionary<string, PyObject>())
                     .OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            SafePath(frameName, "frame name");
            var bindings = new PyObject();
            foreach (var node in AuxiliaryTextNodes(prefab, $"frame {frameName}"))
            {
                if (node.Get("textMeshPro") is not PyObject fields) continue;
                var path = NodePath(node);
                var sourceText = RequiredString(fields, "m_text", $"frame {frameName} text {path}");
                var id = UiTextBindingId(node) ?? "0";
                bindings[path] = BuildTextBinding($"frame {frameName}:{path}", fields, id,
                    id != "0" && resolveText != null ? resolveText(id) : sourceText);
            }
            if (bindings.Count > 0) frameTexts[frameName] = bindings;
        }
        Require(texts.Count > 0, $"Story UI has no projected TMP text nodes for {locale}");
        if (chatTexts.Count > 0) Require(ui.Get("chatWidget") is PyObject, "Chat text bindings have no chat widget");
        CollectScalars(ui.Get("chatStatusTexts"), characters);
        void CountText(object? value)
        {
            var binding = (PyObject)value!;
            var localized = (PyObject)binding["localized"]!;
            CollectScalars(localized["text"], characters);
        }
        foreach (var (_, value) in texts) CountText(value);
        foreach (var (_, windows) in chatTexts)
            foreach (var (_, value) in (PyObject)windows!) CountText(value);
        foreach (var (_, frames) in frameTexts)
            foreach (var (_, value) in (PyObject)frames!) CountText(value);
        return new PyObject
        {
            ["format"] = FontsFormat,
            ["language"] = locale,
            ["source"] = "open",
            ["fonts"] = fontAssets,
            ["textures"] = textures,
            ["materials"] = materials,
            ["materialKeywords"] = materialKeywords,
            ["texts"] = texts,
            ["chatTexts"] = chatTexts,
            ["frameTexts"] = frameTexts,
            ["coverage"] = new PyObject
            {
                ["characters"] = (long)characters.Count,
                ["missing"] = new List<object?>(),
            },
        };
    }

    static void ValidateBrowserFont(string name, PyObject font)
    {
        foreach (var key in new[] { "faceInfo", "atlasWidth", "atlasHeight", "atlasPadding", "atlasRenderMode", "atlasPopulationMode", "atlases", "normalStyle", "normalSpacingOffset", "boldStyle", "boldSpacing", "italicStyle", "tabSize", "material", "fallbacks", "glyphPairAdjustmentRecords", "characters", "glyphs", "runtimeCharacters", "runtimeGlyphs", "subset", "browser" })
            Require(font.ContainsKey(key), $"font asset {name} lacks real serialized {key}");
        var face = RequiredObject(font, "faceInfo", $"font asset {name} faceInfo");
        foreach (var key in new[] { "m_PointSize", "m_Scale", "m_LineHeight", "m_AscentLine", "m_CapLine", "m_MeanLine", "m_Baseline", "m_DescentLine", "m_SuperscriptOffset", "m_SuperscriptSize", "m_SubscriptOffset", "m_SubscriptSize", "m_UnderlineOffset", "m_UnderlineThickness", "m_StrikethroughOffset", "m_StrikethroughThickness", "m_TabWidth" })
            _ = RequiredFiniteNumber(face, key, $"font asset {name} faceInfo.{key}");
        Require(RequiredFiniteNumber(face, "m_PointSize", $"font asset {name} point size") > 0 &&
            RequiredFiniteNumber(face, "m_Scale", $"font asset {name} face scale") > 0 &&
            RequiredInteger(face, "m_UnitsPerEM", $"font asset {name} units per EM") > 0,
            $"font asset {name} has invalid TMP face metrics");
        Require(RequiredInteger(font, "atlasWidth", $"font asset {name} atlas width") > 0 &&
            RequiredInteger(font, "atlasHeight", $"font asset {name} atlas height") > 0 &&
            RequiredInteger(font, "atlasPadding", $"font asset {name} atlas padding") >= 0,
            $"font asset {name} has invalid atlas parameters");
        var browser = RequiredObject(font, "browser", $"font asset {name} browser face");
        var family = browser.Get("family") as string;
        Require(!string.IsNullOrWhiteSpace(family) && !family.Any(char.IsControl),
            $"font asset {name} has no traceable CSS browser family");
        Require(font.Get("material") is string material && material.Length > 0,
            $"font asset {name} has no real material name");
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
        var fontTextures = RequiredObject(fonts!, "textures", "fonts.textures");
        var textNodes = uiNodes.Where(node => node.Get("textMeshPro") is PyObject).ToArray();
        foreach (var node in textNodes)
        {
            var style = node.Get("textStyle") as PyObject;
            Require(style != null && style.Get("fontRole") is string { Length: > 0 },
                $"{NodePath(node)} has a TMP component but no real textStyle/fontRole projection");
            Require(fontTexts.ContainsKey(NodePath(node)), $"{NodePath(node)} TMP node has no fonts.texts binding");
        }
        var uiTextPaths = textNodes.Select(NodePath).ToHashSet(StringComparer.Ordinal);
        Require(uiTextPaths.SetEquals(fontTexts.Keys), "fonts.texts must bind every and only projected Story UI TMP node by node path");
        foreach (var (name, value) in fontAssets)
        {
            Require(value is PyObject, $"fonts.fonts.{name} must be a serialized font record");
            ValidateBrowserFont(name, (PyObject)value!);
        }
        Require(fontAssets.Count > 0, "fonts.fonts is empty; refusing an unplayable font document");
        foreach (var (name, value) in fontMaterials)
        {
            var material = value as PyObject ?? throw new InvalidDataException($"fonts.materials.{name} must be a serialized material record");
            Require(material.Get("material") is string materialName && materialName == name,
                $"fonts.materials.{name} does not identify its real material");
            Require(material.Get("shader") is PyObject shader && shader.Get("shader") is string shaderName && shaderName.Length > 0,
                $"fonts.materials.{name} has no real shader reference");
            if (material.Get("textures") is PyObject materialTextures)
                foreach (var (_, textureValue) in materialTextures)
                {
                    var texturePath = textureValue is PyObject texture ? texture.Get("texture") as string : null;
                    Require(texturePath is { Length: > 0 } && fontTextures.ContainsKey(texturePath),
                        $"fonts.materials.{name} references a missing texture");
                }
        }
        void ValidateFontBindings(PyObject bindings, string label)
        {
            foreach (var (path, value) in bindings)
            {
                SafePath(path, $"{label} node path");
                var binding = value as PyObject ?? throw new InvalidDataException($"{label}.{path} must be an object binding");
                foreach (var key in new[] { "class", "enabled", "fontAsset", "material", "localized", "m_fontSize", "m_text" })
                    Require(binding.ContainsKey(key), $"{label}.{path} lacks {key}");
                var fontAsset = binding.Get("fontAsset") as string;
                var material = binding.Get("material") as string;
                Require(fontAsset is { Length: > 0 } && fontAssets.ContainsKey(fontAsset),
                    $"{label}.{path} references a missing font asset");
                Require(material is { Length: > 0 } && fontMaterials.ContainsKey(material),
                    $"{label}.{path} references a missing font material");
                Require(binding.Get("localized") is PyObject localized && localized.ContainsKey("fontAsset") &&
                    localized.ContainsKey("material") && localized.ContainsKey("lineSpacing") &&
                    localized.Get("textId") is string { Length: > 0 } && localized.Get("text") is string,
                    $"{label}.{path} has an invalid locale-specific localization binding");
                var localizedBinding = (PyObject)binding["localized"]!;
                Require(localizedBinding.Get("fontAsset") is string localizedFont && fontAssets.ContainsKey(localizedFont) &&
                    localizedBinding.Get("material") is string localizedMaterial && fontMaterials.ContainsKey(localizedMaterial),
                    $"{label}.{path} localized record references a missing font/material");
            }
        }

        ValidateFontBindings(fontTexts, "fonts.texts");
        var uiChatTexts = ui!.Get("chatTexts") as PyObject ?? new PyObject();
        var fontChatTexts = fonts!.Get("chatTexts") as PyObject ?? new PyObject();
        Require(uiChatTexts.Keys.ToHashSet(StringComparer.Ordinal).SetEquals(fontChatTexts.Keys),
            "fonts.chatTexts windows must match ui.chatTexts windows");
        foreach (var (windowName, nodeValues) in uiChatTexts)
        {
            var uiWindowNodes = nodeValues as PyObject
                ?? throw new InvalidDataException($"ui.chatTexts.{windowName} must be an object");
            var fontWindowNodes = fontChatTexts[windowName] as PyObject
                ?? throw new InvalidDataException($"fonts.chatTexts.{windowName} must be an object");
            var uiPaths = uiWindowNodes.Where(pair => pair.Value is PyObject node && node.Get("textMeshPro") is PyObject)
                .Select(pair => pair.Key).ToHashSet(StringComparer.Ordinal);
            Require(uiPaths.SetEquals(fontWindowNodes.Keys),
                $"fonts.chatTexts.{windowName} bindings must match every projected chat TMP node");
            ValidateFontBindings(fontWindowNodes, $"fonts.chatTexts.{windowName}");
        }
        var locale = RequiredString(language!, "language", "language.language");
        var expected = Language(locale);
        Require(fonts.Get("language") as string == locale && fonts.Get("source") as string == "open" &&
            language!.Get("fonts") as string == "open" && RequiredInteger(language, "mode", "language.mode") == expected.Mode &&
            language.Get("field") as string == expected.Field, $"Story font/language identity mismatch for {locale}");
        if (fonts.Get("frameTexts") is PyObject frames)
            foreach (var (frame, values) in frames) ValidateFontBindings(UnityTree.Obj(values), $"fonts.frameTexts.{frame}");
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
        foreach (var item in list)
        {
            Require(item is PyObject, $"{label}.nodes contains a non-object");
            var node = (PyObject)item!;
            var path = RequiredString(node, "path", $"{label} node path");
            SafePath(path, $"{label} node path");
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

    static object Required(PyObject parent, string key, string label)
    {
        if (!parent.TryGetValue(key, out var value) || value is null)
            throw new InvalidDataException($"{label} is missing {key}");
        return value;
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
