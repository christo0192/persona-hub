/**
 * Types of every api function's arguments and result, written from the SQL in
 * supabase/migrations (20261202000400, 20261202000500, 20261203000700, 20261213002000) and docs/api.md.
 * When the SQL changes, change the matching type here and in functions.ts.
 *
 * Conventions: dates are "YYYY-MM-DD" strings (IsoDate), timestamps ISO strings with offset
 * (IsoTime). Numbers from count(*) arrive as JSON numbers.
 */

export type IsoDate = string;
export type IsoTime = string;
export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };

export type AppRole = "pa" | "manager" | "leadership" | "admin";
export type StatusBucket = "dcd" | "fu" | "int" | "ni" | "other";
export type CrmStage = "new" | "followup" | "rte" | "later" | "lost" | "archived" | "enrolled";
export type TodoState =
  | "overdue"
  | "due_today"
  | "ready_to_enrol"
  | "promise_open"
  | "first_call"
  | "followup_due"
  | "going_quiet"
  | "on_track"
  | "waiting"
  | "not_interested"
  | "enrolled"
  | "other_status";
export type TodoReason =
  | "overdue_promise"
  | "promise_due_today"
  | "ready_to_enrol"
  | "new_no_call"
  | "followup_due"
  | "going_quiet";
/** P01..P99, or a group: PROV, NCP, LOG, NMP, INSUF. */
export type PersonaCode = string;
export type FactsLevel = "fresh" | "amber" | "red";

export interface Paged<Row> {
  rows: Row[];
  next_cursor: string | null;
}

// ---------------------------------------------------------------------------
// me, data_freshness
// ---------------------------------------------------------------------------

export interface Me {
  user_id: string;
  email: string;
  person_id: number | null;
  name: string | null;
  role: AppRole;
  pod: string | null;
  manager: { person_id: number; name: string } | null;
  reports: number;
  scope: "own" | "team" | "all";
  leads_in_scope: number;
  maintenance: boolean;
  today: IsoDate;
  /** Where teams come from. Absent from a server older than 20261215002200. */
  team_source?: TeamSource;
  /** Pod mode: the pods this person is the confirmed leader of. Absent from an older server. */
  leads_pods?: string[];
}

export interface DataFreshness {
  server_time: IsoTime;
  today: IsoDate;
  facts_as_of: IsoTime | null;
  facts_age_minutes: number | null;
  facts_level: FactsLevel;
  facts_last_run_status: string | null;
  analysed_through: IsoTime | null;
  analysis_waiting: number;
  analysis_delayed: number;
  maintenance: boolean;
}

// ---------------------------------------------------------------------------
// Home
// ---------------------------------------------------------------------------

export interface HomeCounts {
  today: IsoDate;
  in_scope: number;
  my_leads: number;
  by_bucket: Record<StatusBucket, number>;
  open: number;
  calls_today: number;
  promises_due: number;
  promises_overdue: number;
  ready_to_enrol: number;
  going_quiet: number;
  enrolled: number;
  prior_customers: number;
  calls: number;
  connected_calls: number;
}

export interface WorkCounts {
  leads: number;
  my_leads: number;
  /**
   * Leads in the dcd status bucket (Discovery call done), from 20261220002700; a server without
   * that migration leaves the key out, and the figure is shown as not known.
   */
  dcd?: number;
  calls_today: number;
  promises_due: number;
  going_quiet: number;
  ready_to_enrol: number;
  enrolled: number;
  enrolled_this_month: number;
  calls: number;
}

export interface OwnerRow extends WorkCounts {
  /** null is the row for leads whose owner matches nobody in HR (leadership and admin). */
  person_id: number | null;
  name: string | null;
  pod: string | null;
}

export interface PodRow extends WorkCounts {
  pod: string | null;
  owners: number;
}

export interface HomeBreakdown {
  today: IsoDate;
  month_start: IsoDate;
  persona_mix: { code: PersonaCode | null; leads: number }[];
  top_objections: { theme: string; leads: number }[];
  by_status: { bucket: StatusBucket; status: string | null; leads: number }[];
  by_owner: OwnerRow[] | null;
  by_pod: PodRow[] | null;
}

// ---------------------------------------------------------------------------
// Leads
// ---------------------------------------------------------------------------

export interface LeadFilters {
  buckets?: StatusBucket[];
  statuses?: string[];
  stages?: TodoState[];
  todo?: "today" | "promise";
  personas?: PersonaCode[];
  enrolled?: boolean;
  prior_customer?: boolean;
  pa?: number;
  pod?: string;
  /** Formatted-date month bucket, relative to the server's IST month. Not with entry_from / entry_to. */
  entry_month?: EntryMonth;
  /** Formatted date on or after this day (inclusive). */
  entry_from?: IsoDate;
  /** Formatted date on or before this day (inclusive). */
  entry_to?: IsoDate;
}

/**
 * Formatted-date buckets: calendar months relative to the server's IST "today".
 * m0 = this month (future dates included), m1 = last month, m2 = the one before,
 * m3_older = everything earlier, none = no formatted date.
 */
export type EntryMonth = "m0" | "m1" | "m2" | "m3_older" | "none";

/** One bucket in lead_filter_options.entry_months; from / to are inclusive, null when open. */
export interface EntryMonthOption {
  code: EntryMonth;
  from: IsoDate | null;
  to: IsoDate | null;
  leads: number;
}

export type LeadSort = "priority" | "last_call" | "entry_date" | "lead_id";

export interface ListLeadsArgs {
  p_filters?: LeadFilters;
  p_sort?: LeadSort;
  p_cursor?: string | null;
  p_size?: number;
}

