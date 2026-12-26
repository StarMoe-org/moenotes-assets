using System.Collections;
using System.Security.Cryptography;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using AssetsTools.NET.Texture;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

/// <summary>
/// Deterministic typed Unity prefab/scene and story asset export from a WorkerJob bundle closure.
/// </summary>
public static class AdvScene
{
    const int MaxNodes = 10000;
    const int MaxObjects = 50000;
    const int MaxReferences = 250000;
    const int MaxDepth = 128;
    const int MaxContainerEntries = 100000;
    // Scalar fields in curves, fonts and shader tables are not separate Unity objects.
    const int MaxTreeValues = 2_000_000;

    internal static string ExpectedContainerType(string key)
    {
        RequireSafeRelativePath(key);
        if (key.StartsWith("Adv/PostEffect/", StringComparison.Ordinal)) return "VolumeProfile";
        if (key.StartsWith("Adv/Transition/", StringComparison.Ordinal)) return "RuleTransitionSettings";
        if (key.StartsWith("Adv/Timeline/", StringComparison.Ordinal)) return "TimelineAsset";
        if (key.StartsWith("Adv/Chat/Icon/", StringComparison.Ordinal) || key.StartsWith("Adv/Chat/Stamp/", StringComparison.Ordinal)) return "Sprite";
        if (key.StartsWith("EmbCommon/Adv/Settings/", StringComparison.Ordinal))
        {
            var name = key.Split('/')[^1];
            Require(name is "AdvPlayerSettings" or "AdvMasterIdSettings", $"Unsupported ADV settings key {key}");
            return name;
        }
        return "GameObject";
    }

    readonly record struct ScriptInfo(string Namespace, string ClassName)
    {
        public string FullName => Namespace.Length == 0 ? ClassName : $"{Namespace}.{ClassName}";
    }

    readonly record struct ObjectKey(AssetsFileInstance File, long PathId);
    sealed record AssetRef(AssetsFileInstance File, AssetFileInfo Info)
    {
        public ObjectKey Key => new(File, Info.PathId);
        public int TypeId => Info.TypeId;
        public string Type => RequireSupportedTypeName(TypeId);
    }
    sealed record Node(AssetRef GameObject, AssetRef Transform, string Path, List<AssetRef> Components, List<Node> Children);
    sealed class Budget(long outputLimit)
    {
        public int Nodes;
        public int Objects;
        public int References;
        public long OutputBytes;
        public long OutputLimit { get; } = outputLimit;
        public void AddNode() => Require(++Nodes <= MaxNodes, "ADV scene node budget");
        public void AddObject() => Require(++Objects <= MaxObjects, "ADV scene object budget");
        public void AddReference() => Require(++References <= MaxReferences, "ADV scene PPtr budget");
        public void AddBytes(long bytes)
        {
            Require(bytes >= 0 && bytes <= OutputLimit - OutputBytes, "ADV scene output budget");
            OutputBytes += bytes;
        }
    }

    /// <summary>
    /// Exports the unique container entry of the expected type, by explicit id or job.Target.Internal.
    /// References are restricted to job.Inputs and the pinned APK MonoScript table.
    /// </summary>
    public static Artifact[] Export(WorkerJob job, string? containerGameObjectInternalId = null) =>
        Export(job, containerGameObjectInternalId, null, null);

    internal static Artifact[] Export(WorkerJob job, string? containerGameObjectInternalId, ApkData? apkData, string? bootObjectName = null,
        IReadOnlyList<(string Name, string Path)>? rawFiles = null, bool inMemory = false)
    {
        ArgumentNullException.ThrowIfNull(job);
        job.Config.Validate();
        Require(job.Inputs.Length is > 0 and <= 10000, "ADV scene input bundle budget");
        var internalId = containerGameObjectInternalId ?? job.Target.Internal;
        RequireSafeRelativePath(internalId);
        Require(!internalId.Any(char.IsControl), "Invalid ADV scene container id");
        Directory.CreateDirectory(job.Output);

        var manager = Worker.Manager(job.Config);
        try
        {
            var files = Worker.LoadBundles(manager, job, inMemory);
            if (rawFiles != null)
            {
                foreach (var (name, path) in rawFiles)
                {
                    Require(!string.IsNullOrWhiteSpace(name) && !name.Any(char.IsControl) && File.Exists(path),
                        $"Missing raw serialized-file input {name}");
                    Require(files.All(file => !StringComparer.Ordinal.Equals(file.name, name)),
                        $"Ambiguous raw serialized-file name {name}");
                    files.Add(manager.LoadAssetsFile(new MemoryStream(File.ReadAllBytes(path)), name, false));
                }
            }
            Require(files.Count is > 0 and <= 10000, "ADV scene serialized-file budget");
            Require(files.Select(file => file.name).Distinct(StringComparer.Ordinal).Count() == files.Count,
                "Ambiguous Unity serialized-file names in bundle closure");
            var resolver = new Exporter(manager, files, job, internalId,
                apkData ?? (job.ApkData is null ? null : ApkData.Load(job.ApkData)), bootObjectName);
            return resolver.Run();
        }
        finally { manager.UnloadAll(true); }
    }

