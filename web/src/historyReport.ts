import type { SelectedHistory } from "./historyContent";
import { SOURCES } from "./settings";

export function doiUrl(doi: string) {
  return "https://doi.org/" + doi.replace(/#/g, "%23").replace(/\?/g, "%3F");
}

export function safeUrl(href: string) {
  try {
    const url = new URL(href);
    if (["http:", "https:"].includes(url.protocol) && !url.username && !url.password) {
      return url.href.replace(/\|/g, "%7C");
    }
  } catch {
    // Older records may have incomplete URLs.
  }
  return "";
}

export function profileFields(profile: SelectedHistory["data"]["profile"]) {
  const fields: [string, string][] = [];
  if (!profile) return fields;
  const ranking = profile.ranking;
  function item(label: string, value: string | null) {
    if (value) fields.push([label, value]);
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
  if (ranking.review_preference) item("Literature reviews", ranking.review_preference);
  item("Keywords", ranking.key_words.join(", "));
  item("Minimum scores", `Relevance ${ranking.min_relevance}/10, author h-index ${ranking.min_author_h_index}, journal citedness ${ranking.min_journal_citedness}`);
  const reviews = [
    ranking.review_min_relevance != null && `relevance ${ranking.review_min_relevance}/10`,
    ranking.review_min_author_h_index != null && `author h-index ${ranking.review_min_author_h_index}`,
    ranking.review_min_journal_citedness != null && `journal citedness ${ranking.review_min_journal_citedness}`,
  ].filter(Boolean);
  if (reviews.length) item("Minimum scores for reviews", reviews.join(", "));
  return fields;
}

// Number each publication once, in order of its first appearance in the reading list.
export function paperNumbers(digests: SelectedHistory["data"]["digests"]) {
  const tags = new Map<string, string>();
  for (const { papers } of digests) {
    for (const { publication_id } of papers) {
      if (!tags.has(publication_id)) tags.set(publication_id, String(tags.size + 1));
    }
  }
  return tags;
}
