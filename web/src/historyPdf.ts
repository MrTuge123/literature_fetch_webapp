import pdfMake from "pdfmake/build/pdfmake";
import fonts from "pdfmake/build/vfs_fonts";
import regular from "@fontsource/source-serif-4/files/source-serif-4-latin-400-normal.woff?inline";
import semibold from "@fontsource/source-serif-4/files/source-serif-4-latin-600-normal.woff?inline";
import italic from "@fontsource/source-serif-4/files/source-serif-4-latin-400-italic.woff?inline";
import type { Content, TDocumentDefinitions } from "pdfmake/interfaces";
import type { SelectedHistory } from "./historyContent";
import { networkPanels, networkSvg } from "./historyPdfGraph";
import { doiUrl, paperNumbers, profileFields, safeUrl } from "./historyReport";

const ink = "#252421", muted = "#53514D", rust = "#784132", slate = "#36575E";
const day = new Intl.DateTimeFormat("en-GB", { dateStyle: "long", timeZone: "UTC" });
function dateLabel(iso: string) {
  const date = new Date(iso);
  return Number.isNaN(date.valueOf()) ? iso : day.format(date);
}
const cjk = /[\u3000-\u30ff\u3400-\u9fff\uf900-\ufaff\uff01-\uffef]/;
const korean = /[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]/;

// Preserve the surrounding type style, switching only for glyphs outside the Latin face.
function runs(value: string): { text: string; font?: string }[] {
  if (!/[^\u0000-\u00ff\u2000-\u206f]/.test(value)) return [{ text: value }];
  const chunks: { text: string; font: string }[] = [];
  for (const ch of value) {
    const font = korean.test(ch) ? "KR" : cjk.test(ch) ? "SC" :
      /[^\u0000-\u00ff\u2000-\u206f]/.test(ch) ? "Roboto" : "Serif";
    const last = chunks.at(-1);
    if (last?.font === font) last.text += ch;
    else chunks.push({ text: ch, font });
  }
  return chunks;
}

function rule(): Content {
  return { canvas: [{ type: "line", x1: 0, y1: 0, x2: 495, y2: 0, lineWidth: 0.5, lineColor: "#BFB9AE" }] };
}

function heading(text: string): Content {
  return { text, fontSize: 17, bold: true, margin: [0, 10, 0, 4] };
}

function networks({ data, include }: SelectedHistory, tags: Map<string, string>): Content[] {
  const graph = data.graph;
  if (!graph) return [];
  const labels = new Map(graph.nodes.map((node) => [node.id, node.label]));
  const people = graph.nodes.filter((n) => n.type === "researcher");
  const seenNames = new Set<string>(), duplicateNames = new Set<string>();
  for (const { label } of people) {
    if (seenNames.has(label)) duplicateNames.add(label);
    seenNames.add(label);
  }
  people.forEach((n, i) => tags.set(n.id, "R" + (i + 1)));
  const sections: Content[] = [];
  for (const kind of ["citation", "coauthorship"] as const) {
    const citations = kind === "citation";
    if (citations ? !include.citations : !include.collaborations) continue;
    const color = citations ? rust : slate;
    const panels = networkPanels(graph.edges.filter((e) => e.type === kind));
    const intro: Content[] = [
      heading(citations ? "Citations" : "Coauthorship"),
      { text: citations ? "Each arrow points to the paper cited. Numbers refer to the reading list."
        : "A line connects two researchers who published together.", color: muted },
    ];
    if (citations) {
      const unknown = graph.nodes.filter((n) => n.type === "paper" && n.reference_coverage === "unknown");
      if (unknown.length) {
        const ids = unknown.map((n) => tags.get(n.id)).join(", ");
        intro.push({ text: `Reference list unavailable for ${unknown.length === 1 ? "paper" : "papers"} ${ids}.`, style: "note" });
      }
    }
    if (!panels.length) {
      intro.push({ text: citations ? "No direct citations could be verified." : "No coauthor pairs could be verified.", marginTop: 8 });
      sections.push({ stack: intro, unbreakable: true });
    }
    panels.forEach((panel, i) => {
      const key: Content[] = panel.ids.map((id) => {
        const label = labels.get(id)!;
        const name = citations && label === id ? "Untitled paper" : label;
        const ambiguous = !citations && label !== id && duplicateNames.has(label);
        return { columns: [
          { text: tags.get(id)!, width: 29, bold: true, color },
          { text: runs(ambiguous ? name + " (" + id + ")" : name), width: "*" },
        ], fontSize: 10.5, marginBottom: 6 };
      });
      const evidence: Content[] = [];
      for (const e of panel.edges) {
        if (e.type === "coauthorship") {
          const papers = e.provenance.publication_ids.map((id) => tags.get(id)).join(", ");
          evidence.push({ text: `${tags.get(e.source)} and ${tags.get(e.target)}    [${papers}]`, style: "note" });
        }
      }
      if (evidence.length) key.push({ text: "Shared papers", bold: true, margin: [0, 5, 0, 4] }, ...evidence);
      sections.push({ unbreakable: true, stack: [
        ...(i === 0 ? intro : []),
        ...(panels.length > 1 ? [{ text: `${citations ? "Citations" : "Collaborations"}, panel ${i + 1} of ${panels.length}`, color, bold: true, marginTop: 9 }] : []),
        { columns: [{ svg: networkSvg(panel, tags), width: panel.ids.length === 3 ? 164 : 210 }, { stack: key, width: "*" }],
          columnGap: 24, margin: [0, 9, 0, 9] }, rule(),
      ] });
    });
  }
  if (sections.length) sections.push({ text: include.collaborations
    ? "Source: OpenAlex. Earlier records may identify only the lead and corresponding authors."
    : "Source: OpenAlex.", style: "note", marginTop: 9 });
  return sections;
}

