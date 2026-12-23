using MoenotesAssets;
using System.Text.Json.Nodes;
using Xunit;

namespace MoenotesAssets.Tests;

public sealed class StoryRuntimeTests
{
    static PyObject Node(string path, params string[] componentTypes)
    {
        return new PyObject
        {
            ["path"] = path,
            ["name"] = path[(path.LastIndexOf('/') + 1)..],
            ["components"] = componentTypes.Select(type => (object?)new PyObject { ["type"] = type }).ToList(),
        };
    }

    internal static PyObject Component(string type, PyObject fields, string? className = null)
    {
        var result = new PyObject { ["type"] = type, ["fields"] = fields };
        if (className != null) result["class"] = className;
        return result;
    }

    static PyObject CameraManager() => new()
    {
        ["nodes"] = new List<object?>
        {
            Node("CameraManager", "Camera"),
            Node("CameraManager/MainCamera", "Camera"),
        },
    };

    internal static PyObject SpriteReference(string name = "Panel") => new()
    {
        ["$ref"] = new PyObject { ["type"] = "UnityEngine.Sprite", ["name"] = name, ["file"] = "ui.assets", ["pathId"] = 31L },
        ["sprite"] = "assets/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.png",
        ["width"] = 64L,
        ["height"] = 32L,
        ["texture"] = new PyObject { ["name"] = "PanelAtlas", ["path"] = "assets/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.png", ["width"] = 256L, ["height"] = 128L },
        ["rect"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["width"] = 64.0, ["height"] = 32.0 },
        ["border"] = new PyObject { ["x"] = 2.0, ["y"] = 2.0, ["z"] = 2.0, ["w"] = 2.0 },
        ["pivot"] = new PyObject { ["x"] = 0.5, ["y"] = 0.5 },
        ["pixelsPerUnit"] = 100.0,
        ["textureRect"] = new PyObject { ["x"] = 8.0, ["y"] = 16.0, ["width"] = 64.0, ["height"] = 32.0 },
        ["textureRectOffset"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0 },
        ["settingsRaw"] = 0L,
    };

    static PyObject TextureReference(string name = "RawTexture") => new()
    {
        ["$ref"] = new PyObject { ["type"] = "UnityEngine.Texture2D", ["name"] = name, ["file"] = "ui.assets", ["pathId"] = 36L },
        ["texture"] = "assets/cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc.png",
        ["width"] = 128L,
        ["height"] = 64L,
    };

    internal static PyObject MaterialReference(string name = "TMP-Material") => new()
    {
        ["$ref"] = new PyObject { ["type"] = "UnityEngine.Material", ["name"] = name, ["file"] = "ui.assets", ["pathId"] = 41L },
        ["material"] = name,
        ["fields"] = new PyObject
        {
            ["m_Shader"] = new PyObject { ["$ref"] = new PyObject { ["type"] = "UnityEngine.Shader", ["name"] = "Text Shader", ["file"] = "ui.assets", ["pathId"] = 51L }, ["shader"] = "Text Shader", ["parsed"] = new PyObject { ["m_Name"] = "Text Shader" } },
            ["m_ShaderKeywords"] = "",
            ["m_SavedProperties"] = new PyObject
            {
                ["m_TexEnvs"] = new List<object?>(),
                ["m_Floats"] = new List<object?>(),
                ["m_Ints"] = new List<object?>(),
                ["m_Colors"] = new List<object?>(),
            },
        },
    };

    static PyObject FontRecord() => new()
    {
        ["faceInfo"] = new PyObject
        {
            ["m_PointSize"] = 32.0,
            ["m_Scale"] = 1.0,
            ["m_UnitsPerEM"] = 1000L,
            ["m_LineHeight"] = 40.0,
            ["m_AscentLine"] = 30.0,
            ["m_CapLine"] = 24.0,
            ["m_MeanLine"] = 18.0,
            ["m_Baseline"] = 0.0,
            ["m_DescentLine"] = -8.0,
            ["m_SuperscriptOffset"] = 10.0,
            ["m_SuperscriptSize"] = 0.5,
            ["m_SubscriptOffset"] = -5.0,
            ["m_SubscriptSize"] = 0.5,
            ["m_UnderlineOffset"] = -2.0,
            ["m_UnderlineThickness"] = 1.0,
            ["m_StrikethroughOffset"] = 10.0,
            ["m_StrikethroughThickness"] = 1.0,
            ["m_TabWidth"] = 16.0,
        },
        ["atlasWidth"] = 1024L,
        ["atlasHeight"] = 1024L,
        ["atlasPadding"] = 4L,
        ["atlasRenderMode"] = 4169L,
        ["atlasPopulationMode"] = 0L,
        ["atlases"] = new List<object?>(),
        ["normalStyle"] = 0.0,
        ["normalSpacingOffset"] = 0.0,
        ["boldStyle"] = 0.0,
        ["boldSpacing"] = 0.0,
        ["italicStyle"] = 0L,
        ["tabSize"] = 4L,
        ["material"] = "TMP-Material",
        ["fallbacks"] = new List<object?>(),
        ["glyphPairAdjustmentRecords"] = 0L,
        ["characters"] = new PyObject(),
        ["glyphs"] = new PyObject(),
        ["runtimeCharacters"] = new List<object?>(),
        ["runtimeGlyphs"] = null,
        ["subset"] = "fixture",
        ["browser"] = new PyObject { ["family"] = "StoryFixtureSans", ["weight"] = "400", ["style"] = "normal" },
    };

