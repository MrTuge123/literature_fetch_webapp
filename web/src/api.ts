// Calls to the Literature Fetch API (api/http.py). Every call carries the Cognito ID token;
// API Gateway checks it, and the API reads the user id from it.
import { fetchAuthSession } from "aws-amplify/auth";
import { API_URL } from "./config";
import type { ApiSettings } from "./settings";

export class ApiError extends Error {
  status: number;
  code: string;
  fields: string[];
  constructor(status: number, code: string, message: string, fields: string[] = []) {
    super(message);
    this.status = status;
    this.code = code;
    this.fields = fields;
  }
}

export async function idToken(forceRefresh = false): Promise<string | undefined> {
  const session = await fetchAuthSession({ forceRefresh });
  return session.tokens?.idToken?.toString();
}

export async function api<T>(
  method: "GET" | "PUT" | "POST" | "DELETE", path: string, body?: unknown, signal?: AbortSignal,
): Promise<T> {
  const token = await idToken();
  const headers: Record<string, string> = {};
  if (token) headers.Authorization = `Bearer ${token}`;
  if (body !== undefined) headers["Content-Type"] = "application/json";
  let res: Response;
  try {
    res = await fetch(API_URL + path, {
      method,
      signal,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
    });
  } catch {
    signal?.throwIfAborted();
    throw new ApiError(0, "network", "Couldn't reach the API (offline, or blocked by CORS).");
  }
  const data = await res.json().catch(() => ({}));
  signal?.throwIfAborted();
  if (!res.ok) {
    const message =
      data.message ??
      (res.status === 503 || res.status === 504 ? "The API took too long; try again." : res.statusText);
    throw new ApiError(res.status, data.error ?? `http_${res.status}`, message, data.fields ?? []);
  }
  return data as T;
}

export function errorText(e: unknown): string {
  if (e instanceof ApiError) return e.message;
  if (e instanceof Error) return e.message;
  return String(e);
}

// ----- response shapes (mirror api/http.py) -----

export type Me = {
  id: string;
  email: string;
  admin: boolean;
  settings: ApiSettings | null;
  has_webhook: boolean;
  paused: boolean;
};

export type PreviewResult = {
  found: Record<string, number | string>;
  count: number;
  examples: { title: string; journal: string | null; link: string | null }[];
};

export type TestResult = { sent: string[]; failed: Record<string, string> };

export type DigestPaper = {
  title: string;
  link: string | null;
  journal: string | null;
  summary: string | null;
  relevance: number | null;
  rank: number | null;
  data_links?: { text: string; url: string }[]; // only with the "Show data links" setting on
};
export type Digest = { date: string; papers: DigestPaper[] };

// GET /me/graph?date= (digest/graph.py): one digest's papers and the earlier papers they link to
export type GraphNode = {
  id: string;
  label: string; // "Qian, 2025": first author's surname and publication year (or a short title)
  title: string;
  link: string | null;
  journal: string | null;
  year: number | null; // publication year
  date: string; // when it was sent, or first seen if never sent
  sent: boolean;
  this_week: boolean;
  relevance: number | null;
  has_refs: boolean;
  summary: string | null;
};
export type GraphEdge = { source: string; target: string; shared: number; direct: boolean };
export type PaperGraph = {
  date: string;
  papers: number;
  with_refs: number;
  linked: number;
  more: number;
  nodes: GraphNode[];
  edges: GraphEdge[];
};

export type Invite = {
  code: string;
  note: string | null;
  created_by: string | null;
  expires_at: string;
  used_by: string | null;
  used_at: string | null;
};

export type InviteRequest = {
  email: string;
  name: string;
  note: string | null;
  status: "pending" | "approved" | "rejected";
  requested_at: string;
  decided_by: string | null;
  decided_at: string | null;
  code: string | null;
};

export type ApproveResult = { code: string; link: string | null; emailed: boolean; email_error: string | null };
