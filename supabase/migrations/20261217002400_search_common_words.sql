-- api.search_leads: the text hits come only from the GIN index, in lead-id order, and the branches
-- of the hit query stop at the 51 rows a page can use.
-- db/tests/test_search_common_words.py calls the previous and the new text side by side.
--
-- Before (20261215002250_search_speed): for a caller who sees every lead, the text hits came from
-- lead_insight where search_tsv @@ tsq, and only the union of all branches was sorted and cut to 51
-- rows. For a word found in a large share of the analysed text the planner reads the whole insight
-- table and tests each row's stored tsvector; for an advisor or a manager every lead in scope had
-- its vector tested. Those vectors are large and stored out of line, and nothing but search reads
-- them, so they are rarely in memory: fetching and decompressing them is the real cost, and the
-- first such search could take longer than the API role's statement timeout.
--
-- The GIN index lead_insight_search_tsv_idx answers a query of plain words without reading any
-- vector: its bitmap scan visits only the main rows of the insight table (small, normally in
-- memory) to read their lead ids. For plain words that is the cheapest way at every frequency, and
-- its cost does not depend on where the hits sit in the id order (every hit's main row is visited,
-- so a later page costs about what the first costs). The planner does not choose it for a common
-- word, because its cost model does not count fetching the stored vectors, so it prefers reading
-- the table (or walking it in id order) and testing every vector. Negations of plain words are
-- answered exactly too. A phrase (also any hyphenated word: websearch_to_tsquery turns follow-up
-- into a phrase) cannot be answered by the index alone: it rechecks the vector of every candidate
-- row before returning any.
--
-- Now:
--   * private.lead_text_hits(tsq, after) is the only text lookup. It returns the ids of the leads
--     whose analysed text matches, after the given id, in lead-id order. It is declared with
--     enable_seqscan, enable_indexscan and enable_indexonlyscan off. Function-level settings apply
--     only while that function runs, and are the deliberate, narrow exception to leaving plans to
--     the planner: inside it the bitmap scan of the GIN index is the only path left, whatever the
--     word, the caller or the plan cache does. Its id bound is written as lead_id || '' so that a
--     bitmap scan of the primary key cannot serve it either; the expression keeps the column's
--     collation, so the bound and the order agree.
--   * wide scope (leadership, admin), text: the hits in id order (with ordinality), joined to their
--     lead, without the leads whose id matches (they are in the id branch with a better rank), with
--     private.in_scope, cut at 51. The cut is after the join and the scope test: lead_insight has a
--     foreign key to lead, so the join never drops a hit, but in_scope is false for a removed lead
--     for every role, so a cut inside the lookup could return a short page.
--   * narrow scope (advisor, manager), text: the caller's leads (owner and manager indexes,
--     in_scope), without the id matches, kept when their id is among the hits, in id order; then the
--     cut at 51. No vector is tested for a lead in scope any more (except the exact test below). The
--     candidates are found and sorted in a subquery fenced by offset 0 and the cut is above it: a
--     cut that the planner could join with the candidates' order would let a generic plan (which
--     cannot know the scope's size) walk the whole lead table in id order to stop early.
--   * phrases (anywhere in the query, also inside a negation): the index is given
--     private.search_loose_query(tsq), a looser query it answers without any recheck (negations
--     dropped, phrase operators turned into &; every exact match matches it), and the exact query
--     is tested afterwards, row by row through the insight
--     primary key, only on the candidates read before the cut: in id order, stopping with the 51st
--     hit (wide: a filter on the ordered candidates; narrow: on the caller's own candidates, sorted
--     in a subquery fenced by offset 0, so the test cannot move below that sort). A query without a
--     phrase operator (plain words, with or without negations) takes the exact query and no test.
--     The only case still rechecked inside the index scan would be a query with a phrase that the
--     loose form does not understand (none known), which then behaves as before.
--   * lead-id branches (both scopes): ranks 0 and 1, ordered by (rank, lead_id) with the cursor's
--     row comparison inside, cut at 51.
--   * a branch the cursor has passed does not run: lead ids once the cursor is past rank 1, text
--     once it is past rank 2 (a forged cursor with k > 2 gives an empty page, as before); these
--     conditions use variables only, so they are one-time filters in the plan.
--   * the text bound v_after is the cursor's id on a rank-2 cursor, '' before that (every lead id
--     is non-empty), so a later page starts where the previous one ended.
--
-- Why the results cannot change:
--   * the page is the first 51 rows, in (match_rank, lead_id) order, of the union of the branches
--     after the cursor; the first 51 rows of a union are among the first 51 rows of each branch, so
--     cutting a branch to its own first 51 (after the same cursor, after the same scope test)
--     keeps every row the page can contain; the outer order, cursor condition and limit are
--     unchanged;
--   * a text hit is still a lead whose insight row satisfies search_tsv @@ tsq and whose id does
--     not match; for the narrow scope that is the previous condition (not ilike, and ilike or @@)
--     with its two parts separated; a lead without an insight row is no hit, as before; when the
--     index is given the looser query, every exact match is among its candidates and the exact test
--     on the candidates keeps exactly the exact matches, before the cut;
--   * the cursor inside a branch is the row comparison (rank, lead_id) > (k, id) with that branch's
--     ranks: for rank 2 it is k < 2, or k = 2 and lead_id > id, which is lead_id > v_after when the
--     branch runs at all (k <= 2);
--   * the snippet, the page of 50, the "more" flag, the cursor encoding and the access log are the
--     same text as before; match_rank stays numeric.
--
-- No table, index or grant change besides the two new private functions (owned by hub_api,
-- execute for nobody else, as every private helper). api.search_leads keeps its arguments, result
-- keys, checks, errors, rate check, access log, owner, security definer and search_path '';
-- create or replace keeps its grants.

