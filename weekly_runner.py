#!/usr/bin/env python3
"""
weekly_runner.py — Weekly metrics
===================================
Runs every Sunday night AFTER rippling_sync.py has written worked hours
to the Scorecard. Writes to COO Weekly Metrics (time-series, one row per metric per week).
The Missive, Rippling and repeat-offender numbers also go to Supabase coo.metric_values.

Cron (Sunday 9pm, after rippling_sync at 8pm):
    0 21 * * 0 flock -n /tmp/coo_weekly.lock python /root/coo_dash/weekly_runner.py >> /var/log/coo_weekly.log 2>&1
"""

import os
import sys
import traceback
from datetime import datetime, timezone

from dotenv import load_dotenv
load_dotenv(override=True)

# Error emails to bpm-dos@ + dead man's switch heartbeat. Started before the
# other imports so even an import error is reported. See alerts.py.
import alerts
monitor = alerts.start(
    "COO Dash weekly metrics",
    heartbeat_env="COO_WEEKLY_HEARTBEAT_URL",
    state_dir=os.path.dirname(os.path.abspath(__file__)),
    runbook=(
        "Logs:  ssh root@104.131.181.174  then  tail -n 300 /var/log/coo_weekly.log\n"
        "Code:  BPM-DOS/coo_dash (/root/coo_dash on the VM) - weekly_runner.py runs collectors/weekly.py, touchpoint.py\n"
        "Alerting setup: see the docstring at the top of alerts.py"
    ),
)

from airtable_writer import WeeklyWriter
from collectors import weekly, touchpoint
import supabase_writer

AIRTABLE_API_KEY = os.environ.get("AIRTABLE_API_KEY")
if not AIRTABLE_API_KEY:
    raise RuntimeError("Missing AIRTABLE_API_KEY")


def run_collector(name, fn, *args):
    try:
        results = fn(*args)
        print(f"  [{name}] {len(results)} snapshot(s)")
        return results
    except Exception as exc:
        print(f"  [{name}] ERROR: {exc}")
        traceback.print_exc()
        alerts.error(name, "collector failed - its metrics were not updated this run", exc=exc)
        return []


def main():
    start = datetime.now(timezone.utc)
    print(f"\n{'='*50}")
    print(f"COO Weekly ETL — {start.isoformat()}")
    print(f"{'='*50}")

    snapshots  = run_collector("weekly",     weekly.collect,              AIRTABLE_API_KEY)
    snapshots += run_collector("touchpoint", touchpoint.collect_weekly,   AIRTABLE_API_KEY)

    if snapshots:
        # Supabase first: it never raises, so an Airtable failure can't stop it.
        supabase_writer.save_metrics(snapshots, "weekly")
        writer = WeeklyWriter(api_key=AIRTABLE_API_KEY)
        result = writer.upsert(snapshots)
        print(f"  Upserted: {result['upserted']} ({result['created']} created, {result['updated']} updated)")

    elapsed = (datetime.now(timezone.utc) - start).total_seconds()
    print(f"Done in {elapsed:.1f}s")
    return monitor.finish()


if __name__ == "__main__":
    sys.exit(main())
