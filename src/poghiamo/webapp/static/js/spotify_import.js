// Reads a Spotify data export on the user's device and reduces it to the little
// the server needs: per artist a name, an interest score and its label, hours
// listened and a few album titles. Timestamps, IP addresses, devices and track
// titles never leave this module. Pure ES module with no dependencies, so the
// same code runs in a browser worker and under `node --test`.

export const HALF_LIFE_MONTHS = 12;
// Weight of the lifetime share, so an old love heard little lately still ranks.
export const OLD_LOVE_WEIGHT = 0.25;
// The payload keeps the artists covering this share of the total interest.
export const SEND_MASS = 0.95;
export const SEND_MAX = 600;
export const ALBUMS_PER_ARTIST = 5;
const TEXT_MAX = 200;

const DAY_MS = 86400000;
const MONTH_MS = 30.44 * DAY_MS;
const YEAR_MS = 365 * DAY_MS;
// White noise, rain and sleep tracks. One "Fai rumore" must not flag Diodato,
// hence the share and the distinct titles asked for in isAmbient.
const AMBIENT_TITLE = /noise|rain|sounds?\b|loop(able|ing)|sleep|relax|waves|binaural|\d+ ?hz|rumore|pioggia/i;

const EXTENDED_FIELDS = ["ts", "ms_played", "master_metadata_album_artist_name", "master_metadata_track_name"];
const ACCOUNT_FIELDS = ["endTime", "artistName", "trackName", "msPlayed"];

export class ExportError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

// The same key as artist_search.normalize_name on the server, used here only
// to merge spellings ("I Cani", "i cani"). toLowerCase is close to Python's
// casefold; the server normalizes the names again anyway.
export function normalizeName(name) {
  return name.normalize("NFKD").replace(/\p{M}/gu, "").replace(/\s+/g, " ").trim().toLowerCase();
}

// Zip reading. Spotify writes deflated entries with data descriptors (flag 8),
// so sizes come from the central directory, never from the local headers.
// Zip64 is not supported: an export far below 4 GB has no reason to use it.

function findEndOfCentralDirectory(view) {
  const last = view.byteLength - 22;
  const first = Math.max(0, last - 65535);
  for (let p = last; p >= first; p--) {
    if (view.getUint32(p, true) === 0x06054b50) return p;
  }
  return -1;
}

export function readZip(buffer) {
  const bytes = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const eocd = bytes.length >= 22 ? findEndOfCentralDirectory(view) : -1;
  if (eocd < 0) throw new ExportError("not_zip", "not a zip file");
  const zip64 = () => new ExportError("zip64", "zip64 archives are not supported");
  if (eocd >= 20 && view.getUint32(eocd - 20, true) === 0x07064b50) throw zip64();
  const count = view.getUint16(eocd + 10, true);
  const offset = view.getUint32(eocd + 16, true);
  if (count === 0xffff || offset === 0xffffffff) throw zip64();

  const names = new TextDecoder();
  const entries = [];
  let p = offset;
  for (let i = 0; i < count; i++) {
    if (p + 46 > bytes.length || view.getUint32(p, true) !== 0x02014b50) {
      throw new ExportError("corrupt", "broken zip central directory");
    }
    const entry = {
      flags: view.getUint16(p + 8, true),
      method: view.getUint16(p + 10, true),
      compressedSize: view.getUint32(p + 20, true),
      size: view.getUint32(p + 24, true),
      localHeader: view.getUint32(p + 42, true),
    };
    const nameLength = view.getUint16(p + 28, true);
    const name = names.decode(bytes.subarray(p + 46, p + 46 + nameLength));
    p += 46 + nameLength + view.getUint16(p + 30, true) + view.getUint16(p + 32, true);
    if ([entry.compressedSize, entry.size, entry.localHeader].includes(0xffffffff)) throw zip64();
    if (name.endsWith("/")) continue;
    entries.push({ name, size: entry.size, read: () => readEntry(bytes, view, entry) });
  }
  return entries;
}

