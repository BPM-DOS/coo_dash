"""
collectors/monthly.py

Monthly metrics — written on the 1st of each month.
period_date = 1st of the prior calendar month (the month that just ended).

  - owner_churn  : YTD cumulative owners lost, as % of Jan 1 baseline. Target <6%.
  - uum_growth   : New units added in the prior month (ManagementStartDate in prior month),
                   with total active UUM as Secondary Value.

Both are computed in Supabase (coo.monthly_metrics over the ETL's public.owners,
units and properties); the churn baseline lives in coo.settings (owner_count_jan1_<year>).
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone


from airtable_writer import MetricSnapshot, _today
import alerts
import supabase_writer


AFP_BASE_ID     = os.environ.get("AFP_BASE_ID", "appg8MZ0eQP6CFyfZ")
CHURN_TARGET    = 6.0
OWNER_COUNT_JAN1 = int(os.environ.get("OWNER_COUNT_JAN1", "0"))


def collect(api_key: str) -> list[MetricSnapshot]:
    today = _today()
    # Prior calendar month: the month that just ended
    if today.month == 1:
        prior_month_start = today.replace(year=today.year - 1, month=12, day=1)
    else:
        prior_month_start = today.replace(month=today.month - 1, day=1)

    rows = supabase_writer.rpc("coo_monthly_metrics", {"p_month_start": prior_month_start.isoformat()},
                               label="monthly")
    if rows is None:
        return []
    out: list[MetricSnapshot] = []
    for r in rows:
        if r.get("key") not in ("owner_churn", "uum_growth"):
            continue
        out.append(MetricSnapshot(
            metric=r["key"],
            category="Monthly KPI",
            source="Supabase",
            value=float(r.get("value") or 0),
            secondary_value=None if r.get("secondary_value") is None else float(r["secondary_value"]),
            value_text=r.get("value_text"),
            target=None if r.get("target") is None else float(r["target"]),
            detail=r.get("detail"),
            status=r.get("status"),
            period_date=prior_month_start,
        ))
    if len(out) != 2:
        alerts.error("monthly", f"expected owner_churn and uum_growth, got {[s.metric for s in out]}")
    return out
