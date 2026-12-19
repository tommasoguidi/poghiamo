// The browser-side reader and score of the Spotify import. Run: npm run test:js
// The zips come from tests/fixtures/make_spotify_fixture.py (Python's zipfile).

import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { after, before, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

import {
  Aggregator,
  ExportError,
  SEND_MASS,
  SEND_MAX,
  analyseExport,
  buildPayload,
  normalizeName,
  readZip,
  scoreArtists,
} from "../../src/poghiamo/webapp/static/js/spotify_import.js";

const here = dirname(fileURLToPath(import.meta.url));
const DAY = 86400000;
const MONTH = 30.44 * DAY;
const END = Date.UTC(2026, 5, 30, 20);

let dir;
const zip = (name) => new File([readFileSync(join(dir, name))], name);

before(() => {
  dir = mkdtempSync(join(tmpdir(), "spotify-fixture-"));
  execFileSync(process.env.PYTHON || "python3", ["-I", join(here, "../fixtures/make_spotify_fixture.py"), dir]);
});
after(() => rmSync(dir, { recursive: true, force: true }));

function rejectsWith(code) {
  return (e) => e instanceof ExportError && e.code === code;
}

// Offsets read straight from the zip, to damage it in place.
function endOfDirectory(bytes) {
  const view = new DataView(bytes.buffer);
  let p = bytes.length - 22;
  while (view.getUint32(p, true) !== 0x06054b50) p--;
  return p;
}

function directoryEntries(bytes) {
  const view = new DataView(bytes.buffer);
  const eocd = endOfDirectory(bytes);
  const out = [];
  let p = view.getUint32(eocd + 16, true);
  for (let i = 0; i < view.getUint16(eocd + 10, true); i++) {
    const nameLength = view.getUint16(p + 28, true);
    out.push({ at: p, local: view.getUint32(p + 42, true), nameLength });
    p += 46 + nameLength + view.getUint16(p + 30, true) + view.getUint16(p + 32, true);
  }
  return out;
}

describe("zip", () => {
  test("lists files, skips folders, reads stored and deflated entries with data descriptors", async () => {
    const entries = readZip(readFileSync(join(dir, "extended.zip")));
    assert.deepEqual(entries.map((e) => e.name.split("/")[1]), [
      "Streaming_History_Audio_2021.json",
      "Streaming_History_Audio_2026.json",
      "Streaming_History_Video_2026.json",
      "ReadMeFirst_ExtendedStreamingHistory.pdf",
    ]);
    const text = new TextDecoder();
    for (const entry of entries.slice(0, 3)) {
      const bytes = await entry.read();
      assert.equal(bytes.length, entry.size);
      assert.ok(Array.isArray(JSON.parse(text.decode(bytes))));
    }
  });

  test("refuses what is not a zip, zip64 and encrypted entries", async () => {
    assert.throws(() => readZip(new Uint8Array(100)), rejectsWith("not_zip"));

    const bytes = new Uint8Array(readFileSync(join(dir, "account.zip")));

    const zip64 = bytes.slice();
    new DataView(zip64.buffer).setUint16(endOfDirectory(bytes) + 10, 0xffff, true);
    assert.throws(() => readZip(zip64), rejectsWith("zip64"));

    const encrypted = bytes.slice();
    new DataView(encrypted.buffer).setUint16(directoryEntries(bytes)[0].at + 8, 1, true);
    await assert.rejects(readZip(encrypted)[0].read(), rejectsWith("encrypted"));
  });

  test("a browser that cannot inflate says so, it does not report an empty export", async () => {
    const saved = globalThis.DecompressionStream;
    delete globalThis.DecompressionStream;
    try {
      await assert.rejects(analyseExport([zip("account.zip")]), rejectsWith("unsupported"));
    } finally {
      globalThis.DecompressionStream = saved;
    }
  });

  test("a damaged entry is an error, not a skipped file", async () => {
    const bytes = new Uint8Array(readFileSync(join(dir, "extended.zip")));
    // The first entry is the folder; the second holds the deflated 2021 history.
    const { local, nameLength } = directoryEntries(bytes)[1];
    const damaged = bytes.slice();
    const start = local + 30 + nameLength;
    for (let i = start; i < start + 40; i++) damaged[i] = 0xff;
    await assert.rejects(
      analyseExport([new File([damaged], "extended.zip")]),
      rejectsWith("corrupt"),
    );
  });
});

describe("the two formats", () => {
  test("extended history: artists, merged spellings, labels, ambient", async () => {
    const seen = [];
    const { payload, stats } = await analyseExport([zip("extended.zip")], (p) => seen.push(p));
    assert.equal(payload.format, "extended");
    assert.deepEqual(seen.at(-1), { file: 3, files: 3 }); // the PDF is not read
    assert.equal(stats.skipped, 0);
    // Podcast rows and the zero-length play are dropped; the video's music counts.
    assert.equal(payload.streams, 160 + 72 + 21 + 40 + 20 + 40 + 1);
    assert.equal(payload.artists_total, 7);
    assert.deepEqual([payload.period_from, payload.period_to], ["2021-05", "2026-06"]);

    const byName = Object.fromEntries(payload.artists.map((a) => [a.name, a]));
    assert.ok(!("i cani" in byName));
    assert.deepEqual(byName["I Cani"].albums, ["Glamour", "Aurora"]);
    assert.equal(byName["I Cani"].hours, 1.1); // 21 plays of 3 minutes
    assert.equal(byName["Vecchio Amore"].label, "storico");
    assert.equal(byName["Vecchio Amore"].hours_12m, 0);
    assert.equal(byName["Vecchio Amore"].last_year, 2021);
    assert.equal(byName["Marco Castello"].label, "ora");
    assert.equal(byName["Zen Sounds"].ambient, true);
    assert.equal(byName["Diodato"].ambient, false); // one "Fai rumore" among five songs
  });

  test("account data: no albums, podcasts and other files skipped", async () => {
    const { payload, stats } = await analyseExport([zip("account.zip")]);
    assert.equal(payload.format, "account");
    assert.equal(stats.skipped, 2);
    assert.deepEqual(payload.artists.map((a) => a.name).sort(), ["Marco Castello", "Tamango"]);
    for (const a of payload.artists) assert.deepEqual(a.albums, []);
  });

  test("loose JSON files work like the zip", async () => {
    const audio = readZip(readFileSync(join(dir, "extended.zip")))[1];
    const file = new File([await audio.read()], "Streaming_History_Audio_2026.json");
    const { payload } = await analyseExport([file]);
    assert.equal(payload.format, "extended");
    assert.ok(payload.artists.some((a) => a.name === "Marco Castello"));
  });

  test("both formats: the extended history wins, its year is not counted twice", async () => {
    const { payload } = await analyseExport([zip("account.zip"), zip("extended.zip")]);
    assert.equal(payload.format, "extended");
    assert.ok(!payload.artists.some((a) => a.name === "Tamango"));
  });

  test("nothing to read is an error", async () => {
    const pdf = new File(["%PDF"], "ReadMe.pdf");
    const other = new File(['{"username": "x"}'], "Userdata.json");
    await assert.rejects(analyseExport([pdf, other]), rejectsWith("no_streams"));
  });
});

describe("the payload", () => {
  // tests/test_spotify_import.py posts this same file to the server.
  // UPDATE_CONTRACT=1 npm run test:js rewrites it after a deliberate change.
  test("is the contract file the server tests use", async () => {
    const { payload } = await analyseExport([zip("extended.zip")]);
    const path = join(here, "../fixtures/spotify_payload.json");
    if (process.env.UPDATE_CONTRACT) writeFileSync(path, JSON.stringify(payload, null, 2) + "\n");
    assert.deepEqual(JSON.parse(readFileSync(path, "utf8")), payload);
  });

  test("carries only aggregates: no timestamps, addresses, devices or track titles", async () => {
    const { payload } = await analyseExport([zip("extended.zip")]);
    assert.deepEqual(Object.keys(payload).sort(), [
      "artists", "artists_total", "format", "period_from", "period_to", "streams",
    ]);
    for (const a of payload.artists) {
      assert.deepEqual(Object.keys(a).sort(), [
        "albums", "ambient", "hours", "hours_12m", "label", "last_year", "name", "score",
      ]);
    }
    const body = JSON.stringify(payload);
    for (const secret of ["192.0.2.44", "android", "trackdone", "spotify:", "Tormentone", "Fai rumore",
                          "Canzone 0", "2026-06-30", "T20:", "Podcast di prova"]) {
      assert.ok(!body.includes(secret), secret);
    }
  });

  test("keeps the artists covering 95% of the interest, at most 600", () => {
    const skewed = new Aggregator();
    for (let i = 0; i < 300; i++) {
      for (let k = 0; k < 4; k++) {
        skewed.add({ artist: `Artist ${i}`, track: `Track ${k}`, album: "", ms: 1e7 / (i + 1), t: END });
      }
    }
    const kept = buildPayload(skewed, "extended").artists;
    const mass = (rows) => rows.reduce((s, r) => s + r.score, 0);
    assert.ok(mass(kept) >= SEND_MASS - 1e-6);
    assert.ok(mass(kept.slice(0, -1)) < SEND_MASS);
    assert.ok(kept.length < 300);

    const flat = new Aggregator();
    for (let i = 0; i < 1000; i++) {
      for (let k = 0; k < 4; k++) flat.add({ artist: `Artist ${i}`, track: `Track ${k}`, album: "", ms: 1e6, t: END });
    }
    assert.equal(buildPayload(flat, "extended").artists.length, SEND_MAX);
  });
});

describe("the score", () => {
  function listen(agg, artist, { hours, monthsAgo = 0, tracks = 4, weights = null }) {
    const shares = weights || Array(tracks).fill(1 / tracks);
    shares.forEach((share, k) => {
      agg.add({ artist, track: `${artist} ${k}`, album: "", ms: hours * 3.6e6 * share, t: END - monthsAgo * MONTH });
    });
  }

  test("recency with a 12-month half-life, and the lifetime share for old loves", () => {
    const agg = new Aggregator();
    listen(agg, "Now", { hours: 1 });
    listen(agg, "Last year", { hours: 1, monthsAgo: 12 });
    listen(agg, "Long ago", { hours: 10, monthsAgo: 60 });
    const rows = Object.fromEntries(scoreArtists(agg).map((r) => [r.name, r]));

    // Computed here from the formula, not with the module's code.
    const decayed = { Now: 1, "Last year": 0.5, "Long ago": 10 / 32 };
    const lifetime = { Now: 1 / 12, "Last year": 1 / 12, "Long ago": 10 / 12 };
    const total = 1 + 0.5 + 10 / 32;
    const raw = Object.fromEntries(
      Object.keys(decayed).map((n) => [n, Math.max(decayed[n] / total, 0.25 * lifetime[n])]),
    );
    const mass = Object.values(raw).reduce((s, v) => s + v, 0);
    for (const name of Object.keys(raw)) assert.ok(Math.abs(rows[name].score - raw[name] / mass) < 1e-12, name);
    assert.deepEqual(
      ["Now", "Last year", "Long ago"].map((n) => rows[n].label),
      ["ora", "ora", "storico"],
    );
    assert.deepEqual(
      ["Now", "Last year", "Long ago"].map((n) => rows[n].hours_12m),
      [1, 0, 0],
    );
  });

  test("depth: one song halves an artist, four alike count in full", () => {
    const agg = new Aggregator();
    listen(agg, "Four", { hours: 2, tracks: 4 });
    listen(agg, "One", { hours: 2, tracks: 1 });
    listen(agg, "Uneven", { hours: 2, weights: [0.75, 0.25] });
    const rows = Object.fromEntries(scoreArtists(agg).map((r) => [r.name, r]));
    assert.ok(Math.abs(rows.One.score / rows.Four.score - 0.5) < 1e-12);
    // n_eff = 1 / (0.75² + 0.25²) = 1.6
    assert.ok(Math.abs(rows.Uneven.score / rows.Four.score - Math.sqrt(1.6 / 4)) < 1e-12);
  });

  test("ambient: half the time and three distinct titles", () => {
    function flag(titles, otherMs) {
      const agg = new Aggregator();
      for (const title of titles) agg.add({ artist: "X", track: title, album: "", ms: 1e6, t: END });
      if (otherMs) agg.add({ artist: "X", track: "Una canzone", album: "", ms: otherMs, t: END });
      return scoreArtists(agg)[0].ambient;
    }
    assert.equal(flag(["Rain Sounds", "Ocean Waves"], 0), false);
    assert.equal(flag(["Rain Sounds", "Ocean Waves", "Pioggia d'estate"], 3e6), true);
    assert.equal(flag(["Rain Sounds", "Ocean Waves", "Pioggia d'estate"], 4.6e6), false);
    assert.equal(flag(["Fai rumore"], 0), false);
  });

  test("names merge like the server's normalize_name", () => {
    assert.equal(normalizeName("  Màneskin "), "maneskin");
    assert.equal(normalizeName("I  Cani"), "i cani");
    assert.equal(normalizeName("Rareș"), "rares");
  });
});
