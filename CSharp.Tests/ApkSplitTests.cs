using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using Xunit;
namespace MoenotesAssets.Tests;

public sealed class ApkSplitTests
{
    const string Scripts = "assets/aa/Android/shared_monoscripts.bundle";
    const string Boot = "assets/bin/Data/data.unity3d";

    static string Apk(string root, string name, params (string Name, byte[] Data)[] entries)
    {
        var path = Path.Combine(root, name);
        using var zip = ZipFile.Open(path, ZipArchiveMode.Create);
        foreach (var (entry, data) in entries)
        {
            using var stream = zip.CreateEntry(entry).Open();
            stream.Write(data);
        }
        return path;
    }

    // Real Unity serialization, with no game data: one script, two materials and an empty shader.
    internal static (byte[] Scripts, byte[] Boot) Bundles()
    {
        var manager = Worker.Manager(new Config());
        try
        {
            manager.LoadClassDatabaseFromPackage("6000.3.12f1");
            var source = manager.LoadAssetsFile(new MemoryStream(Fixture.Serialized()), "fixture", false);
            var script = manager.CreateValueBaseField(source, (int)AssetClassID.MonoScript);
            script["m_ClassName"].AsString = "SplitScript";
            var scripts = Fixture.Bundle(Fixture.Serialized(script.WriteToByteArray(), (int)AssetClassID.MonoScript));

            // The boot file has no type trees, just class IDs with the fixture's empty type hash.
            var types = source.file.Metadata.TypeTreeTypes;
            foreach (var type in new[] { AssetClassID.Shader, AssetClassID.Material, AssetClassID.ResourceManager })
                types.Add(new() { TypeId = (int)type, ScriptTypeIndex = ushort.MaxValue, TypeHash = types[0].TypeHash });
            void Add(long id, AssetClassID type, AssetTypeValueField field)
            {
                var info = AssetFileInfo.Create(source.file, id, (int)type, manager.ClassDatabase);
                info.SetNewData(field);
                source.file.Metadata.AddAssetInfo(info);
            }
            var shader = manager.CreateValueBaseField(source, (int)AssetClassID.Shader);
            shader["m_ParsedForm"]["m_Name"].AsString = "Test/Mask";
            Add(10, AssetClassID.Shader, shader);
            var container = manager.CreateValueBaseField(source, (int)AssetClassID.ResourceManager);
            var paths = container["m_Container"]["Array"];
            foreach (var name in new[] { "Mask", "MaskCulling" })
            {
                var id = 11 + paths.Children.Count;
                var material = manager.CreateValueBaseField(source, (int)AssetClassID.Material);
                material["m_Name"].AsString = name;
                material["m_Shader"]["m_PathID"].AsLong = 10;
                Add(id, AssetClassID.Material, material);
                var pair = ValueBuilder.DefaultValueFieldFromArrayTemplate(paths);
                pair["first"].AsString = "Live2D/Cubism/Materials/" + name;
                pair["second"]["m_PathID"].AsLong = id;
                paths.Children.Add(pair);
            }
            Add(13, AssetClassID.ResourceManager, container);
            var bundle = manager.LoadBundleFile(new MemoryStream(Fixture.Bundle()), "boot", false);
            var entry = bundle.file.BlockAndDirInfo.DirectoryInfos.Single();
            entry.Name = "globalgamemanagers";
            entry.SetNewData(source.file);
            using var output = new MemoryStream();
            using (var writer = new AssetsFileWriter(output)) bundle.file.Write(writer);
            return (scripts, output.ToArray());
        }
        finally { manager.UnloadAll(true); }
    }

    static Task<string> Run(string apk, string output, params string[] options) =>
        Processes.Run("dotnet", [typeof(ApkData).Assembly.Location, "apk-data", apk, output, .. options], CancellationToken.None);

