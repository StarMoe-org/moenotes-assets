using System.Security.Cryptography;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using MoenotesAssets;
using Xunit;

namespace MoenotesAssets.Tests;

public sealed class AdvSceneTests
{
    [Fact]
    public void NormalizeTypedTreeSortsFieldsPreservesValuesAndResolvesSyntheticPPtrs()
    {
        var source = new PyObject
        {
            ["z"] = new List<object?> { 2L, true, "last" },
            ["m_Ref"] = new PyObject { ["m_PathID"] = 9L, ["m_FileID"] = 1L },
            ["a"] = new PyObject { ["y"] = 3.5, ["x"] = 1L },
            ["bytes"] = new byte[] { 0, 127, 255 },
        };

        var result = UnityTree.Obj(AdvScene.NormalizeTypedTree(source, pointer => new PyObject
        {
            ["$ref"] = new PyObject { ["type"] = "Material", ["file"] = "CAB-main", ["pathId"] = pointer["m_PathID"] },
        }));

        Assert.Equal(new[] { "a", "bytes", "m_Ref", "z" }, result.Keys);
        Assert.Equal(new object?[] { 0L, 127L, 255L }, UnityTree.List(result["bytes"]));
        Assert.Equal(new object?[] { 2L, true, "last" }, UnityTree.List(result["z"]));
        var reference = UnityTree.Obj(result["m_Ref"]);
        Assert.Equal("Material", UnityTree.Obj(reference["$ref"])["type"]);
        Assert.Equal("{\"a\":{\"x\":1,\"y\":3.5},\"bytes\":[0,127,255],\"m_Ref\":{\"$ref\":{\"file\":\"CAB-main\",\"pathId\":9,\"type\":\"Material\"}},\"z\":[2,true,\"last\"]}",
            System.Text.Encoding.UTF8.GetString(PyJson.Minified(result)));
    }

    [Fact]
    public void NormalizeTypedTreeKeepsInfinitiesAndNormalizesNaNToZero()
    {
        var source = new PyObject
        {
            ["slope"] = float.PositiveInfinity,
            ["negSlope"] = float.NegativeInfinity,
            ["uninit"] = float.NaN,
            ["finite"] = 1.25f,
            ["values"] = new List<object?> { double.NaN, float.NaN, double.NegativeInfinity, 3L },
        };

        var result = UnityTree.Obj(AdvScene.NormalizeTypedTree(source, _ => null));
        Assert.Equal(float.PositiveInfinity, Assert.IsType<float>(result["slope"]));
        Assert.Equal(float.NegativeInfinity, Assert.IsType<float>(result["negSlope"]));
        Assert.Equal(0f, Assert.IsType<float>(result["uninit"]));
        Assert.Equal(1.25f, Assert.IsType<float>(result["finite"]));
        Assert.Equal(new object?[] { 0d, 0f, double.NegativeInfinity, 3L }, UnityTree.List(result["values"]));

        var json = System.Text.Encoding.UTF8.GetString(PyJson.Minified(result));
        Assert.DoesNotContain("NaN", json);
        Assert.Contains("\"slope\":1e999", json);
        Assert.Contains("\"negSlope\":-1e999", json);
        var parsed = UnityTree.Obj(PyJson.Parse(System.Text.Encoding.UTF8.GetBytes(json)));
        Assert.True(double.IsPositiveInfinity((double)parsed["slope"]!));
        Assert.True(double.IsNegativeInfinity((double)parsed["negSlope"]!));
        Assert.Equal(0L, parsed["uninit"]);
    }

    [Theory]
    [InlineData("Adv/PostEffect/Test", "VolumeProfile")]
    [InlineData("Adv/Transition/Test", "RuleTransitionSettings")]
    [InlineData("Adv/Timeline/Test", "TimelineAsset")]
    [InlineData("Adv/Chat/Icon/Test", "Sprite")]
    [InlineData("Adv/Chat/Stamp/Test", "Sprite")]
    [InlineData("EmbCommon/Adv/Settings/AdvPlayerSettings", "AdvPlayerSettings")]
    [InlineData("EmbCommon/Adv/Settings/AdvMasterIdSettings", "AdvMasterIdSettings")]
    [InlineData("Adv/Chat/Icons/Test", "GameObject")]
    [InlineData("Other/Adv/PostEffect/Test", "GameObject")]
    [InlineData("Adv/posteffect/Test", "GameObject")]
    public void ContainerSelectionUsesOnlyExpectedStoryKeyPrefixes(string key, string expected) =>
        Assert.Equal(expected, AdvScene.ExpectedContainerType(key));

