-- api.search_leads: the hits through indexes instead of one pass over every lead.
-- db/tests/test_search_speed.py calls the old and the new text side by side.
--
-- Before: the hits came from private.lead left-joined to private.lead_insight with
--   l.lead_id ilike '%q%' or (numnode(tsq) > 0 and lt.search_tsv @@ tsq)
-- An OR whose two sides read two different tables cannot use either table's index, so every
-- lead in scope was joined to its insight row and both conditions were tested row by row,
-- reading every stored tsvector on the way. For a caller who sees every lead that is slow on
-- large tables, and a search could reach the API role's statement timeout.
--
-- Now the hit query has two shapes, chosen by the caller's scope (the other one does not run:
-- its condition on the caller's role is a one-time filter in the plan):
--   * Wide scope (leadership and admin, the roles private.in_scope lets see every lead): two
--     branches, each through its own index, combined with union all:
--       1. lead ids: private.lead where lead_id ilike '%q%' (trigram index lead_lead_id_trgm_idx),
--          rank 0 when the id starts with q, else 1 (the same case expression as before);
--       2. text: private.lead_insight where search_tsv @@ tsq (GIN index
--          lead_insight_search_tsv_idx), joined to private.lead by primary key, rank 2, only for
--          leads whose id does not match.
--     A lead matched by both is in branch 1 only, so it keeps its better (lower) rank and appears
--     once. Each branch carries the whole lead row, so scope (private.in_scope on that row) needs
--     no second read of the lead table.
--   * Narrow scope (advisors and managers): the old one-pass shape, started from the caller's own
--     leads. The condition owner_person_id = me or manager_person_id = me repeats what in_scope
--     requires of these roles, so the leads can come from the owner and manager indexes
--     (lead_owner_bucket_idx, lead_manager_bucket_idx), and the id and text conditions are tested
--     on those leads only; in_scope stays as the final filter, so the rule is still in one place.
--     The insight row is left-joined as before, so the planner picks per scope size: a primary-key
--     probe per lead for a small scope, one hash join over the insight table for a large one (a
--     probe per lead was measured at about twice the old cost for a scope of 20,000 leads). The
--     id test comes first, so a lead that matches by id never needs its vector; a query without a
--     text part runs a second, id-only branch that does not read the insight table at all.
--     A broad word or a short id fragment then costs what the caller's own leads cost (about the
--     old cost for a scope that is most of the table, much less for a small one), instead of
--     finding every match in the whole table first.
-- Scope, the cursor condition, the order (match_rank, lead_id) and the limit of 51 then apply as
-- before.
--
-- One deliberate change (owner decision): a text query the GIN index cannot serve is not a
-- search. That is a query with no positive term (only exclusions: -word, -"a phrase", -a -b, --a)
-- and also an OR with an exclusion such as a or -b, which has a positive word but would match
-- every text without b (querytree(tsq) = 'T' in all these cases). For such a query the text part
-- does not run and only lead-id matches are returned, so a or -b does not find a. Before, such a
-- query returned every lead in scope whose text lacked the excluded word, and read every stored
-- tsvector to find them. A positive term with an exclusion (a -b) works as before. The snippet
-- is unchanged.
--
-- Why the results cannot change otherwise:
--   * the old row for a lead had rank 0 when lead_id ilike q% (which implies ilike %q%), else 1
--     when lead_id ilike %q%, else 2, and was kept only when lead_id ilike %q% or its insight row
--     matched the text; wide branch 1 gives 0 or 1 for exactly the leads whose id matches, branch
--     2 gives 2 for exactly the leads whose id does not match and whose insight row matches, so
--     the two never share a lead, every old hit is in one of them with its old rank, and nothing
--     else is; the narrow branches are the old condition with a condition in_scope implies
--     anyway (the id-only one is that condition when the text part does not run);
--   * lead_insight has one row per lead (primary key lead_id, a foreign key to private.lead), so
--     every shape gives at most one row per lead; an insight row always has its lead, so the
--     inner join of the wide text branch drops nothing the old query kept;
--   * scope reads the same lead row as before; the escaping of q, the tsquery, the snippet, the
--     cursor, the page of 50, the "more" flag and the access log are the same text as before;
--     match_rank stays numeric, so cursors and JSON are identical.
--
-- No table, index, grant or setting changes. Same arguments, result keys, checks, errors, rate
-- check, access log, owner hub_api, security definer and search_path ''. create or replace keeps
-- the function's grants.

set role hub_api;

-- ---------------------------------------------------------------------------
-- api.search_leads: lead id (partial) or words in the analysed quotes and summaries
-- ---------------------------------------------------------------------------
create or replace function api.search_leads(p_q text, p_cursor text default null)
returns jsonb
language plpgsql
volatile
security definer
set search_path = ''
as $$
declare
  v        private.access_ctx;
  v_q      text;
  v_esc    text;
  v_like   text;
  v_prefix text;
  v_tsq    tsquery;
  v_text   boolean;
  v_wide   boolean;
  v_cursor jsonb;
  v_ck     numeric;
  v_cid    text;
  v_rows   jsonb;
  v_count  integer;
  v_last   jsonb;
  v_more   boolean;
  v_next   text;