export function pdfDefinition(selected: SelectedHistory): TDocumentDefinitions {
  const { data, include } = selected;
  const { publications, digests, range } = data;
  const papers = new Map(publications.map((p) => [p.id, p]));
  const tags = paperNumbers(digests);
  const period = range.start ? `${dateLabel(range.start)} to ${dateLabel(range.end)}` : `All history through ${dateLabel(range.end)}`;
  const content: Content[] = [
    { text: "Research history", fontSize: 30, lineHeight: 1.05 },
    { text: period, color: muted, margin: [0, 3, 0, 16] }, rule(),
  ];
  if (!digests.length) content.push({ text: "No digests were delivered during this period.", marginTop: 18 });
  for (const digest of digests) {
    digest.papers.forEach((entry, i) => {
      const p = papers.get(entry.publication_id)!;
      const block: Content[] = [];
      if (i === 0) block.push({ text: dateLabel(digest.date), italics: true, color: rust,
        margin: [0, 16, 0, 6], fontSize: 15 });
      const details: Content[] = [
        { text: runs(p.title || "Untitled paper"), bold: true, fontSize: 14, lineHeight: 1.1, marginBottom: 4 },
      ];
      if (include.metadata) {
        const authors = (p.author_coverage === "key" ? "Key authors: " : "") + (p.authors?.join(", ") || "Authors unavailable");
        const date = p.publication_date ? dateLabel(p.publication_date) : String(p.year || "date unavailable");
        details.push({ text: [...runs(authors), ".  ",
          ...runs(p.journal || "Journal unavailable").map((part) => ({ ...part, italics: true })),
          ", " + date + "."], fontSize: 10.5, color: muted });
      }
      if (include.summaries) details.push({ text: runs(entry.summary || "Summary unavailable."), marginTop: 7 });
      const notes: Content[][] = [];
      if (include.links) {
        const url = p.link && safeUrl(p.link);
        if (url) notes.push([{ text: "View publication", link: url, color: slate, decoration: "underline" }]);
        if (p.doi) notes.push([{ text: "doi:" + p.doi, link: doiUrl(p.doi), color: slate, decoration: "underline" }]);
        if (!url && !p.doi) notes.push(["Publication link unavailable"]);
        notes.push(runs(p.sources?.join(", ") || "Source unavailable"));
      }
      if (include.relevance) notes.push([entry.relevance == null ? "Unscored" : "Relevance " + entry.relevance + "/10"]);
      if (notes.length) details.push({ text: notes.flatMap((note, j) => j ? ["     ", ...note] : note), style: "note", marginTop: 7 });
      block.push({ columns: [
        { text: "[" + tags.get(p.id) + "]", width: 35, color: muted, marginTop: 2 },
        { stack: details, width: "*" },
      ] });
      content.push({ stack: block, unbreakable: (entry.summary?.length ?? 0) < 1800, marginTop: i ? 16 : 0 });
    });
  }
  const sections = networks(selected, tags);
  if (sections.length && publications.length) {
    content.push({ stack: sections, pageBreak: data.graph?.edges.length ? "before" : undefined });
  }
  if (include.profile) {
    const fields = profileFields(data.profile);
    content.push({ unbreakable: true, stack: [
      heading("Research profile"),
      ...fields.map(([label, value]) => ({ columns: [
        { text: label, width: 115, color: muted, italics: true },
        { text: runs(value), width: "*" as const },
      ], fontSize: 10, marginBottom: 2 })),
      ...(!fields.length ? ["No saved research profile."] : []),
    ] });
  }
  return {
    info: { title: "LitFetch research history", author: "LitFetch" },
    pageSize: "A4", pageMargins: [50, 65, 50, 55],
    defaultStyle: { font: "Serif", fontSize: 11, color: ink, lineHeight: 1.17 },
    styles: { note: { font: "Roboto", fontSize: 9, color: muted } },
    header: { columns: [
      { text: "LitFetch", bold: true, fontSize: 12 },
      { text: "Exported " + dateLabel(data.export_date), color: muted, fontSize: 10, alignment: "right" },
    ], margin: [50, 26, 50, 0] },
    footer: (page, count) => ({ text: page + " of " + count, fontSize: 10, color: muted,
      alignment: "center", marginTop: 16 }),
    content,
  };
}

pdfMake.addVirtualFileSystem({ ...fonts, "serif.woff": regular.split(",")[1],
  "semibold.woff": semibold.split(",")[1], "italic.woff": italic.split(",")[1] });
pdfMake.addFonts({ Serif: { normal: "serif.woff", bold: "semibold.woff", italics: "italic.woff" } });
pdfMake.setUrlAccessPolicy(() => false);

function registerFont(name: string, dataUrl: string) {
  const file = name + ".woff";
  pdfMake.addVirtualFileSystem({ [file]: dataUrl.split(",")[1] });
  pdfMake.addFonts({ [name]: { normal: file, bold: file, italics: file } });
}

export async function historyPdf(selected: SelectedHistory) {
  const definition = pdfDefinition(selected);
  const content = JSON.stringify(definition.content);
  if (cjk.test(content)) {
    registerFont("SC", (await import("@fontsource/noto-sans-sc/files/noto-sans-sc-chinese-simplified-400-normal.woff?inline")).default);
  }
  if (korean.test(content)) {
    registerFont("KR", (await import("@fontsource/noto-sans-kr/files/noto-sans-kr-korean-400-normal.woff?inline")).default);
  }
  return pdfMake.createPdf(definition).getBlob();
}
