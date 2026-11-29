// Formatting. Dates are split as strings: `new Date("2026-11-11")` parses as UTC and would
// render "Nov 10" west of Greenwich.

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const ISO_DAY = /\b(\d{4})-(\d{2})-(\d{2})\b/g;

export function fmtDay(day: string | null | undefined): string {
  if (!day) return "—";
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(day);
  if (!m) return day;
  return `${MONTHS[Number(m[2]) - 1] ?? m[2]} ${Number(m[3])}`;
}

/** Replace ISO dates inside server-written sentences with "Nov 11". */
export function fmtText(text: string): string {
  return text.replace(ISO_DAY, (_s, _y, mo, d) => `${MONTHS[Number(mo) - 1] ?? mo} ${Number(d)}`);
}

export const isNum = (v: unknown): v is number => typeof v === "number" && Number.isFinite(v);

/** Share 0..1 → "41%". Unmeasured is never shown as 0. */
export function fmtPct(v: number | null | undefined, unmeasured = "Not measured"): string {
  return isNum(v) ? `${Math.round(v * 100)}%` : unmeasured;
}

const MINUS = "−";

/** Percentage points, signed: "+3.1 pp" / "−16.5 pp". */
export function fmtPp(v: number | null | undefined, digits = 1): string {
  if (!isNum(v)) return "—";
  const r = Number(v.toFixed(digits));
  if (r === 0) return `0 pp`;
  return `${r > 0 ? "+" : MINUS}${Math.abs(r).toFixed(digits)} pp`;
}

/** 15205 → "15.2k". */
export function fmtCount(n: number | null | undefined): string {
  if (!isNum(n)) return "—";
  const a = Math.abs(n);
  if (a >= 1_000_000) return `${(a / 1_000_000).toFixed(1)}M`;
  if (a >= 10_000) return `${Math.round(a / 1000)}k`;
  if (a >= 1000) return `${(a / 1000).toFixed(1)}k`;
  return `${Math.round(a)}`;
}

export function deltaClass(v: number | null | undefined, threshold = 0.5): "up" | "down" | "flat" {
  if (!isNum(v) || Math.abs(v) < threshold) return "flat";
  return v > 0 ? "up" : "down";
}

export function arrow(v: number | null | undefined, threshold = 0.5): string {
  const c = deltaClass(v, threshold);
  return c === "up" ? "▲" : c === "down" ? "▼" : "→";
}