    sealed class Exporter(AssetsManager manager, List<AssetsFileInstance> files, WorkerJob job, string internalId,
        ApkData? apk, string? bootObjectName)
    {
        readonly Dictionary<ObjectKey, AssetTypeValueField> fields = [];
        readonly Dictionary<ObjectKey, PyObject> trees = [];
        readonly Dictionary<ObjectKey, PyObject> browserFontRecords = [];
        readonly Dictionary<string, ShaderDump.Dump> shaderDumps = new(StringComparer.Ordinal);
        readonly Dictionary<ObjectKey, ShaderDump.Dump> shaderDumpsByObject = [];
        readonly HashSet<ObjectKey> countedObjects = [];
        readonly Counter typedTreeBudget = new(alreadyResolved: true);
        readonly Dictionary<string, Artifact> artifacts = new(StringComparer.Ordinal);
        readonly HashSet<ObjectKey> expanding = [];
        readonly Dictionary<ObjectKey, string> gameObjectPaths = [];
        readonly HashSet<string> nodePaths = new(StringComparer.Ordinal);
        readonly Budget budget = new(job.Config.OutputBytes);
        readonly Dictionary<ObjectKey, ScriptInfo> scripts = [];
        readonly Dictionary<ObjectKey, string> componentPaths = [];

        public Artifact[] Run()
        {
            var rootSet = FindRoots(internalId, bootObjectName);
            var root = rootSet.Roots[0];
            var prefab = rootSet.Roots.All(item => item.TypeId == (int)AssetClassID.GameObject);
            Require(prefab || rootSet.Roots.Count == 1, "ADV scene container has multiple non-GameObject roots");
            PyObject document;
            if (prefab)
            {
                var nodes = new List<object?>();
                foreach (var tree in rootSet.Roots.Select(item => BuildHierarchy(item)).OrderBy(item => item.Path, StringComparer.Ordinal))
                    Flatten(tree, nodes);
                document = new PyObject { ["key"] = job.Target.Key, ["nodes"] = nodes, ["canvas"] = null };
                if (rootSet.Scene) document["scene"] = true;
            }
            else document = root.TypeId == (int)AssetClassID.Sprite ? Sprite(root) : Scriptable(root);
            if (shaderDumps.Count > 0)
            {
                var shaderOutput = BuildShaderOutput(shaderDumps.Values);
                document["shaders"] = new PyObject
                {
                    ["index"] = "shaders/shaders.json",
                    ["names"] = shaderDumps.Keys.Order(StringComparer.Ordinal).Cast<object?>().ToList(),
                };
                foreach (var (path, file) in shaderOutput.Files)
                    Put(path, file.Bytes, file.MediaType, job.Target.Key, null);
            }
            else if (rootSet.Scene)
            {
                // Story scenes without shader references still expose the real scene shader index the runtime merges.
                var shaderOutput = BuildShaderOutput([]);
                document["shaders"] = new PyObject { ["index"] = "shaders/shaders.json", ["names"] = new List<object?>() };
                foreach (var (path, file) in shaderOutput.Files)
                    Put(path, file.Bytes, file.MediaType, job.Target.Key, null);
            }
            var json = PyJson.Minified(Normalize(document, _ => throw new InvalidDataException("Unexpected ADV PPtr"), 0, typedTreeBudget));
            Put(prefab ? "prefab.json" : "asset.json", json, "application/json", job.Target.Key, null);
            return artifacts.Values.OrderBy(file => file.Name, StringComparer.Ordinal).ToArray();
        }

        sealed record RootSet(List<AssetRef> Roots, bool Scene);

        RootSet FindRoots(string id, string? bootName)
        {
            if (bootName != null)
            {
                var matches = new List<AssetRef>();
                foreach (var file in files)
                    matches.AddRange(RootGameObjects(file).Where(go => StringComparer.Ordinal.Equals(ReadName(go), bootName)));
                Require(matches.Count == 1, $"Boot GameObject {bootName}: {matches.Count} matches");
                return new([matches[0]], false);
            }
            var scene = id.EndsWith(".unity", StringComparison.OrdinalIgnoreCase);
            if (scene)
            {
                var sceneFiles = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
                foreach (var file in files)
                {
                    foreach (var info in file.file.GetAssetsOfType(AssetClassID.AssetBundle))
                    {
                        manager.LoadClassDatabaseFromPackage(file.file.Metadata.UnityVersion);
                        var bundleField = manager.GetBaseField(file, info);
                        var hashes = bundleField["m_SceneHashes"];
                        if (hashes.IsDummy) continue;
                        var entries = hashes["Array"];
                        if (entries.IsDummy) continue;
                        foreach (var entry in entries.Children)
                        {
                            var path = entry["first"].AsString;
                            var cab = entry["second"].AsString;
                            if (StringComparer.OrdinalIgnoreCase.Equals(path, id) && !string.IsNullOrWhiteSpace(cab))
                                sceneFiles.Add(cab);
                        }
                    }
                }
                Require(sceneFiles.Count > 0, $"{id}: scene AssetBundle has no matching m_SceneHashes");
                var roots = new List<AssetRef>();
                foreach (var file in files)
                {
                    if (!sceneFiles.Any(cab => file.name.StartsWith(cab, StringComparison.OrdinalIgnoreCase))) continue;
                    roots.AddRange(RootGameObjects(file));
                }
                Require(roots.Count > 0, $"{id}: no scene roots");
                return new(roots, true);
            }
            return new([FindContainer(id)], false);
        }

        List<AssetRef> RootGameObjects(AssetsFileInstance file)
        {
            var output = new List<AssetRef>();
            foreach (var classId in new[] { AssetClassID.Transform, AssetClassID.RectTransform })
            {
                foreach (var info in file.file.GetAssetsOfType(classId))
                {
                    var transform = Object(file, info);
                    var tree = Tree(transform);
                    var father = tree.Get("m_Father") as PyObject;
                    if (father == null || !UnityTree.IsPPtr(father) || UnityTree.Long(father["m_PathID"]) != 0) continue;
                    var goPointer = tree.Get("m_GameObject") as PyObject
                        ?? throw new InvalidDataException($"{file.name}:{info.PathId}: root Transform has no GameObject");
                    var go = Resolve(file, goPointer);
                    Require(go?.TypeId == (int)AssetClassID.GameObject, $"{file.name}:{info.PathId}: root Transform has no GameObject");
                    output.Add(go!);
                }
            }
            return output;
        }

        AssetRef FindContainer(string id)
        {
            var matches = new List<AssetRef>();
            foreach (var file in files)
            {
                foreach (var info in file.file.GetAssetsOfType(AssetClassID.AssetBundle))
                {
                    budget.AddObject();
                    var reader = file.file.Reader;
                    reader.Position = info.GetAbsoluteByteOffset(file.file);
                    var end = reader.Position + info.ByteSize;
                    _ = reader.ReadCountStringInt32(); reader.Align();
                    var preload = reader.ReadInt32();
                    Require(preload >= 0 && preload <= 1000000 && reader.Position + preload * 12L <= end, "ADV scene preload reference budget");
                    reader.Position += preload * 12L;
                    var count = reader.ReadInt32();
                    Require(count is >= 0 and <= MaxContainerEntries, "ADV scene container entry budget");
                    for (var index = 0; index < count; index++)
                    {
                        var name = reader.ReadCountStringInt32(); reader.Align();
                        _ = reader.ReadInt32(); _ = reader.ReadInt32();
                        var fileId = reader.ReadInt32(); var pathId = reader.ReadInt64();
                        Require(reader.Position <= end, "ADV scene container exceeds serialized object");
                        if (!StringComparer.Ordinal.Equals(name, id)) continue;
                        var target = Resolve(file, fileId, pathId);
                        Require(target != null, $"{id}: null AssetBundle container reference");
                        Require(matches.Count < MaxContainerEntries, "ADV scene candidate budget");
                        matches.Add(target!);
                    }
                }
            }
            // Reading a MonoScript may reposition the same file reader used for m_Container.
            var expected = ExpectedContainerType(job.Target.Key);
            var candidates = matches.Where(target => expected switch
            {
                "GameObject" => target.TypeId == (int)AssetClassID.GameObject,
                "Sprite" => target.TypeId == (int)AssetClassID.Sprite,
                _ => target.TypeId == (int)AssetClassID.MonoBehaviour && MonoBehaviourScript(target).ClassName == expected,
            }).ToArray();
            return RequireUnique(candidates, $"ADV scene container {id}: expected {expected}");
        }

        Node BuildHierarchy(AssetRef gameObject, string? parentPath = null, int depth = 0)
        {
            Require(depth <= MaxDepth, "ADV scene hierarchy depth budget");
            budget.AddNode();
            var key = gameObject.Key;
            Require(!gameObjectPaths.ContainsKey(key), $"Repeated or cyclic GameObject {gameObject.File.name}:{gameObject.Info.PathId}");
            var goField = Field(gameObject);
            var name = ReadName(gameObject);
            RequireSafeNodeName(name);
            var path = parentPath is null ? name : $"{parentPath}/{name}";
            RequireSafeRelativePath(path);
            nodePaths.Add(path);
            gameObjectPaths.Add(key, path);

            var componentsField = goField["m_Component"]["Array"];
            Require(componentsField.Children.Count is > 0 and <= 10000, $"{path}: component budget");
            var components = new List<AssetRef>(componentsField.Children.Count);
            AssetRef? transform = null;
            foreach (var item in componentsField.Children)
            {
                var pointer = item["component"];
                var component = Resolve(gameObject.File, pointer);
                Require(component != null, $"{path}: missing component PPtr");
                var componentType = component!.TypeId;
                var owner = Field(component)["m_GameObject"];
                Require(!owner.IsDummy && SameObject(Resolve(component.File, owner), gameObject),
                    $"{path}: component points to a different GameObject");
                Require(componentPaths.TryAdd(component.Key, path), $"{path}: repeated component reference");
                if (componentType is (int)AssetClassID.Transform or (int)AssetClassID.RectTransform)
                {
                    Require(transform is null, $"{path}: multiple Transform components");
                    transform = component;
                }
                else components.Add(component);
            }
            Require(transform != null, $"{path}: no Transform component");
            var childPointers = Field(transform!)["m_Children"]["Array"];
            Require(childPointers.Children.Count <= MaxNodes, $"{path}: child budget");
            var children = new List<Node>(childPointers.Children.Count);
            foreach (var pointer in childPointers.Children)
            {
                var childTransform = Resolve(transform!.File, pointer);
                Require(childTransform is not null && childTransform.TypeId is (int)AssetClassID.Transform or (int)AssetClassID.RectTransform,
                    $"{path}: invalid child Transform reference");
                Require(SameObject(Resolve(childTransform!.File, Field(childTransform)["m_Father"]), transform),
                    $"{path}: child Transform father mismatch");
                var childGo = Resolve(childTransform.File, Field(childTransform)["m_GameObject"]);
                Require(childGo is not null && childGo.TypeId == (int)AssetClassID.GameObject, $"{path}: child has no GameObject");
                children.Add(BuildHierarchy(childGo!, path, depth + 1));
            }
            return new(gameObject, transform!, path, components, children);
        }

        void Flatten(Node node, List<object?> output)
        {
            var go = Tree(node.GameObject);
            var components = new List<object?>();
            foreach (var component in node.Components)
            {
                var typed = ResolvedFields(component);
                // Unity also serializes Behaviour.enabled as UInt8. The story UI consumes a boolean.
                if (typed.Get("m_Enabled") is long enabled)
                {
                    Require(enabled is 0 or 1, $"{node.Path}: invalid m_Enabled flag");
                    typed["m_Enabled"] = enabled == 1;
                }
                var record = new PyObject { ["type"] = component.Type, ["class"] = component.Type, ["fields"] = typed };
                if (component.TypeId == (int)AssetClassID.MonoBehaviour)
                {
                    var script = MonoBehaviourScript(component);
                    record["class"] = script.ClassName;
                    record["fullClass"] = script.FullName;
                }
                foreach (var (fieldName, value) in typed)
                    if (fieldName is not ("m_GameObject" or "m_Script" or "type" or "class" or "fullClass" or "fields")) record[fieldName] = value;
                components.Add(record);
            }

            var normalizedGo = ResolvedFields(node.GameObject);
            var normalizedTransform = ResolvedFields(node.Transform);
            var pos = GetField(normalizedTransform, "m_LocalPosition");
            var rotation = GetField(normalizedTransform, "m_LocalRotation");
            var scale = GetField(normalizedTransform, "m_LocalScale");
            var recordNode = new PyObject
            {
                ["path"] = node.Path,
                ["name"] = node.Path.Split('/')[^1],
                ["active"] = UnityTree.Truthy(go.Get("m_IsActive")),
                ["layer"] = go.Get("m_Layer"),
                ["tag"] = go.Get("m_Tag"),
                ["localPosition"] = pos,
                ["localRotation"] = rotation,
                ["localScale"] = scale,
                ["components"] = components,
                ["gameObject"] = normalizedGo,
                ["transform"] = normalizedTransform,
            };
            if (UnityTree.Obj(normalizedTransform).ContainsKey("m_AnchorMin"))
            {
                var rect = new PyObject();
                foreach (var field in new[] { "m_AnchorMin", "m_AnchorMax", "m_AnchoredPosition", "m_SizeDelta", "m_Pivot" })
                    if (UnityTree.Obj(normalizedTransform).TryGetValue(field, out var value)) rect[field] = value;
                recordNode["rect"] = rect;
            }
            output.Add(recordNode);
            foreach (var child in node.Children) Flatten(child, output);
        }

        PyObject ResolvedFields(AssetRef asset, bool includeFontRecord = true) => UnityTree.Obj(Normalize(Tree(asset),
            pointer => Reference(asset, pointer, includeFontRecord), 0, typedTreeBudget));

        T Expand<T>(AssetRef target, Func<T> read)
        {
            Require(expanding.Count < MaxDepth, "ADV scene asset depth budget");
            Require(expanding.Add(target.Key), $"Cyclic ADV asset {target.File.name}:{target.Info.PathId}");
            try { return read(); }
            finally { expanding.Remove(target.Key); }
        }

        PyObject Scriptable(AssetRef target, bool volumeComponent = false) => Expand(target, () =>
        {
            Require(target.TypeId == (int)AssetClassID.MonoBehaviour, $"{target.Type}: expected scriptable MonoBehaviour");
            var script = MonoBehaviourScript(target);
            var tree = Tree(target);
            var owner = UnityTree.Obj(tree.Get("m_GameObject"));
            Require(UnityTree.IsPPtr(owner) && UnityTree.Long(owner["m_PathID"]) == 0, $"{script.FullName} is not a standalone asset");
            return ProjectScriptable(script.ClassName, tree,
                value => Normalize(value, pointer => Reference(target, pointer), 0, typedTreeBudget),
                pointer => Scriptable(Resolve(target.File, pointer) ?? throw new InvalidDataException("Null VolumeProfile component"), true),
                volumeComponent);
        });

        object? Reference(AssetRef owner, PyObject pointer, bool includeFontRecord = true)
        {
            var fileId = checked((int)UnityTree.Long(pointer["m_FileID"]));
            var pathId = UnityTree.Long(pointer["m_PathID"]);
            if (ApkScript(owner.File, fileId, pathId) is { } external)
                return new PyObject
                {
                    ["$ref"] = new PyObject { ["type"] = "MonoScript", ["file"] = apk!.ScriptFile, ["pathId"] = pathId, ["name"] = external.ClassName },
                    ["script"] = external.FullName,
                };
            if (ApkEmbeddedShader(owner.File, fileId, pathId) is { } embeddedShader)
            {
                if (shaderDumps.TryGetValue(embeddedShader.Dump.Name, out var existing))
                    shaderDumps[embeddedShader.Dump.Name] = MergeShaderDump(existing, embeddedShader.Dump);
                else shaderDumps[embeddedShader.Dump.Name] = embeddedShader.Dump;
                return CanonicalValue(embeddedShader.Reference);
            }
            var target = Resolve(owner.File, fileId, pathId);
            if (target is null) return null;
            ScriptInfo? scriptInfo = target.TypeId == (int)AssetClassID.MonoBehaviour ? MonoBehaviourScript(target) : null;
            var isFontAsset = scriptInfo is { } scriptValue && IsTmpFontAssetScript(scriptValue.Namespace, scriptValue.ClassName);
            var type = isFontAsset ? "TMP_FontAsset" : target.Type;
            var name = ReadName(target);
            var result = new PyObject
            {
                ["$ref"] = new PyObject
                {
                    ["type"] = type,
                    ["file"] = target.File.name,
                    ["pathId"] = target.Info.PathId,
                    ["name"] = name,
                }
            };

            if (target.TypeId == (int)AssetClassID.GameObject && gameObjectPaths.TryGetValue(target.Key, out var goPath))
                result["gameObject"] = goPath;
            else if (componentPaths.TryGetValue(target.Key, out var componentPath))
            {
                if (target.TypeId is (int)AssetClassID.Transform or (int)AssetClassID.RectTransform)
                    result["transform"] = componentPath;
                else
                {
                    result["gameObject"] = componentPath;
                    result["component"] = target.Type;
                    result["class"] = scriptInfo?.ClassName ?? target.Type;
                    if (scriptInfo is { } script) result["script"] = script.FullName;
                }
            }
            else if (target.TypeId == (int)AssetClassID.Texture2D)
            {
                var (path, width, height) = ExportTexture(target);
                foreach (var (key, value) in TextureMetadata(target, path, width, height)) result[key] = value;
            }
            else if (target.TypeId == (int)AssetClassID.Sprite)
            {
                foreach (var (key, value) in Sprite(target)) result[key] = value;
            }
            else if (target.TypeId is (int)AssetClassID.Material or (int)AssetClassID.AnimatorController or (int)AssetClassID.AnimationClip)
            {
                var label = target.TypeId switch
                {
                    (int)AssetClassID.AnimatorController => "controller",
                    (int)AssetClassID.AnimationClip => "clip",
                    _ => "material",
                };
                result[label] = name;
                result["fields"] = Expand(target, () => ResolvedFields(target, includeFontRecord));
            }
            else if (isFontAsset && includeFontRecord)
            {
                if (!browserFontRecords.TryGetValue(target.Key, out var fontRecord))
                {
                    fontRecord = Expand(target, () => ProjectBrowserFontRecord(ResolvedFields(target, includeFontRecord: false), name));
                    browserFontRecords.Add(target.Key, fontRecord);
                }
                result["fontRecord"] = fontRecord;
            }
            else if (scriptInfo is { } behaviour)
            {
                result["script"] = behaviour.FullName;
                if (behaviour.ClassName == "VolumeProfile")
                    foreach (var (key, value) in Scriptable(target)) result[key] = value;
            }
            else if (target.TypeId == (int)AssetClassID.Shader)
            {
                ReadShaderDump(target);
                var parsed = Field(target)["m_ParsedForm"];
                Require(!parsed.IsDummy, $"{target.File.name}:{target.Info.PathId}: Shader has no parsed form");
                var parsedTree = Expand(target, () => Normalize(UnityTree.Read(parsed), nested => Reference(target, nested, includeFontRecord), 0, typedTreeBudget));
                result["shader"] = UnityTree.Obj(parsedTree).Get("m_Name") ?? name;
                result["parsed"] = parsedTree;
            }
            else if (target.TypeId == (int)AssetClassID.Mesh)
            {
                var mesh = Tree(target);
                result["mesh"] = name;
                var vertexCount = GetField(mesh, "m_VertexData");
                if (vertexCount is PyObject vertexData && vertexData.TryGetValue("m_VertexCount", out var count)) result["vertexCount"] = count;
            }
            else if (target.TypeId == (int)AssetClassID.MonoScript)
            {
                var script = ScriptClass(target);
                UnityTree.Obj(result["$ref"])["name"] = script.ClassName;
                result["script"] = script.FullName;
            }
            else
            {
                Require(Enum.IsDefined(typeof(AssetClassID), target.TypeId) && target.TypeId > 0,
                    $"Unsupported Unity object type {target.TypeId} at {target.File.name}:{target.Info.PathId}");
            }
            return result;
        }

        ShaderDump.Dump ReadShaderDump(AssetRef shader)
        {
            if (shaderDumpsByObject.TryGetValue(shader.Key, out var known)) return known;
            var dump = ShaderDump.Read(Field(shader), shader.File.name);
            if (shaderDumps.TryGetValue(dump.Name, out var existing))
                dump = MergeShaderDump(existing, dump);
            shaderDumps[dump.Name] = dump;
            shaderDumpsByObject.Add(shader.Key, dump);
            return dump;
        }

        PyObject TextureMetadata(AssetRef texture, string path, int width, int height)
        {
            var field = Field(texture);
            Require(!field["m_TextureSettings"].IsDummy && !field["m_MipCount"].IsDummy, $"{ReadName(texture)}: missing Texture2D settings");
            var descriptor = new PyObject
            {
                ["name"] = ReadName(texture),
                ["path"] = path,
                ["texture"] = path,
                ["width"] = (long)width,
                ["height"] = (long)height,
                ["settings"] = UnityTree.Obj(UnityTree.Read(field["m_TextureSettings"])),
                ["mipCount"] = UnityTree.Read(field["m_MipCount"]),
            };
            if (!field["m_TextureFormat"].IsDummy) descriptor["format"] = UnityTree.Read(field["m_TextureFormat"]);
            if (!field["m_ColorSpace"].IsDummy) descriptor["colorSpace"] = UnityTree.Read(field["m_ColorSpace"]);
            return descriptor;
        }

        PyObject Sprite(AssetRef target)
        {
            var spriteField = Field(target);
            var (owner, renderData) = EffectiveSpriteRenderData(target, spriteField);
            var result = ProjectSpriteMetadata(new PyObject
            {
                ["m_Rect"] = ReadSpriteField(spriteField, "m_Rect", target),
                ["m_Border"] = ReadSpriteField(spriteField, "m_Border", target),
                ["m_Pivot"] = ReadSpriteField(spriteField, "m_Pivot", target),
                ["m_PixelsToUnits"] = ReadSpriteField(spriteField, "m_PixelsToUnits", target),
            }, new PyObject
            {
                ["textureRect"] = ReadSpriteField(renderData, "textureRect", target),
                ["textureRectOffset"] = ReadSpriteField(renderData, "textureRectOffset", target),
                ["settingsRaw"] = ReadSpriteField(renderData, "settingsRaw", target),
            });
            if (!renderData["downscaleMultiplier"].IsDummy) result["downscaleMultiplier"] = UnityTree.Read(renderData["downscaleMultiplier"]);
            var exported = ExportSprite(target, spriteField, owner, renderData);
            result["name"] = ReadName(target);
            result["sprite"] = exported.Path;
            result["width"] = (long)exported.Width;
            result["height"] = (long)exported.Height;
            result["texture"] = TextureMetadata(exported.Texture, exported.TexturePath, exported.TextureWidth, exported.TextureHeight);
            return result;
        }

        (AssetsFileInstance Owner, AssetTypeValueField Data) EffectiveSpriteRenderData(AssetRef sprite, AssetTypeValueField spriteField)
        {
            var renderData = spriteField["m_RD"];
            var atlasPointer = spriteField["m_SpriteAtlas"];
            if (atlasPointer.IsDummy || atlasPointer["m_PathID"].AsLong == 0) return (sprite.File, renderData);

            var atlas = Resolve(sprite.File, atlasPointer);
            Require(atlas is not null && atlas.TypeId == (int)AssetClassID.SpriteAtlas,
                $"{ReadName(sprite)}: sprite atlas reference is missing or has the wrong type");
            var key = spriteField["m_RenderDataKey"];
            Require(!key.IsDummy, $"{ReadName(sprite)}: packed sprite has no render data key");
            var renderDataMap = Field(atlas!)["m_RenderDataMap"];
            Require(!renderDataMap.IsDummy && !renderDataMap["Array"].IsDummy,
                $"{ReadName(sprite)}: sprite atlas has no render data map");
            var entries = renderDataMap["Array"].Children;
            var matches = entries.Where(entry => FieldEquivalent(entry["first"], key)).ToArray();
            Require(matches.Length == 1, $"{ReadName(sprite)}: sprite atlas render data has {matches.Length} matches");
            var effectiveRenderData = matches[0]["second"];
            Require(!effectiveRenderData.IsDummy, $"{ReadName(sprite)}: sprite atlas render data is missing");
            return (atlas!.File, effectiveRenderData);
        }

        object ReadSpriteField(AssetTypeValueField parent, string name, AssetRef sprite)
        {
            var value = parent[name];
            Require(!value.IsDummy, $"{ReadName(sprite)}: missing Sprite field {name}");
            return UnityTree.Read(value) ?? throw new InvalidDataException($"{ReadName(sprite)}: missing Sprite field {name}");
        }

        (string Path, int Width, int Height) ExportTexture(AssetRef asset)
        {
            var decoded = Worker.Texture(ToExternal(asset), job.Config);
            return (PutPng(decoded.Pixels, decoded.Width, decoded.Height, ReadName(asset)), decoded.Width, decoded.Height);
        }

        (string Path, int Width, int Height, AssetRef Texture, string TexturePath, int TextureWidth, int TextureHeight)
            ExportSprite(AssetRef sprite, AssetTypeValueField spriteField, AssetsFileInstance owner, AssetTypeValueField renderData)
        {
            var texturePointer = renderData["texture"];
            Require(!texturePointer.IsDummy, $"{ReadName(sprite)}: sprite render data has no texture field");
            var texture = Resolve(owner, texturePointer);
            Require(texture is not null && texture.TypeId == (int)AssetClassID.Texture2D, "Sprite texture reference is missing or has the wrong type");
            var decoded = Worker.Texture(ToExternal(texture!), job.Config);
            var alphaPointer = renderData["alphaTexture"];
            if (!alphaPointer.IsDummy && alphaPointer["m_PathID"].AsLong != 0)
            {
                var alpha = Resolve(owner, alphaPointer);
                Require(alpha is not null && alpha.TypeId == (int)AssetClassID.Texture2D, "Sprite alpha texture reference is missing or has the wrong type");
                var alphaImage = Worker.Texture(ToExternal(alpha!), job.Config);
                Require(alphaImage.Width == decoded.Width && alphaImage.Height == decoded.Height, "Sprite split alpha dimensions mismatch");
                for (var i = 0; i < decoded.Pixels.Length; i += 4) decoded.Pixels[i + 3] = alphaImage.Pixels[i];
            }

            var downscaleField = renderData["downscaleMultiplier"];
            var downscale = downscaleField.IsDummy ? 1f : downscaleField.AsFloat;
            decoded = SpriteGeometry.Resize(decoded.Pixels, decoded.Width, decoded.Height, downscale, Math.Min(job.Config.OutputBytes, 512L << 20));
            var texturePath = PutPng(decoded.Pixels, decoded.Width, decoded.Height, ReadName(texture!));
            var textureWidth = decoded.Width; var textureHeight = decoded.Height;
            var rect = renderData["textureRect"];
            var x = (int)Math.Floor(rect["x"].AsFloat); var y = (int)Math.Floor(rect["y"].AsFloat);
            var width = (int)Math.Ceiling(rect["x"].AsFloat + rect["width"].AsFloat) - x;
            var height = (int)Math.Ceiling(rect["y"].AsFloat + rect["height"].AsFloat) - y;
            Require(x >= 0 && y >= 0 && width > 0 && height > 0 && (long)x + width <= decoded.Width && (long)y + height <= decoded.Height,
                "Sprite rectangle outside texture");
            var pixels = new byte[checked(width * height * 4)];
            for (var row = 0; row < height; row++) Buffer.BlockCopy(decoded.Pixels, ((y + row) * decoded.Width + x) * 4, pixels, row * width * 4, width * 4);
            var settings = renderData["settingsRaw"].AsUInt;
            var rotation = (settings >> 2) & 15;
            if ((settings & 1) != 0 && rotation != 0)
            {
                Require(rotation <= 4, "Unsupported Sprite rotation");
                var rotated = new byte[pixels.Length];
                var newWidth = rotation == 4 ? height : width; var newHeight = rotation == 4 ? width : height;
                for (var row = 0; row < height; row++)
                    for (var column = 0; column < width; column++)
                    {
                        var (dx, dy) = rotation switch
                        {
                            1 => (width - 1 - column, row),
                            2 => (column, height - 1 - row),
                            3 => (width - 1 - column, height - 1 - row),
                            4 => (row, width - 1 - column),
                            _ => (column, row),
                        };
                        Buffer.BlockCopy(pixels, (row * width + column) * 4, rotated, (dy * newWidth + dx) * 4, 4);
                    }
                pixels = rotated; width = newWidth; height = newHeight;
            }
            if (((settings >> 1) & 1) == 0) SpriteGeometry.Mask(spriteField, renderData, pixels, width, height);
            return (PutPng(pixels, width, height, ReadName(sprite)), width, height, texture!, texturePath, textureWidth, textureHeight);
        }

        string PutPng(byte[] pixels, int width, int height, string label)
        {
            Require(width is > 0 and <= 16384 && height is > 0 and <= 16384 && pixels.LongLength == checked((long)width * height * 4), "ADV scene image dimension budget");
            var flipped = new byte[pixels.Length];
            for (var y = 0; y < height; y++) Buffer.BlockCopy(pixels, y * width * 4, flipped, (height - 1 - y) * width * 4, width * 4);
            var temp = Path.Combine(job.Output, $".adv-scene-{Guid.NewGuid():N}.png");
            try
            {
                BinaryTools.Png(temp, flipped, width, height);
                var data = File.ReadAllBytes(temp);
                var (name, _) = ContentAddress("png", data);
                Put(name, data, "image/png", label, new PyObject { ["width"] = (long)width, ["height"] = (long)height });
                return name;
            }
            finally { if (File.Exists(temp)) File.Delete(temp); }
        }

        void Put(string relativePath, byte[] data, string mediaType, string label, object? metadata)
        {
            RequireSafeRelativePath(relativePath);
            Require(!label.Any(char.IsControl), "Invalid ADV scene artifact label");
            if (artifacts.TryGetValue(relativePath, out var existing))
            {
                Require(existing.Bytes == data.LongLength && existing.Sha256 == Convert.ToHexStringLower(SHA256.HashData(data)),
                    $"Content-addressed artifact collision at {relativePath}");
                return;
            }
            budget.AddBytes(data.LongLength);
            var fullPath = Path.GetFullPath(Path.Combine(job.Output, relativePath.Replace('/', Path.DirectorySeparatorChar)));
            var rootPath = Path.GetFullPath(job.Output) + Path.DirectorySeparatorChar;
            Require(fullPath.StartsWith(rootPath, StringComparison.OrdinalIgnoreCase), "ADV scene output path escaped output directory");
            Directory.CreateDirectory(Path.GetDirectoryName(fullPath)!);
            File.WriteAllBytes(fullPath, data);
            artifacts.Add(relativePath, new Artifact(relativePath, label, mediaType, data.LongLength,
                Convert.ToHexStringLower(SHA256.HashData(data)), metadata));
        }

        AssetRef? Resolve(AssetsFileInstance relative, AssetTypeValueField pointer) =>
            Resolve(relative, pointer["m_FileID"].AsInt, pointer["m_PathID"].AsLong);

        AssetRef? Resolve(AssetsFileInstance relative, PyObject pointer) =>
            Resolve(relative, checked((int)UnityTree.Long(pointer["m_FileID"])), UnityTree.Long(pointer["m_PathID"]));

        static string ExternalName(AssetsFileInstance relative, int fileId)
        {
            var externals = relative.file.Metadata.Externals;
            Require(fileId > 0 && fileId <= externals.Count, "PPtr file id outside serialized-file externals");
            return externals[fileId - 1].PathName.Replace('\\', '/').Split('/')[^1];
        }

        AssetRef? Resolve(AssetsFileInstance relative, int fileId, long pathId)
        {
            budget.AddReference();
            if (pathId == 0) return null;
            var source = relative;
            if (fileId != 0)
            {
                var externalName = ExternalName(relative, fileId);
                var matches = files.Where(candidate => StringComparer.Ordinal.Equals(candidate.name, externalName)).ToArray();
                source = RequireUnique(matches, $"Bundle dependency {externalName}");
            }
            var info = source.file.GetAssetInfo(pathId);
            Require(info is not null, $"Missing PPtr target {source.name}:{pathId}");
            var result = Object(source, info!);
            _ = result.Type;
            return result;
        }

        AssetRef Object(AssetsFileInstance file, AssetFileInfo info)
        {
            var result = new AssetRef(file, info);
            if (countedObjects.Add(result.Key)) budget.AddObject();
            _ = result.Type;
            return result;
        }

        AssetTypeValueField Field(AssetRef asset)
        {
            if (fields.TryGetValue(asset.Key, out var field)) return field;
            manager.LoadClassDatabaseFromPackage(asset.File.file.Metadata.UnityVersion);
            return fields[asset.Key] = manager.GetBaseField(asset.File, asset.Info);
        }

        PyObject Tree(AssetRef asset)
        {
            if (trees.TryGetValue(asset.Key, out var tree)) return tree;
            tree = UnityTree.Obj(UnityTree.Read(Field(asset)));
            if (asset.TypeId == (int)AssetClassID.MonoBehaviour) AugmentStrippedMonoBehaviour(asset, tree);
            return trees[asset.Key] = tree;
        }

        // Boot-data serialized files strip script TypeTrees. These few engine/game classes are read from their fixed
        // serialized payload so the real boot CameraManager/UIManager prefabs can be exported without game typetrees.
        void AugmentStrippedMonoBehaviour(AssetRef asset, PyObject tree)
        {
            var script = MonoBehaviourScript(asset);
            var fullName = script.FullName;
            if (fullName == "UnityEngine.Rendering.Universal.UniversalAdditionalCameraData" && !tree.ContainsKey("m_RendererIndex"))
            {
                var bytes = RawPayload(asset);
                var big = asset.File.file.Header.Endianness;
                var offset = CustomPayloadOffset(bytes, big);
                int Int() { Require(offset + 4 <= bytes.Length, "Truncated UniversalAdditionalCameraData"); var v = ReadInt32(bytes, offset, big); offset += 4; return v; }
                float Single() { Require(offset + 4 <= bytes.Length, "Truncated UniversalAdditionalCameraData"); var v = ReadSingle(bytes, offset, big); offset += 4; return v; }
                bool Bool() { Require(offset + 4 <= bytes.Length, "Truncated UniversalAdditionalCameraData"); var v = bytes[offset] != 0; offset += 4; return v; }
                PyObject Ptr() { Require(offset + 12 <= bytes.Length, "Truncated UniversalAdditionalCameraData"); var fid = ReadInt32(bytes, offset, big); var pid = ReadInt64(bytes, offset + 4, big); offset += 12; return PtrValue(fid, pid); }
                PyObject Vector4() => new() { ["x"] = Single(), ["y"] = Single(), ["z"] = Single(), ["w"] = Single() };
                tree["m_RenderShadows"] = Bool();
                tree["m_RequiresDepthTextureOption"] = (long)Int();
                tree["m_RequiresOpaqueTextureOption"] = (long)Int();
                tree["m_CameraType"] = (long)Int();
                var cameraCount = Int();
                Require(cameraCount is >= 0 and <= 1000, "Invalid UniversalAdditionalCameraData camera stack");
                tree["m_Cameras"] = Enumerable.Range(0, cameraCount).Select(_ => (object?)Ptr()).ToList();
                tree["m_RendererIndex"] = (long)Int();
                tree["m_VolumeLayerMask"] = new PyObject { ["m_Bits"] = (long)(uint)Int() };
                tree["m_VolumeTrigger"] = Ptr();
                tree["m_VolumeFrameworkUpdateModeOption"] = (long)Int();
                tree["m_RenderPostProcessing"] = Bool();
                tree["m_Antialiasing"] = (long)Int();
                tree["m_AntialiasingQuality"] = (long)Int();
                tree["m_StopNaN"] = Bool();
                tree["m_Dithering"] = Bool();
                tree["m_ClearDepth"] = Bool();
                tree["m_AllowXRRendering"] = Bool();
                tree["m_AllowHDROutput"] = Bool();
                tree["m_UseScreenCoordOverride"] = Bool();
                tree["m_ScreenSizeOverride"] = Vector4();
                tree["m_ScreenCoordScaleBias"] = Vector4();
                tree["m_RequiresDepthTexture"] = Bool();
                tree["m_RequiresColorTexture"] = Bool();
                tree["m_TaaSettings"] = new PyObject
                {
                    ["m_Quality"] = (long)Int(),
                    ["m_FrameInfluence"] = Single(),
                    ["m_JitterScale"] = Single(),
                    ["m_MipBias"] = Single(),
                    ["m_VarianceClampScale"] = Single(),
                    ["m_ContrastAdaptiveSharpening"] = Single(),
                };
                tree["m_Version"] = (long)Int();
                Require(offset == bytes.Length, "UniversalAdditionalCameraData payload size mismatch");
                return;
            }
            if (fullName is "Fwk.Cam.CameraManager" or "Fwk.UI.UIManager")
            {
                var marker = fullName == "Fwk.Cam.CameraManager" ? "_mainCamera" : "_cameraController";
                if (tree.ContainsKey(marker)) return;
                var bytes = RawPayload(asset);
                var big = asset.File.file.Header.Endianness;
                var offset = CustomPayloadOffset(bytes, big);
                Require(offset + 4 <= bytes.Length, $"{fullName}: truncated singleton header");
                tree["_dontDestroyOnload"] = bytes[offset] != 0;
                offset += 4;
                var names = fullName == "Fwk.Cam.CameraManager"
                    ? new[] { "_mainCamera", "_subCamera", "_mainCameraData", "_subCameraData" }
                    : new[] { "_container", "_cameraController", "_inputController", "_uiSoundEffectCatalog" };
                foreach (var name in names)
                {
                    Require(offset + 12 <= bytes.Length, $"{fullName}: truncated payload");
                    tree[name] = PtrValue(ReadInt32(bytes, offset, big), ReadInt64(bytes, offset + 4, big));
                    offset += 12;
                }
                Require(offset == bytes.Length, $"{fullName}: payload size mismatch");
                return;
            }
            if (fullName == "Fwk.UI.UICameraController" && !tree.ContainsKey("_uiCamera"))
            {
                var bytes = RawPayload(asset);
                var big = asset.File.file.Header.Endianness;
                var offset = CustomPayloadOffset(bytes, big);
                Require(bytes.Length - offset == 24, "UICameraController payload size mismatch");
                tree["_uiCamera"] = PtrValue(ReadInt32(bytes, offset, big), ReadInt64(bytes, offset + 4, big));
                tree["_uiCameraData"] = PtrValue(ReadInt32(bytes, offset + 12, big), ReadInt64(bytes, offset + 16, big));
            }
        }

        static PyObject PtrValue(int fileId, long pathId) => new()
        {
            ["m_FileID"] = (long)fileId,
            ["m_PathID"] = pathId,
        };

        byte[] RawPayload(AssetRef asset)
        {
            var reader = asset.File.file.Reader;
            var start = asset.Info.GetAbsoluteByteOffset(asset.File.file);
            var size = checked((int)asset.Info.ByteSize);
            reader.Position = start;
            var bytes = reader.ReadBytes(size);
            Require(bytes.Length == size, $"Truncated MonoBehaviour {asset.File.name}:{asset.Info.PathId}");
            return bytes;
        }

        static int CustomPayloadOffset(byte[] bytes, bool big)
        {
            Require(bytes.Length >= 32, "MonoBehaviour payload too small");
            var nameLength = ReadInt32(bytes, 28, big);
            Require(nameLength >= 0 && nameLength <= bytes.Length - 32, "Invalid MonoBehaviour name length");
            return 32 + ((nameLength + 3) & ~3);
        }

        static int ReadInt32(byte[] bytes, int offset, bool big) => big
            ? System.Buffers.Binary.BinaryPrimitives.ReadInt32BigEndian(bytes.AsSpan(offset, 4))
            : System.Buffers.Binary.BinaryPrimitives.ReadInt32LittleEndian(bytes.AsSpan(offset, 4));

        static long ReadInt64(byte[] bytes, int offset, bool big) => big
            ? System.Buffers.Binary.BinaryPrimitives.ReadInt64BigEndian(bytes.AsSpan(offset, 8))
            : System.Buffers.Binary.BinaryPrimitives.ReadInt64LittleEndian(bytes.AsSpan(offset, 8));

        static float ReadSingle(byte[] bytes, int offset, bool big) => big
            ? System.Buffers.Binary.BinaryPrimitives.ReadSingleBigEndian(bytes.AsSpan(offset, 4))
            : System.Buffers.Binary.BinaryPrimitives.ReadSingleLittleEndian(bytes.AsSpan(offset, 4));

        ApkData.EmbeddedShader? ApkEmbeddedShader(AssetsFileInstance relative, int fileId, long pathId)
        {
            if (fileId == 0 || pathId == 0 || apk is null || apk.EmbeddedShaders.Count == 0) return null;
            var externalName = ExternalName(relative, fileId);
            if (!apk.EmbeddedShaders.TryGetValue((externalName, pathId), out var shader)) return null;
            budget.AddReference();
            return shader;
        }

        ScriptInfo? ApkScript(AssetsFileInstance relative, int fileId, long pathId)
        {
            if (fileId == 0 || pathId == 0 || apk is null ||
                !StringComparer.OrdinalIgnoreCase.Equals(ExternalName(relative, fileId), apk.ScriptFile)) return null;
            budget.AddReference();
            Require(apk.Scripts.TryGetValue(pathId, out var script), $"Missing MonoScript in pinned APK: {apk.ScriptFile}:{pathId}");
            return CheckedScript(script.Namespace, script.Class);
        }

        static ScriptInfo CheckedScript(string ns, string? name)
        {
            Require(!string.IsNullOrWhiteSpace(name) && !name.Contains('.') && !name.Any(char.IsControl) && !ns.Any(char.IsControl),
                "Invalid MonoScript class name");
            return new(ns, name!);
        }

        ScriptInfo MonoBehaviourScript(AssetRef behaviour)
        {
            if (scripts.TryGetValue(behaviour.Key, out var known)) return known;
            var pointer = Field(behaviour)["m_Script"];
            Require(!pointer.IsDummy && pointer["m_PathID"].AsLong != 0, $"Missing MonoScript on {behaviour.File.name}:{behaviour.Info.PathId}");
            if (ApkScript(behaviour.File, pointer["m_FileID"].AsInt, pointer["m_PathID"].AsLong) is { } external)
                return scripts[behaviour.Key] = external;
            var target = Resolve(behaviour.File, pointer);
            Require(target?.TypeId == (int)AssetClassID.MonoScript, $"Invalid MonoScript on {behaviour.File.name}:{behaviour.Info.PathId}");
            return scripts[behaviour.Key] = ScriptClass(target!);
        }

        ScriptInfo ScriptClass(AssetRef target)
        {
            var tree = Tree(target);
            return CheckedScript(tree.Get("m_Namespace") as string ?? "", tree.Get("m_ClassName") as string);
        }

        AssetExternal ToExternal(AssetRef asset) => new()
        {
            file = asset.File,
            info = asset.Info,
            baseField = Field(asset),
        };

        string ReadName(AssetRef asset)
        {
            var field = Field(asset)["m_Name"];
            return field.IsDummy ? $"{asset.Type}_{asset.Info.PathId}" : field.AsString;
        }

        static bool SameObject(AssetRef? left, AssetRef right) => left is not null && left.Key.Equals(right.Key);

        static object? GetField(object? value, string name) => value is PyObject objectValue && objectValue.TryGetValue(name, out var found) ? found : null;

        static bool FieldEquivalent(AssetTypeValueField left, AssetTypeValueField right)
        {
            var leftTree = UnityTree.Read(left); var rightTree = UnityTree.Read(right);
            return PyJson.Minified(CanonicalValue(leftTree)).AsSpan().SequenceEqual(PyJson.Minified(CanonicalValue(rightTree)));
        }

        static PyObject CanonicalObject(PyObject source)
        {
            var result = new PyObject();
            foreach (var pair in source.OrderBy(pair => pair.Key, StringComparer.Ordinal)) result[pair.Key] = CanonicalValue(pair.Value);
            return result;
        }

        static object? CanonicalValue(object? value) => value switch
        {
            PyObject o => CanonicalObject(o),
            byte[] bytes => bytes.Select(item => (object?)(long)item).ToList(),
            IList list => list.Cast<object?>().Select(CanonicalValue).ToList(),
            _ => value,
        };
    }

