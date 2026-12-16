/**
 * One function per api database function, named exactly as in SQL, taking the SQL argument
 * names (p_...). To add or change one: adjust the type in types.ts, then add or edit one line
 * here. Functions that change data pass { write: true } so they are refused while writes are
 * paused.
 */
import { apiClient, type CallOptions } from "./client";
import type {
  AccessLogAction,
  AccessLogRow,
  AppUserRow,
  AdminTeams,
  CallCard,
  DataFreshness,
  DecidePodResult,
  ExportLeadsPage,
  ExportLeadsStart,
  ExportLeadStart,
  HomeBreakdown,
  HomeCounts,
  IsoDate,
  Json,
  LeadFilterOptions,
  LeadFilters,
  LeadSort,
  LeadershipEntry,
  ListLeadsArgs,
  ListLeadsResult,
  MarkPromiseResult,
  Me,
  OpenLead,
  OpsStatus,
  Paged,
  ActivityRow,
  ChatAskResult,
  ChatClearResult,
  ChatOpen,
  ChatPollResult,
  LeadLoadAskResult,
  LeadLoadPollResult,
  LeadLoadStatus,
  PersonaPage,
  PersonasResult,
  PersonRow,
  PlaybookSnippet,
  ProgramFact,
  RecentCallRow,
  SearchRow,
  SetTeamSourceResult,
  TaxonomyLabel,
  TeamsApplied,
  TeamSource,
  UnmatchedOwners,
  WorkDays,
} from "./types";
import type { CallList, CallListArgs, CallListMarkResult, CallListTeam, LeadBrief } from "./types";

const call = <T>(fn: string, args: object = {}, opts?: CallOptions) => apiClient().rpc<T>(fn, args, opts);
const write = <T>(fn: string, args: object, opts?: CallOptions) => apiClient().rpc<T>(fn, args, { ...opts, write: true });