    [Fact]
    public void ProfileResolvesComponentParametersInTheirOwnScopeAndRejectsMalformedReferences()
    {
        var pointer = new PyObject { ["m_FileID"] = 1L, ["m_PathID"] = -7L };
        var pointers = new List<object?> { pointer };
        var profile = new PyObject { ["m_Name"] = "Profile", ["components"] = pointers };
        var bloom = new PyObject
        {
            ["m_Name"] = "Bloom instance",
            ["active"] = false,
            ["intensity"] = new PyObject { ["m_OverrideState"] = true, ["m_Value"] = 0.125 },
            ["dirtTexture"] = new PyObject { ["m_OverrideState"] = false, ["m_Value"] = pointer },
        };
        PyObject Project() => AdvScene.ProjectScriptable("VolumeProfile", profile,
            _ => throw new InvalidOperationException("Unexpected profile field"), p =>
            {
                Assert.Equal(-7L, p["m_PathID"]);
                return AdvScene.ProjectScriptable("Bloom", bloom,
                    value => AdvScene.NormalizeTypedTree(value, _ => new PyObject { ["texture"] = "test.png" }),
                    _ => throw new InvalidOperationException(), volumeComponent: true);
            });
        var projected = Project();
        Assert.Equal("VolumeProfile", projected["asset"]);
        Assert.Equal("Profile", projected["name"]);
        var component = UnityTree.Obj(Assert.Single(UnityTree.List(projected["components"])));
        Assert.Equal("Bloom", component["asset"]);
        Assert.Equal(false, component["active"]);
        Assert.Equal(true, UnityTree.Obj(component["intensity"])["m_OverrideState"]);
        Assert.Equal(0.125, UnityTree.Obj(component["intensity"])["m_Value"]);
        Assert.Equal(false, UnityTree.Obj(component["dirtTexture"])["m_OverrideState"]);
        Assert.Equal("test.png", UnityTree.Obj(UnityTree.Obj(component["dirtTexture"])["m_Value"])["texture"]);
        pointers.Add(pointer);
        Assert.Throws<InvalidDataException>(() => Project());
        pointers.RemoveAt(1);
        bloom["active"] = null;
        Assert.Throws<InvalidDataException>(() => Project());
        bloom["active"] = 1L;
        pointer["m_PathID"] = 0L;
        Assert.Throws<InvalidDataException>(() => Project());
        profile["components"] = null;
        Assert.Throws<InvalidDataException>(() => Project());
    }

    [Fact]
    public void ShaderIndexUsesCanonicalOrderingAndContainsEveryParsedAndVariantArtifact()
    {
        static ShaderDump.Dump Dump(string name, params ShaderDump.Variant[] variants) => new(
            name,
            $"{name}.assets",
            new PyObject { ["name"] = name, ["properties"] = new List<object?>() },
            variants.ToList());

        var zeta = Dump("Zeta", new ShaderDump.Variant("Zeta/gles3/z.glsl", 0, 0, "vertex", ["Z"], System.Text.Encoding.UTF8.GetBytes("z\r\n")),
            new ShaderDump.Variant("Zeta/gles3/a.glsl", 0, 0, "fragment", ["A"], System.Text.Encoding.UTF8.GetBytes("a\n")));
        var alpha = Dump("Alpha", new ShaderDump.Variant("Alpha/gles3/main.glsl", 0, 0, "vertex", [], System.Text.Encoding.UTF8.GetBytes("alpha")));

        var output = AdvScene.BuildShaderOutput([zeta, alpha]);
        Assert.Equal(new[] { "shaders/Alpha.json", "shaders/Alpha/gles3/main.glsl", "shaders/Zeta.json", "shaders/Zeta/gles3/a.glsl", "shaders/Zeta/gles3/z.glsl", "shaders/shaders.json" }, output.Files.Keys);
        Assert.Equal("application/json", output.Files["shaders/shaders.json"].MediaType);
        Assert.Equal("text/plain; charset=utf-8", output.Files["shaders/Zeta/gles3/z.glsl"].MediaType);
        Assert.Equal(System.Text.Encoding.UTF8.GetBytes("z\n"), output.Files["shaders/Zeta/gles3/z.glsl"].Bytes);

        var index = output.Index.Select(UnityTree.Obj).ToArray();
        Assert.Equal(new[] { "Alpha", "Zeta" }, index.Select(item => item["name"]));
        Assert.Equal(new[] { "Zeta/gles3/a.glsl", "Zeta/gles3/z.glsl" },
            UnityTree.List(index[1]["variants"]).Select(value => UnityTree.Str(UnityTree.Obj(value)["file"])));
        foreach (var record in index)
        {
            var parsed = $"shaders/{UnityTree.Str(record["parsed"])}";
            Assert.Contains(parsed, output.Files.Keys);
            foreach (var variant in UnityTree.List(record["variants"]))
                Assert.Contains($"shaders/{UnityTree.Str(UnityTree.Obj(variant)["file"])}", output.Files.Keys);
        }

        var serializedIndex = System.Text.Encoding.UTF8.GetString(output.Files["shaders/shaders.json"].Bytes);
        Assert.Equal(System.Text.Encoding.UTF8.GetString(PyJson.Minified(output.Index)), serializedIndex);
    }

    [Theory]
    [InlineData("../escape.glsl")]
    [InlineData("/absolute.glsl")]
    [InlineData("folder\\escape.glsl")]
    [InlineData("folder//empty.glsl")]
    public void ShaderIndexRejectsUnsafeVariantLogicalPaths(string path)
    {
        var dump = new ShaderDump.Dump("Synthetic", "synthetic.assets",
            new PyObject { ["name"] = "Synthetic" },
            [new ShaderDump.Variant(path, 0, 0, "vertex", [], [1, 2, 3])]);
        Assert.Throws<InvalidDataException>(() => AdvScene.BuildShaderOutput([dump]));
    }

