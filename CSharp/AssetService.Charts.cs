using System.Globalization;
using System.Security.Cryptography;
using System.Text.Json.Nodes;
using System.Threading.Channels;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public sealed record ChartSiteRequest(int[]? Music = null, bool Force = false, string? Snapshot = null, string? Region = null, string? Locale = null);

// The chart site task: take the static base (a package downloaded from chart_base_url, or the chart_base directory),
// then compose every chart of MasterLiveMusic the site lacks from the song's own exports (Live/MusicScore chart,
// Cri/Sound BGM and its ACB, Image/Jacket) and a template of the same stage band. Served read-only at /chart-site/.
// A built chart records a hash of its inputs, so a later build also composes the charts whose inputs changed.
public sealed partial class AssetService
{
    private readonly SemaphoreSlim chartGate = new(1);
    // Automatic builds (Versions.cs): after the default region's release or a master data change. Requests that arrive
    // during a build are coalesced into one more build.
    private readonly Channel<string> chartRequests = Channel.CreateUnbounded<string>(new UnboundedChannelOptions { SingleReader = true });
    private int pendingChartRequests;
    private Task chartRunner = Task.CompletedTask;
    public TaskInfo? LastAutomaticChartSite { get; private set; }
    private bool ChartSiteConfigured => Config.MasterRootFor(Config.Region).Length > 0 && (Config.ChartBaseUrl.Length > 0 || Config.ChartBase.Length > 0);
    public string ChartSiteRoot => Path.Combine(Config.DataDir, "chart-site");
    public string ChartBaseRoot => Path.Combine(Config.DataDir, "chart-base");
    static readonly string[] MasterTables = ["MasterLiveMusic", "MasterLiveMusicScore", "MasterSound", "MasterSoundCueSheet", "MasterCharacter", "MasterBand", "MasterText"];