export interface LeadRow {
  lead_id: string;
  persona_code: PersonaCode | null;
  persona_suggested: PersonaCode | null;
  enrolled: boolean;
  prior_customer: boolean;
  lead_status: string | null;
  status_bucket: StatusBucket;
  stage: CrmStage | null;
  calls: number;
  connected_calls: number;
  role_domain: string | null;
  experience_band: string | null;
  city: string | null;
  owner_person_id: number | null;
  owner_name: string | null;
  entry_date: IsoDate | null;
  sale_date: IsoDate | null;
  first_call_at: IsoTime | null;
  last_call_at: IsoTime | null;
  last_connected_at: IsoTime | null;
  channel: string | null;
  course: string | null;
  pod: string | null;
  objection_count: number;
  objection_themes: string[];
  open_promises: number;
  promise_due: IsoDate | null;
  promise_state: "overdue" | "due_today" | "open" | null;
  followup_on: IsoDate | null;
  todo_state: TodoState;
  todo_reason: TodoReason | null;
}

export interface ListLeadsResult extends Paged<LeadRow> {
  total: number;
  today: IsoDate;
}

export interface LeadFilterOptions {
  today: IsoDate;
  total: number;
  default_buckets: StatusBucket[];
  buckets: { bucket: StatusBucket; leads: number; statuses: { status: string; leads: number }[] }[];
  stages: { stage: TodoState; leads: number }[];
  todo: { todo: "today" | "promise"; leads: number }[];
  personas: { code: PersonaCode; name: string | null; kind: "persona" | "group"; leads: number }[];
  enrolled: { yes: number; no: number };
  prior_customer: { yes: number; no: number };
  people_filters: "none" | "pa" | "pod_and_pa";
  pod: string | null;
  pods: { pod: string; leads: number }[] | null;
  pas: { person_id: number; name: string | null; pod: string | null; leads: number }[] | null;
  /** Formatted-date buckets with their dates and counts. Absent from an older server. */
  entry_months?: EntryMonthOption[];
  /** The earliest and latest formatted date in scope. Absent from an older server. */
  entry_dates?: { min: IsoDate | null; max: IsoDate | null };
}

export interface SearchRow {
  lead_id: string;
  persona_code: PersonaCode | null;
  lead_status: string | null;
  status_bucket: StatusBucket;
  owner_name: string | null;
  matched: "lead_id" | "text";
  /** Matched words are wrapped in [[ and ]]; render as text, highlight only those markers. */
  snippet: string | null;
}

// ---------------------------------------------------------------------------
// The lead page
// ---------------------------------------------------------------------------

/** The lead story across calls (design 7.6). Optional on every card. */
export interface LeadStory {
  text: string;
  what_changed: string | null;
  as_of_call_id: string;
  as_of_call_at: IsoTime;
  calls_covered: number;
  model: string;
  stale: boolean;
}

export interface CardQuote {
  category?: string | null;
  quote?: string | null;
  [key: string]: Json | undefined;
}

/** insight.card: passed through as the worker stored it; unknown keys must be ignored. */
export interface LeadCard {
  summary?: string | null;
  situation?: string | null;
  pains?: CardQuote[];
  motivations?: CardQuote[];
  gaps?: CardQuote[];
  outcomes?: CardQuote[];
  objections?: CardQuote[];
  questions?: CardQuote[];
  call_summaries?: { call_id: string; started_at: IsoTime; summary: string }[];
  pay_quotes?: CardQuote[];
  story?: LeadStory | null;
  [key: string]: unknown;
}

export interface LeadItem {
  item_id: string;
  call_id: string | null;
  call_started_at: IsoTime | null;
  kind: "pain" | "motivation" | "gap" | "outcome" | "objection" | "question";
  category: string | null;
  quote: string | null;
  minute: number | null;
  is_primary: boolean;
  method: string | null;
  provisional: boolean;
  what: string | null;
  /** ai_assessed: a skill gap the AI worked out from the lead's words (never what the lead said). */
  source: "stated" | "confirmed_summary" | "advisor_turn" | "ai_assessed" | null;
  detail: Record<string, Json> | null;
}

/** Where a skill gap comes from: the lead said it, the AI assessed it from the lead's words, or
 * the advisor named it (docs/api.md "Skill gaps"). */
export type GapSource = "self_stated" | "ai_assessed" | "advisor_diagnosed";

export interface GapItem {
  item_id: string;
  source: GapSource;
  call_id: string | null;
  call_started_at: IsoTime | null;
  minute: number | null;
  category: string | null;
  what: string | null;
  quote: string | null;
  is_primary: boolean;
}

/** One skill gap category (or one uncoded gap). On a match `item` is the advisor's and
 * `lead_item` the lead side's; otherwise `lead_item` is null. */
export interface GapEntry {
  category: string | null;
  status: "match" | "ai_only" | "advisor_only";
  item: GapItem;
  lead_item: GapItem | null;
}

/** open_lead.skill_gaps: decided by the database (private.gap_agreement), never by the page. */
export interface SkillGaps {
  agreement: "match" | "does_not_match" | "ai_only" | "advisor_only" | "none";
  lead_gaps: number;
  advisor_gaps: number;
  gaps: GapEntry[];
}

/** Who an advisor factor's quote belongs to: the advisor's own line, or the lead's line that got
 * no answer (something the advisor did not do). */
export type QuoteSpeaker = "advisor" | "lead";

/** Something the advisor said or failed to do on one call that made enrolling less likely
 * (prompt v6.2). Never something the lead said: kept apart from `items`. */
export interface AdvisorFactor {
  factor_id: string;
  call_id: string;
  call_no: number | null;
  call_started_at: IsoTime;
  minute: number | null;
  category: string | null;
  label: string | null;
  what: string;
  quote: string;
  quote_speaker: QuoteSpeaker;
  is_primary: boolean;
}