    // Only the profile's components array owns VolumeComponent instances. A PPtr in a parameter
    // (for example Bloom.dirtTexture.m_Value) still resolves relative to the component itself.
    internal static PyObject ProjectScriptable(string className, PyObject tree, Func<object?, object?> resolve,
        Func<PyObject, PyObject> resolveComponent, bool volumeComponent = false)
    {
        Require(!string.IsNullOrWhiteSpace(className), "Missing scriptable class");
        var name = UnityTree.Str(tree.Get("m_Name"));
        var result = new PyObject { ["asset"] = className, ["name"] = name };
        if (volumeComponent)
            Require(className != "VolumeProfile" && tree.Get("active") is bool or 0L or 1L,
                $"Invalid VolumeProfile component {className}");
        foreach (var (key, value) in tree)
        {
            if (key is "m_GameObject" or "m_Script" or "m_Name") continue;
            Require(key is not ("asset" or "name" or "$ref" or "script"), $"{className}: conflicting field {key}");
            if (className == "VolumeProfile" && key == "components") continue;
            result[key] = resolve(value);
        }
        if (className == "VolumeProfile")
        {
            var pointers = UnityTree.List(tree.Get("components"));
            Require(pointers.Count <= MaxObjects, "VolumeProfile component budget");
            var components = new List<object?>(pointers.Count);
            var classes = new HashSet<string>(StringComparer.Ordinal);
            foreach (var value in pointers)
            {
                var pointer = UnityTree.Obj(value);
                Require(UnityTree.IsPPtr(pointer) && UnityTree.Long(pointer["m_PathID"]) != 0, "Invalid VolumeProfile component PPtr");
                var component = resolveComponent(pointer);
                var type = UnityTree.Str(component.Get("asset"));
                Require(classes.Add(type), $"Ambiguous VolumeProfile component {type}");
                components.Add(component);
            }
            result["components"] = components;
        }
        return result;
    }

