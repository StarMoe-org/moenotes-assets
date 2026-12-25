using System.Collections.Concurrent;
using System.Security.Cryptography;
using System.Text;
using System.Text.Json.Nodes;
using Xunit;
using static MoenotesAssets.AssetService;

namespace MoenotesAssets.Tests;

public sealed class StoryPerformanceTests
{
    private const string ClassIdentity = "class-data-identity-a";
    private const string CdnRoot = "https://cdn.example.invalid/root";

    private static Config TestConfig(ulong criKey = 8594927479, int workers = 8) =>
        new() { DataDir = Path.GetTempPath(), CdnRoot = CdnRoot, CriKey = criKey, Workers = workers };

    private static ApkData TestApkData(string sha256, Dictionary<string, ApkData.StoryRuntimeEntry>? storyRuntime = null) => new()
    {
        Sha256 = sha256,
        UnityVersion = "6000.3.12f1",
        ScriptFile = "scripts.dat",
        Scripts = new(),
        Resources = new PyObject(),
        RuntimeSettings = new PyObject(),
        Shaders = new(),
        StoryRuntime = storyRuntime ?? new Dictionary<string, ApkData.StoryRuntimeEntry>(StringComparer.Ordinal)
    };

    private static PlayerApk TestApk(char fill = 'a', Dictionary<string, ApkData.StoryRuntimeEntry>? storyRuntime = null)
    {
        var sha = new string(fill, 64);
        return new PlayerApk("/tmp/apk-" + fill, sha, TestApkData(sha, storyRuntime));
    }

    private static Snapshot MakeSnapshot(string id, string region = "tw", string locale = "zh-Hant", string cdnRoot = CdnRoot, string? bundleRoot = null) =>
        new(id, "content-" + id, region, locale, "main", cdnRoot, "remote-hash", 1,
            bundleRoot == null ? null : new JpAssetSource("jp", "Android", "1.0.0", new string('a', 32),
                bundleRoot + "/catalog_main.bin", bundleRoot, "https://api.bang-dream-on.jp", "1.0.0"));

    private static ChartSource MakeSource(Snapshot snapshot, Catalog? catalog = null) =>
        new(snapshot.Region, snapshot, catalog ?? new Catalog(), new Dictionary<string, JsonArray>(StringComparer.Ordinal));

    private static Location Bundle(uint id, string internalId = "https://cdn.example.invalid/b1.bundle",
        string hash = "0123456789abcdef0123456789abcdef", uint crc = 12345, long size = 4096) =>
        new(id, "bundle/" + id, internalId, Catalog.Plain, "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource",
            [], new BundleOptions(hash, "b1.bundle", crc, size));

    private static Location Target(string internalId = "Assets/stage/stage1", string type = "UnityEngine.GameObject") =>
        new(1, "target-key", internalId, "UnityEngine.ResourceManagement.ResourceProviders.BundledAssetProvider", type, [10], null);

    private static AdvStory.Resource Res(string kind = "stage", string address = "Adv/Stage/stage1", bool present = true) =>
        new(kind, address, present);

    private static PlayerStoryResourceExport SampleExport(AdvStory.Resource resource, string tag = "ok") =>
        new(resource, [new PlayerStoryArtifact(
            new Artifact("asset.json", tag, "application/json", tag.Length, Convert.ToHexStringLower(SHA256.HashData(Encoding.UTF8.GetBytes(tag))), null),
            Encoding.UTF8.GetBytes(tag))]);

    private static Dictionary<string, JsonArray> StoryMaster() => new()
    {
        ["MasterCharacterCostume"] = new JsonArray(),
        ["MasterCharacter"] = new JsonArray(),
        ["MasterText"] = new JsonArray(),
        ["MasterAdvChat"] = new JsonArray()
    };

    [Fact]
    public void L1KeyMatchesAcrossSnapshotsOfSameDownloadSourceWithContentBoundBundles()
    {
        var config = TestConfig();
        var apk = TestApk();
        var resource = Res("stage", "Adv/Stage/common");
        var target = Target();
        // Different snapshot ids, locales and even catalog location ids/keys, but content-bound bundle identity matches.
        var hant = MakeSource(MakeSnapshot("tw-hant", "tw", "zh-Hant"));
        var hans = MakeSource(MakeSnapshot("tw-hans", "tw", "zh-Hans"));
        var hantLocations = new[] { Bundle(101, "https://cdn.example.invalid/b1.bundle"), Bundle(102, "https://cdn.example.invalid/b2.bundle") };
        var hansLocations = new[] { Bundle(501, "https://cdn.example.invalid/b2.bundle"), Bundle(502, "https://cdn.example.invalid/b1.bundle") };

        var keyHant = StoryResourceL1Key(config, ClassIdentity, hant, resource, target, hantLocations, apk);
        var keyHans = StoryResourceL1Key(config, ClassIdentity, hans, resource, target, hansLocations, apk);
        Assert.Equal(keyHant, keyHans);
        Assert.Equal(64, keyHant.Length);
    }