export const api = {
  // ---- every role (20261202000400, 20261203000700) ----
  me: (o?: CallOptions) => call<Me>("me", {}, o),
  data_freshness: (o?: CallOptions) => call<DataFreshness>("data_freshness", {}, o),
  home_counts: (o?: CallOptions) => call<HomeCounts>("home_counts", {}, o),
  home_breakdown: (o?: CallOptions) => call<HomeBreakdown>("home_breakdown", {}, o),
  lead_filter_options: (a: { p_pod?: string | null } = {}, o?: CallOptions) =>
    call<LeadFilterOptions>("lead_filter_options", a, o),
  list_leads: (a: ListLeadsArgs = {}, o?: CallOptions) => call<ListLeadsResult>("list_leads", a, o),
  search_leads: (a: { p_q: string; p_cursor?: string | null }, o?: CallOptions) =>
    call<Paged<SearchRow>>("search_leads", a, o),
  open_lead: (a: { p_lead_id: string }, o?: CallOptions) => call<OpenLead>("open_lead", a, o),
  lead_activity: (a: { p_lead_id: string; p_cursor?: string | null }, o?: CallOptions) =>
    call<Paged<ActivityRow>>("lead_activity", a, o),
  recent_calls: (a: { p_cursor?: string | null } = {}, o?: CallOptions) =>
    call<Paged<RecentCallRow>>("recent_calls", a, o),
  call_card: (a: { p_call_id: string }, o?: CallOptions) => call<CallCard>("call_card", a, o),
  mark_promise: (a: { p_lead_id: string; p_promise_key: string; p_mark: "sent" | "not_needed" }, o?: CallOptions) =>
    write<MarkPromiseResult>("mark_promise", a, o),
  personas: (o?: CallOptions) => call<PersonasResult>("personas", {}, o),
  persona_page: (a: { p_pid: string }, o?: CallOptions) => call<PersonaPage>("persona_page", a, o),

  // ---- export to Excel (20261219002600); reads, so not refused while writes are paused ----
  export_leads_start: (a: { p_filters?: LeadFilters; p_sort?: LeadSort }, o?: CallOptions) =>
    call<ExportLeadsStart>("export_leads_start", a, o),
  export_leads_page: (a: { p_export_id: string; p_after?: string | null }, o?: CallOptions) =>
    call<ExportLeadsPage>("export_leads_page", a, o),
  export_lead_start: (a: { p_lead_id: string }, o?: CallOptions) => call<ExportLeadStart>("export_lead_start", a, o),

  // ---- lead chat (20261213002000); the caller's own thread only ----
  chat_open: (a: { p_lead_id: string; p_before?: number | null }, o?: CallOptions) =>
    call<ChatOpen>("chat_open", a, o),
  chat_ask: (a: { p_lead_id: string; p_question: string; p_client_key: string }, o?: CallOptions) =>
    write<ChatAskResult>("chat_ask", a, o),
  chat_poll: (a: { p_request_id: number }, o?: CallOptions) => call<ChatPollResult>("chat_poll", a, o),
  chat_clear: (a: { p_lead_id: string }, o?: CallOptions) => write<ChatClearResult>("chat_clear", a, o),

  // ---- load this lead (20261225003200); the caller's own requests only ----
  lead_load_status: (o?: CallOptions) => call<LeadLoadStatus>("lead_load_status", {}, o),
  lead_load_ask: (a: { p_lead_id: string; p_client_key: string }, o?: CallOptions) =>
    write<LeadLoadAskResult>("lead_load_ask", a, o),
  lead_load_poll: (a: { p_request_id: number }, o?: CallOptions) => call<LeadLoadPollResult>("lead_load_poll", a, o),

  // ---- admin and leadership (20261202000500, 20261203000700) ----
  admin_list_leadership: (o?: CallOptions) => call<LeadershipEntry[]>("admin_list_leadership", {}, o),
  admin_add_leadership: (a: { p_email: string; p_note?: string | null }, o?: CallOptions) =>
    write<{ ok: true; email: string }>("admin_add_leadership", a, o),
  admin_remove_leadership: (a: { p_email: string }, o?: CallOptions) =>
    write<{ ok: true; email: string }>("admin_remove_leadership", a, o),
  admin_set_user_disabled: (a: { p_email: string; p_disabled: boolean }, o?: CallOptions) =>
    write<{ ok: true; email: string; disabled: boolean }>("admin_set_user_disabled", a, o),
  admin_unmatched_owners: (o?: CallOptions) => call<UnmatchedOwners>("admin_unmatched_owners", {}, o),
  admin_add_owner_alias: (a: { p_alias: string; p_person_id: number }, o?: CallOptions) =>
    write<{ ok: true; alias: string; person_id: number }>("admin_add_owner_alias", a, o),
  admin_set_work_day: (a: { p_day: IsoDate; p_is_working: boolean; p_note?: string | null }, o?: CallOptions) =>
    write<{ ok: true; day: IsoDate; is_working: boolean }>("admin_set_work_day", a, o),
  admin_list_program_facts: (a: { p_topic?: string | null; p_include_retired?: boolean } = {}, o?: CallOptions) =>
    call<ProgramFact[]>("admin_list_program_facts", a, o),
  admin_save_program_fact: (
    a: { p_topic: string; p_text: string; p_value?: Json; p_fact_id?: number | null },
    o?: CallOptions,
  ) => write<{ ok: true; fact_id: number; topic: string; version: number; state: "draft" }>("admin_save_program_fact", a, o),
  admin_set_program_fact_state: (a: { p_fact_id: number; p_action: "approve" | "retire" | "delete" }, o?: CallOptions) =>
    write<{ ok: true; fact_id: number; state: string; retired_previous: number }>("admin_set_program_fact_state", a, o),
  admin_list_playbook_snippets: (a: { p_pid?: string | null; p_include_retired?: boolean } = {}, o?: CallOptions) =>
    call<PlaybookSnippet[]>("admin_list_playbook_snippets", a, o),
  admin_save_playbook_snippet: (
    a: {
      p_pid: string | null;
      p_trigger_kind: "pain" | "objection" | "motivation";
      p_trigger_code: string;
      p_text: string;
      p_fact_ids?: number[];
      p_evidence_exchange_ids?: string[];
      p_snippet_id?: number | null;
    },
    o?: CallOptions,
  ) =>
    write<{ ok: true; snippet_id: number; version: number; state: "draft"; evidence_n: number; evidence_enrolled: number }>(
      "admin_save_playbook_snippet",
      a,
      o,
    ),
  admin_set_playbook_snippet_state: (
    a: { p_snippet_id: number; p_action: "approve" | "retire" | "delete" },
    o?: CallOptions,
  ) =>
    write<{ ok: true; snippet_id: number; state: string; deactivated_previous: number }>(
      "admin_set_playbook_snippet_state",
      a,
      o,
    ),
  admin_access_log: (
    a: {
      p_email?: string | null;
      p_from?: IsoDate | null;
      p_to?: IsoDate | null;
      p_action?: AccessLogAction | null;
      p_cursor?: string | null;
      p_size?: number;
    } = {},
    o?: CallOptions,
  ) => call<Paged<AccessLogRow>>("admin_access_log", a, o),
  admin_list_users: (a: { p_q?: string | null; p_cursor?: string | null } = {}, o?: CallOptions) =>
    call<Paged<AppUserRow>>("admin_list_users", a, o),
  admin_list_people: (a: { p_q?: string | null; p_cursor?: string | null } = {}, o?: CallOptions) =>
    call<Paged<PersonRow>>("admin_list_people", a, o),
  admin_list_work_days: (a: { p_from?: IsoDate | null; p_to?: IsoDate | null } = {}, o?: CallOptions) =>
    call<WorkDays>("admin_list_work_days", a, o),
  admin_ops_status: (o?: CallOptions) => call<OpsStatus>("admin_ops_status", {}, o),
  admin_resume_queue: (o?: CallOptions) =>
    write<{ ok: true; was_paused_until: Json; released: number }>("admin_resume_queue", {}, o),

  // ---- today's call list and the pre-call brief ----
  call_list: (a: CallListArgs = {}, o?: CallOptions) => call<CallList>("call_list", a, o),
  call_list_team: (a: { p_pod?: string | null } = {}, o?: CallOptions) => call<CallListTeam>("call_list_team", a, o),
  lead_brief: (a: { p_lead_id: string }, o?: CallOptions) => call<LeadBrief>("lead_brief", a, o),
  call_list_mark: (a: { p_lead_id: string; p_done: boolean }, o?: CallOptions) =>
    write<CallListMarkResult>("call_list_mark", a, o),
  // ---- teams and pods (20261215002200), admin only ----
  admin_teams: (o?: CallOptions) => call<AdminTeams>("admin_teams", {}, o),
  admin_decide_pod: (a: { p_pod: string; p_decision: "leader" | "no_leader" | "undecided"; p_person_id?: number | null }, o?: CallOptions) =>
    write<DecidePodResult>("admin_decide_pod", a, o),
  admin_set_team_source: (a: { p_source: TeamSource; p_expect_leads: number; p_batch?: number }, o?: CallOptions) =>
    write<SetTeamSourceResult>("admin_set_team_source", a, o),
  admin_apply_teams: (a: { p_batch?: number } = {}, o?: CallOptions) => write<TeamsApplied>("admin_apply_teams", a, o),
} as const;

/** Reference tables in schema app (select only). */
export const reference = {
  taxonomy_labels: (o?: CallOptions) =>
    apiClient().select<TaxonomyLabel>("taxonomy_label", "select=code,kind,label,description,taxonomy_version", o),
} as const;

export type ApiFunctionName = keyof typeof api;
