// Standalone integration test for the synthetic, character-free, one-line writer fixture only.
import assert from 'node:assert/strict';
import { readFile, realpath } from 'node:fs/promises';
import { join, relative, resolve } from 'node:path';
import { spawnSync } from 'node:child_process';
import { pathToFileURL } from 'node:url';

const [playerRoot, siteRoot] = process.argv.slice(2);
assert(playerRoot && siteRoot, 'Usage: node story-consumer.mjs <playerRoot> <siteRoot>');
const pkg = JSON.parse(await readFile(join(playerRoot, 'package.json'), 'utf8'));
assert.equal(pkg.name, 'ournotes-player');
assert.equal(pkg.version, '0.3.1');

// The player resolves URLs itself. Use a private scheme, not a server or the network fetch.
assert(!/^[\\/]{2}/.test(resolve(siteRoot)), 'A local site directory is required');
const root = await realpath(siteRoot);
// 0.3 validate-data.mjs validates `stories/<id>.json` only for nnnotes.product/1 story products, while this C# writer
// test emits ournotes.story-manifest/2 with frozen episode.json. Playback consumption below exercises the exact
// loadStoryStore + StorySession contract the browser uses for format /2 sites.
const rootUrl = pathToFileURL(root.endsWith('/') ? root : root + '/').href;
const manifestUrl = pathToFileURL(join(root, 'stories/1.json')).href;
const assetName = /^assets\/[a-f0-9]{64}\.[a-z0-9]{1,16}(?:\.gz)?$/;
async function localFetch(url, init = {}) {
  const signal = init?.signal;
  signal?.throwIfAborted();
  const raw = String(url);
  const name = raw.startsWith(rootUrl) ? decodeURIComponent(raw.slice(rootUrl.length)) : '';
  assert(name && (raw === manifestUrl || assetName.test(name)),
    `Unexpected offline request: ${raw}`);
  const path = await realpath(join(root, name));
  assert.equal(relative(root, path).replaceAll('\\', '/'), name, `Redirected fixture path: ${name}`);
  return new Response(await readFile(path, signal ? { signal } : {}));
}
globalThis.fetch = localFetch;
const { fetchStoryManifest, loadStoryStore, StorySession, STORY_LANGUAGES, STORY_FRAME_RATE } =
  await import(pathToFileURL(resolve(playerRoot, 'src/story/index.js')).href);
const source = await fetchStoryManifest(manifestUrl);
const manifest = source.manifest;
assert.equal(manifest.advId, 1);
assert.equal(manifest.format, 'ournotes.story-manifest/2');
assert.equal(manifest.root, '../');
assert.deepEqual(manifest.models, {});
assert.equal(manifest.requires.cubismCore, true);
assert.equal(manifest.requires.motionSync, false);
const languages = ['ja', 'en', 'zh-Hant', 'zh-Hans', 'ko'];
assert.deepEqual(Object.keys(manifest.languages).sort(), [...languages].sort());
assert(languages.includes(manifest.language));
for (const group of [manifest, ...Object.values(manifest.languages)]) {
  for (const [path, file] of Object.entries(group.files)) {
    assert(!/^(live2d|models)\/|\.moc3$/i.test(path), `Unexpected model file: ${path}`);
    if (file.parts) for (const [, asset] of file.parts) assert.match(asset, assetName);
    else assert.match(file.asset, assetName);
  }
}

// The player checks Core readiness even for zero characters. Never instantiate or parse a model.
const forbidden = () => assert.fail('Synthetic story attempted to use Cubism');
const noModels = new Proxy(forbidden, { get: forbidden, construct: forbidden });
globalThis.Live2DCubismCore = { Version: { csmGetVersion: () => 1 }, Moc: noModels, Model: noModels };
// Fixed advance and no ink: BrowserGlyphFont needs only measureText. Any actual drawing fails.
globalThis.OffscreenCanvas = class MetricsOnlyCanvas {
  getContext(kind) {
    assert.equal(kind, '2d');
    return { measureText: () => ({ width: 16, actualBoundingBoxLeft: 0, actualBoundingBoxRight: 0,
      actualBoundingBoxAscent: 0, actualBoundingBoxDescent: 0 }) };
  }
};
console.log(`validated by ournotes-player ${pkg.version} (format /2 loadStoryStore + headless StorySession)`);
console.log('Synthetic headless test doubles: Cubism version probe only (no models), Canvas metrics only (no rendering).');

function checkMedia(store, story) {
  for (const key of ['frames', 'effects', 'postEffects', 'stills', 'talkWindows', 'chat', 'videos']) {
    const path = story[key];
    if (path === null) continue;
    assert(store.has(path), `${key}: missing ${path}`);
    const doc = store.json(path);
    assert(doc && typeof doc === 'object' && !Array.isArray(doc), `Invalid ${key} document`);
    if (key === 'videos') for (const video of Object.values(doc.videos)) assert(store.has(video.file));
  }
  for (const path of Object.values(story.audio)) {
    const cues = store.json(`${path}/cues.json`);
    for (const cue of Object.values(cues)) assert(store.has(`${path}/${cue.file}`));
  }
  assert.equal(story.crilips, null);
}

for (const [mode, lang] of languages.entries()) {
  // Exercise default language selection too, without overriding the session's own language resolution.
  const store = await loadStoryStore(manifestUrl, { manifest: source, lang: lang === manifest.language ? null : lang });
  assert.equal(store.info.loadedLanguage, lang);
  const language = store.json('ui/languages.json');
  assert.equal(language.language, lang);
  assert.equal(language.field, STORY_LANGUAGES[lang]);
  assert.equal(language.mode, mode);
  assert.equal(store.json('ui/fonts.json').language, lang);
  const story = store.json('story.json');
  assert.equal(story.advId, manifest.advId);
  assert.deepEqual(story.models, {});
  checkMedia(store, story);
  const episode = store.json(story.episode);
  assert.equal(episode.advId, story.advId);
  assert.equal(episode.master._playbackMode ?? 0, 0);
  assert.deepEqual(episode.commands.map(c => c.cmd), ['Talk']);
  const [talk] = episode.commands;
  assert(!talk.IgnoreData && !talk.TargetName && Number.isInteger(talk.i));
  const text = episode.text[talk.AdvTextID][language.field];
  assert.equal(typeof text, 'string');
  assert(text.trim(), `No Talk text for ${lang}`);
  const { commands, unsupported } = StorySession.requirements(store);
  assert.deepEqual(unsupported, []);
  // The interpreter implicitly selects its default TalkWindow before the first explicit row.
  assert.deepEqual(commands, ['TalkWindow', 'Talk']);
  assert.deepEqual(new Set(['TalkWindow', ...manifest.requires.commands]), new Set(commands));

  const lines = [];
  const session = await StorySession.create(null, store, {
    seed: 1, title: false, sound: false, voice: false, autoplay: true, auto: true,
    onLine: line => lines.push(line),
  });
  try {
    for (let i = 0; !lines.length && !session.ended && !session.error && i < 5 * STORY_FRAME_RATE; i++)
      await session.step({ draw: false });
    if (session.error) throw session.error;
    assert.equal(session.lang, lang);
    assert.equal(session.lineCount, 1);
    assert.deepEqual(lines, [{ index: 0, row: talk.i, speaker: '', text }]);
    assert(session.ui.isShowingTalk());
    assert.equal(session.ui.talk.getData().talkText, text);
  } finally {
    await session.dispose();
  }
  console.log(`${pkg.name}@${pkg.version} ${lang}: StorySession + default StoryUI reached first Talk and disposed`);
}