    [Fact]
    public void L1KeySeparatesDifferentDownloadSources()
    {
        var config = TestConfig();
        var apk = TestApk();
        var resource = Res();
        var target = Target();
        var locations = new[] { Bundle(10) };
        var baseline = StoryResourceL1Key(config, ClassIdentity, MakeSource(MakeSnapshot("s1", "tw", "zh-Hant")), resource, target, locations, apk);

        Assert.NotEqual(baseline, StoryResourceL1Key(config, ClassIdentity,
            MakeSource(MakeSnapshot("s2", "en", "en")), resource, target, locations, apk)); // Region
        Assert.NotEqual(baseline, StoryResourceL1Key(config, ClassIdentity,
            MakeSource(MakeSnapshot("s3", "tw", "zh-Hant", cdnRoot: "https://other-cdn.example.invalid/root")), resource, target, locations, apk)); // CdnRoot
        // JP Addressables bundle root changes where placeholder paths resolve to.
        var jpBase = MakeSource(MakeSnapshot("jp1", "jp", "ja", bundleRoot: "https://jp-cdn.example.invalid/asset/1/Android/aaa"));
        var jpOtherRoot = MakeSource(MakeSnapshot("jp2", "jp", "ja", bundleRoot: "https://jp-cdn.example.invalid/asset/2/Android/bbb"));
        var jpL1Base = StoryResourceL1Key(config, ClassIdentity, jpBase, resource, target, locations, apk);
        Assert.NotEqual(jpL1Base, StoryResourceL1Key(config, ClassIdentity, jpOtherRoot, resource, target, locations, apk)); // BundleRoot
        Assert.NotEqual(baseline, jpL1Base);
    }

    [Fact]
    public void L1KeyFallsBackToSnapshotAndLocationIdWithoutContentBoundCandidate()
    {
        var config = TestConfig();
        var apk = TestApk();
        var resource = Res();
        var target = Target();
        var sourceA = MakeSource(MakeSnapshot("snapshot-a", "tw", "zh-Hant"));
        var sourceB = MakeSource(MakeSnapshot("snapshot-b", "tw", "zh-Hant"));

        // All-zero catalog hash: BundleIdentity.Candidate returns null, so identity is not content-bound.
        var zeroHash = new[] { Bundle(10, hash: new string('0', 32)) };
        Assert.Null(BundleIdentity.Candidate(zeroHash[0]));
        Assert.NotEqual(
            StoryResourceL1Key(config, ClassIdentity, sourceA, resource, target, zeroHash, apk),
            StoryResourceL1Key(config, ClassIdentity, sourceB, resource, target, zeroHash, apk));

        // Empty hash also lacks a candidate; even without Options it falls back deterministically.
        var emptyHash = new[] { Bundle(10, hash: "") };
        Assert.NotEqual(
            StoryResourceL1Key(config, ClassIdentity, sourceA, resource, target, emptyHash, apk),
            StoryResourceL1Key(config, ClassIdentity, sourceB, resource, target, emptyHash, apk));
        var noOptions = new[] { Bundle(10) with { Options = null } };
        Assert.NotEqual(
            StoryResourceL1Key(config, ClassIdentity, sourceA, resource, target, noOptions, apk),
            StoryResourceL1Key(config, ClassIdentity, sourceB, resource, target, noOptions, apk));

        // Within the SAME snapshot the fallback key remains deterministic.
        Assert.Equal(
            StoryResourceL1Key(config, ClassIdentity, sourceA, resource, target, zeroHash, apk),
            StoryResourceL1Key(config, ClassIdentity, sourceA, resource, target, zeroHash, apk));
    }

    [Fact]
    public void L1KeySeparatesConversionInputs()
    {
        var config = TestConfig();
        var apk = TestApk('a');
        var source = MakeSource(MakeSnapshot("s1", "tw", "zh-Hant"));
        var resource = Res("stage", "Adv/Stage/stage1");
        var target = Target();
        var locations = new[] { Bundle(10) };
        var baseline = StoryResourceL1Key(config, ClassIdentity, source, resource, target, locations, apk);

        Assert.NotEqual(baseline, StoryResourceL1Key(TestConfig(criKey: config.CriKey + 1), ClassIdentity, source, resource, target, locations, apk));
        // Region-specific CriKey from Config.ForSnapshot is respected too.
        var regionCriA = config with { Regions = [new RegionSettings("tw", CdnRoot, CriKey: 111)] };
        var regionCriB = config with { Regions = [new RegionSettings("tw", CdnRoot, CriKey: 222)] };
        Assert.NotEqual(StoryResourceL1Key(regionCriA, ClassIdentity, source, resource, target, locations, apk),
            StoryResourceL1Key(regionCriB, ClassIdentity, source, resource, target, locations, apk));

        Assert.NotEqual(baseline, StoryResourceL1Key(config, ClassIdentity, source, resource, target, locations, TestApk('b')));
        Assert.NotEqual(baseline, StoryResourceL1Key(config, ClassIdentity, source, resource, Target("Assets/other/stage1"), locations, apk));
        Assert.NotEqual(baseline, StoryResourceL1Key(config, ClassIdentity, source, Res("prefab", "Adv/Stage/stage1"), target, locations, apk));
        Assert.NotEqual(baseline, StoryResourceL1Key(config, "other-class-data", source, resource, target, locations, apk));
        Assert.NotEqual(baseline, StoryResourceL1Key(config, ClassIdentity, source, resource, target,
            [Bundle(10, hash: "1123456789abcdef0123456789abcdef")], apk));
    }

