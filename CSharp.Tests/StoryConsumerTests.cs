using System.Security.Cryptography;
using System.Text.Json.Nodes;
using Xunit;
using static MoenotesAssets.AssetService;
using static MoenotesAssets.Tests.StoryRuntimeTests;

namespace MoenotesAssets.Tests;

// An original, data-free dialogue fixture. Exercise the production aggregator and site writer rather than
// handing the JS consumer a second, hand-written approximation of their output.
public sealed partial class ProductionPlayerTests
{
    static PyObject Point(double x, double y) => new() { ["x"] = x, ["y"] = y };
    static PyObject White() => new() { ["r"] = 1.0, ["g"] = 1.0, ["b"] = 1.0, ["a"] = 1.0 };
    static PyObject TestNode(string path, params PyObject[] components) => new()
    {
        ["path"] = path,
        ["name"] = path[(path.LastIndexOf('/') + 1)..],
        ["active"] = true,
        ["layer"] = 0L,
        ["localPosition"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0 },
        ["localScale"] = new PyObject { ["x"] = 1.0, ["y"] = 1.0, ["z"] = 1.0 },
        ["localRotation"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0, ["w"] = 1.0 },
        ["rect"] = new PyObject
        {
            ["m_AnchorMin"] = Point(0, 0),
            ["m_AnchorMax"] = Point(1, 1),
            ["m_AnchoredPosition"] = Point(0, 0),
            ["m_SizeDelta"] = Point(0, 0),
            ["m_Pivot"] = Point(0.5, 0.5)
        },
        ["components"] = components.Cast<object?>().ToList(),
    };
    static PyObject Prefab(string key, params PyObject[] nodes) => new() { ["key"] = key, ["nodes"] = nodes.Cast<object?>().ToList() };
    static PlayerStoryArtifact TestArtifact(string path, byte[] bytes, string mime = "application/json") =>
        new(new(path, "test", mime, bytes.LongLength, Convert.ToHexStringLower(SHA256.HashData(bytes)), null), bytes);

    static byte[] FixturePng()
    {
        using var dir = new TempDirectory();
        var path = Path.Combine(dir.Path, "test.png");
        BinaryTools.Png(path, new byte[256 * 128 * 4], 256, 128);
        return File.ReadAllBytes(path);
    }

    static PyObject TestText(string text, string id = "0")
    {
        var component = TextComponent(text, id);
        var material = UnityTree.Obj(UnityTree.Obj(component["fields"])["m_sharedMaterial"]);
        var saved = UnityTree.Obj(UnityTree.Obj(material["fields"])["m_SavedProperties"]);
        saved["m_Floats"] = new[] { "_GradientScale", "_ScaleRatioA", "_ScaleRatioC" }.Select(key =>
            new PyObject { ["first"] = key, ["second"] = key == "_GradientScale" ? 5.0 : 1.0 }).ToList();
        component["class"] = "TextMeshProUGUI";
        return component;
    }

    static PyObject TestScene()
    {
        var camera = Prefab("CameraManager", TestNode("CameraManager"), TestNode("CameraManager/MainCamera", new PyObject
        {
            ["type"] = "Camera",
            ["near clip plane"] = 0.1,
            ["far clip plane"] = 200.0,
            ["m_BackGroundColor"] = White(),
            ["field of view"] = 50.0,
            ["orthographic"] = false,
            ["orthographic size"] = 1.0,
        }));
        var characters = Prefab("C", TestNode("C", new PyObject
        {
            ["class"] = "AdvCharacterField",
            ["_field"] = new PyObject { ["transform"] = "C" },
            ["_characterStages"] = new List<object?>(),
            ["_focusAnchors"] = new List<object?>(),
        }));
        var background = Prefab("B", TestNode("B", new PyObject
        {
            ["class"] = "AdvBackgroundField",
            ["_field"] = new PyObject { ["transform"] = "B" },
            ["_renderer"] = new PyObject { ["gameObject"] = "B" },
        }, new PyObject { ["type"] = "SpriteRenderer" }), TestNode("B/BaseRenderer", new PyObject { ["type"] = "MeshRenderer" },
            new PyObject { ["type"] = "MeshFilter", ["m_Mesh"] = null }));
        var volume = Prefab("G", TestNode("G", new PyObject
        {
            ["class"] = "AdvGlobalVolume",
            ["_allVolume"] = new PyObject { ["gameObject"] = "G" },
            ["_warmupObjects"] = new PyObject { ["gameObject"] = "G" },
        }, new PyObject { ["class"] = "Volume" }), TestNode("G/VolumeAll",
            new PyObject { ["class"] = "Volume", ["sharedProfile"] = null, ["weight"] = 0.0 }));
        var settings = new PyObject
        {
            ["_initializeEpisodes"] = new List<object?>(),
            ["_finalizeEpisodes"] = new List<object?>(),
            ["_focusDataSettingsMap"] = new PyObject { ["_list"] = new List<object?>() },
            ["_waitTalkTextUnitTime"] = 0.01,
            ["_minTalkDisplayTime"] = 0.1,
            ["_waitAfterVoiceTime"] = 0.01,
        };
        return StoryRuntime.BuildScene(camera, characters, background, volume, settings, new PyObject(),
            new Dictionary<string, PyObject>(), "shaders/shaders.json", ["fixture"]);
    }