    [Fact]
    public void DuplicateShaderNamesFailClosedWhenParsedOrVariantDataDisagree()
    {
        static ShaderDump.Dump Dump(string source, string parsedExtra, byte code) => new(
            "Duplicate", source,
            new PyObject { ["name"] = "Duplicate", ["extra"] = parsedExtra },
            [new ShaderDump.Variant("Duplicate/gles3/main.glsl", 0, 0, "vertex", [], [code])]);

        var first = Dump("one.assets", "same", 7);
        Assert.Throws<InvalidDataException>(() => AdvScene.MergeShaderDump(first, Dump("two.assets", "different", 7)));
        Assert.Throws<InvalidDataException>(() => AdvScene.MergeShaderDump(first, Dump("two.assets", "same", 8)));
        var same = AdvScene.MergeShaderDump(first, Dump("two.assets", "same", 7));
        Assert.Equal("one.assets", same.Source);
    }

    [Fact]
    public void SpriteMetadataProjectionUsesEffectiveRenderDataAndRejectsMissingFields()
    {
        static PyObject Vector(params (string Name, double Value)[] fields)
        {
            var result = new PyObject();
            foreach (var (name, value) in fields) result[name] = value;
            return result;
        }

        var spriteFields = new PyObject
        {
            ["m_Rect"] = Vector(("x", 0), ("y", 0), ("width", 64), ("height", 32)),
            ["m_Border"] = Vector(("x", 1), ("y", 2), ("z", 3), ("w", 4)),
            ["m_Pivot"] = Vector(("x", 0.25), ("y", 0.75)),
            ["m_PixelsToUnits"] = 100d,
        };
        // Distinct atlas-space values ensure the projection uses the supplied effective renderData.
        var atlasRenderData = new PyObject
        {
            ["textureRect"] = Vector(("x", 128), ("y", 32), ("width", 64), ("height", 32)),
            ["textureRectOffset"] = Vector(("x", -3), ("y", 5)),
            ["settingsRaw"] = 13L,
        };

        var projected = AdvScene.ProjectSpriteMetadata(spriteFields, atlasRenderData);
        Assert.Equal(new[] { "rect", "border", "pivot", "pixelsPerUnit", "pixelsToUnits", "textureRect", "textureRectOffset", "settingsRaw" }, projected.Keys);
        Assert.Equal(100d, projected["pixelsToUnits"]);
        Assert.Equal(64d, UnityTree.Obj(projected["rect"])["width"]);
        Assert.Equal(3d, UnityTree.Obj(projected["border"])["z"]);
        Assert.Equal(0.75d, UnityTree.Obj(projected["pivot"])["y"]);
        Assert.Equal(100d, projected["pixelsPerUnit"]);
        Assert.Equal(128d, UnityTree.Obj(projected["textureRect"])["x"]);
        Assert.Equal(-3d, UnityTree.Obj(projected["textureRectOffset"])["x"]);
        Assert.Equal(13L, projected["settingsRaw"]);

        var missingSpriteField = new PyObject
        {
            ["m_Rect"] = spriteFields["m_Rect"],
            ["m_Border"] = spriteFields["m_Border"],
            ["m_Pivot"] = spriteFields["m_Pivot"],
        };
        Assert.Throws<InvalidDataException>(() => AdvScene.ProjectSpriteMetadata(missingSpriteField, atlasRenderData));
        var missingAtlasField = new PyObject
        {
            ["textureRect"] = atlasRenderData["textureRect"],
            ["textureRectOffset"] = atlasRenderData["textureRectOffset"],
        };
        Assert.Throws<InvalidDataException>(() => AdvScene.ProjectSpriteMetadata(spriteFields, missingAtlasField));
    }