/** A reason of the note: a taxonomy code with its label; code "none" is a reason that fits no
 * category (label null). */
export interface NotEnrolledReason {
  code: string;
  label: string | null;
}

/** One quote behind the note, assembled by the database from stored rows. */
export interface NotEnrolledEvidence {
  item_id?: string;
  factor_id?: string;
  call_id: string | null;
  call_no: number | null;
  call_started_at: IsoTime | null;
  minute: number | null;
  speaker: QuoteSpeaker;
  what: string | null;
  quote: string | null;
  /** lead side only: the stored outcome of the advisor's reply to that objection */
  outcome?: "advanced" | "pushback" | "neutral" | "unanswered" | null;
}

export type NotEnrolledSide = "lead" | "advisor" | "both" | "unclear";

/** The AI's assessment of why the lead has not enrolled (docs/api.md "Why not enrolled"). */
export interface NotEnrolledAssessment {
  side: NotEnrolledSide;
  lead_reason: NotEnrolledReason | null;
  advisor_reason: NotEnrolledReason | null;
  reasoning: string;
  confidence: "high" | "medium" | "low";
  stale: boolean;
  call_id: string | null;
  call_no: number | null;
  call_started_at: IsoTime | null;
  written_at: IsoTime | null;
  model: string | null;
  evidence: { lead: NotEnrolledEvidence[]; advisor: NotEnrolledEvidence[] };
}

/** open_lead.not_enrolled: null for an enrolled lead. */
export interface NotEnrolled {
  state: "lost" | "open";
  assessment: NotEnrolledAssessment | null;
  advisor_factors: AdvisorFactor[];
}

export interface ObjectionExchange {
  exchange_id: string;
  call_id: string | null;
  call_no: number | null;
  call_started_at: IsoTime | null;
  persona_code: PersonaCode | null;
  objection_theme: string | null;
  lead_quote: string | null;
  advisor_reply_summary: string | null;
  advisor_turn: string | null;
  outcome: "advanced" | "pushback" | "neutral" | "unanswered" | null;
  approach_code: string | null;
  before_sale: boolean | null;
}

export interface LeadPromise {
  promise_key: string;
  made_by: "advisor" | "lead";
  what: string;
  quote: string | null;
  call_id: string | null;
  call_no: number | null;
  minute: number | null;
  made_on: IsoDate;
  due: IsoDate | null;
  due_source: "stated" | "default_2_working_days";
  state: "open" | "kept_in_call" | "superseded";
  resolved_by_call_id: string | null;
  mark: "sent" | "not_needed" | null;
  marked_at: IsoTime | null;
}

export type AnalysisState =
  | "logged"
  | "waiting_transcript"
  | "analysing"
  | "ready"
  | "no_transcript"
  | "not_eligible"
  | "failed";

/**
 * What a persona was placed on: the category (a taxonomy code) of the lead's item that anchored
 * it, that item's kind, and the call it came from (null when not known). Written as this object
 * by the worker and the importer; older rows may hold the category code as plain text.
 */
export type PlacementAnchor = { kind: "pain" | "motivation" | null; category: string; call_id: string | null };

/** `placement` of a lead's persona and insight. Other keys (scores, options, ...) may appear. */
export type Placement = {
  anchor?: PlacementAnchor | string | null;
  how?: string | null;
  reason?: string | null;
  [key: string]: Json | undefined;
};

export interface LeadCall {
  call_id: string;
  call_id_kind: string | null;
  call_no: number | null;
  started_at: IsoTime;
  duration_ms: number | null;
  connected: boolean;
  connected_3min: boolean | null;
  pa_person_id: number | null;
  pa_name: string | null;
  analysis_state: AnalysisState;
  state_changed_at: IsoTime | null;
}

/** One row of the lead's merged call list (api.open_lead `dials.rows`): a stored call, or a dial
 * that has no call row (`attempt`: it did not connect and lasted under a minute). */
export interface LeadDial {
  kind: "call" | "attempt";
  call_id: string | null;
  call_no: number | null;
  started_at: IsoTime;
  duration_ms: number | null;
  connected: boolean;
  pa_person_id: number | null;
  pa_name: string | null;
  analysis_state: AnalysisState | null;
}

/** Every dialled call of the lead (migration 20261212001900): `complete` false while the dials are
 * not loaded (or switched off): `rows` then hold the stored calls only. `listed` counts every row
 * that exists; at most 400 are sent, newest first. */
export interface LeadDials {
  complete: boolean;
  kept_from: IsoDate | null;
  listed: number;
  rows: LeadDial[];
}

export interface ActivityRow {
  source: "transcript" | "salesforce" | "persona_hub";
  source_id: string;
  occurred_at: IsoTime;
  kind: string;
  actor_person_id: number | null;
  actor_name: string | null;
  title: string | null;
  detail: Record<string, Json> | null;
}