    [Fact]
    public void AudioAndVideoKeysIgnoreApkSha256WhileSceneKeysBindIt()
    {
        var config = TestConfig();
        var source = MakeSource(MakeSnapshot("s1", "tw", "zh-Hant"));
        var target = Target();
        var locations = new[] { Bundle(10) };
        var hashes = new[] { "plain-b", "plain-a" };

        foreach (var kind in new[] { "audio", "video" })
        {
            var resource = Res(kind, kind == "audio" ? "Cri/Sound/bgm" : "Movie/test.mp4");
            Assert.Equal(StoryResourceL1Key(config, ClassIdentity, source, resource, target, locations, TestApk('a')),
                StoryResourceL1Key(config, ClassIdentity, source, resource, target, locations, TestApk('b')));
            Assert.Equal(StoryResourceL2Key(config, ClassIdentity, source.Snapshot, resource, target, hashes, TestApk('a')),
                StoryResourceL2Key(config, ClassIdentity, source.Snapshot, resource, target, hashes, TestApk('b')));
        }

        foreach (var kind in new[] { "stage", "prefab", "frame", "talkwindow", "chatwindow", "runtime-prefab" })
        {
            var resource = Res(kind, "Adv/Asset/common");
            Assert.NotEqual(StoryResourceL1Key(config, ClassIdentity, source, resource, target, locations, TestApk('a')),
                StoryResourceL1Key(config, ClassIdentity, source, resource, target, locations, TestApk('b')));
            Assert.NotEqual(StoryResourceL2Key(config, ClassIdentity, source.Snapshot, resource, target, hashes, TestApk('a')),
                StoryResourceL2Key(config, ClassIdentity, source.Snapshot, resource, target, hashes, TestApk('b')));
        }
    }

    [Fact]
    public void L2KeyMatchesAcrossRegionsAndCdnRootsForSameDecryptedHashesInAnyOrder()
    {
        var config = TestConfig();
        var apk = TestApk('a');
        var resource = Res("stage", "Adv/Stage/shared");
        var target = Target();
        var tw = MakeSource(MakeSnapshot("tw-snap", "tw", "zh-Hant", "https://tw-cdn.example.invalid"));
        var en = MakeSource(MakeSnapshot("en-snap", "en", "en", "https://en-cdn.example.invalid"));
        var jp = MakeSource(MakeSnapshot("jp-snap", "jp", "ja", "https://jp-cdn.example.invalid", "https://jp-cdn.example.invalid/asset/1/Android/abc"));

        var twKey = StoryResourceL2Key(config, ClassIdentity, tw.Snapshot, resource, target, ["hash-b", "hash-a", "hash-c"], apk);
        var enKey = StoryResourceL2Key(config, ClassIdentity, en.Snapshot, resource, target, ["hash-c", "hash-a", "hash-b"], apk);
        var jpKey = StoryResourceL2Key(config, ClassIdentity, jp.Snapshot, resource, target, ["hash-a", "hash-c", "hash-b"], apk);
        Assert.Equal(twKey, enKey);
        Assert.Equal(twKey, jpKey);
        // L1 keys for those same regions are intentionally different (download verification is per source).
        Assert.NotEqual(StoryResourceL1Key(config, ClassIdentity, tw, resource, target, [Bundle(10)], apk),
            StoryResourceL1Key(config, ClassIdentity, en, resource, target, [Bundle(10)], apk));
    }

