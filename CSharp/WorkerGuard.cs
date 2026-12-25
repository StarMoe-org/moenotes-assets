using System.Diagnostics;
namespace MoenotesAssets;
// A sampled process/disk guard complements per-format allocation checks. Container quotas
// remain the hard OS boundary; native decoder and FFmpeg allocations are not managed heap.
public sealed class WorkerGuard : IDisposable
{
    private readonly CancellationTokenSource stopped = new();
    private readonly Task monitor;
    public string? Failure { get; private set; }

    // Sampled parent monitoring can miss a short-lived worker that finishes before the next sample.
    // Verify peak RSS inside the worker as well, without self-killing or losing a structured error result.
    internal static string? PeakMemoryFailure(WorkerJob job)
    {
        using var self = Process.GetCurrentProcess();
        var peak = self.PeakWorkingSet64;
        return peak > job.Config.WorkerMemoryBytes
            ? $"Worker memory/disk limit exceeded or parent exited [cause=peak_memory rss={peak} memory_limit={job.Config.WorkerMemoryBytes} key={job.Target.Key}]"
            : null;
    }

    public WorkerGuard(WorkerJob job, Process? worker = null)
    {
        monitor = Task.Run(async () =>
        {
            using var ownHandle = worker == null ? Process.GetCurrentProcess() : null;
            var self = worker ?? ownHandle!;
            while (!stopped.IsCancellationRequested)
            {
                try
                {
                    self.Refresh();
                    if (self.HasExited) return;
                    var stage = Path.GetDirectoryName(job.Output)!;
                    long bytes = 0, outputs = 0;
                    if (worker != null && Directory.Exists(stage))
                        foreach (var file in Directory.EnumerateFiles(stage, "*", SearchOption.AllDirectories))
                        {
                            var size = new FileInfo(file).Length; bytes += size;
                            if (file.StartsWith(job.Output + Path.DirectorySeparatorChar, StringComparison.Ordinal)) outputs += size;
                        }
                    var parentExited = false;
                    if (worker == null && job.ParentPid != 0)
                    {
                        try { using var parent = Process.GetProcessById(job.ParentPid); parentExited = parent.HasExited; }
                        catch (ArgumentException) { parentExited = true; }
                    }
                    long rss = 0;
                    if (worker != null) rss = self.WorkingSet64;
                    var overMemory = worker != null && rss > job.Config.WorkerMemoryBytes;
                    var overOutputs = worker != null && outputs > job.Config.OutputBytes;
                    var stageLimit = job.Config.OutputBytes + 2 * job.Config.ExpandedBytes;
                    var overStage = worker != null && bytes > stageLimit;
                    if (parentExited || overMemory || overOutputs || overStage)
                    {
                        var cause = parentExited ? "parent_exited" : overMemory ? "memory" : overOutputs ? "output_bytes" : "stage_bytes";
                        Failure = $"Worker memory/disk limit exceeded or parent exited [cause={cause} rss={rss} memory_limit={job.Config.WorkerMemoryBytes} outputs={outputs} output_limit={job.Config.OutputBytes} stage_bytes={bytes} stage_limit={stageLimit} key={job.Target.Key}]";
                        Console.Error.WriteLine(Failure);
                        self.Kill(worker != null); return; // Only the parent may terminate the entire worker tree.
                    }
                    await Task.Delay(200, stopped.Token);
                }
                catch (OperationCanceledException) { return; }
                catch (IOException) { /* Publication/deletion can race a sample. */ }
                catch (InvalidOperationException) { return; } // Worker exited during a sample.
            }
        });
    }
    public void Dispose() { stopped.Cancel(); monitor.GetAwaiter().GetResult(); stopped.Dispose(); }
}
