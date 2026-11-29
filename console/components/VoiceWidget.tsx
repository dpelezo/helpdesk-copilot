"use client";

import { createElement, useEffect, useState } from "react";

/** The Telnyx voice assistant (#71): a call button that talks to the same copilot through its
 *  voice tools. The page carries only the assistant id; Telnyx brokers the call. Loaded in the
 *  browser only, after the page is up, so it never blocks the demo. */
export function VoiceWidget({ assistantId }: { assistantId: string }) {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    import("@telnyx/ai-agent-widget").then(() => setReady(true)).catch(() => setReady(false));
  }, []);
  if (!ready) return null;
  return createElement("telnyx-ai-agent", { "agent-id": assistantId });
}
