import { afterEach, expect, it, vi } from "vitest";
import { api } from "./api";
import { pdfDefinition } from "./historyPdf";
import { networkPanels, networkSvg } from "./historyPdfGraph";
import { allContent, selectHistory, type HistoryContent } from "./historyContent";
import { downloadHistory, historyFile, saveHistoryFile } from "./historyDownload";
import { loadResearchHistory, type Publication, type ResearchHistory } from "./historyExport";

vi.mock("./api", () => ({ api: vi.fn() }));
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.mocked(api).mockReset();
});

function paper(id: string, title: string): Omit<Publication, "id"> {
  return {
    aliases: ["10.1/" + id, "openalex:W" + id], doi: "10.1/" + id, pmid: null, arxiv_id: null,
    openalex_id: "W" + id, title, link: "https://example.org/article_(v1)", sources: ["Source X"],
    journal: "Journal Y", year: 2024, publication_date: null,
    authors: ["Byline Z"], author_coverage: "key", researchers: [], references: null,
    review_tagged: true, databanks: [{ bank: "GEO", ids: ["GSE" + id] }],
  };
}

async function history() {
  const later = paper("2", "β | Cells");
  later.references = ["W1"];
  later.researchers = [{ id: "A1", name: "Lee" }, { id: "A2", name: "Lee" }];
  const earlier = paper("1", "Early *result*");
  earlier.link = "javascript:alert(1)";
  vi.mocked(api).mockResolvedValueOnce({
    schema_version: 1, export_date: "2026-10-31", next_cursor: null,
    range: { preset: "month", start: "2026-10-02", end: "2026-10-31" },
    profile: {
      name: "Private profile", topic: "Spatial research", interest: null, query: null, journals: [],
      sources: { pubmed: { enabled: true, query: "brain AND cells" } }, days_back: 7, max_papers: 5,
      ranking: { key_words: ["neuron"], preferred_authors: [], preferred_journals: [],
        min_relevance: 3, min_author_h_index: 0, min_journal_citedness: 0 },
    },
    records: [
      { date: "2026-10-17", rank: 1, summary: "Original α\nSecond line", relevance: 0, publication: later },
      { date: "2026-10-10", rank: 1, summary: null, relevance: null, publication: earlier },
    ],
  });
  return loadResearchHistory("month");
}

async function files(h: ResearchHistory, selection?: Partial<HistoryContent>) {
  const json = await historyFile(h, "json", selection);
  const md = await historyFile(h, "markdown", selection);
  return { data: JSON.parse(await json.text()), markdown: await md.text() };
}

it("downloads the complete v1 model by default and renders the same history chronologically", async () => {
  const h = await history();
  const { data, markdown } = await files(h);
  expect(data).toEqual(h);
  expect(vi.mocked(api)).toHaveBeenCalledTimes(1);
  expect(markdown.indexOf("## 2026-10-10")).toBeLessThan(markdown.indexOf("## 2026-10-17"));
  for (const text of ["2026-10-02 through 2026-10-31", "Exported 2026-10-31 UTC", "brain AND cells",
    "Original α  \nSecond line", "0/10", "Key authors only", "2024 (year only)", "Summary unavailable.",
    "[Original publication](<https://example.org/article_(v1)>)", "[10.1/2](<https://doi.org/10.1/2>)",
    "Reference data unavailable for P1.", "| P2 · β \\| Cells | P1 · Early \\*result\\* |",
    "| Lee (openalex:A1) | Lee (openalex:A2) | P2 |"]) expect(markdown).toContain(text);
  expect(markdown).not.toContain("javascript:");
});

it("keeps joins intact when publication links and identifier aliases are excluded", async () => {
  const h = await history();
  const { data, markdown } = await files(h, { links: false });
  const [a, b] = data.publications;
  expect(a.id).toMatch(/^paper:[0-9a-f]{64}$/);
  expect(a.id).not.toEqual(b.id);
  expect(data.digests[0].papers[0].publication_id).toBe(a.id);
  expect(data.graph.edges[0]).toMatchObject({ source: b.id, target: a.id });
  expect(data.graph.edges[1].provenance.publication_ids).toEqual([b.id]);
  expect(data.graph.nodes.find((n: { id: string }) => n.id === "openalex:A1").publication_ids).toEqual([b.id]);
  expect(JSON.stringify(data) + markdown).not.toMatch(/10\.1\/|example\.org|Source X|W1|W2|javascript:/);
  expect((await files(h, { links: false })).data).toEqual(data);
  expect((await files(h)).data).toEqual(h);
});

