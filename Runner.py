#!/usr/bin/env python3
"""
Runner.py — Live metrics
========================
Runs every 30 minutes via cron. Overwrites live metric rows in COO Live Metrics.
The Missive and Rippling numbers also go to Supabase coo.metric_values.

Cron:
    */30 * * * * flock -n /tmp/coo_live.lock python /root/coo_dash/Runner.py >> /var/log/coo_live.log 2>&1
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
    "COO Dash live metrics",
    heartbeat_env="COO_LIVE_HEARTBEAT_URL",
    state_dir=os.path.dirname(os.path.abspath(__file__)),
    runbook=(
        "Logs:  ssh root@104.131.181.174  then  tail -n 300 /var/log/coo_live.log\n"
        "Code:  BPM-DOS/coo_dash (/root/coo_dash on the VM) - Runner.py runs collectors/live.py, touchpoint.py, utilization.py\n"
        "Alerting setup: see the docstring at the top of alerts.py"
    ),
)

from airtable_writer import LiveWriter
from collectors import live, touchpoint, utilization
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
    print(f"COO Live ETL — {start.isoformat()}")
    print(f"{'='*50}")

    snapshots  = run_collector("live",        live.collect,             AIRTABLE_API_KEY)
    snapshots += run_collector("touchpoint", touchpoint.collect_live,  AIRTABLE_API_KEY)
    snapshots += run_collector("utilization", utilization.collect,     AIRTABLE_API_KEY)

    if snapshots:
        # Supabase first: it never raises, so an Airtable failure can't stop it.
        supabase_writer.save_metrics(snapshots, "live")
        writer = LiveWriter(api_key=AIRTABLE_API_KEY)
        result = writer.upsert(snapshots)
        print(f"  Upserted: {result['upserted']} ({result['created']} created, {result['updated']} updated)")

    elapsed = (datetime.now(timezone.utc) - start).total_seconds()
    print(f"Done in {elapsed:.1f}s")
    return monitor.finish()


if __name__ == "__main__":
    sys.exit(main())