    [Fact]
    public void CriL2KeyNormalizesRegionalTargetPathsWhileUnityTargetsSeparateOnTarget()
    {
        var config = TestConfig();
        var apk = TestApk('a');
        var resource = Res("audio", "Cri/Sound/bgm_shared");
        var hashes = new[] { "plain-acb-hash" };
        var criLocation = Bundle(10, "https://cdn.example.invalid/bgm_shared.awb") with { Provider = Catalog.Cri };

        Location CriTarget(string internalId, string resourceType = "CriWare.Assets.CriSoundAsset") =>
            new(1, resource.Address, internalId, Catalog.Cri, resourceType, [10], null);

        var twTarget = CriTarget("https://tw-cdn.example.invalid/asset/Android/bgm_shared");
        var enTarget = CriTarget("https://en-cdn.example.invalid/asset/Android/bgm_shared");
        var jpTarget = CriTarget("{Fwk.Resource.RemoteAssetDir}/asset/Android/bgm_shared", "UnityEngine.TextAsset");
        Assert.True(IsCriStoryResource(resource, twTarget, [criLocation]));
        Assert.True(IsCriStoryResource(resource, enTarget, [criLocation]));
        Assert.True(IsCriStoryResource(resource, jpTarget, [criLocation])); // target.Provider == Catalog.Cri

        var twKey = StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("tw-a", "tw", "zh-Hant"), resource, twTarget, hashes, apk,
            IsCriStoryResource(resource, twTarget, [criLocation]));
        var enKey = StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("en-a", "en", "en"), resource, enTarget, hashes, apk,
            IsCriStoryResource(resource, enTarget, [criLocation]));
        var jpKey = StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("jp-a", "jp", "ja"), resource, jpTarget, hashes, apk,
            IsCriStoryResource(resource, jpTarget, [criLocation]));
        Assert.Equal(twKey, enKey);
        Assert.Equal(twKey, jpKey);

        // CRI keys still bind CriKey and decrypted PlainHash.
        Assert.NotEqual(twKey, StoryResourceL2Key(TestConfig(criKey: config.CriKey + 1), ClassIdentity, MakeSnapshot("tw-a", "tw"),
            resource, twTarget, hashes, apk, cri: true));
        Assert.NotEqual(twKey, StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("tw-a", "tw"),
            resource, twTarget, ["different-plain-hash"], apk, cri: true));

        // Non-CRI Unity targets keep separating on target.Internal and target.ResourceType.
        var unityA = Target("Assets/Audio/a.bytes", "UnityEngine.TextAsset");
        var unityB = Target("Assets/Audio/b.bytes", "UnityEngine.TextAsset");
        Assert.False(IsCriStoryResource(resource, unityA, [criLocation]));
        var unityAKey = StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("tw-a", "tw"), resource, unityA, hashes, apk,
            IsCriStoryResource(resource, unityA, [criLocation]));
        Assert.NotEqual(unityAKey, StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("en-a", "en"), resource, unityB, hashes, apk,
            IsCriStoryResource(resource, unityB, [criLocation])));
        Assert.NotEqual(unityAKey, StoryResourceL2Key(config, ClassIdentity, MakeSnapshot("tw-a", "tw"),
            resource, Target("Assets/Audio/a.bytes", "UnityEngine.MonoBehaviour"), hashes, apk, cri: false));

        // Without a single CRI bundle location the worker cannot use the direct CRI branch.
        Assert.False(IsCriStoryResource(resource, twTarget, [criLocation, Bundle(11)]));
        Assert.False(IsCriStoryResource(resource, twTarget, [Bundle(10)])); // non-CRI location provider
    }

    [Fact]
    public void L2KeySeparatesHashesCriKeyTargetAndSceneApk()
    {
        var config = TestConfig();
        var apk = TestApk('a');
        var snapshot = MakeSnapshot("tw-snap", "tw", "zh-Hant");
        var resource = Res("stage", "Adv/Stage/stage1");
        var target = Target();
        var baseline = StoryResourceL2Key(config, ClassIdentity, snapshot, resource, target, ["hash-a", "hash-b"], apk);

        Assert.NotEqual(baseline, StoryResourceL2Key(config, ClassIdentity, snapshot, resource, target, ["hash-a", "hash-c"], apk));
        Assert.NotEqual(baseline, StoryResourceL2Key(config, ClassIdentity, snapshot, resource, target, ["hash-a"], apk));
        Assert.NotEqual(baseline, StoryResourceL2Key(TestConfig(criKey: config.CriKey + 5), ClassIdentity, snapshot, resource, target, ["hash-a", "hash-b"], apk));
        Assert.NotEqual(baseline, StoryResourceL2Key(config, ClassIdentity, snapshot, resource, Target("Assets/other/internal"), ["hash-a", "hash-b"], apk));
        Assert.NotEqual(baseline, StoryResourceL2Key(config, ClassIdentity, snapshot, resource, target, ["hash-a", "hash-b"], TestApk('c')));
        Assert.NotEqual(baseline, StoryResourceL2Key(config, "different-class-data", snapshot, resource, target, ["hash-a", "hash-b"], apk));
        Assert.NotEqual(baseline, StoryResourceL2Key(config, ClassIdentity, snapshot, resource, Target(type: "UnityEngine.TextAsset"), ["hash-a", "hash-b"], apk));
    }

    [Fact]
    public async Task CacheCoalescesConcurrentL1CallersIntoOneFactoryRun()
    {
        var cache = new StoryResourceCache();
        const int callers = 32;
        var factoryCalls = 0;
        var expected = SampleExport(Res());
        var gate = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<PlayerStoryResourceExport> Factory()
        {
            Interlocked.Increment(ref factoryCalls);
            await Task.Delay(50);
            return expected;
        }

        var tasks = Enumerable.Range(0, callers)
            .Select(_ => Task.Run(async () => { await gate.Task; return await cache.GetL1Async("l1-shared", Factory); }))
            .ToArray();
        gate.SetResult();
        var results = await Task.WhenAll(tasks);

        Assert.Equal(1, Volatile.Read(ref factoryCalls));
        Assert.All(results, result => Assert.Same(expected, result));
        Assert.Equal(callers - 1, cache.L1Hits);
        Assert.Equal(0, cache.L2Hits);
        Assert.Equal(1, cache.Misses);
        Assert.Equal(callers, cache.Total);
    }

    [Fact]
    public async Task CacheCoalescesConcurrentL2CallersAndTracksMissesAndHits()
    {
        var cache = new StoryResourceCache();
        const int callers = 24;
        var factoryCalls = 0;
        var expected = SampleExport(Res("audio", "Cri/Sound/bgm"), "shared-audio");
        var gate = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        async Task<PlayerStoryResourceExport> Factory()
        {
            Interlocked.Increment(ref factoryCalls);
            await Task.Delay(40);
            return expected;
        }

        var tasks = Enumerable.Range(0, callers)
            .Select(_ => Task.Run(async () => { await gate.Task; return await cache.GetL2Async("l2-shared", Factory); }))
            .ToArray();
        gate.SetResult();
        var results = await Task.WhenAll(tasks);

        Assert.Equal(1, Volatile.Read(ref factoryCalls));
        Assert.All(results, result => Assert.Same(expected, result));
        Assert.Equal(callers - 1, cache.L2Hits);
        Assert.Equal(0, cache.L1Hits);
        Assert.Equal(0, cache.Misses);
    }

    [Fact]
    public async Task TwoLevelCacheHitsSkipExpectedDownloadAndWorkerStages()
    {
        var cache = new StoryResourceCache();
        var downloads = 0;
        var workers = 0;

        Task<PlayerStoryResourceExport> SimulateExport(string l1Key, string l2Key) =>
            cache.GetL1Async(l1Key, async () =>
            {
                Interlocked.Increment(ref downloads);
                await Task.Delay(15); // simulated CDN download
                return await cache.GetL2Async(l2Key, async () =>
                {
                    Interlocked.Increment(ref workers);
                    await Task.Delay(25); // simulated worker + video transcode
                    return SampleExport(Res(), l2Key);
                });
            });

        // tw-Hant & tw-Hans share L1; en shares L2 with tw; kr has its own bytes (misses L2).
        var results = await Task.WhenAll(
            SimulateExport("l1-tw", "l2-common"),
            SimulateExport("l1-tw", "l2-common"),
            SimulateExport("l1-en", "l2-common"),
            SimulateExport("l1-kr", "l2-kr"));

        Assert.Equal(3, Volatile.Read(ref downloads)); // 3 L1 misses downloaded, 1 L1 hit skipped download entirely
        Assert.Equal(2, Volatile.Read(ref workers)); // 2 L2 misses converted, 1 L2 hit skipped worker
        Assert.Equal(1, cache.L1Hits);
        Assert.Equal(1, cache.L2Hits);
        Assert.Equal(3, cache.Misses); // misses == L1 misses == downloads; worker conversions = misses - l2_hits
        Assert.Equal(4, cache.Total);
        Assert.Equal(results[0].Artifacts[0].Bytes, results[1].Artifacts[0].Bytes);
        Assert.Equal(results[0].Artifacts[0].Bytes, results[2].Artifacts[0].Bytes);
        Assert.NotEqual(results[0].Artifacts[0].Bytes, results[3].Artifacts[0].Bytes);
    }

    [Fact]
    public async Task FailedL1AndL2EntriesAreEvictedAndSubsequentCallsSucceed()
    {
        var cache = new StoryResourceCache();
        var l1Attempts = 0;
        var l2Attempts = 0;

        Task<PlayerStoryResourceExport> RunPipeline() =>
            cache.GetL1Async("l1-flaky", async () =>
            {
                Interlocked.Increment(ref l1Attempts);
                await Task.Delay(5);
                return await cache.GetL2Async("l2-flaky", async () =>
                {
                    var attempt = Interlocked.Increment(ref l2Attempts);
                    await Task.Delay(5);
                    if (attempt == 1) throw new InvalidDataException("transient worker crash");
                    return SampleExport(Res(), "recovered");
                });
            });

        await Assert.ThrowsAsync<InvalidDataException>(() => RunPipeline());
        Assert.Equal(1, l1Attempts);
        Assert.Equal(1, l2Attempts);

        // Both the failed L2 entry and its owning failed L1 entry must have been evicted.
        var recovered = await RunPipeline();
        Assert.Equal("recovered", recovered.Artifacts[0].Artifact.Label);
        Assert.Equal(2, l1Attempts);
        Assert.Equal(2, l2Attempts);

        // Direct L1 synchronous factory throw also evicts.
        var syncCalls = 0;
        Func<Task<PlayerStoryResourceExport>> SyncThrowing = () =>
        {
            syncCalls++;
            throw new InvalidDataException("synchronous setup failure");
        };
        await Assert.ThrowsAsync<InvalidDataException>(() => cache.GetL1Async("l1-sync-throw", SyncThrowing));
        await Assert.ThrowsAsync<InvalidDataException>(() => cache.GetL1Async("l1-sync-throw", SyncThrowing));
        Assert.Equal(2, syncCalls);
        var afterSync = await cache.GetL1Async("l1-sync-throw", () => Task.FromResult(SampleExport(Res(), "ok")));
        Assert.Equal("ok", afterSync.Artifacts[0].Artifact.Label);

        // Task-cancellation of the shared factory (not merely a waiter's token) evicts the entry as well.
        using var innerCancel = new CancellationTokenSource(20);
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => cache.GetL2Async("l2-cancel", async () =>
        {
            await Task.Delay(5000, innerCancel.Token);
            return SampleExport(Res());
        }));
        var afterCancel = await cache.GetL2Async("l2-cancel", () => Task.FromResult(SampleExport(Res(), "after-cancel")));
        Assert.Equal("after-cancel", afterCancel.Artifacts[0].Artifact.Label);
    }

    [Fact]
    public async Task CancelingOneWaiterDoesNotCancelSharedWorkOrBreakOtherWaiters()
    {
        var cache = new StoryResourceCache();
        using var buildCts = new CancellationTokenSource();
        using var firstWaiterCts = new CancellationTokenSource();
        var started = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var release = new TaskCompletionSource(TaskCreationOptions.RunContinuationsAsynchronously);
        var factoryCalls = 0;
        var expected = SampleExport(Res(), "shared-healthy");

        Task<PlayerStoryResourceExport> Factory()
        {
            Interlocked.Increment(ref factoryCalls);
            return Task.Run(async () =>
            {
                started.TrySetResult();
                await release.Task.WaitAsync(buildCts.Token); // shared work honors build's outer token only
                return expected;
            });
        }

        var waiter1 = cache.GetL1Async("l1-shared-token", Factory, firstWaiterCts.Token);
        var waiter2 = cache.GetL1Async("l1-shared-token", Factory, CancellationToken.None);
        await started.Task;
        firstWaiterCts.Cancel();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => waiter1);
        release.TrySetResult();
        var result2 = await waiter2;
        Assert.Same(expected, result2);
        Assert.Equal(1, Volatile.Read(ref factoryCalls));

        // Entry was never evicted because the underlying task itself stayed healthy.
        var waiter3 = await cache.GetL1Async("l1-shared-token", Factory, CancellationToken.None);
        Assert.Same(expected, waiter3);
        Assert.Equal(1, Volatile.Read(ref factoryCalls));
    }

    [Fact]
    public async Task EmbeddedApkResourcesUseEmbeddedExportWithoutNetwork()
    {
        var doc = Encoding.UTF8.GetBytes("{\"key\":\"EmbUI/Prefab/Talk\"}");
        var sha = Convert.ToHexStringLower(SHA256.HashData(doc));
        var key = "EmbUI/Prefab/Talk";
        var entry = new ApkData.StoryRuntimeEntry(key, "prefab.json", doc,
            [new ApkData.StoryRuntimeArtifact("prefab.json", "application/json", doc, sha)]);
        var apk = TestApk('a', new Dictionary<string, ApkData.StoryRuntimeEntry>(StringComparer.Ordinal) { [key] = entry });
        using var temp = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = temp.Path, CdnRoot = CdnRoot });
        var source = MakeSource(MakeSnapshot("tw-emb", "tw", "zh-Hant"));
        // Pass a live2d + embedded mix: live2d is skipped, embedded is served directly without catalog entries or network.
        var results = await service.ExportPlayerStoryResources(source,
            [new AdvStory.Resource("live2d", "Character/Live2D/g/m/model/m", true), new AdvStory.Resource("talkwindow", key, true)],
            apk, CancellationToken.None, new StoryResourceCache(), CancellationToken.None);
        var exported = Assert.Single(results);
        Assert.Equal(key, exported.Resource.Address);
        Assert.Equal(doc, Assert.Single(exported.Artifacts).Bytes);
    }

    [Fact]
    public async Task ParallelExportPlayerStoryResourcesPreservesOrderAndBoundsParallelism()
    {
        using var temp = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = temp.Path, CdnRoot = CdnRoot, Workers = 8 });
        var source = MakeSource(MakeSnapshot("tw-p", "tw", "zh-Hant"));
        var apk = TestApk();
        var inputs = new List<AdvStory.Resource>();
        for (var i = 0; i < 18; i++)
        {
            inputs.Add(Res("stage", $"Adv/Stage/stage_{i:D2}"));
            if (i % 3 == 0) inputs.Add(Res("live2d", $"Character/Live2D/g/m{i}/model/m{i}"));
        }
        var expected = inputs.Where(resource => resource.Kind != "live2d").ToArray();
        var inFlight = 0;
        var maxInFlight = 0;
        var calls = 0;
        var completionOrder = new ConcurrentQueue<int>();

        async Task<PlayerStoryResourceExport> ExportOne(AdvStory.Resource resource, CancellationToken ct)
        {
            Interlocked.Increment(ref calls);
            var current = Interlocked.Increment(ref inFlight);
            while (true)
            {
                var observed = Volatile.Read(ref maxInFlight);
                if (observed >= current || Interlocked.CompareExchange(ref maxInFlight, current, observed) == observed) break;
            }
            try
            {
                var index = int.Parse(resource.Address[^2..], System.Globalization.CultureInfo.InvariantCulture);
                // Earlier resources take longer so completion order is roughly reversed.
                await Task.Delay((20 - index) * 5, ct);
                completionOrder.Enqueue(index);
                return SampleExport(resource, $"export-{index:D2}");
            }
            finally { Interlocked.Decrement(ref inFlight); }
        }

        var exported = await service.ExportPlayerStoryResources(source, [.. inputs], apk, CancellationToken.None, exportOverride: ExportOne);

        Assert.Equal(expected.Length, exported.Length);
        Assert.Equal(expected.Length, Volatile.Read(ref calls));
        for (var i = 0; i < expected.Length; i++)
        {
            Assert.Equal(expected[i], exported[i].Resource);
            Assert.Equal($"export-{i:D2}", exported[i].Artifacts[0].Artifact.Label);
        }
        Assert.True(maxInFlight is >= 2 and <= 4, $"Expected bounded parallelism in [2,4], observed {maxInFlight}");
        Assert.NotEqual(Enumerable.Range(0, expected.Length), completionOrder.ToArray()); // completed out of order
    }

    [Fact]
    public async Task ExportPlayerStoryResourcesRespectsSingleWorkerBoundAndFailFastPresenceValidation()
    {
        using var temp = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = temp.Path, CdnRoot = CdnRoot, Workers = 1 });
        var source = MakeSource(MakeSnapshot("tw-single", "tw", "zh-Hant"));
        var apk = TestApk();
        var inFlight = 0;
        var maxInFlight = 0;
        var resources = Enumerable.Range(0, 5).Select(i => Res("audio", $"Cri/Sound/s{i}")).ToArray();
        var result = await service.ExportPlayerStoryResources(source, resources, apk, CancellationToken.None,
            exportOverride: async (resource, ct) =>
            {
                var current = Interlocked.Increment(ref inFlight);
                maxInFlight = Math.Max(maxInFlight, current);
                await Task.Delay(15, ct);
                Interlocked.Decrement(ref inFlight);
                return SampleExport(resource);
            });
        Assert.Equal(5, result.Length);
        Assert.Equal(1, maxInFlight);

        // Presence check runs for every resource (including live2d) before any export begins, in input order.
        var calls = 0;
        var invalid = new[]
        {
            Res("audio", "Cri/Sound/ok1"),
            Res("live2d", "Character/Live2D/g/first_missing/model/first_missing", present: false),
            Res("stage", "Adv/Stage/second_missing", present: false)
        };
        var error = await Assert.ThrowsAsync<InvalidDataException>(() => service.ExportPlayerStoryResources(source, invalid, apk,
            CancellationToken.None, exportOverride: (resource, _) =>
            {
                Interlocked.Increment(ref calls);
                return Task.FromResult(SampleExport(resource));
            }));
        Assert.Contains("Character/Live2D/g/first_missing/model/first_missing", error.Message);
        Assert.Equal(0, Volatile.Read(ref calls));
    }

    private static void AddModelToCatalog(Catalog catalog, string key, uint bundleId, uint targetId)
    {
        var bundle = new Location(bundleId, "bundle/" + bundleId, $"https://cdn.example.invalid/{bundleId}.bundle", Catalog.Plain,
            "UnityEngine.ResourceManagement.ResourceProviders.IAssetBundleResource", [],
            new BundleOptions("abcdef0123456789abcdef0123456789", $"{bundleId}.bundle", (uint)(bundleId * 7), 8192));
        var target = new Location(targetId, key, "Assets/" + key, "UnityEngine.ResourceManagement.ResourceProviders.BundledAssetProvider",
            "UnityEngine.MonoBehaviour", [bundleId], null);
        catalog.Keys[key] = [targetId];
        catalog.Locations[bundleId] = bundle;
        catalog.Locations[targetId] = target;
    }

    private static PlayerStoryDocument DocumentWithResources(ChartSource source, long advId, AdvStory.Resource[] resources)
    {
        var asset = $"episode{advId}";
        var key = $"Adv/Episode/{asset}/{asset}";
        var target = Target("Assets/" + asset, "UnityEngine.MonoBehaviour");
        var plan = new PlayerStoryPlan(source, advId, asset, key, target,
            new JsonObject { ["_id"] = advId, ["_advEpisodeAsset"] = asset }, null, [], new Dictionary<string, string>(), []);
        var episode = new AdvStory.Episode(advId, asset, [], new PyObject(), new PyObject(), new PyObject(), new PyObject(),
            resources, new PyObject(), null);
        return new PlayerStoryDocument(plan, episode);
    }

    [Fact]
    public async Task BuildProductionJpStoryModelsRunsInParallelAndKeepsAddressOrder()
    {
        using var temp = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = temp.Path, CdnRoot = CdnRoot, Workers = 4 });
        var jpCatalog = new Catalog();
        var enCatalog = new Catalog();
        var addresses = Enumerable.Range(1, 25).Reverse()
            .Select(i => $"Character/Live2D/grp/model_{i:D2}/model/model_{i:D2}").ToArray(); // unsorted input
        for (var i = 0; i < addresses.Length; i++) AddModelToCatalog(jpCatalog, addresses[i], 1000 + (uint)i, 2000 + (uint)i);
        const string enOnlyAddress = "Character/Live2D/grp/en_only/model/en_only";
        AddModelToCatalog(enCatalog, enOnlyAddress, 3000, 4000);

        var master = StoryMaster();
        var jpSource = new ChartSource("jp", MakeSnapshot("jp-ja", "jp", "ja"), jpCatalog, master);
        var enSource = new ChartSource("en", MakeSnapshot("en-en", "en", "en"), enCatalog, master);
        var documents = new List<PlayerStoryDocument>
        {
            DocumentWithResources(jpSource, 2, [Res("live2d", addresses[0]), Res("live2d", addresses[5]), Res("audio", "Cri/Sound/bgm")]),
            DocumentWithResources(enSource, 3, [Res("live2d", enOnlyAddress)]),
            DocumentWithResources(jpSource, 1, [.. addresses.Select(a => Res("live2d", a)), Res("live2d", addresses[0])])
        };

        var expectedAddresses = addresses.Distinct(StringComparer.Ordinal).Order(StringComparer.Ordinal).ToArray();
        var siteRoot = Path.Combine(temp.Path, "jp");
        var inFlight = 0;
        var maxInFlight = 0;
        var builtKeys = new ConcurrentQueue<string>();

        async Task FakeBuild(Snapshot snapshot, Catalog catalog, string id, string key, string inputs,
            string apkData, JsonObject? names, CancellationToken ct, string root)
        {
            Assert.Equal("jp", snapshot.Region);
            Assert.Equal(siteRoot, root);
            var current = Interlocked.Increment(ref inFlight);
            while (true)
            {
                var observed = Volatile.Read(ref maxInFlight);
                if (observed >= current || Interlocked.CompareExchange(ref maxInFlight, current, observed) == observed) break;
            }
            try
            {
                var position = Array.IndexOf(expectedAddresses, key);
                await Task.Delay((expectedAddresses.Length - position) * 3, ct);
                builtKeys.Enqueue(key);
                var payload = Encoding.UTF8.GetBytes("model-content-" + id);
                var sha = Convert.ToHexStringLower(SHA256.HashData(payload));
                var assetsDir = Path.Combine(root, "assets");
                Directory.CreateDirectory(assetsDir);
                await File.WriteAllBytesAsync(Path.Combine(assetsDir, sha + ".json"), payload, ct);
                var manifestDir = Path.Combine(root, ModelSite.ModelsDir);
                Directory.CreateDirectory(manifestDir);
                var manifest = new JsonObject
                {
                    ["format"] = ModelSite.Format,
                    ["id"] = id,
                    ["key"] = key,
                    ["model"] = new JsonObject { ["group"] = "story" },
                    ["files"] = new JsonObject
                    {
                        ["model.json"] = new JsonObject { ["asset"] = $"assets/{sha}.json", ["size"] = payload.Length }
                    },
                    ["builder"] = "test",
                    ["inputs"] = inputs
                };
                await File.WriteAllTextAsync(Path.Combine(manifestDir, id + ".json"), manifest.ToJsonString(), ct);
            }
            finally { Interlocked.Decrement(ref inFlight); }
        }

        var japan = TestApk('b');
        var models = await service.BuildProductionJpStoryModels(documents, japan, CancellationToken.None, FakeBuild, siteRoot);

        Assert.Equal(expectedAddresses.Length, models.Length);
        Assert.Equal(expectedAddresses, models.Select(model => model.Key).ToArray());
        Assert.Equal(expectedAddresses.Select(ModelSite.Id).ToArray(), models.Select(model => model.Id).ToArray());
        Assert.All(models, model =>
        {
            Assert.Equal(japan, model.Apk);
            Assert.Equal(["jp"], model.Regions);
            Assert.Equal("jp", model.Source.Region);
        });
        Assert.True(maxInFlight > 1, $"Expected parallel JP model builds, max in-flight was {maxInFlight}");
        Assert.NotEqual(expectedAddresses, builtKeys.ToArray()); // completed out of order
        Assert.DoesNotContain(enOnlyAddress, models.Select(model => model.Key));

        // ChartSite.WriteIndex ran after parallel completion: both index files exist and list all built manifests.
        Assert.True(File.Exists(Path.Combine(siteRoot, "charts.json")));
        Assert.True(File.Exists(Path.Combine(siteRoot, ModelSite.IndexFile)));
        Assert.Equal(expectedAddresses.Select(ModelSite.Id).Order(StringComparer.Ordinal).ToArray(), ModelSite.Ids(siteRoot));
    }

    [Fact]
    public async Task BuildProductionJpStoryModelsWrapsFailuresAndDoesNotWritePartialIndex()
    {
        using var temp = new TempDirectory();
        await using var service = new AssetService(new Config { DataDir = temp.Path, CdnRoot = CdnRoot, Workers = 2 });
        var catalog = new Catalog();
        var a = "Character/Live2D/grp/model_a/model/model_a";
        var b = "Character/Live2D/grp/model_b/model/model_b";
        AddModelToCatalog(catalog, a, 100, 200);
        AddModelToCatalog(catalog, b, 101, 201);
        var master = StoryMaster();
        var jpSource = new ChartSource("jp", MakeSnapshot("jp-ja-fail", "jp", "ja"), catalog, master);
        var documents = new[] { DocumentWithResources(jpSource, 9, [Res("live2d", b), Res("live2d", a)]) };
        var siteRoot = Path.Combine(temp.Path, "jp-fail");

        // Non-failing models ignore loop cancellation so model_b is the sole failing branch.
        Task FakeBuild(Snapshot snapshot, Catalog c, string id, string key, string inputs,
            string apkData, JsonObject? names, CancellationToken ct, string root) =>
            id == "model_b"
                ? Task.FromException(new InvalidDataException("synthetic model failure"))
                : Task.Delay(50);

        Exception? error = null;
        try { _ = await service.BuildProductionJpStoryModels(documents, TestApk('b'), CancellationToken.None, FakeBuild, siteRoot); }
        catch (Exception caught) { error = caught; }

        Assert.NotNull(error);
        Assert.Equal("SourceStageException", error.GetType().Name);
        Assert.Equal("player/jp/ja/model/model_b", error.Message);
        var inner = Assert.IsType<InvalidDataException>(error.InnerException);
        Assert.Equal("synthetic model failure", inner.Message);
        Assert.False(File.Exists(Path.Combine(siteRoot, ModelSite.IndexFile)), "Index must not be written on model failure");
    }
}
