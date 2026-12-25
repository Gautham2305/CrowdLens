-- Schema of the release at revision 016, as that release created it. Used to prove that an upgrade equals a fresh installation.
SET check_function_bodies = false;
CREATE FUNCTION public.cl_authority_event(p_session uuid, p_env uuid, p_statement text) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
    BEGIN
      INSERT INTO public.audit_logs(id, org_id, user_id, action, resource_type, resource_id, details_json)
      SELECT gen_random_uuid(), e.org_id, s.user_id,
         CASE WHEN p_statement IS NULL THEN 'environment.revoked' ELSE 'environment.sandbox_attested' END,
         'environment', e.id::text, jsonb_build_object('statement', left(p_statement, 2048))
      FROM public.environments e
      JOIN public.user_sessions s ON s.active_org_id = e.org_id
      JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = e.org_id
      WHERE s.id = p_session AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
        AND e.id = p_env AND e.org_id = current_setting('app.current_org_id')::uuid
        AND m.role IN ('owner','admin');
      IF NOT FOUND THEN RAISE EXCEPTION 'Authority event denied'; END IF;
    END $$;
CREATE FUNCTION public.cl_can_commit(tenant uuid, amount bigint, global_limit bigint, local_limit bigint) RETURNS boolean
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'pg_catalog'
    AS $$
      WITH active AS (
        SELECT id,org_id,inference_ceiling_micros FROM public.runs
        WHERE status IN ('queued','running') AND inference_ceiling_micros > 0
      ), costs AS (
        SELECT org_id,inference_ceiling_micros AS micros FROM active
        UNION ALL
        SELECT org_id,cost_usd * 1000000 FROM public.llm_spend_ledger l
        WHERE created_at >= date_trunc('month',statement_timestamp(),'UTC')
          AND NOT EXISTS (SELECT FROM active WHERE id=l.run_id)
        UNION ALL
        SELECT org_id,reserved_micros FROM public.llm_spend_attempts t
        WHERE status IN ('reserved','ambiguous')
          AND NOT EXISTS (SELECT FROM active WHERE id=t.run_id)
      )
      SELECT tenant = nullif(current_setting('app.current_org_id', true),'')::uuid
        AND amount > 0 AND coalesce(sum(micros),0)+amount <= global_limit
        AND coalesce(sum(micros) FILTER (WHERE org_id=tenant),0)+amount <= local_limit
      FROM costs
    $$;
CREATE FUNCTION public.cl_checkout(sid uuid, digest text, checkout text, plan text, slug text) RETURNS boolean
    LANGUAGE sql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $_$
      WITH written AS (
        INSERT INTO public.billing_checkout_intents
          (nonce_digest,org_id,user_id,checkout_id,plan_id,plan_slug,expires_at)
        SELECT digest, s.active_org_id, s.user_id, checkout, plan, slug, statement_timestamp()+interval '24 hours'
        FROM public.user_sessions s
        JOIN public.memberships m ON m.user_id=s.user_id AND m.org_id=s.active_org_id
        JOIN public.users u ON u.id=s.user_id AND u.is_active
        WHERE s.id=sid AND s.revoked_at IS NULL AND s.expires_at>statement_timestamp()
          AND s.active_org_id=nullif(current_setting('app.current_org_id',true),'')::uuid
          AND m.role IN ('owner','admin') AND digest ~ '^[0-9a-f]{64}$'
          AND length(checkout)>0 AND length(plan)>0 AND length(slug)>0
        RETURNING 1
      ) SELECT EXISTS(SELECT FROM written)
    $_$;
CREATE FUNCTION public.cl_logout(p_hash text, p_all boolean) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
    DECLARE principal uuid;
    BEGIN
      SELECT user_id INTO principal FROM public.cl_session(p_hash);
      IF principal IS NOT NULL THEN
        UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
          WHERE user_id = principal AND revoked_at IS NULL AND (p_all OR token_hash = p_hash);
      END IF;
    END $$;
CREATE FUNCTION public.cl_revoke_previous_grants() RETURNS trigger
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
    BEGIN
      IF TG_TABLE_NAME = 'memberships' THEN
        UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
          WHERE user_id = OLD.user_id AND active_org_id = OLD.org_id AND revoked_at IS NULL;
      ELSE
        UPDATE public.user_sessions SET revoked_at = CURRENT_TIMESTAMP
          WHERE user_id = OLD.id AND revoked_at IS NULL;
      END IF;
      RETURN NULL;
    END $$;
CREATE FUNCTION public.cl_session(p_hash text) RETURNS TABLE(session_id uuid, user_id uuid, org_id uuid, member_role text, email text, display_name text, avatar text, platform_role text)
    LANGUAGE plpgsql SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
    BEGIN
        UPDATE public.user_sessions s SET updated_at = CURRENT_TIMESTAMP
         WHERE s.token_hash = p_hash AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
           AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
           AND s.updated_at < CURRENT_TIMESTAMP - interval '1 minute';
        RETURN QUERY SELECT s.id, u.id, m.org_id, m.role::text, u.email::text, u.name::text,
                            u.avatar_url::text, u.role::text
            FROM public.user_sessions s
            JOIN public.users u ON u.id = s.user_id AND u.is_active
            JOIN public.memberships m ON m.org_id = s.active_org_id AND m.user_id = u.id
            WHERE s.token_hash = p_hash AND s.revoked_at IS NULL AND s.expires_at > CURRENT_TIMESTAMP
              AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
              AND m.role IN ('owner','admin','member');
    END $$;
CREATE FUNCTION public.cl_stream_active(p_session uuid, p_actor uuid) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER
    SET search_path TO 'pg_catalog', 'pg_temp'
    AS $$
      SELECT EXISTS(
        SELECT 1 FROM public.user_sessions s
        JOIN public.users u ON u.id = s.user_id AND u.is_active
        JOIN public.memberships m ON m.user_id = s.user_id AND m.org_id = s.active_org_id
        WHERE s.id = p_session AND s.user_id = p_actor AND s.revoked_at IS NULL
          AND s.active_org_id = NULLIF(current_setting('app.current_org_id', true), '')::uuid
          AND s.expires_at > CURRENT_TIMESTAMP AND s.updated_at > CURRENT_TIMESTAMP - interval '8 hours'
          AND m.role IN ('owner','admin','member')
      )
    $$;