export interface OpenLead {
  today: IsoDate;
  lead: {
    lead_id: string;
    sf_record_id: string | null;
    owner_person_id: number | null;
    owner_name: string | null;
    owner_name_raw: string | null;
    manager_person_id: number | null;
    manager_name: string | null;
    pod: string | null;
    lead_status: string | null;
    status_bucket: StatusBucket;
    stage: CrmStage | null;
    entry_date: IsoDate | null;
    sale_date: IsoDate | null;
    enrolled: boolean;
    prior_customer: boolean;
    l10x: boolean | null;
    calls: number;
    connected_calls: number;
    first_call_at: IsoTime | null;
    last_call_at: IsoTime | null;
    last_connected_at: IsoTime | null;
    followup_on: IsoDate | null;
    recontact_on: IsoDate | null;
    role_domain: string | null;
    experience_band: string | null;
    city: string | null;
    channel: string | null;
    course: string | null;
    missing_since: IsoTime | null;
    synced_at: IsoTime | null;
  };
  state: { todo_state: TodoState; todo_reason: TodoReason | null; promise_due: IsoDate | null };
  persona: {
    persona_code: PersonaCode | null;
    persona_suggested: PersonaCode | null;
    placement: Placement | null;
    qualified_at: IsoTime | null;
    method: string | null;
    rules_version: string | null;
    changed_at: IsoTime | null;
  } | null;
  insight: {
    card: LeadCard;
    placement: Placement | null;
    prompt_version: string | null;
    taxonomy_version: string | null;
    rules_version: string | null;
    source_calls: string[] | null;
    analysed_through: IsoTime | null;
    analysed_at: IsoTime | null;
    calls_since_analysis: number;
  } | null;
  items: LeadItem[];
  /** Absent from a server older than migration 20261206001200. */
  skill_gaps?: SkillGaps | null;
  /** Why the lead has not enrolled: null for an enrolled lead; absent from a server older than
   * migration 20261207001300. */
  not_enrolled?: NotEnrolled | null;
  /** Absent from a server older than migration 20261212001900. */
  dials?: LeadDials;
  exchanges: ObjectionExchange[];
  promises: LeadPromise[];
  calls: LeadCall[];
  activity: Paged<ActivityRow>;
}

export interface RecentCallRow {
  call_id: string;
  lead_id: string;
  call_no: number | null;
  started_at: IsoTime;
  duration_ms: number | null;
  connected: boolean;
  pa_person_id: number | null;
  pa_name: string | null;
  analysis_state: AnalysisState;
  state_changed_at: IsoTime | null;
  delayed: boolean;
  summary: string | null;
}

export interface CallCard {
  call: LeadCall & { lead_id: string; sf_record_id: string | null };
  job: { state: string; next_attempt_at: IsoTime | null; created_at: IsoTime } | null;
  analysis: {
    version: number;
    card: Record<string, Json>;
    persona_before: PersonaCode | null;
    persona_after: PersonaCode | null;
    prompt_version: string | null;
    rules_version: string | null;
    transcript_source: string | null;
    timings: Record<string, Json> | null;
    checks: Record<string, Json> | null;
    created_at: IsoTime;
  } | null;
}

export interface MarkPromiseResult {
  ok: true;
  lead_id: string;
  promise_key: string;
  mark: "sent" | "not_needed";
}

// ---------------------------------------------------------------------------
// Export to Excel (20261219002600)
// ---------------------------------------------------------------------------

/** api.export_leads_start: a run within the cap, or a refusal above it (no run, nothing logged). */
export type ExportLeadsStart =
  | { ok: true; export_id: string; total: number; cap: number; today: IsoDate; generated_at: IsoTime; page_size: number }
  | { ok: false; reason: "too_many_rows"; total: number; cap: number; today: IsoDate };

/** One lead of a leads export; every field but sort_key means what it means in a list_leads row. */
export interface ExportLeadRow {
  lead_id: string;
  entry_date: IsoDate | null;
  role_domain: string | null;
  experience_band: string | null;
  city: string | null;
  persona_code: PersonaCode | null;
  persona_suggested: PersonaCode | null;
  lead_status: string | null;
  status_bucket: StatusBucket;
  enrolled: boolean;
  prior_customer: boolean;
  todo_state: TodoState;
  promise_due: IsoDate | null;
  followup_on: IsoDate | null;
  last_call_at: IsoTime | null;
  calls: number;
  connected_calls: number;
  owner_name: string | null;
  pod: string | null;
  /** list_leads' ordering key for the run's sort: order by (sort_key, lead_id), both ascending. */
  sort_key: number;
}

/** api.export_leads_page: rows in lead-id order; next_after null when the run is done. */
export interface ExportLeadsPage {
  rows: ExportLeadRow[];
  next_after: string | null;
  sent: number;
  /** the leads counted at the start (only reported: a run may send more, up to cap) */
  planned: number;
  /** the most leads this run sends */
  cap: number;
  /** the run reached its cap while more leads matched: those are not sent */
  more_exist: boolean;
  repeated: boolean;
}

/** api.export_lead_start */
export interface ExportLeadStart {
  export_id: string;
  today: IsoDate;
  generated_at: IsoTime;
}

// ---------------------------------------------------------------------------
// Personas
// ---------------------------------------------------------------------------

/** One app.persona_stat row: its day and its free-form figures. */
export interface PersonaStatRow {
  as_of: IsoDate;
  stats: Record<string, Json>;
}

/**
 * A persona's figures (private.persona_figures). `as_of` and `stats` are the main figure: the
 * newest live row (written by the nightly job) once one exists, else the newest approved row (the
 * earlier analysis's importer). `approved` is the approved row shown under a live figure; it is
 * null when `kind` is "approved" (the main figure is that row) or no import ever ran.
 */
export interface PersonaFigures extends PersonaStatRow {
  kind: "live" | "approved";
  approved: PersonaStatRow | null;
}

export interface PersonaSummary {
  pid: PersonaCode;
  name: string;
  one_liner: string | null;
  portrait: string | null;
  tier: string | null;
  stats: PersonaFigures | null;
  in_scope: { placed: number; provisional: number };
}

export interface PersonasResult {
  today: IsoDate;
  personas: PersonaSummary[];
  groups: { code: PersonaCode; leads: number }[];
}