it("omits each optional section independently in both formats", async () => {
  const h = await history();
  const checks: Record<keyof HistoryContent, RegExp> = {
    summaries: /Original α|\*\*Summary\*\*|"summary"/,
    relevance: /0\/10|"relevance"|\*\*Relevance\*\*/,
    metadata: /Journal Y|Byline Z|2024|author_coverage|review_tagged/,
    links: /Source X|10\.1\/|example\.org|databanks|GSE/,
    profile: /Private profile|Spatial research|brain AND cells|"profile"/,
    citations: /reference_coverage|"references"|referenced_works|"citation"|## Citations/,
    collaborations: /openalex:A1|"researchers"|coauthorship|## Author collaborations/,
  };
  for (const [key, pattern] of Object.entries(checks)) {
    const { data, markdown } = await files(h, { [key]: false });
    expect(JSON.stringify(data) + markdown).not.toMatch(pattern);
    expect(markdown).toContain("β");
    if (key === "citations") expect(data.graph.edges[0].type).toBe("coauthorship");
    if (key === "collaborations") expect(data.graph.edges[0].type).toBe("citation");
  }
  const none = Object.fromEntries(Object.keys(allContent).map((key) => [key, false]));
  const { data, markdown } = await files(h, none);
  expect(data).not.toHaveProperty("graph");
  expect(Object.keys(data.publications[0])).toEqual(["id", "title"]);
  expect(Object.keys(data.digests[0].papers[0])).toEqual(["publication_id", "rank"]);
  expect(markdown).not.toContain("## Research profile");
});

