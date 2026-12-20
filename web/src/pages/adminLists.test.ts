import { beforeEach, expect, test, vi } from "vitest";
import { api } from "../api";
import { loadAdminLists } from "./adminLists";

vi.mock("../api", () => ({ api: vi.fn(), errorText: (e: Error) => e.message }));
const get = vi.mocked(api);
beforeEach(() => { get.mockReset(); });

test("finishes request pages before fetching codes and sorts across pages", async () => {
  const pending = { status: "pending", requested_at: "2025" };
  const approved = { status: "approved", requested_at: "2026" };
  get.mockResolvedValueOnce({ requests: [approved], next: "abc" })
    .mockResolvedValueOnce({ requests: [pending], next: null })
    .mockResolvedValueOnce({ invites: [{ expires_at: "2025" }], next: "def" })
    .mockResolvedValueOnce({ invites: [{ expires_at: "2026" }], next: null });
  const requests = vi.fn(), invites = vi.fn();
  await loadAdminLists(new AbortController().signal, requests, invites);
  expect(get.mock.calls.map(c => c[1])).toEqual([
    "/admin/invite-requests?page=start", "/admin/invite-requests?page=abc",
    "/admin/invites?page=start", "/admin/invites?page=def",
  ]);
  expect(requests).toHaveBeenCalledWith({ rows: [pending, approved] });
  expect(invites).toHaveBeenCalledWith({ rows: [{ expires_at: "2026" }, { expires_at: "2025" }] });
});

test("a failed page shows an error instead of partial results and retry only reads", async () => {
  get.mockResolvedValueOnce({ requests: [], next: "abc" }).mockRejectedValueOnce(new Error("timeout"))
    .mockResolvedValueOnce({ invites: [] }).mockResolvedValueOnce({ requests: [] }).mockResolvedValueOnce({ invites: [] });
  const requests = vi.fn(), invites = vi.fn();
  const load = () => loadAdminLists(new AbortController().signal, requests, invites);
  await load();
  expect(requests).toHaveBeenCalledWith({ error: "timeout" });
  expect(invites).toHaveBeenCalledWith({ rows: [] });
  await load();
  expect(requests).toHaveBeenLastCalledWith({ rows: [] });
  expect(get.mock.calls.every(c => c[0] === "GET")).toBe(true);
});

test("a cancelled refresh never updates the lists or starts the next request", async () => {
  const controller = new AbortController();
  const update = vi.fn();
  get.mockResolvedValueOnce({ requests: [] });
  const loading = loadAdminLists(controller.signal, update, update);
  controller.abort();
  await loading;
  expect(get).toHaveBeenCalledTimes(1);
  expect(update).not.toHaveBeenCalled();
});