async function readEntry(bytes, view, entry) {
  if (entry.flags & 1) throw new ExportError("encrypted", "encrypted zip entry");
  const local = entry.localHeader;
  if (local + 30 > bytes.length || view.getUint32(local, true) !== 0x04034b50) {
    throw new ExportError("corrupt", "broken zip entry");
  }
  const start = local + 30 + view.getUint16(local + 26, true) + view.getUint16(local + 28, true);
  const data = bytes.subarray(start, start + entry.compressedSize);
  if (data.length !== entry.compressedSize) throw new ExportError("corrupt", "truncated zip entry");
  if (entry.method === 0) return data;
  if (entry.method !== 8) throw new ExportError("method", `unsupported zip method ${entry.method}`);
  // Safari before 16.4, for one: the user can still pick the unzipped files.
  if (typeof DecompressionStream === "undefined") {
    throw new ExportError("unsupported", "this browser cannot inflate zip entries");
  }
  const stream = new Blob([data]).stream().pipeThrough(new DecompressionStream("deflate-raw"));
  let out;
  try {
    out = new Uint8Array(await new Response(stream).arrayBuffer());
  } catch {
    throw new ExportError("corrupt", "zip entry that does not inflate");
  }
  if (out.length !== entry.size) throw new ExportError("corrupt", "zip entry of the wrong size");
  return out;
}

// The two export formats, told apart by their fields: the extended streaming
// history (every stream since the account was opened, with album) and the
// account data (the last year, no album). Any other JSON, podcasts included,
// is not a stream list and is skipped.

export function detectFormat(rows) {
  if (!Array.isArray(rows)) return null;
  const first = rows.find((r) => r && typeof r === "object");
  if (!first) return null;
  if (EXTENDED_FIELDS.every((f) => f in first)) return "extended";
  if (ACCOUNT_FIELDS.every((f) => f in first)) return "account";
  return null;
}

function text(value) {
  return typeof value === "string" ? value.trim() : "";
}

// One stream as the aggregator wants it, or null for rows without an artist
// (podcasts, audiobooks, video podcasts) and for plays of zero length.
export function toStream(format, row) {
  if (!row || typeof row !== "object") return null;
  let artist, track, album, ms, t;
  if (format === "extended") {
    artist = text(row.master_metadata_album_artist_name);
    track = text(row.master_metadata_track_name);
    album = text(row.master_metadata_album_album_name);
    ms = row.ms_played;
    t = Date.parse(row.ts);
  } else {
    artist = text(row.artistName);
    track = text(row.trackName);
    album = "";
    ms = row.msPlayed;
    // "2024-01-15 13:45", in UTC.
    t = Date.parse(text(row.endTime).replace(" ", "T") + ":00Z");
  }
  if (!artist || !(ms > 0) || Number.isNaN(t)) return null;
  return { artist, track, album, ms, t };
}

export class Aggregator {
  constructor() {
    this.artists = new Map();
    this.streams = 0;
    this.first = Infinity;
    this.last = -Infinity;
  }

  add({ artist, track, album, ms, t }) {
    const key = normalizeName(artist);
    if (!key) return;
    let a = this.artists.get(key);
    if (!a) {
      a = {
        spellings: new Map(), times: [], plays: [], ms: 0,
        tracks: new Map(), albums: new Map(), ambientMs: 0, ambientTitles: new Set(),
      };
      this.artists.set(key, a);
    }
    a.spellings.set(artist, (a.spellings.get(artist) || 0) + ms);
    a.times.push(t);
    a.plays.push(ms);
    a.ms += ms;
    a.tracks.set(track, (a.tracks.get(track) || 0) + ms);
    if (album) a.albums.set(album, (a.albums.get(album) || 0) + ms);
    if (track && AMBIENT_TITLE.test(track)) {
      a.ambientMs += ms;
      a.ambientTitles.add(track.toLowerCase());
    }
    this.streams += 1;
    if (t < this.first) this.first = t;
    if (t > this.last) this.last = t;
  }

  addRows(format, rows) {
    for (const row of rows) {
      const stream = toStream(format, row);
      if (stream) this.add(stream);
    }
  }
}

function topKeys(map, n) {
  return [...map.entries()].sort((x, y) => y[1] - x[1]).slice(0, n).map(([k]) => k);
}

// n_eff, the inverse Simpson index of the artist's time over its tracks: 1 for
// an artist heard through one song, k for k songs heard alike.
function effectiveTracks(a) {
  let sum = 0;
  for (const ms of a.tracks.values()) sum += (ms / a.ms) ** 2;
  return sum ? 1 / sum : 0;
}

function isAmbient(a) {
  return a.ambientMs / a.ms >= 0.5 && a.ambientTitles.size >= 3;
}