    internal sealed record ShaderOutputFile(byte[] Bytes, string MediaType);
    internal sealed record ShaderOutput(List<object?> Index, SortedDictionary<string, ShaderOutputFile> Files);

    /// <summary>Builds the deterministic shader index and its complete parsed/variant artifact closure.</summary>
    internal static ShaderOutput BuildShaderOutput(IEnumerable<ShaderDump.Dump> dumps)
    {
        ArgumentNullException.ThrowIfNull(dumps);
        var byName = new SortedDictionary<string, ShaderDump.Dump>(StringComparer.Ordinal);
        foreach (var dump in dumps)
        {
            ArgumentNullException.ThrowIfNull(dump);
            Require(!string.IsNullOrWhiteSpace(dump.Name) && !dump.Name.Any(char.IsControl), "Invalid shader name");
            Require(!string.IsNullOrWhiteSpace(dump.Source) && !dump.Source.Any(char.IsControl), $"{dump.Name}: invalid shader source");
            if (byName.TryGetValue(dump.Name, out var existing)) byName[dump.Name] = MergeShaderDump(existing, dump);
            else byName.Add(dump.Name, dump);
        }

        var index = new List<object?>();
        var files = new SortedDictionary<string, ShaderOutputFile>(StringComparer.Ordinal);
        void AddFile(string path, byte[] bytes, string mediaType)
        {
            RequireSafeRelativePath(path);
            Require(files.TryAdd(path, new ShaderOutputFile(bytes, mediaType)), $"Duplicate shader artifact path {path}");
        }

        foreach (var dump in byName.Values)
        {
            Require(StringComparer.Ordinal.Equals(dump.Parsed.Get("name") as string, dump.Name),
                $"{dump.Name}: parsed shader summary name mismatch");
            var parsedPath = RequireSafeRelativePath($"shaders/{dump.ParsedFile}");
            AddFile(parsedPath, PyJson.Minified(dump.Parsed), "application/json");

            var variants = dump.Variants.OrderBy(variant => variant.File, StringComparer.Ordinal).ToArray();
            var variantRecords = new List<object?>(variants.Length);
            foreach (var variant in variants)
            {
                Require(!string.IsNullOrWhiteSpace(variant.File), $"{dump.Name}: empty shader variant path");
                var variantPath = RequireSafeRelativePath($"shaders/{variant.File}");
                AddFile(variantPath, ShaderDump.Text(variant.Code), "text/plain; charset=utf-8");
                variantRecords.Add(variant.Record());
            }
            index.Add(new PyObject
            {
                ["name"] = dump.Name,
                ["source"] = dump.Source,
                ["parsed"] = dump.ParsedFile,
                ["variants"] = variantRecords,
            });
        }
        AddFile("shaders/shaders.json", PyJson.Minified(index), "application/json");
        return new(index, files);
    }

