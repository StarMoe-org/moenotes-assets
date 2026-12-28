using System.Text.Json.Nodes;
using static MoenotesAssets.Config;
namespace MoenotesAssets;

public sealed partial class AssetService
{
    internal sealed record PlayerItemPlan(Dictionary<string, string> Inputs, HashSet<string> Reused);
    internal static string ChartPath(PlayerChart item) => $"charts/{ChartSite.ChartId(item.Chart.MusicId, item.Chart.Difficulty)}.json";
    internal static string ModelPath(PlayerModel item) => $"models/{item.Id}.json";

    // Receipts are keyed by destination, not ordinal. A new, absent or malformed hash
    // can never remove work. Prior-only paths are intentionally absent from the plan.
    internal static PlayerItemPlan PlanPlayerItems(IEnumerable<PlayerChart> charts, IEnumerable<PlayerModel> models,
        IReadOnlyDictionary<string, string>? prior, Func<PlayerChart, string> chartInput, Func<PlayerModel, string> modelInput)
    {
        var inputs = new Dictionary<string, string>(StringComparer.Ordinal);
        var reused = new HashSet<string>(StringComparer.Ordinal);
        void Plan(string path, string input)
        {
            Require(input.Length == 64 && input.All(char.IsAsciiHexDigit) && inputs.TryAdd(path, input), "Invalid player dependency identity");
            if (prior != null && prior.TryGetValue(path, out var old) && old == input) reused.Add(path);
        }
        foreach (var item in charts) Plan(ChartPath(item), chartInput(item));
        foreach (var item in models) Plan(ModelPath(item), modelInput(item));
        return new(inputs, reused);
    }

    // Resolve catalog metadata only. Do not call ExportKey, DownloadOne or read a prior
    // asset to decide whether it is needed. Weak dependencies stay snapshot-scoped.
    internal static string PlayerDependency(Snapshot snapshot, Location target, Location[] dependencies, string profile)
    {
        var strong = Wanted(dependencies) != null && dependencies.All(l => l.Options!.Crc != 0);
        return Crypto.Identity(snapshot.Region, snapshot.Locale, snapshot.Assets?.BundleRoot ?? snapshot.CdnRoot,
            target.Key, target.Internal, target.Provider, target.ResourceType, profile,
            Json.Write(dependencies.Select(BundleIdentity.Id).ToArray()), strong ? "" : snapshot.Id);
    }

    internal static string PlayerChartIdentity(PlayerChart item, string template, string locale, string classData, string conversion)
    {
        var source = item.Source;
        string Key(string key)
        {
            var (target, profile, bundles) = ExportInputs(source.Catalog, key);
            return PlayerDependency(source.Snapshot, target, bundles, profile);
        }
        var sound = $"Cri/Sound/{item.Song.Sheet}";
        var cue = PlayerDependency(source.Snapshot, source.Catalog.Target(sound), CueSheetDependencies(source.Catalog, sound), AcbProfile);
        return Crypto.Identity($"player-chart/1:{ChartSite.BuildVersion}", template, locale, classData, conversion,
            Json.Write(item.Song), Json.Write(item.Chart), Json.Write(item.Regions), cue, Key(sound),
            Key($"Image/Jacket/{item.Song.Jacket}"), Key($"Live/MusicScore/{item.Chart.ScoreFile}"));
    }

    internal static string PlayerModelIdentity(PlayerModel item, JsonObject? names, string classData)
    {
        var source = item.Source;
        var target = source.Catalog.Target(item.Key);
        var bundles = ModelBundles(source.Catalog, item.Key);
        return Crypto.Identity("player-model/1", classData, item.Id, item.Key, Json.Write(item.Regions), Json.Write(names),
            PlayerDependency(source.Snapshot, target, bundles, ModelSite.Inputs(item.Apk.Sha256, target, bundles)));
    }
}
