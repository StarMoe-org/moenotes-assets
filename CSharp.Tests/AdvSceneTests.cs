using System.Security.Cryptography;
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
            ["z" ] = new List<object?> { 2L, true, "last" },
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
    public void NormalizeTypedTreeEnforcesDepthAndValueBudgets()
    {
        var nested = new PyObject { ["one"] = new PyObject { ["two"] = new PyObject { ["three"] = 1L } } };
        Assert.Throws<InvalidDataException>(() => AdvScene.NormalizeTypedTree(nested, _ => null, maxDepth: 2));
        Assert.Throws<InvalidDataException>(() => AdvScene.NormalizeTypedTree(new List<object?> { 1L, 2L, 3L }, _ => null, maxValues: 3));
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