    /// <summary>Merges repeated references only when their parsed summaries and all variant data agree.</summary>
    internal static ShaderDump.Dump MergeShaderDump(ShaderDump.Dump existing, ShaderDump.Dump candidate)
    {
        Require(StringComparer.Ordinal.Equals(existing.Name, candidate.Name), "Cannot merge different shader names");
        Require(PyJson.Minified(CanonicalShaderValue(existing.Parsed)).AsSpan()
                .SequenceEqual(PyJson.Minified(CanonicalShaderValue(candidate.Parsed))),
            $"Shader {existing.Name}: duplicate parsed summaries disagree");
        var left = existing.Variants.OrderBy(variant => variant.File, StringComparer.Ordinal).ToArray();
        var right = candidate.Variants.OrderBy(variant => variant.File, StringComparer.Ordinal).ToArray();
        Require(left.Length == right.Length, $"Shader {existing.Name}: duplicate variant sets disagree");
        for (var i = 0; i < left.Length; i++)
        {
            Require(PyJson.Minified(CanonicalShaderValue(left[i].Record())).AsSpan()
                    .SequenceEqual(PyJson.Minified(CanonicalShaderValue(right[i].Record()))) &&
                left[i].Code.AsSpan().SequenceEqual(right[i].Code),
                $"Shader {existing.Name}: duplicate variant data disagree at {left[i].File}");
        }
        var source = StringComparer.Ordinal.Compare(existing.Source, candidate.Source) <= 0 ? existing.Source : candidate.Source;
        return new ShaderDump.Dump(existing.Name, source, existing.Parsed, existing.Variants);
    }