    public TaskInfo StartChartSite(ChartSiteRequest request)
    {
        Require(Config.ChartBaseUrl.Length > 0 || (Config.ChartBase.Length > 0 && Directory.Exists(Config.ChartBase)), "chart_base_url or chart_base is not configured (or chart_base is missing)");
        Require(Config.MasterRootFor(Config.Region).Length > 0, "master_root is not configured");
        var (snapshot, catalog) = GetSnapshot(request.Snapshot, request.Region, request.Locale);
        return Start("chart_site", snapshot.Id, 0, async (task, token) =>
        {
            await chartGate.WaitAsync(token);
            try
            {
                var site = new ChartSite(ChartSiteRoot, await EnsureChartBase(token), HardLink.TryCreate);
                var imported = site.ImportBase();
                Console.Error.WriteLine($"[chart-site] base {site.BaseDir} ({(site.IsPackage ? "static package" : "nnnotes site")}), imported {imported.Length} charts");
                var sources = await ChartSources(snapshot, catalog, token);
                var merged = ChartMaster.Merge([.. sources.Select(s => (s.Region, ChartMaster.Charts(s.Master)))]);
                var baseIdentity = Config.ChartBaseUrl.Length > 0 ? Config.ChartBaseSha256 : site.LocalBaseIdentity();
                // Plan from the cheap inputs (export manifests and master rows) before composing anything. Titles use the
                // default snapshot's locale whichever server a song comes from.
                var results = new List<ItemResult>(); var plan = new List<(ChartSource Source, List<ChartMaster.Chart> Charts, Dictionary<string, string> Inputs)>();
                foreach (var song in merged.Where(c => request.Music == null || request.Music.Contains(c.Chart.MusicId)).GroupBy(c => (c.Source, c.Chart.MusicId)))
                {
                    token.ThrowIfCancellationRequested();
                    var source = sources[song.Key.Source]; var charts = song.Select(c => c.Chart).ToList();
                    try
                    {
                        var inputs = await ChartInputs(source.Snapshot, source.Catalog, source.Master, charts, baseIdentity, snapshot.Locale, token);
                        var stale = charts.Where(c => site.NeedsBuild(ChartSite.ChartId(c.MusicId, c.Difficulty), request.Force, inputs[ChartSite.ChartId(c.MusicId, c.Difficulty)])).ToList();
                        if (stale.Count > 0) plan.Add((source, stale, inputs));
                    }
                    catch (Exception e) when (e is not OperationCanceledException)
                    {
                        // Without its inputs a song's missing charts fail; charts it already has are kept as they are.
                        results.AddRange(charts.Where(c => site.NeedsBuild(ChartSite.ChartId(c.MusicId, c.Difficulty), request.Force))
                            .Select(c => new ItemResult(ChartSite.ChartId(c.MusicId, c.Difficulty), null, e.Message)));
                    }
                }
                var total = results.Count + plan.Sum(p => p.Charts.Count);
                task = task with { Total = total, Completed = results.Count, Results = [.. results], Updated = Now }; Store.Put("task", task.Id, task);
                foreach (var (source, charts, inputs) in plan)
                {
                    token.ThrowIfCancellationRequested();
                    try
                    {
                        foreach (var input in await SongInputs(source.Snapshot, source.Catalog, source.Master, charts, snapshot.Locale, token))
                        {
                            var id = ChartSite.ChartId(input.MusicId, input.Difficulty);
                            try { site.Build(input with { Inputs = inputs[id] }); results.Add(new(id, id, null)); }
                            catch (Exception e) when (e is not OperationCanceledException) { results.Add(new(id, null, e.Message)); }
                        }
                    }
                    catch (Exception e) when (e is not OperationCanceledException)
                    {
                        results.AddRange(charts.Select(c => new ItemResult(ChartSite.ChartId(c.MusicId, c.Difficulty), null, e.Message)));
                    }
                    Console.Error.WriteLine($"[chart-site] music {charts[0].MusicId}: {results.Count}/{total} charts, {results.Count(r => r.Error != null)} failed");
                    task = task with { Completed = results.Count, Results = [.. results], Updated = Now }; Store.Put("task", task.Id, task);
                }
                // Every chart, built now or earlier, records the servers that have it (charts.json `regions`).
                var tagged = merged.Count(c => site.SetRegions(ChartSite.ChartId(c.Chart.MusicId, c.Chart.Difficulty), c.Regions));
                var index = site.WriteIndex();
                Console.Error.WriteLine($"[chart-site] index {index.ToJsonString()}, regions updated on {tagged} charts");
                var failed = results.Count(r => r.Error != null);
                return task with { Completed = results.Count, Results = [.. results], State = failed == 0 ? "succeeded" : failed < results.Count ? "partial" : "failed" };
            }
            finally { chartGate.Release(); }
        });
    }

    /// <summary>
    /// The static base directory: with chart_base_url, the package downloaded once, checked against chart_base_sha256
    /// and extracted to data_dir/chart-base/&lt;sha256&gt; (other versions there are removed); else chart_base.
    /// </summary>
    public async Task<string> EnsureChartBase(CancellationToken token)
    {
        if (Config.ChartBaseUrl.Length == 0)
        {
            Require(Config.ChartBase.Length > 0 && Directory.Exists(Config.ChartBase), "chart_base is not configured or missing");
            return Config.ChartBase;
        }
        var digest = Config.ChartBaseSha256; var directory = Path.Combine(ChartBaseRoot, digest);
        if (File.Exists(Path.Combine(directory, "base.json"))) return directory;
        Directory.CreateDirectory(ChartBaseRoot);
        var staging = Path.Combine(ChartBaseRoot, $".{Guid.NewGuid():N}");
        var zip = Path.Combine(Config.DataDir, "tmp", $"chart-base-{Guid.NewGuid():N}.zip");
        try
        {
            Console.Error.WriteLine($"[chart-site] downloading the static base {Config.ChartBaseUrl}");
            var actual = await DownloadFile(Config.ChartBaseUri(), zip, Config.InputBytes, token);
            Require(actual == digest, $"Static base sha256 {actual} does not match chart_base_sha256");
            ChartSite.ExtractBase(zip, staging, Config.ExpandedBytes);
            if (Directory.Exists(directory)) RemoveTree(directory);
            Directory.Move(staging, directory);
            foreach (var other in Directory.GetDirectories(ChartBaseRoot).Where(d => Path.GetFileName(d) != digest)) RemoveTree(other);
            Console.Error.WriteLine($"[chart-site] static base {digest} installed");
            return directory;
        }
        finally { RemoveTree(zip); RemoveTree(staging); }
    }

