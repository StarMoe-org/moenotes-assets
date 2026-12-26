using System.Text.Json.Nodes;
using MoenotesAssets;
using Xunit;
using static MoenotesAssets.AssetService;

namespace MoenotesAssets.Tests;

public sealed class StoryFaultIsolationTests
{
    static PlayerStoryPlan Plan(string region, string locale, long advId) => new(
        new ChartSource(region,
            new Snapshot($"{region}-{locale}", "digest", region, locale, "main", "https://cdn.example.invalid", "hash", 1),
            new Catalog(), new Dictionary<string, JsonArray>()),
        advId, $"episode{advId}", $"episode{advId}", null!, new JsonObject(), null, [], new(), []);

    [Fact]
    public void SourceRequestIsolateStoryErrorsDefaultsToFalse()
    {
        Assert.False(new SourceRequest("player").IsolateStoryErrors);
        Assert.False(Json.Read<SourceRequest>("""{"action":"player","stories_only":true}""").IsolateStoryErrors);
        Assert.True(Json.Read<SourceRequest>("""{"action":"player","stories_only":true,"isolate_story_errors":true}""").IsolateStoryErrors);
    }

    [Fact]
    public async Task DefaultStrictModeStillFailsFast()
    {
        var groups = new[]
        {
            new[] { Plan("jp", "ja", 10028) },
            new[] { Plan("jp", "ja", 10029) },
        };
        var error = await Assert.ThrowsAsync<InvalidDataException>(() => ExecuteStoryGroupsAsync(
            groups, 2, (group, _) => group[0].AdvId == 10028
                ? Task.FromException<PlayerStoryDocument[]>(new InvalidDataException("story-runtime/10028 failed"))
                : Task.FromResult(new[] { new PlayerStoryDocument(group[0], null!) }),
            isolateStoryErrors: false, maxParallelism: 1, CancellationToken.None));
        Assert.Contains("story-runtime/10028 failed", error.Message);
    }

    [Fact]
    public async Task IsolateTrueRecordsStoryFailuresAndDeliversVerifiedEpisodes()
    {
        var groups = new[]
        {
            new[] { Plan("jp", "ja", 10029) },
            new[] { Plan("jp", "ja", 10028) },
            new[] { Plan("tw", "zh-Hant", 10030), Plan("tw", "zh-Hans", 10030) },
        };
        var (documents, failures) = await ExecuteStoryGroupsAsync(groups, 4, async (group, _) =>
        {
            await Task.Yield();
            if (group[0].AdvId == 10028)
                throw new InvalidDataException("frame_letterbox_in: unresolved or ambiguous binding path CRC 2398320530");
            return group.Select(p => new PlayerStoryDocument(p, null!)).ToArray();
        }, isolateStoryErrors: true, maxParallelism: 2, CancellationToken.None);

        Assert.Equal(3, documents.Count);
        Assert.Contains(documents, d => d.Plan.AdvId == 10029);
        Assert.Equal(2, documents.Count(d => d.Plan.AdvId == 10030));
        Assert.DoesNotContain(documents, d => d.Plan.AdvId == 10028);

        var failure = Assert.Single(failures);
        Assert.Equal(10028, failure.Id);
        Assert.Equal("jp", failure.Region);
        Assert.Equal("frame_letterbox_in: unresolved or ambiguous binding path CRC 2398320530", failure.Error);

        var json = Json.Write(new { story_failures = failures.Select(f => (object)new { id = f.Id, region = f.Region, error = f.Error }) });
        var row = JsonNode.Parse(json)!["story_failures"]!.AsArray().Single()!;
        Assert.Equal(10028, (long)row["id"]!);
        Assert.Equal("jp", (string)row["region"]!);
        Assert.Equal("frame_letterbox_in: unresolved or ambiguous binding path CRC 2398320530", (string)row["error"]!);
    }
}