    [Fact]
    public void BrowserFontProjectionPreservesRealTypetreeAndRejectsMissingIdentity()
    {
        static PyObject Reference(string type, string name, long pathId) => new()
        {
            ["$ref"] = new PyObject { ["type"] = type, ["file"] = "ui.assets", ["pathId"] = pathId, ["name"] = name },
            ["material"] = type == "Material" ? name : null,
            ["fields"] = new PyObject(),
        };

        static PyObject FontFields() => new()
        {
            ["m_FaceInfo"] = new PyObject
            {
                ["m_FamilyName"] = "Story Serif",
                ["m_StyleName"] = "Bold Italic",
                ["m_PointSize"] = 36.0,
                ["m_Scale"] = 1.25,
                ["m_UnitsPerEM"] = 2048L,
                ["m_LineHeight"] = 44.0,
                ["m_AscentLine"] = 31.0,
                ["m_CapLine"] = 25.0,
                ["m_MeanLine"] = 19.0,
                ["m_Baseline"] = 0.0,
                ["m_DescentLine"] = -9.0,
                ["m_SuperscriptOffset"] = 12.0,
                ["m_SuperscriptSize"] = 0.5,
                ["m_SubscriptOffset"] = -5.0,
                ["m_SubscriptSize"] = 0.5,
                ["m_UnderlineOffset"] = -2.0,
                ["m_UnderlineThickness"] = 1.5,
                ["m_StrikethroughOffset"] = 10.0,
                ["m_StrikethroughThickness"] = 1.5,
                ["m_TabWidth"] = 18.0,
            },
            ["m_AtlasWidth"] = 2048L,
            ["m_AtlasHeight"] = 1024L,
            ["m_AtlasPadding"] = 7L,
            ["m_AtlasRenderMode"] = 4169L,
            ["m_AtlasPopulationMode"] = 1L,
            ["m_AtlasTextures"] = new List<object?> { Reference("Texture2D", "StoryAtlas", 80) },
            ["normalStyle"] = 0.125,
            ["normalSpacingOffset"] = 0.25,
            ["boldStyle"] = 0.75,
            ["boldSpacing"] = 1.5,
            ["italicStyle"] = 2L,
            ["tabSize"] = 5.0,
            ["m_Material"] = Reference("Material", "Story Font Material", 90),
            ["m_FallbackFontAssetTable"] = new List<object?> { Reference("TMP_FontAsset", "Story Fallback", 91) },
            ["m_FontFeatureTable"] = new PyObject
            {
                ["m_GlyphPairAdjustmentRecords"] = new List<object?> { new PyObject { ["firstGlyph"] = 12L, ["secondGlyph"] = 14L, ["value"] = 0.125 } },
            },
            ["m_CharacterTable"] = new List<object?> { new PyObject { ["m_Unicode"] = 65L, ["m_GlyphIndex"] = 12L } },
            ["m_GlyphTable"] = new List<object?> { new PyObject { ["m_Index"] = 12L, ["m_Metrics"] = new PyObject { ["width"] = 20.0 } } },
            ["m_RuntimeCharacterTable"] = new List<object?> { new PyObject { ["m_Unicode"] = 66L } },
            ["m_RuntimeGlyphTable"] = new List<object?> { new PyObject { ["m_Index"] = 13L } },
            ["m_CreationSettings"] = new PyObject { ["characterSequence"] = "AB" },
        };

        var source = FontFields();
        static string Canonical(object? value) => System.Text.Encoding.UTF8.GetString(PyJson.Minified(
            AdvScene.NormalizeTypedTree(value, _ => throw new InvalidDataException("Unexpected raw PPtr in synthetic font fields"))));

        var projected = AdvScene.ProjectBrowserFontRecord(source, "synthetic font");
        Assert.Equal("Story Serif", UnityTree.Obj(projected["browser"])["family"]);
        Assert.Equal("700", UnityTree.Obj(projected["browser"])["weight"]);
        Assert.Equal("italic", UnityTree.Obj(projected["browser"])["style"]);
        Assert.Equal(36.0, UnityTree.Obj(projected["faceInfo"])["m_PointSize"]);
        Assert.Equal(7L, projected["atlasPadding"]);
        Assert.Equal(4169L, projected["atlasRenderMode"]);
        Assert.Equal(2048L, projected["atlasWidth"]);
        Assert.Equal(1024L, projected["atlasHeight"]);
        Assert.Equal(1L, projected["atlasPopulationMode"]);
        Assert.Empty(UnityTree.List(projected["atlases"]!));
        Assert.Empty(UnityTree.Obj(projected["characters"]!));
        Assert.Empty(UnityTree.Obj(projected["glyphs"]!));
        Assert.Equal(0L, projected["glyphPairAdjustmentRecords"]);
        Assert.Equal(source["normalStyle"], projected["normalStyle"]);
        Assert.Equal(source["normalSpacingOffset"], projected["normalSpacingOffset"]);
        Assert.Equal(source["boldStyle"], projected["boldStyle"]);
        Assert.Equal(source["boldSpacing"], projected["boldSpacing"]);
        Assert.Equal(source["italicStyle"], projected["italicStyle"]);
        Assert.Equal(source["tabSize"], projected["tabSize"]);
        Assert.Equal(Canonical(source["m_FaceInfo"]), Canonical(projected["faceInfo"]));
        Assert.Empty(UnityTree.List(projected["atlases"]!));
        Assert.Empty(UnityTree.Obj(projected["characters"]!));
        Assert.Empty(UnityTree.Obj(projected["glyphs"]!));
        Assert.Empty(UnityTree.List(projected["runtimeCharacters"]!));
        Assert.Null(projected["runtimeGlyphs"]);
        Assert.Empty(UnityTree.List(projected["fallbacks"]!));
        Assert.Equal(0L, projected["glyphPairAdjustmentRecords"]);
        Assert.Equal("AB", projected["subset"]);
        var materialRef = UnityTree.Obj(projected["materialRef"]);
        Assert.Equal("Material", UnityTree.Obj(materialRef["$ref"])["type"]);
        Assert.Equal(90L, UnityTree.Obj(materialRef["$ref"])["pathId"]);
        Assert.Equal("Story Font Material", projected["material"]);
        var fontReference = new PyObject
        {
            ["$ref"] = new PyObject { ["type"] = "TMP_FontAsset", ["file"] = "ui.assets", ["pathId"] = 92L, ["name"] = "Story Serif" },
            ["fontRecord"] = projected,
        };
        var ui = new PyObject
        {
            ["nodes"] = new List<object?>
            {
                new PyObject
                {
                    ["path"] = "Root/Text",
                    ["textMeshPro"] = new PyObject
                    {
                        ["m_fontAsset"] = fontReference, ["m_sharedMaterial"] = materialRef,
                        ["m_fontSize"] = 36.0, ["m_text"] = "A", ["m_Enabled"] = true,
                        ["m_enableAutoSizing"] = false, ["m_fontSizeMin"] = 12.0, ["m_fontSizeMax"] = 48.0,
                        ["m_fontSizeBase"] = 36.0, ["m_lineSpacing"] = 0.0, ["m_lineSpacingMax"] = 0.0, ["m_charWidthMaxAdj"] = 0.0,
                        ["m_fontStyle"] = 0L, ["m_HorizontalAlignment"] = 2L, ["m_VerticalAlignment"] = 512L,
                        ["m_characterSpacing"] = 0.0, ["m_wordSpacing"] = 0.0, ["m_paragraphSpacing"] = 0.0,
                        ["m_TextWrappingMode"] = 0L, ["m_overflowMode"] = 0L, ["m_isRichText"] = true,
                        ["m_parseCtrlCharacters"] = true, ["m_overrideHtmlColors"] = false,
                        ["m_useMaxVisibleDescender"] = true, ["m_margin"] = new PyObject { ["x"] = 0.0, ["y"] = 0.0, ["z"] = 0.0, ["w"] = 0.0 },
                        ["m_ActiveFontFeatures"] = new List<object?>(), ["m_isOrthographic"] = true,
                        ["m_isRightToLeft"] = false, ["m_enableVertexGradient"] = false,
                        ["m_characterHorizontalScale"] = 1.0, ["m_horizontalMapping"] = 0L,
                        ["m_verticalMapping"] = 0L, ["m_enableExtraPadding"] = false,
                        ["m_fontColor"] = new PyObject { ["r"] = 1.0, ["g"] = 1.0, ["b"] = 1.0, ["a"] = 1.0 },
                    },
                },
            },
            ["materials"] = new PyObject { ["Story Font Material"] = new PyObject { ["textures"] = new PyObject() } },
            ["textures"] = new PyObject(),
            ["materialKeywords"] = new PyObject { ["Story Font Material"] = new List<object?>() },
        };
        var localized = new PyObject { ["Root/Text"] = new PyObject { ["id"] = "font-test", ["text"] = "A" } };
        var openFonts = StoryRuntime.BuildOpenFonts("en", ui, localized);
        Assert.Equal("ournotes.story-fonts/1", openFonts["format"]);
        Assert.True(UnityTree.Obj(openFonts["fonts"]).ContainsKey("Story Serif"));

        var signed = FontFields();
        var signedPointer = UnityTree.Obj(UnityTree.Obj(signed["m_Material"])["$ref"]);
        signedPointer["pathId"] = -90L;
        Assert.Equal("Story Font Material", AdvScene.ProjectBrowserFontRecord(signed, "signed path")["material"]);
        signedPointer["pathId"] = 0L;
        Assert.Throws<InvalidDataException>(() => AdvScene.ProjectBrowserFontRecord(signed, "null path"));

        var missingFace = FontFields();
        missingFace["m_FaceInfo"] = null;
        Assert.Throws<InvalidDataException>(() => AdvScene.ProjectBrowserFontRecord(missingFace, "missing face"));
        var missingMaterial = FontFields();
        missingMaterial["m_Material"] = null;
        Assert.Throws<InvalidDataException>(() => AdvScene.ProjectBrowserFontRecord(missingMaterial, "missing material"));
        var materialWithoutPPtr = FontFields();
        materialWithoutPPtr["m_Material"] = new PyObject { ["material"] = "Story Font Material", ["fields"] = new PyObject() };
        Assert.Throws<InvalidDataException>(() => AdvScene.ProjectBrowserFontRecord(materialWithoutPPtr, "unreferenced material"));
        Assert.True(AdvScene.IsTmpFontAssetScript("TMPro", "TMP_FontAsset"));
        Assert.False(AdvScene.IsTmpFontAssetScript("Game", "TMP_FontAsset"));
        Assert.False(AdvScene.IsTmpFontAssetScript("TMPro", "TMP_FontAssetProxy"));
    }

