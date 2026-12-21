using MoenotesAssets;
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

    static PyObject CameraManager() => new()
    {
        ["nodes"] = new List<object?>
        {
            Node("CameraManager", "Camera"),
            Node("CameraManager/MainCamera", "Camera"),
        },
    };

    static PyObject Widget(bool includeLetterBox = true, string resourceKey = "z")
    {
        var nodes = new List<object?>
        {
            Node("UIAdvWidget"),
            Node("UIAdvWidget/FrontCanvas"),
            Node("UIAdvWidget/FrontCanvas/Layer"),
            Node("UIAdvWidget/FrontCanvas/UISafeArea"),
            Node("UIAdvWidget/FrontCanvas/UISafeArea/UIContainer"),
            Node("UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView"),
        };
        if (includeLetterBox) nodes.Add(Node("UIAdvWidget/AdvLetterBoxCanvas"));
        return new PyObject
        {
            ["nodes"] = nodes,
            ["sprites"] = new PyObject { [resourceKey] = new PyObject { ["value"] = resourceKey } },
            ["widget"] = new PyObject { ["real"] = true },
            ["letterBoxSprite"] = "letterbox",
            ["videoAndStillCamera"] = new PyObject { ["path"] = "UIAdvWidget/VideoCamera" },
            ["videoAndStillScreenImage"] = "UIAdvWidget/VideoScreen",
        };
    }

    static PyObject TalkWindow(string name) => new()
    {
        ["nodes"] = new List<object?>
        {
            Node(name),
            Node($"{name}/Text"),
        },
        ["materials"] = new PyObject { [$"{name}-material"] = new PyObject { ["source"] = name } },
    };

    static PyObject ValidFonts(string locale, string text = "Hello") => new()
    {
        ["format"] = "ournotes.story-fonts/1", ["language"] = locale, ["source"] = "open",
        ["fonts"] = new PyObject { ["open"] = new PyObject() }, ["textures"] = new PyObject(),
        ["materials"] = new PyObject { ["open"] = new PyObject() }, ["materialKeywords"] = new PyObject(),
        ["texts"] = new PyObject
        {
            ["UIAdvWidget/FrontCanvas/Text"] = new PyObject
            {
                ["class"] = "TextMeshProUGUI", ["enabled"] = true, ["fontAsset"] = "open", ["material"] = "open",
                ["localized"] = new PyObject { ["fontAsset"] = "open", ["material"] = "open", ["lineSpacing"] = 0L },
                ["m_fontSize"] = 32L, ["m_text"] = text,
            }
        },
        ["coverage"] = new PyObject { ["characters"] = (long)text.Distinct().Count(), ["missing"] = new List<object?>() },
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

    static PyObject Ui() => StoryRuntime.BuildUi(
        Widget(), TalkWindow("UIDefaultTalkWindow"),
        new Dictionary<string, PyObject>(StringComparer.Ordinal) { ["CustomWindow"] = TalkWindow("CustomWindow") },
        new PyObject { ["dotween"] = new PyObject { ["real"] = true }, ["uiCamera"] = new PyObject { ["path"] = "UI/Camera" } },
        "shaders/ui.json", ["CustomWindow"]);

    static (PyObject Story, PyObject Scene, PyObject Ui, PyObject Fonts, PyObject Language) Documents()
    {
        var story = new PyObject { ["episode"] = "episode.json", ["scene"] = "scene.json", ["ui"] = "ui/ui.json" };
        var scene = Scene();
        var ui = Ui();
        var fonts = ValidFonts("ja", "Hello 😀");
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
        Assert.True(Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView/UIDefaultTalkWindow") >
            Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView"));
        Assert.True(Array.IndexOf(uiPaths, "UIAdvWidget/FrontCanvas/UISafeArea/UIContainer/TalkView/UIDefaultTalkWindow") <
            Array.IndexOf(uiPaths, "UIAdvWidget/AdvLetterBoxCanvas"));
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
    public void OpenFontCoverageCountsUniqueUnicodeScalarsAndClonesTexts()
    {
        var texts = new PyObject
        {
            ["Story/Text"] = new PyObject { ["text"] = "A😀A" },
            ["Story/Other"] = "😀B",
        };
        var fonts = StoryRuntime.BuildOpenFonts("zh-Hans", texts);
        texts["Story/Other"] = "changed";

        Assert.Equal(3L, UnityTree.Obj(fonts["coverage"]!)["characters"]);
        Assert.Empty(UnityTree.List(UnityTree.Obj(fonts["coverage"]!)["missing"]!));
        Assert.Equal("😀B", UnityTree.Obj(fonts["texts"]!)["Story/Other"]);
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
            Widget(resourceKey: "z"), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject>(StringComparer.Ordinal)
            {
                ["WindowB"] = TalkWindow("WindowB"),
                ["WindowA"] = TalkWindow("WindowA"),
            }, null, "shaders/ui.json", ["WindowB", "WindowA"]);
        var second = StoryRuntime.BuildUi(
            Widget(resourceKey: "z"), TalkWindow("UIDefaultTalkWindow"),
            new Dictionary<string, PyObject>(StringComparer.Ordinal)
            {
                ["WindowA"] = TalkWindow("WindowA"),
                ["WindowB"] = TalkWindow("WindowB"),
            }, null, "shaders/ui.json", ["WindowA", "WindowB"]);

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
