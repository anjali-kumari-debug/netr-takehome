"""HTTP API for the Peakfuel morning brief (CONTRACT §5).

Run:  NETR_DB=data/netr.db uvicorn netr.api:app --port 8000

Design
- One read-only sqlite connection per request (the crawler/checks are the only writer).
- Metrics are called through their modules (`metrics.brief`, not `from ... import brief`) so the
  real implementations and test monkeypatches are both picked up.
- `/api/brief` is cached in memory per (db mtime, wal mtime, city): a re-crawl/re-check invalidates it.
- `NETR_DEMO_BRIEF=<json>` serves a static brief (and its `coverage`) for UI work without metrics.
- Errors are JSON: 503 when the data layer is not ready (DB missing, metrics not implemented).
- `web/dist` (override with `NETR_WEB_DIST`) is served at `/` when it exists; mounted last so it
  never shadows `/api/*`.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from netr import checks, metrics
from netr.db import connect

log = logging.getLogger("netr.api")

PART2 = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PART2 / "data" / "netr.db"
DEFAULT_DIST = PART2 / "web" / "dist"
METRICS = ("organic", "sponsored")


class DataNotReady(Exception):
    """Raised when the data layer cannot answer yet; rendered as HTTP 503."""


class Turn(BaseModel):
    role: str
    content: str


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    history: list[Turn] = Field(default_factory=list)


def _error(status: int, message: str, code: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code, "detail": message})


def create_app(db_path: str | None = None, demo_brief: str | None = None,
               web_dist: str | None = None) -> FastAPI:
    db_path = str(db_path or os.environ.get("NETR_DB") or DEFAULT_DB_PATH)
    demo_path = demo_brief if demo_brief is not None else os.environ.get("NETR_DEMO_BRIEF") or None
    dist = Path(web_dist or os.environ.get("NETR_WEB_DIST") or DEFAULT_DIST)

    demo: dict | None = None
    if demo_path:
        demo = json.loads(Path(demo_path).read_text())

    app = FastAPI(title="Netr shelf brief", version="0.1.0")
    app.state.db_path = db_path
    app.state.demo = demo
    cache: dict[tuple, dict] = {}
    cache_lock = threading.Lock()

    # ---------- helpers ----------
    def db_stamp() -> tuple:
        def mt(p: str) -> float | None:
            try:
                return os.stat(p).st_mtime_ns
            except FileNotFoundError:
                return None
        return (mt(db_path), mt(db_path + "-wal"))

    def with_conn(fn: Callable[[sqlite3.Connection], Any]) -> Any:
        if not Path(db_path).exists():
            raise DataNotReady(f"Database not found at {db_path}. Run the crawler and checks first, "
                               "or set NETR_DB / NETR_DEMO_BRIEF.")
        try:
            conn = connect(db_path, readonly=True)
        except sqlite3.Error as e:
            raise DataNotReady(f"Cannot open database {db_path}: {e}") from e
        try:
            return fn(conn)
        except NotImplementedError as e:
            raise DataNotReady("Metrics are not implemented yet (netr.metrics / netr.checks). "
                               "Set NETR_DEMO_BRIEF to serve a sample brief.") from e
        except sqlite3.OperationalError as e:
            # e.g. checks have not run yet so cell_status is empty/missing
            raise DataNotReady(f"Database is not ready: {e}. Run `python -m netr.checks`.") from e
        finally:
            conn.close()

    @app.exception_handler(DataNotReady)
    async def _not_ready(_req, exc: DataNotReady):
        return _error(503, str(exc), "data_not_ready")

    # ---------- routes ----------
    @app.get("/api/health")
    def health():
        return {"ok": True, "db": db_path, "db_exists": Path(db_path).exists(),
                "demo": bool(demo), "web": (dist / "index.html").exists()}

    @app.get("/api/brief")
    def get_brief(city: str | None = Query(default=None)):
        city = city or None
        if demo is not None:
            # Demo mode: the static brief is all-cities; echo the requested city so the UI
            # filter round-trips, and flag `demo` so the page says the numbers are a sample.
            return {**demo, "city": city, "demo": True}
        key = (db_stamp(), city)
        with cache_lock:
            hit = cache.get(key)
        if hit is not None:
            return hit
        result = with_conn(lambda c: metrics.brief(c, city=city))
        with cache_lock:
            cache.clear() if len(cache) > 32 else None
            cache[key] = result
        return result

    @app.get("/api/coverage")
    def get_coverage():
        if demo is not None and "coverage" in demo:
            return demo["coverage"]
        return with_conn(checks.coverage_report)

    @app.get("/api/series")
    def get_series(metric: str = "organic", keyword: str | None = None, city: str | None = None,
                   store_id: str | None = None, brand: str | None = None):
        if metric not in METRICS:
            return _error(400, f"metric must be one of {', '.join(METRICS)}", "bad_metric")
        return with_conn(lambda c: metrics.daily_series(
            c, metric, brand=brand or None, keyword=keyword or None,
            city=city or None, store_id=store_id or None))

    @app.get("/api/serp")
    def get_serp(store_id: str, keyword: str, day: str):
        def q(conn: sqlite3.Connection):
            cell = conn.execute(
                "SELECT * FROM cell_status WHERE store_id=? AND keyword=? AND day=?",
                (store_id, keyword, day)).fetchone()
            rows = conn.execute(
                "SELECT position, page, product_id, title, brand, price, mrp, in_stock, sponsored "
                "FROM serp_rows WHERE store_id=? AND keyword=? AND day=? ORDER BY position",
                (store_id, keyword, day)).fetchall()
            return {"cell": dict(cell) if cell else None, "rows": [dict(r) for r in rows]}
        return with_conn(q)

    @app.post("/api/ask")
    def ask(req: AskRequest):
        out: dict[str, Any] = {
            "answer": "", "verified": False, "unverified_numbers": [],
            "latest_day": demo.get("latest_day") if demo else None,
            "tool_calls": [], "provider": os.environ.get("LLM_PROVIDER", "anthropic"),
            "model": os.environ.get("NETR_MODEL"), "error": None,
        }
        if out["latest_day"] is None:
            try:
                out["latest_day"] = with_conn(metrics.latest_day)
            except Exception:
                pass
        history = [t.model_dump() for t in req.history]
        try:
            from netr.ask.agent import answer  # lazy: built by another module, may be absent
        except Exception as e:  # ImportError, or the agent module failing at import
            out["error"] = f"ask agent unavailable: {e}"
            out["answer"] = ("The ask-box is not available on this server (the agent module could not be "
                             "loaded). The brief above is still current.")
            return out
        try:
            if not Path(db_path).exists():
                raise DataNotReady(f"Database not found at {db_path}.")
            conn = connect(db_path, readonly=True)
            try:
                result = answer(req.question, history, conn)
            finally:
                conn.close()
        except Exception as e:
            log.exception("ask failed")
            out["error"] = str(e) or e.__class__.__name__
            out["answer"] = ("I could not answer that right now. If no model is configured, set "
                             "ANTHROPIC_API_KEY (or LLM_PROVIDER=claude-cli) and restart the server.")
            return out
        if isinstance(result, dict):
            out.update({k: v for k, v in result.items() if v is not None or k == "error"})
        else:
            out["answer"] = str(result)
        return out

    # Static page last so it never shadows /api/*.
    if (dist / "index.html").exists():
        app.mount("/", StaticFiles(directory=str(dist), html=True), name="web")
    else:
        @app.get("/")
        def no_web():
            return _error(404, "web/dist not built. Run `npm run build` in part2/web.", "web_not_built")

    return app


app = create_app()