    [Fact]
    public void NormalizeTypedTreeEnforcesDepthAndValueBudgets()
    {
        var nested = new PyObject { ["one"] = new PyObject { ["two"] = new PyObject { ["three"] = 1L } } };
        Assert.Throws<InvalidDataException>(() => AdvScene.NormalizeTypedTree(nested, _ => null, maxDepth: 2));
        Assert.Throws<InvalidDataException>(() => AdvScene.NormalizeTypedTree(new List<object?> { 1L, 2L, 3L }, _ => null, maxValues: 3));
        Assert.Throws<InvalidDataException>(() => AdvScene.NormalizeTypedTree(new byte[] { 0, 1, 2 }, _ => null, maxValues: 3));
        var pointer = new PyObject { ["m_FileID"] = 0L, ["m_PathID"] = 0L };
        Assert.Null(AdvScene.NormalizeTypedTree(pointer, _ => throw new InvalidOperationException()));
        pointer["m_PathID"] = -12L;
        Assert.Equal(-12L, AdvScene.NormalizeTypedTree(pointer, p => p["m_PathID"]));
        Assert.Throws<InvalidDataException>(() => AdvScene.NormalizeTypedTree(pointer, p => p, maxDepth: 3));
    }

    [Fact]
    public void ClosureAndUnityTypeSelectionRejectMissingAmbiguousAndUnknownTargets()
    {
        Assert.Equal("only", AdvScene.RequireUnique(new[] { "only" }, "synthetic closure"));
        Assert.Throws<InvalidDataException>(() => AdvScene.RequireUnique(Array.Empty<string>(), "missing closure"));
        Assert.Throws<InvalidDataException>(() => AdvScene.RequireUnique(new[] { "first", "second" }, "ambiguous closure"));
        Assert.Equal("GameObject", AdvScene.RequireSupportedTypeName(1));
        Assert.Throws<InvalidDataException>(() => AdvScene.RequireSupportedTypeName(int.MaxValue));
    }