    /// <summary>A file by HTTPS (redirects followed, no downgrade), size-limited; returns its sha256.</summary>
    private static async Task<string> DownloadFile(Uri uri, string path, long limit, CancellationToken token)
    {
        using var client = new HttpClient(new SocketsHttpHandler { AllowAutoRedirect = true, MaxAutomaticRedirections = 5 }) { Timeout = Timeout.InfiniteTimeSpan };
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token); timeout.CancelAfter(TimeSpan.FromMinutes(30));
        using var response = await client.GetAsync(uri, HttpCompletionOption.ResponseHeadersRead, timeout.Token);
        Require(response.IsSuccessStatusCode, $"Static base download HTTP {(int)response.StatusCode}");
        Require(response.Content.Headers.ContentLength is null || response.Content.Headers.ContentLength <= limit, "Static base size limit");
        await using var source = await response.Content.ReadAsStreamAsync(timeout.Token);
        await using var output = new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.None, 1 << 16, true);
        using var hash = IncrementalHash.CreateHash(HashAlgorithmName.SHA256);
        var buffer = new byte[1 << 16]; long received = 0; int n;
        while ((n = await source.ReadAsync(buffer, timeout.Token)) > 0)
        {
            received += n; Require(received <= limit, "Static base size limit");
            hash.AppendData(buffer, 0, n); await output.WriteAsync(buffer.AsMemory(0, n), timeout.Token);
        }
        return Convert.ToHexStringLower(hash.GetHashAndReset());
    }

    private async Task<Dictionary<string, JsonArray>> LoadMaster(Uri root, CancellationToken token, string[]? names = null)
    {
        var tables = new Dictionary<string, JsonArray>(StringComparer.Ordinal);
        foreach (var name in names ?? MasterTables)
        {
            var bytes = await Fetch(new Uri(root.AbsoluteUri.TrimEnd('/') + "/" + name + ".json"), 256 << 20, token, maxAttempts: 3);
            tables[name] = MasterRows(name, JsonNode.Parse(bytes));
        }
        return tables;
    }

    private static JsonArray MasterRows(string name, JsonNode? node) =>
        (node is JsonObject o ? o["_allData"] : node) as JsonArray ?? throw new InvalidDataException($"{name}: no rows");

    /// <summary>One server the chart site takes songs from: its snapshot and catalog, and its master data.</summary>
    internal sealed record ChartSource(string Region, Snapshot Snapshot, Catalog Catalog, Dictionary<string, JsonArray> Master);

    /// <summary>
    /// The chart site's servers, in the order charts are taken from them: the build's snapshot (the default region's), then
    /// every other region with a master_root at its default locale. A region without a snapshot yet is skipped.
    /// </summary>
    private async Task<List<ChartSource>> ChartSources(Snapshot snapshot, Catalog catalog, CancellationToken token)
    {
        var primary = Config.MasterRootFor(snapshot.Region) is { Length: > 0 } root ? root : Config.MasterRoot;
        var sources = new List<ChartSource> { new(snapshot.Region, snapshot, catalog, await LoadMaster(Config.MasterUri(primary), token)) };
        foreach (var region in Config.Regions.Select(r => r.Id).Where(id => id != snapshot.Region && Config.MasterRootFor(id).Length > 0))
        {
            Snapshot other; Catalog otherCatalog;
            try { (other, otherCatalog) = GetSnapshot(null, region); }
            catch (ApiException e) when (e.Status == 404) { Console.Error.WriteLine($"[chart-site] {region}: no catalog snapshot yet, skipped"); continue; }
            sources.Add(new(region, other, otherCatalog, await LoadMaster(Config.MasterUri(Config.MasterRootFor(region)), token)));
        }
        Console.Error.WriteLine("[chart-site] sources " + string.Join(' ', sources.Select(s => $"{s.Region}/{s.Snapshot.Locale}")));
        return sources;
    }

    /// <summary>
    /// What each chart of one song is built from, hashed: the build version, static base and locale, the master rows, and
    /// the published score, BGM (with the cue sheet's plaintext sources, which hold its ACB) and jacket.
    /// </summary>
    private async Task<Dictionary<string, string>> ChartInputs(Snapshot snapshot, Catalog catalog, Dictionary<string, JsonArray> master, List<ChartMaster.Chart> charts, string baseIdentity, string locale, CancellationToken token, ChartMaster.SongRows? song = null)
    {
        static string Files(Manifest export) => string.Join(',', export.Files.Select(f => f.Sha256));
        song ??= ChartMaster.Song(master, charts[0].MusicId, locale);
        var bgm = await ExportKey(snapshot, catalog, $"Cri/Sound/{song.Sheet}", token);
        string[] common = [ChartSite.BuildVersion.ToString(CultureInfo.InvariantCulture), baseIdentity, locale, Json.Write(song),
            Files(bgm), string.Join(',', bgm.Sources.Select(s => s.PlainSha256 ?? s.DownloadSha256)),
            Files(await ExportKey(snapshot, catalog, $"Image/Jacket/{song.Jacket}", token))];
        var inputs = new Dictionary<string, string>(StringComparer.Ordinal);
        foreach (var chart in charts)
            inputs[ChartSite.ChartId(chart.MusicId, chart.Difficulty)] = Crypto.Identity([.. common, Json.Write(chart), Files(await ExportKey(snapshot, catalog, $"Live/MusicScore/{chart.ScoreFile}", token))]);
        return inputs;
    }

    private void RequestChartSite(string reason)
    {
        if (!ChartSiteConfigured || shutdown.IsCancellationRequested) return;
        Interlocked.Increment(ref pendingChartRequests); chartRequests.Writer.TryWrite(reason);
    }

    private async Task RunAutomaticChartSite()
    {
        try
        {
            while (await chartRequests.Reader.WaitToReadAsync(shutdown.Token))
            {
                var reasons = new List<string>();
                while (chartRequests.Reader.TryRead(out var reason)) reasons.Add(reason);
                try
                {
                    var task = StartChartSite(new());
                    Console.Error.WriteLine($"[chart-site] automatic build {task.Id} after {string.Join(", ", reasons)}");
                    LastAutomaticChartSite = await Wait(task.Id, shutdown.Token);
                }
                catch (Exception e) when (!shutdown.IsCancellationRequested) { Console.Error.WriteLine($"[chart-site] automatic build after {string.Join(", ", reasons)} failed to start: {e.Message}"); }
                finally { Interlocked.Add(ref pendingChartRequests, -reasons.Count); }
            }
        }
        catch (OperationCanceledException) when (shutdown.IsCancellationRequested) { }
    }

    /// <summary>Waits until every requested automatic build has run; returns the last one (null if none ran).</summary>
    public async Task<TaskInfo?> WaitAutomaticChartSite()
    {
        while (Volatile.Read(ref pendingChartRequests) > 0) await Task.Delay(200);
        return LastAutomaticChartSite;
    }

    /// <summary>What each chart of one song needs, from the song's exports in the snapshot.</summary>
    private async Task<List<ChartSite.ChartInput>> SongInputs(Snapshot snapshot, Catalog catalog, Dictionary<string, JsonArray> master, List<ChartMaster.Chart> charts, string locale, CancellationToken token, ChartMaster.SongRows? song = null)
    {
        song ??= ChartMaster.Song(master, charts[0].MusicId, locale);
        var bgm = await ExportKey(snapshot, catalog, $"Cri/Sound/{song.Sheet}", token);
        var acb = AcbCues.Parse((await ReadCueSheet(snapshot, catalog, $"Cri/Sound/{song.Sheet}", token)).Bytes);
        var cue = acb.TryGetValue(song.Cue, out var c) ? c : throw new InvalidDataException($"{song.Sheet}: cue {song.Cue} missing");
        var layers = await BgmLayers(bgm, acb, cue, token);
        // The key holds the jacket Texture2D (named like the asset) and its Sprite; the stage samples the texture.
        var jacketExport = await ExportKey(snapshot, catalog, $"Image/Jacket/{song.Jacket}", token);
        var pngs = jacketExport.Files.Where(f => f.MediaType == "image/png");
        var jacket = JacketTexture(jacketExport, song.Jacket);
        var sprite = pngs.FirstOrDefault(f => f.Label != jacket.Label)?.Label ?? jacket.Label;
        var png = await ReadBlob(jacket, token);
        var (width, height) = PngSize(png);
        var layout = catalog.Target($"Cri/Sound/{song.Sheet}").ResourceType == Worker.SplitAcbType ? ChartSite.SplitAcbLayout : ChartSite.EmbeddedAcbLayout;
        var inputs = new List<ChartSite.ChartInput>();
        foreach (var chart in charts)
        {
            var key = $"Live/MusicScore/{chart.ScoreFile}";
            var score = (await ExportKey(snapshot, catalog, key, token)).Files.FirstOrDefault(f => f.MediaType == "application/json")
                ?? throw new InvalidDataException($"{key}: no JSON");
            var source = new JsonObject
            {
                ["key"] = key,
                ["musicId"] = chart.MusicId,
                ["difficulty"] = chart.Difficulty,
                ["masterLiveMusicScoreId"] = chart.ScoreId,
                ["fullComboCount"] = chart.FullComboCount,
            };
            var facts = new JsonObject
            {
                ["title"] = song.Title,
                ["bands"] = new JsonArray([.. song.BandNames.Select(n => (JsonNode?)n)]),
                ["bandIds"] = song.Music["_bandIDs"]?.DeepClone(),
                ["stageBand"] = song.Band,
                ["level"] = chart.Level,
                ["displayLevel"] = chart.DisplayLevel,
                ["fullComboCount"] = chart.FullComboCount,
                ["sortOrder"] = song.Music["_sortOrder"]?.DeepClone(),
            };
            inputs.Add(new(chart.MusicId, chart.Difficulty, song.Band, await ReadBlob(score, token), source, facts, song.Music, song.Sheet, song.Cue,
                song.SoundRow, cue, layers, song.Jacket, png, width, height, sprite, layout));
        }
        return inputs;
    }

    /// <summary>The cue's waveforms among the sheet's m4a exports (files follow the AWB ids the sheet's cues reference, ascending).</summary>
    private async Task<ChartSite.BgmLayer[]> BgmLayers(Manifest export, Dictionary<string, AcbCues.Cue> acb, AcbCues.Cue cue, CancellationToken token)
    {
        var audio = export.Files.Where(f => f.MediaType == "audio/mp4").ToArray();
        var ids = acb.Values.SelectMany(c => c.Layers).Select(l => l.AwbId).Distinct().Order().ToList();
        Require(audio.Length == ids.Count, $"{export.Key}: {audio.Length} audio files for {ids.Count} waveforms");
        var layers = new List<ChartSite.BgmLayer>();
        foreach (var layer in cue.Layers)
        {
            var file = audio[ids.IndexOf(layer.AwbId)];
            var data = await ReadBlob(file, token);
            var (samples, rate, channels) = await DecodedLength(data, token);
            layers.Add(new(data, samples, rate, channels, ChartSite.Mp4Priming(data)));
        }
        return [.. layers];
    }

    /// <summary>Sample frames, rate and channels of an m4a as a browser decodes it (edit list applied).</summary>
    private async Task<(long, int, int)> DecodedLength(byte[] m4a, CancellationToken token)
    {
        var directory = Path.Combine(Config.DataDir, "tmp", "chart-" + Guid.NewGuid().ToString("N")); Directory.CreateDirectory(directory);
        try
        {
            var input = Path.Combine(directory, "in.m4a"); var output = Path.Combine(directory, "out.wav");
            await File.WriteAllBytesAsync(input, m4a, token);
            await Processes.Run(Config.Ffmpeg, ["-nostdin", "-hide_banner", "-v", "error", "-y", "-i", input, "-c:a", "pcm_s16le", "-f", "wav", output], token);
            using var wav = File.OpenRead(output); using var reader = new BinaryReader(wav);
            Require(new string(reader.ReadChars(4)) == "RIFF", "Invalid WAV"); reader.ReadUInt32(); Require(new string(reader.ReadChars(4)) == "WAVE", "Invalid WAV");
            int channels = 0, rate = 0, align = 0;
            while (wav.Position + 8 <= wav.Length)
            {
                var id = new string(reader.ReadChars(4)); var size = reader.ReadUInt32();
                if (id == "fmt ") { reader.ReadUInt16(); channels = reader.ReadUInt16(); rate = (int)reader.ReadUInt32(); reader.ReadUInt32(); align = reader.ReadUInt16(); wav.Position += size - 14; }
                else if (id == "data") { Require(align > 0, "WAV format missing"); return (Math.Min(size, wav.Length - wav.Position) / align, rate, channels); }
                else wav.Position += size + (size & 1);
            }
            throw new InvalidDataException("WAV data missing");
        }
        finally { RemoveTree(directory); }
    }

    private async Task<byte[]> ReadBlob(PublishedFile file, CancellationToken token)
    {
        var bytes = await File.ReadAllBytesAsync(Blobs.PathFor(file.Sha256), token);
        Require(bytes.Length == file.Bytes && Convert.ToHexStringLower(SHA256.HashData(bytes)) == file.Sha256, $"{file.Label}: blob mismatch");
        return bytes;
    }

    static (int, int) PngSize(byte[] png)
    {
        Require(png.Length >= 24 && png.AsSpan(12, 4).SequenceEqual("IHDR"u8), "Invalid PNG");
        return ((int)System.Buffers.Binary.BinaryPrimitives.ReadUInt32BigEndian(png.AsSpan(16)), (int)System.Buffers.Binary.BinaryPrimitives.ReadUInt32BigEndian(png.AsSpan(20)));
    }

    /// <summary>The export of one key in the snapshot (an existing one, or a new one through the shared export work).</summary>
    private async Task<Manifest> ExportKey(Snapshot snapshot, Catalog catalog, string key, CancellationToken token)
    {
        var skip = ExportSelection.SkipReason(catalog, key);
        Require(skip == null, $"{key}: {skip}");
        var id = Crypto.Identity(snapshot.Id, key, Worker.ProfileFor(catalog.Target(key)));
        var manifest = Store.Get<Manifest>("export", id) ?? ServedUnchanged(snapshot, catalog, key, FallbackSnapshots(snapshot));
        if (manifest != null) return manifest;
        using var lease = await exportWork.Join(id, t => ExportOne(snapshot, catalog, key, id, t), token);
        return lease.Value;
    }

    private static Location[] CueSheetDependencies(Catalog catalog, string key)
    {
        var locations = ExportSelection.Dependencies(catalog, key);
        var raw = locations.Where(l => l.Provider == Catalog.Cri).ToArray();
        Require(raw.Length <= 1, "Ambiguous CRI dependencies");
        return raw.Length == 1 ? raw : locations;
    }

    private async Task<(byte[] Bytes, Source[] Sources)> ReadCueSheet(Snapshot snapshot, Catalog catalog, string key, CancellationToken token)
    {
        var target = catalog.Target(key); var locations = CueSheetDependencies(catalog, key);
        var inputBytes = locations.Sum(l => l.Options!.Size);
        Require(inputBytes <= Config.ExpandedBytes, "Dependency set budget");
        using var reservation = await Budget.ReserveAsync(inputBytes + Config.InputBytes + Config.ExpandedBytes, token);
        var leases = new List<SharedWork<Download>.Lease>(); var stage = Path.Combine(Config.DataDir, "tmp", "acb-" + Guid.NewGuid().ToString("N"));
        try
        {
            foreach (var location in locations) leases.Add(await downloadWork.Join(snapshot.Id + ":" + location.Id, ct => DownloadOne(snapshot, location, ct), token));
            Directory.CreateDirectory(stage); var output = Path.Combine(stage, "out");
            Artifact[] files;
            await workers.WaitAsync(token);
            try
            {
                if (updaterSession != null) Interlocked.Increment(ref updaterSession.Extractions);
                files = await Processes.Worker(new(Config.ForSnapshot(snapshot), target, leases.Select(l => l.Value.Input).ToArray(), output, Mode: "acb"), stage, token);
            }
            finally { workers.Release(); }
            Require(files.Length == 1 && files[0].Name == Path.GetFileName(files[0].Name), "Invalid cue sheet output");
            var bytes = await File.ReadAllBytesAsync(Path.Combine(output, files[0].Name), token);
            Require(bytes.LongLength == files[0].Bytes && Crypto.Sha256(bytes) == files[0].Sha256, "Cue sheet hash mismatch");
            return (bytes, leases.Select(l => new Source(l.Value.Input.Location, l.Value.Hash, l.Value.PlainHash)).ToArray());
        }
        finally
        {
            try { RemoveTree(stage); }
            finally { foreach (var lease in leases) await lease.DisposeAsync(); }
        }
    }
}