    static object? CanonicalShaderValue(object? value) => value switch
    {
        PyObject obj => CanonicalShaderObject(obj),
        byte[] bytes => bytes.Select(item => (object?)(long)item).ToList(),
        IList list => list.Cast<object?>().Select(CanonicalShaderValue).ToList(),
        _ => value,
    };

    static PyObject CanonicalShaderObject(PyObject source)
    {
        var output = new PyObject();
        foreach (var (key, value) in source.OrderBy(pair => pair.Key, StringComparer.Ordinal))
            output[key] = CanonicalShaderValue(value);
        return output;
    }

    internal static bool IsTmpFontAssetScript(string? namespaceName, string? className) =>
        StringComparer.Ordinal.Equals(namespaceName, "TMPro") && StringComparer.Ordinal.Equals(className, "TMP_FontAsset");

    /// <summary>Projects a resolved TMP_FontAsset typetree into the browser font schema without fabricating font data.</summary>
    internal static PyObject ProjectBrowserFontRecord(PyObject fields, string label)
    {
        ArgumentNullException.ThrowIfNull(fields);
        ArgumentException.ThrowIfNullOrWhiteSpace(label);

        static object Required(PyObject source, string key, string label)
        {
            Require(source.TryGetValue(key, out var value) && value is not null, $"{label}: missing real field {key}");
            return value!;
        }

        static object? CloneNormalized(object? value, string label) =>
            NormalizeTypedTree(value, _ => throw new InvalidDataException($"{label}: unresolved Unity PPtr in normalized font metadata"));

        static object? Optional(PyObject source, params string[] keys)
        {
            foreach (var key in keys)
                if (source.TryGetValue(key, out var value) && value is not null) return value;
            return null;
        }

        static double FiniteNumber(object? value, string label)
        {
            var number = value switch
            {
                double d => d,
                float f => f,
                long l => l,
                ulong u => u,
                int i => i,
                uint u => u,
                short s => s,
                ushort s => s,
                byte b => b,
                sbyte b => b,
                _ => throw new InvalidDataException($"{label}: expected a real numeric field"),
            };
            Require(double.IsFinite(number), $"{label}: non-finite numeric field");
            return number;
        }

        static long Integer(object? value, string label)
        {
            try { return UnityTree.Long(value); }
            catch (InvalidDataException) { throw new InvalidDataException($"{label}: expected a real integer field"); }
        }

        static string CssWeight(string styleName, string label)
        {
            var compact = new string(styleName.Where(char.IsLetterOrDigit).Select(char.ToLowerInvariant).ToArray());
            var weight = compact switch
            {
                "r" or "rg" or "reg" => 400,
                "b" or "bd" => 700,
                "m" or "md" => 500,
                "l" or "lt" => 300,
                "h" or "hv" => 900,
                "eb" => 800,
                "sb" => 600,
                "el" or "ul" => 200,
                "t" or "th" => 100,
                var value when value.Contains("ultrablack", StringComparison.Ordinal) || value.Contains("extrablack", StringComparison.Ordinal) ||
                    value.Contains("heavy", StringComparison.Ordinal) || value.Contains("black", StringComparison.Ordinal) => 900,
                var value when value.Contains("ultrabold", StringComparison.Ordinal) || value.Contains("extrabold", StringComparison.Ordinal) => 800,
                var value when value.Contains("semibold", StringComparison.Ordinal) || value.Contains("demibold", StringComparison.Ordinal) => 600,
                var value when value.Contains("bold", StringComparison.Ordinal) => 700,
                var value when value.Contains("medium", StringComparison.Ordinal) => 500,
                var value when value.Contains("ultralight", StringComparison.Ordinal) || value.Contains("extralight", StringComparison.Ordinal) => 200,
                var value when value.Contains("light", StringComparison.Ordinal) => 300,
                var value when value.Contains("thin", StringComparison.Ordinal) => 100,
                var value when value.Contains("regular", StringComparison.Ordinal) || value.Contains("normal", StringComparison.Ordinal) ||
                    value.Contains("roman", StringComparison.Ordinal) || value.Contains("book", StringComparison.Ordinal) => 400,
                _ => 0,
            };
            Require(weight is >= 100 and <= 900, $"{label}: TMP face style name {styleName} has no traceable CSS weight");
            return weight.ToString(System.Globalization.CultureInfo.InvariantCulture);
        }

        var rawFaceInfo = UnityTree.Obj(Required(fields, "m_FaceInfo", label));
        var family = UnityTree.Str(Required(rawFaceInfo, "m_FamilyName", $"{label}.m_FaceInfo"));
        var styleName = UnityTree.Str(Required(rawFaceInfo, "m_StyleName", $"{label}.m_FaceInfo"));
        Require(!string.IsNullOrWhiteSpace(family) && !family.Any(char.IsControl), $"{label}: invalid real TMP family name");
        Require(!string.IsNullOrWhiteSpace(styleName) && !styleName.Any(char.IsControl), $"{label}: invalid real TMP style name");
        var pointSize = FiniteNumber(Required(rawFaceInfo, "m_PointSize", $"{label}.m_FaceInfo"), $"{label}.m_FaceInfo.m_PointSize");
        var faceScale = FiniteNumber(Required(rawFaceInfo, "m_Scale", $"{label}.m_FaceInfo"), $"{label}.m_FaceInfo.m_Scale");
        Require(pointSize > 0 && faceScale > 0 && Integer(Required(rawFaceInfo, "m_UnitsPerEM", $"{label}.m_FaceInfo"), $"{label}.m_FaceInfo.m_UnitsPerEM") > 0,
            $"{label}: invalid real TMP face metrics");
        foreach (var key in new[] { "m_LineHeight", "m_AscentLine", "m_CapLine", "m_MeanLine", "m_Baseline", "m_DescentLine", "m_SuperscriptOffset", "m_SuperscriptSize", "m_SubscriptOffset", "m_SubscriptSize", "m_UnderlineOffset", "m_UnderlineThickness", "m_StrikethroughOffset", "m_StrikethroughThickness", "m_TabWidth" })
            _ = FiniteNumber(Required(rawFaceInfo, key, $"{label}.m_FaceInfo"), $"{label}.m_FaceInfo.{key}");

        var rawWidth = Required(fields, "m_AtlasWidth", label);
        var rawHeight = Required(fields, "m_AtlasHeight", label);
        var rawPadding = Required(fields, "m_AtlasPadding", label);
        var rawRenderMode = Required(fields, "m_AtlasRenderMode", label);
        var rawPopulationMode = Required(fields, "m_AtlasPopulationMode", label);
        var atlasWidth = Integer(rawWidth, $"{label}.m_AtlasWidth");
        var atlasHeight = Integer(rawHeight, $"{label}.m_AtlasHeight");
        var atlasPadding = Integer(rawPadding, $"{label}.m_AtlasPadding");
        Require(atlasWidth > 0 && atlasHeight > 0 && atlasPadding >= 0, $"{label}: invalid real TMP atlas parameters");
        _ = Integer(rawRenderMode, $"{label}.m_AtlasRenderMode");
        _ = Integer(rawPopulationMode, $"{label}.m_AtlasPopulationMode");

        var materialRef = UnityTree.Obj(Required(fields, "m_Material", label));
        var pointer = UnityTree.Obj(Required(materialRef, "$ref", $"{label}.m_Material"));
        var materialType = UnityTree.Str(Required(pointer, "type", $"{label}.m_Material.$ref")).Split('.').Last();
        Require(materialType == "Material", $"{label}: m_Material is not a real Material PPtr");
        var pointerFile = UnityTree.Str(Required(pointer, "file", $"{label}.m_Material.$ref"));
        var pointerPathId = Integer(Required(pointer, "pathId", $"{label}.m_Material.$ref"), $"{label}.m_Material.$ref.pathId");
        var pointerName = UnityTree.Str(Required(pointer, "name", $"{label}.m_Material.$ref"));
        var materialName = UnityTree.Str(Required(materialRef, "material", $"{label}.m_Material"));
        Require(pointerFile.Length > 0 && pointerPathId != 0 && !string.IsNullOrWhiteSpace(pointerName) && materialName == pointerName,
            $"{label}: m_Material has no consistent real serialized name/PPtr");
        _ = UnityTree.Obj(Required(materialRef, "fields", $"{label}.m_Material"));

        var rawFallbacks = Optional(fields, "_fallbackFontAssetTable", "m_FallbackFontAssetTable") as IList
            ?? throw new InvalidDataException($"{label}: missing real TMP fallback font table");
        foreach (var value in rawFallbacks.Cast<object?>())
        {
            if (value is null) continue;
            var fallback = value as PyObject ?? throw new InvalidDataException($"{label}: malformed TMP fallback font PPtr");
            var fallbackPointer = fallback.Get("$ref") as PyObject ?? throw new InvalidDataException($"{label}: TMP fallback has no real PPtr");
            Require((fallbackPointer.Get("type") as string)?.Split('.').Last() == "TMP_FontAsset" &&
                !string.IsNullOrWhiteSpace(fallbackPointer.Get("name") as string),
                $"{label}: TMP fallback has no real TMP_FontAsset name");
        }
        // The browser font provider can rasterize each Unicode scalar on demand, so Unity fallback atlases and glyph
        // pair tables must not be copied into a different dynamically assigned browser glyph-ID space.
        var fallbacks = new List<object?>();


        // This record selects the player's browser-rasterized font provider, not the game's pre-baked atlas.
        // BrowserGlyphFont creates its own glyph/character tables at runtime, so carrying the TMP atlas/GlyphTable
        // through unchanged would violate the public story-fonts schema and bind the wrong atlas indices.
        var atlases = new List<object?>();
        var glyphPairRecords = 0L;
        var characters = new PyObject();
        var glyphs = new PyObject();
        var runtimeCharacters = new List<object?>();
        object? runtimeGlyphs = null;
        var creation = Optional(fields, "m_CreationSettings") as PyObject;
        var subset = Optional(fields, "subset", "m_Subset") as string ?? creation?.Get("characterSequence") as string ?? "browser-runtime";

        var browserWeight = fields.TryGetValue("m_Weight", out var rawWeight) && rawWeight is not null
            ? Integer(rawWeight, $"{label}.m_Weight").ToString(System.Globalization.CultureInfo.InvariantCulture)
            : CssWeight(styleName, label);
        Require(int.TryParse(browserWeight, System.Globalization.NumberStyles.None, System.Globalization.CultureInfo.InvariantCulture, out var parsedWeight) && parsedWeight is >= 1 and <= 1000,
            $"{label}: invalid real TMP browser weight");
        var compactStyle = new string(styleName.Where(char.IsLetterOrDigit).Select(char.ToLowerInvariant).ToArray());
        var browserStyle = compactStyle.Contains("italic", StringComparison.Ordinal) ? "italic"
            : compactStyle.Contains("oblique", StringComparison.Ordinal) ? "oblique" : "normal";

        return new PyObject
        {
            ["faceInfo"] = CloneNormalized(rawFaceInfo, $"{label}.m_FaceInfo"),
            ["atlasWidth"] = CloneNormalized(rawWidth, $"{label}.m_AtlasWidth"),
            ["atlasHeight"] = CloneNormalized(rawHeight, $"{label}.m_AtlasHeight"),
            ["atlasPadding"] = CloneNormalized(rawPadding, $"{label}.m_AtlasPadding"),
            ["atlasRenderMode"] = CloneNormalized(rawRenderMode, $"{label}.m_AtlasRenderMode"),
            ["atlasPopulationMode"] = CloneNormalized(rawPopulationMode, $"{label}.m_AtlasPopulationMode"),
            ["atlases"] = atlases,
            ["normalStyle"] = CloneNormalized(Required(fields, "normalStyle", label), $"{label}.normalStyle"),
            ["normalSpacingOffset"] = CloneNormalized(Required(fields, "normalSpacingOffset", label), $"{label}.normalSpacingOffset"),
            ["boldStyle"] = CloneNormalized(Required(fields, "boldStyle", label), $"{label}.boldStyle"),
            ["boldSpacing"] = CloneNormalized(Required(fields, "boldSpacing", label), $"{label}.boldSpacing"),
            ["italicStyle"] = CloneNormalized(Required(fields, "italicStyle", label), $"{label}.italicStyle"),
            ["tabSize"] = CloneNormalized(Required(fields, "tabSize", label), $"{label}.tabSize"),
            ["material"] = materialName,
            ["materialRef"] = CloneNormalized(materialRef, $"{label}.m_Material"),
            ["fallbacks"] = fallbacks,
            ["glyphPairAdjustmentRecords"] = glyphPairRecords,
            ["characters"] = characters,
            ["glyphs"] = glyphs,
            ["runtimeCharacters"] = runtimeCharacters,
            ["runtimeGlyphs"] = runtimeGlyphs,
            ["subset"] = subset,
            ["browser"] = new PyObject
            {
                ["family"] = family,
                ["weight"] = browserWeight,
                ["style"] = browserStyle,
            },
        };
    }

