using System.Diagnostics;
using System.Reflection;
namespace MoenotesAssets;

public static class Processes
{
    public static async Task<string> Run(string executable, IEnumerable<string> arguments, CancellationToken token, long outputLimit = 1 << 20, WorkerJob? limits = null)
    {
        var info = new ProcessStartInfo(executable) { UseShellExecute = false, CreateNoWindow = true, RedirectStandardOutput = true, RedirectStandardError = true, RedirectStandardInput = true };
        info.Environment.Remove("MOENOTES_JP_VERSION_BROKER_TOKEN");
        // Batch converter subprocesses do short-lived heavy allocations then exit: workstation GC avoids
        // per-core server GC heap/LOH segment retention inflating WorkingSet64 past worker_memory_bytes.
        if (limits != null) info.Environment["DOTNET_gcServer"] = "0";
        foreach (var argument in arguments) info.ArgumentList.Add(argument);
        using var process = Process.Start(info) ?? throw new IOException("Could not start process");
        using var guard = limits == null ? null : new WorkerGuard(limits, process);
        process.StandardInput.Close();
        using var registration = token.Register(() => { try { process.Kill(true); } catch (InvalidOperationException) { } });
        var stdout = Read(process.StandardOutput, outputLimit, process);
        var stderr = Read(process.StandardError, outputLimit, process);
        await process.WaitForExitAsync(CancellationToken.None);
        var results = await Task.WhenAll(stdout, stderr);
        token.ThrowIfCancellationRequested();
        Config.Require(guard?.Failure == null, guard?.Failure ?? "Worker limit exceeded");
        Config.Require(process.ExitCode == 0, $"{Path.GetFileName(executable)} failed: {results[1][..Math.Min(2000, results[1].Length)]}");
        return results[0];
    }
    private static async Task<string> Read(StreamReader reader, long limit, Process process)
    {
        var result = new System.Text.StringBuilder(); var buffer = new char[4096];
        int length;
        while ((length = await reader.ReadAsync(buffer)) > 0)
        {
            if (result.Length + length > limit)
            {
                try { process.Kill(true); } catch (InvalidOperationException) { }
                throw new InvalidDataException("Process output limit");
            }
            result.Append(buffer, 0, length);
        }
        return result.ToString();
    }
    public static async Task<Artifact[]> Worker(WorkerJob job, string stage, CancellationToken token)
    {
        var request = Path.Combine(stage, "job.json");
        // The converter worker only handles already-downloaded bytes; it never calls the JP version broker.
        // Do not pass a broker URL without its intentionally withheld token into worker Config.Validate().
        var workerConfig = job.Config with { JpVersionBrokerUrl = "", JpVersionBrokerToken = "" };
        var workerJob = job with { Config = workerConfig, ParentPid = Environment.ProcessId };
        await File.WriteAllTextAsync(request, Json.Write(workerJob), token);
        var executable = Environment.ProcessPath!;
        var arguments = new List<string>();
        // When hosted by tests, always run the service assembly rather than testhost.
        var assembly = typeof(Processes).Assembly.Location;
        if (!Path.GetFileNameWithoutExtension(executable).Equals("MoenotesAssets", StringComparison.OrdinalIgnoreCase))
        {
            executable = "dotnet"; arguments.Add(assembly);
        }
        arguments.AddRange(["worker", request]);
        return await WithWorkerGuardRetry(stage, job.Output, async ct =>
        {
            using var timeout = CancellationTokenSource.CreateLinkedTokenSource(ct);
            timeout.CancelAfter(TimeSpan.FromSeconds(job.Config.WorkerTimeoutSecs));
            await Run(executable, arguments, timeout.Token, limits: job);
            var result = Json.Read<WorkerResult>(await File.ReadAllTextAsync(request + ".result.json", ct));
            if (result.Error != null) throw result.Unsupported ? new UnsupportedInputException(result.Error) : new InvalidDataException(result.Error);
            Config.Require(result.Files.Length > 0, "Worker produced no files");
            return result.Files;
        }, token);
    }

    internal static bool IsWorkerGuardLimit(Exception error) =>
        error is InvalidDataException { Message: { } message } &&
        message.StartsWith("Worker memory/disk limit", StringComparison.Ordinal);

    // Resource-guard kills are transient under parallel load (momentary RSS spikes on a 16 GiB runner); retry only
    // those in a clean partial-output stage. Integrity, format, path and validation failures never retry.
    internal static async Task<T> WithWorkerGuardRetry<T>(string stage, string output,
        Func<CancellationToken, Task<T>> run, CancellationToken token, TimeSpan? retryDelay = null)
    {
        const int maxAttempts = 3;
        for (var attempt = 1; ; attempt++)
        {
            token.ThrowIfCancellationRequested();
            try { return await run(token); }
            catch (Exception error) when (attempt < maxAttempts && !token.IsCancellationRequested && IsWorkerGuardLimit(error))
            {
                await Task.Delay(retryDelay ?? TimeSpan.FromSeconds(2L * attempt), token);
                CleanupPartialWorkerOutput(stage, output);
                Console.Error.WriteLine($"[worker] retrying after resource guard limit (attempt {attempt + 1}/{maxAttempts}): {error.Message}");
            }
        }
    }

    private static void CleanupPartialWorkerOutput(string stage, string output)
    {
        var stageRoot = Path.GetFullPath(stage);
        var outputRoot = Path.GetFullPath(output);
        var workerStage = Path.GetDirectoryName(outputRoot);
        static void Quiet(Action action)
        {
            try { action(); } catch (IOException) { } catch (UnauthorizedAccessException) { }
        }
        if (workerStage != null && string.Equals(workerStage, stageRoot, StringComparison.OrdinalIgnoreCase) &&
            outputRoot.StartsWith(stageRoot + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
        {
            if (Directory.Exists(outputRoot)) Quiet(() => Directory.Delete(outputRoot, true));
            foreach (var pattern in new[] { "unpacked-*.bundle", "wave-*.wav" })
                foreach (var file in Directory.GetFiles(stageRoot, pattern, SearchOption.TopDirectoryOnly))
                    Quiet(() => File.Delete(file));
        }
        Quiet(() => { var result = Path.Combine(stageRoot, "job.json.result.json"); if (File.Exists(result)) File.Delete(result); });
    }

    public static async Task<BundleContentItem[]> ScanBundle(WorkerJob job, string stage, CancellationToken token)
    {
        var request = Path.Combine(stage, "scan.json");
        await File.WriteAllTextAsync(request, Json.Write(job with { ParentPid = Environment.ProcessId }), token);
        using var timeout = CancellationTokenSource.CreateLinkedTokenSource(token);
        timeout.CancelAfter(TimeSpan.FromSeconds(job.Config.WorkerTimeoutSecs));
        var executable = Environment.ProcessPath!;
        var arguments = new List<string>();
        var assembly = typeof(Processes).Assembly.Location;
        if (!Path.GetFileNameWithoutExtension(executable).Equals("MoenotesAssets", StringComparison.OrdinalIgnoreCase))
        {
            executable = "dotnet"; arguments.Add(assembly);
        }
        arguments.AddRange(["scan-worker", request]);
        await Run(executable, arguments, timeout.Token, limits: job);
        var result = Json.Read<BundleScanResult>(await File.ReadAllTextAsync(request + ".result.json", token));
        if (result.Error != null) throw new InvalidDataException(result.Error);
        return result.Entries;
    }
}