export interface PersonaPage {
  persona: {
    pid: PersonaCode;
    name: string;
    one_liner: string | null;
    portrait: string | null;
    rule: string | null;
    discovery_questions: string[] | null;
    how_to_sell: string[] | null;
    confirm_by_asking: string | null;
    mix_up_with: PersonaCode | null;
    mix_up_with_name: string | null;
    mix_up_note: string | null;
    tier: string | null;
  };
  stats: PersonaFigures | null;
  approaches_as_of: IsoDate | null;
  approaches: {
    objection_theme: string;
    approach_code: string;
    leads: number;
    enrolled: number;
    rate: number | null;
    rate_low: number | null;
    rate_high: number | null;
    gate_passed: boolean;
    examples: {
      objection_theme: string;
      approach_code: string;
      advisor_reply_summary: string | null;
      advisor_turn: string | null;
      outcome: string | null;
    }[];
  }[];
  snippets: {
    snippet_id: number;
    pid: PersonaCode | null;
    trigger_kind: "pain" | "objection" | "motivation";
    trigger_code: string;
    text: string;
    fact_ids: number[];
    evidence_n: number;
    evidence_enrolled: number;
    version: number;
    approved_at: IsoTime;
  }[];
  facts: { fact_id: number; topic: string; text: string; value: Json; version: number }[];
  in_scope: { placed: number; provisional: number };
}

/** app.taxonomy_label */
export interface TaxonomyLabel {
  code: string;
  kind: "pain" | "motivation" | "gap" | "outcome" | "objection" | "question" | "approach" | "other";
  label: string;
  description: string | null;
  taxonomy_version: string | null;
}

// ---------------------------------------------------------------------------
// Admin and leadership
// ---------------------------------------------------------------------------

export interface Ok {
  ok: true;
}

export interface LeadershipEntry {
  email: string;
  added_by: string | null;
  added_at: IsoTime;
  note: string | null;
}

export interface UnmatchedOwners {
  unmatched: { owner_name_raw: string | null; leads: number }[];
  no_manager: { person_id: number; name: string | null; email: string; leads: number }[];
}

export interface ProgramFact {
  fact_id: number;
  topic: string;
  text: string;
  value: Json;
  valid_from: IsoTime;
  valid_to: IsoTime | null;
  approved_by: string | null;
  approved_at: IsoTime | null;
  version: number;
  state: "draft" | "current" | "scheduled" | "retired";
}

export interface PlaybookSnippet {
  snippet_id: number;
  pid: PersonaCode | null;
  trigger_kind: "pain" | "objection" | "motivation";
  trigger_code: string;
  text: string;
  fact_ids: number[];
  evidence_exchange_ids: string[];
  evidence_n: number;
  evidence_enrolled: number;
  approved_by: string | null;
  approved_at: IsoTime | null;
  version: number;
  active: boolean;
  state: "draft" | "active" | "retired";
}

export type AccessAction =
  | "list"
  | "search"
  | "open_lead"
  | "lead_activity"
  | "call_card"
  | "mark_promise"
  | "export"
  | "signin"
  | "admin";

/** The lead chat's access-log actions (20261213002000). Kept apart from AccessAction because the
 * admin page's label map is keyed by AccessAction; until it labels these, it shows the code. */
export type ChatAccessAction = "chat_ask" | "chat_answer" | "chat_read" | "chat_clear";

/** An ask to load a lead again (20261225003200). */
export type LeadLoadAccessAction = "lead_load";

/** Every action api.admin_access_log accepts as p_action and may return. */
export type AccessLogAction = AccessAction | ChatAccessAction | LeadLoadAccessAction;

export interface AccessLogRow {
  id: number;
  at: IsoTime;
  user_id: string;
  email: string | null;
  name: string | null;
  app_role: string | null;
  /** also one of ChatAccessAction for lead-chat rows */
  action: AccessAction;
  lead_id: string | null;
  filters: Record<string, Json> | null;
  rows_returned: number | null;
}

export interface AppUserRow {
  user_id: string;
  email: string;
  person_id: number | null;
  name: string | null;
  role_at_signin: string | null;
  role_now: string | null;
  resolved_from: string | null;
  resolved_at: IsoTime | null;
  disabled: boolean;
  disabled_at: IsoTime | null;
  created_at: IsoTime;
  last_active_at: IsoTime | null;
}

export interface PersonRow {
  person_id: number;
  name: string | null;
  email: string;
  level: string | null;
  role_hr: string | null;
  role: string | null;
  pod: string | null;
  manager_email: string | null;
  manager_name: string | null;
  is_active: boolean;
  hr_synced_at: IsoTime | null;
  leads: number;
  signed_in: boolean;
  disabled: boolean;
  /** 20261215002200: the person's team for the current source (absent from an older server). */
  team_pod?: string | null;
  team_manager_id?: number | null;
  team_manager_name?: string | null;
  team_from?: "hr" | "mapping" | "hr_fallback" | "none" | null;
  mapped_pod?: string | null;
  map_state?: MapState;
}

export interface WorkDays {
  from: IsoDate;
  to: IsoDate;
  days: { day: IsoDate; is_working_day: boolean; weekday_default: boolean; note: string | null }[];
}

