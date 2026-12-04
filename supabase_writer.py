"""
supabase_writer.py

Small PostgREST client for coo_dash: writes rows to Supabase (the same project
the AppfolioDB_ETL writes to) and calls the public.coo_* functions that compute
metrics there. Uses SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY
from .env - the same names the ETL uses.

Every call is best-effort: a failure is printed and emailed through
alerts.error but never raised, so the Airtable writes keep working.
If the two env vars are missing the write is skipped with a log line.
"""

from __future__ import annotations

import os

import requests

import alerts

TIMEOUT = 30


def _config() -> tuple[str, str] | None:
    url = (os.environ.get("SUPABASE_URL") or "").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or ""
    if not url or not key:
        return None
    return url, key


def upsert(table: str, rows: list[dict], on_conflict: str, *,
           schema: str = "public", label: str | None = None) -> int:
    """Insert or update `rows` in schema.table, matching on `on_conflict`.

    Every row must carry the same keys. Returns the number of rows written
    (0 when skipped or failed).
    """
    if not rows:
        return 0
    name = label or f"supabase/{table}"
    cfg = _config()
    if cfg is None:
        print(f"  [{name}] SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set - skipped")
        return 0
    url, key = cfg
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Prefer": "resolution=merge-duplicates,return=minimal",
    }
    if schema != "public":
        headers["Content-Profile"] = schema
    try:
        resp = requests.post(
            f"{url}/rest/v1/{table}",
            params={"on_conflict": on_conflict},
            json=rows,
            headers=headers,
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
    except Exception as exc:
        body = getattr(getattr(exc, "response", None), "text", "") or ""
        print(f"  [{name}] write FAILED: {exc} {body[:300]}")
        alerts.error(name, f"Supabase write to {schema}.{table} failed", exc=exc, detail=body[:2000] or None)
        return 0
    print(f"  [{name}] {len(rows)} row(s) upserted -> {schema}.{table}")
    return len(rows)


def rpc(fn: str, params: dict | None = None, *, label: str | None = None) -> list | None:
    """Call the Supabase function public.<fn> and return its rows.

    Returns None when Supabase is not configured or the call fails (printed and
    emailed through alerts.error); never raises.
    """
    name = label or f"supabase/rpc/{fn}"
    cfg = _config()
    if cfg is None:
        print(f"  [{name}] SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set - skipped")
        return None
    url, key = cfg
    headers = {
        "apikey": key,
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
    }
    try:
        resp = requests.post(f"{url}/rest/v1/rpc/{fn}", json=params or {},
                             headers=headers, timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        body = getattr(getattr(exc, "response", None), "text", "") or ""
        print(f"  [{name}] call FAILED: {exc} {body[:300]}")
        alerts.error(name, f"Supabase function {fn} failed", exc=exc, detail=body[:2000] or None)
        return None
    if isinstance(data, list):
        return data
    return [] if data is None else [data]
