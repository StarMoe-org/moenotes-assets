using MoenotesAssets;
using Xunit;

namespace MoenotesAssets.Tests;

public sealed class ProcessesTests
{
    [Fact]
    public void GuardLimitClassifierMatchesOnlyResourceGuardFailures()
    {
        Assert.True(Processes.IsWorkerGuardLimit(new InvalidDataException("Worker memory/disk limit exceeded or parent exited [cause=memory]")));
        Assert.False(Processes.IsWorkerGuardLimit(new InvalidDataException("Story 10014 AAC artifact hash mismatch")));
        Assert.False(Processes.IsWorkerGuardLimit(new InvalidDataException("HCA CRC mismatch")));
        Assert.False(Processes.IsWorkerGuardLimit(new IOException("Worker memory/disk limit exceeded")));
        Assert.False(Processes.IsWorkerGuardLimit(new OperationCanceledException()));
    }

    [Fact]
    public void PeakMemoryFailureChecksProcessPeakAgainstWorkerLimit()
    {
        var target = new Location(1, "test", "Assets/test", "provider", "type", [], null);
        var job = new WorkerJob(new Config { CdnRoot = "https://example.com", WorkerMemoryBytes = 1 },
            target, [], Path.Combine(Path.GetTempPath(), "peak-memory-guard-test"));
        var failure = WorkerGuard.PeakMemoryFailure(job);
        Assert.NotNull(failure);
        Assert.StartsWith("Worker memory/disk limit", failure);
        Assert.Contains("cause=peak_memory", failure);

        var generous = job with { Config = job.Config with { WorkerMemoryBytes = long.MaxValue } };
        Assert.Null(WorkerGuard.PeakMemoryFailure(generous));
    }

    [Fact]
    public async Task GuardLimitRetryCleansPartialOutputsBetweenAttemptsAndSucceeds()
    {
        using var temp = new TempDirectory();
        var stage = temp.Path;
        var output = Path.Combine(stage, "out");
        var calls = 0;
        var result = await Processes.WithWorkerGuardRetry(stage, output, _ =>
        {
            calls++;
            if (calls < 3)
            {
                Directory.CreateDirectory(output);
                File.WriteAllBytes(Path.Combine(output, $"partial-{calls}.m4a"), [1, 2, 3]);
                File.WriteAllBytes(Path.Combine(stage, $"unpacked-{calls}.bundle"), [1, 2, 3]);
                File.WriteAllBytes(Path.Combine(stage, $"wave-{calls}.wav"), [1, 2, 3]);
                File.WriteAllText(Path.Combine(stage, "job.json.result.json"), "{stale");
                return Task.FromException<Artifact[]>(new InvalidDataException("Worker memory/disk limit exceeded or parent exited [cause=memory]"));
            }
            Assert.False(File.Exists(Path.Combine(output, "partial-1.m4a")));
            Assert.False(File.Exists(Path.Combine(output, "partial-2.m4a")));
            Assert.False(File.Exists(Path.Combine(stage, "unpacked-1.bundle")));
            Assert.False(File.Exists(Path.Combine(stage, "unpacked-2.bundle")));
            Assert.False(File.Exists(Path.Combine(stage, "wave-1.wav")));
            Assert.False(File.Exists(Path.Combine(stage, "job.json.result.json")));
            return Task.FromResult(Array.Empty<Artifact>());
        }, CancellationToken.None, TimeSpan.Zero);

        Assert.Equal(3, calls);
        Assert.Empty(result);
    }

    [Fact]
    public async Task GuardLimitRetryNeverRetriesIntegrityOrFormatErrors()
    {
        using var temp = new TempDirectory();
        var calls = 0;
        var error = await Assert.ThrowsAsync<InvalidDataException>(() => Processes.WithWorkerGuardRetry(temp.Path,
            Path.Combine(temp.Path, "out"), _ =>
            {
                calls++;
                return Task.FromException<int>(new InvalidDataException("AAC artifact digest mismatch"));
            }, CancellationToken.None, TimeSpan.Zero));
        Assert.Equal("AAC artifact digest mismatch", error.Message);
        Assert.Equal(1, calls);
    }

    [Fact]
    public async Task GuardLimitRetryIsBoundedAndHonorsCancellation()
    {
        using var temp = new TempDirectory();
        var calls = 0;
        var exhausted = await Assert.ThrowsAsync<InvalidDataException>(() => Processes.WithWorkerGuardRetry(temp.Path,
            Path.Combine(temp.Path, "out"), _ =>
            {
                calls++;
                return Task.FromException<int>(new InvalidDataException("Worker memory/disk limit exceeded or parent exited [cause=memory]"));
            }, CancellationToken.None, TimeSpan.Zero));
        Assert.StartsWith("Worker memory/disk limit", exhausted.Message);
        Assert.Equal(3, calls);

        using var cts = new CancellationTokenSource();
        calls = 0;
        await Assert.ThrowsAnyAsync<OperationCanceledException>(() => Processes.WithWorkerGuardRetry(temp.Path,
            Path.Combine(temp.Path, "out"), _ =>
            {
                calls++;
                cts.CancelAfter(TimeSpan.FromMilliseconds(50));
                return Task.FromException<int>(new InvalidDataException("Worker memory/disk limit exceeded or parent exited [cause=memory]"));
            }, cts.Token, TimeSpan.FromSeconds(30)));
        Assert.Equal(1, calls);
    }
}