    /// <summary>Projects the serialized Sprite geometry and effective render-data fields without inventing defaults.</summary>
    internal static PyObject ProjectSpriteMetadata(PyObject spriteFields, PyObject renderDataFields)
    {
        ArgumentNullException.ThrowIfNull(spriteFields);
        ArgumentNullException.ThrowIfNull(renderDataFields);

        static object Required(PyObject source, string key, string label)
        {
            Require(source.TryGetValue(key, out var value) && value is not null, $"Missing Sprite metadata field {label}");
            return value!;
        }

        static double FiniteNumber(object? value, string label)
        {
            var number = value switch
            {
                double d => d,
                float f => f,
                long l => l,
                ulong u => u,
                int i => i,
                uint u => u,
                short s => s,
                ushort s => s,
                byte b => b,
                sbyte b => b,
                _ => throw new InvalidDataException($"Invalid Sprite metadata number {label}"),
            };
            Require(double.IsFinite(number), $"Non-finite Sprite metadata number {label}");
            return number;
        }

        static PyObject Vector(PyObject source, string label, params string[] components)
        {
            var result = new PyObject();
            foreach (var component in components)
                result[component] = FiniteNumber(Required(source, component, $"{label}.{component}"), $"{label}.{component}");
            return result;
        }

        var rect = Vector(UnityTree.Obj(Required(spriteFields, "m_Rect", "m_Rect")), "m_Rect", "x", "y", "width", "height");
        Require((double)rect["width"]! > 0 && (double)rect["height"]! > 0, "Invalid Sprite rect dimensions");
        var border = Vector(UnityTree.Obj(Required(spriteFields, "m_Border", "m_Border")), "m_Border", "x", "y", "z", "w");
        var pivot = Vector(UnityTree.Obj(Required(spriteFields, "m_Pivot", "m_Pivot")), "m_Pivot", "x", "y");
        var pixelsPerUnit = FiniteNumber(Required(spriteFields, "m_PixelsToUnits", "m_PixelsToUnits"), "m_PixelsToUnits");
        Require(pixelsPerUnit > 0, "Invalid Sprite pixels-per-unit");
        var textureRect = Vector(UnityTree.Obj(Required(renderDataFields, "textureRect", "textureRect")), "textureRect", "x", "y", "width", "height");
        Require((double)textureRect["width"]! > 0 && (double)textureRect["height"]! > 0, "Invalid Sprite textureRect dimensions");
        var textureRectOffset = Vector(UnityTree.Obj(Required(renderDataFields, "textureRectOffset", "textureRectOffset")), "textureRectOffset", "x", "y");
        var settingsRaw = UnityTree.Long(Required(renderDataFields, "settingsRaw", "settingsRaw"));
        Require(settingsRaw is >= 0 and <= uint.MaxValue, "Invalid Sprite settingsRaw");

        return new PyObject
        {
            ["rect"] = rect,
            ["border"] = border,
            ["pivot"] = pivot,
            ["pixelsPerUnit"] = pixelsPerUnit,
            ["pixelsToUnits"] = pixelsPerUnit,
            ["textureRect"] = textureRect,
            ["textureRectOffset"] = textureRectOffset,
            ["settingsRaw"] = settingsRaw,
        };
    }