    [Theory]
    [InlineData("../escape")]
    [InlineData("a/../escape")]
    [InlineData("/absolute/file")]
    [InlineData("C:/absolute/file")]
    [InlineData("a\\b")]
    [InlineData("a//b")]
    [InlineData("a/%2e%2e/b")]
    [InlineData("https://example.test/a")]
    [InlineData("a?query")]
    [InlineData("a#fragment")]
    [InlineData("NUL/file")]
    public void RelativePathRejectsTraversalAndAmbiguousForms(string path) =>
        Assert.Throws<InvalidDataException>(() => AdvScene.RequireSafeRelativePath(path));

    [Fact]
    public void RelativePathAllowsPortableArtifactAndNodePaths()
    {
        const string path = "assets/0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef.png";
        Assert.Equal(path, AdvScene.RequireSafeRelativePath(path));
        Assert.Equal("Root/Canvas/Background", AdvScene.RequireSafeRelativePath("Root/Canvas/Background"));
    }

    [Fact]
    public void ContentAddressUsesDeterministicSha256PngName()
    {
        var data = new byte[] { 137, 80, 78, 71, 13, 10, 26, 10, 0, 1, 2, 3 };
        var (path, hash) = AdvScene.ContentAddress("png", data);
        Assert.Equal(Convert.ToHexStringLower(SHA256.HashData(data)), hash);
        Assert.Equal($"assets/{hash}.png", path);
        Assert.Equal((path, hash), AdvScene.ContentAddress("PNG", data));
        Assert.Throws<InvalidDataException>(() => AdvScene.ContentAddress("../png", data));
    }

