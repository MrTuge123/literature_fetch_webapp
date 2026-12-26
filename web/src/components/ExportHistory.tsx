import { useEffect, useRef, useState, type FormEvent } from "react";
import { errorText } from "../api";
import { allContent, type HistoryContent } from "../historyContent";
import { downloadHistory, type HistoryFormat } from "../historyDownload";
import type { HistoryRange } from "../historyExport";
import { Alert } from "./ui";

const formats = [
  ["markdown", "Markdown", "Recommended for AI-assisted research and notes."],
  ["json", "JSON", "Structured data for research agents and scripts."],
  ["jsonl", "JSONL", "All ranked papers, including those never sent. The time range uses the date each paper was last ranked."],
  ["pdf", "PDF", "A reading list with printable network diagrams."],
] as const;

const options: [keyof HistoryContent, string][] = [
  ["summaries", "Paper summaries"],
  ["metadata", "Publication metadata"],
  ["links", "Links and sources"],
  ["relevance", "Relevance scores"],
  ["citations", "Citation connections"],
  ["collaborations", "Author collaborations"],
  ["profile", "Research profile and preferences"],
];

export default function ExportHistory({ hasDeliveries }: { hasDeliveries: boolean }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const request = useRef<AbortController | null>(null);
  const [range, setRange] = useState<HistoryRange>("month");
  const [format, setFormat] = useState<HistoryFormat>(hasDeliveries ? "markdown" : "jsonl");
  const [content, setContent] = useState(allContent);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [download, setDownload] = useState("");

  const [, formatName, hint] = formats.find(([value]) => value === format)!;

  useEffect(() => () => request.current?.abort(), []);

  function close() {
    request.current?.abort();
    request.current = null;
    setBusy(false);
    setError("");
    dialog.current?.close();
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setBusy(true);
    setError("");
    try {
      const file = await downloadHistory(range, format, content, controller.signal);
      if (controller.signal.aborted) return;
      if (!file) {
        if (format === "jsonl") {
          setError(range === "all" ? "No papers have been ranked yet."
            : "No papers were ranked in this period. Try a longer time range.");
        } else {
          setError(range === "all" ? "No digests are available to export."
            : "No digests were delivered in this period. Try a longer time range.");
        }
        return;
      }
      setDownload(file);
      dialog.current?.close();
    } catch (e) {
      if (!controller.signal.aborted) setError(errorText(e));
    } finally {
      if (request.current === controller) {
        request.current = null;
        setBusy(false);
      }
    }
  }

  return (
    <>
      <button type="button" className="btn" aria-haspopup="dialog"
        onClick={() => { setDownload(""); dialog.current?.showModal(); }}>
        <svg aria-hidden="true" width="16" height="16" viewBox="0 0 24 24" fill="none"
          stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
          <path d="M12 3v12m-5-5 5 5 5-5M4 16v4h16v-4" />
        </svg>
        Export History
      </button>
      <span role="status" className={download ? "w-full break-words text-sm text-slate-600" : "sr-only"}>
        {download && `Download started for ${download}`}
      </span>
      <dialog ref={dialog} aria-labelledby="export-heading"
        onCancel={(event) => { event.preventDefault(); close(); }}
        className="m-auto w-[calc(100%-2rem)] max-w-xl rounded-xl bg-white text-slate-900 shadow-xl backdrop:bg-slate-950/40">
        <form onSubmit={submit} className="flex max-h-[calc(100dvh-3rem)] flex-col text-sm">
          <div className="flex items-center justify-between border-b border-slate-200 px-5 py-4 sm:px-6">
            <h2 id="export-heading" className="text-xl font-semibold">Export history</h2>
            <button type="button" aria-label="Close export" onClick={close}
              className="-my-2 -mr-2 rounded p-2.5 text-slate-500 hover:bg-slate-100">
              <svg aria-hidden="true" width="20" height="20" viewBox="0 0 20 20" fill="none"
                stroke="currentColor" strokeWidth="1.6" strokeLinecap="round">
                <path d="m5 5 10 10M5 15 15 5" />
              </svg>
            </button>
          </div>
          <div className="overflow-y-auto overscroll-contain px-5 py-4 sm:px-6 sm:py-5">
            <fieldset disabled={busy} className="min-w-0 space-y-4 sm:space-y-5">
              <div>
                <label className="label" htmlFor="export-range">Time range</label>
                <select id="export-range" className="input" value={range}
                  onChange={(event) => { setRange(event.target.value as HistoryRange); setError(""); }}>
                  <option value="week">Past week (7 days)</option>
                  <option value="month">Past month (30 days)</option>
                  <option value="three_months">Past 3 months (90 days)</option>
                  <option value="all">All history</option>
                </select>
              </div>
              <fieldset aria-describedby="format-hint">
                <legend className="label">File format</legend>
                <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
                  {formats.map(([value, label]) => (
                    <label key={value} className={`cursor-pointer rounded-md border py-2 text-center font-medium has-focus-visible:ring-2 has-focus-visible:ring-indigo-500 has-focus-visible:ring-offset-2 ${format === value
                      ? "border-indigo-600 bg-indigo-50 text-indigo-700" : "border-slate-300 text-slate-700 hover:bg-slate-50"}`}>
                      <input type="radio" name="format" className="sr-only" value={value}
                        checked={format === value} onChange={() => { setFormat(value); setError(""); }} />
                      {label}
                    </label>
                  ))}
                </div>
                <p className="hint mt-2" id="format-hint">{hint}</p>
              </fieldset>
              {format === "jsonl" ? (
                <div className="rounded-lg bg-slate-50 p-3 text-slate-700">
                  <p className="font-medium">One paper per line · 25 fixed fields</p>
                  <p className="mt-1">Includes available abstracts, summaries, scores, author metrics, links,
                    references and delivery dates. Your research profile is excluded.</p>
                </div>
              ) : (
                <fieldset>
                  <legend className="label">Include</legend>
                  <div className="grid gap-x-4 sm:grid-cols-2">
                    {options.map(([key, label]) => (
                      <label key={key} className={`flex cursor-pointer items-center gap-2.5 py-1.5 text-slate-700 sm:py-2 ${key === "profile" ? "sm:col-span-2" : ""}`}>
                        <input type="checkbox" className="size-4 shrink-0 accent-indigo-600" checked={content[key]}
                          onChange={(event) => setContent({ ...content, [key]: event.target.checked })} />
                        {label}
                      </label>
                    ))}
                  </div>
                  <p className="hint">Your profile includes saved searches and interests.</p>
                </fieldset>
              )}
            </fieldset>
          </div>
          <div className="space-y-3 border-t border-slate-200 px-5 py-4 sm:px-6">
            <span className="sr-only" role="status">{busy && `Preparing ${formatName} download`}</span>
            {error && <div role="alert"><Alert>{error}</Alert></div>}
            <div className="flex justify-end gap-3">
              <button type="button" className="btn px-3 sm:px-4" onClick={close}>Cancel</button>
              <button type="submit" className="btn btn-primary px-3 sm:px-4" disabled={busy}>
                {busy ? "Preparing…" : `Download ${formatName}`}
              </button>
            </div>
          </div>
        </form>
      </dialog>
    </>
  );
}
