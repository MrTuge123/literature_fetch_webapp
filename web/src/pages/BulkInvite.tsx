import { useState } from "react";
import { api, errorText } from "../api";
import { Alert, Section } from "../components/ui";
import { parseRecipients, type Recipient } from "./bulkRecipients";

type Row = Recipient & { code: string; status: "Waiting" | "Sending" | "Sent" | "Failed"; error?: string };

function newRow(person: Recipient): Row {
  const bytes = crypto.getRandomValues(new Uint8Array(8));
  const code = Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("").toUpperCase();
  return { ...person, code, status: "Waiting" };
}

export default function BulkInvite({ onComplete }: { onComplete: () => void }) {
  const [input, setInput] = useState("");
  const [days, setDays] = useState(14);
  const [rows, setRows] = useState<Row[]>([]);
  const [busy, setBusy] = useState(false);
  const { recipients, errors } = parseRecipients(input);
  const started = rows.length > 0;
  const failed = rows.filter(r => r.status === "Failed").length;
  const sent = rows.filter(r => r.status === "Sent").length;

  async function send() {
    setBusy(true);
    const batch = started ? [...rows] : recipients.map(newRow);
    try {
      for (const [i, row] of batch.entries()) {
        if (row.status === "Sent") continue;
        const { email, name, code } = row;
        batch[i] = { email, name, code, status: "Sending" };
        setRows([...batch]);
        try {
          const result = await api<{ emailed: boolean }>("POST", "/admin/invites/send", { email, name, code, days });
          if (!result.emailed) throw new Error("Send not confirmed.");
          batch[i] = { ...row, status: "Sent", error: undefined };
        } catch (e) {
          batch[i] = { ...row, status: "Failed", error: errorText(e) };
        }
        setRows([...batch]);
      }
      onComplete();
    } finally {
      setBusy(false);
    }
  }

  return (
    <Section title="Bulk invite" hint="Send up to 20 separate emails, each with a single-use registration link.">
      {!started && <>
        <div>
          <label className="label" htmlFor="recipients">Recipients</label>
          <textarea id="recipients" className="input" rows={4} value={input} onChange={e => setInput(e.target.value)}
            placeholder={"Taylor, taylor@example.org\nresearcher@example.org"} />
          <p className="hint">Paste one name and email per line, or just email addresses separated by commas or lines.
            Without a name, the greeting is “Hello,”.</p>
        </div>
        {errors.length > 0 && <Alert>{errors.map((e, i) => <p key={i}>{e}</p>)}</Alert>}
      </>}
      {(started || recipients.length > 0) && <div>
        <h3 className="text-sm font-semibold" aria-live="polite">
          {started ? `${sent} of ${rows.length} sent · ${failed} failed` : `Preview (${recipients.length})`}
        </h3>
        <ul className="divide-y divide-slate-100 text-sm">
          {(started ? rows : recipients).map(({ name, email }, i) => (
            <li key={email} className="flex flex-wrap justify-between gap-2 py-2">
              <span className="break-all">{name && <strong>{name} · </strong>}{email}</span>
              {started && <span className={rows[i].error ? "text-red-700" : rows[i].status === "Sent" ? "text-green-700" : ""}>
                {rows[i].status}{rows[i].error && ` — ${rows[i].error}`}
              </span>}
            </li>
          ))}
        </ul>
      </div>}
      <div className="flex flex-wrap items-end gap-3">
        <div>
          <label className="label" htmlFor="bulk-days">Valid (days)</label>
          <input className="input w-24" type="number" min={1} max={60} id="bulk-days" disabled={started}
            value={days || ""} onChange={e => setDays(Number(e.target.value))} />
        </div>
        {busy ? <p className="hint">Sending… Keep this page open.</p> : <>
          {!started && <button className="btn btn-primary" onClick={send}
            disabled={!recipients.length || !!errors.length || !Number.isInteger(days) || days < 1 || days > 60}>
            Send invitations
          </button>}
          {failed > 0 && <button className="btn btn-primary" onClick={send}>Retry failed ({failed})</button>}
          {started && <button className="btn" onClick={() => { setRows([]); setInput(""); }}>New batch</button>}
        </>}
      </div>
    </Section>
  );
}
