using System.Buffers.Binary;
using System.Diagnostics;
using System.Net;
using System.Net.Http.Headers;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using System.Text.Json.Nodes;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

// Public metadata. Passwords and Authorization headers must never be fields here:
// this record is persisted with releases, batches and snapshots.
public sealed record JpAssetSource(string Provider, string Platform, string Version, string Hash,
    string CatalogUrl, string BundleRoot, string ApiRoot, string ClientVersion)
{
    public const string Placeholder = "{Fwk.Resource.RemoteAssetDir}/";
    public void Validate(Config config)
    {
        Require(Provider == "jp" && Platform == "Android", "Unsupported asset source");
        Require(SafeVersion(Version) && Hash.Length == 32 && Hash.All(char.IsAsciiHexDigit), "Invalid JP asset identity");
        Require(System.Version.TryParse(ClientVersion, out _) && ClientVersion.Length <= 64, "Invalid JP client version");
        Require(ApiRoot == config.JpApiOrigin.TrimEnd('/'), "Unapproved JP API origin");
        var root = config.JpCdnOrigin.TrimEnd('/') + $"/asset/{Version}/Android/{Hash}";
        Require(BundleRoot == root && CatalogUrl == root + "/catalog_main.bin", "JP asset paths do not match identity/origin");
    }
    public static bool SafeVersion(string value) => value.Length is > 0 and <= 64 && char.IsAsciiLetterOrDigit(value[0]) &&
        !value.Contains("..") && value.All(c => char.IsAsciiLetterOrDigit(c) || c is '.' or '_' or '-');
    public Uri AssetUri(string id)
    {
        Require(id.StartsWith(Placeholder, StringComparison.Ordinal), "Unsupported JP asset placeholder");
        var name = id[Placeholder.Length..];
        Require(name.Length is > 0 and <= 1024 && !name.Any(c => "\\%?#{}".Contains(c) || char.IsControl(c)) &&
            !name.Split('/').Any(p => p is "" or "." or ".."), "Unsafe JP asset path");
        return new Uri(BundleRoot + "/" + name);
    }
}

internal sealed record JpVersionBrokerLease(
    [property: JsonPropertyName("api_origin")] string ApiOrigin,
    [property: JsonPropertyName("cdn_origin")] string CdnOrigin,
    [property: JsonPropertyName("client_version")] string ClientVersion,
    [property: JsonPropertyName("resource_version")] string ResourceVersion,
    [property: JsonPropertyName("resource_hash")] string ResourceHash,
    [property: JsonPropertyName("credential")] string Credential,
    [property: JsonPropertyName("expires_at")] DateTimeOffset ExpiresAt)
{
    public override string ToString() => "[redacted JP version lease]";
}


public sealed partial class AssetService
{
    private readonly SemaphoreSlim jpAuthGate = new(1);
    private readonly Dictionary<string, JpCredential> jpCredentials = new();
    private sealed class JpCredential(string authorization, string userAgent, string version, string hash, DateTimeOffset? leaseExpiresAt = null)
    {
        public string Authorization { get; } = authorization;
        public string UserAgent { get; } = userAgent;
        public string Version { get; } = version;
        public string Hash { get; } = hash;
        public DateTimeOffset? LeaseExpiresAt { get; } = leaseExpiresAt;
        public long Created { get; } = Now;
        public override string ToString() => "[JP CDN credential]";
    }

    internal sealed record JpVersionResponse(HttpStatusCode StatusCode, Dictionary<string, string> Headers, byte[] Body, DateTimeOffset? LeaseExpiresAt = null)
    {
        public override string ToString() => "[JP version response redacted]";
    }