    static PyObject TestWidgetPrefab(string png)
    {
        const string front = "UIAdvWidget/FrontCanvas", box = "UIAdvWidget/AdvLetterBoxCanvas";
        const string container = front + "/UISafeArea/UIContainer";
        var sprite = SpriteReference();
        sprite["sprite"] = png;
        var texture = UnityTree.Obj(sprite["texture"]);
        texture["path"] = png; texture["texture"] = png; texture["mipCount"] = 1L;
        texture["settings"] = new PyObject { ["m_FilterMode"] = 1L, ["m_WrapU"] = 1L, ["m_WrapV"] = 1L };
        var material = MaterialReference("Cover");
        var props = UnityTree.Obj(UnityTree.Obj(material["fields"])["m_SavedProperties"]);
        props["m_Colors"] = new List<object?> { new PyObject { ["first"] = "_Color", ["second"] = White() } };
        props["m_Floats"] = new List<object?> { new PyObject { ["first"] = "_Val", ["second"] = 1.0 },
            new PyObject { ["first"] = "_UseGradient", ["second"] = 0.0 } };
        var image = Component("Image", new PyObject
        {
            ["m_Enabled"] = true,
            ["m_Color"] = White(),
            ["m_Sprite"] = sprite,
            ["m_Material"] = material,
            ["m_Type"] = 0L,
            ["m_PreserveAspect"] = false,
            ["m_FillCenter"] = true,
            ["m_FillMethod"] = 0L,
            ["m_FillAmount"] = 1.0,
            ["m_UseSpriteMesh"] = false,
            ["m_PixelsPerUnitMultiplier"] = 1.0,
            ["m_Maskable"] = true
        });
        static PyObject Canvas(long mode) => Component("Canvas", new PyObject
        { ["m_Enabled"] = true, ["m_RenderMode"] = mode, ["m_PixelPerfect"] = false, ["m_SortingOrder"] = 1L });
        var scaler = Component("CanvasScaler", new PyObject
        {
            ["m_Enabled"] = true,
            ["m_UiScaleMode"] = 1L,
            ["m_ScreenMatchMode"] = 1L,
            ["m_ReferenceResolution"] = Point(1920, 1080),
            ["m_ReferencePixelsPerUnit"] = 100.0
        });
        var widget = Prefab("EmbUI/Prefab/UIAdvWidget", TestNode("UIAdvWidget"), TestNode(front, Canvas(1), scaler),
            TestNode(front + "/RuleTransition", image, Component("MonoBehaviour", new PyObject { ["_material"] = material }, "UIAdvRuleTransitionView")),
            TestNode(front + "/LocationVIew"), TestNode(front + "/LocationVIew/LocationText", TestText("")),
            TestNode(front + "/UISafeArea"), TestNode(container), TestNode(container + "/TalkView"), TestNode(container + "/TitleView"),
            TestNode(container + "/TitleView/Title"), TestNode(container + "/TitleView/Title/TitleText", TestText("")),
            TestNode(container + "/MenuView"), TestNode(container + "/MenuView/MenuEntryButton"),
            TestNode(box, Canvas(0)), TestNode(box + "/TopBand", image), TestNode(box + "/BottomBand", image));
        widget["widget"] = new PyObject { ["canvases"] = new List<object?> { new PyObject { ["path"] = front, ["sortingOrder"] = 1L } } };
        widget["videoAndStillCamera"] = new PyObject { ["path"] = "TestCamera" };
        widget["videoAndStillScreenImage"] = front + "/RuleTransition";
        return widget;
    }

