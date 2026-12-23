using System.IO.Compression;
using System.Security.Cryptography;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

/// <summary>
/// What Live2D models need from the game's base APK and optional scripts split, which the CDN does not serve:
///
///   - the script classes of the APK's shared_monoscripts bundle: every MonoBehaviour of a model bundle names its
///     script there (m_Script), and the model's components are identified by that class;
///   - the Cubism mask materials (Resources "Live2D/Cubism/Materials/Mask" and "MaskCulling" of the boot data
///     data.unity3d) and their shader "Live2D Cubism/Mask", as nnnotes exports them for model.json `resources`.
///
/// Extracted once per APK into data_dir/apk-data/&lt;sha256 of base.apk&gt;/: apk.json (the facts above) and
/// shaders/ (the parsed form and GLES3 programs of the mask shader, as ShaderDump writes them).
/// </summary>
public sealed class ApkData
{
    public const int Format = 1;
    public const string Manifest = "apk.json";
    const string MonoScripts = "assets/aa/Android/shared_monoscripts.bundle";
    const string BootData = "assets/bin/Data/data.unity3d";
    const string DataPack = "assets/bin/Data/datapack.unity3d";
    // model.json resources: name -> Resources.Load path (nnnotes advscene.RESOURCES)
    static readonly (string Name, string Path)[] ResourcePaths = [("cubismMask", "Live2D/Cubism/Materials/Mask"), ("cubismMaskCulling", "Live2D/Cubism/Materials/MaskCulling")];

    public required string Sha256 { get; init; }
    public required string UnityVersion { get; init; }
    public required string ScriptFile { get; init; }
    public required Dictionary<long, (string Assembly, string Namespace, string Class)> Scripts { get; init; }
    public required PyObject Resources { get; init; }
    public required PyObject RuntimeSettings { get; init; }
    public required Dictionary<string, ShaderDump.Dump> Shaders { get; init; }

    public static ApkData Load(string directory)
    {
        var doc = UnityTree.Obj(PyJson.Parse(File.ReadAllBytes(Path.Combine(directory, Manifest))));
        Require(UnityTree.Long(doc["format"]) == Format, "Unsupported APK data format");
        var apk = UnityTree.Obj(doc["apk"]); var scripts = UnityTree.Obj(doc["scripts"]);
        var table = new Dictionary<long, (string, string, string)>();
        foreach (var row in UnityTree.List(scripts["classes"]))
        {
            var r = UnityTree.List(row);
            table[UnityTree.Long(r[0])] = (UnityTree.Str(r[1]), UnityTree.Str(r[2]), UnityTree.Str(r[3]));
        }
        var shaders = new Dictionary<string, ShaderDump.Dump>(StringComparer.Ordinal);
        foreach (var item in UnityTree.List(doc["shaders"]))
        {
            var record = UnityTree.Obj(item); var name = UnityTree.Str(record["name"]);
            var parsed = UnityTree.Obj(PyJson.Parse(File.ReadAllBytes(Path.Combine(directory, "shaders", UnityTree.Str(record["parsed"])))));
            var variants = UnityTree.List(record["variants"]).Select(v =>
            {
                var r = UnityTree.Obj(v); var file = UnityTree.Str(r["file"]);
                Require(!file.Contains("..") && !Path.IsPathRooted(file), "Unsafe shader file in the APK data");
                return new ShaderDump.Variant(file, UnityTree.Long(r["subShader"]), UnityTree.Long(r["pass"]), UnityTree.Str(r["stage"]),
                    UnityTree.List(r["keywords"]).Select(UnityTree.Str).ToList(), File.ReadAllBytes(Path.Combine(directory, "shaders", file)));
            }).ToList();
            shaders[name] = new(name, UnityTree.Str(record["source"]), parsed, variants);
        }
        return new()
        {
            Sha256 = UnityTree.Str(apk["sha256"]),
            UnityVersion = UnityTree.Str(apk["unityVersion"]),
            ScriptFile = UnityTree.Str(scripts["file"]),
            Scripts = table,
            Resources = UnityTree.Obj(doc["resources"]),
            RuntimeSettings = doc.Get("runtimeSettings") is PyObject runtime ? runtime : new PyObject(),
            Shaders = shaders,
        };
    }

    /// <summary>Extracts the APK data of `apkPath` into `directory` (created; replaced when it exists).</summary>
    public static void Extract(string apkPath, string directory, Config config) => Extract(apkPath, directory, config, null);