// Every value is relative to the export itself (its last stream, its total
// listening), so a one-year export and a lifetime one, a heavy listener and a
// light one, are scored alike with no hours thresholds.
export function scoreArtists(agg) {
  const end = agg.last;
  const rows = [];
  let total = 0;
  let totalDecayed = 0;
  for (const a of agg.artists.values()) {
    let decayed = 0;
    let lastYear = 0;
    let latest = -Infinity;
    for (let i = 0; i < a.times.length; i++) {
      const age = end - a.times[i];
      decayed += a.plays[i] * 0.5 ** (age / MONTH_MS / HALF_LIFE_MONTHS);
      if (age < YEAR_MS) lastYear += a.plays[i];
      if (a.times[i] > latest) latest = a.times[i];
    }
    total += a.ms;
    totalDecayed += decayed;
    rows.push({ a, decayed, lastYear, latest });
  }

  const scored = rows.map(({ a, decayed, lastYear, latest }) => {
    const recent = decayed / totalDecayed;
    const old = OLD_LOVE_WEIGHT * (a.ms / total);
    const depth = Math.min(1, Math.sqrt(effectiveTracks(a) / 4));
    return {
      name: topKeys(a.spellings, 1)[0],
      raw: Math.max(recent, old) * depth,
      label: recent >= old ? "ora" : "storico",
      hours: a.ms / 3.6e6,
      hours_12m: lastYear / 3.6e6,
      albums: topKeys(a.albums, ALBUMS_PER_ARTIST),
      ambient: isAmbient(a),
      last_year: new Date(latest).getUTCFullYear(),
    };
  });
  const mass = scored.reduce((sum, r) => sum + r.raw, 0);
  for (const r of scored) {
    r.score = r.raw / mass;
    delete r.raw;
  }
  return scored.sort((x, y) => y.score - x.score || y.hours - x.hours || x.name.localeCompare(y.name));
}

function month(t) {
  return new Date(t).toISOString().slice(0, 7);
}

function round(value, digits) {
  const f = 10 ** digits;
  return Math.round(value * f) / f;
}

// What POST /api/import receives, and nothing else.
export function buildPayload(agg, format) {
  const ranked = scoreArtists(agg);
  const kept = [];
  let mass = 0;
  for (const r of ranked) {
    if (mass >= SEND_MASS || kept.length >= SEND_MAX) break;
    kept.push(r);
    mass += r.score;
  }
  return {
    format,
    period_from: month(agg.first),
    period_to: month(agg.last),
    streams: agg.streams,
    artists_total: ranked.length,
    artists: kept.map((r) => ({
      name: r.name.slice(0, TEXT_MAX),
      score: round(r.score, 6),
      label: r.label,
      hours: round(r.hours, 1),
      hours_12m: round(r.hours_12m, 1),
      albums: r.albums.map((t) => t.slice(0, TEXT_MAX)),
      ambient: r.ambient,
      last_year: r.last_year,
    })),
  };
}

// The whole analysis over what the user picked: zips and loose JSON files, as
// File objects or anything with a name and arrayBuffer(). Files are read one
// at a time. When both formats are present the extended history wins, since
// it already holds the account data's year.
export async function analyseExport(files, onProgress = () => {}) {
  const sources = [];
  for (const file of files) {
    const lower = file.name.toLowerCase();
    if (lower.endsWith(".zip")) {
      for (const entry of readZip(await file.arrayBuffer())) {
        if (entry.name.toLowerCase().endsWith(".json")) sources.push(entry);
      }
    } else if (lower.endsWith(".json")) {
      sources.push({ name: file.name, read: async () => new Uint8Array(await file.arrayBuffer()) });
    }
  }

  const decoder = new TextDecoder();
  const aggregators = { extended: new Aggregator(), account: new Aggregator() };
  let skipped = 0;
  for (let i = 0; i < sources.length; i++) {
    onProgress({ file: i + 1, files: sources.length });
    let rows;
    try {
      rows = JSON.parse(decoder.decode(await sources[i].read()));
    } catch (e) {
      if (e instanceof ExportError) throw e;
      skipped += 1;
      continue;
    }
    const format = detectFormat(rows);
    if (format) aggregators[format].addRows(format, rows);
    else skipped += 1;
  }

  const format = ["extended", "account"].find((f) => aggregators[f].streams > 0);
  if (!format) throw new ExportError("no_streams", "no listening history in these files");
  const agg = aggregators[format];
  let hours = 0;
  for (const a of agg.artists.values()) hours += a.ms / 3.6e6;
  return { payload: buildPayload(agg, format), stats: { files: sources.length, skipped, hours } };
}