    static PyObject TestWindowPrefab()
    {
        const string talk = "UIDefaultTalkWindow", content = talk + "/TalkArea/Content";
        return Prefab("EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow",
            TestNode(talk, Component("MonoBehaviour", new PyObject { ["_typingDelay"] = 0.05 }, "UIAdvTalkWindow")),
            TestNode(talk + "/TalkBackground", Component("CanvasGroup", new PyObject { ["m_Enabled"] = true, ["m_Alpha"] = 1.0 })),
            TestNode(talk + "/TalkArea"), TestNode(content), TestNode(content + "/Speaker"), TestNode(content + "/Speaker/Back"),
            TestNode(content + "/Speaker/Back/SpeakerText", TestText("")), TestNode(content + "/TalkText", TestText("", "9")),
            TestNode(content + "/TalkNextIndicator"), TestNode(content + "/AutoIcon"), TestNode(content + "/FastIcon"));
    }

    static PyObject TestUi(string png, IReadOnlyDictionary<string, PyObject>? framePrefabs,
        IReadOnlyDictionary<string, PyObject>? chatPrefabs)
    {
        var widget = TestWidgetPrefab(png);
        var window = TestWindowPrefab();
        return StoryRuntime.BuildUi(widget, window, new Dictionary<string, PyObject>(),
            new PyObject { ["uiCamera"] = new PyObject { ["path"] = "Camera" } }, "shaders/shaders.json", [],
            new PyObject { ["defaultEaseType"] = 6L }, chatWidgetPrefab: chatPrefabs == null ? null : ChatWidget(),
            auxiliaryPrefabs: chatPrefabs, framePrefabs: framePrefabs);
    }

    static (string Name, string MediaType, byte[] Bytes)[] TestShaderArtifacts()
    {
        var shader = AdvScene.BuildShaderOutput([new ShaderDump.Dump("Text Shader", "synthetic", new PyObject
        {
            ["name"] = "Text Shader", ["subShaders"] = new List<object?> { new PyObject { ["passes"] = new List<object?>
                { new PyObject { ["state"] = new PyObject() } } } }, ["properties"] = new List<object?>(),
        }, [new("Text_Shader/gles3/test.glsl", 0, 0, "vertex", [],
            "#ifdef VERTEX\n#version 300 es\nvoid main(){gl_Position=vec4(0.0);}\n#endif\n#ifdef FRAGMENT\n#version 300 es\nprecision mediump float;out vec4 c;void main(){c=vec4(1.0);}\n#endif\n"u8.ToArray())])]);
        return [.. shader.Files.Select(pair => (pair.Key, pair.Value.MediaType, pair.Value.Bytes))];
    }

    static PlayerStoryRuntime RuntimeDocuments(AdvStory.Episode episode, IReadOnlyDictionary<string, PyObject>? frames = null,
        IReadOnlyDictionary<string, PyObject>? chats = null)
    {
        var png = FixturePng();
        var path = $"assets/{Convert.ToHexStringLower(SHA256.HashData(png))}.png";
        var ui = TestUi(path, frames, chats);
        var scene = TestScene();
        var artifacts = TestShaderArtifacts().Select(item => TestArtifact(item.Name, item.Bytes, item.MediaType)).ToList();
        artifacts.Add(TestArtifact(path, png, "image/png"));
        var fonts = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        var languages = new Dictionary<string, PyObject>(StringComparer.Ordinal);
        foreach (var (locale, field) in new[] { ("ja", "japanese"), ("en", "english"), ("zh-Hant", "traditionalChinese"),
            ("zh-Hans", "simplifiedChinese"), ("ko", "korean") })
        {
            var texts = RuntimeTextBindings(episode, Master(), locale, ui);
            fonts[locale] = StoryRuntime.BuildOpenFonts(locale, ui, texts, framePrefabs: frames,
                resolveText: id => UnityTree.Str(UnityTree.Obj(episode.Text[id])[field]));
            languages[locale] = StoryRuntime.BuildLanguage(locale, field);
        }
        return new(scene, ui, fonts, languages, [new("widget", ui, [.. artifacts])]);
    }