    /// <summary>Uses the verified scripts split and resolves JP datapack resources from their explicit bundle.</summary>
    public static void Extract(string apkPath, string directory, Config config, string? scriptsApk, string? sharedMaskApk = null)
    {
        Require(scriptsApk != null || sharedMaskApk == null, "--shared-mask-apk requires --scripts-apk");
        directory = Path.TrimEndingDirectorySeparator(Path.GetFullPath(directory));
        Require(Path.GetDirectoryName(directory) != null, "APK data output cannot be a filesystem root");
        foreach (var source in new[] { apkPath, scriptsApk, sharedMaskApk })
        {
            if (source == null) continue;
            var relative = Path.GetRelativePath(directory, source);
            Require(Path.IsPathRooted(relative) || relative.StartsWith(".." + Path.DirectorySeparatorChar, StringComparison.Ordinal),
                "APK data output cannot contain an input APK");
        }

        var staging = directory + $".{Guid.NewGuid():N}.part";
        Directory.CreateDirectory(staging);
        try
        {
            var apk = StageBundles(apkPath, staging, config, scriptsApk, sharedMaskApk);
            var doc = ReadBundles(staging, config, apk);
            foreach (var name in new[] { "monoscripts.bundle", "data.unity3d", "datapack.unity3d" })
                File.Delete(Path.Combine(staging, name));
            File.WriteAllBytes(Path.Combine(staging, Manifest), PyJson.Minified(doc));
            if (Directory.Exists(directory)) Directory.Delete(directory, true);
            Directory.Move(staging, directory);
        }
        finally
        {
            if (Directory.Exists(staging)) Directory.Delete(staging, true);
        }
    }

    // Hash the same open file used to read each entry. Never search other APKs if an assigned source is incomplete.
    static PyObject StageBundles(string apkPath, string staging, Config config, string? scriptsApk, string? sharedMaskApk)
    {
        (string Sha256, long Bytes) ReadApk(string path, bool scripts, bool boot)
        {
            using var file = File.OpenRead(path);
            var digest = FileSha256(file);
            file.Position = 0;
            using var zip = new ZipArchive(file, ZipArchiveMode.Read);
            void ExtractEntry(string entry, string target)
            {
                var e = zip.GetEntry(entry) ?? throw new InvalidDataException($"{Path.GetFileName(path)} has no {entry}");
                Require(e.Length <= config.InputBytes, $"{entry}: size budget");
                e.ExtractToFile(Path.Combine(staging, target));
            }
            if (scripts) ExtractEntry(MonoScripts, "monoscripts.bundle");
            if (scripts && sharedMaskApk == null && zip.GetEntry(DataPack) != null)
                ExtractEntry(DataPack, "datapack.unity3d");
            if (boot) ExtractEntry(BootData, "data.unity3d");
            return (digest, file.Length);
        }

        var original = ReadApk(apkPath, scripts: scriptsApk == null, boot: sharedMaskApk == null);
        var apk = new PyObject { ["sha256"] = original.Sha256, ["bytes"] = original.Bytes };
        if (scriptsApk != null)
        {
            apk["scriptsSha256"] = ReadApk(scriptsApk, scripts: true, boot: false).Sha256;
            apk["bootSha256"] = sharedMaskApk == null ? original.Sha256 : ReadApk(sharedMaskApk, scripts: false, boot: true).Sha256;
        }
        return apk;
    }