    // Build in-memory Unity objects using the same class database and generic fixture as SpriteTests.
    static WorkerJob SyntheticJob(string directory, string key, long[] entries,
        Action<Func<long, AssetClassID, AssetTypeValueField>> build)
    {
        var config = new Config { CdnRoot = "https://cdn.invalid", DataDir = directory };
        var manager = Worker.Manager(config);
        try
        {
            manager.LoadClassDatabaseFromPackage("6000.3.12f1");
            var source = manager.LoadAssetsFile(new MemoryStream(Fixture.Serialized()), "fixture", false);
            var assets = new List<(AssetFileInfo Info, AssetTypeValueField Field)>();
            source.file.Metadata.Externals.Add(new() { VirtualAssetPathName = "", PathName = "archive:/CAB-test/CAB-scripts" });
            build((id, type) =>
            {
                var field = manager.CreateValueBaseField(source, (int)type);
                var types = source.file.Metadata.TypeTreeTypes;
                if (!types.Any(t => t.TypeId == (int)type))
                    types.Add(new() { TypeId = (int)type, ScriptTypeIndex = ushort.MaxValue, TypeHash = types[0].TypeHash, ScriptIdHash = types[0].TypeHash });
                var info = AssetFileInfo.Create(source.file, id, (int)type, manager.ClassDatabase);
                source.file.Metadata.AddAssetInfo(info);
                assets.Add((info, field));
                return field;
            });
            foreach (var (info, field) in assets) info.SetNewData(field);
            var bundle = manager.CreateValueBaseField(source, (int)AssetClassID.AssetBundle);
            var container = bundle["m_Container"]["Array"];
            foreach (var id in entries)
            {
                var pair = ValueBuilder.DefaultValueFieldFromArrayTemplate(container);
                pair["first"].AsString = Fixture.Internal;
                pair["second"]["asset"]["m_PathID"].AsLong = id;
                container.Children.Add(pair);
            }
            source.file.GetAssetInfo(1).SetNewData(bundle);
            using var output = new MemoryStream();
            using (var writer = new AssetsFileWriter(output)) source.file.Write(writer);
            var serialized = output.ToArray();
            var bytes = Fixture.Bundle(serialized);
            var path = Path.Combine(directory, "test.bundle");
            File.WriteAllBytes(path, bytes);
            var catalog = Catalog.Parse(Fixture.Catalog(bytes.Length, ~BinaryTools.Crc32(serialized), assetKey: key));
            return new WorkerJob(config, catalog.Target(key), [new(catalog.Closure(key)[0], path)], Path.Combine(directory, "out"));
        }
        finally { manager.UnloadAll(true); }
    }

    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public void SpriteContainerSelectsOnlyOneSpriteAndKeepsTextureSamplingData(bool ambiguous)
    {
        using var temp = new TempDirectory();
        var job = SyntheticJob(temp.Path, "Adv/Chat/Stamp/Test", ambiguous ? [-2, -3, -4] : [-2, -3], add =>
        {
            var texture = add(-2, AssetClassID.Texture2D);
            texture["m_Name"].AsString = "test texture";
            texture["m_Width"].AsInt = texture["m_Height"].AsInt = 2;
            texture["m_CompleteImageSize"].AsInt = 16;
            texture["m_TextureFormat"].AsInt = 4;
            texture["m_MipCount"].AsInt = texture["m_ImageCount"].AsInt = 1;
            texture["m_TextureDimension"].AsInt = 2;
            texture["m_TextureSettings"]["m_WrapU"].AsInt = 2;
            texture["image data"].AsByteArray = Enumerable.Repeat((byte)255, 16).ToArray();
            var sprite = add(-3, AssetClassID.Sprite);
            sprite["m_Name"].AsString = "test sprite";
            sprite["m_Rect"]["width"].AsFloat = sprite["m_Rect"]["height"].AsFloat = 2;
            sprite["m_PixelsToUnits"].AsFloat = 64;
            var data = sprite["m_RD"];
            data["texture"]["m_PathID"].AsLong = -2;
            data["textureRect"]["width"].AsFloat = data["textureRect"]["height"].AsFloat = 2;
            data["settingsRaw"].AsUInt = 2;
            data["downscaleMultiplier"].AsFloat = 1;
            if (ambiguous) add(-4, AssetClassID.Sprite);
        });
        if (ambiguous)
        {
            Assert.Contains("2 matches", Assert.Throws<InvalidDataException>(() => AdvScene.Export(job)).Message);
            return;
        }
        var files = AdvScene.Export(job);
        Assert.DoesNotContain(files, file => file.Name == "prefab.json");
        var record = UnityTree.Obj(PyJson.Parse(File.ReadAllBytes(Path.Combine(job.Output, "asset.json"))));
        Assert.Equal(64d, record["pixelsToUnits"]);
        var tex = UnityTree.Obj(record["texture"]);
        Assert.Equal(tex["path"], tex["texture"]);
        Assert.Contains(files, file => file.Name == UnityTree.Str(tex["texture"]));
        Assert.Equal(1L, tex["mipCount"]);
        Assert.Equal(2L, UnityTree.Obj(tex["settings"])["m_WrapU"]);
    }

    [Theory]
    [InlineData("Adv/Transition/Test", "RuleTransitionSettings")]
    [InlineData("EmbCommon/Adv/Settings/AdvMasterIdSettings", "AdvMasterIdSettings")]
    [InlineData("Adv/Timeline/Test", "TimelineAsset")]
    public void ScriptableContainerSelectsMatchingLocalMonoScriptAndRejectsOtherKeys(string key, string scriptClass)
    {
        using var temp = new TempDirectory();
        var job = SyntheticJob(temp.Path, key, [7, -2, -3], add =>
        {
            foreach (var id in new long[] { -2, -3 })
            {
                var behaviour = add(id, AssetClassID.MonoBehaviour);
                behaviour["m_Name"].AsString = "Test";
                behaviour["m_Script"]["m_PathID"].AsLong = id - 10;
                var script = add(id - 10, AssetClassID.MonoScript);
                script["m_Namespace"].AsString = "Example";
                script["m_ClassName"].AsString = id == -2 ? scriptClass : "Other";
            }
        });
        Assert.Equal("asset.json", Assert.Single(AdvScene.Export(job)).Name);
        var result = UnityTree.Obj(PyJson.Parse(File.ReadAllBytes(Path.Combine(job.Output, "asset.json"))));
        Assert.Equal(scriptClass, result["asset"]);
        Assert.Equal("Test", result["name"]);
        Assert.True(result.ContainsKey("m_Enabled"));
        Assert.False(result.ContainsKey("fields"));
        Assert.False(result.ContainsKey("m_Script"));
        var wrongKey = job with { Target = job.Target with { Key = "Adv/PostEffect/Test" } };
        Assert.Contains("expected VolumeProfile", Assert.Throws<InvalidDataException>(() => AdvScene.Export(wrongKey)).Message);
    }

