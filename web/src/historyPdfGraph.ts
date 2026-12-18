import type { SelectedHistory } from "./historyContent";

type Edge = NonNullable<SelectedHistory["data"]["graph"]>["edges"][number];
type Panel = { ids: string[]; edges: Edge[] };

// Keep every edge, repeating hubs between panels instead of reducing the type size.
export function networkPanels(edges: Edge[]): Panel[] {
  const panels: Panel[] = [];
  let ids = new Set<string>();
  let group: Edge[] = [];
  for (const edge of edges) {
    const added = Number(!ids.has(edge.source)) + Number(!ids.has(edge.target));
    if (group.length === 9 || ids.size + added > 8) {
      panels.push({ ids: [...ids], edges: group });
      ids = new Set();
      group = [];
    }
    ids.add(edge.source);
    ids.add(edge.target);
    group.push(edge);
  }
  if (group.length) panels.push({ ids: [...ids], edges: group });
  return panels;
}

// Only generated P/R numbers and geometry enter SVG. Names and titles are
// ordinary PDF text in the adjacent key, never interpreted as markup.
export function networkSvg(panel: Panel, tags: Map<string, string>): string {
  const { ids, edges } = panel;
  const directed = edges[0].type === "citation";
  const color = directed ? "#784132" : "#36575E";
  const height = ids.length === 2 ? 80 : 210;
  const positions = new Map(ids.map((id, i) => {
    const angle = (2 * Math.PI * i) / ids.length - Math.PI / 2;
    return [id, ids.length === 2 ? { x: 44 + 122 * i, y: 40 }
      : { x: 105 + 80 * Math.cos(angle), y: 105 + 80 * Math.sin(angle) }];
  }));
  const parts = [`<svg xmlns="http://www.w3.org/2000/svg" width="210" height="${height}" viewBox="0 0 210 ${height}">`];
  const radius = 18;
  for (const { source, target } of edges) {
    const a = positions.get(source)!, b = positions.get(target)!;
    const angle = Math.atan2(b.y - a.y, b.x - a.x);
    const distance = Math.hypot(b.x - a.x, b.y - a.y);
    // Reciprocal citations need separate lanes so both directions remain visible.
    const offset = edges.some((e) => e.source === target && e.target === source) ? 5 : 0;
    const end = distance - radius - 1;
    parts.push(`<g transform="translate(${a.x} ${a.y}) rotate(${angle * 180 / Math.PI}) translate(0 ${offset})">`,
      `<line x1="${radius}" y1="0" x2="${end}" y2="0" stroke="${color}" stroke-width="1.2"/>`);
    if (directed) parts.push(`<path d="M ${end} 0 l -8 -4 v 8 Z" fill="${color}"/>`);
    parts.push("</g>");
  }
  for (const [id, { x, y }] of positions) {
    const tag = tags.get(id)!;
    parts.push(`<circle cx="${x}" cy="${y}" r="${radius}" fill="white" stroke="${color}" stroke-width="1.3"/>`,
      `<text x="${x}" y="${y + 3.5}" font-family="Roboto" font-size="${tag.length > 4 ? 8 : 10}" font-weight="bold" text-anchor="middle" fill="${color}">${tag}</text>`);
  }
  return parts.join("") + "</svg>";
}
