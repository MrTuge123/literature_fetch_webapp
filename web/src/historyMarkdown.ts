import type { SelectedHistory } from "./historyContent";
import { doiUrl, paperNumbers, profileFields, safeUrl } from "./historyReport";

// Stored summaries, publication titles and queries are plain text. Keep them
// from introducing markup, embedded images, table columns or HTML in a reader.
function inline(value: string) {
  return value.replace(/[\r\n]+/g, " ").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/[\\`*_{}[\]|~]/g, "\\$&");
}

function summaryText(value: string) {
  return value.split(/\r\n?|\n/).map((line) =>
    inline(line).replace(/^(\s*)([#=+\-])/, "$1\\$2").replace(/^(\s*\d+)([.)])/, "$1\\$2")).join("  \n");
}

function link(label: string, href: string) {
  const url = safeUrl(href);
  return url ? `[${inline(label)}](<${url}>)` : "";
}

export function historyMarkdown({ data, include }: SelectedHistory): string {
  const { range, publications, digests, graph } = data;
  const period = range.start ? `${range.start} through ${range.end}` : `All history through ${range.end}`;
  const lines = ["# Research history", "", period, "", `Exported ${data.export_date} UTC by LitFetch`, ""];
  const numbers = paperNumbers(digests);
  const papers = new Map(publications.map((p) => [p.id, { ...p, tag: `P${numbers.get(p.id)}` }]));
  const paperLabel = (id: string) => {
    const paper = papers.get(id)!;
    return `${paper.tag} · ${inline(paper.title || "Untitled paper")}`;
  };
  if (!digests.length) lines.push("No digests were delivered during this period.", "");
  for (const digest of digests) {
    lines.push(`## ${digest.date}`, "");
    for (const entry of digest.papers) {
      const p = papers.get(entry.publication_id)!;
      lines.push(`### ${paperLabel(p.id)}`, "");
      if (include.metadata) {
        const prefix = p.author_coverage === "key" ? "Key authors only: " : "";
        const byline = inline(p.authors?.join(", ") || "Authors unavailable");
        const date = p.publication_date || (p.year ? p.year + " (year only)" : "date unavailable");
        lines.push(`${prefix}${byline}. *${inline(p.journal || "Journal unavailable")}*, ${inline(date)}.`, "");
      }
      if (include.summaries) lines.push(summaryText(entry.summary || "Summary unavailable."), "");
      const notes: string[] = [];
      if (include.links) {
        const original = p.link && link("Original publication", p.link);
        const doi = p.doi && link(p.doi, doiUrl(p.doi));
        if (original) notes.push(original);
        if (doi) notes.push(doi);
        if (!original && !doi) notes.push("Publication link unavailable");
        notes.push(inline(p.sources?.join(", ") || "Source unavailable"));
      }
      if (include.relevance) notes.push(entry.relevance == null ? "Unscored" : `Relevance ${entry.relevance}/10`);
      if (notes.length) lines.push(notes.join(" · "), "");
    }
  }

  if (graph && include.citations) {
    lines.push("## Citations", "", "Source: OpenAlex.", "");
    const unknown = graph.nodes.filter((n) => n.type === "paper" && n.reference_coverage === "unknown");
    if (unknown.length) lines.push(`Reference data unavailable for ${unknown.map((n) => papers.get(n.id)!.tag).join(", ")}.`, "");
    const citations = graph.edges.filter((e) => e.type === "citation");
    if (!citations.length) lines.push("No direct citations could be verified within this selection.", "");
    else {
      lines.push("| Citing paper | Cited paper |", "| --- | --- |");
      for (const e of citations) lines.push(`| ${paperLabel(e.source)} | ${paperLabel(e.target)} |`);
      lines.push("");
    }
  }
  if (graph && include.collaborations) {
    lines.push("## Author collaborations", "",
      "OpenAlex may list only key authors for older records.", "");
    const people = new Map(graph.nodes.filter((n) => n.type === "researcher").map((n) => [
      n.id, n.label === n.id ? n.id : `${inline(n.label)} (${n.id})`,
    ]));
    const pairs = graph.edges.filter((e) => e.type === "coauthorship");
    if (!pairs.length) lines.push("No coauthor pairs could be verified within this selection.", "");
    else {
      lines.push("| Researcher | Coauthor | Shared papers |", "| --- | --- | --- |");
      for (const e of pairs) {
        const tags = e.provenance.publication_ids.map((id) => papers.get(id)!.tag);
        lines.push(`| ${people.get(e.source)} | ${people.get(e.target)} | ${tags.join(", ")} |`);
      }
    }
  }
  if (include.profile) {
    lines.push("", "## Research profile", "");
    if (!data.profile) lines.push("No saved research profile.");
    for (const [label, value] of profileFields(data.profile)) lines.push(`- ${label}: ${inline(value)}`);
  }
  return lines.join("\n").trimEnd() + "\n";
}
