-- 02_melds_monthly.sql
-- Applied 2026-12-04 as one Supabase migration (project bpm-etl): coo_melds_and_monthly_metrics.
-- Kept as a record of exactly what ran; safe to re-run (create table if not exists /
-- insert ... on conflict do nothing / create or replace / revoke / grant).
--
-- Second step of moving the COO Dash and Maintenance KPIs to Supabase. The Melds metrics
-- (wo_not_triaged_24h, stalled_wo_72h, capex_0_30d / capex_30_45d / capex_45d_plus,
-- time_to_triage_hours, wo_assigned_pct) join coo.v_live, and owner_churn / uum_growth move to
-- coo.monthly_metrics(date). coo_dash reads them through public.coo_live_metrics() and
-- public.coo_monthly_metrics(date) (service role only), so the only Appfolio Database table it
-- still reads is Work Logs. CapEx age groups are now 0-42 / 42-56 / 56+ days since assignment
-- (Joe, Dec 4); the keys keep their old names because the dashboard uses them. The owner churn
-- baseline and target moved from coo_dash .env to coo.settings.
-- Checked on Dec 4 against the COO Live / Monthly tables: not triaged 13 = 13; stalled 48 vs 49
-- (the two were read a few minutes apart); CapEx equal on the old 30/45 groups, now 9 / 0 / 8 on
-- 42/56; owner_churn 31 lost YTD (7.95% of 390) and uum_growth +5 (890 active) equal.
-- wo_assigned_pct is 44.86% of 1090 melds here vs 1021 in Airtable, where 70 cancelled melds
-- still carry a stale ProjectID. time_to_triage_hours returns no row while no recent meld has a
-- TENANT / RESIDENT / blank origin (they are MANAGEMENT, MAX_DIGITAL, PUBLIC_API, RECURRING).
-- Depends on ETL tables public.melds, meld_estimates, owners, units, properties, and on the
-- objects from 01_dec5_metrics.sql (coo.biz_start, coo.detail_list) and Atlas work.tasks,
-- work.due_bucket(), work.touchpoint_tracker_live, people.staff (read only).

-- ---- Migration coo_melds_and_monthly_metrics --------------------------------------------

-- COO metrics in Supabase, part 2: the Melds-based live metrics and the two monthly
-- metrics, so coo_dash stops reading the Appfolio Database base (retires Jan 1) except
-- Work Logs. Same rules as coo_dash live.py _maintenance, utilization.py _wo_assigned and
-- monthly.py, with Joe's CapEx age groups of 0-42 / 42-56 / 56+ days (Dec 4). The metric
-- keys stay capex_0_30d / capex_30_45d / capex_45d_plus because the dashboard uses them.

-- Settings the metrics need (was coo_dash .env).
create table if not exists coo.settings (
  key         text primary key,
  value       text not null,
  note        text,
  updated_at  timestamptz not null default now()
);
comment on table coo.settings is 'Settings for the coo metrics (owner: Joe).';
alter table coo.settings enable row level security;
insert into coo.settings (key, value, note) values
  ('owner_count_jan1_2026', '390', 'Owner churn baseline for 2026 (was OWNER_COUNT_JAN1 in coo_dash .env). Add owner_count_jan1_<year> each January; without it the baseline is active + churned.'),
  ('owner_churn_target_pct', '6', 'Owner churn target, % of the year-start baseline.')
on conflict (key) do nothing;