/// <summary>The master rows a chart needs (decoded MasterData tables, `_allData` rows).</summary>
public static class ChartMaster
{
    // Levels keep their master values (display levels such as 20.5 are not integers).
    public sealed record Chart(int MusicId, string Difficulty, long ScoreId, string ScoreFile, JsonNode? Level, JsonNode? DisplayLevel, long FullComboCount);
    public sealed record SongRows(JsonObject Music, int Band, string Sheet, string Cue, JsonObject SoundRow, string Jacket, string? Title, string?[] BandNames);

    static Dictionary<long, JsonObject> ById(Dictionary<string, JsonArray> master, string table) =>
        master[table].Select(r => r!.AsObject()).ToDictionary(r => ChartSite.Integer(r["_id"]));

    /// <summary>Every MasterLiveMusic x difficulty with a MasterLiveMusicScore row, in music id order (nnnotes web.all_pairs).</summary>
    public static List<Chart> Charts(Dictionary<string, JsonArray> master) => Charts(master, strict: false);

    internal static List<Chart> Charts(Dictionary<string, JsonArray> master, bool strict)
    {
        var scores = ById(master, "MasterLiveMusicScore"); var output = new List<Chart>();
        var seen = new HashSet<long>();
        foreach (var music in master["MasterLiveMusic"].Select(r => r!.AsObject()).OrderBy(r => ChartSite.Integer(r["_id"])))
        {
            var id = ChartSite.Integer(music["_id"]);
            if (strict) Require(id is > 0 and <= int.MaxValue && seen.Add(id), $"Invalid or duplicate MasterLiveMusic {id}");
            foreach (var difficulty in ChartScore.Difficulties)
            {
                if (music[$"_{difficulty}ID"] is not { } scoreId) continue;
                if (scoreId.GetValueKind() != System.Text.Json.JsonValueKind.Number || !scores.TryGetValue(ChartSite.Integer(scoreId), out var score))
                {
                    // A null or zero binding means that the song has no such difficulty. A dangling binding is different.
                    if (strict) Require(ChartSite.Integer(scoreId) == 0, $"{id}_{difficulty}: missing MasterLiveMusicScore {scoreId}");
                    continue;
                }
                var file = (string)score["_musicScoreTextFileName"]!;
                if (strict) Require(!string.IsNullOrWhiteSpace(file), $"{id}_{difficulty}: missing score file");
                output.Add(new((int)id, difficulty, ChartSite.Integer(score["_id"]), file,
                    score["_musicScoreLevel"]?.DeepClone(), score["_musicScoreDisplayLevel"]?.DeepClone(), ChartSite.Integer(score["_fullComboCount"])));
            }
        }
        return output;
    }

