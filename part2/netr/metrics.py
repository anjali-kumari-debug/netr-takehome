"""Metrics (CONTRACT §3–4). STUB: owned by agent B. Signatures are frozen."""
from __future__ import annotations


def latest_day(conn): raise NotImplementedError
def share(conn, metric, brand=None, day_from=None, day_to=None, keyword=None, city=None, store_id=None): raise NotImplementedError
def daily_series(conn, metric, brand=None, keyword=None, city=None, store_id=None): raise NotImplementedError
def trend(conn, metric, brand=None, keyword=None, city=None, store_id=None): raise NotImplementedError
def change_point(series, threshold=0.10, min_before=3, min_after=3): raise NotImplementedError
def competitor_shifts(conn, city=None): raise NotImplementedError
def stock_status(conn, brand=None, store_id=None, day=None): raise NotImplementedError
def stock_alerts(conn, brand=None): raise NotImplementedError
def losses(conn, brand=None, city=None): raise NotImplementedError
def headline(conn, brand=None, city=None): raise NotImplementedError
def brief(conn, brand=None, city=None): raise NotImplementedError