CREATE TABLE public.agent_sessions (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    persona_id uuid NOT NULL,
    status character varying(32) NOT NULL,
    outcome text,
    outcome_verified boolean NOT NULL,
    frustration_score double precision NOT NULL,
    modeled_human_ms integer NOT NULL,
    measured_latency_ms integer NOT NULL,
    step_count integer NOT NULL,
    in_flight_mutation boolean NOT NULL,
    checkpoint_storage_state_key text,
    trace_artifact_sha256 character varying(64),
    har_artifact_sha256 character varying(64),
    video_artifact_sha256 character varying(64),
    memory_json jsonb NOT NULL,
    abandonment_cause text,
    cost_usd numeric(10,5) NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.agent_sessions FORCE ROW LEVEL SECURITY;
CREATE TABLE public.agent_steps (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    session_id uuid NOT NULL,
    step_index integer NOT NULL,
    state_signature character varying(64) NOT NULL,
    url text NOT NULL,
    action_type character varying(48) NOT NULL,
    action_payload_json jsonb NOT NULL,
    locator_bundle_json jsonb NOT NULL,
    policy_decision_json jsonb NOT NULL,
    think_aloud text,
    frustration_after double precision NOT NULL,
    klm_ms integer NOT NULL,
    page_latency_ms integer NOT NULL,
    is_mutating boolean NOT NULL,
    screenshot_sha256 character varying(64),
    som_screenshot_sha256 character varying(64),
    detectors_triggered jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.agent_steps FORCE ROW LEVEL SECURITY;
CREATE TABLE public.alembic_version (
    version_num character varying(32) NOT NULL
);
CREATE TABLE public.app_models (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    version integer NOT NULL,
    brief_json jsonb NOT NULL,
    graph_json jsonb NOT NULL,
    fingerprint_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.app_models FORCE ROW LEVEL SECURITY;
CREATE TABLE public.artifacts (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    sha256 character varying(64) NOT NULL,
    kind character varying(48) NOT NULL,
    content_type character varying(120) NOT NULL,
    byte_size integer NOT NULL,
    storage_key text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.artifacts FORCE ROW LEVEL SECURITY;
CREATE TABLE public.audit_logs (
    id uuid NOT NULL,
    org_id uuid,
    user_id uuid,
    action character varying(120) NOT NULL,
    resource_type character varying(64) NOT NULL,
    resource_id character varying(128),
    details_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE public.billing_checkout_intents (
    nonce_digest character varying(64) NOT NULL,
    org_id uuid NOT NULL,
    user_id uuid NOT NULL,
    checkout_id character varying(128) NOT NULL,
    plan_id character varying(128) NOT NULL,
    plan_slug character varying(64) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    used_payment_id character varying(128)
);
CREATE TABLE public.billing_dispute_holds (
    case_digest character varying(64) NOT NULL,
    org_id uuid NOT NULL,
    payment_id character varying(128) NOT NULL,
    membership_id character varying(128) NOT NULL,
    status text NOT NULL,
    opened_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    resolved_at timestamp with time zone,
    CONSTRAINT billing_dispute_holds_check CHECK (((status = 'open'::text) = (resolved_at IS NULL))),
    CONSTRAINT billing_dispute_holds_status_check CHECK ((status = ANY (ARRAY['open'::text, 'lost'::text, 'won'::text])))
);
ALTER TABLE ONLY public.billing_dispute_holds FORCE ROW LEVEL SECURITY;
CREATE TABLE public.billing_webhook_events (
    webhook_id character varying(160) NOT NULL,
    provider character varying(32) NOT NULL,
    event_type character varying(120) NOT NULL,
    payment_id character varying(128),
    org_id uuid,
    payload_hash character varying(64) NOT NULL,
    membership_digest character varying(64),
    transition_json jsonb,
    status character varying(32) NOT NULL,
    error_detail text,
    received_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE public.coverage_items (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    engine character varying(48) NOT NULL,
    status character varying(48) NOT NULL,
    reason text NOT NULL,
    details_json jsonb NOT NULL
);
ALTER TABLE ONLY public.coverage_items FORCE ROW LEVEL SECURITY;
CREATE TABLE public.credential_sets (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    alias character varying(64) NOT NULL,
    login_url text,
    username_ciphertext text NOT NULL,
    password_ciphertext text NOT NULL,
    extra_fields_ciphertext text,
    auth_context_hash character varying(64) NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.credential_sets FORCE ROW LEVEL SECURITY;
CREATE TABLE public.credit_ledger_entries (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid,
    entry_type character varying(48) NOT NULL,
    delta integer NOT NULL,
    balance_after integer NOT NULL,
    reference_id character varying(128),
    description text NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.credit_ledger_entries FORCE ROW LEVEL SECURITY;
CREATE TABLE public.domain_verifications (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    method character varying(32) NOT NULL,
    token character varying(128) NOT NULL,
    target_host character varying(255) NOT NULL,
    status character varying(32) NOT NULL,
    verified_at timestamp with time zone,
    last_error text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.domain_verifications FORCE ROW LEVEL SECURITY;
CREATE TABLE public.durable_jobs (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid,
    job_type character varying(64) NOT NULL,
    payload_json jsonb NOT NULL,
    status character varying(32) NOT NULL,
    attempts integer NOT NULL,
    max_attempts integer NOT NULL,
    locked_by character varying(120),
    lease_expires_at timestamp with time zone,
    heartbeat_at timestamp with time zone,
    available_at timestamp with time zone NOT NULL,
    last_error text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.durable_jobs FORCE ROW LEVEL SECURITY;
CREATE TABLE public.environments (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    name character varying(100) NOT NULL,
    base_url text NOT NULL,
    origin_host character varying(255) NOT NULL,
    mode character varying(32) NOT NULL,
    is_verified boolean NOT NULL,
    is_sandbox_attested boolean NOT NULL,
    sandbox_attestation_at timestamp with time zone,
    allowed_third_party_origins jsonb NOT NULL,
    observe_read_paths jsonb DEFAULT '[]'::jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT observe_reads_array CHECK ((jsonb_typeof(observe_read_paths) = 'array'::text))
);
ALTER TABLE ONLY public.environments FORCE ROW LEVEL SECURITY;
CREATE TABLE public.finding_clusters (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    signature character varying(128) NOT NULL,
    category character varying(48) NOT NULL,
    title character varying(300) NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.finding_clusters FORCE ROW LEVEL SECURITY;
CREATE TABLE public.findings (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    cluster_id uuid NOT NULL,
    category character varying(48) NOT NULL,
    engine character varying(48) NOT NULL,
    title character varying(300) NOT NULL,
    summary text NOT NULL,
    provenance character varying(48) NOT NULL,
    severity character varying(24) NOT NULL,
    severity_breakdown_json jsonb NOT NULL,
    confidence double precision NOT NULL,
    reproduction_json jsonb,
    evidence_refs_json jsonb NOT NULL,
    metrics_json jsonb NOT NULL,
    affected_json jsonb NOT NULL,
    standards_json jsonb NOT NULL,
    recommendation_json jsonb NOT NULL,
    status character varying(32) NOT NULL,
    regression_state character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.findings FORCE ROW LEVEL SECURITY;
CREATE TABLE public.human_companion_tasks (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    share_token character varying(96) NOT NULL,
    task_title character varying(240) NOT NULL,
    task_instructions text NOT NULL,
    submissions_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.human_companion_tasks FORCE ROW LEVEL SECURITY;
CREATE TABLE public.llm_spend_attempts (
    persona_id uuid,
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    model character varying(80) NOT NULL,
    bucket character varying(32) NOT NULL,
    tariff character varying(48) NOT NULL,
    status character varying(32) NOT NULL,
    reserved_micros integer NOT NULL,
    max_input_tokens integer NOT NULL,
    max_output_tokens integer NOT NULL,
    provider_request_id character varying(128),
    reconciliation_reference character varying(200),
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE public.llm_spend_ledger (
    id uuid NOT NULL,
    org_id uuid,
    run_id uuid,
    provider character varying(32) NOT NULL,
    model character varying(80) NOT NULL,
    bucket character varying(32) NOT NULL,
    input_tokens integer NOT NULL,
    cache_write_tokens integer NOT NULL,
    cache_read_tokens integer NOT NULL,
    output_tokens integer NOT NULL,
    cost_usd numeric(12,6) NOT NULL,
    latency_ms integer NOT NULL,
    is_cached_replay boolean NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE public.load_authorizations (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    authorized_by_user_id uuid NOT NULL,
    owner_name character varying(200) NOT NULL,
    max_vus integer NOT NULL,
    max_duration_seconds integer NOT NULL,
    window_start timestamp with time zone NOT NULL,
    window_end timestamp with time zone NOT NULL,
    signature character varying(128) NOT NULL,
    revoked_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.load_authorizations FORCE ROW LEVEL SECURITY;
CREATE TABLE public.load_tests (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    authorization_id uuid NOT NULL,
    profile character varying(32) NOT NULL,
    target_vus integer NOT NULL,
    duration_seconds integer NOT NULL,
    status character varying(32) NOT NULL,
    k6_script_text text NOT NULL,
    abort_reason text,
    metrics_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.load_tests FORCE ROW LEVEL SECURITY;
CREATE TABLE public.memberships (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    user_id uuid NOT NULL,
    role character varying(32) NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.memberships FORCE ROW LEVEL SECURITY;
CREATE TABLE public.oauth_challenges (
    state_digest character varying(64) NOT NULL,
    browser_digest character varying(64) NOT NULL,
    flow character varying(32) NOT NULL,
    verifier character varying(128),
    redirect_to character varying(512),
    session_id uuid,
    org_id uuid,
    expires_at timestamp with time zone NOT NULL
);
CREATE TABLE public.organizations (
    id uuid NOT NULL,
    name character varying(200) NOT NULL,
    slug character varying(120) NOT NULL,
    plan_slug character varying(64) NOT NULL,
    credit_balance integer NOT NULL,
    credit_debt integer DEFAULT 0 NOT NULL,
    reserved_credits integer NOT NULL,
    retention_days integer NOT NULL,
    owner_user_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT ck_credit_debt CHECK ((credit_debt >= 0))
);
ALTER TABLE ONLY public.organizations FORCE ROW LEVEL SECURITY;
CREATE TABLE public.personas (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    name character varying(120) NOT NULL,
    segment_id character varying(120) NOT NULL,
    narrative_json jsonb NOT NULL,
    behavioral_profile_json jsonb NOT NULL,
    domain_attributes_json jsonb NOT NULL,
    mission_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.personas FORCE ROW LEVEL SECURITY;
CREATE TABLE public.projects (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    name character varying(200) NOT NULL,
    primary_url text NOT NULL,
    description text,
    settings_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.projects FORCE ROW LEVEL SECURITY;
CREATE TABLE public.run_progress (
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    "position" bigint NOT NULL,
    event_key character varying(96) NOT NULL,
    payload jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    CONSTRAINT run_progress_payload_check CHECK ((octet_length((payload)::text) <= 1024)),
    CONSTRAINT run_progress_position_check CHECK (("position" > 0))
);
ALTER TABLE ONLY public.run_progress FORCE ROW LEVEL SECURITY;
CREATE TABLE public.runs (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    app_model_id uuid,
    baseline_run_id uuid,
    inference_ceiling_micros integer DEFAULT 0 NOT NULL,
    is_instant_audit boolean NOT NULL,
    status character varying(32) NOT NULL,
    mode character varying(32) NOT NULL,
    agent_count integer NOT NULL,
    concurrency integer NOT NULL,
    focus_areas jsonb NOT NULL,
    cancel_requested boolean NOT NULL,
    estimated_cost_usd numeric(10,4) NOT NULL,
    actual_cost_usd numeric(10,4) NOT NULL,
    credits_reserved integer NOT NULL,
    credits_settled integer NOT NULL,
    summary_json jsonb NOT NULL,
    manifest_json jsonb NOT NULL,
    manifest_signature character varying(128),
    started_at timestamp with time zone,
    completed_at timestamp with time zone,
    error_message text,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.runs FORCE ROW LEVEL SECURITY;
CREATE TABLE public.scheduled_runs (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    cron_expr character varying(64) NOT NULL,
    agent_count integer NOT NULL,
    enabled boolean NOT NULL,
    next_run_at timestamp with time zone NOT NULL,
    last_run_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.scheduled_runs FORCE ROW LEVEL SECURITY;
CREATE TABLE public.state_understanding_cache (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    auth_context_hash character varying(64) NOT NULL,
    state_signature character varying(64) NOT NULL,
    understanding_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.state_understanding_cache FORCE ROW LEVEL SECURITY;
CREATE TABLE public.subscriptions (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    provider character varying(32) NOT NULL,
    external_membership_id character varying(128) NOT NULL,
    external_plan_id character varying(128) NOT NULL,
    plan_slug character varying(64) NOT NULL,
    status character varying(32) NOT NULL,
    cancel_at_period_end boolean NOT NULL,
    current_period_start timestamp with time zone,
    current_period_end timestamp with time zone,
    metadata_json jsonb NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.subscriptions FORCE ROW LEVEL SECURITY;
CREATE TABLE public.user_sessions (
    id uuid NOT NULL,
    user_id uuid NOT NULL,
    active_org_id uuid,
    token_hash character varying(128) NOT NULL,
    expires_at timestamp with time zone NOT NULL,
    revoked_at timestamp with time zone,
    user_agent character varying(512),
    ip_address character varying(64),
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE public.users (
    id uuid NOT NULL,
    email character varying(320) NOT NULL,
    name character varying(200) NOT NULL,
    avatar_url text,
    google_sub character varying(255),
    role character varying(32) NOT NULL,
    is_active boolean NOT NULL,
    last_login_at timestamp with time zone,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
CREATE TABLE public.webhooks (
    project_id uuid,
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    url text NOT NULL,
    secret_hmac text NOT NULL,
    events jsonb NOT NULL,
    enabled boolean NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.webhooks FORCE ROW LEVEL SECURITY;
CREATE TABLE public.whop_account_links (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    user_id uuid NOT NULL,
    whop_user_id character varying(128) NOT NULL,
    whop_username character varying(200),
    whop_email character varying(320),
    access_token_encrypted text,
    verified_at timestamp with time zone NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
ALTER TABLE ONLY public.whop_account_links FORCE ROW LEVEL SECURITY;
ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT agent_sessions_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.agent_steps
    ADD CONSTRAINT agent_steps_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.alembic_version
    ADD CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num);
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT app_models_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.audit_logs
    ADD CONSTRAINT audit_logs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.billing_checkout_intents
    ADD CONSTRAINT billing_checkout_intents_checkout_id_key UNIQUE (checkout_id);
ALTER TABLE ONLY public.billing_checkout_intents
    ADD CONSTRAINT billing_checkout_intents_pkey PRIMARY KEY (nonce_digest);
ALTER TABLE ONLY public.billing_checkout_intents
    ADD CONSTRAINT billing_checkout_intents_used_payment_id_key UNIQUE (used_payment_id);
ALTER TABLE ONLY public.billing_dispute_holds
    ADD CONSTRAINT billing_dispute_holds_pkey PRIMARY KEY (case_digest);
ALTER TABLE ONLY public.billing_webhook_events
    ADD CONSTRAINT billing_webhook_events_pkey PRIMARY KEY (webhook_id);
ALTER TABLE ONLY public.coverage_items
    ADD CONSTRAINT coverage_items_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.credential_sets
    ADD CONSTRAINT credential_sets_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.credit_ledger_entries
    ADD CONSTRAINT credit_ledger_entries_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.domain_verifications
    ADD CONSTRAINT domain_verifications_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.durable_jobs
    ADD CONSTRAINT durable_jobs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.environments
    ADD CONSTRAINT environments_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.finding_clusters
    ADD CONSTRAINT finding_clusters_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.human_companion_tasks
    ADD CONSTRAINT human_companion_tasks_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.llm_spend_attempts
    ADD CONSTRAINT llm_spend_attempts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.llm_spend_ledger
    ADD CONSTRAINT llm_spend_ledger_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT load_authorizations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT load_tests_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.oauth_challenges
    ADD CONSTRAINT oauth_challenges_pkey PRIMARY KEY (state_digest);
ALTER TABLE ONLY public.organizations
    ADD CONSTRAINT organizations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.personas
    ADD CONSTRAINT personas_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.projects
    ADD CONSTRAINT projects_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.run_progress
    ADD CONSTRAINT run_progress_org_id_run_id_event_key_key UNIQUE (org_id, run_id, event_key);
ALTER TABLE ONLY public.run_progress
    ADD CONSTRAINT run_progress_pkey PRIMARY KEY (org_id, run_id, "position");
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.scheduled_runs
    ADD CONSTRAINT scheduled_runs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.state_understanding_cache
    ADD CONSTRAINT state_understanding_cache_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.subscriptions
    ADD CONSTRAINT subscriptions_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT uq_artifact_run_sha_kind UNIQUE (org_id, run_id, sha256, kind);
ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT uq_boundary_agent_sessions_0 UNIQUE (org_id, run_id, id);
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT uq_boundary_app_models_0 UNIQUE (org_id, project_id, environment_id, id);
ALTER TABLE ONLY public.environments
    ADD CONSTRAINT uq_boundary_environments_0 UNIQUE (org_id, id);
ALTER TABLE ONLY public.environments
    ADD CONSTRAINT uq_boundary_environments_1 UNIQUE (org_id, project_id, id);
ALTER TABLE ONLY public.finding_clusters
    ADD CONSTRAINT uq_boundary_finding_clusters_0 UNIQUE (org_id, id);
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT uq_boundary_load_authorizations_0 UNIQUE (org_id, id);
ALTER TABLE ONLY public.personas
    ADD CONSTRAINT uq_boundary_personas_0 UNIQUE (org_id, run_id, id);
ALTER TABLE ONLY public.projects
    ADD CONSTRAINT uq_boundary_projects_0 UNIQUE (org_id, id);
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT uq_boundary_runs_0 UNIQUE (org_id, id);
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT uq_boundary_runs_1 UNIQUE (org_id, project_id, id);
ALTER TABLE ONLY public.credential_sets
    ADD CONSTRAINT uq_cred_env_alias UNIQUE (environment_id, alias);
ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT uq_membership_org_user UNIQUE (org_id, user_id);
ALTER TABLE ONLY public.state_understanding_cache
    ADD CONSTRAINT uq_state_cache_isolated_key UNIQUE (org_id, project_id, environment_id, auth_context_hash, state_signature);
ALTER TABLE ONLY public.whop_account_links
    ADD CONSTRAINT uq_whop_org_user UNIQUE (org_id, whop_user_id);
ALTER TABLE ONLY public.user_sessions
    ADD CONSTRAINT user_sessions_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_google_sub_key UNIQUE (google_sub);
ALTER TABLE ONLY public.users
    ADD CONSTRAINT users_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.webhooks
    ADD CONSTRAINT webhooks_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.whop_account_links
    ADD CONSTRAINT whop_account_links_pkey PRIMARY KEY (id);
CREATE INDEX ix_agent_sessions_org_id ON public.agent_sessions USING btree (org_id);
CREATE INDEX ix_agent_sessions_run_id ON public.agent_sessions USING btree (run_id);
CREATE INDEX ix_agent_sessions_status ON public.agent_sessions USING btree (status);
CREATE INDEX ix_agent_steps_org_id ON public.agent_steps USING btree (org_id);
CREATE INDEX ix_agent_steps_run_id ON public.agent_steps USING btree (run_id);
CREATE INDEX ix_agent_steps_session_step ON public.agent_steps USING btree (session_id, step_index);
CREATE INDEX ix_app_models_environment_id ON public.app_models USING btree (environment_id);
CREATE INDEX ix_app_models_org_id ON public.app_models USING btree (org_id);
CREATE INDEX ix_app_models_project_id ON public.app_models USING btree (project_id);
CREATE INDEX ix_artifacts_org_id ON public.artifacts USING btree (org_id);
CREATE INDEX ix_artifacts_run_id ON public.artifacts USING btree (run_id);
CREATE INDEX ix_artifacts_sha256 ON public.artifacts USING btree (sha256);
CREATE INDEX ix_attempt_wallet ON public.llm_spend_attempts USING btree (run_id, persona_id, bucket);
CREATE INDEX ix_audit_logs_org_id ON public.audit_logs USING btree (org_id);
CREATE INDEX ix_billing_webhook_events_membership_digest ON public.billing_webhook_events USING btree (membership_digest);
CREATE INDEX ix_billing_webhook_events_org_id ON public.billing_webhook_events USING btree (org_id);
CREATE INDEX ix_billing_webhook_events_payment_id ON public.billing_webhook_events USING btree (payment_id);
CREATE INDEX ix_coverage_items_org_id ON public.coverage_items USING btree (org_id);
CREATE INDEX ix_coverage_items_run_id ON public.coverage_items USING btree (run_id);
CREATE INDEX ix_credential_sets_environment_id ON public.credential_sets USING btree (environment_id);
CREATE INDEX ix_credential_sets_org_id ON public.credential_sets USING btree (org_id);
CREATE INDEX ix_credit_ledger_entries_org_id ON public.credit_ledger_entries USING btree (org_id);
CREATE INDEX ix_credit_ledger_entries_reference_id ON public.credit_ledger_entries USING btree (reference_id);
CREATE INDEX ix_dispute_org_status ON public.billing_dispute_holds USING btree (org_id, status);
CREATE INDEX ix_domain_verifications_environment_id ON public.domain_verifications USING btree (environment_id);
CREATE INDEX ix_domain_verifications_org_id ON public.domain_verifications USING btree (org_id);
CREATE INDEX ix_durable_jobs_org_id ON public.durable_jobs USING btree (org_id);
CREATE INDEX ix_durable_jobs_run_id ON public.durable_jobs USING btree (run_id);
CREATE INDEX ix_durable_jobs_status_available ON public.durable_jobs USING btree (status, available_at);
CREATE INDEX ix_environments_org_id ON public.environments USING btree (org_id);
CREATE INDEX ix_environments_origin_host ON public.environments USING btree (origin_host);
CREATE INDEX ix_environments_project_id ON public.environments USING btree (project_id);
CREATE INDEX ix_finding_clusters_org_id ON public.finding_clusters USING btree (org_id);
CREATE INDEX ix_finding_clusters_project_id ON public.finding_clusters USING btree (project_id);
CREATE INDEX ix_finding_clusters_signature ON public.finding_clusters USING btree (signature);
CREATE INDEX ix_findings_category ON public.findings USING btree (category);
CREATE INDEX ix_findings_cluster_id ON public.findings USING btree (cluster_id);
CREATE INDEX ix_findings_org_id ON public.findings USING btree (org_id);
CREATE INDEX ix_findings_provenance ON public.findings USING btree (provenance);
CREATE INDEX ix_findings_run_id ON public.findings USING btree (run_id);
CREATE INDEX ix_findings_severity ON public.findings USING btree (severity);
CREATE INDEX ix_human_companion_tasks_org_id ON public.human_companion_tasks USING btree (org_id);
CREATE INDEX ix_human_companion_tasks_run_id ON public.human_companion_tasks USING btree (run_id);
CREATE UNIQUE INDEX ix_human_companion_tasks_share_token ON public.human_companion_tasks USING btree (share_token);
CREATE INDEX ix_llm_spend_attempts_org_id ON public.llm_spend_attempts USING btree (org_id);
CREATE INDEX ix_llm_spend_attempts_run_id ON public.llm_spend_attempts USING btree (run_id);
CREATE INDEX ix_llm_spend_attempts_status ON public.llm_spend_attempts USING btree (status);
CREATE INDEX ix_llm_spend_ledger_bucket ON public.llm_spend_ledger USING btree (bucket);
CREATE INDEX ix_llm_spend_ledger_org_id ON public.llm_spend_ledger USING btree (org_id);
CREATE INDEX ix_llm_spend_ledger_run_id ON public.llm_spend_ledger USING btree (run_id);
CREATE INDEX ix_load_authorizations_environment_id ON public.load_authorizations USING btree (environment_id);
CREATE INDEX ix_load_authorizations_org_id ON public.load_authorizations USING btree (org_id);
CREATE INDEX ix_load_tests_org_id ON public.load_tests USING btree (org_id);
CREATE INDEX ix_load_tests_run_id ON public.load_tests USING btree (run_id);
CREATE INDEX ix_memberships_org_id ON public.memberships USING btree (org_id);
CREATE INDEX ix_memberships_user_id ON public.memberships USING btree (user_id);
CREATE INDEX ix_oauth_challenges_expires_at ON public.oauth_challenges USING btree (expires_at);
CREATE UNIQUE INDEX ix_organizations_slug ON public.organizations USING btree (slug);
CREATE INDEX ix_personas_org_id ON public.personas USING btree (org_id);
CREATE INDEX ix_personas_run_id ON public.personas USING btree (run_id);
CREATE INDEX ix_projects_org_id ON public.projects USING btree (org_id);
CREATE INDEX ix_running_commitments ON public.runs USING btree (org_id) WHERE ((status)::text = ANY ((ARRAY['queued'::character varying, 'running'::character varying])::text[]));
CREATE INDEX ix_runs_org_id ON public.runs USING btree (org_id);
CREATE INDEX ix_runs_project_id ON public.runs USING btree (project_id);
CREATE INDEX ix_runs_status ON public.runs USING btree (status);
CREATE INDEX ix_scheduled_runs_org_id ON public.scheduled_runs USING btree (org_id);
CREATE INDEX ix_spend_period ON public.llm_spend_ledger USING btree (created_at, org_id);
CREATE INDEX ix_state_understanding_cache_org_id ON public.state_understanding_cache USING btree (org_id);
CREATE UNIQUE INDEX ix_subscriptions_external_membership_id ON public.subscriptions USING btree (external_membership_id);
CREATE INDEX ix_subscriptions_org_id ON public.subscriptions USING btree (org_id);
CREATE UNIQUE INDEX ix_user_sessions_token_hash ON public.user_sessions USING btree (token_hash);
CREATE INDEX ix_user_sessions_user_id ON public.user_sessions USING btree (user_id);
CREATE UNIQUE INDEX ix_users_email ON public.users USING btree (email);
CREATE INDEX ix_webhooks_org_id ON public.webhooks USING btree (org_id);
CREATE INDEX ix_webhooks_scope ON public.webhooks USING btree (org_id, project_id);
CREATE INDEX ix_whop_account_links_org_id ON public.whop_account_links USING btree (org_id);
CREATE UNIQUE INDEX ix_whop_account_links_whop_user_id ON public.whop_account_links USING btree (whop_user_id);
CREATE UNIQUE INDEX uq_whop_credit_economic_reference ON public.credit_ledger_entries USING btree (reference_id) WHERE ("left"((reference_id)::text, 9) = ANY (ARRAY['whop_pay:'::text, 'whop_rev:'::text]));
CREATE TRIGGER cl_end_membership AFTER DELETE ON public.memberships FOR EACH ROW EXECUTE FUNCTION public.cl_revoke_previous_grants();
CREATE TRIGGER cl_rotate_membership AFTER UPDATE ON public.memberships FOR EACH ROW WHEN ((((old.user_id IS DISTINCT FROM new.user_id) OR (old.org_id IS DISTINCT FROM new.org_id)) OR ((old.role)::text IS DISTINCT FROM (new.role)::text))) EXECUTE FUNCTION public.cl_revoke_previous_grants();
CREATE TRIGGER cl_rotate_user AFTER UPDATE ON public.users FOR EACH ROW WHEN ((((((old.role)::text IS DISTINCT FROM (new.role)::text) OR (old.is_active IS DISTINCT FROM new.is_active)) OR ((old.email)::text IS DISTINCT FROM (new.email)::text)) OR ((old.google_sub)::text IS DISTINCT FROM (new.google_sub)::text))) EXECUTE FUNCTION public.cl_revoke_previous_grants();
ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT agent_sessions_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT agent_sessions_persona_id_fkey FOREIGN KEY (persona_id) REFERENCES public.personas(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT agent_sessions_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.agent_steps
    ADD CONSTRAINT agent_steps_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.agent_steps
    ADD CONSTRAINT agent_steps_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.agent_steps
    ADD CONSTRAINT agent_steps_session_id_fkey FOREIGN KEY (session_id) REFERENCES public.agent_sessions(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT app_models_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT app_models_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT app_models_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.billing_checkout_intents
    ADD CONSTRAINT billing_checkout_intents_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id);
ALTER TABLE ONLY public.billing_checkout_intents
    ADD CONSTRAINT billing_checkout_intents_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id);
ALTER TABLE ONLY public.billing_dispute_holds
    ADD CONSTRAINT billing_dispute_holds_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id);
ALTER TABLE ONLY public.coverage_items
    ADD CONSTRAINT coverage_items_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.coverage_items
    ADD CONSTRAINT coverage_items_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.credential_sets
    ADD CONSTRAINT credential_sets_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.credential_sets
    ADD CONSTRAINT credential_sets_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.credit_ledger_entries
    ADD CONSTRAINT credit_ledger_entries_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.credit_ledger_entries
    ADD CONSTRAINT credit_ledger_entries_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE SET NULL;
ALTER TABLE ONLY public.domain_verifications
    ADD CONSTRAINT domain_verifications_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.domain_verifications
    ADD CONSTRAINT domain_verifications_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.environments
    ADD CONSTRAINT environments_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.environments
    ADD CONSTRAINT environments_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.finding_clusters
    ADD CONSTRAINT finding_clusters_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.finding_clusters
    ADD CONSTRAINT finding_clusters_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_cluster_id_fkey FOREIGN KEY (cluster_id) REFERENCES public.finding_clusters(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.findings
    ADD CONSTRAINT findings_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.environments
    ADD CONSTRAINT fk_boundary_0 FOREIGN KEY (org_id, project_id) REFERENCES public.projects(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.domain_verifications
    ADD CONSTRAINT fk_boundary_1 FOREIGN KEY (org_id, environment_id) REFERENCES public.environments(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.credit_ledger_entries
    ADD CONSTRAINT fk_boundary_10 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.durable_jobs
    ADD CONSTRAINT fk_boundary_11 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.personas
    ADD CONSTRAINT fk_boundary_12 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.agent_sessions
    ADD CONSTRAINT fk_boundary_13 FOREIGN KEY (org_id, run_id, persona_id) REFERENCES public.personas(org_id, run_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.agent_steps
    ADD CONSTRAINT fk_boundary_14 FOREIGN KEY (org_id, run_id, session_id) REFERENCES public.agent_sessions(org_id, run_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT fk_boundary_15 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.finding_clusters
    ADD CONSTRAINT fk_boundary_16 FOREIGN KEY (org_id, project_id) REFERENCES public.projects(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.findings
    ADD CONSTRAINT fk_boundary_17 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.findings
    ADD CONSTRAINT fk_boundary_18 FOREIGN KEY (org_id, cluster_id) REFERENCES public.finding_clusters(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.coverage_items
    ADD CONSTRAINT fk_boundary_19 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT fk_boundary_2 FOREIGN KEY (org_id, environment_id) REFERENCES public.environments(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT fk_boundary_20 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT fk_boundary_21 FOREIGN KEY (org_id, authorization_id) REFERENCES public.load_authorizations(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.human_companion_tasks
    ADD CONSTRAINT fk_boundary_22 FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.credential_sets
    ADD CONSTRAINT fk_boundary_3 FOREIGN KEY (org_id, environment_id) REFERENCES public.environments(org_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT fk_boundary_4 FOREIGN KEY (org_id, project_id, environment_id) REFERENCES public.environments(org_id, project_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.state_understanding_cache
    ADD CONSTRAINT fk_boundary_5 FOREIGN KEY (org_id, project_id, environment_id) REFERENCES public.environments(org_id, project_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT fk_boundary_6 FOREIGN KEY (org_id, project_id, environment_id) REFERENCES public.environments(org_id, project_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT fk_boundary_7 FOREIGN KEY (org_id, project_id, environment_id, app_model_id) REFERENCES public.app_models(org_id, project_id, environment_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT fk_boundary_8 FOREIGN KEY (org_id, project_id, baseline_run_id) REFERENCES public.runs(org_id, project_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.scheduled_runs
    ADD CONSTRAINT fk_boundary_9 FOREIGN KEY (org_id, project_id, environment_id) REFERENCES public.environments(org_id, project_id, id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE ONLY public.webhooks
    ADD CONSTRAINT fk_webhook_project_scope FOREIGN KEY (org_id, project_id) REFERENCES public.projects(org_id, id) ON DELETE CASCADE;
ALTER TABLE ONLY public.human_companion_tasks
    ADD CONSTRAINT human_companion_tasks_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.human_companion_tasks
    ADD CONSTRAINT human_companion_tasks_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT load_authorizations_authorized_by_user_id_fkey FOREIGN KEY (authorized_by_user_id) REFERENCES public.users(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT load_authorizations_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT load_authorizations_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT load_tests_authorization_id_fkey FOREIGN KEY (authorization_id) REFERENCES public.load_authorizations(id) ON DELETE RESTRICT;
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT load_tests_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT load_tests_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.organizations
    ADD CONSTRAINT organizations_owner_user_id_fkey FOREIGN KEY (owner_user_id) REFERENCES public.users(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.personas
    ADD CONSTRAINT personas_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.personas
    ADD CONSTRAINT personas_run_id_fkey FOREIGN KEY (run_id) REFERENCES public.runs(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.projects
    ADD CONSTRAINT projects_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.run_progress
    ADD CONSTRAINT run_progress_org_id_run_id_fkey FOREIGN KEY (org_id, run_id) REFERENCES public.runs(org_id, id) ON DELETE CASCADE;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_app_model_id_fkey FOREIGN KEY (app_model_id) REFERENCES public.app_models(id) ON DELETE SET NULL;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_baseline_run_id_fkey FOREIGN KEY (baseline_run_id) REFERENCES public.runs(id) ON DELETE SET NULL;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.runs
    ADD CONSTRAINT runs_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.scheduled_runs
    ADD CONSTRAINT scheduled_runs_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.scheduled_runs
    ADD CONSTRAINT scheduled_runs_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.scheduled_runs
    ADD CONSTRAINT scheduled_runs_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.state_understanding_cache
    ADD CONSTRAINT state_understanding_cache_environment_id_fkey FOREIGN KEY (environment_id) REFERENCES public.environments(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.state_understanding_cache
    ADD CONSTRAINT state_understanding_cache_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.state_understanding_cache
    ADD CONSTRAINT state_understanding_cache_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.subscriptions
    ADD CONSTRAINT subscriptions_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.user_sessions
    ADD CONSTRAINT user_sessions_active_org_id_fkey FOREIGN KEY (active_org_id) REFERENCES public.organizations(id) ON DELETE SET NULL;
ALTER TABLE ONLY public.user_sessions
    ADD CONSTRAINT user_sessions_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.webhooks
    ADD CONSTRAINT webhooks_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.webhooks
    ADD CONSTRAINT webhooks_project_id_fkey FOREIGN KEY (project_id) REFERENCES public.projects(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.whop_account_links
    ADD CONSTRAINT whop_account_links_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.whop_account_links
    ADD CONSTRAINT whop_account_links_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;
ALTER TABLE public.agent_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_steps ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.app_models ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.billing_dispute_holds ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.coverage_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.credential_sets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.credit_ledger_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.domain_verifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.durable_jobs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.environments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.finding_clusters ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.findings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.human_companion_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.load_authorizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.load_tests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.organizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.personas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.projects ENABLE ROW LEVEL SECURITY;
CREATE POLICY read_own_hold ON public.billing_dispute_holds FOR SELECT USING ((org_id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid));
CREATE POLICY rls_boundary_durable_jobs ON public.durable_jobs USING ((org_id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid)) WITH CHECK ((org_id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid));
CREATE POLICY rls_boundary_organizations ON public.organizations USING ((id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid)) WITH CHECK ((id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid));
CREATE POLICY rls_tenant_agent_sessions ON public.agent_sessions USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_agent_steps ON public.agent_steps USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_app_models ON public.app_models USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_artifacts ON public.artifacts USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_coverage_items ON public.coverage_items USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_credential_sets ON public.credential_sets USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_credit_ledger_entries ON public.credit_ledger_entries USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_domain_verifications ON public.domain_verifications USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_environments ON public.environments USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_finding_clusters ON public.finding_clusters USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_findings ON public.findings USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_human_companion_tasks ON public.human_companion_tasks USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_load_authorizations ON public.load_authorizations USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_load_tests ON public.load_tests USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_memberships ON public.memberships USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_personas ON public.personas USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_projects ON public.projects USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_runs ON public.runs USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_scheduled_runs ON public.scheduled_runs USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_state_understanding_cache ON public.state_understanding_cache USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_subscriptions ON public.subscriptions USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_webhooks ON public.webhooks USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
CREATE POLICY rls_tenant_whop_account_links ON public.whop_account_links USING (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id)) WITH CHECK (((NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid = org_id));
ALTER TABLE public.run_progress ENABLE ROW LEVEL SECURITY;
CREATE POLICY run_progress_scope ON public.run_progress USING ((org_id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid)) WITH CHECK ((org_id = (NULLIF(current_setting('app.current_org_id'::text, true), ''::text))::uuid));
ALTER TABLE public.runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.scheduled_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.state_understanding_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.webhooks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.whop_account_links ENABLE ROW LEVEL SECURITY;
GRANT USAGE ON SCHEMA public TO crowdlens_app;
REVOKE ALL ON FUNCTION public.cl_authority_event(p_session uuid, p_env uuid, p_statement text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cl_authority_event(p_session uuid, p_env uuid, p_statement text) TO crowdlens_app;
REVOKE ALL ON FUNCTION public.cl_can_commit(tenant uuid, amount bigint, global_limit bigint, local_limit bigint) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cl_can_commit(tenant uuid, amount bigint, global_limit bigint, local_limit bigint) TO crowdlens_app;
REVOKE ALL ON FUNCTION public.cl_checkout(sid uuid, digest text, checkout text, plan text, slug text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cl_checkout(sid uuid, digest text, checkout text, plan text, slug text) TO crowdlens_app;
REVOKE ALL ON FUNCTION public.cl_logout(p_hash text, p_all boolean) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cl_logout(p_hash text, p_all boolean) TO crowdlens_app;
REVOKE ALL ON FUNCTION public.cl_revoke_previous_grants() FROM PUBLIC;
REVOKE ALL ON FUNCTION public.cl_session(p_hash text) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cl_session(p_hash text) TO crowdlens_app;
REVOKE ALL ON FUNCTION public.cl_stream_active(p_session uuid, p_actor uuid) FROM PUBLIC;
GRANT ALL ON FUNCTION public.cl_stream_active(p_session uuid, p_actor uuid) TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.agent_sessions TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.agent_steps TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.alembic_version TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.app_models TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.artifacts TO crowdlens_app;
GRANT SELECT(org_id) ON TABLE public.billing_dispute_holds TO crowdlens_app;
GRANT SELECT(status) ON TABLE public.billing_dispute_holds TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.coverage_items TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.credential_sets TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.credit_ledger_entries TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.domain_verifications TO crowdlens_app;
GRANT SELECT,INSERT,UPDATE ON TABLE public.durable_jobs TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.environments TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.finding_clusters TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.findings TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.human_companion_tasks TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.load_authorizations TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.load_tests TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.memberships TO crowdlens_app;
GRANT SELECT ON TABLE public.organizations TO crowdlens_app;
GRANT UPDATE(credit_balance) ON TABLE public.organizations TO crowdlens_app;
GRANT UPDATE(reserved_credits) ON TABLE public.organizations TO crowdlens_app;
GRANT UPDATE(retention_days) ON TABLE public.organizations TO crowdlens_app;
GRANT UPDATE(updated_at) ON TABLE public.organizations TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.personas TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.projects TO crowdlens_app;
GRANT SELECT,INSERT ON TABLE public.run_progress TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.runs TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.scheduled_runs TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.state_understanding_cache TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.subscriptions TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.webhooks TO crowdlens_app;
GRANT SELECT,INSERT,DELETE,UPDATE ON TABLE public.whop_account_links TO crowdlens_app;