    sealed class Counter(bool alreadyResolved = false)
    {
        public bool AlreadyResolved { get; } = alreadyResolved;
        public int Values;
        public int References;
    }

    /// <summary>Testable deep-copy primitive; object keys are ordinal-sorted and every PPtr is visited by resolver.</summary>
    internal static object? NormalizeTypedTree(object? value, Func<PyObject, object?> resolveReference, int maxDepth = MaxDepth, int maxValues = MaxObjects)
    {
        ArgumentNullException.ThrowIfNull(resolveReference);
        return Normalize(value, resolveReference, 0, new Counter(), maxDepth, maxValues);
    }

    static object? Normalize(object? value, Func<PyObject, object?> resolveReference, int depth, Counter counter,
        int maxDepth = MaxDepth, int maxValues = MaxTreeValues)
    {
        Require(depth <= maxDepth, "ADV scene typed-tree depth budget");
        Require(++counter.Values <= maxValues, "ADV scene typed-tree value budget");
        switch (value)
        {
            case null: return null;
            // Unused Unity fields can hold NaN; JSON has no NaN literal, so keep fields numeric at 0.
            case float f when float.IsNaN(f): return 0f;
            case double d when double.IsNaN(d): return 0d;
            case bool or long or ulong or double or string: return value;
            case int i: return (long)i;
            case uint u: return (long)u;
            case short s: return (long)s;
            case ushort us: return (long)us;
            case byte b: return (long)b;
            case sbyte sb: return (long)sb;
            // ±Infinity (e.g. stepped AnimationCurve slopes) is written by PyJson as 1e999 / -1e999.
            case float f: return f;
            case byte[] bytes:
                Require(bytes.Length <= maxValues - counter.Values, "ADV scene typed-tree byte budget");
                counter.Values += bytes.Length;
                return bytes.Select(item => (object?)(long)item).ToList();
            case PyObject objectValue:
                if (UnityTree.IsPPtr(objectValue))
                {
                    Require(++counter.References <= Math.Min(MaxReferences, maxValues), "ADV scene PPtr budget");
                    if (UnityTree.Long(objectValue["m_PathID"]) == 0) return null;
                    var resolved = resolveReference(objectValue);
                    // The exporter resolves each nested tree against its own file, then canonicalizes
                    // the complete document once. Never rebind its PPtrs against the outer file.
                    return counter.AlreadyResolved ? resolved : Normalize(resolved, resolveReference, depth + 1, counter, maxDepth, maxValues);
                }
                var normalized = new PyObject();
                foreach (var (key, child) in objectValue.OrderBy(pair => pair.Key, StringComparer.Ordinal))
                {
                    Require(!key.Any(char.IsControl), "Invalid ADV scene typed-tree field name");
                    normalized[key] = Normalize(child, resolveReference, depth + 1, counter, maxDepth, maxValues);
                }
                return normalized;
            case IList list:
                Require(list.Count <= maxValues, "ADV scene typed-tree collection budget");
                return list.Cast<object?>().Select(child => Normalize(child, resolveReference, depth + 1, counter, maxDepth, maxValues)).ToList();
            default: throw new InvalidDataException($"Unsupported ADV scene typed-tree value {value.GetType().Name}");
        }
    }

    internal static string RequireSupportedTypeName(int typeId)
    {
        Require(typeId > 0 && Enum.IsDefined(typeof(AssetClassID), typeId), $"Unsupported Unity object type {typeId}");
        return ((AssetClassID)typeId).ToString();
    }

    internal static T RequireUnique<T>(IReadOnlyCollection<T> matches, string label)
    {
        Require(matches.Count == 1, $"{label}: {matches.Count} matches");
        return matches.First();
    }

    /// <summary>Validates a portable, non-rooted artifact or node path and returns it unchanged.</summary>
    internal static string RequireSafeRelativePath(string path)
    {
        Require(!string.IsNullOrWhiteSpace(path) && path.Length <= 1024, "Invalid ADV scene path");
        Require(!Path.IsPathRooted(path) && !path.StartsWith("/", StringComparison.Ordinal) && !path.Contains('\\') &&
            !path.Contains(':') && !path.Contains('?') && !path.Contains('#') && !path.Contains('%') && !path.Any(char.IsControl),
            "Unsafe ADV scene path");
        var parts = path.Split('/');
        Require(parts.All(part => part.Length is > 0 and <= 255 && part is not ("." or "..") && part == part.Trim() && !part.EndsWith('.')),
            "Unsafe ADV scene path segment");
        foreach (var part in parts)
        {
            var stem = part.Split('.')[0];
            Require(!new[] { "CON", "PRN", "AUX", "NUL", "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
                "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9" }.Contains(stem, StringComparer.OrdinalIgnoreCase),
                "Unsafe ADV scene path segment");
        }
        return path;
    }

    /// <summary>Stable content-addressed relative path for a media or shader artifact.</summary>
    internal static (string Path, string Sha256) ContentAddress(string extension, byte[] bytes)
    {
        Require(extension.Length is > 0 and <= 16 && extension.All(char.IsAsciiLetterOrDigit), "Invalid ADV scene artifact extension");
        var hash = Convert.ToHexStringLower(SHA256.HashData(bytes));
        var path = RequireSafeRelativePath($"assets/{hash}.{extension.ToLowerInvariant()}");
        return (path, hash);
    }

    static void RequireSafeNodeName(string name)
    {
        Require(name.Length is > 0 and <= 255 && name is not ("." or "..") && !name.Contains('/') && !name.Contains('\\') &&
            !name.Any(char.IsControl) && name == name.Trim() && !name.EndsWith('.'), "Unsafe GameObject name in ADV scene");
    }
}
