import { Fragment, useEffect, useState } from "react";
import type { Brief, Cause, CompetitorMove, Coverage, Kpi, Loss, StockAlert } from "./types";
import { arrow, deltaClass, fmtCount, fmtDay, fmtPct, fmtPp, fmtText, isNum } from "./format";
import { ShiftBar, Sparkline } from "./Sparkline";
import { AskBox } from "./AskBox";

const SEVERITY_LABEL = { bad: "Needs attention", watch: "Worth watching", good: "On track" } as const;

type Load = { state: "loading" } | { state: "error"; message: string } | { state: "ok"; brief: Brief };

async function fetchBrief(city: string | null): Promise<Brief> {
  const r = await fetch(city ? `/api/brief?city=${encodeURIComponent(city)}` : "/api/brief");
  const body = await r.json().catch(() => null);
  if (!r.ok) throw new Error(body?.detail ?? `Server returned HTTP ${r.status}`);
  return body as Brief;
}

export function App() {
  const [city, setCity] = useState<string | null>(null);
  const [load, setLoad] = useState<Load>({ state: "loading" });
  const [cities, setCities] = useState<string[]>([]);
  const [refreshing, setRefreshing] = useState(false);

  useEffect(() => {
    let live = true;
    setRefreshing(true);
    fetchBrief(city)
      .then((b) => {
        if (!live) return;
        setLoad({ state: "ok", brief: b });
        if (b.cities?.length) setCities((c) => (c.length ? c : b.cities));
      })
      .catch((e: Error) => live && setLoad({ state: "error", message: e.message }))
      .finally(() => live && setRefreshing(false));
    return () => {
      live = false;
    };
  }, [city]);

  const brief = load.state === "ok" ? load.brief : null;

  return (
    <>
      <a className="skip" href="#main">
        Skip to brief
      </a>
      <header className="top">
        <div className="top-inner">
          <div className="brand">
            <span className="brand-name">{brief?.brand ?? "Peakfuel"}</span>
            <span className="brand-sub">QuickShelf morning brief</span>
          </div>
          {brief && (
            <p className="asof">
              Data for <strong>{fmtDay(brief.latest_day)}</strong>
              <span className="muted"> · latest crawled day</span>
            </p>
          )}
          <CityFilter cities={cities} value={city} onChange={setCity} />
          {brief && <TrustBadge coverage={brief.coverage} />}
        </div>
      </header>

      <main id="main" className={refreshing && brief ? "page stale" : "page"} aria-busy={refreshing}>
        {load.state === "loading" && <p className="card muted" role="status">Loading the brief…</p>}
        {load.state === "error" && (
          <div className="card notice" role="alert">
            <h2>The brief is not available yet</h2>
            <p>{load.message}</p>
          </div>
        )}
        {brief?.demo && (
          <p className="card notice small" role="note">
            <strong>Sample data.</strong> This server is showing a fixed demo brief (NETR_DEMO_BRIEF); the city filter does not
            change the numbers.
          </p>
        )}
        {brief && <BriefView brief={brief} />}
        <AskBox />
        <footer className="foot muted small">
          Shares are weighted by monthly searches. First screen = positions 1–8. Organic (earned) and sponsored (paid)
          are measured separately. "Not measured" means we have no trusted data, not zero.
        </footer>
      </main>
    </>
  );
}

function CityFilter({ cities, value, onChange }: { cities: string[]; value: string | null; onChange: (c: string | null) => void }) {
  const opts: (string | null)[] = [null, ...cities];
  return (
    <div className="seg" role="group" aria-label="City">
      {opts.map((c) => (
        <button key={c ?? "all"} type="button" aria-pressed={value === c} onClick={() => onChange(c)}>
          {c ?? "All cities"}
        </button>
      ))}
    </div>
  );
}

function TrustBadge({ coverage }: { coverage: Coverage }) {
  const ok = coverage?.trusted;
  return (
    <a href="#trust" className={`badge ${ok ? "ok" : "warn"}`} title={coverage?.summary}>
      <span aria-hidden="true">{ok ? "✓" : "!"}</span> {ok ? "Data checked" : "Partial data"}
    </a>
  );
}

