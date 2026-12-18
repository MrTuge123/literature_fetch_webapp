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
    doi: null, pmid: null, arxiv_id: null, openalex_id: null, ...extra,
  };
  return { date, rank, publication, summary: "Original\nsummary", relevance: 0 };
}

it("continues past filtered pages and keeps the initial profile out of subsequent requests", async () => {
  const profile = { topic: "Spatial data" };
  request.mockResolvedValueOnce({ ...page, profile, next_cursor: cursor })
    .mockResolvedValueOnce({ ...page, records: [row("2026-01-02", 1, ["12"], { pmid: "12" })] });
  const result = await loadResearchHistory("all");
  expect(request).toHaveBeenNthCalledWith(2, "POST", "/me/history/export", { range: "all", cursor });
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

it("returns empty collections when there are no deliveries", async () => {
  request.mockResolvedValueOnce(page);
  expect(await loadResearchHistory("all")).toEqual({
    schema_version: 1, range: page.range, export_date: page.export_date, profile: null, digests: [], publications: [],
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