    static PyObject ReadBundles(string staging, Config config, PyObject apk)
    {
        // A malformed bundle may throw before AssetsManager tracks it. Own both streams for failure cleanup too.
        using var scriptInput = File.OpenRead(Path.Combine(staging, "monoscripts.bundle"));
        using var bootInput = File.OpenRead(Path.Combine(staging, "data.unity3d"));
        var packPath = Path.Combine(staging, "datapack.unity3d");
        using var packInput = File.Exists(packPath) ? File.OpenRead(packPath) : null;
        var manager = Worker.Manager(config);
        try
        {
            // script classes
            var scriptsBundle = manager.LoadBundleFile(scriptInput, scriptInput.Name, true);
            var classes = new List<object?>(); string? scriptFile = null; string? unity = null;
            for (var i = 0; i < scriptsBundle.file.BlockAndDirInfo.DirectoryInfos.Count; i++)
            {
                if (!scriptsBundle.file.BlockAndDirInfo.DirectoryInfos[i].IsSerialized) continue;
                var file = manager.LoadAssetsFileFromBundle(scriptsBundle, i, false);
                manager.LoadClassDatabaseFromPackage(file.file.Metadata.UnityVersion);
                var scripts = file.file.GetAssetsOfType(AssetClassID.MonoScript);
                if (scripts.Count == 0) continue;
                Require(scriptFile == null, "More than one serialized file with MonoScripts in shared_monoscripts.bundle");
                scriptFile = file.name; unity = file.file.Metadata.UnityVersion;
                foreach (var info in scripts.OrderBy(s => s.PathId))
                {
                    var f = manager.GetBaseField(file, info);
                    classes.Add(new List<object?> { info.PathId, f["m_AssemblyName"].AsString, f["m_Namespace"].AsString, f["m_ClassName"].AsString });
                }
            }
            Require(scriptFile != null, "shared_monoscripts.bundle holds no MonoScript");
            // Cubism mask materials and their shader
            var boot = manager.LoadBundleFile(bootInput, bootInput.Name, true);
            var ggm = manager.LoadAssetsFileFromBundle(boot, "globalgamemanagers", packInput == null) ?? throw new InvalidDataException("data.unity3d has no globalgamemanagers");
            // JP's split resources.assets points back to globalgamemanagers.assets in base.apk.
            _ = manager.LoadAssetsFileFromBundle(boot, "globalgamemanagers.assets", packInput == null);
            // On JP the boot ResourceManager points into the split's resources.assets. Its
            // materials in turn reference globalgamemanagers.assets in the base APK.
            AssetsFileInstance? splitResources = null;
            if (packInput != null && boot.file.GetFileIndex("resources.assets") < 0 &&
                ggm.file.Metadata.Externals.Any(e => e.PathName == "resources.assets"))
            {
                var pack = manager.LoadBundleFile(packInput, packInput.Name, true);
                splitResources = manager.LoadAssetsFileFromBundle(pack, "resources.assets", false)
                    ?? throw new InvalidDataException("datapack.unity3d has no resources.assets");
                Require(splitResources.file.Metadata.UnityVersion == ggm.file.Metadata.UnityVersion,
                    "APK split and base Unity versions differ");
                manager.LoadDependencies(ggm);
                manager.LoadDependencies(splitResources);
            }
            AssetExternal ResolveApkPointer(AssetsFileInstance relative, object? pointer)
            {
                var p = UnityTree.Obj(pointer is AssetTypeValueField field ? UnityTree.Read(field) : pointer);
                var fileId = checked((int)UnityTree.Long(p["m_FileID"]));
                var pathId = UnityTree.Long(p["m_PathID"]);
                if (fileId == 0)
                {
                    var own = relative.file.GetAssetInfo(pathId);
                    if (own != null) return new AssetExternal { file = relative, info = own, baseField = manager.GetBaseField(relative, own) };
                }
                else if (fileId <= relative.file.Metadata.Externals.Count)
                {
                    var name = Path.GetFileName(relative.file.Metadata.Externals[fileId - 1].PathName);
                    AssetsFileInstance? external = null;
                    if (name.Equals("resources.assets", StringComparison.OrdinalIgnoreCase)) external = splitResources;
                    if (external == null)
                    {
                        var matches = manager.Files.Where(f => Path.GetFileName(f.name).Equals(name, StringComparison.OrdinalIgnoreCase)).ToArray();
                        if (matches.Length == 1) external = matches[0];
                    }
                    if (external != null && external.file.GetAssetInfo(pathId) is { } info)
                        return new AssetExternal { file = external, info = info, baseField = manager.GetBaseField(external, info) };
                }
                if (pointer is AssetTypeValueField pointerField)
                {
                    var resolved = manager.GetExtAsset(relative, pointerField);
                    if (resolved.info != null) return resolved;
                }
                throw new InvalidDataException("Missing APK mask dependency");
            }
            AssetExternal ResolveMask(AssetTypeValueField pointer) => ResolveApkPointer(ggm, pointer);
            manager.LoadClassDatabaseFromPackage(ggm.file.Metadata.UnityVersion);
            var container = new List<(string Path, AssetTypeValueField Pointer)>();
            foreach (var info in ggm.file.GetAssetsOfType(AssetClassID.ResourceManager))
                foreach (var pair in manager.GetBaseField(ggm, info)["m_Container"]["Array"].Children) container.Add((pair["first"].AsString, pair["second"]));
            var resources = new PyObject(); var shaders = new Dictionary<string, ShaderDump.Dump>(StringComparer.Ordinal);
            foreach (var (name, path) in ResourcePaths)
            {
                var hits = container.Where(c => c.Path.Equals(path, StringComparison.OrdinalIgnoreCase)).ToList();
                Require(hits.Count == 1, $"Resources path {path}: {hits.Count} entries");
                var material = ResolveMask(hits[0].Pointer);
                Require(material.info.TypeId == (int)AssetClassID.Material, $"Resources path {path}: not a Material");
                var tree = UnityTree.Obj(UnityTree.Read(material.baseField));
                resources[name] = Live2DModel.Material(tree, pptr =>
                {
                    var p = UnityTree.Obj(pptr);
                    if (UnityTree.Long(p["m_PathID"]) == 0) return null;
                    var target = ResolveApkPointer(material.file, pptr);
                    Require(target.info.TypeId == (int)AssetClassID.Shader, $"Resources path {path}: references a {(AssetClassID?)target.info.TypeId} (only its shader is supported)");
                    var dump = ShaderDump.Read(target.baseField, target.file.name);
                    shaders.TryAdd(dump.Name, dump);
                    return new PyObject { ["shader"] = dump.Name };
                });
            }
            var runtimeSettings = new PyObject();
            var dotweenSettings = container.Where(item => item.Path.Equals("DOTweenSettings", StringComparison.OrdinalIgnoreCase)).ToArray();
            Require(dotweenSettings.Length <= 1, $"Resources path DOTweenSettings: {dotweenSettings.Length} entries");
            if (dotweenSettings.Length == 1)
            {
                var dotween = ResolveApkPointer(ggm, dotweenSettings[0].Pointer);
                Require(dotween.info.TypeId == (int)AssetClassID.MonoBehaviour, "Resources path DOTweenSettings is not a MonoBehaviour");
                var dotweenTree = UnityTree.Obj(UnityTree.Read(dotween.baseField));
                var dotweenScript = ResolveApkPointer(dotween.file, dotweenTree["m_Script"]);
                Require(dotweenScript.info.TypeId == (int)AssetClassID.MonoScript, "DOTweenSettings has no MonoScript");
                var dotweenScriptTree = UnityTree.Obj(UnityTree.Read(dotweenScript.baseField));
                Require((string?)dotweenScriptTree["m_ClassName"] == "DOTweenSettings" &&
                    (string?)dotweenScriptTree["m_Namespace"] == "DG.Tweening.Core",
                    "Resources path DOTweenSettings resolved to a different component");
                var dotweenDocument = ReadDotweenSettings(dotween, dotweenTree);
                runtimeSettings["dotweenSettings"] = dotweenDocument;
            }

            // Unity's built-in default uGUI material has no serialized material PPtr on Image components. Preserve its
            // actual shader program from APK boot data so StoryUI can bind the documented Default UI Material record.
            foreach (var file in manager.Files.ToArray())
            {
                manager.LoadClassDatabaseFromPackage(file.file.Metadata.UnityVersion);
                foreach (var info in file.file.GetAssetsOfType(AssetClassID.Shader))
                {
                    var shaderField = manager.GetBaseField(file, info);
                    var parsed = shaderField["m_ParsedForm"];
                    if (parsed.IsDummy || parsed["m_Name"].AsString != "UI/Default") continue;
                    var dump = ShaderDump.Read(shaderField, file.name);
                    if (shaders.TryGetValue(dump.Name, out var existing))
                        shaders[dump.Name] = AdvScene.MergeShaderDump(existing, dump);
                    else shaders.Add(dump.Name, dump);
                }
            }
            // the shader files and apk.json
            var records = new List<object?>();
            foreach (var dump in shaders.Values.OrderBy(d => d.Name, StringComparer.Ordinal))
            {
                Directory.CreateDirectory(Path.Combine(staging, "shaders"));
                File.WriteAllBytes(Path.Combine(staging, "shaders", dump.ParsedFile), PyJson.Minified(dump.Parsed));
                foreach (var v in dump.Variants)
                {
                    var target = Path.Combine(staging, "shaders", v.File.Replace('/', Path.DirectorySeparatorChar));
                    Directory.CreateDirectory(Path.GetDirectoryName(target)!); File.WriteAllBytes(target, v.Code);
                }
                records.Add(new PyObject { ["name"] = dump.Name, ["source"] = dump.Source, ["parsed"] = dump.ParsedFile, ["variants"] = dump.Variants.Select(v => (object?)v.Record()).ToList() });
            }
            apk["unityVersion"] = unity;
            return new PyObject
            {
                ["format"] = (long)Format,
                ["apk"] = apk,
                ["scripts"] = new PyObject { ["file"] = scriptFile, ["classes"] = classes },
                ["resources"] = resources,
                ["runtimeSettings"] = runtimeSettings,
                ["shaders"] = records,
            };
        }
        finally { manager.UnloadAll(true); }
    }