create or replace view coo.v_live as
with clock as (
  select now() as ts, (now() at time zone 'America/New_York')::date as today
),
past_due as (
  -- live.py _execution: Ops Hub Task Due = Past Due, not Complete / N/A / Project Cancelled
  select count(*)::numeric as n
  from work.tasks t
  where work.due_bucket(t.status, t.waiting_on, t.target_date) = 'Past Due'
    and coalesce(t.status, '') not in ('Complete', 'N/A', 'Project Cancelled')
),
tp as (
  -- touchpoint.py: the first category decides (Airtable returned Category as a list)
  select x.id, x.summary, x.incident_date, x.severity, x.involved_parties,
         coalesce(x.response_types, '{}'::text[]) as response_types,
         coalesce(cardinality(x.assigned_reviewer_ids), 0) > 0 as has_reviewer,
         coalesce(x.last_activity_at, x.status_changed_at) as last_touch,
         lower(replace(coalesce(x.categories[1], ''), ' ', '_')) as cat1,
         x.status in ('New', 'Under Review', 'In Progress') as is_open,
         (select string_agg(s.staff_member, ', ' order by s.staff_member)
            from people.staff s where s.id = any(x.involved_staff_ids)) as staff_names
  from work.touchpoint_tracker_live x
),
errors as (
  select tp.*, tp.incident_date in (c.today, c.today - 1) as is_new,
         coalesce(tp.summary, tp.id) || coalesce(' — ' || tp.staff_names, '') as label
  from tp, clock c
  where tp.is_open and tp.cat1 in ('staff_error', 'vendor_error')
),
esc as (
  select tp.*, tp.incident_date in (c.today, c.today - 1) as is_new,
         not tp.has_reviewer as no_reviewer,
         coalesce(tp.has_reviewer and coo.biz_start(tp.last_touch) < c.ts - interval '48 hours', false) as is_stale,
         coalesce(tp.summary, tp.id) || coalesce(' — ' || nullif(btrim(tp.involved_parties), ''), '') as label
  from tp, clock c
  where tp.is_open
    and ((tp.cat1 in ('owner_concern', 'resident_concern') and tp.severity in ('High', 'Medium'))
         or 'Escalation' = any(tp.response_types))
),
rep as (
  -- error categories with 2+ incidents in the last 7 days (any status)
  select tp.cat1, count(*) as n
  from tp, clock c
  where tp.cat1 in ('staff_error', 'vendor_error') and tp.incident_date >= c.today - 7
  group by tp.cat1
  having count(*) >= 2
),
est as (
  -- melds with an estimate in progress are legitimately untriaged
  select e.meld_external_id,
         bool_or(upper(coalesce(e.estimate_status, '')) in
           ('ESTIMATE_PENDING_ACCEPTANCE', 'ESTIMATE_PENDING_APPROVAL', 'ESTIMATE_IN_PROGRESS', 'ESTIMATE_SUBMITTED')) as pending
  from public.meld_estimates e
  group by e.meld_external_id
),
melds as (
  -- live.py _maintenance: active melds (PropertyMeld via the ETL)
  select m.external_id, m.created_at, m.assigned_at, m.updated_at, m.last_activity_at,
         upper(coalesce(m.status, '')) as st,
         upper(coalesce(m.origin, '')) as origin,
         nullif(m.project_id, '') is not null as has_project,
         (nullif(m.project_id, '') is not null
          or upper(coalesce(m.brief_description, '')) like '%MICR%'
          or upper(coalesce(m.brief_description, '')) like '%MOCR%') as is_turn,
         exists (select 1 from unnest(coalesce(m.tags, '{}'::text[])) t where lower(btrim(t)) = 'capex') as is_capex,
         coalesce(est.pending, false) as est_pending,
         case when nullif(m.reference_id, '') is not null and nullif(m.brief_description, '') is not null
                then m.reference_id || ' — ' || m.brief_description
              else coalesce(nullif(m.reference_id, ''), nullif(m.brief_description, ''), m.external_id) end
         || coalesce(' [' || nullif(btrim(concat_ws(' ', btrim(m.coordinator_first_name), btrim(m.coordinator_last_name))), '') || ']', '') as label
  from public.melds m
  left join est on est.meld_external_id = m.external_id
  where m.is_active
),
open_melds as (
  select om.*,
         om.st = 'PENDING_ASSIGNMENT' and om.created_at is not null and not om.est_pending
           and coo.biz_start(om.created_at) < c.ts - interval '24 hours' as not_triaged,
         not om.is_turn and not om.is_capex and om.assigned_at < c.ts - interval '72 hours'
           and coo.biz_start(coalesce(om.last_activity_at, om.updated_at, om.assigned_at)) < c.ts - interval '72 hours' as stalled,
         case when om.is_capex and om.assigned_at is not null then
           case when om.assigned_at >= c.ts - interval '42 days' then 1
                when om.assigned_at >= c.ts - interval '56 days' then 2
                else 3 end end as capex_age,
         case when om.origin in ('TENANT', 'RESIDENT', '') and om.created_at >= c.ts - interval '30 days'
                   and om.assigned_at is not null
              then extract(epoch from (om.assigned_at - coo.biz_start(om.created_at))) / 3600 end as triage_hours
  from melds om, clock c
  where om.st not in ('COMPLETED', 'MANAGER_CANCELED', 'TENANT_CANCELED', 'CANCELLED', 'CANCELED')
),
triage as (
  select round(avg(o.triage_hours)::numeric, 2) as avg_h, count(*) as n
  from open_melds o
  where o.triage_hours >= 0 and o.triage_hours < 720
),
assigned as (
  -- utilization.py / weekly.py _wo_assigned: active melds without a project
  select count(*) as total, count(*) filter (where m.assigned_at is not null) as assigned
  from melds m
  where not m.has_project
)
select 'past_due_tasks'::text as key,
       p.n as value, null::numeric as secondary_value, null::text as value_text, null::text as detail,
       case when p.n >= 15 then 'Critical' when p.n >= 5 then 'Warning' else 'OK' end as status
