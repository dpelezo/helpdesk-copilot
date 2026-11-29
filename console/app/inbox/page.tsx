"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { Approval, type Decision, toolName } from "@/components/Panel";
import { fields } from "@/lib/findings";
import { readSteps } from "@/lib/stream";
import type { Waiting } from "@/lib/types";

type Outcome = { thread: string; text: string };

export default function Inbox() {
  const [items, setItems] = useState<Waiting[] | null>(null);
  const [offline, setOffline] = useState(false);
  const [busy, setBusy] = useState<string | null>(null);
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [done, setDone] = useState<Outcome[]>([]);

  const load = useCallback(async () => {
    const r = await fetch("/api/pending", { cache: "no-store" }).catch(() => null);
    if (!r?.ok) {
      setOffline(true);
      setItems([]);
      return;
    }
    setOffline(false);
    setItems(await r.json());
  }, []);

  useEffect(() => {
    void load();
    const timer = setInterval(() => void load(), 5000); // a phone ticket can arrive at any time
    return () => clearInterval(timer);
  }, [load]);

  async function decide(w: Waiting, d: Decision) {
    setBusy(w.thread);
    setErrors((e) => ({ ...e, [w.thread]: "" }));
    try {
      const r = await fetch(`/api/approval/${encodeURIComponent(w.thread)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(d),
      });
      if (!r.ok) {
        const detail = (await r.json().catch(() => ({}))).detail ?? `The copilot answered ${r.status}.`;
        setErrors((e) => ({ ...e, [w.thread]: detail }));
        return;
      }
      let text = d.action === "reject" ? `Rejected: ${d.reason}` : "Approved.";
      for await (const s of readSteps(r)) {
        if (s.step === "act") text = `${toolName(s.tool)}: ${s.result?.changed ? "done" : "no change needed"}.`;
      }
      setDone((o) => [{ thread: w.thread, text: `${w.employee.name}. ${text}` }, ...o]);
      await load();
    } finally {
      setBusy(null);
    }
  }

  return (
    <>
      <div className="bar">
        <span className="brand"><strong>Kestrel Ridge</strong><span>IT helpdesk</span></span>
        <Link className="link" href="/" style={{ marginLeft: "auto" }}>Back to the demo</Link>
      </div>
      <main className="inbox">
        <h1>Helpdesk inbox</h1>
        <p className="lede">
          Account changes the copilot recommended and is not allowed to make. A phone ticket ends here: the voice
          assistant can&apos;t verify who is calling, so a helpdesk agent confirms it&apos;s them, then decides.
        </p>
        {offline && <p className="note">The live copilot isn&apos;t connected, so there is no inbox to show.</p>}
        {done.length > 0 && (
          <ul className="outcomes" aria-live="polite">
            {done.map((o) => <li key={o.thread}>{o.text}</li>)}
          </ul>
        )}
        {items === null && <p className="note">Loading…</p>}
        {items?.length === 0 && !offline && (
          <p className="note">Nothing is waiting. When a call or chat needs an account change, it appears here.</p>
        )}
        <div className="waiting">
          {items?.map((w) => (
            <article key={w.thread} className="ticket">
              <header>
                <span className="chip needs">{w.channel === "voice" ? "Phone" : "Chat"}</span>
                <h2>{w.employee.name}</h2>
                <p className="role">{w.employee.title}, {w.employee.department}</p>
              </header>
              <blockquote>{w.message}</blockquote>
              <h3>Diagnosis</h3>
              <p>{w.reason}</p>
              <h3>Evidence</h3>
              <div className="board">
                {w.proposal.evidence.map((ev, i) => {
                  const rows = fields(ev.tool, ev.result);
                  const finding = rows.some((r) => r.finding);
                  return (
                    <details className="check" key={`${ev.tool}-${i}`} open={finding || undefined} data-state="done" data-finding={finding}>
                      <summary>
                        <span className="tool">{toolName(ev.tool)}</span>
                        <span className="verdict">{finding ? "found a problem" : "looks healthy"}</span>
                      </summary>
                      {rows.length > 0 && (
                        <dl className="fields">
                          {rows.map((r) => (
                            <div key={r.name} style={{ display: "contents" }}>
                              <dt>{r.name}</dt>
                              <dd data-finding={r.finding}>{r.value}</dd>
                            </div>
                          ))}
                        </dl>
                      )}
                    </details>
                  );
                })}
              </div>
              <Approval id={`approval-${w.thread}`} proposal={w.proposal} busy={busy === w.thread}
                onDecide={(d) => void decide(w, d)} error={errors[w.thread] || undefined} replay={false} />
            </article>
          ))}
        </div>
      </main>
    </>
  );
}
