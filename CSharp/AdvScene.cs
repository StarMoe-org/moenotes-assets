using System.Collections;
using System.Security.Cryptography;
using AssetsTools.NET;
using AssetsTools.NET.Extra;
using AssetsTools.NET.Texture;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

/// <summary>
/// Deterministic typed Unity prefab/scene export from an already downloaded WorkerJob bundle closure.
/// This is intentionally independent of nnnotes and does not participate in Worker.Run dispatch yet.
/// </summary>
public static class AdvScene
{
    const int MaxNodes = 10000;
    const int MaxObjects = 50000;
    const int MaxReferences = 250000;
    const int MaxDepth = 128;
    const int MaxContainerEntries = 100000;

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
    /// Exports the single AssetBundle container GameObject named by the explicit id, or by job.Target.Internal when
    /// omitted. All bundles in job.Inputs are treated as the complete permitted reference closure.
    /// </summary>
    public static Artifact[] Export(WorkerJob job, string? containerGameObjectInternalId = null)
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
            var files = Worker.LoadBundles(manager, job);
            Require(files.Count is > 0 and <= 10000, "ADV scene serialized-file budget");
            Require(files.Select(file => file.name).Distinct(StringComparer.Ordinal).Count() == files.Count,
                "Ambiguous Unity serialized-file names in bundle closure");
            var resolver = new Exporter(manager, files, job, internalId);
            return resolver.Run();
        }
        finally { manager.UnloadAll(true); }
    }

    sealed class Exporter(AssetsManager manager, List<AssetsFileInstance> files, WorkerJob job, string internalId)
    {
        readonly Dictionary<ObjectKey, AssetTypeValueField> fields = [];
        readonly Dictionary<ObjectKey, PyObject> trees = [];
        readonly HashSet<ObjectKey> countedObjects = [];
        readonly Counter typedTreeBudget = new();
        readonly Dictionary<string, Artifact> artifacts = new(StringComparer.Ordinal);
        readonly HashSet<ObjectKey> expanding = [];
        readonly Dictionary<ObjectKey, string> gameObjectPaths = [];
        readonly HashSet<string> nodePaths = new(StringComparer.Ordinal);
        readonly Budget budget = new(job.Config.OutputBytes);
        AssetRef root = null!;

        public Artifact[] Run()
        {
            root = FindContainer(internalId);
            var tree = BuildHierarchy(root);
            var nodes = new List<object?>();
            Flatten(tree, nodes);
            var document = new PyObject
            {
                ["key"] = job.Target.Key,
                ["nodes"] = nodes,
                ["canvas"] = null,
            };
            var json = PyJson.Minified(Normalize(document, (_, _) => throw new InvalidDataException("Unexpected prefab PPtr"), 0, typedTreeBudget));
            Put("prefab.json", json, "application/json", job.Target.Key, null);
            return artifacts.Values.OrderBy(file => file.Name, StringComparer.Ordinal).ToArray();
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
                        Require(target!.TypeId == (int)AssetClassID.GameObject,
                            $"{id}: container asset is {target.Type}, expected GameObject");
                        matches.Add(target);
                    }
                }
            }
            return RequireUnique(matches, $"ADV scene container {id}");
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
            Require(nodePaths.Add(path), $"Ambiguous ADV scene node path {path}");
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
                Require(componentType == (int)AssetClassID.Transform || componentType == (int)AssetClassID.RectTransform || componentType != (int)AssetClassID.GameObject,
                    $"{path}: invalid component class {component.Type}");
                if (componentType is (int)AssetClassID.Transform or (int)AssetClassID.RectTransform)
                {
                    Require(transform is null, $"{path}: multiple Transform components");
                    transform = component;
                    Require(SameObject(Resolve(component.File, Field(component)["m_GameObject"]), gameObject),
                        $"{path}: Transform points to a different GameObject");
                }
                else
                {
                    Require(SameObject(Resolve(component.File, Field(component)["m_GameObject"]), gameObject),
                        $"{path}: component points to a different GameObject");
                    components.Add(component);
                }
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
            var transform = Tree(node.Transform);
            var components = new List<object?>();
            foreach (var component in node.Components)
            {
                var typed = Normalize(Tree(component), (owner, pointer) => Reference(component, owner, pointer), 0, typedTreeBudget);
                var record = new PyObject { ["type"] = component.Type, ["fields"] = typed };
                if (component.TypeId == (int)AssetClassID.MonoBehaviour)
                {
                    var script = Resolve(component.File, Field(component)["m_Script"]);
                    Require(script is not null && script.TypeId == (int)AssetClassID.MonoScript,
                        $"{node.Path}: MonoBehaviour has missing or non-MonoScript m_Script");
                    var scriptTree = Tree(script!);
                    var ns = scriptTree.Get("m_Namespace") as string ?? "";
                    var className = scriptTree.Get("m_ClassName") as string;
                    Require(!string.IsNullOrWhiteSpace(className), $"{node.Path}: MonoScript has no class name");
                    record["class"] = ns.Length == 0 ? className : $"{ns}.{className}";
                }
                foreach (var (fieldName, value) in UnityTree.Obj(typed))
                    if (fieldName is not ("m_GameObject" or "m_Script" or "type" or "class" or "fields")) record[fieldName] = value;
                components.Add(record);
            }

            var normalizedGo = Normalize(go, (owner, pointer) => Reference(node.GameObject, owner, pointer), 0, typedTreeBudget);
            var normalizedTransform = Normalize(transform, (owner, pointer) => Reference(node.Transform, owner, pointer), 0, typedTreeBudget);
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

        object? Reference(AssetRef owner, object? ownerValue, PyObject pointer)
        {
            _ = ownerValue;
            budget.AddReference();
            var target = Resolve(owner.File, pointer);
            if (target is null) return null;
            var type = target.Type;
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
            else if (target.TypeId is (int)AssetClassID.Transform or (int)AssetClassID.RectTransform)
            {
                var targetGo = Resolve(target.File, Field(target)["m_GameObject"]);
                if (targetGo is not null && gameObjectPaths.TryGetValue(targetGo.Key, out var transformPath)) result["transform"] = transformPath;
            }
            else if (target.TypeId == (int)AssetClassID.Texture2D)
            {
                var (path, width, height) = ExportTexture(target);
                result["texture"] = path; result["width"] = (long)width; result["height"] = (long)height;
            }
            else if (target.TypeId == (int)AssetClassID.Sprite)
            {
                var (path, width, height) = ExportSprite(target);
                result["sprite"] = path; result["width"] = (long)width; result["height"] = (long)height;
            }
            else if (target.TypeId == (int)AssetClassID.Material)
            {
                result["material"] = name;
                if (expanding.Add(target.Key))
                {
                    try { result["fields"] = Normalize(Tree(target), (nestedOwner, nested) => Reference(target, nestedOwner, nested), 0, typedTreeBudget); }
                    finally { expanding.Remove(target.Key); }
                }
            }
            else if (target.TypeId == (int)AssetClassID.Shader)
            {
                var shaderField = Field(target);
                var parsed = shaderField["m_ParsedForm"];
                Require(!parsed.IsDummy, $"{target.File.name}:{target.Info.PathId}: Shader has no parsed form");
                var parsedTree = Normalize(UnityTree.Read(parsed), (nestedOwner, nested) => Reference(target, nestedOwner, nested), 0, typedTreeBudget);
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
                var script = Tree(target);
                result["script"] = $"{script.Get("m_Namespace", "")}.{script.Get("m_ClassName", "")}".TrimStart('.');
            }
            else
            {
                Require(Enum.IsDefined(typeof(AssetClassID), target.TypeId) && target.TypeId > 0,
                    $"Unsupported Unity object type {target.TypeId} at {target.File.name}:{target.Info.PathId}");
            }
            return result;
        }

        (string Path, int Width, int Height) ExportTexture(AssetRef asset)
        {
            var decoded = Worker.Texture(ToExternal(asset), job.Config);
            return (PutPng(decoded.Pixels, decoded.Width, decoded.Height, ReadName(asset)), decoded.Width, decoded.Height);
        }

        (string Path, int Width, int Height) ExportSprite(AssetRef sprite)
        {
            var spriteField = Field(sprite);
            var renderData = spriteField["m_RD"];
            var atlasPointer = spriteField["m_SpriteAtlas"];
            if (!atlasPointer.IsDummy && atlasPointer["m_PathID"].AsLong != 0)
            {
                var atlas = Resolve(sprite.File, atlasPointer);
                Require(atlas is not null && atlas.TypeId == (int)AssetClassID.SpriteAtlas, "Sprite atlas reference is missing or has the wrong type");
                var key = spriteField["m_RenderDataKey"];
                var entries = Field(atlas!)["m_RenderDataMap"]["Array"].Children;
                var matches = entries.Where(entry => FieldEquivalent(entry["first"], key)).ToArray();
                Require(matches.Length == 1, $"{ReadName(sprite)}: sprite atlas render data has {matches.Length} matches");
                renderData = matches[0]["second"];
            }

            var texture = Resolve(sprite.File, renderData["texture"]);
            Require(texture is not null && texture.TypeId == (int)AssetClassID.Texture2D, "Sprite texture reference is missing or has the wrong type");
            var decoded = Worker.Texture(ToExternal(texture!), job.Config);
            var alphaPointer = renderData["alphaTexture"];
            if (!alphaPointer.IsDummy && alphaPointer["m_PathID"].AsLong != 0)
            {
                var alpha = Resolve(sprite.File, alphaPointer);
                Require(alpha is not null && alpha.TypeId == (int)AssetClassID.Texture2D, "Sprite alpha texture reference is missing or has the wrong type");
                var alphaImage = Worker.Texture(ToExternal(alpha!), job.Config);
                Require(alphaImage.Width == decoded.Width && alphaImage.Height == decoded.Height, "Sprite split alpha dimensions mismatch");
                for (var i = 0; i < decoded.Pixels.Length; i += 4) decoded.Pixels[i + 3] = alphaImage.Pixels[i];
            }

            var downscaleField = renderData["downscaleMultiplier"];
            var downscale = downscaleField.IsDummy ? 1f : downscaleField.AsFloat;
            decoded = SpriteGeometry.Resize(decoded.Pixels, decoded.Width, decoded.Height, downscale, Math.Min(job.Config.OutputBytes, 512L << 20));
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
            return (PutPng(pixels, width, height, ReadName(sprite)), width, height);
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

        AssetRef? Resolve(AssetsFileInstance relative, int fileId, long pathId)
        {
            if (pathId == 0) return null;
            Require(pathId > 0 && fileId >= 0, "Invalid negative PPtr id");
            var source = relative;
            if (fileId != 0)
            {
                var externals = relative.file.Metadata.Externals;
                Require(fileId <= externals.Count, "PPtr file id outside serialized-file externals");
                var externalName = externals[fileId - 1].PathName.Replace('\\', '/').Split('/')[^1];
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
            return trees[asset.Key] = UnityTree.Obj(UnityTree.Read(Field(asset)));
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

    sealed class Counter { public int Values; public int References; }

    /// <summary>Testable deep-copy primitive; object keys are ordinal-sorted and every PPtr is visited by resolver.</summary>
    internal static object? NormalizeTypedTree(object? value, Func<PyObject, object?> resolveReference, int maxDepth = MaxDepth, int maxValues = MaxObjects)
    {
        ArgumentNullException.ThrowIfNull(resolveReference);
        return Normalize(value, (_, pointer) => resolveReference(pointer), 0, new Counter(), maxDepth, maxValues);
    }

    static object? Normalize(object? value, Func<object?, PyObject, object?> resolveReference, int depth, Counter counter,
        int maxDepth = MaxDepth, int maxValues = MaxObjects)
    {
        Require(depth <= maxDepth, "ADV scene typed-tree depth budget");
        Require(++counter.Values <= maxValues, "ADV scene typed-tree value budget");
        switch (value)
        {
            case null: return null;
            case bool or long or ulong or double or string: return value;
            case int i: return (long)i;
            case uint u: return (long)u;
            case short s: return (long)s;
            case ushort us: return (long)us;
            case byte b: return (long)b;
            case sbyte sb: return (long)sb;
            case float f:
                Require(float.IsFinite(f), "Non-finite ADV scene float"); return (double)f;
            case byte[] bytes: return bytes.Select(item => (object?)(long)item).ToList();
            case PyObject objectValue:
                if (UnityTree.IsPPtr(objectValue))
                {
                    Require(++counter.References <= maxValues, "ADV scene PPtr budget");
                    return Normalize(resolveReference(null, objectValue), resolveReference, depth + 1, counter, maxDepth, maxValues);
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
