import { beforeEach, expect, it, vi } from "vitest";
import { api } from "./api";
import { loadResearchHistory, type Publication } from "./historyExport";

vi.mock("./api", () => ({ api: vi.fn() }));
const request = vi.mocked(api);
beforeEach(() => request.mockReset());

const page = {
  schema_version: 1, export_date: "2026-12-17",
  range: { preset: "all", start: null, end: "2026-12-17" },
  records: [], profile: null, next_cursor: null,
};
const cursor = { after: "HIST#1", as_of: page.export_date, scope: "test" };

function row(date: string, rank: number, aliases: string[], extra: Partial<Publication> = {}) {
  const publication: Omit<Publication, "id"> = {
    title: "Paper", aliases, journal: null, year: null, publication_date: null, link: null,
    sources: [], authors: [], author_coverage: "unknown", researchers: [], references: null,
    doi: null, pmid: null, arxiv_id: null, openalex_id: null, review_tagged: null, databanks: null, ...extra,
  };
  return { date, rank, publication, summary: "Original\nsummary", relevance: 0 };
}

it("continues past filtered pages and keeps the initial profile out of subsequent requests", async () => {
  const profile = { topic: "Spatial data" };
  request.mockResolvedValueOnce({ ...page, profile, next_cursor: cursor })
    .mockResolvedValueOnce({ ...page, records: [row("2026-01-02", 1, ["12"], { pmid: "12" })] });
  const result = await loadResearchHistory("all");
  expect(request).toHaveBeenNthCalledWith(2, "POST", "/me/history/export", { range: "all", cursor }, undefined);
  expect(result.profile).toEqual(profile);
  expect(result.digests[0].papers[0]).toEqual({
    rank: 1, publication_id: "pmid:12", summary: "Original\nsummary", relevance: 0,
  });
  expect(result).not.toHaveProperty("next_cursor");
});

it("joins aliases across pages before ordering digest entries and preserves distinct summaries", async () => {
  const early = "2025-01-01", late = "2026-01-01";
  request.mockResolvedValueOnce({ ...page, next_cursor: cursor, records: [
    row(late, 2, ["10.1/x"], { doi: "10.1/x", sources: ["PubMed"], year: 2025 }),
    row(late, 1, ["99"], { pmid: "99" }),
    row(early, 1, ["77"], { pmid: "77", references: ["W1"], authors: ["Lee"], author_coverage: "key" }),
  ] }).mockResolvedValueOnce({ ...page, records: [
    { ...row(early, 1, ["77", "10.1/x"], { sources: ["OpenAlex"] }), summary: null },
    { ...row(late, 2, ["77"]), summary: "Second version" },
  ] });
  const result = await loadResearchHistory("all");
  expect(result.publications).toHaveLength(2);
  expect(result.publications[0]).toMatchObject({
    id: "doi:10.1/x", pmid: "77", year: 2025, authors: ["Lee"], references: ["W1"],
  });
  expect(result.publications[0].sources.sort()).toEqual(["OpenAlex", "PubMed"]);
  expect(result.digests.map((d) => d.date)).toEqual([early, late]);
  expect(result.digests[1].papers.map((p) => p.publication_id)).toEqual(["pmid:99", "doi:10.1/x"]);
  expect(result.digests[0].papers[0].summary).toBe("Original\nsummary");
});

it("keeps a review label and every data link when rows of one paper merge", async () => {
  request.mockResolvedValueOnce({ ...page, records: [
    row("2026-01-01", 1, ["77"], { pmid: "77", review_tagged: true, databanks: [{ bank: "GEO", ids: ["GSE1"] }] }),
    row("2026-01-08", 1, ["77"], { pmid: "77", review_tagged: false, databanks: [
      { bank: "GEO", ids: ["GSE1", "GSE2"] }, { bank: "figshare", ids: ["10.6084/m9.figshare.1"] }] }),
    row("2026-01-08", 2, ["88"], { pmid: "88" }),
  ] });
  const [merged, unknown] = (await loadResearchHistory("all")).publications;
  expect(merged).toMatchObject({ id: "pmid:77", review_tagged: true, databanks: [
    { bank: "GEO", ids: ["GSE1", "GSE2"] }, { bank: "figshare", ids: ["10.6084/m9.figshare.1"] }] });
  expect(unknown).toMatchObject({ id: "pmid:88", review_tagged: null, databanks: null });
});

it("returns empty collections when there are no deliveries", async () => {
  request.mockResolvedValueOnce(page);
  expect(await loadResearchHistory("all")).toEqual({
    schema_version: 1, range: page.range, export_date: page.export_date, profile: null, digests: [], publications: [],
    graph: { nodes: [], edges: [] },
  });
});

it("never returns a partial export after an API failure or a schema change", async () => {
  request.mockResolvedValueOnce({ ...page, next_cursor: cursor }).mockRejectedValueOnce(new Error("offline"));
  await expect(loadResearchHistory("all")).rejects.toThrow("offline");
  request.mockResolvedValueOnce({ ...page, schema_version: 2 });
  await expect(loadResearchHistory("all")).rejects.toThrow("restart");
});

it("stops if the server returns a non-advancing cursor", async () => {
  request.mockResolvedValue({ ...page, next_cursor: cursor });
  await expect(loadResearchHistory("all")).rejects.toThrow("restart");
  expect(request).toHaveBeenCalledTimes(2);
});