    [Fact]
    public void PrefabResolvesPinnedScriptLocalComponentsAndControllerClipFields()
    {
        using var temp = new TempDirectory();
        var job = SyntheticJob(temp.Path, "Adv/Frame/Test", [7, -2], add =>
        {
            var root = add(-2, AssetClassID.GameObject);
            root["m_Name"].AsString = "Root";
            var components = root["m_Component"]["Array"];
            foreach (var id in new long[] { -3, -4, -5 })
            {
                var component = ValueBuilder.DefaultValueFieldFromArrayTemplate(components);
                component["component"]["m_PathID"].AsLong = id;
                components.Children.Add(component);
            }
            add(-3, AssetClassID.Transform)["m_GameObject"]["m_PathID"].AsLong = -2;
            var behaviour = add(-4, AssetClassID.MonoBehaviour);
            behaviour["m_GameObject"]["m_PathID"].AsLong = -2;
            behaviour["m_Script"]["m_FileID"].AsInt = 1;
            behaviour["m_Script"]["m_PathID"].AsLong = -11;
            var animator = add(-5, AssetClassID.Animator);
            animator["m_GameObject"]["m_PathID"].AsLong = -2;
            animator["m_Controller"]["m_PathID"].AsLong = -6;
            var controller = add(-6, AssetClassID.AnimatorController);
            controller["m_Name"].AsString = "Controller";
            var clips = controller["m_AnimationClips"]["Array"];
            var clip = ValueBuilder.DefaultValueFieldFromArrayTemplate(clips);
            clip["m_PathID"].AsLong = -8;
            clips.Children.Add(clip);
            add(-8, AssetClassID.AnimationClip)["m_Name"].AsString = "Clip";
        }) with
        { ApkData = temp.Path };
        File.WriteAllText(Path.Combine(temp.Path, ApkData.Manifest), """
            {"format":1,"apk":{"sha256":"fixture","unityVersion":"6000.3.12f1"},"resources":{},"shaders":[],
             "scripts":{"file":"CAB-scripts","classes":[[-11,"Test.dll","Example.UI","CustomImage"]]}}
            """);
        AdvScene.Export(job);
        var prefab = UnityTree.Obj(PyJson.Parse(File.ReadAllBytes(Path.Combine(job.Output, "prefab.json"))));
        var node = UnityTree.Obj(Assert.Single(UnityTree.List(prefab["nodes"])));
        var components = UnityTree.List(node["components"]).Select(UnityTree.Obj).ToArray();
        Assert.Equal("CustomImage", components[0]["class"]);
        Assert.IsType<bool>(UnityTree.Obj(components[0]["fields"])["m_Enabled"]);
        Assert.Equal("Example.UI.CustomImage", components[0]["fullClass"]);
        Assert.Equal("Example.UI.CustomImage", UnityTree.Obj(UnityTree.Obj(components[0]["fields"])["m_Script"])["script"]);
        var refs = UnityTree.List(UnityTree.Obj(node["gameObject"])["m_Component"]).Select(x => UnityTree.Obj(UnityTree.Obj(x)["component"])).ToArray();
        Assert.Equal("Root", refs[0]["transform"]);
        Assert.Equal("Root", refs[1]["gameObject"]);
        Assert.Equal("CustomImage", refs[1]["class"]);
        Assert.Equal("Animator", refs[2]["component"]);
        var controller = UnityTree.Obj(components[1]["m_Controller"]);
        Assert.Equal("Controller", controller["controller"]);
        var clip = UnityTree.Obj(Assert.Single(UnityTree.List(UnityTree.Obj(controller["fields"])["m_AnimationClips"])));
        Assert.Equal("Clip", clip["clip"]);
        Assert.Equal("Clip", UnityTree.Obj(clip["fields"])["m_Name"]);

        File.WriteAllText(Path.Combine(temp.Path, ApkData.Manifest), """
            {"format":1,"apk":{"sha256":"fixture","unityVersion":"6000.3.12f1"},"resources":{},"shaders":[],
             "scripts":{"file":"CAB-scripts","classes":[]}}
            """);
        Assert.Contains("Missing MonoScript", Assert.Throws<InvalidDataException>(() => AdvScene.Export(job)).Message);
    }

    [Fact]
    public void ExportRejectsMissingAndNonGameObjectContainerTargets()
    {
        using var temp = new TempDirectory();
        var bundle = Fixture.Bundle();
        var catalog = Catalog.Parse(Fixture.Catalog(bundle.Length, ~BinaryTools.Crc32(Fixture.Serialized())));
        var location = Assert.Single(catalog.Closure(Fixture.Key));
        var bundlePath = Path.Combine(temp.Path, "fixture.bundle");
        File.WriteAllBytes(bundlePath, bundle);
        var config = new Config { CdnRoot = "https://cdn.invalid", DataDir = temp.Path };
        var job = new WorkerJob(config, location, [new WorkerInput(location, bundlePath)], Path.Combine(temp.Path, "out"));

        Assert.Throws<InvalidDataException>(() => AdvScene.Export(job, "not-in-container"));
        Assert.Contains("expected GameObject", Assert.Throws<InvalidDataException>(() => AdvScene.Export(job, Fixture.Internal)).Message);
    }
}
