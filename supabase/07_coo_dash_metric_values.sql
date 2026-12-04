-- 07_coo_dash_metric_values.sql
-- Applied 2026-12-04 as Supabase migration coo_save_metric_values (project bpm-etl).
-- Kept as a record of exactly what ran; safe to re-run (create or replace / revoke / grant /
-- comment).
--
-- coo_dash's side is supabase_writer.save_metrics(), called by Runner.py ("live") and
-- weekly_runner.py ("weekly") before the Airtable write. It sends only the metrics coo_dash
-- alone can see:
--   live    inboxes_over_50, brm_utilization_pct          one row per ET day, newest run wins
--   weekly  brm_utilization_pct, repeat_offenders, sla_pct one row per week, keyed by its Monday
-- Supabase computes everything else (coo.v_dash_live, coo.save_weekly, coo.save_monthly; see 06).
-- Tested 2026-12-04 in a rolled-back transaction: a second same-day live value replaced the
-- first, coo.v_dash_live showed both live metrics graded with coo.metric_settings, and the
-- weekly rows showed in coo.v_dash_history.

-- coo_dash saves the COO metrics only it can see (Missive inbox counts and SLA, the Rippling
-- hours email behind BRM utilization, repeat offenders) into coo.metric_values. Called through
-- the REST API with the service key, like public.coo_brm_estimated_hours; everything else on the
-- COO Dash / Maintenance KPIs pages is computed in Supabase itself.
create or replace function public.coo_save_metric_values(p_rows jsonb)
returns integer
language plpgsql security definer
set search_path = ''
as $$
declare
  n integer;
begin
  insert into coo.metric_values as t (key, cadence, period_start, period_end, value, secondary_value,
                                      value_text, detail, target, status, source, recorded_at)
  select x.key, x.cadence, x.period_start, coalesce(x.period_end, x.period_start), x.value, x.secondary_value,
         x.value_text, x.detail, x.target, x.status, coalesce(x.source, 'coo_dash'), now()
  from jsonb_to_recordset(coalesce(p_rows, '[]'::jsonb)) as x(
         key text, cadence text, period_start date, period_end date, value numeric, secondary_value numeric,
         value_text text, detail text, target numeric, status text, source text)
  where x.key is not null and x.period_start is not null
  on conflict (key, cadence, period_start) do update
    set period_end = excluded.period_end, value = excluded.value, secondary_value = excluded.secondary_value,
        value_text = excluded.value_text, detail = excluded.detail, target = excluded.target,
        status = excluded.status, source = excluded.source, recorded_at = now();
  get diagnostics n = row_count;
  return n;
end
$$;

revoke all on function public.coo_save_metric_values(jsonb) from public, anon, authenticated;
grant execute on function public.coo_save_metric_values(jsonb) to service_role;
comment on function public.coo_save_metric_values(jsonb) is
  'For coo_dash (service role only): upserts rows {key, cadence, period_start, period_end, value, secondary_value, value_text, detail, target, status, source} into coo.metric_values on (key, cadence, period_start). Live rows use the ET day as period_start (a later run the same day overwrites), weekly rows the week''s Monday. Returns the number of rows saved.';
