// Shapes of the HTTP API (part2/CONTRACT.md §5). Fields the contract marks optional, or that a
// producer may omit, are typed optional so the page degrades instead of crashing.

export type Severity = "good" | "watch" | "bad";

export interface SeriesPoint {
  day: string;
  value: number | null;
  coverage: number | null;
}

export interface Kpi {
  latest: number | null;
  prior7: number | null;
  delta_pp: number | null;
  coverage_latest: number | null;
  series: SeriesPoint[];
}

export interface Cause {
  type: "competitor" | "ads" | "stock" | string;
  text: string;
  brand?: string;
  since?: string;
}

export interface StoreLoss {
  store_id: string;
  store_name: string;
  baseline: number | null;
  now: number | null;
  delta_pp: number | null;
}

export interface Loss {
  keyword: string;
  city: string;
  store_id?: string | null;
  store_name?: string | null;
  latest?: number | null;
  prior7?: number | null;
  baseline: number | null;
  now: number | null;
  since: string | null;
  delta_pp: number;
  monthly_searches: number;
  impact: number;
  causes: Cause[];
  stores?: StoreLoss[];
}

export interface StockAlert {
  product_id: string;
  title: string;
  store_id: string;
  store_name: string;
  city: string;
  oos_since: string;
  days_oos: number;
  prior_in_stock_rate: number | null;
  keywords: string[];
}

export interface CompetitorMove {
  brand: string;
  keyword: string;
  city: string;
  metric: "organic" | "sponsored" | string;
  baseline: number | null;
  now: number | null;
  delta_pp: number;
  since: string;
}

export interface Coverage {
  trusted: boolean;
  summary: string;
  latest_day: string | null;
  cells: Record<string, number>;
  aliases: { store_id: string; canonical_store_id: string; evidence: string }[];
  gaps: { kind: string; day?: string; store_ids?: string[]; keywords?: number; text: string }[];
  notes: string[];
}

export interface Brief {
  brand: string;
  latest_day: string | null;
  city: string | null;
  cities: string[];
  headline: { text: string; severity: Severity; facts?: string[] };
  kpis: { organic: Kpi; sponsored: Kpi };
  losses: Loss[];
  stock_alerts: StockAlert[];
  competitors: CompetitorMove[];
  coverage: Coverage;
  demo?: boolean; // set only when the server serves NETR_DEMO_BRIEF (sample numbers, not filtered)
}

export interface ToolCall {
  name: string;
  args: unknown;
  result: unknown;
}

export interface AskResponse {
  answer: string;
  verified: boolean;
  unverified_numbers: (string | number)[];
  latest_day: string | null;
  tool_calls: ToolCall[];
  provider: string | null;
  model: string | null;
  error: string | null;
}
