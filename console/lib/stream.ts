import type { Step } from "./types";

/** Read a text/event-stream response, one `data: {json}` per step. */
export async function* readSteps(response: Response): AsyncGenerator<Step> {
  if (!response.body) return;
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let cut: number;
    while ((cut = buffer.indexOf("\n\n")) >= 0) {
      const block = buffer.slice(0, cut);
      buffer = buffer.slice(cut + 2);
      for (const line of block.split("\n")) {
        if (line.startsWith("data: ")) yield JSON.parse(line.slice(6)) as Step;
      }
    }
  }
}

/** Play recorded steps with a short pause between them, so a replay reads like a live run. */
export async function* replaySteps(steps: Step[], pause = 550): AsyncGenerator<Step> {
  for (const s of steps) {
    await new Promise((r) => setTimeout(r, s.step === "check" ? pause * 1.4 : pause));
    yield s;
  }
}
