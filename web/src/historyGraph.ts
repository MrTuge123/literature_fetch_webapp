// Relationships for the full export, independent of the pruned Past digests view.
import type { Publication } from "./historyExport";

type PaperNode = {
  type: "paper";
  id: string;
  label: string;
  reference_coverage: "available" | "unknown";
};

type ResearcherNode = {
  type: "researcher";
  id: string;
  label: string;
  publication_ids: string[];
};

type Citation = {
  type: "citation";
  directed: true;
  source: string;
  target: string;
  provenance: { source: "OpenAlex"; field: "referenced_works"; cited_work_ids: string[] };
};

type Coauthorship = {
  type: "coauthorship";
  directed: false;
  source: string;
  target: string;
  provenance: { source: "OpenAlex"; field: "authorships"; publication_ids: string[] };
};

export type HistoryGraph = {
  nodes: (PaperNode | ResearcherNode)[];
  edges: (Citation | Coauthorship)[];
};

type Observation = {
  publication_id: string;
  publication: Pick<Publication, "researchers" | "references">;
};

function openAlexId(value: string | null, kind: "A" | "W"): string | undefined {
  const id = value?.trim().replace(/^(https?:\/\/openalex\.org\/|openalex:)/i, "").replace(/\/$/, "").toUpperCase();
  return id?.startsWith(kind) && /^[AW][1-9]\d*$/.test(id) ? id : undefined;
}

// Both kinds of edges can be observed repeatedly. Record each supporting ID once.
type Evidence = Map<string, Map<string, Set<string>>>;

function record(edges: Evidence, source: string, target: string, evidence: string) {
  if (!edges.has(source)) edges.set(source, new Map());
  const targets = edges.get(source)!;
  if (!targets.has(target)) targets.set(target, new Set());
  targets.get(target)!.add(evidence);
}

function* pairs(edges: Evidence) {
  for (const source of [...edges.keys()].sort()) {
    const targets = edges.get(source)!;
    for (const target of [...targets.keys()].sort()) {
      yield { source, target, evidence: [...targets.get(target)!].sort() };
    }
  }
}

export function buildHistoryGraph(publications: Publication[], observations: Observation[]): HistoryGraph {
  const works = new Map<string, string>();
  for (const paper of publications) {
    // A merged publication can have several OpenAlex work IDs.
    for (const alias of [paper.openalex_id, ...paper.aliases]) {
      const work = openAlexId(alias, "W");
      if (work) works.set(work, paper.id);
    }
  }

  const citations: Evidence = new Map();
  const collaborations: Evidence = new Map();
  const withReferences = new Set<string>();
  const researchers = new Map<string, { name: string | null; papers: Set<string> }>();
  for (const { publication_id, publication } of observations) {
    for (const ref of publication.references ?? []) {
      const work = openAlexId(ref, "W");
      if (!work) continue;
      withReferences.add(publication_id);
      const target = works.get(work);
      if (target && target !== publication_id) record(citations, publication_id, target, work);
    }

    // Pair only authors observed together in one source record. Combining author
    // lists across versions first could invent collaborations.
    const authors = new Set<string>();
    for (const { id, name } of publication.researchers) {
      const author = openAlexId(id, "A");
      if (!author) continue;
      const key = "openalex:" + author;
      const person = researchers.get(key) ?? { name: null, papers: new Set<string>() };
      if (name?.trim() && name.trim() !== "?") person.name ??= name.trim();
      person.papers.add(publication_id);
      researchers.set(key, person);
      authors.add(key);
    }
    const ids = [...authors].sort();
    for (let i = 0; i < ids.length; i++) {
      for (let j = i + 1; j < ids.length; j++) record(collaborations, ids[i], ids[j], publication_id);
    }
  }

  const nodes: HistoryGraph["nodes"] = publications.map(({ id, title }) => ({
    type: "paper", id, label: title || id,
    reference_coverage: withReferences.has(id) ? "available" : "unknown",
  }));
  for (const id of [...researchers.keys()].sort()) {
    const person = researchers.get(id)!;
    nodes.push({ type: "researcher", id, label: person.name ?? id, publication_ids: [...person.papers].sort() });
  }
  const edges: HistoryGraph["edges"] = [];
  for (const { source, target, evidence } of pairs(citations)) {
    edges.push({ type: "citation", directed: true, source, target,
      provenance: { source: "OpenAlex", field: "referenced_works", cited_work_ids: evidence } });
  }
  for (const { source, target, evidence } of pairs(collaborations)) {
    edges.push({ type: "coauthorship", directed: false, source, target,
      provenance: { source: "OpenAlex", field: "authorships", publication_ids: evidence } });
  }
  return { nodes, edges };
}
