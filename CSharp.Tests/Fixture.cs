using AssetsTools.NET;
using AssetsTools.NET.Extra;
using System.Buffers.Binary;
using System.IO.Compression;
using System.Text;
using MoenotesAssets;
namespace MoenotesAssets.Tests;

internal sealed class TempDirectory : IDisposable
{
    public string Path { get; } = System.IO.Path.Combine(System.IO.Path.GetTempPath(), "moenotes-tests-" + Guid.NewGuid().ToString("N"));
    public TempDirectory() => Directory.CreateDirectory(Path);
    public void Dispose() => Directory.Delete(Path, true);
}
internal static class Fixture
{
    public const string Key = "Live/MusicScore/test", Internal = "Assets/fixture.bytes";
    public static readonly byte[] Body = "{\"fixture\":true}"u8.ToArray();
    public static (byte[] Catalog, byte[] Bundle) Create(byte[]? body = null)
    {
        var plain = Bundle(Serialized(body: body)); var crc = ~BinaryTools.Crc32(Serialized(body: body));
        var catalog = Catalog(plain.Length, crc); Crypto.Decrypt(plain, "fixture.bundle", 0); return (catalog, plain);
    }
    public static byte[] Serialized(byte[]? objectData = null, int classId = 49, byte[]? body = null)
    {
        using var gz = new MemoryStream(); using (var zip = new GZipStream(gz, CompressionLevel.Optimal, true)) zip.Write(body ?? Body);
        using var text = new MemoryStream(); using var tw = new BinaryWriter(text); String(tw, "fixture"); tw.Write((int)gz.Length); tw.Write(gz.ToArray());
        if (objectData != null) { text.SetLength(0); text.Write(objectData); }
        // The following AssetBundle uses aligned strings regardless of the gzip payload length.
        while (text.Position % 4 != 0) tw.Write((byte)0);
        using var bundle = new MemoryStream(); using var bw = new BinaryWriter(bundle);
        String(bw, "fixture"); bw.Write(0); bw.Write(1); String(bw, Internal); bw.Write(0); bw.Write(0); bw.Write(0); bw.Write(7L); bw.Write(new byte[20]); bw.Write(0); String(bw, "fixture"); bw.Write(0); bw.Write((byte)0);
        using var meta = new MemoryStream(); using var mw = new BinaryWriter(meta); mw.Write(Encoding.ASCII.GetBytes("6000.3.12f1\0")); mw.Write(13); mw.Write((byte)0); mw.Write(2);
        foreach (var cls in new[] { classId, 142 }) { mw.Write(cls); mw.Write((byte)0); mw.Write((short)-1); mw.Write(new byte[16]); }
        mw.Write(2); while ((48 + meta.Length) % 4 != 0) mw.Write((byte)0);
        mw.Write(7L); mw.Write(0L); mw.Write((uint)text.Length); mw.Write(0); mw.Write(1L); mw.Write(text.Length); mw.Write((uint)bundle.Length); mw.Write(1);
        mw.Write(0); mw.Write(0); mw.Write(0); mw.Write((byte)0);
        var offset = (48 + (int)meta.Length + 15) / 16 * 16; var result = new byte[offset + text.Length + bundle.Length];
        BinaryPrimitives.WriteUInt32BigEndian(result.AsSpan(8), 22); BinaryPrimitives.WriteUInt32BigEndian(result.AsSpan(20), (uint)meta.Length);
        BinaryPrimitives.WriteUInt64BigEndian(result.AsSpan(24), (ulong)result.Length); BinaryPrimitives.WriteUInt64BigEndian(result.AsSpan(32), (ulong)offset);
        meta.ToArray().CopyTo(result, 48); text.ToArray().CopyTo(result, offset); bundle.ToArray().CopyTo(result, offset + (int)text.Length); return result;
    }
    // A minimal MonoBehaviour type tree lets the real worker read _chunks without any game assets.
    public static byte[] SplitAcb((int File, long Path)[] chunks, byte[]? payload = null)
    {
        using var input = new MemoryStream(Serialized());
        var file = new AssetsFile(); file.Read(input);
        file.Metadata.TypeTreeEnabled = true;
        var types = file.Metadata.TypeTreeTypes;
        if (payload != null)
        {
            var text = new AssetFileInfo { PathId = 8, TypeIdOrIndex = types.Count };
            types.Add(new() { TypeId = (int)AssetClassID.TextAsset, ScriptTypeIndex = ushort.MaxValue, TypeHash = types[0].TypeHash });
            using var chunk = new MemoryStream(); using var tw = new BinaryWriter(chunk);
            String(tw, "chunk"); tw.Write(payload.Length); tw.Write(payload);
            text.SetNewData(chunk.ToArray());
            file.Metadata.AddAssetInfo(text);
        }
        foreach (var type in types)
        {
            type.TypeDependencies = [];
            type.TypeBlob = new() { Nodes = [], StringBufferBytes = [] };
        }
        var mono = types[0];
        mono.TypeId = (int)AssetClassID.MonoBehaviour; mono.ScriptTypeIndex = 0; mono.ScriptIdHash = mono.TypeHash;
        var strings = new StringBuilder();
        uint Offset(string value) { var at = (uint)strings.Length; strings.Append(value).Append('\0'); return at; }
        void Node(byte level, string type, string name, int bytes = -1) => mono.Nodes.Add(new()
        {
            Level = level,
            TypeStrOffset = Offset(type),
            NameStrOffset = Offset(name),
            ByteSize = bytes,
            Index = (uint)mono.Nodes.Count,
            TypeFlags = type == "Array" ? TypeTreeNodeFlags.Array : TypeTreeNodeFlags.None
        });
        Node(0, "MonoBehaviour", "Base"); Node(1, "vector", "_chunks"); Node(2, "Array", "Array");
        Node(3, "int", "size", 4); Node(3, "PPtr<$TextAsset>", "data", 12);
        Node(4, "int", "m_FileID", 4); Node(4, "SInt64", "m_PathID", 8);
        mono.StringBuffer = strings.ToString();
        using var data = new MemoryStream(); using var writer = new BinaryWriter(data);
        writer.Write(chunks.Length);
        foreach (var (id, path) in chunks) { writer.Write(id); writer.Write(path); }
        file.GetAssetInfo(7).SetNewData(data.ToArray());
        using var output = new MemoryStream();
        using (var assetsWriter = new AssetsFileWriter(output)) file.Write(assetsWriter);
        return output.ToArray();
    }
    private static void String(BinaryWriter writer, string text)
    {
        var b = Encoding.UTF8.GetBytes(text); writer.Write(b.Length); writer.Write(b); while (writer.BaseStream.Position % 4 != 0) writer.Write((byte)0);
    }
    public static byte[] Bundle(byte[]? data = null, byte[]? resource = null)
    {
        var payload = data ?? Serialized(); using var info = new MemoryStream();
        var fullSize = payload.Length + (resource?.Length ?? 0);
        info.Write(new byte[16]); Be(info, 1u); Be(info, (uint)fullSize); Be(info, (uint)fullSize); Be(info, (ushort)0); Be(info, resource == null ? 1u : 2u); Be(info, 0UL); Be(info, (ulong)payload.Length); Be(info, 4u); info.Write("CAB-fixture\0"u8);
        if (resource != null) { Be(info, (ulong)payload.Length); Be(info, (ulong)resource.Length); Be(info, 0u); info.Write("CAB-fixture.resS\0"u8); }
        using var output = new MemoryStream(); output.Write("UnityFS\0"u8); Be(output, 8u); output.Write("5.x.x\0"u8); output.Write("6000.3.12f1\0"u8); var at = (int)output.Position; Be(output, 0UL); Be(output, (uint)info.Length); Be(output, (uint)info.Length); Be(output, 0u); while (output.Position % 16 != 0) output.WriteByte(0); output.Write(info.ToArray()); output.Write(payload);
        if (resource != null) output.Write(resource);
        var bytes = output.ToArray(); BinaryPrimitives.WriteUInt64BigEndian(bytes.AsSpan(at), (ulong)bytes.Length); return bytes;
    }
    public static void Be(Stream stream, ulong n) { Span<byte> b = stackalloc byte[8]; BinaryPrimitives.WriteUInt64BigEndian(b, n); stream.Write(b); }
    public static void Be(Stream stream, uint n) { Span<byte> b = stackalloc byte[4]; BinaryPrimitives.WriteUInt32BigEndian(b, n); stream.Write(b); }
    public static void Be(Stream stream, ushort n) { Span<byte> b = stackalloc byte[2]; BinaryPrimitives.WriteUInt16BigEndian(b, n); stream.Write(b); }
    public static byte[] Catalog(int size, uint crc, string bundleProvider = MoenotesAssets.Catalog.Crypt, string type = "UnityEngine.TextAsset", string internalId = "https://dummy.net/asset/Android/fixture.bundle", string assetKey = Key, string? jacketKey = null, byte[]? hash = null)
    {
        var b = new Bin(); var hashAt = b.Put(hash ?? Enumerable.Repeat((byte)1, 16).ToArray()); var bn = b.String("fixture"); var common = b.Words(0, 0); var opt = b.Words(hashAt, bn, crc, (uint)size, common); var ot = b.Type("UnityEngine.ResourceManagement.ResourceProviders.AssetBundleRequestOptions"); var extra = b.Words(ot, opt);
        var bk = b.String("fixture.bundle"); var bi = b.String(internalId); var bp = b.String(bundleProvider); var bt = b.Type("UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource"); var bundle = b.Words(bk, bi, bp, uint.MaxValue, 0, extra, bt);
        var key = b.String(assetKey); var inner = b.String(Internal); var provider = b.String("UnityEngine.ResourceManagement.ResourceProviders.BundledAssetProvider"); var deps = b.Array(bundle); var target = b.Type(type); var loc = b.Words(key, inner, provider, deps, 0, uint.MaxValue, target);
        var kt = b.Type("System.String"); var ks = b.String(assetKey); var kv = b.Words(ks, 0); var k = b.Words(kt, kv); var ls = b.Array(loc);
        var entries = new List<uint> { k, ls };
        if (jacketKey != null)
        {
            var image = b.String(jacketKey);
            var jacket = b.Words(image, b.String("Assets/jacket.png"), provider, deps, 0, uint.MaxValue, b.Type("UnityEngine.Texture2D"));
            entries.Add(b.Words(kt, b.Words(image, 0)));
            entries.Add(b.Array(jacket));
        }
        var keys = b.Array(entries.ToArray()); var bytes = b.Bytes(); BinaryPrimitives.WriteUInt32LittleEndian(bytes, 0x0de38942); BinaryPrimitives.WriteUInt32LittleEndian(bytes.AsSpan(4), 2); BinaryPrimitives.WriteUInt32LittleEndian(bytes.AsSpan(8), keys); return bytes;
    }
    public static byte[] CatalogAssets(int size, uint crc, params (string Key, string Bundle, string Type)[] assets) =>
        CatalogAssets(assets.Select(asset => (asset.Key, asset.Bundle, asset.Type, size, crc)));