    internal static PyObject TextComponent(string text = "Hello", string id = "9", bool includeFontRecord = true) => Component(
        "MonoBehaviour",
        new PyObject
        {
            ["m_fontAsset"] = new PyObject
            {
                ["$ref"] = new PyObject { ["type"] = "TMPro.TMP_FontAsset", ["name"] = "StoryFixtureSans", ["file"] = "ui.assets", ["pathId"] = 61L },
                ["fontRecord"] = includeFontRecord ? FontRecord() : null,
            },
            ["m_sharedMaterial"] = MaterialReference(),
            ["m_fontSize"] = 32.0,
            ["m_text"] = text,
            ["m_Enabled"] = true,
            ["AdvTextID"] = id,
            ["m_lineSpacing"] = 0.0,
            ["m_enableAutoSizing"] = false,
            ["m_fontSizeMin"] = 12.0,
            ["m_fontSizeMax"] = 32.0,
            ["m_fontSizeBase"] = 32.0,
            ["m_lineSpacingMax"] = 0.0,
            ["m_charWidthMaxAdj"] = 0.0,
            ["m_fontStyle"] = 0L,
            ["m_HorizontalAlignment"] = 1L,
            ["m_VerticalAlignment"] = 512L,
            ["m_characterSpacing"] = 0.0,
            ["m_wordSpacing"] = 0.0,
            ["m_paragraphSpacing"] = 0.0,
            ["m_TextWrappingMode"] = 1L,
            ["m_overflowMode"] = 0L,
            ["m_isRichText"] = true,
            ["m_parseCtrlCharacters"] = true,
            ["m_overrideHtmlColors"] = false,
            ["m_useMaxVisibleDescender"] = false,
            ["m_margin"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0, ["w"] = 0.0 },
            ["m_ActiveFontFeatures"] = new List<object?>(),
            ["m_isOrthographic"] = true,
            ["m_isRightToLeft"] = false,
            ["m_enableVertexGradient"] = false,
            ["m_characterHorizontalScale"] = 1.0,
            ["m_horizontalMapping"] = 0L,
            ["m_verticalMapping"] = 0L,
            ["m_enableExtraPadding"] = false,
            ["m_fontColor"] = new PyObject { ["r"] = 1.0, ["g"] = 1.0, ["b"] = 1.0, ["a"] = 1.0 },
        }, "TMPro.TextMeshProUGUI");

    internal static PyObject CanvasNode(string path, bool includeScaler = true)
    {
        var components = new List<object?>
        {
            Component("UnityEngine.Canvas", new PyObject { ["m_Enabled"] = true, ["m_RenderMode"] = 0L }),
        };
        if (includeScaler)
            components.Add(Component("UnityEngine.UI.CanvasScaler", new PyObject { ["m_Enabled"] = true, ["m_UiScaleMode"] = 1L, ["m_ReferenceResolution"] = new PyObject { ["x"] = 1920.0, ["y"] = 1080.0 } }));
        return new PyObject { ["path"] = path, ["name"] = path[(path.LastIndexOf('/') + 1)..], ["components"] = components };
    }