it("resolves directed citations across pages and aliases without assuming delivery order", async () => {
  request.mockResolvedValueOnce({ ...page, next_cursor: cursor, records: [
    row("2025-01-01", 1, ["10.1/x", "openalex:W1"], {
      doi: "10.1/x", openalex_id: "W1", references: ["W1", "W2", "W2", "https://openalex.org/W3", "W999"],
    }),
    row("2025-02-01", 1, ["77", "openalex:W2"], { pmid: "77", openalex_id: "W2" }),
  ] }).mockResolvedValueOnce({ ...page, records: [
    row("2025-02-01", 1, ["77", "openalex:W3"], { pmid: "77", openalex_id: "W3", references: ["W1"] }),
  ] });
  const { graph } = await loadResearchHistory("all");
  expect(request).toHaveBeenCalledTimes(2);
  expect(graph.nodes).toHaveLength(2);
  expect(graph.edges).toEqual([
    { type: "citation", directed: true, source: "doi:10.1/x", target: "pmid:77",
      provenance: { source: "OpenAlex", field: "referenced_works", cited_work_ids: ["W2", "W3"] } },
    { type: "citation", directed: true, source: "pmid:77", target: "doi:10.1/x",
      provenance: { source: "OpenAlex", field: "referenced_works", cited_work_ids: ["W1"] } },
  ]);
});

it("keeps isolated papers, distinguishes unknown references and never treats shared references as citations", async () => {
  request.mockResolvedValueOnce({ ...page, records: [
    row("2025-01-01", 1, ["1"], { pmid: "1", references: ["W50", "W51"] }),
    row("2025-01-01", 2, ["2"], { pmid: "2", references: ["W50", "W51"] }),
    row("2025-01-01", 3, ["3"], { pmid: "3", references: [] }),
    row("2025-01-01", 4, ["4"], { pmid: "4", references: null }),
  ] });
  const { graph } = await loadResearchHistory("all");
  expect(graph.edges).toEqual([]);
  expect(graph.nodes).toMatchObject([
    { type: "paper", id: "pmid:1", reference_coverage: "available" },
    { type: "paper", id: "pmid:2", reference_coverage: "available" },
    { type: "paper", id: "pmid:3", reference_coverage: "unknown" },
    { type: "paper", id: "pmid:4", reference_coverage: "unknown" },
  ]);
});

it("aggregates undirected collaborations by ID, keeps namesakes separate and records supporting papers", async () => {
  const first = { id: "A1", name: "Lee" }, second = { id: "A2", name: "Lee" };
  const third = { id: "A3", name: null };
  request.mockResolvedValueOnce({ ...page, records: [
    row("2025-02-01", 1, ["2"], { pmid: "2", researchers: [second, first, first, third] }),
    row("2025-01-01", 1, ["1"], { pmid: "1", author_coverage: "key",
      researchers: [{ id: "https://openalex.org/a1/", name: "Lee" }, second, { id: null, name: "Lee" }] }),
    row("2025-03-01", 1, ["3"], { pmid: "3", authors: ["Lee", "Wang"], researchers: [
      { id: "A4", name: "Wang" }, { id: "W4", name: "Lee" },
    ] }),
  ] });
  const { graph } = await loadResearchHistory("all");
  expect(graph.nodes.filter((n) => n.type === "researcher")).toMatchObject([
    { id: "openalex:A1", label: "Lee", publication_ids: ["pmid:1", "pmid:2"] },
    { id: "openalex:A2", label: "Lee", publication_ids: ["pmid:1", "pmid:2"] },
    { id: "openalex:A3", label: "openalex:A3", publication_ids: ["pmid:2"] },
    { id: "openalex:A4", label: "Wang", publication_ids: ["pmid:3"] },
  ]);
  expect(graph.edges).toEqual([
    { type: "coauthorship", directed: false, source: "openalex:A1", target: "openalex:A2",
      provenance: { source: "OpenAlex", field: "authorships", publication_ids: ["pmid:1", "pmid:2"] } },
    { type: "coauthorship", directed: false, source: "openalex:A1", target: "openalex:A3",
      provenance: { source: "OpenAlex", field: "authorships", publication_ids: ["pmid:2"] } },
    { type: "coauthorship", directed: false, source: "openalex:A2", target: "openalex:A3",
      provenance: { source: "OpenAlex", field: "authorships", publication_ids: ["pmid:2"] } },
  ]);
});

it("does not invent coauthors by combining the bylines of merged versions", async () => {
  const a = { id: "A1", name: "One" }, b = { id: "A2", name: "Two" }, c = { id: "A3", name: "Three" };
  request.mockResolvedValueOnce({ ...page, records: [
    row("2025-01-01", 1, ["1"], { pmid: "1", researchers: [a, b] }),
    row("2025-01-02", 1, ["1"], { pmid: "1", researchers: [b, c] }),
  ] });
  const { graph } = await loadResearchHistory("all");
  expect(graph.edges.map((e) => [e.source, e.target])).toEqual([
    ["openalex:A1", "openalex:A2"], ["openalex:A2", "openalex:A3"],
  ]);
});

it("stops pagination on cancellation even if the current response arrives late", async () => {
  const controller = new AbortController();
  request.mockImplementationOnce(async () => {
    controller.abort();
    return { ...page, next_cursor: cursor };
  });
  await expect(loadResearchHistory("all", controller.signal)).rejects.toMatchObject({ name: "AbortError" });
  expect(request).toHaveBeenCalledExactlyOnceWith("POST", "/me/history/export", { range: "all", cursor: null }, controller.signal);
});
