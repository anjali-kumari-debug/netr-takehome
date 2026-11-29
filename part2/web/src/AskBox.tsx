import { useEffect, useRef, useState, type FormEvent } from "react";
import type { AskResponse } from "./types";
import { Markdown } from "./Markdown";
import { fmtDay } from "./format";

const SUGGESTIONS = [
  "How did we do on protein bar this week?",
  "Why did protein bar drop in Bengaluru?",
  "Is anything out of stock that shouldn't be?",
  "Who took our slots on energy bar?",
];

type Turn =
  | { role: "user"; content: string }
  | { role: "assistant"; content: string; res: AskResponse };

function compact(v: unknown, max = 600): string {
  let s: string;
  try {
    s = JSON.stringify(v);
  } catch {
    s = String(v);
  }
  if (s === undefined) s = "";
  return s.length > max ? `${s.slice(0, max)}… (${s.length.toLocaleString()} chars)` : s;
}

function Answer({ res }: { res: AskResponse }) {
  const unverified = res.unverified_numbers ?? [];
  return (
    <div className="answer">
      {res.error && (
        <p className="ask-error" role="alert">
          <strong>Not answered:</strong> {res.error}
        </p>
      )}
      {res.answer && <Markdown text={res.answer} />}
      {!res.error && (
        <p className={`verify ${res.verified && unverified.length === 0 ? "ok" : "warn"}`}>
          {res.verified && unverified.length === 0 ? (
            <>
              <span aria-hidden="true">✓ </span>Verified: every number traced to a tool result
            </>
          ) : (
            <>
              <span aria-hidden="true">! </span>Unverified numbers: {unverified.length ? unverified.join(", ") : "could not check"}
            </>
          )}
          {res.latest_day && <span className="muted"> · data for {fmtDay(res.latest_day)}</span>}
        </p>
      )}
      {res.tool_calls?.length > 0 && (
        <details className="howto">
          <summary>How I got this ({res.tool_calls.length} lookup{res.tool_calls.length > 1 ? "s" : ""})</summary>
          <ol>
            {res.tool_calls.map((t, i) => (
              <li key={i}>
                <code className="tool-name">{t.name}</code>
                <code className="tool-args">({compact(t.args, 200)})</code>
                <pre className="tool-result">{compact(t.result)}</pre>
              </li>
            ))}
          </ol>
          {res.model && (
            <p className="muted small">
              Model: {res.provider ? `${res.provider} / ` : ""}
              {res.model}
            </p>
          )}
        </details>
      )}
    </div>
  );
}

export function AskBox() {
  const [turns, setTurns] = useState<Turn[]>([]);
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const endRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (turns.length) endRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }, [turns.length, busy]);

  async function ask(question: string) {
    const text = question.trim();
    if (!text || busy) return;
    // Send only answered exchanges: a failed turn (and the question that caused it) is not context.
    const history: { role: string; content: string }[] = [];
    turns.forEach((t, i) => {
      const next = turns[i + 1];
      if (t.role === "user" && next?.role === "assistant" && !next.res.error) {
        history.push({ role: "user", content: t.content }, { role: "assistant", content: next.content });
      }
    });
    setTurns((ts) => [...ts, { role: "user", content: text }]);
    setQ("");
    setBusy(true);
    let res: AskResponse;
    try {
      const r = await fetch("/api/ask", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ question: text, history }),
      });
      const body = await r.json().catch(() => null);
      if (!r.ok || !body || typeof body.answer !== "string") {
        throw new Error(body?.detail ? String(body.detail) : `Server returned HTTP ${r.status}`);
      }
      res = body as AskResponse;
    } catch (e) {
      res = {
        answer: "",
        verified: false,
        unverified_numbers: [],
        latest_day: null,
        tool_calls: [],
        provider: null,
        model: null,
        error: e instanceof Error ? e.message : String(e),
      };
    }
    setTurns((ts) => [...ts, { role: "assistant", content: res.answer || res.error || "", res }]);
    setBusy(false);
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    void ask(q);
  }

  return (
    <section className="card ask" aria-labelledby="ask-h">
      <h2 id="ask-h">Ask about this data</h2>
      <p className="muted small">Answers come only from the crawled data, with the lookups shown.</p>

      {turns.length > 0 && (
        <div className="convo" aria-live="polite">
          {turns.map((t, i) =>
            t.role === "user" ? (
              <p key={i} className="q">
                <span className="sr-only">You asked: </span>
                {t.content}
              </p>
            ) : (
              <Answer key={i} res={t.res} />
            ),
          )}
          {busy && (
            <p className="muted thinking" role="status">
              Checking the data…
            </p>
          )}
          <div ref={endRef} />
        </div>
      )}

      <form className="ask-form" onSubmit={onSubmit}>
        <label htmlFor="ask-input" className="sr-only">
          Your question
        </label>
        <input
          id="ask-input"
          type="text"
          value={q}
          onChange={(e) => setQ(e.target.value)}
          placeholder="e.g. Why did protein bar drop in Bengaluru?"
          autoComplete="off"
          maxLength={2000}
        />
        <button type="submit" disabled={busy || !q.trim()}>
          {busy ? "Asking…" : "Ask"}
        </button>
      </form>
      <div className="chips suggest" role="group" aria-label="Suggested questions">
        {SUGGESTIONS.map((s) => (
          <button key={s} type="button" className="chip-btn" onClick={() => void ask(s)} disabled={busy}>
            {s}
          </button>
        ))}
      </div>
      {turns.length > 0 && (
        <button type="button" className="linkish small" onClick={() => setTurns([])} disabled={busy}>
          Clear conversation
        </button>
      )}
    </section>
  );
}