set role hub_api;

-- ---------------------------------------------------------------------------
-- private.lead_text_hits: the leads whose analysed text matches, through the GIN index only
-- ---------------------------------------------------------------------------
create function private.lead_text_hits(p_tsq tsquery, p_after text)
returns setof text
language sql
stable
set search_path = ''
set enable_seqscan = off
set enable_indexscan = off
set enable_indexonlyscan = off
-- a hit bitmap takes about 64 bytes per heap page with hits; 64MB keeps it exact (never lossy, which
-- would recheck vectors for plain words) up to about a million pages, far beyond this table
set work_mem = '64MB'
as $$
  select lt.lead_id
    from private.lead_insight lt
   where lt.search_tsv @@ p_tsq
     and lt.lead_id || '' > p_after
   order by lt.lead_id
$$;

revoke all on function private.lead_text_hits(tsquery, text) from public, anon, authenticated, service_role;

-- ---------------------------------------------------------------------------
-- private.search_loose_query: a query the GIN index answers without rechecking any stored vector,
-- matched by every row the exact query matches
-- ---------------------------------------------------------------------------
-- null when the query has no phrase operator anywhere (outside its lexemes), or when anything is
-- not understood: the caller then gives the index the exact query. Without a phrase operator the
-- index answers the query exactly, negations included (it knows for every row which words it
-- holds), so it reads no vector, and a looser query would only make more candidates to test.
-- With a phrase operator (also one inside a negated part, which the index cannot answer exactly
-- either):
--   1. querytree(): the part of the query the index can search, which PostgreSQL derives by
--      removing negations (a negated side of & is dropped, an | with a negated side becomes true);
--      every row matching the query matches it;
--   2. in that, each phrase operator (<-> or <N>) replaced by &: a <N> b matches only rows that hold
--      a and b, so it implies a & b, and with only & and | above it (no negation is left) replacing
--      a part by a weaker one keeps every match.
-- The text is read token by token: a quoted lexeme ('...', with '' and backslash escapes and an
-- optional :* or weight suffix) is copied as it is, so nothing inside a lexeme is taken for an
-- operator; any other token than a lexeme, & | ( ), a phrase operator or spaces (a ! included)
-- gives null. The grouping is kept: the text form puts parentheses around any & or | under a phrase
-- operator, so the unparenthesised neighbours of a phrase operator are lexemes, other phrase
-- operators (a chain, which becomes an & chain) or a lower & or | (& still binds tighter than |).
-- The result must parse and have as many nodes as the searchable part (one operator for another).
create function private.search_loose_query(p_tsq tsquery)
returns tsquery
language plpgsql
immutable
set search_path = ''
as $$
declare
  v_tree   text;
  v_tok    text;
  v_out    text;
  v_phrase boolean;
  v_loose  tsquery;
