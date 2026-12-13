// Run with Bun from the MoeNotes checkout, passing one or more local music_site outputs.
import assert from "node:assert/strict";
import { resolve, sep } from "node:path";
import { pathToFileURL } from "node:url";

const site = "https://site.invalid";
let base;
globalThis.fetch = async (url) => {
  const parsed = new URL(url);
  assert.equal(parsed.origin, site);
  const path = resolve(base, "." + parsed.pathname);
  assert.ok(path.startsWith(base + sep));
  const file = Bun.file(path);
  return await file.exists() ? new Response(file) : new Response(null, { status: 404 });
};
const load = (path) => import(pathToFileURL(resolve("src/lib", path)).href);
const { loadSnapReplayRuntime } = await load("chart-data/snap-bridge.ts");
const { createMusicDataLoader } = await load("chart-data/client.ts");
const { resolveDeckRuntime } = await load("deck/runtime-source.ts");
assert.ok(process.argv.length > 2, "Pass a local music_site output directory");
for (const folder of process.argv.slice(2)) {
  const marker = await Bun.file(resolve(folder, "build.json")).json();
  base = resolve(folder, marker.siteRoot);
  assert.ok(base.startsWith(resolve(folder, "versions") + sep));
  const loader = createMusicDataLoader({ bypass: () => true });
  const doc = await loader(`${site}/music-data.json`);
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
  const session = runtime.factory(JSON.stringify(runtime.data));
  try {
    const scoreId = runtime.data.charts[0].scoreId;
    const result = JSON.parse(session.run(session.template(scoreId, 300000, 60)));
    assert.equal(result.complete, true);
    assert.ok(result.frameCount > 0);
    console.log(marker.inputs.language, marker.songs, marker.charts, scoreId, result.frameCount, result.score);
  } finally {
    session.free();
  }
}