    [Theory]
    [InlineData(false, false)]
    [InlineData(true, false)]
    [InlineData(true, true)]
    public async Task UsesOnlyAssignedInputsAndRecordsOriginalApkDigests(bool split, bool sharedMask)
    {
        using var dir = new TempDirectory();
        var (scripts, boot) = Bundles();
        var original = Apk(dir.Path, "base.apk", (Scripts, split ? [1] : scripts), (Boot, sharedMask ? [2] : boot));
        var scriptPath = Apk(dir.Path, "split.apk", (Scripts, scripts), (Boot, [3]));
        var maskPath = Apk(dir.Path, "mask.apk", (Boot, boot), (Scripts, [4]));
        var output = Path.Combine(dir.Path, "apk data") + Path.DirectorySeparatorChar;
        static string Digest(string path) => Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(path)));
        var before = new[] { original, scriptPath, maskPath }.Select(Digest).ToArray();
        var options = new List<string>();
        if (split) options.AddRange(["--scripts-apk", scriptPath]);
        if (sharedMask) options.AddRange(["--shared-mask-apk", maskPath]);
        await Run(original, output, [.. options]);
        var data = ApkData.Load(output);
        Assert.Equal("SplitScript", Assert.Single(data.Scripts).Value.Class);
        Assert.Equal("Mask", UnityTree.Obj(data.Resources["cubismMask"])["material"]);
        Assert.Equal("MaskCulling", UnityTree.Obj(data.Resources["cubismMaskCulling"])["material"]);
        Assert.Equal("Test/Mask", Assert.Single(data.Shaders).Key);
        var apk = JsonNode.Parse(File.ReadAllBytes(Path.Combine(output, ApkData.Manifest)))!["apk"]!.AsObject();
        Assert.Equal(before[0], (string?)apk["sha256"]);
        Assert.Equal(new FileInfo(original).Length, (long)apk["bytes"]!);
        if (split)
        {
            Assert.Equal(before[1], (string?)apk["scriptsSha256"]);
            Assert.Equal(before[sharedMask ? 2 : 0], (string?)apk["bootSha256"]);
        }
        else Assert.Equal(new[] { "sha256", "bytes", "unityVersion" }, apk.Select(p => p.Key));
        Assert.Equal(before, new[] { original, scriptPath, maskPath }.Select(Digest));
        Assert.Equal(new[] { "Test_Mask.json", "apk.json" }, Directory.GetFiles(output, "*", SearchOption.AllDirectories).Select(Path.GetFileName).Order(StringComparer.Ordinal));
        Assert.Empty(Directory.GetDirectories(dir.Path, "*.part"));
    }

    [Fact]
    public void MissingAssignedEntriesAndFailedParsingLeaveExistingOutputIntact()
    {
        using var dir = new TempDirectory();
        var original = Apk(dir.Path, "base.apk", (Scripts, [1]), (Boot, [2]));
        var split = Apk(dir.Path, "split.apk", (Scripts, Fixture.Bundle()));
        var bootOnly = Apk(dir.Path, "boot.apk", (Boot, [3]));
        var output = Directory.CreateDirectory(Path.Combine(dir.Path, "out")).FullName;
        var marker = Path.Combine(output, "old");
        File.WriteAllText(marker, "unchanged");
        Assert.Contains(Scripts, Assert.Throws<InvalidDataException>(() => ApkData.Extract(original, output, new(), bootOnly)).Message);
        Assert.Contains(Boot, Assert.Throws<InvalidDataException>(() => ApkData.Extract(original, output, new(), split, split)).Message);
        Assert.Contains(Boot, Assert.Throws<InvalidDataException>(() => ApkData.Extract(split, output, new(), original)).Message);
        var absent = Path.Combine(dir.Path, "absent.apk");
        Assert.Throws<FileNotFoundException>(() => ApkData.Extract(absent, output, new(), split, bootOnly));
        Assert.Throws<FileNotFoundException>(() => ApkData.Extract(original, output, new(), absent));
        Assert.Throws<FileNotFoundException>(() => ApkData.Extract(original, output, new(), split, absent));
        Assert.Contains("size budget", Assert.Throws<InvalidDataException>(() => ApkData.Extract(original, output, new() { InputBytes = 1 }, split)).Message);
        Assert.Contains("no MonoScript", Assert.Throws<InvalidDataException>(() => ApkData.Extract(original, output, new(), split)).Message);
        Assert.NotNull(Record.Exception(() => ApkData.Extract(original, output, new())));
        Assert.Throws<InvalidDataException>(() => ApkData.Extract(original, dir.Path, new(), split));
        Assert.Equal("unchanged", File.ReadAllText(marker));
        Assert.Empty(Directory.GetDirectories(dir.Path, "*.part"));
    }

    [Fact]
    public async Task RejectsMissingDuplicateOrUnpairedOptions()
    {
        using var dir = new TempDirectory();
        foreach (var options in new string[][] { ["--scripts-apk"], ["--shared-mask-apk", "mask.apk"],
            ["--scripts-apk", "split.apk", "--scripts-apk", "other.apk"], ["--scripts-apk", "--shared-mask-apk"] })
            Assert.Contains("Usage:", (await Assert.ThrowsAsync<InvalidDataException>(() => Run("absent.apk", dir.Path, options))).Message);
    }
}