from past_due p
union all
select 'errors_yesterday',
       (count(*) filter (where e.is_new))::numeric, count(*)::numeric,
       case when count(*) filter (where e.is_new) > 0
              then (count(*) filter (where e.is_new))::text || ' new yesterday (' || count(*)::text || ' open total)'
            when count(*) > 0 then count(*)::text || ' open total' end,
       coo.detail_list(array_agg(e.label order by e.incident_date desc nulls last, e.id)),
       case when count(*) filter (where e.is_new) > 0 then 'Critical' when count(*) > 0 then 'Warning' else 'OK' end
from errors e
union all
select 'new_escalations_today',
       (count(*) filter (where s.is_new))::numeric, null, null,
       coo.detail_list(array_agg(s.label order by s.incident_date desc nulls last, s.id) filter (where s.is_new)),
       case when count(*) filter (where s.is_new) > 0 then 'Critical' else 'OK' end
from esc s
union all
select 'escalations_untouched_48h',
       (count(*) filter (where s.no_reviewer or s.is_stale))::numeric,
       (count(*) filter (where s.no_reviewer))::numeric, null,
       coo.detail_list(array_agg(s.label order by s.no_reviewer, s.incident_date desc nulls last, s.id) filter (where s.no_reviewer or s.is_stale)),
       case when count(*) filter (where s.no_reviewer or s.is_stale) >= 3 then 'Critical'
            when count(*) filter (where s.no_reviewer or s.is_stale) >= 1 then 'Warning' else 'OK' end
from esc s
union all
select 'repeat_errors',
       count(*)::numeric, null, null,
       coo.detail_list(array_agg(r.cat1 || ': ' || r.n::text || ' in last 7d' order by r.cat1)),
       case when count(*) >= 2 then 'Critical' when count(*) >= 1 then 'Warning' else 'OK' end
from rep r
union all
select 'wo_not_triaged_24h',
       (count(*) filter (where o.not_triaged))::numeric, null, null,
       coo.detail_list(array_agg(o.label order by o.created_at, o.external_id) filter (where o.not_triaged), 50),
       case when count(*) filter (where o.not_triaged) >= 7 then 'Critical'
            when count(*) filter (where o.not_triaged) >= 3 then 'Warning' else 'OK' end
from open_melds o
union all
select 'stalled_wo_72h',
       (count(*) filter (where o.stalled))::numeric, null, null,
       coo.detail_list(array_agg(o.label order by o.assigned_at, o.external_id) filter (where o.stalled), 50),
       case when count(*) filter (where o.stalled) >= 15 then 'Critical'
            when count(*) filter (where o.stalled) >= 5 then 'Warning' else 'OK' end
from open_melds o
union all
select 'capex_0_30d',
       (count(*) filter (where o.capex_age = 1))::numeric, null, null,
       coo.detail_list(array_agg(o.label order by o.assigned_at, o.external_id) filter (where o.capex_age = 1), 50),
       'OK'
from open_melds o
union all
select 'capex_30_45d',
       (count(*) filter (where o.capex_age = 2))::numeric, null, null,
       coo.detail_list(array_agg(o.label order by o.assigned_at, o.external_id) filter (where o.capex_age = 2), 50),
       case when count(*) filter (where o.capex_age = 2) >= 5 then 'Critical'
            when count(*) filter (where o.capex_age = 2) >= 1 then 'Warning' else 'OK' end
from open_melds o
union all
select 'capex_45d_plus',
       (count(*) filter (where o.capex_age = 3))::numeric, null, null,
       coo.detail_list(array_agg(o.label order by o.assigned_at, o.external_id) filter (where o.capex_age = 3), 50),
       case when count(*) filter (where o.capex_age = 3) >= 3 then 'Critical'
            when count(*) filter (where o.capex_age = 3) >= 1 then 'Warning' else 'OK' end
from open_melds o
union all
-- no row when nothing qualifies, like live.py
select 'time_to_triage_hours', t.avg_h, t.n::numeric, null, null,
       case when t.avg_h >= 45 then 'Critical' when t.avg_h >= 30 then 'Warning' else 'OK' end
