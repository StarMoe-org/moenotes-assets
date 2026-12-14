// Run from MoeNotes with one or more local updater.music_site or updater.site outputs.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { resolve, sep } from "node:path";
import { pathToFileURL } from "node:url";

const allCharts = process.argv[2] === "--all-charts";
const folders = process.argv.slice(allCharts ? 3 : 2);
const site = "https://site.invalid";
let base;
const sha = (bytes) => createHash("sha256").update(new Uint8Array(bytes)).digest("hex");
globalThis.fetch = async (url) => {
  const parsed = new URL(url);
  assert.equal(parsed.origin, site);
  const path = resolve(base, "." + decodeURIComponent(parsed.pathname));
  assert.ok(path.startsWith(base + sep));
  const file = Bun.file(path);
  return await file.exists() ? new Response(file) : new Response(null, { status: 404 });
};
const load = (path) => import(pathToFileURL(resolve("src/lib", path)).href);
const { loadSnapReplayRuntime } = await load("chart-data/snap-bridge.ts");
const { createMusicDataLoader } = await load("chart-data/client.ts");
const { resolveDeckRuntime } = await load("deck/runtime-source.ts");
const loader = createMusicDataLoader({ bypass: () => false, get: async () => null, set: async () => {} });
async function replay(site, marker) {
  const doc = await loader(`${site}/music-data.json`);
  assert.equal(doc.provenance.region, marker.provenance.region);
  assert.equal(await loader(`${site}/music-data.json`), doc);
  const p = doc.provenance;
  const deck = await resolveDeckRuntime(p.region, { sites: { intl: site, jp: site }, engineOverride: null, loadMusicData: loader });
  assert.equal(deck.status, "available");
  const runtime = await loadSnapReplayRuntime(site, doc.replay, {
    region: p.region, masterVersion: p.master.version, modelCommit: p.deck.commit,
  });
  assert.equal(deck.runtime.deckData.sha256, runtime.dataSha256);
  assert.equal(deck.runtime.pointer.kind, "build");
  assert.equal(deck.runtime.modelCommit, p.deck.commit);
  assert.equal(runtime.data.charts.length, marker.charts);
  assert.equal(doc.songs.length, marker.songs);
  const ids = runtime.data.charts.map((chart) => chart.scoreId);
  const language = marker.inputs.language;
  const catalog = doc.songs.flatMap((song) => song.charts.map((chart) => chart.scoreId));
  assert.ok(ids.length > 0 && ids.every(Number.isSafeInteger), language);
  assert.equal(new Set(ids).size, ids.length, `${language} duplicate replay IDs`);
  assert.equal(catalog.length, ids.length, language);
  assert.deepEqual(new Set(catalog), new Set(ids), `${language} replay IDs differ from music catalog`);
  const session = runtime.factory(JSON.stringify(runtime.data));
  try {
    const selected = allCharts ? ids : ids.slice(0, 1);
    let frames = 0;
    for (const scoreId of selected) {
      try {
        const result = JSON.parse(session.run(session.template(scoreId, 300000, 60)));
        assert.equal(result.format, "ournotes.replay-result/1");
        assert.equal(result.scoreId, scoreId);
        assert.equal(result.complete, true);
        assert.ok(Number.isSafeInteger(result.frameCount) && result.frameCount > 0);
        assert.ok(Number.isSafeInteger(result.score) && result.score >= 0);
        frames += result.frameCount;
        if (scoreId === ids[0]) console.log(language, marker.songs, marker.charts, scoreId, result.frameCount, result.score);
      } catch (cause) {
        throw new Error(`Replay failed for ${language} score ${scoreId}`, { cause });
      }
    }
    if (allCharts) console.log(language, selected.length, "completed replays", frames, "frames");
  } finally {
    session.free();
  }
  return doc;
}

