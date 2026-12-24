using System.Security.Cryptography;
using Xunit;
using static MoenotesAssets.AssetService;
using static MoenotesAssets.Tests.StoryRuntimeTests;

namespace MoenotesAssets.Tests;

public sealed partial class ProductionPlayerTests
{
    static PyObject TestUiManagerPrefab()
    {
        var cameraFields = new PyObject
        {
            ["m_Enabled"] = true,
            ["m_ClearFlags"] = 1L,
            ["m_BackGroundColor"] = White(),
            ["m_NormalizedViewPortRect"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["width"] = 1.0, ["height"] = 1.0 },
            ["near clip plane"] = 0.1,
            ["far clip plane"] = 100.0,
            ["field of view"] = 60.0,
            ["orthographic"] = false,
            ["orthographic size"] = 1.0,
            ["m_Depth"] = 0L,
            ["m_CullingMask"] = 0L,
            ["m_HDR"] = true,
            ["m_AllowMSAA"] = true,
        };
        cameraFields["type"] = "Camera";
        var additional = Component("MonoBehaviour", new PyObject
        {
            ["m_RenderPostProcessing"] = false,
            ["m_VolumeLayerMask"] = new PyObject { ["m_Bits"] = 1L },
            ["m_RendererIndex"] = 0L,
            ["m_Antialiasing"] = 0L,
            ["m_AntialiasingQuality"] = 0L,
            ["m_RenderShadows"] = false,
            ["m_RequiresDepthTextureOption"] = 0L,
            ["m_RequiresOpaqueTextureOption"] = 0L,
            ["m_CameraType"] = 0L,
            ["m_VolumeFrameworkUpdateModeOption"] = 0L,
            ["m_Dithering"] = false,
            ["m_StopNaN"] = false,
        }, "UniversalAdditionalCameraData");
        var root = TestNode("UIManager",
            Component("MonoBehaviour", new PyObject
            {
                ["_cameraController"] = new PyObject { ["gameObject"] = "UIManager" },
            }, "UIManager"),
            Component("MonoBehaviour", new PyObject
            {
                ["_uiCamera"] = new PyObject { ["gameObject"] = "UIManager/UICamera" },
                ["_uiCameraData"] = new PyObject { ["gameObject"] = "UIManager/UICamera" },
            }, "UICameraController"));
        return Prefab("EmbCommon/Prefab/UIManager", root, TestNode("UIManager/UICamera", cameraFields, additional));
    }

    static PyObject TestTransitionDocument() => new()
    {
        ["asset"] = "RuleTransitionSettings",
        ["name"] = "transition",
        ["_gradient"] = new PyObject(),
        ["_easingCurve"] = new PyObject
        {
            ["m_Curve"] = new List<object?> { new PyObject { ["weightedMode"] = 0L } },
        },
        ["_texture"] = new PyObject
        {
            ["texture"] = "transition/texture",
            ["name"] = "transition",
            ["width"] = 16L,
            ["height"] = 16L,
            ["mipCount"] = 1L,
            ["settings"] = new PyObject(),
        },
    };