    internal static PyObject ChatWidget()
    {
        static PyObject V(double x, double y) => new() { ["x"] = x, ["y"] = y };
        static PyObject NodeRecord(string path, List<object?> components) => new()
        {
            ["path"] = path,
            ["name"] = path[(path.LastIndexOf('/') + 1)..],
            ["active"] = true,
            ["localPosition"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0 },
            ["localRotation"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0, ["w"] = 1.0 },
            ["localScale"] = new PyObject { ["x"] = 1.0, ["y"] = 1.0, ["z"] = 1.0 },
            ["rect"] = new PyObject
            {
                ["m_AnchorMin"] = V(0, 0),
                ["m_AnchorMax"] = path.EndsWith("/Target", StringComparison.Ordinal) ? V(0, 0) : V(1, 1),
                ["m_AnchoredPosition"] = V(0, 0),
                ["m_SizeDelta"] = V(0, 0),
                ["m_Pivot"] = V(0.5, 0.5),
            },
            ["components"] = components,
        };
        const string canvas = "UIAdvChatWidget/ChatCanvas";
        const string view = "UIAdvChatWidget/ChatCanvas/AdvChatView";
        const string target = "UIAdvChatWidget/ChatCanvas/AdvChatView/Target";
        return new PyObject
        {
            ["nodes"] = new List<object?>
        {
            NodeRecord(canvas, new List<object?>
            {
                Component("UnityEngine.Canvas", new PyObject
                {
                    ["m_Enabled"] = true, ["m_RenderMode"] = 1L, ["m_PixelPerfect"] = false,
                    ["m_OverrideSorting"] = false, ["m_SortingOrder"] = 10000L, ["m_PlaneDistance"] = 100.0,
                }),
                Component("UnityEngine.UI.CanvasScaler", new PyObject
                {
                    ["m_Enabled"] = true, ["m_UiScaleMode"] = 1L, ["m_ReferenceResolution"] = V(1920, 1080),
                    ["m_ScreenMatchMode"] = 1L, ["m_MatchWidthOrHeight"] = 0.0, ["m_ReferencePixelsPerUnit"] = 100.0,
                }),
            }),
            NodeRecord(view, new List<object?> { Component("MonoBehaviour", new PyObject
            {
                ["m_Enabled"] = true, ["_windowParentRect"] = new PyObject
                {
                    ["$ref"] = new PyObject { ["type"] = "UnityEngine.RectTransform", ["name"] = "Target" },
                    ["transform"] = target,
                },
                ["_showEaseDuration"] = 0.3, ["_hideEaseDuration"] = 0.2, ["_showEase"] = 18L, ["_hideEase"] = 18L,
                ["_scrollDuration"] = 0.2, ["_typingDelay"] = 0.03, ["_typingTextBoxMinHeight"] = 63.0,
                ["_screenModeTransitionDuration"] = 0.18, ["_screenModeTransitionEase"] = 9L,
                ["_incomingCallPositionOffset"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0 },
            }, "Game.AdvChatView") }),
            NodeRecord(target, new List<object?> { Component("UnityEngine.CanvasGroup", new PyObject
            {
                ["m_Enabled"] = true, ["m_Alpha"] = 1.0, ["m_IgnoreParentGroups"] = false,
            }) }),
        }
        };
    }

