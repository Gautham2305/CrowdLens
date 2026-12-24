/** Optional evidence and intelligence projections on existing run and agent endpoints. */

export interface GroundedApplicationClaim {
  dimension: "function" | "navigation" | "interaction" | "accessibility" | "constraint";
  statement: string;
  state_id: string;
  quote: string;
}

export interface ApplicationIntelligenceProjection {
  mode: "observed" | "sonnet" | "opus";
  coverage: "single_state" | "multi_state";
  observed_states: number;
  authentication_boundary: "observed_auth_controls" | "not_established";
  visual_reasoning_needed: boolean;
  advisory_status: "disabled" | "unavailable" | "rejected" | "accepted";
  advisory_model?: string | null;
  advisory_latency_ms?: number | null;
  advisory_cost_usd?: number | null;
  grounded_claims?: GroundedApplicationClaim[];
  rejected_claim_count?: number;
  persona_assignments?: Array<{
    slot: number;
    objective_id: string;
    complexity: "simple" | "moderate" | "complex";
    role: string;
    motivation: string;
  }>;
}

export interface AdaptiveMissionProjection {
  objective_id?: string | null;
  objective_kind?: "navigation" | "exploration" | null;
  user_motivation?: string | null;
  user_role?: string | null;
  product_familiarity?: "first_visit" | "occasional" | "familiar" | null;
  journey_complexity?: "simple" | "moderate" | "complex" | "exploratory" | null;
}

export type RunManifestScope = "complete" | "partial" | null;

export interface PlannerIssueProjection {
  step: number;
  schema: string;
  issues: Array<{ field: string; type: string; expected?: string; received?: string }>;
  run_id?: string;
  session_id?: string;
  persona_id?: string;
  observation_id?: string;
  correlation?: { model?: string; attempt_id?: string; provider_request_id?: string; stop_reason?: string };
}

export type FindingEvidenceStatus =
  | "human_verified"
  | "browser_reproduced"
  | "measurement"
  | "automated_accessibility_check"
  | "persona_observation"
  | "needs_review";
