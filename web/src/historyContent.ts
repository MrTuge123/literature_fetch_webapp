import type { ResearchHistory } from "./historyExport";

export const allContent = {
  summaries: true, metadata: true, links: true, relevance: true,
  profile: true, citations: true, collaborations: true,
};
export type HistoryContent = typeof allContent;

// Canonical IDs can themselves be DOIs, PMIDs or arXiv IDs. Keep joins stable
// when links are excluded without copying those identifiers into the file.
async function opaqueId(id: string) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(id));
  return "paper:" + Array.from(new Uint8Array(bytes), (b) => b.toString(16).padStart(2, "0")).join("");
}

// Project once before rendering so every format respects the same exclusions.
// Omitted fields are excluded by choice. Null fields are selected but unavailable.
export async function selectHistory(history: ResearchHistory, selection: Partial<HistoryContent> = {}) {
  const include = { ...allContent, ...selection };
  const ids = new Map<string, string>();
  for (const { id } of history.publications) {
    ids.set(id, include.links ? id : await opaqueId(id));
  }
  function paperId(id: string) {
    const mapped = ids.get(id);
    if (!mapped) throw new Error("The history contains an unknown publication.");
    return mapped;
  }

  const publications = history.publications.map((p) => ({
    id: paperId(p.id), title: p.title,
    ...(include.metadata && {
      authors: p.authors, author_coverage: p.author_coverage, journal: p.journal,
      publication_date: p.publication_date, year: p.year, review_tagged: p.review_tagged,
    }),
    ...(include.links && {
      aliases: p.aliases, doi: p.doi, pmid: p.pmid, arxiv_id: p.arxiv_id, openalex_id: p.openalex_id,
      link: p.link, sources: p.sources, databanks: p.databanks, // accession numbers identify records too
    }),
    ...(include.citations && include.links && { references: p.references }),
    ...(include.collaborations && { researchers: p.researchers }),
  }));
  const digests = history.digests.map(({ date, papers }) => ({
    date, papers: papers.map((p) => ({
      publication_id: paperId(p.publication_id), rank: p.rank,
      ...(include.summaries && { summary: p.summary }),
      ...(include.relevance && { relevance: p.relevance }),
    })),
  }));

  const nodes = history.graph.nodes.filter((n) => n.type === "paper" || include.collaborations).map((n) => {
    if (n.type === "researcher") return { ...n, publication_ids: n.publication_ids.map(paperId) };
    const id = paperId(n.id);
    return { type: n.type, id, label: n.label === n.id ? id : n.label,
      ...(include.citations && { reference_coverage: n.reference_coverage }) };
  });
  const edges = history.graph.edges.filter((e) => e.type === "citation" ? include.citations : include.collaborations)
    .map((e) => {
      if (e.type === "coauthorship") {
        return { ...e, provenance: { ...e.provenance, publication_ids: e.provenance.publication_ids.map(paperId) } };
      }
      const { source, field, cited_work_ids } = e.provenance;
      return { ...e, source: paperId(e.source), target: paperId(e.target),
        provenance: { source, field, ...(include.links && { cited_work_ids }) } };
    });

  const data = {
    schema_version: history.schema_version, export_date: history.export_date, range: history.range,
    ...(include.profile && { profile: history.profile }),
    publications, digests,
    ...((include.citations || include.collaborations) && { graph: { nodes, edges } }),
  };
  return { data, include };
}

export type SelectedHistory = Awaited<ReturnType<typeof selectHistory>>;
