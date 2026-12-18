// Canonical history model shared by export formats. No delivery settings or auth
// details enter this model. See api/history_export.py for the page contract.
import { api } from "./api";
import { buildHistoryGraph, type HistoryGraph } from "./historyGraph";
import type { ApiSettings } from "./settings";

export type HistoryRange = "week" | "month" | "three_months" | "all";
type Profile = Pick<ApiSettings, "name" | "topic" | "query" | "interest" | "journals" |
  "days_back" | "max_papers" | "sources" | "ranking">;

export type Publication = {
  id: string;
  aliases: string[];
  title: string | null;
  doi: string | null;
  pmid: string | null;
  arxiv_id: string | null;
  openalex_id: string | null;
  journal: string | null;
  year: number | null;
  publication_date: string | null;
  link: string | null;
  sources: string[];
  authors: string[];
  author_coverage: "byline" | "key" | "unknown";
  researchers: { id: string | null; name: string | null }[];
  references: string[] | null; // OpenAlex work IDs. null = citation data unavailable.
};

type Entry = {
  publication_id: string;
  summary: string | null;
  relevance: number | null;
  rank: number | null;
};

export type ResearchHistory = {
  schema_version: 1;
  export_date: string;
  range: { preset: HistoryRange; start: string | null; end: string };
  profile: Profile | null;
  graph: HistoryGraph;
  publications: Publication[];
  digests: { date: string; papers: Entry[] }[];
};

type Row = Omit<Entry, "publication_id"> & { date: string; publication: Omit<Publication, "id"> };
type Page = Omit<ResearchHistory, "publications" | "digests" | "graph"> & {
  records: Row[];
  next_cursor: { after: string; as_of: string; scope: string } | null;
};

function mergePublication(a: Publication, b: Publication) {
  for (const key of ["title", "doi", "pmid", "arxiv_id", "openalex_id", "journal", "publication_date", "link"] as const) {
    a[key] ??= b[key];
  }
  a.year ??= b.year;
  a.sources = [...new Set([...a.sources, ...b.sources])];
  a.aliases = [...new Set([...a.aliases, ...b.aliases])].sort();
  if (b.references) a.references = [...new Set([...(a.references ?? []), ...b.references])];
  if (a.author_coverage === "unknown" || (a.author_coverage === "key" && b.author_coverage === "byline")) {
    a.authors = b.authors;
    a.author_coverage = b.author_coverage;
  }
  // Author names alone cannot establish identity.
  const known = new Set(a.researchers.map((r) => r.id).filter(Boolean));
  a.researchers = [...a.researchers, ...b.researchers.filter((r) => !r.id || !known.has(r.id))];
}

function assemble(rows: Row[]): Pick<ResearchHistory, "publications" | "digests" | "graph"> {
  // A later row can bridge two previously distinct groups (e.g. DOI and PMID).
  // Resolve all aliases before creating any digest references.
  const index = new Map<string, Publication>();
  for (const { publication } of rows) {
    const matches = new Set<Publication>();
    for (const alias of publication.aliases) {
      const match = index.get(alias);
      if (match) matches.add(match);
    }
    const group = { ...publication, id: "" };
    for (const match of matches) mergePublication(group, match);
    group.id = group.doi ? "doi:" + group.doi : group.pmid ? "pmid:" + group.pmid :
      group.openalex_id ? "openalex:" + group.openalex_id : group.aliases[0];
    for (const alias of group.aliases) index.set(alias, group);
  }
  const observations = [];
  const days = new Map<string, Map<string, Entry>>();
  for (const { date, publication, rank, relevance, summary } of rows) {
    const id = index.get(publication.aliases[0])!.id;
    observations.push({ publication_id: id, publication });
    const entries = days.get(date) ?? new Map<string, Entry>();
    const prior = entries.get(id);
    entries.set(id, {
      publication_id: id, rank: prior?.rank ?? rank,
      relevance: prior?.relevance ?? relevance, summary: prior?.summary ?? summary,
    });
    days.set(date, entries);
  }
  const publications = [...new Set(index.values())].sort((a, b) => a.id.localeCompare(b.id));
  return {
    publications, graph: buildHistoryGraph(publications, observations),
    digests: [...days.keys()].sort().map((date) => ({
      date,
      papers: [...days.get(date)!.values()].sort((a, b) =>
        (a.rank ?? Infinity) - (b.rank ?? Infinity) || a.publication_id.localeCompare(b.publication_id)),
    })),
  };
}

export async function loadResearchHistory(range: HistoryRange, signal?: AbortSignal): Promise<ResearchHistory> {
  const rows: Row[] = [];
  let cursor: Page["next_cursor"] = null;
  let first: Page | undefined;
  do {
    signal?.throwIfAborted();
    const page: Page = await api<Page>("POST", "/me/history/export", { range, cursor }, signal);
    signal?.throwIfAborted();
    if (page.schema_version !== 1 || page.range.preset !== range || page.next_cursor === undefined ||
        (cursor && cursor.after === page.next_cursor?.after) ||
        (first && first.export_date !== page.export_date)) {
      throw new Error("History export changed during retrieval. Please restart the export.");
    }
    first ??= page;
    rows.push(...page.records);
    cursor = page.next_cursor; // A filtered page can be empty and still have a cursor.
  } while (cursor);
  return {
    schema_version: 1, export_date: first.export_date, range: first.range,
    profile: first.profile, ...assemble(rows),
  };
}