from triage t
where t.n > 0
union all
select 'wo_assigned_pct',
       round(100.0 * a.assigned / a.total, 2), a.total::numeric, null, null,
       case when round(100.0 * a.assigned / a.total, 2) < 70 then 'Critical'
            when round(100.0 * a.assigned / a.total, 2) < 85 then 'Warning' else 'OK' end
from assigned a
where a.total > 0;

comment on view coo.v_live is
  'Live COO metrics computed in SQL. Atlas work.tasks: past_due_tasks. Atlas work.touchpoint_tracker_live: errors_yesterday, new_escalations_today, escalations_untouched_48h, repeat_errors. ETL public.melds and meld_estimates: wo_not_triaged_24h, stalled_wo_72h, capex_0_30d / capex_30_45d / capex_45d_plus (0-42 / 42-56 / 56+ days since assignment), time_to_triage_hours, wo_assigned_pct. Same rules as coo_dash live.py, touchpoint.py and utilization.py.';

-- Monthly metrics for the month starting p_month (a 1st), as of now (owner and unit
-- status are point-in-time, so a month is saved when it ends, like monthly.py).
create or replace function coo.monthly_metrics(p_month date)
returns table (key text, month_start date, value numeric, secondary_value numeric,
               value_text text, detail text, target numeric, status text)
language sql stable
set search_path = ''
as $$
  with yr as (select date_trunc('year', p_month)::date as y),
  own as (
    select count(*) filter (where not coalesce(o.is_active, false)
                              and o.inactive_at > (select y from yr)::timestamptz) as churned,
           count(*) filter (where o.is_active) as active
    from public.owners o
  ),
  base as (
    select coalesce((select s.value::numeric from coo.settings s
                      where s.key = 'owner_count_jan1_' || extract(year from p_month)::int::text),
                    (select active + churned from own)) as jan1,
           coalesce((select s.value::numeric from coo.settings s where s.key = 'owner_churn_target_pct'), 6) as target
  ),
  churn as (
    select own.churned, own.active, base.jan1, base.target,
           case when base.jan1 > 0 then round(own.churned * 100.0 / base.jan1, 2) else 0 end as pct,
           greatest(0, round(base.jan1 * base.target / 100) - own.churned) as allowable
    from own, base
  ),
  uum as (
    select count(*) as total,
           count(*) filter (where date_trunc('month', p.management_start_date) = p_month) as new_units
    from public.units u
    left join public.properties p on p.external_id = u.property_external_id
    where u.is_active
  )
  select 'owner_churn'::text, p_month, c.churned::numeric, c.pct,
         c.churned::text || ' lost YTD (' || c.pct::text || '% of ' || c.jan1::text || ')',
         'YTD churned: ' || c.churned::text || E'\nCurrent active: ' || c.active::text
           || E'\nYear-start baseline: ' || c.jan1::text
           || E'\nRemaining allowable at <' || c.target::text || '%: ' || c.allowable::text,
         c.target,
         case when c.pct >= c.target then 'Critical' when c.pct >= c.target * 0.75 then 'Warning' else 'OK' end
  from churn c
  union all
  select 'uum_growth', p_month, u.new_units::numeric, u.total::numeric,
         '+' || u.new_units::text || ' new this month (' || u.total::text || ' total active)',
         null, null,
         case when u.new_units > 0 then 'OK' else 'Warning' end
  from uum u
$$;

comment on function coo.monthly_metrics(date) is
  'owner_churn (YTD inactive owners vs the year-start baseline in coo.settings) and uum_growth (active units whose property came under management in the month), as of now for the month starting p_month. Same rules as coo_dash monthly.py. Sources: ETL public.owners, units, properties.';

create or replace function public.coo_monthly_metrics(p_month_start date)
returns table (key text, month_start date, value numeric, secondary_value numeric,
               value_text text, detail text, target numeric, status text)
language sql stable security definer
set search_path = ''
as $$ select * from coo.monthly_metrics(p_month_start) $$;

revoke all on function public.coo_monthly_metrics(date) from public, anon, authenticated;
grant execute on function public.coo_monthly_metrics(date) to service_role;
comment on function public.coo_monthly_metrics(date) is
  'For coo_dash (service role only): owner_churn and uum_growth for the month starting p_month_start.';

-- ---- One-time data fix, not a migration (run 2026-12-04 with execute_sql) ---------------
-- public.melds.last_activity_at / last_activity_type were copied from Airtable Melds (Spine)
-- for 359 melds. The ETL's meld chat activity step wrote LastActivityAt / LastActivityType to
-- Airtable only, so stalled_wo_72h counted melds with recent chat as stalled (68 vs 49).
-- The ETL Runner.py now also writes them to Supabase (dual_write "melds"), so it should not recur.