    // Public only to make the selection contract independently testable. No live
    // fallback is allowed when the live array exists but has no applicable entry.
    public static (string Version, string Hash) SelectJpAsset(string raw, string clientVersion)
    {
        Require(raw.Length <= 65536, "JP asset header limit");
        var payload = JsonNode.Parse(raw) as JsonObject ?? throw new InvalidDataException("Invalid JP asset payload");
        JsonObject? selected = payload;
        Require(payload["live"] is null or JsonArray, "Invalid JP live entries");
        static Version? Numeric(string? s) => Version.TryParse(s, out var v) ? new(v.Major, v.Minor, Math.Max(0, v.Build), Math.Max(0, v.Revision)) : null;
        if (payload["live"] is JsonArray { Count: > 0 } live)
        {
            selected = null; var client = Numeric(clientVersion); Version? best = null;
            foreach (var node in live)
            {
                if (node == null) continue;
                Require(node is JsonObject, "Invalid JP live entry");
                var item = (JsonObject)node;
                var minimum = Numeric(item["minClientVersion"]?.GetValue<string>());
                if (client != null && minimum != null && minimum <= client && (best == null || minimum > best))
                { selected = item; best = minimum; }
            }
        }
        var version = selected?["version"]?.GetValue<string>()?.Trim() ?? "";
        var hash = selected?["Android"]?.GetValue<string>()?.Trim() ?? "";
        Require(JpAssetSource.SafeVersion(version) && hash.Length == 32 && hash.All(char.IsAsciiHexDigit), "No applicable JP assets");
        return (version, hash);
    }

    private async Task<JpCredential> GetJpCredential(JpAssetSource source, CancellationToken token, JpCredential? rejected = null)
    {
        source.Validate(Config);
        var key = Crypto.Identity(source.ApiRoot, Config.JpCdnOrigin, source.ClientVersion, source.Version, source.Hash);
        await jpAuthGate.WaitAsync(token);
        try
        {
            if (jpCredentials.TryGetValue(key, out var existing) && existing != rejected &&
                (existing.LeaseExpiresAt is { } expires ? DateTimeOffset.UtcNow < expires.AddSeconds(-5) : Now - existing.Created < 300)) return existing;
            var version = await GetJpVersion(source, token, refresh: rejected != null);
            Require(version.StatusCode == HttpStatusCode.OK, $"JP Version HTTP {(int)version.StatusCode}");
            var body = version.Body;
            string? Header(string name) => version.Headers.TryGetValue(name, out var value) ? value : null;
            // Error text/metadata may contain credentials. Only emit fixed classifications.
            Require(Header("grpc-status") == "0", "JP Version rejected; check client version or maintenance");
            Require(Header("content-type")?.Split(';')[0].Trim() == "application/grpc" && body.Length >= 5 && body[0] == 0 &&
                BinaryPrimitives.ReadUInt32BigEndian(body.AsSpan(1, 4)) == body.Length - 5, "Invalid JP Version frame");
            Require(Header("x-sirius-env")?.TrimEnd('/') == Config.JpCdnOrigin.TrimEnd('/'), "Unapproved JP CDN origin");
            var password = Header("x-sirius-cred") ?? "";
            Require(password.Length is > 0 and <= 4096 && !password.Any(char.IsControl), "Missing JP CDN credential");
            (string Version, string Hash) asset;
            try { asset = SelectJpAsset(Header("x-asset-version") ?? "", source.ClientVersion); }
            catch (Exception e) when (e is System.Text.Json.JsonException or InvalidOperationException) { throw new InvalidDataException("Invalid JP asset payload"); }
            var credential = new JpCredential("Basic " + Convert.ToBase64String(Encoding.UTF8.GetBytes("sirius:" + password)),
                "OurNotes/" + source.ClientVersion, asset.Version, asset.Hash, version.LeaseExpiresAt);
            if (jpCredentials.Count >= 16) jpCredentials.Clear();
            jpCredentials[key] = credential;
            return credential;
        }
        finally { jpAuthGate.Release(); }
    }