async function checkSite(marker) {
  const root = `${site}/${marker.siteRoot}`;
  const { assetConfig } = await load("../config/assets.ts");
  const { ASSET_LOCALE_ROUTES } = await load("../config/servers.ts");
  const { releaseFileUrl, serverAssetUrl } = await load("assets/release.ts");
  const { getChartFileUrl, getChartJacketUrl } = await load("music/chart.ts");
  const { getAssetUrl } = await load("assets/url.ts");
  const { getStoryBgmUrl, getStoryVideoUrl, getStoryScriptTableUrl } = await load("story/assets.ts");
  const raw = await (await fetch(`${root}/index.json`)).arrayBuffer();
  assert.equal(marker.siteRoot, `versions/${sha(raw)}`);
  const index = JSON.parse(new TextDecoder().decode(raw));
  for (const key of ["root", "servers", "music", "player"]) assert.deepEqual(index[key], marker[key]);
  assert.equal(Object.keys(index.files).length, marker.files);
  const read = async (url) => {
    assert.ok(url.startsWith(`${root}/`), url);
    const path = decodeURIComponent(url.slice(root.length + 1));
    const response = await fetch(url);
    assert.ok(response.ok, path);
    const bytes = await response.arrayBuffer();
    assert.equal(sha(bytes), index.files[path], path);
    return bytes;
  };
  // The deck and replay imports already initialized the main site's config in this process.
  Object.assign(assetConfig, { api: root, localePaths: true });
  if (index.player) {
    const { getChartManifestUrl } = await load("music/chart-preview.ts");
    const { getLive2DModelManifestUrl, getLive2DModelsIndexUrl } = await load("live2d/models.ts");
    assetConfig.chartSite = `${root}/${index.player.path}`;
    const prefix = `${index.player.path}/`;
    const files = {};
    const counts = {};
    for (const [path, hash] of Object.entries(index.files)) {
      if (path.startsWith(prefix)) files[path.slice(prefix.length)] = hash;
    }
    const assets = new Map();
    for (const kind of ["charts", "models"]) {
      if (!Object.hasOwn(index.player, kind)) continue;
      const url = kind === "charts" ? `${assetConfig.chartSite}/charts.json` : getLive2DModelsIndexUrl();
      const rows = JSON.parse(new TextDecoder().decode(await read(url)))[kind];
      assert.equal(rows.length, index.player[kind]);
      counts[kind] = rows.length;
      for (const row of rows) {
        const manifest = kind === "charts" ? getChartManifestUrl(row) : getLive2DModelManifestUrl(row.id);
        assert.equal(manifest, `${assetConfig.chartSite}/${row.manifest}`);
        const doc = JSON.parse(new TextDecoder().decode(await read(manifest)));
        for (const entry of Object.values(doc.files)) {
          for (const [, name, size] of entry.parts ?? [[null, entry.asset, entry.size]]) {
            if (!assets.has(name)) {
              const data = await read(`${assetConfig.chartSite}/${name}`);
              assert.equal(sha(data), name.slice(7, 71));
              assets.set(name, data.byteLength);
            }
            assert.equal(assets.get(name), size, name);
          }
        }
      }
    }
    if (index.player.revision) {
      const snapshot = JSON.stringify({ counts, files, format: "moenotes.player/1" });
      assert.equal(sha(new TextEncoder().encode(snapshot)), index.player.revision);
      console.log("player", index.player.revision, counts, assets.size, "shared assets");
    }
  }
  const { SUPPORTED_LOCALES } = await load("../config/locales.ts");
  for (const [lang, path] of Object.entries(index.music)) {
    const url = `${root}/${path}`;
    const build = JSON.parse(new TextDecoder().decode(await read(`${url}/build.json`)));
    assert.equal(build.inputs.root, marker.root);
    assert.equal(build.inputs.language, lang);
    const doc = await replay(url, build);
    const { server, language } = ASSET_LOCALE_ROUTES[lang];
    assert.equal(doc.provenance.region, server);
    const locale = SUPPORTED_LOCALES.find((item) => item.toLowerCase() === lang);
    assert.ok(locale, lang);
    const prefix = server === "tw" ? language : `${server}/${language}`;
    const script = getStoryScriptTableUrl("demo", "Text", locale);
    assert.equal(serverAssetUrl(script, server), `${root}/${prefix}/Adv/Episode/demo/demo-Text/demo-Text.json`);
    for (const song of doc.songs) {
      const jacket = getAssetUrl({ path: `Image/Jacket/${song.jacket}.png`, locale });
      assert.ok(jacket.startsWith(`${root}/${lang}/`));
      await read(jacket);
      await read(serverAssetUrl(getChartJacketUrl(song.jacket), server));
      for (const chart of song.charts) {
        const key = chart.asset.key.slice("Live/MusicScore/".length);
        const bytes = await read(serverAssetUrl(getChartFileUrl(key), server));
        JSON.parse(new TextDecoder().decode(bytes));
      }
    }
    for (const [key, name] of [["Cri/Sound/M_Mayoiuta", "M_Mayoiuta.m4a"], ["Cri/Video/live/VJ/music_vj_mygo_slow", "music_vj_mygo_slow.mp4"]]) {
      if (!index.files[`${prefix}/${key}/${name}`]) continue;
      const media = name.endsWith("m4a") ? getStoryBgmUrl("M_Mayoiuta", locale) : getStoryVideoUrl("live/VJ/music_vj_mygo_slow", locale);
      assert.equal(media, releaseFileUrl(key, name, locale));
      await read(serverAssetUrl(media, server));
    }
  }
  for (const [server, path] of Object.entries(index.servers)) {
    const build = await (await fetch(`${root}/${path}/build.json`)).json();
    assert.equal(build.provenance.region, server);
  }
  console.log(marker.siteRoot, marker.assets, "asset paths", marker.files, "files");
}

assert.ok(folders.length, "Pass a local music_site or site output directory");
for (const folder of folders) {
  const marker = await Bun.file(resolve(folder, "build.json")).json();
  assert.match(marker.siteRoot, /^versions\/[a-f0-9]{64}$/);
  base = resolve(folder);
  if (marker.format === "moenotes.site/1") await checkSite(marker);
  else await replay(`${site}/${marker.siteRoot}`, marker);
}