    static PlayerApk WriteStoryApkData(string path, IReadOnlyDictionary<string, (PyObject Document, string DocumentName,
        IReadOnlyList<(string Name, string MediaType, byte[] Bytes)> Extra)> entries)
    {
        Directory.CreateDirectory(Path.Combine(path, "shaders"));
        File.WriteAllText(Path.Combine(path, "shaders", "mask.json"), "{}");
        var entryRows = new PyObject();
        foreach (var (key, item) in entries.OrderBy(pair => pair.Key, StringComparer.Ordinal))
        {
            var keyHash = Convert.ToHexStringLower(SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(key)));
            var document = PyJson.Minified(item.Document);
            var documentPath = $"story-runtime/entries/{keyHash}.json";
            var rows = new List<object?>();
            void Store(string name, string storedPath, string mediaType, byte[] bytes)
            {
                var digest = Convert.ToHexStringLower(SHA256.HashData(bytes));
                var target = Path.Combine(path, storedPath.Replace('/', Path.DirectorySeparatorChar));
                Directory.CreateDirectory(Path.GetDirectoryName(target)!);
                if (!File.Exists(target)) File.WriteAllBytes(target, bytes);
                else Assert.Equal(bytes, File.ReadAllBytes(target));
                rows.Add(new PyObject
                {
                    ["name"] = name,
                    ["path"] = storedPath,
                    ["mediaType"] = mediaType,
                    ["bytes"] = (long)bytes.Length,
                    ["sha256"] = digest,
                });
            }
            Store(item.DocumentName, documentPath, "application/json", document);
            foreach (var extra in item.Extra)
            {
                var digest = Convert.ToHexStringLower(SHA256.HashData(extra.Bytes));
                var stored = extra.Name.StartsWith("assets/", StringComparison.Ordinal)
                    ? "story-runtime/" + extra.Name
                    : $"story-runtime/shaders/{digest}{(extra.Name.EndsWith(".json", StringComparison.Ordinal) ? ".json" : ".glsl")}";
                Store(extra.Name, stored, extra.MediaType, extra.Bytes);
            }
            entryRows[key] = new PyObject { ["document"] = documentPath, ["artifacts"] = rows };
        }
        var manifest = new PyObject
        {
            ["format"] = 1L,
            ["apk"] = new PyObject { ["sha256"] = new string('a', 64), ["bytes"] = 12L, ["unityVersion"] = "test" },
            ["scripts"] = new PyObject { ["file"] = "test", ["classes"] = new List<object?> { new List<object?> { 1L, "test", "ns", "class" } } },
            ["resources"] = new PyObject(),
            ["runtimeSettings"] = new PyObject { ["dotweenSettings"] = new PyObject { ["defaultEaseType"] = 6L } },
            ["shaders"] = new List<object?> { new PyObject { ["name"] = "mask", ["parsed"] = "mask.json", ["source"] = "test", ["variants"] = new List<object?>() } },
            ["storyRuntime"] = new PyObject { ["entries"] = entryRows },
        };
        File.WriteAllBytes(Path.Combine(path, ApkData.Manifest), PyJson.Minified(manifest));
        return ProductionApk(path);
    }

    [Fact]
    public async Task StoryRuntimeLoadsEmbeddedApkEntriesWithoutCdnEmbKeysAndPassesSiteVerification()
    {
        using var dir = new TempDirectory();
        var png = FixturePng();
        var pngPath = $"assets/{Convert.ToHexStringLower(SHA256.HashData(png))}.png";
        var scene = TestScene();
        var camera = UnityTree.Obj(scene["cameraManager"]); camera["key"] = "EmbCommon/Prefab/CameraManager";
        var characters = UnityTree.Obj(scene["characterField"]); characters["key"] = "EmbCommon/Adv/Prefab/AdvCharacterField";
        var background = UnityTree.Obj(scene["backgroundField"]); background["key"] = "EmbCommon/Adv/Prefab/AdvBackgroundField";
        var volume = UnityTree.Obj(scene["globalVolume"]); volume["key"] = "EmbCommon/Adv/Prefab/AdvGlobalVolume";
        var widget = TestWidgetPrefab(pngPath);
        widget["shaders"] = new PyObject { ["index"] = "shaders/shaders.json", ["names"] = new List<object?> { "Text Shader" } };
        var window = TestWindowPrefab();
        var shaderArtifacts = TestShaderArtifacts().Select(item => (item.Name, item.MediaType, item.Bytes)).ToList();
        var entries = new Dictionary<string, (PyObject, string, IReadOnlyList<(string, string, byte[])>)>(StringComparer.Ordinal)
        {
            ["EmbCommon/Prefab/CameraManager"] = (camera, "prefab.json", []),
            ["EmbCommon/Adv/Prefab/AdvCharacterField"] = (characters, "prefab.json", []),
            ["EmbCommon/Adv/Prefab/AdvBackgroundField"] = (background, "prefab.json", []),
            ["EmbCommon/Adv/Prefab/AdvGlobalVolume"] = (volume, "prefab.json", []),
            ["EmbScene/Adv"] = (new PyObject
            {
                ["key"] = "EmbScene/Adv",
                ["nodes"] = new List<object?> { TestNode("SceneRoot") },
                ["shaders"] = new PyObject { ["index"] = "shaders/shaders.json", ["names"] = new List<object?>() },
                ["cameraRenderers"] = new List<object?> { "fixture" },
            }, "prefab.json", []),
            ["EmbUI/Prefab/UIAdvWidget"] = (widget, "prefab.json",
                [.. shaderArtifacts, (pngPath, "image/png", png)]),
            ["EmbCommon/Prefab/UIManager"] = (TestUiManagerPrefab(), "prefab.json", []),
            ["EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow"] = (window, "prefab.json", [.. shaderArtifacts]),
            ["EmbCommon/Adv/Settings/AdvPlayerSettings"] = (new PyObject
            {
                ["asset"] = "AdvPlayerSettings",
                ["name"] = "AdvPlayerSettings",
                ["_initializeEpisodes"] = new List<object?>(),
                ["_finalizeEpisodes"] = new List<object?>(),
                ["_focusDataSettingsMap"] = new PyObject { ["_list"] = new List<object?>() },
                ["_waitTalkTextUnitTime"] = 0.01,
                ["_minTalkDisplayTime"] = 0.1,
                ["_waitAfterVoiceTime"] = 0.01,
                ["_defaultTransitionAssetAddress"] = "transition",
            }, "asset.json", []),
            ["EmbCommon/Adv/Settings/AdvMasterIdSettings"] = (new PyObject
            {
                ["asset"] = "AdvMasterIdSettings",
                ["name"] = "AdvMasterIdSettings",
            }, "asset.json", []),
            ["Adv/Transition/transition"] = (TestTransitionDocument(), "asset.json", []),
        };
        var apk = WriteStoryApkData(Path.Combine(dir.Path, "apk-data"), entries);
        Assert.Equal(entries.Count, apk.Data.StoryRuntime.Count);
        var source = StorySource("tw", "zh-Hant");
        Assert.DoesNotContain(source.Catalog.Keys.Keys, key => key.StartsWith("Emb", StringComparison.Ordinal));
        var plan = Assert.Single(ProductionStories([source]));
        await using var service = new AssetService(new Config { DataDir = Path.Combine(dir.Path, "data"), CdnRoot = "https://cdn.invalid" });
        var documents = await service.BuildStoryRuntimesFromApk([StoryDocument(plan)], apk, CancellationToken.None);
        var site = Path.Combine(dir.Path, "site");
        Directory.CreateDirectory(site);
        var result = WriteProductionStories(site, documents, []);
        Assert.Equal(1, result.StoryCount);
    }
}
