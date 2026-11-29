"use client";

import { useEffect, useRef, useState } from "react";
import { fields } from "@/lib/findings";
import type { Hypothesis, Proposal, Step, TurnKind } from "@/lib/types";

type Check = { tool: string; result?: unknown; ok?: boolean };
type Turn = { kind: TurnKind; reply?: Extract<Step, { step: "reply" }> };

const TURN_NAMES: Record<TurnKind, string> = {
  chat: "Chat",
  issue_followup: "About the issue",
  policy: "Policy question",
  new_issue: "A new problem",
};

export type View = {
  route?: Extract<Step, { step: "route" }>;
  hypotheses: Hypothesis[];
  checks: Check[];
  decision?: Extract<Step, { step: "decide" }>;
  gap?: Extract<Step, { step: "gap" }>;
  proposal?: Proposal;
  approval?: Extract<Step, { step: "approval" }>;
  act?: Extract<Step, { step: "act" }>;
  done?: Extract<Step, { step: "done" }>;
  answer?: Extract<Step, { step: "answer" }>;
  turns: Turn[]; // follow-ups in this thread (#87)
};

export const emptyView = (): View => ({ hypotheses: [], checks: [], turns: [] });

/** Fold one streamed step into what the helpdesk panel shows. */
export function fold(view: View, s: Step): View {
  switch (s.step) {
    case "route": return { ...view, route: s };
    case "answer": return { ...view, answer: s };
    case "retrieve": return { ...view, hypotheses: s.hypotheses };
    case "plan": return s.next_check ? { ...view, checks: [...view.checks, { tool: s.next_check }] } : view;
    case "check": {
      const checks = [...view.checks];
      const i = checks.findIndex((c) => c.tool === s.tool && c.result === undefined);
      if (i >= 0) checks[i] = { tool: s.tool, result: s.result, ok: s.ok };
      else checks.push({ tool: s.tool, result: s.result, ok: s.ok });
      return { ...view, checks };
    }
    case "decide": return { ...view, decision: s };
    case "gap": return { ...view, gap: s };
    case "approval_needed": return { ...view, proposal: s.proposal };
    case "approval": return { ...view, approval: s };
    case "act": return { ...view, act: s };
    case "turn": return { ...view, turns: [...view.turns, { kind: s.kind }] };
    case "reply": {
      const turns = [...view.turns];
      const last = turns.length - 1;
      if (last >= 0) turns[last] = { ...turns[last], reply: s };
      return { ...view, turns };
    }
    case "done":
      if (s.kind === "followup") return view; // the diagnosis's own result stays on the panel
      return { ...view, done: s, proposal: s.awaiting_approval ? (s.proposal ?? view.proposal) : view.proposal };
    default: return view;
  }
}

const TOOL_NAMES: Record<string, string> = {
  account_status: "Identity: account status",
  device_health: "Device management: health",
  installed_software: "Device management: installed software",
  vpn_certificate_status: "VPN gateway: certificate",
  vpn_last_session: "VPN gateway: last session",
  service_status: "Service status",
  printer_status: "Printers",
  recent_tickets: "Ticket history",
  unlock_account: "Unlock the account",
  reset_mfa: "Reset MFA",
};
export const toolName = (t: string) => TOOL_NAMES[t] ?? t;

export type Decision = { action: "approve" | "edit" | "reject"; approver: string; identity_verified: boolean; tool?: string; reason?: string };

