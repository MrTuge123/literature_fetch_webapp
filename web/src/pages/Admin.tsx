// Invite codes (admins only; the API checks the token's cognito:groups too).
import { useEffect, useState, type FormEvent } from "react";
import { api, errorText, type ApproveResult, type Invite, type InviteRequest } from "../api";
import { loadAdminLists, type ListState } from "./adminLists";
import BulkInvite from "./BulkInvite";
import { Alert, Loading, Section } from "../components/ui";

const signUpLink = (code: string) => `${window.location.origin}/login?invite=${code}`;

function status(i: Invite) {
  if (i.used_by) return <span className="text-slate-500">used by {i.used_by}</span>;
  if (new Date(i.expires_at) < new Date()) return <span className="text-slate-400">expired</span>;
  return <span className="text-green-700">unused</span>;
}

export default function Admin() {
  const [invites, setInvites] = useState<ListState<Invite> | null>(null);
  const [requests, setRequests] = useState<ListState<InviteRequest> | null>(null);
  const [revision, setRevision] = useState(0);
  const [error, setError] = useState<string | null>(null);
  const [count, setCount] = useState(1);
  const [days, setDays] = useState(14);
  const [note, setNote] = useState("");
  const [made, setMade] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);

  function load() {
    setInvites(null);
    setRequests(null);
    setRevision(n => n + 1);
  }

  useEffect(() => {
    const controller = new AbortController();
    void loadAdminLists(controller.signal, setRequests, setInvites);
    return () => controller.abort();
  }, [revision]);

  async function create(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const r = await api<{ codes: string[] }>("POST", "/admin/invites", { count, days, note });
      setMade(r.codes);
      setNote("");
      load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-semibold">Admin</h1>
      {error && <Alert>{error}</Alert>}

      <InviteRequests state={requests} load={load} />

      <BulkInvite onComplete={load} />

      <Section title="New invite codes" hint="Each code allows one sign-up.">
        <form onSubmit={create} className="flex flex-wrap items-end gap-3">
          <div>
            <label className="label" htmlFor="count">How many</label>
            <input id="count" type="number" min={1} max={20} className="input w-24" value={count}
              onChange={(e) => setCount(Number(e.target.value))} />
          </div>
          <div>
            <label className="label" htmlFor="days">Valid (days)</label>
            <input id="days" type="number" min={1} max={60} className="input w-24" value={days}
              onChange={(e) => setDays(Number(e.target.value))} />
          </div>
          <div className="flex-1">
            <label className="label" htmlFor="note">Who it's for</label>
            <input id="note" className="input" maxLength={200} value={note} onChange={(e) => setNote(e.target.value)} />
          </div>
          <button className="btn btn-primary" disabled={busy}>Create</button>
        </form>
        {made.length > 0 && (
          <Alert kind="success">
            <p className="mb-1">Send each person their link:</p>
            <ul className="space-y-1">
              {made.map((c) => (
                <li key={c} className="flex flex-wrap items-center gap-2">
                  <code className="font-mono">{signUpLink(c)}</code>
                  <button type="button" className="text-xs underline" onClick={() => navigator.clipboard.writeText(signUpLink(c))}>
                    copy
                  </button>
                </li>
              ))}
            </ul>
          </Alert>
        )}
      </Section>

      <Section title="All invite codes">
        {invites && "error" in invites ? (
          <ListError message={invites.error} retry={load} />
        ) : !invites ? (
          <Loading />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full text-left text-sm">
              <thead className="text-xs uppercase text-slate-500">
                <tr><th className="py-2 pr-4">Code</th><th className="pr-4">For</th><th className="pr-4">Expires</th><th>Status</th></tr>
              </thead>
              <tbody>
                {invites.rows.map((i) => (
                  <tr key={i.code} className="border-t border-slate-100">
                    <td className="py-2 pr-4 font-mono">{i.code}</td>
                    <td className="pr-4">{i.note}</td>
                    <td className="pr-4">{new Date(i.expires_at).toLocaleDateString()}</td>
                    <td>{status(i)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Section>
    </div>
  );
}

function ListError({ message, retry }: { message: string; retry: () => void }) {
  return (
    <Alert>
      <div className="flex items-center justify-between gap-3" role="alert">
        <span>Couldn’t load this list. {message}</span>
        <button type="button" className="btn" onClick={retry}>Retry</button>
      </div>
    </Alert>
  );
}

// People who asked for an invite on /request-invite. Approve makes a code and emails them the link.
function InviteRequests({ state, load }: { state: ListState<InviteRequest> | null; load: () => void }) {
  const requests = state && "rows" in state ? state.rows : null;
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<{ email: string; r: ApproveResult } | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  async function decide(email: string, approve: boolean) {
    setBusy(email);
    setError(null);
    setResult(null);
    try {
      if (approve) {
        const r = await api<ApproveResult>("POST", "/admin/invite-requests/approve", { email, days: 14 });
        setResult({ email, r });
      } else {
        await api("POST", "/admin/invite-requests/reject", { email });
      }
      load();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(null);
    }
  }

  const pending = requests?.filter((r) => r.status === "pending").length ?? 0;
  return (
    <Section title={`Invite requests${pending ? ` (${pending} waiting)` : ""}`}
      hint="Approve makes a 14-day code and emails the person their sign-up link.">
      {error && <Alert>{error}</Alert>}
      {result && (
        <Alert kind={result.r.emailed ? "success" : "error"}>
          {result.r.emailed
            ? `Approved: emailed ${result.email} their sign-up link.`
            : `Approved, but the email failed (${result.r.email_error}). Send them this link yourself: ${result.r.link ?? result.r.code}`}
        </Alert>
      )}
      {state && "error" in state ? (
        <ListError message={state.error} retry={load} />
      ) : !requests ? (
        <Loading />
      ) : !requests.length ? (
        <p className="text-sm text-slate-500">No requests yet. People can ask at /request-invite.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="text-xs uppercase text-slate-500">
              <tr><th className="py-2 pr-4">Who</th><th className="pr-4">Note</th><th className="pr-4">Asked</th><th>Status</th></tr>
            </thead>
            <tbody>
              {requests.map((r) => (
                <tr key={r.email} className="border-t border-slate-100 align-top">
                  <td className="py-2 pr-4"><div className="font-medium">{r.name}</div><div className="text-slate-500">{r.email}</div></td>
                  <td className="py-2 pr-4 text-slate-600">{r.note}</td>
                  <td className="py-2 pr-4 whitespace-nowrap">{new Date(r.requested_at).toLocaleDateString()}</td>
                  <td className="py-2">
                    {r.status === "pending" ? (
                      <div className="flex gap-2">
                        <button className="btn btn-primary py-1" disabled={busy !== null} onClick={() => decide(r.email, true)}>
                          {busy === r.email ? "…" : "Approve"}
                        </button>
                        <button className="btn py-1" disabled={busy !== null} onClick={() => decide(r.email, false)}>Reject</button>
                      </div>
                    ) : (
                      <span className={r.status === "approved" ? "text-green-700" : "text-slate-400"}>
                        {r.status}{r.code ? ` (${r.code})` : ""}
                      </span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </Section>
  );
}
