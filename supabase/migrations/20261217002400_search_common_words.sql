-- api.search_leads: every branch of the hit query stops at the 51 rows a page can use.
-- db/tests/test_search_common_words.py calls the previous and the new text side by side.
--
-- Before (20261215002250_search_speed): the hits were the union of branches (lead ids through the
-- trigram index, words through the GIN index on lead_insight.search_tsv for a caller who sees every
-- lead; the caller's own leads for an advisor or a manager), and only the union was sorted and cut
-- to 51 rows. So each branch had to produce every one of its matches first. For a rare word that is
-- a handful of rows. For a word found in a large share of the analysed text, the planner reads the
-- whole insight table instead (by its own cost model correctly, since most rows match), and testing
-- each row means fetching and decompressing its stored tsvector, which is large and kept out of line;
-- the narrow scope likewise tested the vector of every lead in scope. The first such search after
-- the data has left memory could then take longer than the API role's statement timeout, although
-- only 51 rows are kept and every text hit has the same rank.
--
-- Now each branch has its own order by and limit 51, and the page cursor is applied inside each
-- branch, before its limit:
--   * text branches: every text hit has rank 2, so the branch is ordered by lead_id alone. For a
--     common word the planner can then walk the insight table (wide scope) or the caller's leads
--     (narrow scope) in lead_id order and stop after 51 hits, testing only the vectors it passes;
--     for a rare word it still finds the few hits through the GIN index and sorts them. The cursor
--     becomes a plain lower bound on lead_id (v_after: the cursor's id on a rank-2 cursor, '' before
--     that, and every lead id is non-empty), which the walk uses as an index condition, so a later
--     page starts where the previous one ended instead of passing the earlier rows again (in the
--     wide branch the bound is written on both joined ids, so a walk along both primary keys
--     starts at the cursor on each).
--   * lead-id branches: ranks 0 and 1, ordered by (rank, lead_id); the cursor is the same row
--     comparison as before.
--   * a branch that the cursor has passed entirely does not run: lead ids once the cursor is past
--     rank 1, text once it is past rank 2 (a forged cursor with k > 2 gives an empty page, as
--     before). These conditions use variables only, so they are one-time filters in the plan.
--   * scope (private.in_scope, and the owner / manager condition of the narrow scope) is a filter
--     inside each branch, before its limit, so a branch never returns fewer rows than it has.
-- The narrow scope (advisor, manager) is now split the same way: lead ids of the caller's leads
-- (ranks 0 and 1, the insight table is not read), and text of the caller's leads whose id does not
-- match (rank 2). The text test keeps the shape it had: the insight row left-joined and tested in
-- one condition together with the id test, which the GIN index cannot serve, so only the caller's
-- own leads' vectors are tested, never every text hit of the whole table. Ordered by lead_id with
-- a limit, for a common word the planner can walk the caller's leads in id order and stop after 51
-- hits; for a rare word it still chooses, by scope size, between a probe per lead and one hash join
-- over the insight table, as before.
--
-- Why the results cannot change:
--   * the page is the first 51 rows, in (match_rank, lead_id) order, of the union of the branches
--     after the cursor; the first 51 rows of a union are among the first 51 rows of each branch, so
--     cutting each branch to its own first 51 (after the same cursor) keeps every row the page can
--     contain; the outer order, cursor condition and limit are unchanged;
--   * the branches are those of 20261215002250 with the same conditions: the narrow ones are its
--     narrow condition split by whether the id matches (an id match has rank 0 or 1, as before; a
--     lead whose id does not match is kept, with rank 2, exactly when its insight row matches);
--   * the cursor inside a branch is the row comparison (rank, lead_id) > (k, id) with that branch's
--     ranks: for rank 2 it is k < 2, or k = 2 and lead_id > id, which is lead_id > v_after when the
--     branch runs at all (k <= 2);
--   * the snippet, the page of 50, the "more" flag, the cursor encoding and the access log are the
--     same text as before; match_rank stays numeric.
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
  v_after  text;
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
  -- the text branches' lower bound on lead_id: the cursor's id when the cursor is on a text hit,
  -- else '' (below every lead id, which is never empty); see the note at the top
  v_after := case when v_cursor is not null and v_ck = 2 then v_cid else '' end;

  v_esc := replace(replace(replace(v_q, '\', '\\'), '%', '\%'), '_', '\_');
  v_like := '%' || v_esc || '%';
  v_prefix := v_esc || '%';
  v_tsq := websearch_to_tsquery('simple'::regconfig, v_q);
  -- the text is searched only for a query with a positive term (see 20261215002250_search_speed)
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
        -- wide scope (leadership, admin), lead ids, through the trigram index lead_lead_id_trgm_idx:
        -- rank 0 when the id starts with q, else 1; not run once the cursor is past rank 1
        (select d.lead_id, d.lead_status, d.status_bucket, d.owner_person_id, d.match_rank
         from (
           select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
                  case when l.lead_id ilike v_prefix then 0 else 1 end::numeric as match_rank
           from private.lead l
           where v_wide and (v_cursor is null or v_ck <= 1)
             and l.lead_id ilike v_like
             and private.in_scope(l, v)
         ) as d
         where v_cursor is null or (d.match_rank, d.lead_id) > (v_ck, v_cid)
         order by d.match_rank, d.lead_id
         limit 51)
        union all
        -- wide scope, words in the analysed text, rank 2, in lead_id order from the cursor on: a
        -- walk of lead_insight_pkey that stops at 51 hits for a common word, the GIN index
        -- lead_insight_search_tsv_idx for a rare one; a lead whose id matches too is in the branch
        -- above with its better rank, so it is left out here and appears once
        (select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id, 2::numeric as match_rank
         from private.lead_insight lt
         join private.lead l on l.lead_id = lt.lead_id
         where v_wide and v_text and (v_cursor is null or v_ck <= 2)
           and lt.lead_id > v_after and l.lead_id > v_after
           and lt.search_tsv @@ v_tsq
           and l.lead_id not ilike v_like
           and private.in_scope(l, v)
         order by lt.lead_id
         limit 51)
        union all
        -- narrow scope (advisor, manager), lead ids of the caller's own leads, found through the
        -- owner and manager indexes (the owner / manager condition only repeats what in_scope
        -- requires of them); the insight table is not read
        (select d.lead_id, d.lead_status, d.status_bucket, d.owner_person_id, d.match_rank
         from (
           select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id,
                  case when l.lead_id ilike v_prefix then 0 else 1 end::numeric as match_rank
           from private.lead l
           where not v_wide and (v_cursor is null or v_ck <= 1)
             and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
             and private.in_scope(l, v)
             and l.lead_id ilike v_like
         ) as d
         where v_cursor is null or (d.match_rank, d.lead_id) > (v_ck, v_cid)
         order by d.match_rank, d.lead_id
         limit 51)
        union all
        -- narrow scope, words in the analysed text of the caller's leads whose id does not match,
        -- rank 2, in lead_id order from the cursor on. The text test keeps the shape of
        -- 20261215002250: the insight row left-joined and tested in one condition with the id test,
        -- which the GIN index cannot serve, so only the caller's own leads' vectors are ever tested
        -- (the GIN index would first find every text hit in the whole table, far more than a small
        -- scope holds when the planner cannot tell how common the word is); with "not ilike" before
        -- it, the condition keeps exactly the text-only hits. Ordered by lead_id with a limit, the
        -- caller's leads can be walked in id order until 51 hits.
        (select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id, 2::numeric as match_rank
         from private.lead l
         left join private.lead_insight lt on lt.lead_id = l.lead_id
         where not v_wide and v_text and (v_cursor is null or v_ck <= 2)
           and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
           and private.in_scope(l, v)
           and l.lead_id > v_after
           and l.lead_id not ilike v_like
           and (l.lead_id ilike v_like or lt.search_tsv @@ v_tsq)
         order by l.lead_id
         limit 51)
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
