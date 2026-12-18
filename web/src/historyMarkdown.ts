import type { SelectedHistory } from "./historyContent";
import { SOURCES } from "./settings";

const missing = "Unavailable";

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
  try {
    const url = new URL(href);
    if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password) {
      return `[${inline(label)}](<${url.href.replace(/\|/g, "%7C")}>)`;
    }
  } catch {
    // Older records may have incomplete URLs.
  }
  return "";
}

function profileLines(profile: SelectedHistory["data"]["profile"]) {
  const lines = ["## Research profile", ""];
  if (!profile) return [...lines, "No saved research profile.", ""];
  const ranking = profile.ranking;
  function item(label: string, value: string | null) {
    if (value) lines.push(`- **${label}** — ${inline(value)}`);
  }
  item("Name", profile.name);
  item("Topic", profile.topic);
  item("Query", profile.query);
  item("Interests", profile.interest);
  item("Journals", profile.journals.join(", "));
  for (const { key, label } of SOURCES) {
    const source = profile.sources[key];
    if (source?.enabled) item(label, source.query || "Enabled");
  }
  item("Search window", `${profile.days_back} days, up to ${profile.max_papers} papers per digest`);
  item("Preferred authors", ranking.preferred_authors.join(", "));
  if (ranking.preferred_author_roles_only) item("Author preference", "First, co-first or corresponding authors only");
  item("Preferred journals", ranking.preferred_journals.join(", "));
  item("Keywords", ranking.key_words.join(", "));
  item("Minimum scores", `Relevance ${ranking.min_relevance}/10, author h-index ${ranking.min_author_h_index}, journal citedness ${ranking.min_journal_citedness}`);
  return [...lines, ""];
}

export function historyMarkdown({ data, include }: SelectedHistory): string {
  const { range, publications, digests, graph } = data;
  const period = range.start ? `${range.start} through ${range.end}` : `All history through ${range.end}`;
  const lines = ["# LitFetch research history", "", `Exported ${data.export_date} UTC  `,
    `Delivery dates — ${period}`, ""];
  if (include.profile) lines.push(...profileLines(data.profile));

  // Short labels make it possible to follow relationship tables back to the digests.
  const papers = new Map(publications.map((p, i) => [p.id, { ...p, tag: `P${i + 1}` }]));
  const paperLabel = (id: string) => {
    const paper = papers.get(id)!;
    return `${paper.tag} · ${inline(paper.title || "Untitled paper")}`;
  };
  lines.push("## Digests", "");
  if (!digests.length) lines.push("No digests were delivered during this period.", "");
  for (const digest of digests) {
    lines.push(`### ${digest.date}`, "");
    for (const entry of digest.papers) {
      const p = papers.get(entry.publication_id)!;
      lines.push(`#### ${paperLabel(p.id)}`, "");
      if (include.metadata) {
        const label = p.author_coverage === "key" ? "Key authors only" : "Authors";
        lines.push(`- **${label}** — ${inline(p.authors?.join(", ") || missing)}`,
          `- **Journal** — ${inline(p.journal || missing)}`,
          `- **Publication date** — ${inline(p.publication_date || (p.year ? p.year + " (year only)" : missing))}`);
      }
      if (include.links) {
        const original = p.link && link("Original publication", p.link);
        const doi = p.doi && link(p.doi, "https://doi.org/" + p.doi.replace(/#/g, "%23").replace(/\?/g, "%3F"));
        lines.push(`- **Publication** — ${original || missing}`, `- **DOI** — ${doi || missing}`,
          `- **Sources** — ${inline(p.sources?.join(", ") || missing)}`);
      }
      if (include.relevance) lines.push(`- **Relevance** — ${entry.relevance == null ? missing : entry.relevance + "/10"}`);
      if (include.metadata || include.links || include.relevance) lines.push("");
      if (include.summaries) lines.push("**Summary**", "", summaryText(entry.summary || missing), "");
    }
  }

  if (graph && include.citations) {
    lines.push("## Citations", "", "Each row follows an OpenAlex reference from the citing paper to the cited paper within this export.", "");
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
      "Pairs come from OpenAlex author IDs recorded together on a paper. Older records may list only key authors.", "");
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
  return lines.join("\n").trimEnd() + "\n";
}
