import { api, errorText, type Invite, type InviteRequest } from "../api";

async function pages<T>(path: string, field: "requests" | "invites", signal: AbortSignal) {
  const rows: T[] = [];
  let cursor: string | null = "start";
  do {
    signal.throwIfAborted();
    const page: { next?: string | null } & Partial<Record<typeof field, T[]>> =
      await api("GET", path + "?page=" + cursor, undefined, signal);
    if (!page[field]) throw new Error("Incomplete invitation data.");
    rows.push(...page[field]);
    cursor = page.next ?? null;
  } while (cursor);
  return rows;
}

export type ListState<T> = { rows: T[] } | { error: string };

// Serialize the two lists so they share the table's read budget. A failure in one
// list must not prevent the other from loading.
export async function loadAdminLists(
  signal: AbortSignal,
  requests: (state: ListState<InviteRequest>) => void,
  invites: (state: ListState<Invite>) => void,
) {
  try {
    const rows = await pages<InviteRequest>("/admin/invite-requests", "requests", signal);
    rows.sort((a, b) => Number(b.status === "pending") - Number(a.status === "pending")
      || b.requested_at.localeCompare(a.requested_at));
    if (!signal.aborted) requests({ rows });
  } catch (e) {
    if (!signal.aborted) requests({ error: errorText(e) });
  }
  if (signal.aborted) return;
  try {
    const rows = await pages<Invite>("/admin/invites", "invites", signal);
    rows.sort((a, b) => b.expires_at.localeCompare(a.expires_at));
    if (!signal.aborted) invites({ rows });
  } catch (e) {
    if (!signal.aborted) invites({ error: errorText(e) });
  }
}
