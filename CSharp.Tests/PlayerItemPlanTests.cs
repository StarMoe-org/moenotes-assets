using System.Text.Json.Nodes;
using Xunit;
using static MoenotesAssets.AssetService;
namespace MoenotesAssets.Tests;

public sealed partial class ProductionPlayerTests
{
    [Fact]
    public void ItemReceiptsAreCheckedBeforeExportAgainstCurrentCatalogClosures()
    {
        // Only synthetic catalog entries: no bundle, audio or workspace is present.
        var origin = Sources().First();
        var source = origin with { Catalog = new Catalog() };
        uint next = 0;
        uint Add(string key, string type)
        {
            var bundle = ++next;
            source.Catalog.Locations[bundle] = new Location(bundle, "fixture", $"https://cdn.example.invalid/{bundle}.bundle",
                Catalog.Plain, "bundle", [], new BundleOptions(new string('a', 32), "fixture", 7, 32));
            var target = ++next;
            source.Catalog.Keys[key] = [target];
            source.Catalog.Locations[target] = new Location(target, key, "Assets/" + key, "provider", type, [bundle], null);
            return bundle;
        }
        void Change(uint id, uint crc = 11)
        {
            var bundle = source.Catalog.Locations[id];
            source.Catalog.Locations[id] = bundle with { Options = bundle.Options! with { Crc = crc } };
        }
        var jacket = Add("Image/Jacket/pic", "UnityEngine.Texture2D");
        Add("Cri/Sound/sheet", Worker.SplitAcbType);
        var score = Add("Live/MusicScore/score10", "UnityEngine.TextAsset");
        Add("Live/MusicScore/score11", "UnityEngine.TextAsset");
        var model = Add("test/model", "UnityEngine.GameObject");
        source.Master["MasterLiveMusic"][0]!.AsObject().Remove("_expertID");
        var charts = ProductionCharts([source]);
        Assert.Equal(2, charts.Length);
        var item = new PlayerModel(source, "m", "test/model", new PlayerApk("unused", new string('a', 64), null!), ["tw"]);
        PlayerItemPlan Plan(Dictionary<string, string>? old, string template = "base", PlayerModel? current = null) =>
            PlanPlayerItems(charts, [current ?? item], old,
                c => PlayerChartIdentity(c, template, "zh-Hant", "class", "recipe"), m => PlayerModelIdentity(m, null, "class"));
        var first = Plan(null);
        Assert.Empty(first.Reused);
        var old = first.Inputs;
        Assert.Equal(3, old.Count);
        Assert.Equal(3, Plan(old).Reused.Count);
        if (Environment.GetEnvironmentVariable("MOENOTES_SYNTHETIC_PLAN") is { Length: > 0 } fixture)
            File.WriteAllText(fixture, Json.Write(new { item_inputs = old, reused_items = Plan(old).Reused }));
        Assert.Equal(["models/m.json"], Plan(old, "different").Reused);
        Assert.Equal(2, Plan(old, current: item with { Regions = ["jp"] }).Reused.Count);
        Change(score);
        var second = Plan(old);
        Assert.Equal([ChartPath(charts.Single(c => c.Chart.ScoreFile == "score10"))], old.Keys.Except(second.Reused));
        Change(model);
        var third = Plan(second.Inputs);
        Assert.Equal([ModelPath(item)], old.Keys.Except(third.Reused));
        Change(jacket);
        Assert.Equal([ModelPath(item)], Plan(third.Inputs).Reused);
        old["charts/deleted.json"] = new string('b', 64);
        Assert.DoesNotContain("charts/deleted.json", Plan(old).Inputs.Keys);
        Assert.Throws<InvalidDataException>(() => PlanPlayerItems([charts[0], charts[0]], [], old,
            _ => new string('c', 64), _ => ""));
    }

    [Fact]
    public void WeakDependenciesCannotCrossSnapshotsAndWireKeysRemainManifestPaths()
    {
        var snapshot = Pinned().Values.First();
        var dependency = new Location(1, "key", "bundle", Catalog.Plain, "type", [], new BundleOptions(new string('a', 32), "b", 0, 1));
        string Key(Snapshot scope) => PlayerDependency(scope, dependency, [dependency], "recipe");
        Assert.NotEqual(Key(snapshot), Key(snapshot with { Id = "changed" }));
        var request = Json.Read<SourceRequest>("""{"action":"player","prior_items":{"models/Model_A.json":"prior"}}""");
        Assert.Equal("prior", request.PriorItems!["models/Model_A.json"]);
    }
}