function BriefView({ brief }: { brief: Brief }) {
  const sev = brief.headline?.severity ?? "watch";
  return (
    <>
      <section className={`headline sev-${sev}`} aria-labelledby="headline-h">
        <p className="sev-label">
          <span aria-hidden="true">{sev === "good" ? "✓" : sev === "bad" ? "▼" : "●"}</span> {SEVERITY_LABEL[sev] ?? sev}
          {brief.city && !brief.demo ? ` · ${brief.city}` : " · All cities"}
        </p>
        <h1 id="headline-h">{fmtText(brief.headline?.text ?? "")}</h1>
        {brief.headline?.facts && brief.headline.facts.length > 0 && (
          <details className="facts-wrap">
            <summary>Show the evidence ({brief.headline.facts.length} facts)</summary>
            <ul className="facts">
              {brief.headline.facts.map((f, i) => (
                <li key={i}>{fmtText(f)}</li>
              ))}
            </ul>
          </details>
        )}
      </section>

      <div className="kpis">
        <KpiTile title="Organic first-screen share" tag="earned" kpi={brief.kpis?.organic} />
        <KpiTile title="Sponsored first-screen share" tag="paid" kpi={brief.kpis?.sponsored} />
      </div>

      <Losses losses={brief.losses ?? []} />
      <div className="two-col">
        <StockAlerts alerts={brief.stock_alerts ?? []} />
        <Competitors moves={brief.competitors ?? []} />
      </div>
      <TrustPanel coverage={brief.coverage} />
    </>
  );
}

function KpiTile({ title, tag, kpi }: { title: string; tag: string; kpi?: Kpi }) {
  const measured = kpi && isNum(kpi.latest);
  const d = kpi?.delta_pp;
  const cls = deltaClass(d);
  const cov = kpi?.coverage_latest;
  return (
    <section className="card kpi" aria-label={`${title} (${tag})`}>
      <h2 className="kpi-title">
        {title} <span className={`tag tag-${tag}`}>{tag}</span>
      </h2>
      <div className="kpi-body">
        <div>
          <p className={measured ? "kpi-value" : "kpi-value unmeasured"}>{fmtPct(kpi?.latest)}</p>
          {measured && isNum(d) ? (
            <p className={`delta ${cls}`}>
              <span aria-hidden="true">{arrow(d)} </span>
              {fmtPp(d)} <span className="muted">vs prior 7 days ({fmtPct(kpi?.prior7, "n/a")})</span>
            </p>
          ) : (
            <p className="delta flat muted">{measured ? "No prior week to compare" : "No trusted data for the latest day"}</p>
          )}
        </div>
        {kpi?.series?.length ? <Sparkline series={kpi.series} reference={kpi.prior7} label={`${title}, last 14 days`} /> : null}
      </div>
      {isNum(cov) && cov < 0.995 && (
        <p className="cov-note">
          <span aria-hidden="true">! </span>Based on {fmtPct(cov)} of search volume measured on the latest day
        </p>
      )}
    </section>
  );
}

const CAUSE_LABEL: Record<string, string> = { competitor: "Competitor", ads: "Our ads", stock: "Out of stock" };

function CauseChip({ c }: { c: Cause }) {
  const label = c.type === "competitor" && c.brand ? `Competitor: ${c.brand}` : CAUSE_LABEL[c.type] ?? c.type;
  return <span className={`chip cause-${c.type}`}>{label}</span>;
}

