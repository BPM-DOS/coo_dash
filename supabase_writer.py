"""
supabase_writer.py

Small PostgREST client for coo_dash: writes rows to Supabase (the same project
the AppfolioDB_ETL writes to) and calls the public.coo_* functions that compute
metrics there; save_metrics() puts the metrics only coo_dash can see into
coo.metric_values for the COO Dash pages. Uses SUPABASE_URL and
SUPABASE_SERVICE_ROLE_KEY from .env - the same names the ETL uses.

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


# ---------------------------------------------------------------------------
# COO metrics only coo_dash can see -> coo.metric_values
# ---------------------------------------------------------------------------

# The COO Dash and Maintenance KPIs pages read Supabase (coo.v_dash_live and
# coo.v_dash_history). Supabase computes most of those metrics itself; these are
# the ones only coo_dash can see (Missive, the Rippling hours email behind BRM
# utilization, repeat offenders), so coo_dash saves them there too.
COO_DASH_ONLY = {
    "live":   {"inboxes_over_50", "brm_utilization_pct"},
    "weekly": {"brm_utilization_pct", "repeat_offenders", "sla_pct"},
}


def _metric_num(v):
    """Same rounding as the Airtable writer; whole numbers go as ints (1, not 1.0)."""
    if v is None:
        return None
    v = round(float(v), 2)
    return int(v) if v.is_integer() else v


def save_metrics(snapshots: list, cadence: str) -> int:
    """Save the coo_dash-only metrics among `snapshots` (MetricSnapshot objects) to
    coo.metric_values through public.coo_save_metric_values().

    cadence "live": one row per metric per ET day (a later run the same day
    overwrites it); "weekly": one row per metric per week, keyed by its Monday.
    Returns the number of rows saved; never raises (see rpc).
    """
    keep = COO_DASH_ONLY.get(cadence, set())
    rows = {}
    for s in snapshots:
        if s.metric not in keep:
            continue
        start = s.period_date
        rows[s.metric] = {
            "key": s.metric,
            "cadence": cadence,
            "period_start": start.isoformat(),
            "period_end": (s.period_end or start).isoformat(),
            "value": _metric_num(s.value),
            "secondary_value": _metric_num(s.secondary_value),
            "value_text": s.value_text,
            "detail": s.detail,
            "target": _metric_num(s.target),
            "status": s.status,
            "source": s.source,
        }
    if not rows:
        return 0
    label = f"supabase/metric_values/{cadence}"
    res = rpc("coo_save_metric_values", {"p_rows": list(rows.values())}, label=label)
    if res is None:
        return 0
    saved = res[0] if res and isinstance(res[0], int) else len(rows)
    print(f"  [{label}] {saved} row(s) saved -> coo.metric_values ({', '.join(rows)})")
    return saved
