import { selectHistory, type HistoryContent } from "./historyContent";
import { loadRankedHistory, loadResearchHistory, type HistoryRange, type ResearchHistory } from "./historyExport";
import { historyMarkdown } from "./historyMarkdown";

export type HistoryFormat = "markdown" | "json" | "pdf" | "jsonl";

// Separate generation from the browser action so a caller can reuse a loaded
// history for more than one format without repeating API requests.
export async function historyFile(history: ResearchHistory, format: Exclude<HistoryFormat, "jsonl">, content?: Partial<HistoryContent>) {
  const selected = await selectHistory(history, content);
  const base = `litfetch-history-${history.range.preset}-${history.export_date}`;
  if (format === "pdf") {
    const { historyPdf } = await import("./historyPdf");
    return new File([await historyPdf(selected)], base + ".pdf", { type: "application/pdf" });
  }
  if (format === "json") {
    return new File([JSON.stringify(selected.data, null, 2), "\n"], base + ".json", { type: "application/json;charset=utf-8" });
  }
  return new File([historyMarkdown(selected)], base + ".md", { type: "text/markdown;charset=utf-8" });
}

export function saveHistoryFile(file: File) {
  const anchor = document.createElement("a");
  const url = URL.createObjectURL(file);
  try {
    anchor.href = url;
    anchor.download = file.name;
    anchor.hidden = true;
    document.body.append(anchor);
    anchor.click();
  } finally {
    anchor.remove();
    // Let the browser start consuming the download before releasing the URL.
    setTimeout(() => URL.revokeObjectURL(url), 30_000);
  }
}

// Return null for an empty range so the dialog can offer another range.
export async function downloadHistory(
  range: HistoryRange, format: HistoryFormat, content?: Partial<HistoryContent>, signal?: AbortSignal,
) {
  let file: File;
  if (format === "jsonl") {
    const { date, rows } = await loadRankedHistory(range, signal);
    if (!rows.length) return null;
    file = new File(rows.map(row => JSON.stringify(row) + "\n"),
      `litfetch-ranked-${range}-${date}.jsonl`, { type: "application/x-ndjson;charset=utf-8" });
  } else {
    const history = await loadResearchHistory(range, signal);
    if (!history.digests.length) return null;
    file = await historyFile(history, format, content);
  }
  signal?.throwIfAborted();
  saveHistoryFile(file);
  return file.name;
}
