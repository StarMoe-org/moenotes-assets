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
    public required Dictionary<string, StoryRuntimeEntry> StoryRuntime { get; init; }
    public Dictionary<(string File, long PathId), EmbeddedShader> EmbeddedShaders { get; init; } = [];

    public sealed record StoryRuntimeArtifact(string Name, string MediaType, byte[] Bytes, string Sha256);
    public sealed record StoryRuntimeEntry(string Key, string DocumentName, byte[] DocumentBytes, StoryRuntimeArtifact[] Artifacts);
    public sealed record EmbeddedShader(string File, long PathId, PyObject Reference, ShaderDump.Dump Dump);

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
        var storyRuntime = LoadStoryRuntime(directory, doc.Get("storyRuntime"));
        var embeddedShaders = LoadEmbeddedShaders(storyRuntime, shaders);
        return new()
        {
            Sha256 = UnityTree.Str(apk["sha256"]),
            UnityVersion = UnityTree.Str(apk["unityVersion"]),
            ScriptFile = UnityTree.Str(scripts["file"]),
            Scripts = table,
            Resources = UnityTree.Obj(doc["resources"]),
            RuntimeSettings = doc.Get("runtimeSettings") is PyObject runtime ? runtime : new PyObject(),
            Shaders = shaders,
            StoryRuntime = storyRuntime,
            EmbeddedShaders = embeddedShaders,
        };
    }

    static Dictionary<(string File, long PathId), EmbeddedShader> LoadEmbeddedShaders(
        Dictionary<string, StoryRuntimeEntry> storyRuntime,
        Dictionary<string, ShaderDump.Dump> shaders)
    {
        var embedded = new Dictionary<(string File, long PathId), EmbeddedShader>(new EmbeddedShaderKeyComparer());
        foreach (var entry in storyRuntime.Values)
        {
            var artifactMap = entry.Artifacts.ToDictionary(item => item.Name, StringComparer.Ordinal);
            if (!artifactMap.TryGetValue("shaders/shaders.json", out var indexArtifact)) continue;
            var dumpsByName = new Dictionary<string, ShaderDump.Dump>(StringComparer.Ordinal);
            foreach (var rowValue in UnityTree.List(PyJson.Parse(indexArtifact.Bytes)))
            {
                var record = UnityTree.Obj(rowValue);
                var name = UnityTree.Str(record["name"]);
                var parsedName = "shaders/" + UnityTree.Str(record["parsed"]);
                Require(artifactMap.TryGetValue(parsedName, out var parsedArtifact), $"Missing storyRuntime shader {parsedName}");
                var parsed = UnityTree.Obj(PyJson.Parse(parsedArtifact!.Bytes));
                var variants = UnityTree.List(record["variants"]).Select(v =>
                {
                    var r = UnityTree.Obj(v);
                    var file = UnityTree.Str(r["file"]);
                    var variantKey = "shaders/" + file;
                    Require(artifactMap.TryGetValue(variantKey, out var variantArtifact), $"Missing storyRuntime shader variant {variantKey}");
                    return new ShaderDump.Variant(file, UnityTree.Long(r["subShader"]), UnityTree.Long(r["pass"]), UnityTree.Str(r["stage"]),
                        UnityTree.List(r["keywords"]).Select(UnityTree.Str).ToList(), variantArtifact!.Bytes);
                }).ToList();
                var dump = new ShaderDump.Dump(name, UnityTree.Str(record["source"]), parsed, variants);
                dumpsByName[name] = dump;
                if (name == "UI/Default")
                {
                    if (shaders.TryGetValue(name, out var existingDefault))
                        shaders[name] = AdvScene.MergeShaderDump(existingDefault, dump);
                    else shaders.Add(name, dump);
                }
            }
            if (dumpsByName.Count == 0) continue;
            CollectEmbeddedShaders(PyJson.Parse(entry.DocumentBytes), dumpsByName, embedded);
        }
        return embedded;
    }

    static void CollectEmbeddedShaders(
        object? value,
        Dictionary<string, ShaderDump.Dump> dumpsByName,
        Dictionary<(string File, long PathId), EmbeddedShader> output)
    {
        switch (value)
        {
            case PyObject obj:
                if (obj.Get("shader") is string shaderName &&
                    obj.Get("$ref") is PyObject reference &&
                    reference.Get("type") as string == "Shader" &&
                    reference.Get("file") is string { Length: > 0 } file &&
                    reference.Get("pathId") is long pathId &&
                    pathId != 0 &&
                    dumpsByName.TryGetValue(shaderName, out var dump))
                {
                    var key = (file, pathId);
                    if (output.TryGetValue(key, out var existing))
                        output[key] = existing with { Dump = AdvScene.MergeShaderDump(existing.Dump, dump) };
                    else
                        output[key] = new EmbeddedShader(file, pathId, obj, dump);
                }
                foreach (var (_, child) in obj) CollectEmbeddedShaders(child, dumpsByName, output);
                break;
            case System.Collections.IList list:
                foreach (var child in list) CollectEmbeddedShaders(child, dumpsByName, output);
                break;
        }
    }

    sealed class EmbeddedShaderKeyComparer : IEqualityComparer<(string File, long PathId)>
    {
        public bool Equals((string File, long PathId) x, (string File, long PathId) y) =>
            x.PathId == y.PathId && StringComparer.OrdinalIgnoreCase.Equals(x.File, y.File);
        public int GetHashCode((string File, long PathId) obj) =>
            HashCode.Combine(StringComparer.OrdinalIgnoreCase.GetHashCode(obj.File), obj.PathId);
    }

    static Dictionary<string, StoryRuntimeEntry> LoadStoryRuntime(string directory, object? value)
    {
        var result = new Dictionary<string, StoryRuntimeEntry>(StringComparer.Ordinal);
        if (value == null) return result;
        var runtime = value as PyObject ?? throw new InvalidDataException("Invalid storyRuntime manifest");
        var entries = runtime.Get("entries") as PyObject ?? throw new InvalidDataException("Missing storyRuntime entries");
        var root = Path.GetFullPath(directory) + Path.DirectorySeparatorChar;
        foreach (var (key, rawEntry) in entries)
        {
            Require(key.Length is > 0 and <= 1024 && !key.Any(char.IsControl), "Invalid storyRuntime key");
            var entry = rawEntry as PyObject ?? throw new InvalidDataException($"Invalid storyRuntime entry {key}");
            var documentPath = UnityTree.Str(entry.Get("document"));
            var artifactRows = UnityTree.List(entry.Get("artifacts"));
            Require(artifactRows.Count > 0, $"Story runtime entry {key} has no artifacts");
            var names = new HashSet<string>(StringComparer.Ordinal);
            var artifacts = new List<StoryRuntimeArtifact>();
            string? documentName = null; byte[]? documentBytes = null;
            foreach (var row in artifactRows)
            {
                var artifact = row as PyObject ?? throw new InvalidDataException($"Invalid storyRuntime artifact in {key}");
                var name = UnityTree.Str(artifact.Get("name"));
                var path = UnityTree.Str(artifact.Get("path"));
                var mediaType = UnityTree.Str(artifact.Get("mediaType"));
                var bytes = UnityTree.Long(artifact.Get("bytes"));
                var sha256 = UnityTree.Str(artifact.Get("sha256"));
                Require(IsStoryRuntimeArtifactName(name, out var documentNameCandidate, out var media),
                    $"Invalid storyRuntime artifact name {key}/{name}");
                Require(names.Add(name) && mediaType == media && sha256.Length == 64 && sha256.All(char.IsAsciiHexDigitLower) && bytes > 0,
                    $"Invalid storyRuntime artifact metadata {key}/{name}");
                Require(IsSafeStoryRuntimePath(path) && path.StartsWith("story-runtime/", StringComparison.Ordinal),
                    $"Unsafe storyRuntime artifact path {key}/{path}");
                if (name is "prefab.json" or "asset.json")
                {
                    Require(documentName == null && path == documentPath &&
                        path.StartsWith("story-runtime/entries/", StringComparison.Ordinal) && path.EndsWith(".json", StringComparison.Ordinal),
                        $"Invalid storyRuntime document {key}/{name}");
                    documentName = documentNameCandidate;
                }
                else if (name.StartsWith("assets/", StringComparison.Ordinal))
                {
                    Require(name == $"assets/{sha256}.png" && path == "story-runtime/" + name,
                        $"Invalid storyRuntime PNG path {key}/{name}");
                }
                else
                {
                    var extension = name.EndsWith(".json", StringComparison.Ordinal) ? ".json" : ".glsl";
                    Require(path == $"story-runtime/shaders/{sha256}{extension}",
                        $"Invalid storyRuntime shader path {key}/{name}");
                }
                var full = Path.GetFullPath(Path.Combine(directory, path.Replace('/', Path.DirectorySeparatorChar)));
                Require(full.StartsWith(root, StringComparison.OrdinalIgnoreCase) && File.Exists(full),
                    $"Missing storyRuntime artifact {key}/{path}");
                var data = File.ReadAllBytes(full);
                Require(data.LongLength == bytes && Convert.ToHexStringLower(SHA256.HashData(data)) == sha256,
                    $"Story runtime artifact digest mismatch {key}/{path}");
                if (documentNameCandidate != null && documentName == documentNameCandidate) documentBytes = data;
                artifacts.Add(new(name, mediaType, data, sha256));
            }
            Require(documentName != null && documentBytes != null && documentBytes.Length > 0,
                $"Story runtime entry {key} has no document");
            Require(!result.ContainsKey(key), $"Duplicate storyRuntime entry {key}");
            result.Add(key, new(key, documentName!, documentBytes!, [.. artifacts]));
        }
        return result;
    }

    internal static bool IsStoryRuntimeArtifactName(string name, out string? documentName, out string mediaType)
    {
        documentName = null;
        if (name is "prefab.json" or "asset.json") { documentName = name; mediaType = "application/json"; return true; }
        if (name.StartsWith("assets/", StringComparison.Ordinal) && name.Length == "assets/".Length + 64 + 4 &&
            name.EndsWith(".png", StringComparison.Ordinal) && name[7..^4].All(char.IsAsciiHexDigitLower))
        { mediaType = "image/png"; return true; }
        if (name.StartsWith("shaders/", StringComparison.Ordinal) && AdvScene.RequireSafeRelativePath(name) == name &&
            (name.EndsWith(".glsl", StringComparison.Ordinal) || name.EndsWith(".json", StringComparison.Ordinal)))
        { mediaType = name.EndsWith(".json", StringComparison.Ordinal) ? "application/json" : "text/plain; charset=utf-8"; return true; }
        mediaType = "";
        return false;
    }

    static bool IsSafeStoryRuntimePath(string path) =>
        path.Length is > 0 and <= 1024 && !Path.IsPathRooted(path) && !path.Contains('\\') && !path.Any(char.IsControl) &&
        path.Split('/').All(part => part.Length is > 0 and <= 255 && part is not ("." or ".."));

    /// <summary>Extracts the APK data of `apkPath` into `directory` (created; replaced when it exists).</summary>
    public static void Extract(string apkPath, string directory, Config config) => Extract(apkPath, directory, config, null, null, null);

    /// <summary>Uses the verified scripts split and resolves JP datapack resources from their explicit bundle.</summary>
    public static void Extract(string apkPath, string directory, Config config, string? scriptsApk, string? sharedMaskApk = null) =>
        Extract(apkPath, directory, config, scriptsApk, sharedMaskApk, null);

    /// <summary>Extracts APK data with optional extra verified APKs supplying the embedded catalog and local bundles.</summary>
    public static void Extract(string apkPath, string directory, Config config, string? scriptsApk, string? sharedMaskApk, string[]? assetApks)
    {
        Require(scriptsApk != null || sharedMaskApk == null, "--shared-mask-apk requires --scripts-apk");
        directory = Path.TrimEndingDirectorySeparator(Path.GetFullPath(directory));
        Require(Path.GetDirectoryName(directory) != null, "APK data output cannot be a filesystem root");
        var extra = (assetApks ?? []).Where(path => !string.IsNullOrWhiteSpace(path)).Select(Path.GetFullPath).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
        Require(extra.Length == (assetApks ?? []).Length, "Duplicate or empty asset APK argument");
        foreach (var source in new[] { apkPath, scriptsApk, sharedMaskApk }.Concat(extra))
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
            var apk = StageBundles(apkPath, staging, config, scriptsApk, sharedMaskApk, extra);
            var candidates = new[] { apkPath, scriptsApk, sharedMaskApk }.Concat(extra).OfType<string>()
                .Select(Path.GetFullPath).Distinct(StringComparer.OrdinalIgnoreCase).ToArray();
            var story = StageStoryInputs(staging, config, candidates);
            var doc = ReadBundles(staging, config, apk, story);
            foreach (var name in new[] { "monoscripts.bundle", "data.unity3d", "datapack.unity3d", "unity default resources" })
                if (File.Exists(Path.Combine(staging, name))) File.Delete(Path.Combine(staging, name));
            foreach (var name in new[] { "story-bundles", "story-work" })
                if (Directory.Exists(Path.Combine(staging, name))) Directory.Delete(Path.Combine(staging, name), true);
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
    static PyObject StageBundles(string apkPath, string staging, Config config, string? scriptsApk, string? sharedMaskApk, string[] assetApks)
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
        if (assetApks.Length > 0)
            apk["assetsSha256"] = assetApks.Select(FileSha256).Select(digest => (object?)digest).ToList();
        return apk;
    }

    sealed record StoryLocation(Location Location, string Path);
    sealed record StoryInputs(Catalog Catalog, string[] Keys, Dictionary<uint, StoryLocation> Locations, string? DefaultResourcesPath);

    static StoryInputs? StageStoryInputs(string staging, Config config, string[] candidateApks)
    {
        var zips = new List<(string Path, FileStream Stream, ZipArchive Zip)>();
        try
        {
            foreach (var path in candidateApks)
            {
                var stream = File.OpenRead(path);
                try { zips.Add((path, stream, new ZipArchive(stream, ZipArchiveMode.Read))); }
                catch { stream.Dispose(); throw; }
            }
            var catalogs = new List<(string Apk, byte[] Bytes)>();
            foreach (var (path, _, zip) in zips)
                foreach (var name in new[] { "assets/aa/catalog.bin", "assets/aa/Android/catalog.bin" })
                {
                    if (zip.GetEntry(name) is not { } entry) continue;
                    var limit = Math.Min(config.InputBytes, 32L << 20);
                    Require(entry.Length is > 0 && entry.Length <= limit, $"{name}: size budget");
                    using var stream = entry.Open();
                    catalogs.Add((path, BinaryTools.ReadLimited(stream, limit)));
                }
            if (catalogs.Count == 0) return null;
            var catalogBytes = catalogs[0].Bytes;
            Require(catalogs.All(item => item.Bytes.AsSpan().SequenceEqual(catalogBytes)), "Conflicting embedded Addressables catalogs");
            var catalog = Catalog.Parse(catalogBytes);
            var keys = new SortedSet<string>(StringComparer.Ordinal)
            {
                "EmbCommon/Prefab/CameraManager", "EmbCommon/Prefab/UIManager", "EmbScene/Adv",
                "EmbCommon/Adv/Prefab/AdvCharacterField", "EmbCommon/Adv/Prefab/AdvBackgroundField",
                "EmbCommon/Adv/Prefab/AdvGlobalVolume", "EmbCommon/Adv/Settings/AdvPlayerSettings",
                "EmbCommon/Adv/Settings/AdvMasterIdSettings", "EmbUI/Prefab/UIAdvWidget",
                "EmbUI/Prefab/UIAdvChatWidget", "EmbUI/Prefab/Parts/Adv/Talk/UIDefaultTalkWindow",
            };
            foreach (var key in catalog.Keys.Keys.Where(key => key.StartsWith("EmbUI/Prefab/Parts/Adv/Talk/", StringComparison.Ordinal)))
                keys.Add(key);
            var staged = new Dictionary<string, string>(StringComparer.Ordinal);
            var locations = new Dictionary<uint, StoryLocation>();
            var counter = 0;
            string StageEntry(string entryPath, string name, Location location)
            {
                if (staged.TryGetValue(entryPath, out var known)) return known;
                var copies = new List<byte[]>();
                foreach (var (_, _, zip) in zips)
                {
                    if (zip.GetEntry(entryPath) is not { } entry) continue;
                    Require(entry.Length > 0 && entry.Length <= 32L << 20 && entry.Length <= config.InputBytes, $"{entryPath}: size budget");
                    using var stream = entry.Open();
                    var bytes = BinaryTools.ReadLimited(stream, config.InputBytes);
                    Require(bytes.LongLength == entry.Length, $"{entryPath}: truncated entry");
                    copies.Add(bytes);
                }
                Require(copies.Count > 0, $"Embedded catalog bundle is missing: {entryPath}");
                var data = copies[0];
                for (var i = 1; i < copies.Count; i++)
                    Require(data.AsSpan().SequenceEqual(copies[i]), $"Ambiguous embedded catalog bundle: {entryPath}");
                var encrypted = location.Provider == Catalog.Crypt && !Crypto.Builtin(name) &&
                    !data.AsSpan().StartsWith("UnityFS\0"u8);
                if (encrypted) Crypto.Decrypt(data, name, 0);
                var target = Path.Combine(staging, "story-bundles", $"bundle-{counter++:D4}.bundle");
                Directory.CreateDirectory(Path.GetDirectoryName(target)!);
                File.WriteAllBytes(target, data);
                staged.Add(entryPath, target);
                return target;
            }
            foreach (var key in keys)
            {
                if (!catalog.Keys.ContainsKey(key)) continue;
                foreach (var location in catalog.Closure(key))
                {
                    if (locations.ContainsKey(location.Id)) continue;
                    Require(Catalog.IsAddressablesRuntime(location.Internal), $"Unsupported embedded story runtime location for {key}");
                    var relative = location.Internal[Catalog.AddressablesRuntimePath.Length..].TrimStart('/');
                    Require(relative.EndsWith(".bundle", StringComparison.Ordinal) && IsSafeStoryRuntimePath(relative),
                        $"Unsafe embedded story runtime bundle path for {key}");
                    var name = relative[(relative.LastIndexOf('/') + 1)..];
                    if (name == "shared_monoscripts.bundle") continue;
                    var path = StageEntry("assets/aa/" + relative, name, location);
                    locations.Add(location.Id, new StoryLocation(location, path));
                }
            }
            string? defaultResources = null;
            foreach (var (_, _, zip) in zips)
            {
                if (zip.GetEntry("assets/bin/Data/Resources/unity default resources") is not { } entry) continue;
                Require(entry.Length > 0 && entry.Length <= config.InputBytes, "unity default resources: size budget");
                using var stream = entry.Open();
                var bytes = BinaryTools.ReadLimited(stream, config.InputBytes);
                Require(bytes.LongLength == entry.Length, "unity default resources: truncated entry");
                defaultResources = Path.Combine(staging, "unity default resources");
                File.WriteAllBytes(defaultResources, bytes);
                break;
            }
            return new StoryInputs(catalog, [.. keys], locations, defaultResources);
        }
        finally
        {
            foreach (var (_, stream, zip) in zips)
            {
                zip.Dispose();
                stream.Dispose();
            }
        }
    }

    static PyObject? ExtractStoryRuntime(string staging, Config config, StoryInputs? inputs, ApkData apk)
    {
        if (inputs == null) return null;
        var entries = new PyObject();
        var stored = new Dictionary<string, (long Bytes, string Sha256, string MediaType)>(StringComparer.Ordinal);
        var workRoot = Path.Combine(staging, "story-work");
        var runtimeRoot = Path.Combine(staging, "story-runtime");
        var rawFiles = inputs.DefaultResourcesPath == null
            ? null
            : new List<(string, string)> { ("unity default resources", inputs.DefaultResourcesPath) };
        void Store(string relativePath, byte[] data, string sha256, string mediaType)
        {
            Require(IsSafeStoryRuntimePath(relativePath) && relativePath.StartsWith("story-runtime/", StringComparison.Ordinal),
                $"Unsafe story runtime artifact path {relativePath}");
            if (stored.TryGetValue(relativePath, out var known))
            {
                Require(known.Bytes == data.LongLength && known.Sha256 == sha256 && known.MediaType == mediaType,
                    $"Story runtime artifact collision {relativePath}");
                return;
            }
            var target = Path.Combine(staging, relativePath.Replace('/', Path.DirectorySeparatorChar));
            Directory.CreateDirectory(Path.GetDirectoryName(target)!);
            File.WriteAllBytes(target, data);
            stored.Add(relativePath, (data.LongLength, sha256, mediaType));
        }
        foreach (var key in inputs.Keys)
        {
            Artifact[] artifacts;
            string output;
            var keyHash = Convert.ToHexStringLower(SHA256.HashData(System.Text.Encoding.UTF8.GetBytes(key)));
            if (inputs.Catalog.Keys.ContainsKey(key))
            {
                var workerInputs = new List<WorkerInput>();
                foreach (var location in inputs.Catalog.Closure(key))
                    if (inputs.Locations.TryGetValue(location.Id, out var staged))
                        workerInputs.Add(new(staged.Location, staged.Path));
                Require(workerInputs.Count > 0, $"No embedded bundles for story runtime key {key}");
                output = Path.Combine(workRoot, keyHash);
                var job = new WorkerJob(config, inputs.Catalog.Target(key), [.. workerInputs], output);
                artifacts = AdvScene.Export(job, job.Target.Internal, apk, null, rawFiles, true);
            }
            else if (key is "EmbCommon/Prefab/CameraManager" or "EmbCommon/Prefab/UIManager")
            {
                var bootInputs = new List<WorkerInput>();
                var dataPath = Path.Combine(staging, "data.unity3d");
                if (File.Exists(dataPath))
                    bootInputs.Add(new(new Location(1, "data.unity3d", "data.unity3d", Catalog.Plain,
                        "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource", [], null), dataPath));
                var packPath = Path.Combine(staging, "datapack.unity3d");
                if (File.Exists(packPath))
                    bootInputs.Add(new(new Location(2, "datapack.unity3d", "datapack.unity3d", Catalog.Plain,
                        "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource", [], null), packPath));
                Require(bootInputs.Count > 0, "Boot APK data is missing");
                output = Path.Combine(workRoot, keyHash);
                var job = new WorkerJob(config, new Location(0, key, key, Catalog.Plain, "UnityEngine.GameObject", [], null), [.. bootInputs], output);
                try { artifacts = AdvScene.Export(job, key, apk, key[(key.LastIndexOf('/') + 1)..], rawFiles, true); }
                catch (InvalidDataException error) when (error.Message.StartsWith("Boot GameObject ", StringComparison.Ordinal)) { continue; }
            }
            else continue;
            var rows = new List<object?>();
            var logical = new HashSet<string>(StringComparer.Ordinal);
            string? documentPath = null;
            foreach (var artifact in artifacts.OrderBy(item => item.Name, StringComparer.Ordinal))
            {
                Require(AdvScene.RequireSafeRelativePath(artifact.Name) == artifact.Name,
                    $"Unsafe story runtime artifact {key}/{artifact.Name}");
                Require(IsStoryRuntimeArtifactName(artifact.Name, out var documentName, out var expectedMedia) &&
                    artifact.MediaType == expectedMedia && artifact.Bytes > 0,
                    $"Invalid story runtime artifact {key}/{artifact.Name}");
                var path = Path.GetFullPath(Path.Combine(output, artifact.Name.Replace('/', Path.DirectorySeparatorChar)));
                Require(path.StartsWith(Path.GetFullPath(output) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase) && File.Exists(path),
                    $"Missing story runtime artifact {key}/{artifact.Name}");
                var bytes = File.ReadAllBytes(path);
                var sha256 = Convert.ToHexStringLower(SHA256.HashData(bytes));
                Require(logical.Add(artifact.Name) && bytes.LongLength == artifact.Bytes && sha256 == artifact.Sha256,
                    $"Story runtime artifact digest mismatch {key}/{artifact.Name}");
                if (artifact.Name.StartsWith("assets/", StringComparison.Ordinal))
                    Require(artifact.Name == $"assets/{sha256}.png" && bytes.AsSpan().StartsWith(new byte[] { 137, 80, 78, 71, 13, 10, 26, 10 }),
                        $"Story runtime PNG digest or header mismatch {key}/{artifact.Name}");
                var relative = documentName != null
                    ? $"story-runtime/entries/{keyHash}.json"
                    : artifact.Name.StartsWith("assets/", StringComparison.Ordinal)
                        ? "story-runtime/" + artifact.Name
                        : $"story-runtime/shaders/{sha256}{(artifact.Name.EndsWith(".json", StringComparison.Ordinal) ? ".json" : ".glsl")}";
                if (documentName != null)
                {
                    Require(documentPath == null, $"Story runtime entry {key} has multiple documents");
                    documentPath = relative;
                }
                Store(relative, bytes, sha256, expectedMedia);
                rows.Add(new PyObject
                {
                    ["name"] = artifact.Name,
                    ["path"] = relative,
                    ["mediaType"] = expectedMedia,
                    ["bytes"] = bytes.LongLength,
                    ["sha256"] = sha256,
                });
            }
            Require(documentPath != null && rows.Count > 0, $"Story runtime entry {key} has no document");
            Require(!entries.ContainsKey(key), $"Duplicate story runtime entry {key}");
            entries[key] = new PyObject { ["document"] = documentPath, ["artifacts"] = rows };
        }
        if (entries.Count == 0) return null;
        Require(Directory.Exists(runtimeRoot), "Story runtime output is missing");
        return new PyObject { ["entries"] = entries };
    }

    static PyObject ReadBundles(string staging, Config config, PyObject apk, StoryInputs? story)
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
            // actual shader program from APK boot data (or split unity default resources) so StoryUI can bind it.
            if (story?.DefaultResourcesPath is { } defaultResourcesPath &&
                manager.Files.All(f => !StringComparer.OrdinalIgnoreCase.Equals(Path.GetFileName(f.name), "unity default resources")))
            {
                manager.LoadAssetsFile(new MemoryStream(File.ReadAllBytes(defaultResourcesPath)), "unity default resources", false);
            }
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
            var scriptTable = new Dictionary<long, (string Assembly, string Namespace, string Class)>();
            foreach (var row in classes)
            {
                var r = UnityTree.List(row);
                scriptTable[UnityTree.Long(r[0])] = (UnityTree.Str(r[1]), UnityTree.Str(r[2]), UnityTree.Str(r[3]));
            }
            var partial = new ApkData
            {
                Sha256 = UnityTree.Str(apk["sha256"]),
                UnityVersion = unity ?? "",
                ScriptFile = scriptFile!,
                Scripts = scriptTable,
                Resources = resources,
                RuntimeSettings = runtimeSettings,
                Shaders = shaders,
                StoryRuntime = new(StringComparer.Ordinal),
            };
            var storyRuntime = ExtractStoryRuntime(staging, config, story, partial);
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
            var document = new PyObject
            {
                ["format"] = (long)Format,
                ["apk"] = apk,
                ["scripts"] = new PyObject { ["file"] = scriptFile, ["classes"] = classes },
                ["resources"] = resources,
                ["runtimeSettings"] = runtimeSettings,
                ["shaders"] = records,
            };
            if (storyRuntime != null) document["storyRuntime"] = storyRuntime;
            return document;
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