export interface OpsStatus {
  server_time: IsoTime;
  today: IsoDate;
  lanes: {
    lane: "facts" | "analysis" | "housekeeping";
    last_ok_at: IsoTime | null;
    age_minutes: number | null;
    last_status: string | null;
    last_started_at: IsoTime | null;
    last_finished_at: IsoTime | null;
    running: boolean;
  }[];
  runs: {
    run_id: number;
    lane: string;
    started_at: IsoTime;
    finished_at: IsoTime | null;
    status: string;
    rows: Json;
    error: string | null;
    duration_s: number;
  }[];
  sync_state: {
    lane: string;
    source: string;
    watermark: string | null;
    updated_at: IsoTime;
    age_minutes: number;
    detail: Json;
  }[];
  model: {
    paused: boolean;
    paused_until: IsoTime | null;
    health: { last_ok_at: string | null; updated_at: IsoTime; detail: Json } | null;
  };
  queue: {
    by_state: Record<"queued" | "running" | "delayed" | "done" | "failed" | "skipped", number>;
    by_priority_waiting: Record<"1" | "2" | "3", number>;
    oldest_waiting_at: IsoTime | null;
    waiting_over_2h: number;
    done_last_24h: number;
    failed_last_24h: number;
  };
  failed_jobs: {
    call_id: string;
    transcript_id: string | null;
    lead_id: string | null;
    attempts: number;
    last_error: string | null;
    created_at: IsoTime;
    finished_at: IsoTime | null;
  }[];
  transcripts: {
    by_state: Record<string, number>;
    seen_last_24h: number;
    closed_last_24h: { reason: string | null; n: number }[];
  };
  calls: Record<AnalysisState, number>;
  daily: {
    day: IsoDate;
    analysed: number;
    median_minutes: number | null;
    p90_minutes: number | null;
    quote_pass_rate: number | null;
  }[];
}

// ---------------------------------------------------------------------------
// Lead chat (20261213002000): chat_open, chat_ask, chat_poll, chat_clear
// ---------------------------------------------------------------------------

/** Why chat is not available right now (`status.reason`). `role` and `off`: show nothing of chat. */
export type ChatReason =
  | "role"
  | "off"
  | "hours"
  | "closing"
  | "worker_down"
  | "floor"
  | "paused"
  | "unread"
  | "day_cap"
  | "user_day_cap"
  | "one_at_a_time"
  | "busy";

/** private.chat_status: carried by every chat result. Unavailability is a normal answer, never an error. */
export interface ChatStatus {
  available: boolean;
  reason: ChatReason | null;
  /** floor, paused, unread: when chat is back. */
  until: IsoTime | null;
  /** hours, closing, day_cap: when chat opens again. */
  opens_at: IsoTime | null;
  user_left_today: number;
  user_day_max: number;
  /** median wait of today's answers, once there are at least 5 */
  typical_wait_s: number | null;
  /** the lead of the caller's open question (any lead, this one included), while in scope */
  pending_lead_id: string | null;
  /** 20261214002100: answers read the lead's call transcripts (missing from an older database: false) */
  transcripts?: boolean;
}

export type ChatState = "queued" | "running" | "done" | "failed" | "expired" | "refused";
/** fetching and transcripts: 20261214002100 (the first question on a lead fetches its transcripts) */
export type ChatProgress =
  | "queued"
  | "reading"
  | "fetching"
  | "transcripts"
  | "asking"
  | "checking"
  | "finished";

/** Written by the worker with each progress step; every key may be missing. */
export interface ChatProgressDetail {
  calls?: number;
  items?: number;
  promises?: number;
  group_leads?: number | null;
  /** fetching: calls whose transcripts are being fetched */
  tx_missing?: number;
  /** fetching: another question is fetching this lead's transcripts; this one waits */
  waiting?: boolean;
  /** transcripts: calls with a stored transcript, of all calls */
  tx_calls?: number;
  tx_total?: number;
  [key: string]: Json | undefined;
}

/** The kind of a citation as the worker resolved its ref (F, S, C, E, I, P, X, N, G, A). The worker
 * writes `skill_gap` for a skill gap; `gap` is accepted too. */
export type ChatCitationKind =
  | "facts"
  | "story"
  | "call"
  | "earlier_call"
  | "item"
  | "promise"
  | "exchange"
  | "not_enrolled"
  | "skill_gap"
  | "gap"
  | "activity"
  /** a passage of a call transcript (T<call>.<n>); 20261214002100 */
  | "transcript";

export interface ChatCitation {
  ref: string;
  kind: ChatCitationKind | string;
  label: string | null;
  call_id: string | null;
  call_no: number | null;
  call_started_at: IsoTime | null;
  why: string | null;
  /** transcript: the minute of the call where the passage starts */
  minute?: number | null;
}

/** Why an answer did not read the call transcripts (`transcripts.reason`). */
export type ChatTranscriptReason =
  | "off"
  | "budget"
  | "source"
  | "db_full"
  | "user_cap"
  | "busy"
  | "none_stored";

/** Calls left out of an answer, by why (counts only). */
export type ChatTranscriptMissingKey = "not_loaded" | "not_found" | "masking" | "over_cap" | "no_transcript";

/** Whether and how an answer used the lead's call transcripts (counts only, never text). */
export interface ChatTranscriptUse {
  used: boolean;
  /** calls of the lead */
  calls: number;
  calls_stored: number;
  /** calls with at least one passage in the prompt */
  calls_used: number;
  passages: number;
  missing: Partial<Record<ChatTranscriptMissingKey, number>> & { [key: string]: number | undefined };
  reason: ChatTranscriptReason | string | null;
}

export interface ChatGroupBasis {
  kind: "persona_experience_role" | "persona_experience" | "persona_role" | "persona" | "experience_role";
  persona_code: PersonaCode | null;
  best_fit?: boolean;
  experience_band: string | null;
  role_domain: string | null;
  leads: number;
}

export interface ChatWhatWorked {
  text: string;
  basis: ChatGroupBasis | null;
  refs: string[];
  playbook_snippet_ids: number[];
}

/** A checked answer, as the worker stored it. Unknown keys must be ignored. */
export interface ChatAnswer {
  text: string;
  not_in_record: boolean;
  citations: ChatCitation[];
  what_worked: ChatWhatWorked | null;
  next_steps: string[];
  coverage: "full" | "partial" | "none";
  confidence: "high" | "medium" | "low";
  model?: string;
  prompt_version?: string;
  written_at?: IsoTime;
  /** 20261214002100: missing on older answers */
  transcripts?: ChatTranscriptUse;
  [key: string]: unknown;
}