begin
  v := private.current_access();
  perform private.rate_check(v, 'search');

  v_q := btrim(p_q);
  if v_q is null or length(v_q) < 2 or length(v_q) > 100 then
    raise exception 'invalid_argument' using errcode = '22023', detail = 'q must be 2 to 100 characters';
  end if;

  v_cursor := private.decode_cursor(p_cursor, 'search');
  if v_cursor is not null then
    if jsonb_typeof(v_cursor -> 'k') is distinct from 'number' or jsonb_typeof(v_cursor -> 'id') is distinct from 'string'
       or (v_cursor ->> 'id') !~ '^[A-Za-z0-9_-]{1,64}$' then
      raise exception 'invalid_cursor' using errcode = '22023';
    end if;
    v_ck := (v_cursor ->> 'k')::numeric;
    v_cid := v_cursor ->> 'id';
  end if;

  v_esc := replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_');
  v_like := '%' || v_esc || '%';
  v_prefix := v_esc || '%';
  v_tsq := websearch_to_tsquery('simple'::regconfig, v_q);
  -- the text is searched only for a query with a positive term (see the note at the top)
  v_text := numnode(v_tsq) > 0 and querytree(v_tsq) <> 'T';
  -- the roles private.in_scope lets see every lead: keep this list in step with in_scope
  v_wide := coalesce(v.app_role in ('leadership', 'admin'), false);

  select
    coalesce(jsonb_agg(x.j order by x.rn) filter (where x.rn <= 50), '[]'::jsonb),
    count(*) filter (where x.rn <= 50),
    (array_agg(x.k order by x.rn desc) filter (where x.rn <= 50))[1],
    coalesce(bool_or(x.rn > 50), false)
  into v_rows, v_count, v_last, v_more
  from (
    select
      row_number() over (order by h.match_rank, h.lead_id) as rn,
      jsonb_build_object('kind', 'search', 'k', h.match_rank, 'id', h.lead_id) as k,
      jsonb_build_object(
        'lead_id', h.lead_id,
        'persona_code', lp.persona_code,
        'lead_status', h.lead_status,
        'status_bucket', h.status_bucket,
        'owner_name', o.name,
        'matched', case when h.match_rank < 2 then 'lead_id' else 'text' end,
        'snippet', left(coalesce(
          (select ts_headline('simple'::regconfig, i.quote, v_tsq,
                              'MaxFragments=1, MaxWords=18, MinWords=6, StartSel=[[, StopSel=]]')
           from private.lead_item i
           where i.lead_id = h.lead_id and i.quote is not null
             and to_tsvector('simple'::regconfig, i.quote) @@ v_tsq
           order by i.call_started_at nulls last, i.item_id
           limit 1),
          case when h.match_rank = 2 and li.card ->> 'summary' is not null
               then ts_headline('simple'::regconfig, li.card ->> 'summary', v_tsq,
                                'MaxFragments=1, MaxWords=18, MinWords=6, StartSel=[[, StopSel=]]')
          end), 300)) as j
    from (
      select m.*
      from (
        -- wide scope (leadership, admin): two indexed branches
        select (u.lead_row).lead_id, (u.lead_row).lead_status, (u.lead_row).status_bucket,
               (u.lead_row).owner_person_id, u.match_rank
        from (
          -- lead ids, through the trigram index lead_lead_id_trgm_idx
          select l as lead_row, case when l.lead_id ilike v_prefix then 0 else 1 end::numeric as match_rank
          from private.lead l
          where v_wide and l.lead_id ilike v_like
          union all
          -- words in the analysed text, through the GIN index lead_insight_search_tsv_idx, joined to
          -- the lead by primary key; a lead whose id matches too is in the branch above with its
          -- better rank, so it is left out here and appears once
          select l as lead_row, 2::numeric as match_rank
          from private.lead_insight lt
          join private.lead l on l.lead_id = lt.lead_id
          where v_wide and v_text and lt.search_tsv @@ v_tsq
            and l.lead_id not ilike v_like
        ) as u
        where private.in_scope(u.lead_row, v)
        union all
        -- narrow scope (advisor, manager), a query with a text part: the old condition on the
        -- caller's own leads, found through the owner and manager indexes (the owner / manager
        -- condition only repeats what in_scope requires of them); the id test comes first, so a
        -- lead that matches by id never needs its vector
        select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
               case when l.lead_id ilike v_prefix then 0
                    when l.lead_id ilike v_like then 1
                    else 2 end::numeric as match_rank
        from private.lead l
        left join private.lead_insight lt on lt.lead_id = l.lead_id
        where not v_wide and v_text
          and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
          and private.in_scope(l, v)
          and (l.lead_id ilike v_like or lt.search_tsv @@ v_tsq)
        union all
        -- narrow scope, a query without a text part: lead ids only, the insight table is not read
        select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
               case when l.lead_id ilike v_prefix then 0
                    when l.lead_id ilike v_like then 1
                    else 2 end::numeric as match_rank
        from private.lead l
        where not v_wide and not v_text
          and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
          and private.in_scope(l, v)
          and l.lead_id ilike v_like
      ) as m
      where v_cursor is null or (m.match_rank, m.lead_id) > (v_ck, v_cid)
      order by m.match_rank, m.lead_id
      limit 51
    ) as h
    left join private.lead_persona lp on lp.lead_id = h.lead_id
    left join private.lead_insight li on li.lead_id = h.lead_id
    left join private.person o on o.person_id = h.owner_person_id
  ) as x;

  if v_more then
    v_next := private.encode_cursor(v_last);
  end if;

  perform private.log_access(v, 'search', null,
    jsonb_build_object('q', v_q, 'page', p_cursor is not null), v_count);

  return jsonb_build_object('rows', v_rows, 'next_cursor', v_next);
end
$$;

reset role;
