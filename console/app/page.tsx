"use client";

import Link from "next/link";
import { useEffect, useRef, useState } from "react";
import { type Decision, emptyView, fold, Panel, toolName, type View } from "@/components/Panel";
import { VoiceWidget } from "@/components/VoiceWidget";
import { readSteps, replaySteps } from "@/lib/stream";
import type { Card, Step } from "@/lib/types";

type Message = { who: "me" | "desk" | "system"; text: string; citations?: string[] };
type Mode = "live" | "replay";
type Live = "ready" | "starting" | "idle" | "failed" | "offline";

const LIVE_WORDS: Record<Live, string> = {
  ready: "Live copilot ready",
  starting: "Live copilot starting",
  idle: "Live copilot connected",
  failed: "Live copilot unavailable",
  offline: "Replay only",
};

const ASSISTANT_ID = process.env.NEXT_PUBLIC_TELNYX_ASSISTANT_ID ?? ""; // public: the page only carries the id

const initials = (name: string) => name.split(/\s+/).map((p) => p[0]).slice(0, 2).join("").toUpperCase();

export default function Home() {
  const [cards, setCards] = useState<Card[]>([]);
  const [mode, setMode] = useState<Mode>("live");
  const [liveAvailable, setLiveAvailable] = useState(true);
  const [live, setLive] = useState<Live>("idle");
  const [card, setCard] = useState<Card | null>(null);
  const [messages, setMessages] = useState<Message[]>([]);
  const [view, setView] = useState<View>(emptyView());
  const [thread, setThread] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [text, setText] = useState("");
  const [approvalError, setApprovalError] = useState<string>();
  const [tab, setTab] = useState<"chat" | "panel">("chat");
  const end = useRef<HTMLDivElement>(null);

  useEffect(() => {
    (async () => {
      const live = await fetch("/api/scenarios").catch(() => null);
      if (live?.ok) {
        setCards(await live.json());
        return;
      }
      setLiveAvailable(false);
      setLive("offline");
      setMode("replay");
      setCards(await (await fetch("/replay/cards.json")).json());
    })();
  }, []);

  useEffect(() => {
    // Ask the API whether live mode can answer yet: after a deploy it takes a minute to start.
    if (!liveAvailable) return;
    let stop = false;
    const poll = async () => {
      const r = await fetch("/api/status").catch(() => null);
      const state: Live = r?.ok ? (await r.json()).live : "offline";
      if (stop) return;
      setLive(state);
      if (state === "starting" || state === "idle") setTimeout(poll, 4000);
    };
    void poll();
    return () => { stop = true; };
  }, [liveAvailable]);

  useEffect(() => {
    // Braces matter: newer browsers return a Promise from scrollIntoView, and an effect must return nothing.
    end.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [messages]);

  const say = (m: Message) => setMessages((ms) => [...ms, m]);

  function signIn(c: Card) {
    setCard(c);
    setView(emptyView());
    setThread(null);
    setText("");
    setApprovalError(undefined);
    setMessages([{ who: "system", text: `Signed in as ${c.employee.name}, ${c.employee.title}. Tell the helpdesk what's wrong, in your own words.` }]);
  }

  async function play(steps: AsyncGenerator<Step>, resumed = false) {
    for await (const s of steps) {
      setView((v) => fold(v, s));
      if (s.step === "start") setThread(s.thread);
      if (s.step === "answer") say({ who: "desk", text: s.answer || "The handbook doesn't cover that. I can pass it to the helpdesk.", citations: s.citations });
      if (s.step === "act") {
        say({ who: "desk", text: s.tool === "unlock_account"
          ? "Done: your account is unlocked. You can sign in now."
          : "Done: your MFA is reset. Open the authenticator app and enrol again." });
      }
      if (s.step === "approval" && s.action === "reject") {
        say({ who: "desk", text: "A helpdesk agent will contact you about this one; we couldn't make the change from here." });
      }
      if (s.step === "done" && s.kind === "diagnosis" && !resumed) {  // a resumed approval already said it
        if (s.reply && !s.action) say({ who: "desk", text: s.reply });
        if (s.awaiting_approval && s.proposal) {
          say({ who: "system", text: `A helpdesk agent needs to approve: ${toolName(s.proposal.tool).toLowerCase()}. They'll verify it's really you first.` });
          setTab("panel");
        }
      }
      if (s.step === "turn" && s.kind === "new_issue") {
        say({ who: "system", text: "That's a different problem, so the helpdesk opened a new ticket for it." });
        setView(emptyView());
      }
      if (s.step === "reply") {
        say({ who: "desk", text: s.reply, citations: s.citations });
        if (s.handoff) say({ who: "system", text: "Passed to a helpdesk agent. Your question was logged so the guidance can cover it next time." });
      }
      if (s.step === "error") say({ who: "system", text: `${s.error} Try again, or replay a recorded run.` });
    }
  }

  async function send() {
    if (!card || busy) return;
    // In live mode, once a ticket is open, every further message is a follow-up in that thread (#87).
    if (mode === "live" && thread) return followUp();
    setBusy(true);
    setView(emptyView());
    setThread(null);
    try {
      if (mode === "replay") {
        const steps: Step[] = await (await fetch(`/replay/${card.scenario}.json`)).json();
        const start = steps.find((s) => s.step === "start");
        if (start && start.step === "start") say({ who: "me", text: start.ticket.message });
        say({ who: "system", text: "Replaying the message recorded with this ticket, and the copilot's recorded run." });
        await play(replaySteps(steps));
      } else {
        const message = text.trim();
        if (!message) return;
        say({ who: "me", text: message });
        setText("");
        const r = await fetch("/api/assist", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ scenario: card.scenario, text: message }),
        });
        if (!r.ok) {
          const detail = (await r.json().catch(() => ({}))).detail ?? `The copilot answered ${r.status}.`;
          say({ who: "system", text: `${detail}` });
          if (r.status === 429 || r.status === 503) setMode("replay");
          return;
        }
        await play(readSteps(r));
      }
    } finally {
      setBusy(false);
    }
  }

  async function followUp() {
    const message = text.trim();
    if (!message || !thread) return;
    setBusy(true);
    say({ who: "me", text: message });
    setText("");
    try {
      const r = await fetch(`/api/message/${encodeURIComponent(thread)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: message }),
      });
      if (!r.ok) {
        const detail = (await r.json().catch(() => ({}))).detail ?? `The copilot answered ${r.status}.`;
        say({ who: "system", text: `${detail}` });
        if (r.status === 429 || r.status === 503) setMode("replay");
        return;
      }
      await play(readSteps(r));
    } finally {
      setBusy(false);
    }
  }

  async function decide(d: Decision) {
    setApprovalError(undefined);
    setBusy(true);
    try {
      if (mode === "replay") {
        const simulated: Step[] = [{ step: "approval", action: d.action, approver: d.approver, reason: d.reason ?? null }];
        if (d.action !== "reject") simulated.push({ step: "act", tool: d.tool ?? view.proposal?.tool ?? "unlock_account", result: { changed: true, detail: "replayed" } });
        await play(replaySteps(simulated, 450));
        return;
      }
      if (!thread) return;
      const r = await fetch(`/api/approval/${encodeURIComponent(thread)}`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(d),
      });
      if (!r.ok) {
        setApprovalError((await r.json().catch(() => ({}))).detail ?? `The copilot answered ${r.status}.`);
        return;
      }
      await play(readSteps(r), true);
    } finally {
      setBusy(false);
    }
  }

  if (!card) {
    return (
      <>
        <div className="bar">
          <span className="brand"><strong>Kestrel Ridge</strong><span>IT helpdesk</span></span>
          <span className="status" data-live={live} style={{ marginLeft: "auto" }}>{LIVE_WORDS[live]}</span>
          {liveAvailable && <Link className="link" href="/inbox">Helpdesk inbox</Link>}
        </div>
        <main className="signin">
          <h1>Sign in as someone with a problem</h1>
          <p className="lede">
            Everyone here is fictitious, and so is the company. Each person has a real fault planted in the
            company&apos;s mock systems. Describe it in your own words and watch the helpdesk copilot check the
            systems before it answers. Four of them need a helpdesk agent to approve an account change: that&apos;s you too.
          </p>
          <div className="controls">
            <div className="mode" role="group" aria-label="How to run">
              <button aria-pressed={mode === "live"} disabled={!liveAvailable} onClick={() => setMode("live")}>Live</button>
              <button aria-pressed={mode === "replay"} onClick={() => setMode("replay")}>Replay a recorded run</button>
            </div>
            {!liveAvailable && <p className="note">The live copilot isn&apos;t connected right now, so the demo replays recorded runs. No model calls are made.</p>}
            {liveAvailable && mode === "live" && live === "starting" && <p className="note">The live copilot is starting after a deploy. It takes about a minute; replay works now.</p>}
            {liveAvailable && mode === "live" && live === "failed" && <p className="note">The live copilot couldn&apos;t start. Replay works any time.</p>}
            {liveAvailable && mode === "live" && (live === "ready" || live === "idle") && <p className="note">Live runs call the model on a small daily budget. Replay works any time.</p>}
          </div>
          {ASSISTANT_ID && liveAvailable && (
            <section className="call" aria-label="Call the helpdesk">
              <div>
                <h2>Or call the helpdesk</h2>
                <p>
                  Press the call button in the bottom corner, say the name on a card (for example Doth Debith) and what&apos;s wrong. The voice assistant
                  runs the same checks. It can&apos;t confirm who you are, so an account change waits in the{" "}
                  <Link href="/inbox">helpdesk inbox</Link> for an agent.
                </p>
              </div>
              <VoiceWidget assistantId={ASSISTANT_ID} />
            </section>
          )}
          <ul className="people" aria-label="People">
            {cards.map((c) => (
              <li key={c.scenario}>
                <button className="person" onClick={() => signIn(c)}>
                  <span className="who">
                    <span className="avatar" aria-hidden="true">{initials(c.employee.name)}</span>
                    <span>
                      <span className="name">{c.employee.name}</span>
                      <span className="role">{c.employee.title}, {c.employee.site}</span>
                    </span>
                  </span>
                  <span className="says">{c.hint}</span>
                  <span className="foot">
                    <span className="chip">{c.employee.department}</span>
                    {c.approval && <span className="chip needs">Needs an approval</span>}
                  </span>
                </button>
              </li>
            ))}
          </ul>
        </main>
      </>
    );
  }

  return (
    <>
      <div className="bar">
        <span className="brand"><strong>Kestrel Ridge</strong><span>IT helpdesk</span></span>
        <span className="who">{card.employee.name}, {mode === "replay" ? "replay" : "live"}</span>
        <button onClick={() => setCard(null)}>Sign out</button>
      </div>
      <div className="tabs" role="tablist" aria-label="Views">
        <button role="tab" aria-selected={tab === "chat"} onClick={() => setTab("chat")}>Chat</button>
        <button role="tab" aria-selected={tab === "panel"} onClick={() => setTab("panel")}>Helpdesk view</button>
      </div>
      <div className="session" data-tab={tab}>
        <section className="chat" aria-label="Chat with the helpdesk">
          <header>
            <h2>Chat with the helpdesk</h2>
            <p>{card.employee.name}, {card.employee.department}</p>
          </header>
          <div className="messages" aria-live="polite">
            {messages.map((m, i) => (
              <div key={i} className={`msg ${m.who}`}>
                {m.who === "desk" && <span className="from">Helpdesk</span>}
                {m.text}
                {m.citations && m.citations.some((c) => !m.text.includes(`[${c}]`)) && (
                  // only sources the reply doesn't already cite in its text
                  <span> {m.citations.filter((c) => !m.text.includes(`[${c}]`)).map((c) => <span key={c} className="cite">[{c}] </span>)}</span>
                )}
              </div>
            ))}
            {busy && <div className="msg system">The copilot is working…</div>}
            <div ref={end} />
          </div>
          <form className="compose" onSubmit={(e) => { e.preventDefault(); void send(); }}>
            {mode === "replay" ? (
              <button type="submit" disabled={busy} style={{ flex: 1 }}>Play the recorded conversation</button>
            ) : (
              <>
                <label htmlFor="message" className="visually-hidden">Your message</label>
                <textarea id="message" rows={2} value={text} placeholder={thread ? "Reply, or ask about the fix" : card.hint} disabled={busy}
                  onChange={(e) => setText(e.target.value)}
                  onKeyDown={(e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); void send(); } }} />
                <button type="submit" disabled={busy || !text.trim()}>Send</button>
              </>
            )}
          </form>
        </section>
        <Panel view={view} busy={busy} onDecide={decide} approvalError={approvalError} replay={mode === "replay"} />
      </div>
    </>
  );
}