    internal static async Task<JpVersionResponse> FetchJpVersionBroker(HttpClient client, Config config, JpAssetSource source, CancellationToken token, bool refresh = false)
    {
        source.Validate(config);
        var broker = config.JpVersionBrokerUri() ?? throw new InvalidDataException("JP version broker is not configured");
        Require(config.JpVersionBrokerToken.Length >= 32, "JP version broker token is not configured");
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeout.CancelAfter(TimeSpan.FromSeconds(20));
        using var request = new HttpRequestMessage(HttpMethod.Post, broker);
        request.Headers.Authorization = new AuthenticationHeaderValue("Bearer", config.JpVersionBrokerToken);
        request.Headers.Accept.Add(new MediaTypeWithQualityHeaderValue("application/json"));
        request.Content = new ByteArrayContent(JsonSerializer.SerializeToUtf8Bytes(new JsonObject
        {
            ["client_version"] = source.ClientVersion,
            ["resource_version"] = source.Version,
            ["resource_hash"] = source.Hash,
            ["refresh"] = refresh
        }, Json.Options));
        request.Content.Headers.ContentType = new MediaTypeHeaderValue("application/json");
        using var response = await client.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, timeout.Token);
        Require(response.RequestMessage?.RequestUri == broker, "JP version broker redirected");
        Require(response.StatusCode == HttpStatusCode.OK, $"JP version broker HTTP {(int)response.StatusCode}");
        Require(response.Headers.CacheControl?.NoStore == true, "JP version broker response is cacheable");
        Require(response.Content.Headers.ContentType?.MediaType == "application/json", "Invalid JP version broker content type");
        var data = await ReadResponse(response, 16_384, timeout.Token);
        JpVersionBrokerLease lease;
        try
        {
            lease = JsonSerializer.Deserialize<JpVersionBrokerLease>(data, Json.Strict)
                ?? throw new InvalidDataException("Invalid JP version broker lease");
        }
        catch (JsonException)
        {
            throw new InvalidDataException("Invalid JP version broker lease");
        }
        var now = DateTimeOffset.UtcNow;
        Require(lease.ApiOrigin == source.ApiRoot && lease.CdnOrigin == config.JpCdnOrigin.TrimEnd('/') &&
            lease.ClientVersion == source.ClientVersion && lease.ResourceVersion == source.Version &&
            string.Equals(lease.ResourceHash, source.Hash, StringComparison.OrdinalIgnoreCase), "JP version broker lease does not match the pinned asset");
        Require(lease.ExpiresAt > now.AddSeconds(5) && lease.ExpiresAt <= now.AddMinutes(2), "JP version broker lease expired or has an invalid TTL");
        Require(lease.Credential.Length is > 0 and <= 4096 && !lease.Credential.Any(char.IsControl), "Invalid JP version broker credential");
        var asset = new JsonObject { ["version"] = lease.ResourceVersion, ["Android"] = lease.ResourceHash };
        return new JpVersionResponse(HttpStatusCode.OK, new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase)
        {
            ["grpc-status"] = "0",
            ["content-type"] = "application/grpc",
            ["x-sirius-env"] = lease.CdnOrigin,
            ["x-sirius-cred"] = lease.Credential,
            ["x-asset-version"] = asset.ToJsonString(Json.Options)
        }, new byte[5], lease.ExpiresAt);
    }

    private async Task<JpVersionResponse> GetJpVersion(JpAssetSource source, CancellationToken token, bool refresh = false)
    {
        if (Config.JpVersionBrokerUri() != null)
            return await FetchJpVersionBroker(http, Config, source, token, refresh);
        var proxy = Config.JpProxyUri();
        if (proxy == null)
        {
            using var request = new HttpRequestMessage(HttpMethod.Post, source.ApiRoot + "/app.masterdata.MasterdataService/Version")
            {
                Version = HttpVersion.Version20,
                VersionPolicy = HttpVersionPolicy.RequestVersionExact,
                Content = new ByteArrayContent(new byte[5])
            };
            request.Content.Headers.ContentType = new("application/grpc");
            request.Headers.Add("te", "trailers"); request.Headers.Add("x-platform", "android");
            request.Headers.Add("x-client-version", source.ClientVersion); request.Headers.Add("x-request-id", Guid.NewGuid().ToString());
            using var response = await jpHttp.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, token);
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var pair in response.Headers) headers[pair.Key] = string.Join(",", pair.Value);
            foreach (var pair in response.Content.Headers) headers[pair.Key] = string.Join(",", pair.Value);
            var body = await ReadResponse(response, 65536, token);
            foreach (var pair in response.TrailingHeaders) headers[pair.Key] = string.Join(",", pair.Value);
            return new(response.StatusCode, headers, body);
        }

        var directory = Path.Combine(Config.DataDir, "tmp", "jp-version-" + Guid.NewGuid().ToString("N"));
        Directory.CreateDirectory(directory);
        var headersPath = Path.Combine(directory, "headers");
        var bodyPath = Path.Combine(directory, "body");
        try
        {
            var start = new ProcessStartInfo("curl")
            {
                UseShellExecute = false,
                RedirectStandardInput = true,
                RedirectStandardOutput = true,
                RedirectStandardError = true,
                CreateNoWindow = true
            };
            foreach (var argument in new[]
            {
                "--silent", "--show-error", "--http2", "--request", "POST", "--proxy", proxy.AbsoluteUri,
                "--header", "content-type: application/grpc", "--header", "te: trailers",
                "--header", "x-platform: android", "--header", "x-client-version: " + source.ClientVersion,
                "--header", "x-request-id: " + Guid.NewGuid(), "--data-binary", "@-",
                "--dump-header", headersPath, "--output", bodyPath, "--write-out", "%{http_code}",
                source.ApiRoot + "/app.masterdata.MasterdataService/Version"
            }) start.ArgumentList.Add(argument);
            if (Config.JpProxyUser.Length > 0) start.ArgumentList.Insert(7, "--proxy-user");
            if (Config.JpProxyUser.Length > 0) start.ArgumentList.Insert(8, Config.JpProxyUser + ":" + Config.JpProxyPassword);
            using var process = Process.Start(start) ?? throw new InvalidDataException("JP Version transport failed");
            await process.StandardInput.BaseStream.WriteAsync(new byte[5], token);
            process.StandardInput.Close();
            var statusText = await process.StandardOutput.ReadToEndAsync(token);
            _ = await process.StandardError.ReadToEndAsync(token);
            await process.WaitForExitAsync(token);
            Require(process.ExitCode == 0, "JP Version transport failed");
            Require(int.TryParse(statusText.Trim(), out var status), "JP Version transport failed");
            var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            foreach (var line in File.ReadLines(headersPath))
            {
                var separator = line.IndexOf(':');
                if (separator > 0) headers[line[..separator]] = line[(separator + 1)..].Trim();
            }
            var info = new FileInfo(bodyPath);
            Require(info.Length <= 65536, "Response size limit");
            return new((HttpStatusCode)status, headers, await File.ReadAllBytesAsync(bodyPath, token));
        }
        finally { RemoveTree(directory); }
    }

    private async Task<HttpResponseMessage> SendAsset(Uri uri, JpAssetSource? source, bool catalog, CancellationToken token)
    {
        if (source == null) return await http.GetAsync(uri, HttpCompletionOption.ResponseHeadersRead, token);
        source.Validate(Config);
        Require(uri.AbsoluteUri.StartsWith(source.BundleRoot + "/", StringComparison.Ordinal), "JP credential target mismatch");
        var credential = await GetJpCredential(source, token);
        for (var attempt = 0; ; attempt++)
        {
            Require(!catalog || credential.Version == source.Version && credential.Hash == source.Hash,
                "JP resource metadata changed; check metadata service again");
            using var request = new HttpRequestMessage(HttpMethod.Get, uri);
            request.Headers.Authorization = AuthenticationHeaderValue.Parse(credential.Authorization);
            request.Headers.UserAgent.ParseAdd(credential.UserAgent);
            var response = await jpHttp.SendAsync(request, HttpCompletionOption.ResponseHeadersRead, token);
            if (attempt != 0 || response.StatusCode is not (HttpStatusCode.Unauthorized or HttpStatusCode.Forbidden)) return response;
            response.Dispose();
            credential = await GetJpCredential(source, token, credential);
        }
    }

    private static async Task<byte[]> ReadResponse(HttpResponseMessage response, int limit, CancellationToken token)
    {
        Require(response.Content.Headers.ContentLength is null || response.Content.Headers.ContentLength <= limit, "Response size limit");
        await using var stream = await response.Content.ReadAsStreamAsync(token);
        using var output = new MemoryStream(); var buffer = new byte[65536]; int n;
        while ((n = await stream.ReadAsync(buffer, token)) > 0)
        { Require(output.Length + n <= limit, "Response size limit"); output.Write(buffer, 0, n); }
        return output.ToArray();
    }
}
