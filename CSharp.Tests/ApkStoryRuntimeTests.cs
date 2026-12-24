using System.Security.Cryptography;
using System.Text.Json.Nodes;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using Xunit;

namespace MoenotesAssets.Tests;

public sealed class ApkStoryRuntimeTests
{
    static string Apk(string root, string name, params (string Name, byte[] Data)[] entries)
    {
        var path = Path.Combine(root, name);
        using var zip = System.IO.Compression.ZipFile.Open(path, System.IO.Compression.ZipArchiveMode.Create);
        foreach (var (entry, data) in entries)
        {
            using var stream = zip.CreateEntry(entry).Open();
            stream.Write(data);
        }
        return path;
    }

    static byte[] PrefabBundle(string rootName)
    {
        var config = new Config { CdnRoot = "https://cdn.invalid", DataDir = Path.GetTempPath() };
        var manager = Worker.Manager(config);
        try
        {
            manager.LoadClassDatabaseFromPackage("6000.3.12f1");
            var source = manager.LoadAssetsFile(new MemoryStream(Fixture.Serialized()), "fixture", false);
            var assets = new List<(AssetFileInfo Info, AssetTypeValueField Field)>();
            AssetTypeValueField Add(long id, AssetClassID type)
            {
                var field = manager.CreateValueBaseField(source, (int)type);
                var types = source.file.Metadata.TypeTreeTypes;
                if (!types.Any(item => item.TypeId == (int)type))
                    types.Add(new() { TypeId = (int)type, ScriptTypeIndex = ushort.MaxValue, TypeHash = types[0].TypeHash, ScriptIdHash = types[0].TypeHash });
                var info = AssetFileInfo.Create(source.file, id, (int)type, manager.ClassDatabase);
                source.file.Metadata.AddAssetInfo(info);
                assets.Add((info, field));
                return field;
            }
            var go = Add(-2, AssetClassID.GameObject);
            go["m_Name"].AsString = rootName;
            var components = go["m_Component"]["Array"];
            var component = ValueBuilder.DefaultValueFieldFromArrayTemplate(components);
            component["component"]["m_PathID"].AsLong = -3;
            components.Children.Add(component);
            var transform = Add(-3, AssetClassID.Transform);
            transform["m_GameObject"]["m_PathID"].AsLong = -2;
            foreach (var (info, field) in assets) info.SetNewData(field);
            var bundle = manager.CreateValueBaseField(source, (int)AssetClassID.AssetBundle);
            var container = bundle["m_Container"]["Array"];
            var pair = ValueBuilder.DefaultValueFieldFromArrayTemplate(container);
            pair["first"].AsString = Fixture.Internal;
            pair["second"]["asset"]["m_PathID"].AsLong = -2;
            container.Children.Add(pair);
            source.file.GetAssetInfo(1).SetNewData(bundle);
            using var output = new MemoryStream();
            using (var writer = new AssetsFileWriter(output)) source.file.Write(writer);
            return Fixture.Bundle(output.ToArray());
        }
        finally { manager.UnloadAll(true); }
    }

    [Fact]
    public async Task ExtractsStoryRuntimeFromSplitCatalogAndFailsClosedOnDigestTampering()
    {
        using var dir = new TempDirectory();
        var (scripts, boot) = ApkSplitTests.Bundles();
        const string key = "EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow";
        var prefab = PrefabBundle("UIDefaultTalkWindow");
        var catalog = Fixture.Catalog(prefab.Length, 0, Catalog.Crypt, "UnityEngine.GameObject",
            Catalog.AddressablesRuntimePath + "/Android/fixture.bundle", key);
        var baseApk = Apk(dir.Path, "base.apk",
            ("assets/aa/Android/shared_monoscripts.bundle", scripts), ("assets/bin/Data/data.unity3d", boot));
        var splitApk = Apk(dir.Path, "split.apk",
            ("assets/aa/catalog.bin", catalog), ("assets/aa/Android/fixture.bundle", prefab));
        var output = Path.Combine(dir.Path, "out");
        await Processes.Run("dotnet", [typeof(ApkData).Assembly.Location, "apk-data", baseApk, output, "--asset-apk", splitApk], CancellationToken.None);
        var data = ApkData.Load(output);
        var entry = Assert.Single(data.StoryRuntime);
        Assert.Equal(key, entry.Key);
        Assert.Equal(key, UnityTree.Obj(PyJson.Parse(entry.Value.DocumentBytes))["key"]);
        var manifestPath = Path.Combine(output, ApkData.Manifest);
        var manifest = JsonNode.Parse(File.ReadAllBytes(manifestPath))!.AsObject();
        Assert.Equal(Convert.ToHexStringLower(SHA256.HashData(File.ReadAllBytes(splitApk))),
            (string?)Assert.Single(manifest["apk"]!["assetsSha256"]!.AsArray()));
        Assert.DoesNotContain(Directory.GetFiles(output, "*", SearchOption.AllDirectories),
            path => Path.GetExtension(path) is ".apk" or ".apks" or ".xapk" or ".bundle" or ".unity3d");
        Assert.Empty(Directory.GetDirectories(dir.Path, "*.part"));

        var documentRelative = (string)manifest["storyRuntime"]!["entries"]![key]!["document"]!;
        var documentFile = Path.Combine(output, documentRelative.Replace('/', Path.DirectorySeparatorChar));
        var original = File.ReadAllBytes(documentFile);
        var tampered = (byte[])original.Clone();
        tampered[0] ^= 1;
        File.WriteAllBytes(documentFile, tampered);
        Assert.Contains("digest mismatch", Assert.Throws<InvalidDataException>(() => ApkData.Load(output)).Message);
        File.WriteAllBytes(documentFile, original);

        manifest.Remove("storyRuntime");
        File.WriteAllBytes(manifestPath, System.Text.Encoding.UTF8.GetBytes(manifest.ToJsonString()));
        Assert.Empty(ApkData.Load(output).StoryRuntime);
    }
}