begin
  -- a phrase operator anywhere in the query, read with the same tokens as below
  v_phrase := false;
  for v_tok in
    select m[1]
    from regexp_matches(p_tsq::text, $re$('(?:[^'\\]|''|\\.)*'(?::[*A-D]+)?|<[^>]*>|[&|()!]| +|.)$re$, 'g') as m
  loop
    if v_tok ~ '^<(-|[0-9]+)>$' then
      v_phrase := true;
    elsif not (left(v_tok, 1) = '''' or v_tok in ('&', '|', '(', ')', '!') or v_tok ~ '^ +$') then
      return null;  -- a token not understood
    end if;
  end loop;
  if not v_phrase then
    return null;
  end if;
  v_tree := querytree(p_tsq);
  if v_tree is null or v_tree = 'T' then
    return null;
  end if;
  v_out := '';
  for v_tok in
    select m[1]
    from regexp_matches(v_tree, $re$('(?:[^'\\]|''|\\.)*'(?::[*A-D]+)?|<[^>]*>|[&|()]| +|.)$re$, 'g') as m
  loop
    if left(v_tok, 1) = '''' or v_tok in ('&', '|', '(', ')') or v_tok ~ '^ +$' then
      v_out := v_out || v_tok;
    elsif v_tok ~ '^<(-|[0-9]+)>$' then
      v_out := v_out || '&';
    else
      return null;  -- a token not understood
    end if;
  end loop;
  v_loose := v_out::tsquery;
  if numnode(v_loose) <> numnode(v_tree::tsquery) or v_loose = p_tsq then
    return null;
  end if;
  return v_loose;
exception when others then
  return null;
end
$$;

revoke all on function private.search_loose_query(tsquery) from public, anon, authenticated, service_role;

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
  v_loose  tsquery;
  v_recheck boolean;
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
  -- the query the GIN index is given: for a query with a phrase a looser one that needs no recheck
  -- of the stored vectors, and then the exact query is tested on the candidates a page can reach
  -- (v_recheck); otherwise the exact query itself (see the note at the top)
  v_loose := private.search_loose_query(v_tsq);
  v_recheck := v_loose is not null;
  v_loose := coalesce(v_loose, v_tsq);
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
        -- wide scope, words in the analysed text, rank 2: the candidates after the cursor in id order
        -- (private.lead_text_hits, the GIN index only), joined to their lead, without the leads whose
        -- id matches (they are in the branch above with their better rank, so each appears once), in
        -- scope, cut at 51. The candidates come out of the function scan already in order (with
        -- ordinality), so the join is a nested loop that stops with the 51st row; the exact test of
        -- a loosened query is written on the candidate (t.lead_id), so it is a filter on that ordered
        -- scan and runs only on the candidates read before the cut, one primary-key probe each
        (select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id, 2::numeric as match_rank
         from private.lead_text_hits(v_loose, v_after) with ordinality as t (lead_id, n)
         join private.lead l on l.lead_id = t.lead_id
         where v_wide and v_text and (v_cursor is null or v_ck <= 2)
           and l.lead_id not ilike v_like
           and private.in_scope(l, v)
           and case when v_recheck
                    then coalesce((select x.search_tsv @@ v_tsq from private.lead_insight x
                                   where x.lead_id = t.lead_id), false)
                    else true end
         order by t.n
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
        -- narrow scope, words in the analysed text, rank 2: the caller's own leads whose id does not
        -- match and that are among the candidates after the cursor (private.lead_text_hits, the GIN
        -- index only; no vector is tested lead by lead), in id order; the exact test of a loosened
        -- phrase runs above that subquery (offset 0: a condition is not moved into a subquery with
        -- an offset, so the test stays above the sort), on these candidates in
        -- order, and stops with the 51st hit. The subquery itself is not cut: it holds at most the
        -- caller's own leads, read without any vector, and a cut in id order would let a generic plan
        -- (which cannot know the scope's size) walk the whole lead table in id order to stop early
        (select c.lead_id, c.lead_status, c.status_bucket, c.owner_person_id, 2::numeric as match_rank
         from (
           select l.lead_id, l.lead_status, l.status_bucket, l.owner_person_id
           from private.lead l
           where not v_wide and v_text and (v_cursor is null or v_ck <= 2)
             and (l.owner_person_id = v.person_id or l.manager_person_id = v.person_id)
             and private.in_scope(l, v)
             and l.lead_id not ilike v_like
             and l.lead_id in (select t.lead_id from private.lead_text_hits(v_loose, v_after) as t (lead_id))
           order by l.lead_id
           offset 0
         ) as c
         where case when v_recheck
                    then coalesce((select x.search_tsv @@ v_tsq from private.lead_insight x
                                   where x.lead_id = c.lead_id), false)
                    else true end
         order by c.lead_id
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
