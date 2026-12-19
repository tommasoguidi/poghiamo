// Runs the export analysis off the main thread, so the page stays responsive
// while a phone parses a hundred megabytes of listening history. The module is
// imported with this script's own ?v=, so a deploy refreshes both together.
const lib = import(`./spotify_import.js${new URL(import.meta.url).search}`);

self.onmessage = async (event) => {
  const { analyseExport, ExportError } = await lib;
  try {
    const result = await analyseExport(event.data.files, (progress) => {
      self.postMessage({ type: "progress", ...progress });
    });
    self.postMessage({ type: "done", ...result });
  } catch (e) {
    const code = e instanceof ExportError ? e.code : "unexpected";
    self.postMessage({ type: "error", code, message: String((e && e.message) || e) });
  }
};
