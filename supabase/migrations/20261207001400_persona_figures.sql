-- The persona figures name which row is live and which is the approved analysis (owner decision,
-- December 2026: once the nightly job writes its own figures, a persona page shows BOTH; the live
-- figure is the main number with its date, and one quiet line under it gives the approved figure
-- with its date).
--
-- Before this migration api.personas and api.persona_page returned `stats` = the persona's
-- newest app.persona_stat row by as_of, whoever wrote it. Once the nightly job runs, its row of
-- today is the newest and the approved analysis of the importer's as-of day can no longer be
-- reached; a reader could tell the two apart only by guessing from the free-form `source` key.
--
--   private.persona_figures(p_pid text) returns jsonb: the persona's figures, decided here so
--       both functions answer the same way. Which row is which:
--         live      a row the nightly job wrote (stats.source "nightly"; the job writes nothing
--                   else and never overwrites a row it did not write, see worker stats.py)
--         approved  any other row: the earlier analysis's importer (source "earlier_run"), whose
--                   leads, enrolled and provisional are the owner-approved figures
--       The newest row of each kind wins (as_of descending). Result:
--         null                                    no row at all
--         {kind: "approved", as_of, stats, approved: null}
--                                                 no live row yet: the approved row is the main
--                                                 figure, as before, and nothing is shown under it
--         {kind: "live", as_of, stats, approved: {as_of, stats} | null}
--                                                 the newest live row is the main figure; `approved`
--                                                 is the newest approved row (null on a database
--                                                 that never had the import)
--       `as_of` and `stats` keep their meaning (the main figure), so a reader that knows only
--       them still works. Not executable by public, anon, authenticated, service_role or
--       hub_worker; only api.personas and api.persona_page (security definer as hub_api) call it.
--
--   api.personas and api.persona_page: as in 20261203000700, with `stats` =
--       private.persona_figures(pid). Nothing else changes: same arguments, grants, rate limit,
--       scope counts and the rest of the result. Neither function carries a version field; the
--       new key `kind` is how a reader tells the new shape from the old one.

set role hub_api;

create function private.persona_figures(p_pid text)
returns jsonb
language sql
stable
set search_path = ''
as $$
  with live as (
    select ps.as_of, ps.stats
      from app.persona_stat ps
     where ps.pid = p_pid and ps.stats ->> 'source' = 'nightly'
     order by ps.as_of desc
     limit 1
  ),
  approved as (
    select ps.as_of, ps.stats
      from app.persona_stat ps
     where ps.pid = p_pid and ps.stats ->> 'source' is distinct from 'nightly'
     order by ps.as_of desc
     limit 1
  )
  select coalesce(
    (select jsonb_build_object(
              'kind', 'live', 'as_of', l.as_of, 'stats', l.stats,
              'approved', (select jsonb_build_object('as_of', a.as_of, 'stats', a.stats) from approved a))
       from live l),
    (select jsonb_build_object('kind', 'approved', 'as_of', a.as_of, 'stats', a.stats, 'approved', null)
       from approved a))
$$;

comment on function private.persona_figures(text) is
  'The persona''s figures: the newest live row (written by the nightly job, source "nightly") as the '
  'main figure with the newest approved row (any other writer: the earlier analysis''s importer) '
  'beside it, or the approved row alone while no live row exists. Returns null, {kind: "approved", '
  'as_of, stats, approved: null} or {kind: "live", as_of, stats, approved: {as_of, stats} | null}. '
  'Called by api.personas and api.persona_page only.';

revoke all on function private.persona_figures(text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- api.personas: as in 20261203000700, with `stats` = private.persona_figures(pid).
-- ---------------------------------------------------------------------------
create or replace function api.personas()
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v     private.access_ctx;
  v_out jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'persona');

  with sc as (
    select lp.persona_code, lp.persona_suggested
    from private.lead l
    join private.lead_persona lp on lp.lead_id = l.lead_id
    where private.in_scope(l, v)
  ),
  placed as (
    select sc.persona_code as code, count(*) as n from sc group by sc.persona_code
  ),
  provisional as (
    select sc.persona_suggested as code, count(*) as n
    from sc where sc.persona_code = 'PROV' and sc.persona_suggested is not null
    group by sc.persona_suggested
  )
  select jsonb_build_object(
    'today', private.today_ist(),
    'personas', coalesce((
      select jsonb_agg(jsonb_build_object(
               'pid', p.pid,
               'name', p.name,
               'one_liner', p.one_liner,
               'portrait', p.portrait,
               'tier', p.tier,
               -- 20261207001400: the live figures and the approved analysis, each named
               'stats', private.persona_figures(p.pid),
               'in_scope', jsonb_build_object(
                 'placed', coalesce((select pl.n from placed pl where pl.code = p.pid), 0),
                 'provisional', coalesce((select pv.n from provisional pv where pv.code = p.pid), 0)))
             order by p.pid)
      from app.persona p), '[]'::jsonb),
    'groups', (
      select jsonb_agg(jsonb_build_object(
               'code', g.code,
               'leads', coalesce((select pl.n from placed pl where pl.code = g.code), 0))
             order by g.ord)
      from (values ('PROV', 1), ('NCP', 2), ('LOG', 3), ('NMP', 4), ('INSUF', 5)) as g (code, ord)))
  into v_out;

  return v_out;