/** One question and its answer, the caller's own. */
export interface ChatTurn {
  request_id: number;
  asked_at: IsoTime;
  /** masked; "[withheld]" when it never got through the full masker */
  question: string;
  state: ChatState;
  progress: ChatProgress;
  progress_at: IsoTime;
  progress_detail: ChatProgressDetail;
  answer: ChatAnswer | null;
  fail_reason: string | null;
  finished_at: IsoTime | null;
  waited_s: number;
}

export interface ChatOpen {
  status: ChatStatus;
  keep_days: number;
  /** newest first, 10 a page */
  turns: ChatTurn[];
  more: boolean;
  /** the caller's open question on this lead */
  pending: ChatTurn | null;
}

export interface ChatAskResult {
  /** null when refused */
  request_id: number | null;
  state: ChatState;
  /** questions queued ahead (while queued) */
  position: number | null;
  status: ChatStatus;
}

export interface ChatPollResult extends ChatTurn {
  position: number | null;
  status: ChatStatus;
}

export interface ChatClearResult {
  ok: true;
  deleted: number;
}

// ---------------------------------------------------------------------------
// Today's call list and the pre-call brief (api.call_list, api.call_list_team, api.lead_brief,
// api.call_list_mark). Coded against the design's contract before the SQL lands; when the
// migration is written, check every key here against it.
// ---------------------------------------------------------------------------

/** The five groups, in the order the list shows them. */
export type CallListGroup = "promise" | "callback" | "signal" | "new" | "cold";

/** Why a lead is on today's list. The app turns code and facts into the sentence (lib/callReasons.ts). */
export type CallReasonCode =
  | "promise_mine_overdue"
  | "promise_mine_today"
  | "promise_theirs_due"
  | "callback_asked"
  | "followup_date"
  | "recontact_date"
  | "ready_to_enrol"
  | "discount_asked"
  | "new_lead"
  | "cold"
  // later, with the analysis change
  | "date_passed"
  | "waiting_due"
  | "batch_near";

/** The few facts a reason sentence needs. Every key may be absent or null. */
export interface CallReasonFacts {
  /** promise text (masked), or what a mentioned date is about */
  what?: string | null;
  /** promise due date */
  due?: IsoDate | null;
  made_by?: "advisor" | "lead" | null;
  /** promise: days overdue; cold: days since the last connected call */
  days?: number | null;
  /** the date the reason is about: callback, CRM follow-up, re-contact, ready to enrol since, entry date, mentioned date */
  on?: IsoDate | null;
  /** dialled today without connecting */
  tried_at?: IsoTime | null;
}

export interface CallListRow {
  rank: number;
  lead_id: string;
  group: CallListGroup;
  reason: CallReasonCode;
  facts: CallReasonFacts;
  persona_code: PersonaCode | null;
  persona_suggested: PersonaCode | null;
  status_bucket: StatusBucket;
  last_connected_at: IsoTime | null;
  owner_person_id: number | null;
}

export interface CallList {
  today: IsoDate;
  /** rows shown before "Show N more" (12) */
  cap: number;
  /** every lead on the list today */
  total: number;
  /** rows in this payload: min(total, cap), or up to 200 with p_all */
  shown: number;
  /** leads that connected today or were ticked "Called" today */
  called_today: number;
  /** when the next facts refresh is planned, if known */
  next_refresh_at: IsoTime | null;
  rows: CallListRow[];
}

export interface CallListArgs {
  /** an advisor in scope (managers and leadership); an advisor may pass only their own */
  p_pa?: number | null;
  /** the rest past the cap, at most 200 rows */
  p_all?: boolean;
}

export interface CallListTeamRow {
  person_id: number;
  name: string | null;
  to_call: number;
  overdue_promises: number;
  buying_signals: number;
  connected_today: number;
  called_today: number;
  /** the reason at the top of this advisor's list; null when nothing is due */
  top: { group: CallListGroup; reason: CallReasonCode; facts: CallReasonFacts; status_bucket: StatusBucket | null } | null;
}

export interface CallListTeam {
  today: IsoDate;
  pod: string | null;
  totals: { to_call: number; overdue_promises: number; buying_signals: number; connected_today: number; called_today: number };
  rows: CallListTeamRow[];
}

export interface LeadBriefLastCall {
  /** start of the latest connected call */
  at: IsoTime;
  duration_ms: number | null;
  /** one-line summary of that call, or of the latest analysed earlier call */
  summary: string | null;
  /** start of the call the summary comes from (differs from `at` when the latest call is not analysed) */
  summary_at: IsoTime | null;
}

export interface LeadBriefPromise {
  made_by: "advisor" | "lead";
  what: string;
  due: IsoDate;
  /** > 0 overdue, 0 due today, < 0 not yet due */
  days_overdue: number;
  /** other open promises on this lead */
  more: number;
}

export interface LeadBriefExpect {
  /** objection theme code (app.taxonomy_label) */
  theme: string;
  label: string | null;
  /** the lead's own words, 90 characters or less, never cut */
  quote: string | null;
  basis: "pushback" | "no_answer" | "not_enrolled" | "most_raised";
}

export interface LeadBriefWorked {
  /** objection theme the line is about */
  theme: string | null;
  /** an active approved playbook line for this persona and theme */
  playbook: string | null;
  /**
   * one advisor reply summary from a similar enrolled lead; the key is absent while the flag
   * brief_peer_replies is off (as seeded); no digits, amounts, dates or links
   */
  summary?: string | null;
  /** counts when there is no playbook line and no summary: `raised` of `enrolled` enrolled leads like this one raised the theme */
  counts: { raised: number; enrolled: number } | null;
}