    /// <summary>
    /// The site's charts from several servers' master data, in music id and difficulty order: each chart is taken from the
    /// first source that has it (index into <paramref name="sources"/>) and lists every source region that has it.
    /// </summary>
    public static List<(int Source, Chart Chart, string[] Regions)> Merge(IReadOnlyList<(string Region, List<Chart> Charts)> sources)
    {
        var owners = new Dictionary<string, (int Source, Chart Chart, List<string> Regions)>(StringComparer.Ordinal);
        for (var i = 0; i < sources.Count; i++)
            foreach (var chart in sources[i].Charts)
            {
                if (owners.TryGetValue(ChartSite.ChartId(chart.MusicId, chart.Difficulty), out var owner)) owner.Regions.Add(sources[i].Region);
                else owners[ChartSite.ChartId(chart.MusicId, chart.Difficulty)] = (i, chart, [sources[i].Region]);
            }
        return [.. owners.Values.OrderBy(o => o.Chart.MusicId).ThenBy(o => Array.IndexOf(ChartScore.Difficulties, o.Chart.Difficulty))
            .Select(o => (o.Source, o.Chart, o.Regions.ToArray()))];
    }

    /// <summary>
    /// A song's rows. The stage band is that of the first vocal character (nnnotes live.resolve_band default). Texts
    /// missing in the locale (a song only one server has, untranslated) fall back to Japanese.
    /// </summary>
    public static SongRows Song(Dictionary<string, JsonArray> master, int musicId, string locale)
    {
        var music = ById(master, "MasterLiveMusic").GetValueOrDefault(musicId) ?? throw new InvalidDataException($"MasterLiveMusic {musicId} missing");
        var vocals = music["_vocalCharacterIDs"]?.AsArray() ?? [];
        Require(vocals.Count > 0, $"music {musicId}: no vocal character, no stage band");
        var character = ById(master, "MasterCharacter").GetValueOrDefault(ChartSite.Integer(vocals[0])) ?? throw new InvalidDataException($"MasterCharacter {vocals[0]} missing");
        var sound = ById(master, "MasterSound").GetValueOrDefault(ChartSite.Integer(music["_musicSoundID"])) ?? throw new InvalidDataException($"MasterSound {music["_musicSoundID"]} missing");
        Require(!(bool)(sound["_isRandomPitch"] ?? false), $"sound {sound["_id"]}: random pitch");
        var sheet = ById(master, "MasterSoundCueSheet").GetValueOrDefault(ChartSite.Integer(sound["_soundCueSheetID"])) ?? throw new InvalidDataException($"MasterSoundCueSheet {sound["_soundCueSheetID"]} missing");
        var column = locale switch { "zh-Hans" => "_simplifiedChinese", "ja" => "_japanese", "en" => "_english", "ko" => "_korean", _ => "_traditionalChinese" };
        var texts = master["MasterText"].Select(r => r!.AsObject()).GroupBy(r => (string)r["_id"]!).ToDictionary(g => g.Key, g => g.First());
        string? Text(JsonNode? id) => id is null || !texts.TryGetValue((string)id!, out var row) ? null
            : (string?)row[column] is { Length: > 0 } text ? text : (string?)row["_japanese"];
        var bands = ById(master, "MasterBand");
        var names = (music["_bandIDs"]?.AsArray() ?? []).Select(b => bands.TryGetValue(ChartSite.Integer(b), out var band) ? Text(band["_nameTextID"]) : null).ToArray();
        return new(music, (int)ChartSite.Integer(character["_bandID"]), (string)sheet["_cueSheetName"]!, (string)sound["_cueName"]!, sound,
            (string)music["_jacketAssetName"]!, Text(music["_titleTextID"]), names);
    }
}