it("handles empty history and keeps stored Markdown and HTML inert", async () => {
  const h = await history();
  h.digests[0].papers[0].summary = "## New header\n![tracking](https://example.org) <img src=x>";
  const { markdown } = await files(h);
  expect(markdown).not.toMatch(/\n## New header|!\[tracking\]|<img/);
  expect(markdown).toContain("&lt;img src=x&gt;");
  const empty = await files({ ...h, profile: null, digests: [], publications: [], graph: { nodes: [], edges: [] } });
  expect(empty.markdown).toContain("No digests were delivered");
  expect(empty.markdown).toContain("No saved research profile");
  expect(empty.data.publications).toEqual([]);
});

function browser() {
  const anchor = { href: "", download: "", click: vi.fn(), remove: vi.fn() };
  vi.stubGlobal("document", { createElement: () => anchor, body: { append: vi.fn() } });
  const create = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:test");
  const revoke = vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
  return { anchor, create, revoke };
}

it.each([["json", "json", "application/json"], ["markdown", "md", "text/markdown"]] as const)(
  "starts a %s download and releases the temporary URL", async (format, extension, mime) => {
    const h = await history();
    const { anchor, create, revoke } = browser();
    vi.useFakeTimers();
    saveHistoryFile(await historyFile(h, format));
    expect(create.mock.calls[0][0]).toMatchObject({ type: mime + ";charset=utf-8" });
    expect(anchor.download).toBe("litfetch-history-month-2026-10-31." + extension);
    expect(anchor.href).toBe("blob:test");
    expect(anchor.click).toHaveBeenCalledOnce();
    expect(anchor.remove).toHaveBeenCalledOnce();
    expect(revoke).not.toHaveBeenCalled();
    vi.runAllTimers();
    expect(revoke).toHaveBeenCalledWith("blob:test");
  },
);

it("downloads ranked papers as UTF-8 JSONL with one line per record, even without deliveries", async () => {
  const { create, anchor } = browser();
  const page = {
    schema_version: 1, view: "ranked", export_date: "2026-10-31",
    range: { preset: "month", start: "2026-10-02", end: "2026-10-31" },
  };
  const cursor = { after: "HIST#1", as_of: page.export_date, scope: "ranked" };
  const first = { first_seen: "2026-10-10", rank: 1, posted_at: null, title: "β 研究", abstract: "a\nb", score: 0 };
  const second = { ...first, title: "A second paper", rank: 2, summary: null };
  vi.mocked(api).mockResolvedValueOnce({ ...page, records: [], next_cursor: cursor })
    .mockResolvedValueOnce({ ...page, records: [second], next_cursor: { ...cursor, after: "HIST#2" } })
    .mockResolvedValueOnce({ ...page, records: [first], next_cursor: null });
  const name = await downloadHistory("month", "jsonl");
  expect(name).toBe("litfetch-ranked-month-2026-10-31.jsonl");
  expect(anchor.download).toBe(name);
  expect(api).toHaveBeenNthCalledWith(2, "POST", "/me/history/export",
    { view: "ranked", range: "month", cursor }, undefined);
  const file = create.mock.calls[0][0] as File;
  expect(file.type).toBe("application/x-ndjson;charset=utf-8");
  const lines = (await file.text()).split("\n");
  expect(lines.pop()).toBe("");
  expect(lines.map(line => JSON.parse(line))).toEqual([first, second]);
});

it("never downloads empty, partial or delivered-only data as ranked JSONL", async () => {
  const { create } = browser();
  const page = {
    schema_version: 1, view: "ranked", export_date: "2026-10-31", records: [], next_cursor: null,
    range: { preset: "all", start: null, end: "2026-10-31" },
  };
  vi.mocked(api).mockResolvedValueOnce(page);
  expect(await downloadHistory("all", "jsonl")).toBeNull();
  vi.mocked(api).mockResolvedValueOnce({ ...page, view: undefined });
  await expect(downloadHistory("all", "jsonl")).rejects.toThrow("restart");
  vi.mocked(api).mockResolvedValueOnce({ ...page, records: [{ rank: 1 }], next_cursor: { after: "HIST#1" } })
    .mockRejectedValueOnce(new Error("offline"));
  await expect(downloadHistory("all", "jsonl")).rejects.toThrow("offline");
  expect(create).not.toHaveBeenCalled();
});

it("propagates retrieval errors without starting a download", async () => {
  const { create } = browser();
  vi.mocked(api).mockRejectedValueOnce(new Error("offline"));
  await expect(downloadHistory("month", "json")).rejects.toThrow("offline");
  expect(create).not.toHaveBeenCalled();
});

it.each([
  ["week", "2026-10-25"], ["month", "2026-10-02"],
  ["three_months", "2026-08-03"], ["all", null],
] as const)("downloads every format for %s after a filtered page", async (preset, start) => {
  const { create, anchor } = browser();
  const end = "2026-10-31", date = start ?? "2024-01-01";
  const range = { preset, start, end };
  const cursor = { after: "HIST#100", as_of: end, scope: "test" };
  const page = { schema_version: 1, export_date: end, range, profile: null };
  const publication = paper("1", "First delivery");
  const record = { date, rank: 1, summary: "Saved summary", relevance: 4, publication };
  for (const [format, ext] of [["markdown", "md"], ["json", "json"], ["pdf", "pdf"]] as const) {
    vi.mocked(api).mockClear().mockResolvedValueOnce({ ...page, records: [], next_cursor: cursor })
      .mockResolvedValueOnce({ ...page, records: [record], next_cursor: null });
    const name = `litfetch-history-${preset}-${end}.${ext}`;
    expect(await downloadHistory(preset, format)).toBe(name);
    expect(anchor.download).toBe(name);
    expect(api).toHaveBeenCalledTimes(2);
    expect(api).toHaveBeenNthCalledWith(1, "POST", "/me/history/export", { range: preset, cursor: null }, undefined);
    expect(api).toHaveBeenNthCalledWith(2, "POST", "/me/history/export", { range: preset, cursor }, undefined);
    const file = create.mock.lastCall![0] as File;
    const text = await file.text();
    if (format === "json") {
      expect(JSON.parse(text)).toMatchObject({ range, digests: [{ date, papers: [{ summary: record.summary }] }] });
    } else if (format === "markdown") {
      expect(text).toContain(start ? `${start} through ${end}` : `All history through ${end}`);
      expect(text).toContain(`## ${date}`);
      expect(text).toContain(record.summary);
    } else {
      expect(text.startsWith("%PDF-")).toBe(true);
      expect(text).toContain("https://doi.org/10.1/1");
      expect(text.trimEnd().endsWith("%%EOF")).toBe(true);
    }
  }
  expect(anchor.click).toHaveBeenCalledTimes(3);
});

it("keeps format selections and graph references consistent across all 128 combinations", async () => {
  const h = await history();
  const keys = Object.keys(allContent) as (keyof HistoryContent)[];
  const markers: Record<keyof HistoryContent, string> = {
    summaries: "Original α", metadata: "Journal Y", links: "Source X", relevance: "Relevance 0/10",
    profile: "Private profile", citations: "## Citations", collaborations: "## Author collaborations",
  };
  for (let mask = 0; mask < 2 ** keys.length; mask++) {
    const include = { ...allContent };
    keys.forEach((key, i) => include[key] = Boolean(mask & (1 << i)));
    const { data, markdown } = await files(h, include);
    const pdf = JSON.stringify(pdfDefinition(await selectHistory(h, include)).content);
    const pdfMarkers = { ...markers, summaries: "Second line", citations: "Citations", collaborations: "Coauthorship" };
    for (const key of keys) expect(pdf.includes(pdfMarkers[key]), key).toBe(include[key]);
    for (const key of keys) expect(markdown.includes(markers[key])).toBe(include[key]);
    const [paper] = data.publications;
    const [entry] = data.digests[0].papers;
    expect("profile" in data).toBe(include.profile);
    expect("summary" in entry).toBe(include.summaries);
    expect("relevance" in entry).toBe(include.relevance);
    expect("journal" in paper).toBe(include.metadata);
    expect("doi" in paper).toBe(include.links);
    expect("references" in paper).toBe(include.links && include.citations);
    expect("researchers" in paper).toBe(include.collaborations);
    expect("graph" in data).toBe(include.citations || include.collaborations);
    if (!data.graph) continue;
    const ids = new Set(data.graph.nodes.map((n: { id: string }) => n.id));
    expect(data.graph.edges).toHaveLength(Number(include.citations) + Number(include.collaborations));
    for (const e of data.graph.edges) {
      expect(ids.has(e.source) && ids.has(e.target)).toBe(true);
      for (const id of e.provenance.publication_ids ?? []) expect(ids.has(id)).toBe(true);
    }
  }
});

it("generates a real multilingual PDF with safe publication and DOI links", async () => {
  const h = await history();
  h.publications[0].authors = ["张伟", "김민수", "山田太郎"];
  h.publications[0].title = "Cells <script> & ΔT";
  const file = await historyFile(h, "pdf");
  expect(file.name).toBe("litfetch-history-month-2026-10-31.pdf");
  expect(file.type).toBe("application/pdf");
  const pdf = await file.text();
  expect(pdf.startsWith("%PDF-")).toBe(true);
  expect(pdf.trimEnd().endsWith("%%EOF")).toBe(true);
  expect(pdf).toContain("https://doi.org/10.1/1");
  expect(pdf).toContain("https://example.org/article_");
  expect(pdf).not.toContain("javascript:");
  expect(await (await historyFile(h, "pdf", { links: false })).text()).not.toContain("/URI");
});

it("draws only direct citations with arrows and keeps labels out of SVG markup", async () => {
  const h = await history();
  h.graph.nodes[0].label = "Danger <image href='external'/>";
  const def = pdfDefinition(await selectHistory(h));
  const svg = JSON.stringify(def.content).match(/<svg.*?<\/svg>/g)!;
  expect(svg).toHaveLength(2);
  expect(svg[0]).toContain("<path");
  expect(svg[1]).not.toContain("<path");
  expect(svg.join("")).not.toContain("<image");
  expect(JSON.stringify(def.content)).toContain("Reference list unavailable for paper 1");
});

it("retains every edge across bounded panels and separates reciprocal arrows", async () => {
  const { graph } = await history();
  const edge = graph.edges[0];
  const edges = Array.from({ length: 40 }, (_, i) => ({ ...edge, target: "paper" + i }));
  const panels = networkPanels(edges);
  expect(panels.flatMap((p) => p.edges)).toEqual(edges);
  expect(panels.every((p) => p.ids.length <= 8 && p.edges.length <= 9)).toBe(true);
  const pair = networkPanels([edge, { ...edge, source: edge.target, target: edge.source }])[0];
  const svg = networkSvg(pair, new Map([[edge.source, "1"], [edge.target, "2"]]));
  expect(svg.match(/translate\(0 5\)/g)).toHaveLength(2);
  expect(svg.match(/<path/g)).toHaveLength(2);
});

it("supports empty reports, absent references and summaries longer than one page", async () => {
  const h = await history();
  const empty = { ...h, profile: null, publications: [], digests: [], graph: { nodes: [], edges: [] } };
  const def = pdfDefinition(await selectHistory(empty));
  expect(JSON.stringify(def.content)).toContain("No digests");
  expect(JSON.stringify(def.content)).not.toContain("<svg");
  h.digests[0].papers[0].summary = "Long summary sentence. ".repeat(600);
  const pdf = await (await historyFile(h, "pdf", { citations: false, collaborations: false })).text();
  expect(pdf.match(/\/Type \/Page\b/g)!.length).toBeGreaterThan(2);
});

it("lets the dialog offer another range without downloading an empty file", async () => {
  const { create } = browser();
  vi.mocked(api).mockResolvedValueOnce({
    schema_version: 1, export_date: "2026-10-31", next_cursor: null, profile: null, records: [],
    range: { preset: "week", start: "2026-10-25", end: "2026-10-31" },
  });
  expect(await downloadHistory("week", "markdown")).toBeNull();
  expect(create).not.toHaveBeenCalled();
});

it("does not save a file if cancelled during generation", async () => {
  const { create } = browser();
  const controller = new AbortController();
  const digest = crypto.subtle.digest.bind(crypto.subtle);
  vi.spyOn(crypto.subtle, "digest").mockImplementationOnce((algorithm, data) => {
    controller.abort();
    return digest(algorithm, data);
  });
  const h = await history();
  const p = h.publications[0];
  vi.mocked(api).mockResolvedValueOnce({
    schema_version: 1, export_date: h.export_date, range: h.range, next_cursor: null, profile: null,
    records: [{ date: h.digests[0].date, rank: 1, summary: null, relevance: null, publication: p }],
  });
  await expect(downloadHistory("month", "json", { links: false }, controller.signal))
    .rejects.toMatchObject({ name: "AbortError" });
  expect(create).not.toHaveBeenCalled();
});
