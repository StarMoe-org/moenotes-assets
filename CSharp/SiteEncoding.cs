using System.IO.Compression;
using System.Security.Cryptography;
using System.Text.Json.Nodes;

namespace MoenotesAssets;

/// <summary>
/// Deterministic content-addressed gzip assets (`assets/&lt;rawSha256&gt;.&lt;ext&gt;.gz`) with `stored` byte counts.
/// The content address is always the SHA-256 of the uncompressed bytes; `size` is the uncompressed byte count and
/// `stored` is the on-disk gzip byte count. Gzip is only used for compressible formats when it actually shrinks the file.
/// </summary>
public static class SiteEncoding
{
    static readonly HashSet<string> CompressibleExtensions = new(StringComparer.OrdinalIgnoreCase)
    {
        ".json", ".glsl", ".moc3", ".atlas", ".skel", ".bin", ".glb",
    };

    public static bool IsCompressible(string logicalPath) =>
        CompressibleExtensions.Contains(Path.GetExtension(logicalPath), StringComparer.OrdinalIgnoreCase);

    public static bool IsGzipAsset(string asset) => asset.EndsWith(".gz", StringComparison.Ordinal);

    /// <summary>Deterministic gzip bytes: fixed compression level and normalized header bytes 4..9 (zero mtime, XFL=0, OS=3).</summary>
    public static byte[] Gzip(ReadOnlySpan<byte> raw)
    {
        using var output = new MemoryStream();
        using (var gzip = new GZipStream(output, CompressionLevel.Optimal, leaveOpen: true)) gzip.Write(raw);
        var bytes = output.ToArray();
        if (bytes.Length < 10) throw new InvalidDataException("Invalid gzip stream");
        bytes[4] = bytes[5] = bytes[6] = bytes[7] = 0;
        bytes[8] = 0; // XFL
        bytes[9] = 3; // Unix
        return bytes;
    }

    /// <summary>
    /// Chooses the on-disk blob for raw content. Returns the bare file name under `assets/`, the bytes to store on disk,
    /// the uncompressed byte count, and the stored gzip byte count (null when stored uncompressed).
    /// </summary>
    public static (string Name, byte[] DiskBytes, long RawSize, long? StoredSize) Encode(string logicalPath, ReadOnlySpan<byte> raw, bool compress = true)
    {
        var extension = Path.GetExtension(logicalPath).TrimStart('.').ToLowerInvariant();
        if (extension.Length == 0) extension = "bin";
        var sha = Convert.ToHexStringLower(SHA256.HashData(raw));
        if (compress && IsCompressible(logicalPath))
        {
            var compressed = Gzip(raw);
            if (compressed.Length < raw.Length)
                return ($"{sha}.{extension}.gz", compressed, raw.Length, compressed.Length);
        }
        return ($"{sha}.{extension}", raw.ToArray(), raw.Length, null);
    }

    public static JsonObject EntryJson(string relativeAsset, long rawSize, long? storedSize)
    {
        var entry = new JsonObject { ["asset"] = relativeAsset, ["size"] = rawSize };
        if (storedSize.HasValue) entry["stored"] = storedSize.Value;
        return entry;
    }

    public static PyObject EntryPy(string relativeAsset, long rawSize, long? storedSize)
    {
        var entry = new PyObject { ["asset"] = relativeAsset, ["size"] = rawSize };
        if (storedSize.HasValue) entry["stored"] = storedSize.Value;
        return entry;
    }

    public static long? OptionalStored(JsonNode? node) => node == null ? null : ChartSite.Integer(node);

    /// <summary>
    /// Verifies on-disk bytes against a content-addressed asset path, optional `stored` count and `size`, transparently
    /// gunzipping `.gz` assets, and verifies the SHA-256 of the uncompressed bytes against the filename hash.
    /// Returns the uncompressed raw bytes.
    /// </summary>
    public static byte[] DecodeAndVerify(string asset, byte[] diskBytes, long? rawSize = null, long? storedSize = null)
    {
        ValidateAssetPath(asset);
        var file = asset[7..];
        var isGzip = IsGzipAsset(asset);
        if (isGzip != storedSize.HasValue)
            throw new InvalidDataException($"{asset}: encoded asset must carry stored and stored requires .gz");
        var diskExpected = storedSize ?? rawSize;
        if (diskExpected.HasValue && diskBytes.LongLength != diskExpected.Value)
            throw new InvalidDataException($"{asset}: disk size {diskBytes.LongLength} != expected {diskExpected.Value}");
        byte[] raw;
        if (isGzip)
        {
            using var input = new MemoryStream(diskBytes, writable: false);
            using var gzip = new GZipStream(input, CompressionMode.Decompress);
            raw = BinaryTools.ReadLimited(gzip, (rawSize ?? (long)int.MaxValue) + 1);
        }
        else raw = diskBytes;
        if (rawSize.HasValue && raw.LongLength != rawSize.Value)
            throw new InvalidDataException($"{asset}: uncompressed size {raw.LongLength} != size {rawSize.Value}");
        if (Convert.ToHexStringLower(SHA256.HashData(raw)) != file[..64])
            throw new InvalidDataException($"{asset}: uncompressed SHA-256 differs from filename");
        return raw;
    }

    public static void ValidateAssetPath(string asset)
    {
        if (string.IsNullOrEmpty(asset) || !asset.StartsWith("assets/", StringComparison.Ordinal) || asset.Contains('\\'))
            throw new InvalidDataException($"Invalid asset path: {asset}");
        var file = asset.AsSpan(7);
        if (file.Contains('/') || file.Length < 67 || file[64] != '.')
            throw new InvalidDataException($"Invalid asset file name: {asset}");
        foreach (var c in file[..64]) if (!Uri.IsHexDigit(c) || char.IsUpper(c)) throw new InvalidDataException($"Invalid asset hash: {asset}");
        var suffix = file[65..].ToString();
        var segments = suffix.Split('.');
        if (segments.Length is < 1 or > 2 || segments[0].Length is < 1 or > 16 || !segments[0].All(c => c is >= 'a' and <= 'z' or >= '0' and <= '9'))
            throw new InvalidDataException($"Invalid asset extension: {asset}");
        if (segments.Length == 2 && segments[1] != "gz")
            throw new InvalidDataException($"Unsupported asset encoding suffix: {asset}");
    }
}