    public static byte[] CatalogAssets(IEnumerable<(string Key, string Bundle, string Type, int Size, uint Crc)> assets)
    {
        var b = new Bin();
        var hash = b.Put(Enumerable.Repeat((byte)1, 16).ToArray());
        var common = b.Words(0, 0);
        var optionType = b.Type("UnityEngine.ResourceManagement.ResourceProviders.AssetBundleRequestOptions");
        var bundleProvider = b.String(MoenotesAssets.Catalog.Plain);
        var bundleType = b.Type("UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource");
        var assetProvider = b.String("UnityEngine.ResourceManagement.ResourceProviders.BundledAssetProvider");
        var stringType = b.Type("System.String");
        var entries = new List<uint>();
        var bundles = new Dictionary<string, uint>(StringComparer.Ordinal);
        foreach (var (assetKey, bundleName, type, size, crc) in assets)
        {
            if (!bundles.TryGetValue(bundleName, out var bundle))
            {
                var name = b.String(bundleName);
                var extra = b.Words(optionType, b.Words(hash, name, crc, (uint)size, common));
                bundle = b.Words(name, b.String($"https://dummy.net/asset/Android/{bundleName}"), bundleProvider,
                    uint.MaxValue, 0, extra, bundleType);
                bundles.Add(bundleName, bundle);
            }
            var key = b.String(assetKey);
            var target = b.Words(key, b.String(Internal), assetProvider, b.Array(bundle), 0, uint.MaxValue, b.Type(type));
            entries.Add(b.Words(stringType, b.Words(key, 0)));
            entries.Add(b.Array(target));
        }
        var keys = b.Array(entries.ToArray());
        var bytes = b.Bytes();
        BinaryPrimitives.WriteUInt32LittleEndian(bytes, 0x0de38942);
        BinaryPrimitives.WriteUInt32LittleEndian(bytes.AsSpan(4), 2);
        BinaryPrimitives.WriteUInt32LittleEndian(bytes.AsSpan(8), keys);
        return bytes;
    }

    private sealed class Bin
    {
        private readonly MemoryStream stream = new(); public Bin() => stream.Write(new byte[32]);
        public uint Put(byte[] bytes) { var at = (uint)stream.Position; stream.Write(bytes); return at; }
        public uint Words(params uint[] values) => Put(values.SelectMany(BitConverter.GetBytes).ToArray());
        public uint String(string s) { var bytes = Encoding.UTF8.GetBytes(s); Words((uint)bytes.Length); return Put(bytes); }
        public uint Array(params uint[] values) { Words((uint)values.Length * 4); return Words(values); }
        public uint Type(string s) { var a = String("Test"); var b = String(s); return Words(a, b); }
        public byte[] Bytes() => stream.ToArray();
    }
}