    private static PyObject ReadDotweenSettings(AssetExternal dotween, PyObject dotweenTree)
    {
        var keys = new[] { "defaultEaseType", "defaultUpdateType", "defaultTimeScaleIndependent", "timeScale",
            "defaultEaseOvershootOrAmplitude", "defaultEasePeriod" };
        if (keys.All(dotweenTree.ContainsKey))
        {
            var document = new PyObject();
            foreach (var key in keys) document[key] = dotweenTree[key];
            return document;
        }
        // Built Android APKs strip MonoBehaviour TypeTrees; parse the fixed DOTweenSettings binary payload directly.
        var reader = dotween.file.file.Reader;
        var start = dotween.info.GetAbsoluteByteOffset(dotween.file.file);
        var size = checked((int)dotween.info.ByteSize);
        reader.Position = start;
        var bytes = reader.ReadBytes(size);
        Require(bytes.Length == size, "Truncated DOTweenSettings payload");
        var bigEndian = dotween.file.file.Header.Endianness;
        int ReadInt32(int offset) => bigEndian
            ? System.Buffers.Binary.BinaryPrimitives.ReadInt32BigEndian(bytes.AsSpan(offset, 4))
            : System.Buffers.Binary.BinaryPrimitives.ReadInt32LittleEndian(bytes.AsSpan(offset, 4));
        float ReadSingle(int offset) => bigEndian
            ? System.Buffers.Binary.BinaryPrimitives.ReadSingleBigEndian(bytes.AsSpan(offset, 4))
            : System.Buffers.Binary.BinaryPrimitives.ReadSingleLittleEndian(bytes.AsSpan(offset, 4));
        // MonoBehaviour base header: m_GameObject (4+8=12), m_Enabled (1+3pad=4), m_Script (4+8=12), m_Name (len+bytes+pad4)
        Require(size >= 32, $"DOTweenSettings payload too small: {size}");
        var nameLen = ReadInt32(28);
        Require(nameLen >= 0 && nameLen <= size - 32, $"Invalid DOTweenSettings m_Name length: {nameLen}");
        var bodyOffset = 32 + ((nameLen + 3) & ~3);
        var bodyLen = size - bodyOffset;
        // Minimum layout through defaultEasePeriod is 18 * 4 = 72 bytes (full DOTween 1.2.x layout is 140 bytes).
        Require(bodyLen >= 72 && (bodyLen % 4) == 0, $"Unexpected DOTweenSettings body length: {bodyLen}");
        var timeScale = ReadSingle(bodyOffset + 3 * 4);
        var defaultUpdateType = ReadInt32(bodyOffset + 13 * 4);
        var defaultTimeScaleIndependent = bytes[bodyOffset + 14 * 4] != 0;
        var defaultEaseType = ReadInt32(bodyOffset + 15 * 4);
        var defaultEaseOvershootOrAmplitude = ReadSingle(bodyOffset + 16 * 4);
        var defaultEasePeriod = ReadSingle(bodyOffset + 17 * 4);
        Require(float.IsFinite(timeScale) && timeScale > 0 && timeScale <= 1000, $"Implausible DOTweenSettings timeScale: {timeScale}");
        Require(defaultEaseType >= 0 && defaultEaseType <= 64, $"Implausible DOTweenSettings defaultEaseType: {defaultEaseType}");
        Require(defaultUpdateType >= 0 && defaultUpdateType <= 16, $"Implausible DOTweenSettings defaultUpdateType: {defaultUpdateType}");
        return new PyObject
        {
            ["defaultEaseType"] = (long)defaultEaseType,
            ["defaultUpdateType"] = (long)defaultUpdateType,
            ["defaultTimeScaleIndependent"] = defaultTimeScaleIndependent,
            ["timeScale"] = (double)timeScale,
            ["defaultEaseOvershootOrAmplitude"] = (double)defaultEaseOvershootOrAmplitude,
            ["defaultEasePeriod"] = (double)defaultEasePeriod,
        };
    }

    static string FileSha256(Stream stream) => Convert.ToHexStringLower(SHA256.HashData(stream));

    public static string FileSha256(string path)
    {
        using var stream = File.OpenRead(path);
        return FileSha256(stream);
    }
}
