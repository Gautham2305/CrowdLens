import { words } from "@/lib/format";

type Tone = "neutral" | "good" | "warn" | "bad" | "info";

const STATUS: Record<string, { label: string; tone: Tone; finished: boolean }> = {
  queued: { label: "Waiting for a worker", tone: "neutral", finished: false },
  running: { label: "Running", tone: "info", finished: false },
  completed: { label: "Completed", tone: "good", finished: true },
  cancelled: { label: "Cancelled", tone: "neutral", finished: true },
  failed: { label: "Failed", tone: "bad", finished: true },
};
export const runStatus = (status: string) => STATUS[status] ?? { label: status, tone: "neutral" as Tone, finished: false };

const MODES: Record<string, string> = { observe: "Read only", standard: "Standard", sandbox: "Sandbox", load: "Sandbox with load" };
export const modeName = (mode: string) => MODES[mode] ?? mode;

export const ENGINES: Record<string, string> = {
  functional: "Function", usability: "Usability", accessibility: "Accessibility", responsive: "Responsive layout",
  cross_browser: "Other browsers", performance: "Performance", payments: "Pricing and checkout", load: "Load", security_hygiene: "Security hygiene",
};
export const ABOUT_ENGINE: Record<string, string> = {
  functional: "Errors, dead links and controls that do nothing",
  usability: "Where personas hesitate, get lost or give up",
  accessibility: "Keyboard use, names, contrast and focus",
  responsive: "Layout on phones, tablets and wide screens",
  cross_browser: "Differences in Firefox and Safari's engine",
  performance: "Loading and response times in our lab",
  payments: "Prices that disagree. Checkout only on a sandbox",
  load: "Many visitors at once. Only with your permission",
  security_hygiene: "Exposed data, unsafe links and settings",
};
export const engineName = (engine: string) => ENGINES[engine] ?? engine.replace(/_/g, " ");

export interface LoadTestEntry {
  id: string;
  target_vus: number;
  status: string;
  k6_script_text: string;
  metrics: { total_requests?: number; p95_ms?: number; fail_rate?: number; ux_probe_latencies_ms?: number[]; aborted_reason?: string | null };
}

export interface Vital {
  url: string; profile?: string; interaction?: string; samples?: number;
  ttfb?: number | null; fcp?: number | null; lcp?: number | null; cls?: number | null; blocking_ms?: number | null; inp?: number | null; route_ms?: number | null;
}

export interface RunDetail {
  id: string;
  project_id: string;
  environment_id: string;
  status: string;
  mode: string;
  agent_count: number;
  created_at?: string;
  completed_at?: string | null;
  credits_reserved: number;
  credits_settled: number;
  contract_version?: number;
  evidence_expired_at?: string | null;
  manifest_verified: boolean;
  manifest_status: string;
  manifest_scope?: "complete" | "partial" | null;
  limitations?: string[];
  app_brief?: { application_name?: string; purpose?: string; summary?: string } | null;
  coverage_map?: Array<{ engine: string; status: string; reason: string | null }>;
  load_tests?: LoadTestEntry[];
  personas?: Array<{
    id: string; name: string; mission?: { title?: string; goal_description?: string };
    behavioral_profile?: { input_modality?: string; reading_mode?: string; device?: { name?: string }; vision?: { mode?: string } };
  }>;
  sessions?: Array<{
    id: string; persona_id: string; status: string; outcome: string | null; outcome_verified: boolean; frustration_score: number;
    step_count: number; abandonment_cause: string | null;
    termination?: string | null; ended_at?: { url: string; headings: string[] } | null;
  }>;
  findings_total?: number;
  summary?: {
    /** Written for the customer. Only a failed run has one. */
    stopped_reason?: string | null;
    signed_in_as?: string | null;
    finding_counts?: { total: number | null };
    finding_verification?: Record<string, number | null>;
    journey_analytics?: {
      total_sessions?: number; completed_verified?: number; abandoned_count?: number; avg_path_efficiency?: number | null; path_efficiency_sample?: number;
      avg_modeled_human_ms?: number; step_funnel?: Array<{ step: number; reached: number; frustrated: number }>; abandon_hotspots?: Array<{ url: string; count: number }>;
    };
    cohort?: { seats: number; tested_seats: number; untested_seats: number; terminations: Record<string, number> };
    persona_coverage?: { uncovered?: string[]; distinct_goals?: number; multi_step_workflows?: number };
    performance_meta?: {
      lab_vitals?: Vital[]; limitations?: Array<{ url: string; profile: string; reason: string }>; documents_not_measured?: number;
      lighthouse?: Array<{ url?: string; scores?: Record<string, number | null | undefined> }> | null;
      field_crux?: { available?: boolean; data?: { record?: { metrics?: Record<string, { percentiles?: { p75?: number | string } }> } } | null };
    };
    regression_diff?: { new_count?: number; resolved_count?: number; persistent_count?: number };
  } | null;
}

/** The visitor met something. Every other ending says more about our limits than about the site. */
const STOPPED = new Set(["no_progress", "patience_exhausted", "gave_up", "unverified_finish"]);

/** Why a persona stopped, in the words of a visitor. */
export const TERMINATIONS: Record<string, string> = {
  goal_verified: "Reached the goal", exploration_finished: "Finished looking around", unverified_finish: "Said it was done, but nothing proved it",
  step_limit: "Ran out of steps", no_progress: "Got stuck", patience_exhausted: "Lost patience", gave_up: "Gave up",
  read_only_boundary: "The goal needs a change that reading does not allow", bot_challenge: "Met a robot check", start_state_changed: "The start page had changed",
  entry_unreachable: "Could not open the site", invalid_model_response: "Our model gave no usable answer", allowance_exhausted: "Our limit for this run was reached",
  browser_unavailable: "Our browser failed", no_objective: "No fitting goal was found", interrupted: "Interrupted on our side", cancelled: "Cancelled",
};

/** One finished visit as a lane of the crowd board. */
export function visitResult(session: NonNullable<RunDetail["sessions"]>[number]): { state: "reached" | "stopped" | "ended"; result: string; place: string | null } {
  const ending = session.termination ?? "";
  return {
    state: session.outcome_verified ? "reached" : STOPPED.has(ending) || (!ending && session.status === "abandoned") ? "stopped" : "ended",
    result: session.outcome_verified ? TERMINATIONS.goal_verified : TERMINATIONS[ending] ?? words(session.status),
    place: session.ended_at ? session.ended_at.headings[0] || session.ended_at.url : null,
  };
}
