import type { SeriesPoint } from "./types";
import { fmtDay, fmtPct, isNum } from "./format";

interface Props {
  series: SeriesPoint[];
  reference?: number | null; // prior-7 average, drawn as a dashed line
  label: string;
  width?: number;
  height?: number;
}

/** 14-day sparkline in inline SVG. Unmeasured days break the line (never drawn as 0). */
export function Sparkline({ series, reference, label, width = 160, height = 40 }: Props) {
  const pts = series.slice(-14);
  const vals = pts.map((p) => p.value).filter(isNum);
  if (vals.length === 0) {
    return <span className="spark-empty">No measured days</span>;
  }
  const all = isNum(reference) ? [...vals, reference] : vals;
  let lo = Math.min(...all);
  let hi = Math.max(...all);
  const pad = Math.max((hi - lo) * 0.15, 0.01);
  lo -= pad;
  hi += pad;
  const n = pts.length;
  const x = (i: number) => (n <= 1 ? width / 2 : 3 + (i * (width - 6)) / (n - 1));
  const y = (v: number) => height - 3 - ((v - lo) / (hi - lo)) * (height - 6);

  // Split into segments at nulls.
  const segs: string[] = [];
  let cur: string[] = [];
  pts.forEach((p, i) => {
    if (isNum(p.value)) cur.push(`${x(i).toFixed(1)},${y(p.value).toFixed(1)}`);
    else if (cur.length) {
      segs.push(cur.join(" "));
      cur = [];
    }
  });
  if (cur.length) segs.push(cur.join(" "));

  const lastIdx = pts.length - 1;
  const last = pts[lastIdx];
  const first = pts.find((p) => isNum(p.value));
  const gaps = pts.filter((p) => !isNum(p.value)).length;
  const desc =
    `${label}: ${fmtPct(first?.value)} on ${fmtDay(first?.day)} to ${fmtPct(last.value)} on ${fmtDay(last.day)}` +
    (gaps ? `, ${gaps} day${gaps > 1 ? "s" : ""} not measured` : "");

  return (
    <svg className="spark" width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={desc}>
      <title>{desc}</title>
      {isNum(reference) && (
        <line x1={0} x2={width} y1={y(reference)} y2={y(reference)} className="spark-ref" />
      )}
      {segs.map((s, i) =>
        s.includes(" ") ? (
          <polyline key={i} points={s} className="spark-line" />
        ) : (
          <circle key={i} cx={s.split(",")[0]} cy={s.split(",")[1]} r={1.5} className="spark-dot" />
        ),
      )}
      {isNum(last.value) && <circle cx={x(lastIdx)} cy={y(last.value)} r={3} className="spark-last" />}
    </svg>
  );
}

/** Two-value bar: baseline (hollow) vs now (filled), 0..100%. */
export function ShiftBar({ from, to }: { from: number | null; to: number | null }) {
  if (!isNum(from) || !isNum(to)) return null;
  const w = 64;
  return (
    <svg className="shift" width={w} height={10} viewBox={`0 0 ${w} 10`} aria-hidden="true">
      <rect x={0} y={3} width={w} height={4} rx={2} className="shift-track" />
      <rect x={0} y={3} width={Math.max(1, to * w)} height={4} rx={2} className={to < from ? "shift-now down" : "shift-now up"} />
      <line x1={from * w} x2={from * w} y1={0} y2={10} className="shift-base" />
    </svg>
  );
}