end
$$;

-- ---------------------------------------------------------------------------
-- api.persona_page: as in 20261203000700, with `stats` = private.persona_figures(pid).
-- ---------------------------------------------------------------------------
create or replace function api.persona_page(p_pid text)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v       private.access_ctx;
  v_p     app.persona%rowtype;
  v_as_of date;
  v_out   jsonb;
begin
  v := private.current_access();
  perform private.rate_check(v, 'persona');

  if p_pid is null or p_pid !~ '^P[0-9]{2}$' then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'pid';
  end if;
  select * into v_p from app.persona p where p.pid = p_pid;
  if not found then
    raise exception 'not_found' using errcode = 'P0002';
  end if;

  select max(a.as_of) into v_as_of from app.approach_stat a where a.pid = v_p.pid;

  with sc as (
    select lp.persona_code, lp.persona_suggested
    from private.lead l
    join private.lead_persona lp on lp.lead_id = l.lead_id
    where private.in_scope(l, v)
      and (lp.persona_code = v_p.pid or (lp.persona_code = 'PROV' and lp.persona_suggested = v_p.pid))
  ),
  snippets as (
    select sn.*
    from app.playbook_snippet sn
    where sn.active and sn.approved_at is not null and (sn.pid = v_p.pid or sn.pid is null)
    order by sn.trigger_kind, sn.trigger_code, sn.pid nulls last, sn.snippet_id
    limit 200
  )
  select jsonb_build_object(
    'persona', jsonb_build_object(
      'pid', v_p.pid,
      'name', v_p.name,
      'one_liner', v_p.one_liner,
      'portrait', v_p.portrait,
      'rule', v_p.rule,
      'discovery_questions', v_p.discovery_questions,
      'how_to_sell', v_p.how_to_sell,
      'confirm_by_asking', v_p.confirm_by_asking,
      'mix_up_with', v_p.mix_up_with,
      'mix_up_with_name', (select m.name from app.persona m where m.pid = v_p.mix_up_with),
      'mix_up_note', v_p.mix_up_note,
      'tier', v_p.tier),
    -- 20261207001400: the live figures and the approved analysis, each named
    'stats', private.persona_figures(v_p.pid),
    'approaches_as_of', v_as_of,
    'approaches', coalesce((
      select jsonb_agg(jsonb_build_object(
               'objection_theme', a.objection_theme,
               'approach_code', a.approach_code,
               'leads', a.leads,
               'enrolled', a.enrolled,
               'rate', a.rate,
               'rate_low', a.rate_low,
               'rate_high', a.rate_high,
               'gate_passed', a.gate_passed,
               'examples', coalesce((
                 select jsonb_agg(jsonb_build_object(
                          'objection_theme', x.objection_theme,
                          'approach_code', x.approach_code,
                          'advisor_reply_summary', x.advisor_reply_summary,
                          'advisor_turn', x.advisor_turn,
                          'outcome', x.outcome)
                        order by e.n)
                 from unnest(a.example_exchange_ids[1:3]) with ordinality as e (id, n)
                 join private.objection_exchange x on x.exchange_id = e.id
                 join private.lead l on l.lead_id = x.lead_id
                 where l.removed_at is null
                   and not exists (select 1 from private.erasure_suppression es where es.lead_id = x.lead_id)),
                 '[]'::jsonb))
             order by a.objection_theme, a.gate_passed desc, a.rate desc nulls last, a.approach_code)
      from (
        select ast.* from app.approach_stat ast
        where ast.pid = v_p.pid and ast.as_of = v_as_of
        order by ast.objection_theme, ast.approach_code
        limit 300
      ) as a), '[]'::jsonb),
    'snippets', coalesce((
      select jsonb_agg(jsonb_build_object(
               'snippet_id', sn.snippet_id,
               'pid', sn.pid,
               'trigger_kind', sn.trigger_kind,
               'trigger_code', sn.trigger_code,
               'text', sn.text,
               'fact_ids', to_jsonb(sn.fact_ids),
               'evidence_n', sn.evidence_n,
               'evidence_enrolled', sn.evidence_enrolled,
               'version', sn.version,
               'approved_at', sn.approved_at)
             order by sn.trigger_kind, sn.trigger_code, sn.pid nulls last, sn.snippet_id)
      from snippets sn), '[]'::jsonb),
    'facts', coalesce((
      select jsonb_agg(jsonb_build_object(
               'fact_id', f.fact_id, 'topic', f.topic, 'text', f.text, 'value', f.value, 'version', f.version)
             order by f.topic, f.fact_id)
      from app.program_fact f
      where f.approved_at is not null and f.valid_from <= now() and (f.valid_to is null or f.valid_to > now())
        and f.fact_id in (select unnest(sn.fact_ids) from snippets sn)), '[]'::jsonb),
    'in_scope', jsonb_build_object(
      'placed', (select count(*) from sc where sc.persona_code = v_p.pid),
      'provisional', (select count(*) from sc where sc.persona_code = 'PROV')))
  into v_out;

  return v_out;
end
$$;

reset role;
