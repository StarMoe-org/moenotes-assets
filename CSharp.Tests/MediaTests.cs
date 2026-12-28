using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Hosting.Server;
using Microsoft.AspNetCore.Hosting.Server.Features;
using Microsoft.AspNetCore.Http;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using MoenotesAssets;
using VGAudio.Codecs.CriHca;
using VGAudio.Containers.Adx;
using VGAudio.Containers.Hca;
using VGAudio.Formats.Pcm16;
using Xunit;
namespace MoenotesAssets.Tests;

public class MediaTests
{
    [Fact]
    public async Task UsmAlphaVideoIsExportedAsAlphaWebm()
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid", FfmpegThreads = 2 };
        var color = Path.Combine(dir.Path, "color.m2v"); var alpha = Path.Combine(dir.Path, "alpha.m2v");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-t", "0.4", "-c:v", "mpeg2video", "-f", "mpeg2video", color], CancellationToken.None);
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "gradients=size=64x48:rate=25", "-t", "0.4", "-vf", "format=gray", "-c:v", "mpeg2video", "-f", "mpeg2video", alpha], CancellationToken.None);
        var usm = CriFixture.Usm(File.ReadAllBytes(color), config.CriKey, frames: 10, rate: 25, codec: 1, alpha: true, alphaVideo: File.ReadAllBytes(alpha));
        var stage = Path.Combine(dir.Path, "stage"); Directory.CreateDirectory(stage);
        var demuxed = Usm.Demux(WriteTemp(usm), stage, config);
        Assert.NotNull(demuxed.Alpha);

        var job = Job(config, WriteTemp(usm), Path.Combine(dir.Path, "out"), "CriWare.Assets.CriManaUsmAsset");
        var result = await Processes.Worker(job, dir.Path, CancellationToken.None);
        var artifact = Assert.Single(result);
        Assert.Equal("video/webm", artifact.MediaType); Assert.EndsWith(".webm", artifact.Name);
        var outputPath = Path.Combine(job.Output, artifact.Name);
        var probe = await CriMedia.Probe(config, outputPath, CancellationToken.None);
        var stream = probe["streams"]![0]!;
        Assert.Equal("vp9", (string?)stream["codec_name"]); Assert.Contains(stream["tags"]!.AsObject(), kv => string.Equals(kv.Key, "alpha_mode", StringComparison.OrdinalIgnoreCase) && (string?)kv.Value == "1");
        Assert.Equal("10", (string?)stream["nb_read_frames"]); Assert.Equal("25/1", (string?)stream["r_frame_rate"]);
        Assert.Equal(64, (int?)stream["width"]); Assert.Equal(48, (int?)stream["height"]);
        // Decoding with libvpx must produce a real non-uniform alpha plane (not all-0 or all-255).
        var raw = Path.Combine(dir.Path, "alpha.raw");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-c:v", "libvpx-vp9", "-i", outputPath, "-vf", "extractplanes=a", "-frames:v", "1", "-f", "rawvideo", "-y", raw], CancellationToken.None);
        var plane = await File.ReadAllBytesAsync(raw);
        Assert.Equal(64 * 48, plane.Length); Assert.True(plane.Min() < plane.Max(), "Alpha plane should have varying values");

        string WriteTemp(byte[] data) { var p = Path.Combine(dir.Path, Guid.NewGuid().ToString("N") + ".usm"); File.WriteAllBytes(p, data); return p; }
    }
    [Fact]
    public async Task UsmAlphaMissingEndMarkerFails()
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid" };
        var color = Path.Combine(dir.Path, "color.m2v");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-t", "0.4", "-c:v", "mpeg2video", "-f", "mpeg2video", color], CancellationToken.None);
        var usm = CriFixture.Usm(File.ReadAllBytes(color), config.CriKey, alpha: true, alphaContentsEnd: false);
        var path = Path.Combine(dir.Path, "bad-alpha.usm"); File.WriteAllBytes(path, usm);
        var stage = Path.Combine(dir.Path, "stage"); Directory.CreateDirectory(stage);
        Assert.Throws<InvalidDataException>(() => Usm.Demux(path, stage, config));
    }
    private static WorkerJob Job(Config config, string path, string output, string type) => new(config,
        new(1, "media/fixture", "https://cdn.invalid/asset/Android/fixture", Catalog.Cri, type, [], null),
        [new(new(1, "media/fixture", "https://cdn.invalid/asset/Android/fixture", Catalog.Cri, type, [], null), path)], output);
    [Fact]
    public async Task AcbToAacAndMissingExternalBank()
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid" };
        var samples = Enumerable.Range(0, 24000).Select(i => (short)(Math.Sin(i * 0.08) * 6000)).ToArray();
        var hca = new HcaWriter().GetFile(new Pcm16FormatBuilder([samples], 48000).Build(), new HcaConfiguration { EncryptionKey = new CriHcaKey(config.CriKey) });
        var path = Path.Combine(dir.Path, "bank.acb"); File.WriteAllBytes(path, CriFixture.Acb(hca));
        var job = Job(config, path, Path.Combine(dir.Path, "out"), "CriWare.Assets.CriAtomAcbAsset");
        var result = await Processes.Worker(job, dir.Path, CancellationToken.None); Assert.Single(result); Assert.Equal("audio/mp4", result[0].MediaType); Assert.Equal("synthetic-tone", result[0].Label);
        File.WriteAllBytes(path, CriFixture.Acb(hca, true)); var exception = await Assert.ThrowsAsync<InvalidDataException>(() => Processes.Worker(job with { Output = Path.Combine(dir.Path, "external") }, dir.Path, CancellationToken.None)); Assert.Contains("External AWB", exception.Message);
        File.WriteAllBytes(path, CriFixture.Acb(hca, blocks: true));
        var blocks = await Processes.Worker(job with { Output = Path.Combine(dir.Path, "blocks") }, dir.Path, CancellationToken.None); Assert.Single(blocks); Assert.Equal("synthetic-tone", blocks[0].Label);
    }
    // Some movies are written without the CRI mask (plain MPEG, as MemberCard previews) or without audio_codec in the
    // audio header (ADX identified by its magic).
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task UsmMaskAndAdxAreDetectedFromTheStreams(bool plain)
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid" }; var raw = Path.Combine(dir.Path, "source.m2v");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-t", "0.4", "-c:v", "mpeg2video", "-f", "mpeg2video", raw], CancellationToken.None);
        var pcm = new[] { Enumerable.Range(0, 19200).Select(i => (short)(Math.Sin(i * 0.05) * 6000)).ToArray() };
        var adx = new AdxWriter().GetFile(new Pcm16FormatBuilder(pcm, 48000).Build());
        var path = Path.Combine(dir.Path, "movie.usm"); File.WriteAllBytes(path, CriFixture.Usm(File.ReadAllBytes(raw), config.CriKey, 10, 25, 1, adx, plain: plain, audioCodec: false));
        var job = Job(config, path, Path.Combine(dir.Path, "out"), "CriWare.Assets.CriManaUsmAsset");
        var result = await Processes.Worker(job, dir.Path, CancellationToken.None); Assert.Single(result);
        var streams = (await CriMedia.Probe(config, Path.Combine(job.Output, result[0].Name), CancellationToken.None))["streams"]!.AsArray();
        Assert.Equal("10", (string?)streams.Single(s => (string?)s!["codec_type"] == "video")!["nb_read_frames"]);
        Assert.Equal("aac", (string?)streams.Single(s => (string?)s!["codec_type"] == "audio")!["codec_name"]);
    }
    [Theory]
    [InlineData(false)]
    [InlineData(true)]
    public async Task EncryptedUsmToSilentH264(bool containerTiming)
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid" }; var raw = Path.Combine(dir.Path, "source.m2v");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x48:rate=25", "-t", "0.4", "-c:v", "mpeg2video", "-f", "mpeg2video", raw], CancellationToken.None);
        var path = Path.Combine(dir.Path, "movie.usm"); File.WriteAllBytes(path, CriFixture.Usm(File.ReadAllBytes(raw), config.CriKey, containerTiming ? 10 : 0, containerTiming ? 50 : 25));
        var job = Job(config, path, Path.Combine(dir.Path, "out"), "CriWare.Assets.CriManaUsmAsset");
        var result = await Processes.Worker(job, dir.Path, CancellationToken.None); Assert.Single(result); Assert.Equal("video/mp4", result[0].MediaType);
        if (containerTiming)
        {
            var probe = await CriMedia.Probe(config, Path.Combine(job.Output, result[0].Name), CancellationToken.None);
            Assert.Equal("50/1", (string?)probe["streams"]![0]!["r_frame_rate"]);
            File.WriteAllBytes(path, CriFixture.Usm(File.ReadAllBytes(raw), config.CriKey, 11, 50));
            var exception = await Assert.ThrowsAsync<InvalidDataException>(() => Processes.Worker(job with { Output = Path.Combine(dir.Path, "wrong-frames") }, dir.Path, CancellationToken.None));
            Assert.Contains("source frame count mismatch", exception.Message);
        }
    }
    [Theory]
    [InlineData(25, false)]
    [InlineData(50, true)]
    public async Task UsmVp9IsCopiedUnlessHeaderTimingDiffers(int headerRate, bool reencoded)
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid" }; var raw = Path.Combine(dir.Path, "source.ivf");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=63x47:rate=25", "-t", "0.4", "-pix_fmt", "yuv420p", "-c:v", "libvpx-vp9", "-f", "ivf", raw], CancellationToken.None);
        var path = Path.Combine(dir.Path, "movie.usm"); File.WriteAllBytes(path, CriFixture.Usm(File.ReadAllBytes(raw), config.CriKey, 10, headerRate, 9));
        var job = Job(config, path, Path.Combine(dir.Path, "out"), "CriWare.Assets.CriManaUsmAsset");
        var result = await Processes.Worker(job, dir.Path, CancellationToken.None); Assert.Single(result); Assert.Equal("video/mp4", result[0].MediaType);
        var stream = (await CriMedia.Probe(config, Path.Combine(job.Output, result[0].Name), CancellationToken.None))["streams"]![0]!;
        Assert.Equal(reencoded ? "h264" : "vp9", (string?)stream["codec_name"]);
        Assert.Equal($"{headerRate}/1", (string?)stream["r_frame_rate"]);
        Assert.Equal(reencoded ? 64 : 63, (int?)stream["width"]);
        Assert.Equal("10", (string?)stream["nb_read_frames"]);
    }
    // Both lengths end in a final read FFmpeg's ADX demuxer rejects with -xerror: frame-aligned
    // for mono, and only the 18-byte end frame for stereo with a multiple of 128 frames.
    [Theory]
    [InlineData(1, 48000, 19200)]
    [InlineData(2, 32000, 12288)]
    public async Task UsmAdxAudioIsDecodedWithoutFfmpegDemuxer(int channels, int sampleRate, int samples)
    {
        using var dir = new TempDirectory(); var config = new Config { CdnRoot = "https://cdn.invalid" }; var raw = Path.Combine(dir.Path, "source.ivf");
        await Processes.Run(config.Ffmpeg, ["-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x48:rate=25", "-t", "0.4", "-pix_fmt", "yuv420p", "-c:v", "libvpx-vp9", "-f", "ivf", raw], CancellationToken.None);
        var pcm = Enumerable.Range(0, channels).Select(c => Enumerable.Range(0, samples).Select(i => (short)(Math.Sin(i * 0.05 * (c + 1)) * 6000)).ToArray()).ToArray();
        var adx = new AdxWriter().GetFile(new Pcm16FormatBuilder(pcm, sampleRate).Build());
        var path = Path.Combine(dir.Path, "movie.usm"); File.WriteAllBytes(path, CriFixture.Usm(File.ReadAllBytes(raw), config.CriKey, 10, 25, 9, adx));
        var job = Job(config, path, Path.Combine(dir.Path, "out"), "CriWare.Assets.CriManaUsmAsset");
        var result = await Processes.Worker(job, dir.Path, CancellationToken.None); Assert.Single(result);
        var streams = (await CriMedia.Probe(config, Path.Combine(job.Output, result[0].Name), CancellationToken.None))["streams"]!.AsArray();
        var audio = streams.Single(s => (string?)s!["codec_type"] == "audio")!;
        Assert.Equal("aac", (string?)audio["codec_name"]);
        Assert.Equal(channels, (int?)audio["channels"]);
        Assert.Equal(sampleRate.ToString(System.Globalization.CultureInfo.InvariantCulture), (string?)audio["sample_rate"]);
    }
}