export interface LeadBrief {
  today: IsoDate;
  lead_id: string;
  persona_code: PersonaCode | null;
  persona_suggested: PersonaCode | null;
  status_bucket: StatusBucket;
  lead_status: string | null;
  /** any call of this lead analysed */
  analysed: boolean;
  last_call: LeadBriefLastCall | null;
  promise: LeadBriefPromise | null;
  /** up to two of the lead's own quotes (pain, motivation), each 90 characters or less */
  words: string[];
  expect: LeadBriefExpect | null;
  worked: LeadBriefWorked;
}

export interface CallListMarkResult {
  ok: true;
  lead_id: string;
  done: boolean;
  day: IsoDate;
  called_today: number;
}

// ---------------------------------------------------------------------------
// Teams and pods (20261215002200): admin_teams, admin_decide_pod, admin_set_team_source,
// admin_apply_teams
// ---------------------------------------------------------------------------

export type TeamSource = "hr" | "pod";
export type MapState = "not_loaded" | "pa_name" | "alias" | "no_row" | "empty_pod" | "conflict" | "ambiguous";
export type PodDecision = "leader" | "no_leader" | "undecided";

export interface TeamPreview {
  to: TeamSource;
  leads_checked: number;
  leads_changing: number;
  leads_gain_manager: number;
  leads_lose_manager: number;
  leads_move: number;
  /** pod mode only */
  leads_pod_changing: number | null;
  people_changing: number;
  managers: {
    person_id: number;
    name: string | null;
    is_active: boolean;
    signed_in: boolean;
    leads_now: number;
    leads_after: number;
    leads_in: number;
    leads_out: number;
  }[];
}

export interface PodTeamRow {
  pod: string;
  pod_key: string;
  in_use: boolean;
  active_members: number;
  owned_leads: number;
  decision: PodDecision;
  leader: { person_id: number; name: string | null; is_active: boolean; role: AppRole | "none" } | null;
  decided_by: string | null;
  decided_at: IsoTime | null;
  proposal: {
    kind: "leader" | "no_leader" | "none";
    person_id: number | null;
    name: string | null;
    note: "configured_no_leader" | "name_in_managers_pod" | "no_candidate" | "several_candidates";
  };
  warnings: ("undecided" | "leader_inactive" | "leader_not_manager")[];
}

export interface AdminTeams {
  team_source: TeamSource;
  mapping: {
    configured: boolean;
    status: "ok" | "held" | "error" | "off";
    reason: string | null;
    read_at: IsoTime | null;
    last_good_at: IsoTime | null;
    spellings: number | null;
    with_pod: number | null;
    empty: number | null;
    conflicts: number | null;
    labels: number | null;
  };
  people: {
    active: number;
    placed_by_pa_name: number;
    placed_by_alias: number;
    no_row: number;
    empty_pod: number;
    conflict: number;
    ambiguous: number;
    not_loaded: number;
    pod_differs_from_hr: number;
  };
  pods: PodTeamRow[];
  unmapped_people: { person_id: number; name: string | null; map_state: MapState; hr_pod: string | null }[];
  unmatched_spellings: { pa_name: string; pod: string | null; match_state: "none" | "ambiguous" }[];
  warnings: {
    pods_undecided: number;
    leaders_inactive: number;
    leaders_not_manager: number;
    people_unplaced: number;
    spellings_ambiguous: number;
    /** leads whose manager differs from their team: 0 unless an apply is under way */
    out_of_step: number;
    mapping_held: boolean;
  };
  /** an admin apply under way: the Admin page continues it until remaining is 0 */
  apply: { pending: boolean; since: IsoTime | null; remaining: number };
  /** towards the other source */
  preview: TeamPreview;
}

export interface TeamsApplied {
  ok: true;
  team_source: TeamSource;
  people_changed: number;
  applied: number;
  remaining: number;
}

export interface DecidePodResult extends TeamsApplied {
  pod: string;
  decision: PodDecision;
  person_id: number | null;
  leads_changed: number;
}

export interface SetTeamSourceResult extends TeamsApplied {
  changed: boolean;
  from: TeamSource;
  source: TeamSource;
  leads_changing: number;
}

// ---------------------------------------------------------------------------
// Load this lead (20261225003200): lead_load_status, lead_load_ask, lead_load_poll
// ---------------------------------------------------------------------------

/** Why loading is not offered or not open (`status.reason`). role and off: no offer at all. hours and
 * worker_down still accept an ask (it loads later). */
export type LeadLoadReason = "role" | "off" | "limit" | "user_day_cap" | "busy" | "hours" | "worker_down";

/** private.lead_load_status: never depends on the lead id. */
export interface LeadLoadStatus {
  available: boolean;
  reason: LeadLoadReason | null;
  /** limit, user_day_cap: tomorrow's start; hours: the next start */
  opens_at: IsoTime | null;
}

export interface LeadLoadAskResult {
  request_id: number | null;
  /** ready: the lead is stored and the caller may open it (no request); refused: see status.reason */
  state: "queued" | "ready" | "refused";
  status: LeadLoadStatus;
}

/** The analysis a loaded lead got back; null when the request had none to report. */
export type LeadLoadAnalysis = "restored" | "partial" | "restoring" | "none";

export type LeadLoadState =
  | "loading"
  | "slow"
  | "asleep"
  | "paused"
  | "limit"
  | "ready"
  | "not_available"
  | "failed"
  | "expired";

/** One request as its asker sees it: never its lead, reason or scope. */
export interface LeadLoadPollResult {
  state: LeadLoadState;
  /** ready only */
  analysis?: LeadLoadAnalysis | null;
  /** asleep and limit: when loading opens */
  opens_at?: IsoTime | null;
}