function Losses({ losses }: { losses: Loss[] }) {
  const [open, setOpen] = useState<Record<string, boolean>>({});
  return (
    <section className="card" aria-labelledby="loss-h">
      <h2 id="loss-h">Where we lost ground</h2>
      <p className="muted small section-sub">Sustained organic drops (a real change point, not day-to-day noise), biggest search impact first.</p>
      {losses.length === 0 ? (
        <p className="empty">
          <span aria-hidden="true">✓ </span>No sustained losses.
        </p>
      ) : (
        <div className="table-scroll">
          <table className="data losses">
            <thead>
              <tr>
                <th scope="col">Keyword · city</th>
                <th scope="col">Organic share</th>
                <th scope="col" className="num">Change</th>
                <th scope="col">Since</th>
                <th scope="col" className="num">Searches/mo at stake</th>
                <th scope="col">Likely causes</th>
                <th scope="col"><span className="sr-only">Details</span></th>
              </tr>
            </thead>
            <tbody>
              {losses.map((l) => {
                const k = `${l.keyword}|${l.city}|${l.store_id ?? ""}`;
                const isOpen = !!open[k];
                const id = `loss-${k.replace(/[^a-z0-9]+/gi, "-")}`;
                return (
                  <Fragment key={k}>
                    <tr className={isOpen ? "open" : undefined}>
                      <td data-label="Keyword">
                        <strong>{l.keyword}</strong> <span className="muted">· {l.store_name ? `${l.store_name}, ` : ""}{l.city}</span>
                      </td>
                      <td data-label="Organic share">
                        <span className="from-to">
                          {fmtPct(l.baseline, "—")} <span aria-label="to">→</span> <strong>{fmtPct(l.now, "—")}</strong>
                        </span>
                        <ShiftBar from={l.baseline} to={l.now} />
                      </td>
                      <td data-label="Change" className={`num delta ${deltaClass(l.delta_pp)}`}>
                        <span aria-hidden="true">{arrow(l.delta_pp)} </span>
                        {fmtPp(l.delta_pp)}
                      </td>
                      <td data-label="Since">{fmtDay(l.since)}</td>
                      <td data-label="At stake" className="num">
                        {fmtCount(l.impact)}
                        <span className="muted small"> of {fmtCount(l.monthly_searches)}</span>
                      </td>
                      <td data-label="Causes">
                        <span className="chips">
                          {l.causes?.length ? l.causes.map((c, i) => <CauseChip key={i} c={c} />) : <span className="muted small">None found</span>}
                        </span>
                      </td>
                      <td className="act">
                        <button
                          type="button"
                          className="linkish"
                          aria-expanded={isOpen}
                          aria-controls={id}
                          onClick={() => setOpen((o) => ({ ...o, [k]: !o[k] }))}
                        >
                          {isOpen ? "Hide stores" : "By store"}
                        </button>
                      </td>
                    </tr>
                    {isOpen && (
                      <tr className="drill" id={id}>
                        <td colSpan={7}>
                          <Drill loss={l} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function Drill({ loss }: { loss: Loss }) {
  const stores = [...(loss.stores ?? [])].sort((a, b) => (a.delta_pp ?? 0) - (b.delta_pp ?? 0));
  return (
    <div className="drill-inner">
      {loss.causes?.length > 0 && (
        <ul className="cause-list">
          {loss.causes.map((c, i) => (
            <li key={i}>
              <CauseChip c={c} /> {fmtText(c.text)}
            </li>
          ))}
        </ul>
      )}
      {stores.length > 0 ? (
        <table className="data mini">
          <caption className="sr-only">
            {loss.keyword} in {loss.city} by store, before vs since {fmtDay(loss.since)}
          </caption>
          <thead>
            <tr>
              <th scope="col">Store</th>
              <th scope="col">Before → since {fmtDay(loss.since)}</th>
              <th scope="col" className="num">Change</th>
            </tr>
          </thead>
          <tbody>
            {stores.map((s) => (
              <tr key={s.store_id}>
                <td>
                  {s.store_name} <span className="muted small">{s.store_id}</span>
                </td>
                <td>
                  <span className="from-to">
                    {fmtPct(s.baseline, "Not measured")} → <strong>{fmtPct(s.now, "Not measured")}</strong>
                  </span>
                  <ShiftBar from={s.baseline} to={s.now} />
                </td>
                <td className={`num delta ${deltaClass(s.delta_pp)}`}>{fmtPp(s.delta_pp)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <p className="muted small">No store breakdown available.</p>
      )}
    </div>
  );
}

function StockAlerts({ alerts }: { alerts: StockAlert[] }) {
  return (
    <section className="card" aria-labelledby="stock-h">
      <h2 id="stock-h">Stock alerts</h2>
      <p className="muted small section-sub">Our SKUs out of stock for 3+ days at a store where they were normally in stock.</p>
      {alerts.length === 0 ? (
        <p className="empty">
          <span aria-hidden="true">✓ </span>Nothing out of stock that shouldn't be.
        </p>
      ) : (
        <div className="table-scroll">
          <table className="data">
            <thead>
              <tr>
                <th scope="col">SKU</th>
                <th scope="col">Store</th>
                <th scope="col">Out since</th>
                <th scope="col">Searches hit</th>
              </tr>
            </thead>
            <tbody>
              {alerts.map((a) => (
                <tr key={`${a.product_id}|${a.store_id}`}>
                  <td data-label="SKU">
                    {a.title} <span className="muted small">{a.product_id}</span>
                  </td>
                  <td data-label="Store">
                    {a.store_name} <span className="muted small">{a.city}</span>
                  </td>
                  <td data-label="Out since">
                    {fmtDay(a.oos_since)} <span className="muted small">({a.days_oos} day{a.days_oos === 1 ? "" : "s"}{isNum(a.prior_in_stock_rate) ? `; was in stock ${fmtPct(a.prior_in_stock_rate)} before` : ""})</span>
                  </td>
                  <td data-label="Searches hit">{a.keywords?.join(", ") || "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

function Competitors({ moves }: { moves: CompetitorMove[] }) {
  const sorted = [...moves].sort((a, b) => b.delta_pp - a.delta_pp);
  return (
    <section className="card" aria-labelledby="comp-h">
      <h2 id="comp-h">Competitor moves</h2>
      <p className="muted small section-sub">Brands that gained first-screen share in a sustained way.</p>
      {sorted.length === 0 ? (
        <p className="empty">No sustained competitor gains.</p>
      ) : (
        <div className="table-scroll">
          <table className="data">
            <thead>
              <tr>
                <th scope="col">Brand</th>
                <th scope="col">Where</th>
                <th scope="col">Share</th>
                <th scope="col">Since</th>
              </tr>
            </thead>
            <tbody>
              {sorted.map((m) => (
                <tr key={`${m.brand}|${m.keyword}|${m.city}|${m.metric}`}>
                  <td data-label="Brand">
                    <strong>{m.brand}</strong>
                  </td>
                  <td data-label="Where">
                    {m.keyword} <span className="muted">· {m.city}</span>
                  </td>
                  <td data-label="Share">
                    <span className={`tag tag-${m.metric === "sponsored" ? "paid" : "earned"}`}>{m.metric}</span>{" "}
                    <span className="from-to">
                      {fmtPct(m.baseline, "—")} → <strong>{fmtPct(m.now, "—")}</strong>
                    </span>
                  </td>
                  <td data-label="Since">{fmtDay(m.since)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

const CELL_LABELS: [string, string][] = [
  ["complete", "Fully measured"],
  ["first_screen_only", "First screen only"],
  ["empty", "Measured, no results"],
  ["unmeasured", "Not measured"],
  ["suspect", "Suspect (excluded)"],
];

function TrustPanel({ coverage }: { coverage?: Coverage }) {
  if (!coverage) return null;
  const cells = coverage.cells ?? {};
  return (
    <section className="card trust" id="trust" aria-labelledby="trust-h" tabIndex={-1}>
      <h2 id="trust-h">
        What we measured{" "}
        <span className={`badge ${coverage.trusted ? "ok" : "warn"}`}>
          <span aria-hidden="true">{coverage.trusted ? "✓" : "!"}</span> {coverage.trusted ? "Latest day checked" : "Latest day partial"}
        </span>
      </h2>
      <p>{fmtText(coverage.summary ?? "")}</p>
      <dl className="cells">
        {isNum(cells.expected) && (
          <div>
            <dt>Store × keyword × day cells</dt>
            <dd>
              {cells.expected.toLocaleString()}
              {isNum(cells.effective_expected) && cells.effective_expected !== cells.expected && (
                <span className="muted small"> ({cells.effective_expected.toLocaleString()} after removing duplicate stores)</span>
              )}
            </dd>
          </div>
        )}
        {CELL_LABELS.filter(([k]) => isNum(cells[k])).map(([k, label]) => (
          <div key={k} className={(k === "unmeasured" || k === "suspect") && cells[k] > 0 ? "warn" : undefined}>
            <dt>{label}</dt>
            <dd>{cells[k].toLocaleString()}</dd>
          </div>
        ))}
      </dl>
      {coverage.aliases?.length > 0 && (
        <>
          <h3>Duplicate stores</h3>
          <ul>
            {coverage.aliases.map((a) => (
              <li key={a.store_id}>
                <strong>
                  {a.store_id} duplicates {a.canonical_store_id}
                </strong>{" "}
                — counted once. <span className="muted small">{a.evidence}</span>
              </li>
            ))}
          </ul>
        </>
      )}
      {coverage.gaps?.length > 0 && (
        <>
          <h3>Gaps</h3>
          <ul>
            {coverage.gaps.map((g, i) => (
              <li key={i}>
                {g.day && <strong>{fmtDay(g.day)}: </strong>}
                {fmtText(g.text)}
                {g.store_ids?.length ? <span className="muted small"> Stores {g.store_ids.join(", ")}{isNum(g.keywords) ? `; ${g.keywords} keywords` : ""}.</span> : null}
              </li>
            ))}
          </ul>
        </>
      )}
      {coverage.notes?.length > 0 && (
        <>
          <h3>Notes</h3>
          <ul>
            {coverage.notes.map((n, i) => (
              <li key={i}>{fmtText(n)}</li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