    static PyObject Widget(bool includeLetterBox = true, bool includeFrontScaler = true)
    {
        var nodes = new List<object?>
        {
            Node("UIAdvWidget"),
            CanvasNode("UIAdvWidget/FrontCanvas", includeFrontScaler),
            Node("UIAdvWidget/FrontCanvas/ZSibling"), Node("UIAdvWidget/FrontCanvas/ASibling"),
            new PyObject { ["path"] = "UIAdvWidget/FrontCanvas/Text", ["components"] = new List<object?> { TextComponent("Hello 😀") } },
            new PyObject { ["path"] = "UIAdvWidget/FrontCanvas/Image", ["components"] = new List<object?> { Component("UnityEngine.UI.Image", new PyObject
                {
                    ["m_Enabled"] = true, ["m_Color"] = new PyObject { ["r"] = 1.0, ["g"] = 1.0, ["b"] = 1.0, ["a"] = 1.0 },
                    ["m_Type"] = 0L, ["m_PreserveAspect"] = false, ["m_FillCenter"] = true, ["m_FillMethod"] = 0L,
                    ["m_FillAmount"] = 1.0, ["m_UseSpriteMesh"] = false, ["m_PixelsPerUnitMultiplier"] = 1.0,
                    ["m_Maskable"] = true, ["m_Sprite"] = SpriteReference(), ["m_Material"] = MaterialReference("Image-Material"),
                }) } },
            new PyObject
            {
                ["path"] = "UIAdvWidget/FrontCanvas/Controls",
                ["components"] = new List<object?>
                {
                    Component("UnityEngine.CanvasGroup", new PyObject { ["m_Alpha"] = 0.75, ["m_Interactable"] = true }),
                    Component("UnityEngine.UI.RawImage", new PyObject
                    {
                        ["m_Enabled"] = true, ["m_Texture"] = TextureReference(),
                        ["m_Color"] = new PyObject { ["r"] = 1.0, ["g"] = 1.0, ["b"] = 1.0, ["a"] = 1.0 },
                        ["m_UVRect"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["width"] = 1.0, ["height"] = 1.0 },
                        ["m_RaycastTarget"] = false, ["m_Maskable"] = true, ["m_Material"] = MaterialReference("Raw-Material"),
                    }),
                    Component("UnityEngine.Animator", new PyObject { ["m_Enabled"] = true, ["m_ApplyRootMotion"] = false }),
                    Component("MonoBehaviour", new PyObject { ["m_Enabled"] = true, ["AdvTextID"] = "9" }, "Game.TalkWindow"),
                    Component("MonoBehaviour", new PyObject { ["m_Enabled"] = true, ["m_Mode"] = 2L }, "Game.SupportedFadeBehaviour"),
                },
            },
            Node("UIAdvWidget/FrontCanvas/UISafeArea"),
            Node("UIAdvWidget/FrontCanvas/UISafeArea/UIContainer"),
            Node("UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView"),
        };
        if (includeLetterBox)
        {
            nodes.Add(CanvasNode("UIAdvWidget/AdvLetterBoxCanvas"));
            foreach (var path in new[] { "UIAdvWidget/AdvLetterBoxCanvas/TopBand", "UIAdvWidget/AdvLetterBoxCanvas/BottomBand" })
                nodes.Add(new PyObject
                {
                    ["path"] = path,
                    ["name"] = path[(path.LastIndexOf('/') + 1)..],
                    ["components"] = new List<object?> { Component("UnityEngine.UI.Image", new PyObject
                    {
                        ["m_Enabled"] = true, ["m_Color"] = new PyObject { ["r"] = 1.0, ["g"] = 1.0, ["b"] = 1.0, ["a"] = 1.0 },
                        ["m_Type"] = 0L, ["m_PreserveAspect"] = false, ["m_FillCenter"] = true, ["m_FillMethod"] = 0L,
                        ["m_FillAmount"] = 1.0, ["m_UseSpriteMesh"] = false, ["m_PixelsPerUnitMultiplier"] = 1.0,
                        ["m_Maskable"] = true, ["m_Sprite"] = SpriteReference(), ["m_Material"] = MaterialReference("Image-Material"),
                    }) }
                });
        }
        return new PyObject
        {
            ["nodes"] = nodes,
            ["widget"] = new PyObject { ["real"] = true },
            ["letterBoxSprite"] = "letterbox",
            ["videoAndStillCamera"] = new PyObject { ["path"] = "UIAdvWidget/VideoCamera" },
            ["videoAndStillScreenImage"] = "UIAdvWidget/VideoScreen",
        };
    }

    static PyObject TalkWindow(string name) => new()
    {
        ["nodes"] = new List<object?> { Node(name), Node($"{name}/Text") },
    };

    static PyObject Scene() => StoryRuntime.BuildScene(
        CameraManager(), new PyObject { ["kind"] = "character" }, new PyObject { ["kind"] = "background" },
        new PyObject { ["kind"] = "volume" }, new PyObject { ["setting"] = "player" },
        new PyObject { ["setting"] = "master" },
        new Dictionary<string, PyObject>(StringComparer.Ordinal)
        {
            ["Adv/Stage/B"] = new PyObject { ["id"] = "b" },
            ["Adv/Stage/A"] = new PyObject { ["id"] = "a" },
        },
        "shaders/index.json", ["RendererB", "RendererA"]);

    internal static PyObject Ui(PyObject? widget = null, bool hasBuiltInUiDefaultShader = true, PyObject? chatWidgetPrefab = null,
        IReadOnlyDictionary<string, PyObject>? auxiliaryPrefabs = null) => StoryRuntime.BuildUi(
        widget ?? Widget(), TalkWindow("UIDefaultTalkWindow"),
        new Dictionary<string, PyObject>(StringComparer.Ordinal) { ["CustomWindow"] = TalkWindow("CustomWindow") },
        new PyObject { ["dotween"] = new PyObject { ["defaultEaseType"] = 1L }, ["uiCamera"] = new PyObject { ["path"] = "UI/Camera" } },
        "shaders/ui.json", ["CustomWindow"], new PyObject { ["defaultEaseType"] = 1L }, hasBuiltInUiDefaultShader,
        chatWidgetPrefab, auxiliaryPrefabs: auxiliaryPrefabs);

    static PyObject LocaleBindings(string text = "Hello 😀") => new()
    {
        ["UIAdvWidget/FrontCanvas/Text"] = new PyObject { ["id"] = "9", ["text"] = text },
    };

    static (PyObject Story, PyObject Scene, PyObject Ui, PyObject Fonts, PyObject Language) Documents()
    {
        var story = new PyObject { ["episode"] = "episode.json", ["scene"] = "scene.json", ["ui"] = "ui/ui.json" };
        var scene = Scene();
        var ui = Ui();
        var fonts = StoryRuntime.BuildOpenFonts("ja", ui, LocaleBindings());
        var language = StoryRuntime.BuildLanguage("ja", "japanese");
        return (story, scene, ui, fonts, language);
    }

