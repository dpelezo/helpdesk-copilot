// The events the assist API streams (app/api/assist.py), and the replay files share the same shape.

export type Employee = { id: string; name: string; title: string; department: string; site: string };
export type Card = { scenario: string; hint: string; approval: boolean; employee: Employee };

export type Hypothesis = { cause: string; issue: string; summary: string; fix: string; checks: string[]; action?: string | null };
export type Proposal = {
  tool: string;
  employee_id: string;
  cause: string;
  reason: string;
  evidence: { tool: string; result: unknown }[];
  identity_check: string;
  error?: string;
};

export type TurnKind = "chat" | "issue_followup" | "policy" | "new_issue";

export type Step =
  | { step: "start"; thread: string; trace_id: string | null; replay?: boolean; ticket: { id: string; subject: string; message: string; employee_id: string } }
  | { step: "route"; route: string | null; path: string; confidence: string | null; reason: string }
  | { step: "answer"; answer: string; citations: string[]; retrieved: string[]; unsupported: boolean; error: string | null }
  | { step: "retrieve"; entry: string[]; issues: string[]; hypotheses: Hypothesis[] }
  | { step: "plan"; next_check: string | null }
  | { step: "check"; tool: string; arguments: Record<string, unknown>; ok: boolean; result: unknown }
  | { step: "decide"; cause: string | null; stop: string; reason: string; requested_check: string | null }
  | { step: "gap"; kind: string; findings: string[]; missing: string; count: number }
  | { step: "approval_needed"; proposal: Proposal }
  | { step: "approval"; action: string; approver: string; reason: string | null }
  | { step: "act"; tool: string; result: Record<string, unknown> }
  | { step: "followup"; thread: string; trace_id: string | null }
  | { step: "turn"; kind: TurnKind; reason: string }
  | {
      step: "reply";
      kind: TurnKind;
      reply: string;
      citations: string[];
      handoff: boolean;
      gap: { kind: string; missing: string; count: number } | null;
      dropped: number;
      guarded: boolean;
      error: string | null;
    }
  | {
      step: "done";
      kind: "diagnosis" | "policy" | "followup";
      handoff?: boolean;
      cause?: string | null;
      stop?: string;
      reason?: string;
      reply?: string;
      fix?: string | null;
      awaiting_approval?: boolean;
      proposal?: Proposal | null;
      action?: Record<string, unknown> | null;
      gap?: { kind: string } | null;
      tokens?: number;
      planted?: string | null;
      correct?: boolean | null;
    }
  | { step: "error"; error: string };

// A ticket waiting for a helpdesk agent's approval: GET /api/v1/assist/pending (#71).
export type Waiting = {
  thread: string;
  ticket: string;
  channel: "chat" | "voice";
  subject: string;
  message: string;
  reason: string;
  cause: string | null;
  reply: string;
  employee: { id: string; name: string; title: string; department: string };
  proposal: Proposal;
  at: string;
};