export function Panel({ view, busy, onDecide, approvalError, replay }: {
  view: View; busy: boolean; onDecide: (d: Decision) => void; approvalError?: string; replay: boolean;
}) {
  const chosen = view.decision?.cause;
  const nothingYet = !view.route && view.checks.length === 0;
  const latest = useRef<HTMLDivElement>(null);
  const steps = view.checks.length + view.turns.length + (view.turns.at(-1)?.reply ? 1 : 0) + (view.decision ? 1 : 0) + (view.proposal ? 1 : 0) + (view.approval ? 1 : 0) + (view.done ? 1 : 0);
  useEffect(() => {
    // Keep the newest step in view; braces so the effect returns nothing.
    latest.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [steps]);
  return (
    <aside className="panel" aria-label="What the helpdesk sees">
      <header>
        <h2>What the helpdesk sees</h2>
        <p>{replay ? "A recorded run, replayed: no model calls." : "Live: the copilot checks the company's systems before it answers."}</p>
      </header>

      {nothingYet && <section><p className="empty">Send a message and the copilot's work appears here, step by step.</p></section>}

      {view.route && (
        <section aria-live="polite">
          <p className="route">
            {view.route.path === "policy" ? "A policy question: answered from the IT handbook." : "Something is broken: diagnosing."}
          </p>
        </section>
      )}

      {view.answer && (
        <section>
          <h3>Handbook sections used</h3>
          <p>{view.answer.citations.length ? view.answer.citations.map((c) => <span key={c} className="cite">[{c}] </span>) : "None: the handbook doesn't cover this."}</p>
        </section>
      )}

      {view.hypotheses.length > 0 && (
        <section>
          <h3>Possible causes</h3>
          <ul className="causes">
            {view.hypotheses.map((h) => (
              <li key={h.cause} data-state={chosen ? (h.cause === chosen ? "chosen" : "out") : "open"}>
                <span className="mark" aria-hidden="true" />
                <span className="text">{h.summary} <span className="issue">({h.issue})</span>{chosen === h.cause && <span className="visually-hidden"> (chosen)</span>}</span>
              </li>
            ))}
          </ul>
        </section>
      )}

      {view.checks.length > 0 && (
        <section aria-live="polite">
          <h3>Checks on the company&apos;s systems</h3>
          <div className="board">
            {view.checks.map((c, i) => {
              const rows = c.result === undefined ? [] : fields(c.tool, c.result);
              const finding = rows.some((r) => r.finding);
              return (
                <details className="check" key={`${c.tool}-${i}`} open={finding || undefined}
                  data-state={c.result === undefined ? "running" : "done"} data-finding={finding}>
                  <summary>
                    <span className="tool">{toolName(c.tool)}</span>
                    <span className="verdict">{c.result === undefined ? "checking…" : c.ok === false ? "no answer" : finding ? "found a problem" : "looks healthy"}</span>
                  </summary>
                  {rows.length > 0 && (
                    <dl className="fields">
                      {rows.map((r) => (
                        <div key={r.name} style={{ display: "contents" }}>
                          <dt>{r.name}</dt>
                          <dd data-finding={r.finding}>{r.value}{r.finding && <span className="visually-hidden"> (a problem)</span>}</dd>
                        </div>
                      ))}
                    </dl>
                  )}
                </details>
              );
            })}
          </div>
        </section>
      )}

      {view.decision && (
        <section>
          <h3>Diagnosis</h3>
          <div className="decision">
            <p>
              {view.decision.cause === "escalate" || !view.decision.cause
                ? "No listed cause fits the evidence: escalating to a person."
                : view.hypotheses.find((h) => h.cause === view.decision?.cause)?.summary ?? view.decision.cause}
            </p>
            <p className="empty">{view.decision.reason}</p>
          </div>
        </section>
      )}

      {view.gap && (
        <section>
          <div className="decision gap">
            <p><strong>Knowledge gap flagged.</strong> {view.gap.missing}</p>
            <p className="empty">Sent to the knowledge review, so the next release can cover it.</p>
          </div>
        </section>
      )}

      {view.proposal && !view.approval && (
        <Approval proposal={view.proposal} busy={busy} onDecide={onDecide} error={approvalError} replay={replay} />
      )}

      {view.approval && (
        <section>
          <div className={`decision ${view.act ? "ran" : ""}`}>
            <p>
              {view.approval.action === "reject"
                ? `Rejected by ${view.approval.approver}: ${view.approval.reason}`
                : view.act
                  ? `${view.approval.approver} approved. ${toolName(view.act.tool)}: ${view.act.result?.changed ? "done" : "no change needed"}.`
                  : `Approved by ${view.approval.approver}.`}
            </p>
          </div>
        </section>
      )}

      <div ref={latest} />
      {view.done?.planted && !(view.done.awaiting_approval && !view.approval) && (
        <section>
          <div className="reveal">
            <p>
              <strong>{view.done.correct ? "Right." : "Not this time."}</strong> The problem planted in the mock systems was{" "}
              <code>{view.done.planted}</code>; the copilot said <code>{view.done.cause}</code>.
            </p>
          </div>
        </section>
      )}

      {view.turns.length > 0 && (
        <section aria-live="polite">
          <h3>Follow-ups</h3>
          <ol className="turns">
            {view.turns.map((t, i) => (
              <li key={i} className="turn" data-handoff={t.reply?.handoff || undefined}>
                <span className="kind">{TURN_NAMES[t.kind] ?? t.kind}</span>
                {!t.reply && t.kind !== "new_issue" && <span className="empty"> answering…</span>}
                {t.kind === "new_issue" && <span className="empty"> opened a new ticket below.</span>}
                {t.reply && (
                  <span className="detail">
                    {t.reply.handoff
                      ? " No published knowledge answers it: handed to a helpdesk agent, gap flagged for the knowledge review."
                      : t.reply.citations.length
                        ? <> Answered only from {t.reply.citations.map((c) => <span key={c} className="cite">[{c}] </span>)}</>
                        : " Talked, gave no fix."}
                    {t.reply.dropped > 0 && ` Removed ${t.reply.dropped} sentence${t.reply.dropped > 1 ? "s" : ""} with no allowed source.`}
                    {t.reply.guarded && " The drafted reply read like a fix, so it was replaced."}
                  </span>
                )}
              </li>
            ))}
          </ol>
        </section>
      )}
    </aside>
  );
}

export function Approval({ proposal, busy, onDecide, error, replay, id = "approval" }: {
  proposal: Proposal; busy: boolean; onDecide: (d: Decision) => void; error?: string; replay: boolean; id?: string;
}) {
  const [verified, setVerified] = useState(false);
  const [approver, setApprover] = useState("Helpdesk agent");
  const [reason, setReason] = useState("");
  const [other, setOther] = useState(proposal.tool === "unlock_account" ? "reset_mfa" : "unlock_account");
  return (
    <section>
      <div className="approval" role="group" aria-labelledby={`${id}-title`}>
        <h3 id={`${id}-title`}>Approval needed: {toolName(proposal.tool)}</h3>
        <p>This changes the employee&apos;s account, so a helpdesk agent decides. The copilot only recommends.</p>
        <p className="empty">{proposal.reason}</p>
        <label>
          <input type="checkbox" checked={verified} onChange={(e) => setVerified(e.target.checked)} />
          I verified the employee&apos;s identity (handbook pw-4: a call back on the directory number).
        </label>
        <label>
          Your name
          <input type="text" value={approver} onChange={(e) => setApprover(e.target.value)} aria-label="Approver name" />
        </label>
        <div className="row">
          <button className="approve" disabled={busy || !verified || !approver.trim()}
            onClick={() => onDecide({ action: "approve", approver, identity_verified: true })}>
            Approve: {toolName(proposal.tool).toLowerCase()}
          </button>
          <select value={other} onChange={(e) => setOther(e.target.value)} aria-label="A different account change">
            <option value="unlock_account">Unlock the account</option>
            <option value="reset_mfa">Reset MFA</option>
          </select>
          <button className="other" disabled={busy || !verified || !approver.trim()}
            onClick={() => onDecide({ action: "edit", approver, identity_verified: true, tool: other })}>
            Run this instead
          </button>
        </div>
        <div className="row">
          <input type="text" placeholder="Reason for rejecting" value={reason} onChange={(e) => setReason(e.target.value)} aria-label="Reason for rejecting" />
          <button className="reject" disabled={busy || !reason.trim() || !approver.trim()}
            onClick={() => onDecide({ action: "reject", approver, identity_verified: verified, reason })}>
            Reject
          </button>
        </div>
        {replay && <p className="empty">Replay: approving plays the change; nothing is sent anywhere.</p>}
        {!verified && <p className="empty">Approve and Run this instead are available once identity is verified.</p>}
        {error && <p className="error" role="alert">{error}</p>}
      </div>
    </section>
  );
}