    [Fact]
    public void ProductionStoryDoesNotPublishUiEmbeddedPrefabTexturesAsRootLogicalFiles()
    {
        using var dir = new TempDirectory();
        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant")]));
        var document = StoryDocument(plan);
        var png = FixturePng();
        var pngPath = $"assets/{Convert.ToHexStringLower(SHA256.HashData(png))}.png";
        var talk = "UIDefaultTalkWindow";
        var window = Prefab("EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow",
            TestNode(talk, Component("MonoBehaviour", new PyObject { ["_typingDelay"] = 0.05, ["texture"] = pngPath }, "UIAdvTalkWindow")));
        var runtime = document.Runtime!;
        runtime = runtime with
        {
            Prefabs = [.. runtime.Prefabs,
            new("EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow", window, [TestArtifact(pngPath, png, "image/png")])]
        };
        WriteProductionStories(dir.Path, [document with { Runtime = runtime }], []);

        var files = JsonNode.Parse(File.ReadAllBytes(Path.Combine(dir.Path, "stories", "1.json")))!["files"]!.AsObject();
        Assert.DoesNotContain(pngPath, files.Select(pair => pair.Key));
        Assert.Contains("ui/" + pngPath, files.Select(pair => pair.Key));
    }

    [Fact]
    public void EmbeddedStoryResourceExportPreservesApkStoryRuntimeArtifacts()
    {
        const string key = "EmbUI/Prefab/Parts/Adv/Talk/UICenterTalkWindow";
        var docBytes = PyJson.Minified(new PyObject { ["key"] = key, ["nodes"] = new List<object?>() });
        var docSha = Convert.ToHexStringLower(SHA256.HashData(docBytes));
        var entry = new ApkData.StoryRuntimeEntry(
            key,
            "prefab.json",
            docBytes,
            [new ApkData.StoryRuntimeArtifact("prefab.json", "application/json", docBytes, docSha)]);
        var resource = new AdvStory.Resource("talkwindow", key, true);

        var exported = EmbeddedStoryResourceExport(resource, entry);
        Assert.Equal(resource, exported.Resource);
        var artifact = Assert.Single(exported.Artifacts);
        Assert.Equal("prefab.json", artifact.Artifact.Name);
        Assert.Equal("application/json", artifact.Artifact.MediaType);
        Assert.Equal(docSha, artifact.Artifact.Sha256);
        Assert.Equal(docBytes, artifact.Bytes);
    }

    private sealed class PlayerFactAttribute : FactAttribute
    {
        public PlayerFactAttribute()
        {
            if (string.IsNullOrEmpty(Environment.GetEnvironmentVariable("MOENOTES_PLAYER_SOURCE")))
                Skip = "Set MOENOTES_PLAYER_SOURCE to the local ournotes-player 0.1.8 package";
        }
    }

    [PlayerFact]
    public async Task OfficialValidatorAndHeadlessConsumerReadProductionWriterOutput()
    {
        var root = Path.GetFullPath(Environment.GetEnvironmentVariable("MOENOTES_PLAYER_SOURCE")!);
        Assert.Equal("0.1.8", (string?)JsonNode.Parse(File.ReadAllBytes(Path.Combine(root, "package.json")))!["version"]);
        using var dir = new TempDirectory();
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(60));
        var plan = Assert.Single(ProductionStories([StorySource("tw", "zh-Hant")]));
        WriteProductionStories(dir.Path, [StoryDocument(plan)], []);
        var runner = Path.Combine(AppContext.BaseDirectory, "Data", "story-consumer.mjs");
        var report = await Processes.Run("node", [runner, root, dir.Path], timeout.Token);
        Assert.Contains("validated by ournotes-player", report);
        Assert.Equal(5, report.Split("reached first Talk and disposed").Length - 1);
    }
}