    [Fact]
    public void SceneShaderInputsComeOnlyFromRealSceneAndUiPrefabDocuments()
    {
        var scene = new PyObject
        {
            ["shaderIndex"] = "shaders/scene.json",
            ["cameraRenderers"] = new List<object?> { "Renderer" }
        };
        var ui = new PyObject { ["shaderIndex"] = "shaders/ui.json" };
        var inputs = StoryRuntime.SceneShaderInputs(scene, ui);
        Assert.Equal("shaders/scene.json", inputs.ShaderIndex);
        Assert.Equal("shaders/ui.json", inputs.UiShaderIndex);
        Assert.Equal(new[] { "Renderer" }, inputs.CameraRenderers);
        Assert.Contains("UI", Assert.Throws<InvalidDataException>(() => StoryRuntime.SceneShaderInputs(scene)).Message);
    }

    [Fact]
    public void HappyPathBuildsAndValidatesAllRuntimeDocuments()
    {
        var (story, scene, ui, fonts, language) = Documents();

        StoryRuntime.ValidateStoryRuntime(story, scene, ui, fonts, language);

        Assert.Equal(new[] { "RendererA", "RendererB" },
            ((IEnumerable<object?>)UnityTree.List(UnityTree.Obj(scene["shaders"])["cameraRenderers"]!)).Cast<string>());
        Assert.Equal("ournotes.story-fonts/1", fonts["format"]);
        Assert.Null(ui["chatWidget"]);
        var uiPaths = UnityTree.List(ui["nodes"]!).Cast<PyObject>().Select(node => (string)node["path"]!).ToArray();
        Assert.DoesNotContain("UIAdvWidget", uiPaths);
        Assert.True(Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/ZSibling") <
            Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/ASibling"));
        Assert.True(Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView/UIDefaultTalkWindow") >
            Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView"));
        Assert.True(Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView/UIDefaultTalkWindow") <
            Array.IndexOf(uiPaths, "UIAdvWidget/AdvLetterBoxCanvas"));
        var frontNode = UnityTree.List(ui["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas");
        Assert.IsType<PyObject>(frontNode["canvas"]);
        Assert.IsType<PyObject>(frontNode["canvasScaler"]);
        var sprite = UnityTree.Obj(ui["sprites"]!)["Panel"] as PyObject;
        Assert.Equal("assets/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.png", sprite!["texture"]);
        Assert.Equal(64.0, UnityTree.Obj(sprite["rect"]!)["width"]);
        Assert.Contains("UIAdvWidget/FrontCanvas/Text", UnityTree.Obj(fonts["texts"]!).Keys);
        var controls = UnityTree.List(ui["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas/Controls");
        Assert.Equal(0.75, UnityTree.Obj(controls["canvasGroup"]!)["m_Alpha"]);
        Assert.IsType<PyObject>(controls["rawImage"]);
        Assert.Equal(false, UnityTree.Obj(controls["animator"]!)["m_ApplyRootMotion"]);
        Assert.Equal("9", UnityTree.Obj(controls["talkWindow"]!)["AdvTextID"]);
        Assert.Equal(2, UnityTree.Obj(controls["behaviours"]!).Count);
        Assert.Contains("SupportedFadeBehaviour", UnityTree.Obj(controls["behaviours"]!).Keys);
        Assert.True(UnityTree.Obj(ui["textures"]!).ContainsKey("assets/cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc.png"));
        var material = (PyObject)UnityTree.Obj(ui["materials"]!)["TMP-Material"]!;
        Assert.Equal("Text Shader", UnityTree.Obj(material["shader"]!)["shader"]);
    }

    [Fact]
    public void FrameTmpNodesProduceConsumerShapedFrameFontBindings()
    {
        var framePrefab = new PyObject
        {
            ["nodes"] = new List<object?>
        {
            Node("Frame"),
            new PyObject
            {
                ["path"] = "Frame/Text", ["name"] = "Text",
                ["components"] = new List<object?> { TextComponent("Slander comment") },
            },
        }
        };
        var ui = Ui();
        var fonts = StoryRuntime.BuildOpenFonts("en", ui, LocaleBindings(), framePrefabs:
            new Dictionary<string, PyObject>(StringComparer.Ordinal) { ["frame-main"] = framePrefab });
        var frames = UnityTree.Obj(fonts["frameTexts"]!);
        var binding = UnityTree.Obj(UnityTree.Obj(frames["frame-main"]!)["Frame/Text"]!);
        Assert.Equal("StoryFixtureSans", binding["fontAsset"]);
        Assert.Equal("Slander comment", binding["m_text"]);
    }

    [Fact]
    public void ChatWindowTmpNodesProduceConsumerShapedChatFontBindings()
    {
        var chatWindow = new PyObject
        {
            ["nodes"] = new List<object?>
        {
            Node("CustomChat"),
            new PyObject
            {
                ["path"] = "CustomChat/Content", ["name"] = "Content",
                ["components"] = new List<object?> { TextComponent("Message text") },
            },
        }
        };
        var ui = Ui(chatWidgetPrefab: ChatWidget(),
            auxiliaryPrefabs: new Dictionary<string, PyObject>(StringComparer.Ordinal) { ["CustomChat"] = chatWindow });
        var chatUi = UnityTree.Obj(ui["chatTexts"]!);
        var windowNodes = UnityTree.Obj(chatUi["CustomChat"]!);
        Assert.IsType<PyObject>(UnityTree.Obj(windowNodes["CustomChat/Content"]!)["textStyle"]);

        var fonts = StoryRuntime.BuildOpenFonts("en", ui, LocaleBindings());
        var chatTexts = UnityTree.Obj(fonts["chatTexts"]!);
        var binding = UnityTree.Obj(UnityTree.Obj(chatTexts["CustomChat"]!)["CustomChat/Content"]!);
        Assert.Equal("StoryFixtureSans", binding["fontAsset"]);
        Assert.Equal("Message text", binding["m_text"]);
        Assert.Equal("Message text", UnityTree.Obj(binding["localized"]!)["text"]);
    }

    [Fact]
    public void ChatWidgetProjectionKeepsRealCanvasViewAndTargetClosure()
    {
        var ui = Ui(chatWidgetPrefab: ChatWidget());
        var chatWidget = UnityTree.Obj(ui["chatWidget"]!);
        var nodes = UnityTree.List(chatWidget["nodes"]!).Cast<PyObject>().ToArray();
        Assert.Equal(new[]
        {
            "UIAdvChatWidget/ChatCanvas",
            "UIAdvChatWidget/ChatCanvas/AdvChatView",
            "UIAdvChatWidget/ChatCanvas/AdvChatView/Target",
        }, nodes.Select(node => (string)node["path"]!));
        var canvas = Assert.IsType<PyObject>(nodes[0]["canvas"]);
        Assert.Equal(1L, canvas["m_RenderMode"]);
        Assert.Equal(10000L, canvas["m_SortingOrder"]);
        var view = UnityTree.Obj(nodes[1]["chatView"]!);
        Assert.Equal("UIAdvChatWidget/ChatCanvas/AdvChatView/Target", view["_windowParentRect"]);
        Assert.IsType<PyObject>(nodes[2]["rect"]);
    }

    [Fact]
    public void MissingCameraFailsClosedWithExplicitMessage()
    {
        var (story, scene, ui, fonts, language) = Documents();
        UnityTree.Obj(scene["cameraManager"]!)["nodes"] = new List<object?> { Node("CameraManager", "Camera") };

        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.ValidateStoryRuntime(story, scene, ui, fonts, language));
        Assert.Contains("MainCamera", error.Message);
    }

    [Fact]
    public void MissingUiNodesAreRejectedWithoutSynthesizingNodes()
    {
        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            Widget(includeLetterBox: false), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject>(), null, "shaders/ui.json", []));

        Assert.Contains("AdvLetterBoxCanvas", error.Message);
    }

    [Fact]
    public void MissingCanvasScalerFailsClosedInsteadOfEmittingAPlayableLookingUi()
    {
        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            Widget(includeFrontScaler: false), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject>(), null, "shaders/ui.json", []));
        Assert.Contains("CanvasScaler", error.Message);
    }

    [Fact]
    public void DefaultUiMaterialMustHaveAnExportedShaderRecord()
    {
        var widget = Widget();
        var image = UnityTree.List(widget["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas/Image");
        var component = (PyObject)UnityTree.List(image["components"]!).Cast<object?>().Single()!;
        UnityTree.Obj(component["fields"]!)["m_Material"] = null;

        var error = Assert.Throws<InvalidDataException>(() => Ui(widget, hasBuiltInUiDefaultShader: false));

        Assert.Contains("Default UI Material", error.Message);
    }

    [Fact]
    public void MissingSpriteGeometryAndSerializedMaterialShaderFailClosed()
    {
        var widget = Widget();
        var imageNode = UnityTree.List(widget["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas/Image");
        var image = (PyObject)UnityTree.List(imageNode["components"]!).Cast<object?>().Single()!;
        var sprite = (PyObject)UnityTree.Obj(image["fields"]!)["m_Sprite"]!;
        sprite["rect"] = null;
        var geometryError = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            widget, TalkWindow("UIDefaultTalkWindow"), new Dictionary<string, PyObject>(), null,
            "shaders/ui.json", []));
        Assert.Contains("Sprite Panel rect", geometryError.Message);

        var noMaterialRecord = Widget();
        var textNode = UnityTree.List(noMaterialRecord["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas/Text");
        var text = (PyObject)UnityTree.List(textNode["components"]!).Cast<object?>().Single()!;
        var material = (PyObject)UnityTree.Obj(text["fields"]!)["m_sharedMaterial"]!;
        material["fields"] = null;
        var materialError = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            noMaterialRecord, TalkWindow("UIDefaultTalkWindow"), new Dictionary<string, PyObject>(), null,
            "shaders/ui.json", []));
        Assert.Contains("serialized record", materialError.Message);
    }

    [Fact]
    public void EpisodeLocaleFieldsBindByProjectedUiNodePathNotTextId()
    {
        var episode = new AdvStory.Episode(1, "episode", [], new PyObject
        {
            ["9"] = new PyObject
            {
                ["japanese"] = "日本語",
                ["english"] = "English",
                ["traditionalChinese"] = "繁體",
                ["simplifiedChinese"] = "简体",
                ["korean"] = "한국어",
            },
        }, new PyObject(), new PyObject(), new PyObject(), [], new PyObject(), null);
        var ui = Ui();
        var bindings = AssetService.RuntimeTextBindings(episode,
            new Dictionary<string, JsonArray> { ["MasterText"] = [] }, "en", ui);
        Assert.Equal(new[] { "UIAdvWidget/FrontCanvas/Text" }, bindings.Keys);
        Assert.Equal("9", UnityTree.Obj(bindings["UIAdvWidget/FrontCanvas/Text"]!)["id"]);
        Assert.Equal("English", UnityTree.Obj(bindings["UIAdvWidget/FrontCanvas/Text"]!)["text"]);

        var fonts = StoryRuntime.BuildOpenFonts("en", ui, bindings);
        var fontText = UnityTree.Obj(fonts["texts"]!)["UIAdvWidget/FrontCanvas/Text"] as PyObject;
        Assert.Equal("English", UnityTree.Obj(fontText!["localized"]!)["text"]);
    }

    [Fact]
    public void AnimatorReferencesWithoutControllerRecordsFailClosed()
    {
        var widget = Widget();
        var controls = UnityTree.List(widget["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas/Controls");
        var animator = UnityTree.List(controls["components"]!).Cast<PyObject>()
            .Single(component => component.Get("type") as string == "UnityEngine.Animator");
        UnityTree.Obj(animator["fields"]!)["m_Controller"] = new PyObject
        {
            ["$ref"] = new PyObject { ["type"] = "UnityEditor.Animations.AnimatorController", ["name"] = "StoryController" },
        };
        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            widget, TalkWindow("UIDefaultTalkWindow"), new Dictionary<string, PyObject>(), null,
            "shaders/ui.json", []));
        Assert.Contains("without a real projected controller record", error.Message);
    }

    [Fact]
    public void MissingTmpFontFaceOrLocaleTextFailsClosed()
    {
        var ui = Ui(WidgetWithMissingFontRecord());
        var fontError = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildOpenFonts("en", ui, LocaleBindings("Text")));
        Assert.Contains("face/browser parameters", fontError.Message);

        var episode = new AdvStory.Episode(1, "episode", [], new PyObject
        {
            ["9"] = new PyObject { ["japanese"] = "本文" },
        }, new PyObject(), new PyObject(), new PyObject(), [], new PyObject(), null);
        var localeError = Assert.Throws<InvalidDataException>(() => AssetService.RuntimeTextBindings(episode,
            new Dictionary<string, JsonArray> { ["MasterText"] = [] }, "en", Ui()));
        Assert.Contains("no en episode or MasterText localization row", localeError.Message);
    }

    static PyObject WidgetWithMissingFontRecord()
    {
        var widget = Widget();
        var textNode = UnityTree.List(widget["nodes"]!).Cast<PyObject>()
            .Single(node => node.Get("path") as string == "UIAdvWidget/FrontCanvas/Text");
        var component = (PyObject)UnityTree.List(textNode["components"]!).Cast<object?>().Single()!;
        UnityTree.Obj(component["fields"]!)["m_fontAsset"] = UnityTree.Obj(TextComponent(includeFontRecord: false)["fields"]!)["m_fontAsset"];
        return widget;
    }

    [Fact]
    public void CameraRendererMustHavePostTextureEntry()
    {
        var (story, scene, ui, fonts, language) = Documents();
        scene["postTextures"] = new PyObject { ["not-the-renderer"] = new PyObject { ["filmGrainTex"] = new List<object?>() } };

        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.ValidateStoryRuntime(story, scene, ui, fonts, language));
        Assert.Contains("postTextures", error.Message);
    }

    [Fact]
    public void InvalidLocaleAndFieldAreRejected()
    {
        Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildLanguage("fr", "english"));
        Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildLanguage("ja", "english"));
        Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildLanguage("ja", "japanese", "embedded"));
        Assert.Equal(-100.0, (double)StoryRuntime.BuildLanguage("en", "english")["lineSpacing"]!);
        Assert.Equal(5.0, (double)StoryRuntime.BuildLanguage("ko", "korean")["lineSpacing"]!);
    }

    [Fact]
    public void UnsafePathsAreRejectedAtAggregationAndValidationBoundaries()
    {
        Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildScene(
            CameraManager(), new PyObject(), new PyObject(), new PyObject(), new PyObject(), new PyObject(),
            new Dictionary<string, PyObject>(), "../shaders/index.json", ["Renderer"]));

        var (story, scene, ui, fonts, language) = Documents();
        story["ui"] = "../outside.json";
        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.ValidateStoryRuntime(story, scene, ui, fonts, language));
        Assert.Contains("story.ui", error.Message);
    }

    [Fact]
    public void OpenFontCoverageCountsLocaleScalarsAndClonesNodePathBindings()
    {
        var ui = Ui();
        var texts = LocaleBindings("A😀A");
        var fonts = StoryRuntime.BuildOpenFonts("zh-Hans", ui, texts);
        texts["UIAdvWidget/FrontCanvas/Text"] = new PyObject { ["id"] = "9", ["text"] = "changed" };

        Assert.Equal(2L, UnityTree.Obj(fonts["coverage"]!)["characters"]);
        Assert.Empty(UnityTree.List(UnityTree.Obj(fonts["coverage"]!)["missing"]!));
        var textBinding = UnityTree.Obj(fonts["texts"]!)["UIAdvWidget/FrontCanvas/Text"] as PyObject;
        Assert.Equal("A😀A", UnityTree.Obj(textBinding!["localized"]!)["text"]);
    }

    [Fact]
    public void DuplicateAndUnknownTalkWindowsAreRejected()
    {
        Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            Widget(), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject> { ["Known"] = TalkWindow("Known") }, null,
            "shaders/ui.json", ["Known", "Known"]));

        var error = Assert.Throws<InvalidDataException>(() => StoryRuntime.BuildUi(
            Widget(), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject> { ["Unknown"] = TalkWindow("Unknown") }, null,
            "shaders/ui.json", ["Known"]));
        Assert.Contains("unknown talk window", error.Message);
    }

    [Fact]
    public void UiOutputIsDeterministicAcrossMapAndNameOrdering()
    {
        var first = StoryRuntime.BuildUi(
            Widget(), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject>(StringComparer.Ordinal)
            {
                ["WindowB"] = TalkWindow("WindowB"),
                ["WindowA"] = TalkWindow("WindowA"),
            }, new PyObject { ["dotween"] = new PyObject { ["defaultEaseType"] = 1L }, ["uiCamera"] = new PyObject { ["path"] = "UI/Camera" } },
            "shaders/ui.json", ["WindowB", "WindowA"], new PyObject { ["defaultEaseType"] = 1L });
        var second = StoryRuntime.BuildUi(
            Widget(), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject>(StringComparer.Ordinal)
            {
                ["WindowA"] = TalkWindow("WindowA"),
                ["WindowB"] = TalkWindow("WindowB"),
            }, new PyObject { ["dotween"] = new PyObject { ["defaultEaseType"] = 1L }, ["uiCamera"] = new PyObject { ["path"] = "UI/Camera" } },
            "shaders/ui.json", ["WindowA", "WindowB"], new PyObject { ["defaultEaseType"] = 1L });

        Assert.Equal(PyJson.Dumps(first), PyJson.Dumps(second));
    }

    [Fact]
    public void SceneRejectsEmptyDuplicateAndUnsafeCameraRenderers()
    {
        var args = new Func<string[], PyObject>(renderers => StoryRuntime.BuildScene(
            CameraManager(), new PyObject(), new PyObject(), new PyObject(), new PyObject(), new PyObject(),
            new Dictionary<string, PyObject>(), "shaders/index.json", renderers));

        Assert.Throws<InvalidDataException>(() => args([]));
        Assert.Throws<InvalidDataException>(() => args(["Renderer", "Renderer"]));
        Assert.Throws<InvalidDataException>(() => args(["../Renderer"]));
    }
}
