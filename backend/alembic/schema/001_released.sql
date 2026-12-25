-- The schema that the first public release created. It never changes: later migrations build on it.
CREATE TABLE public.agent_sessions (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    run_id uuid NOT NULL,
    persona_id uuid NOT NULL,
    status character varying(32) NOT NULL,
    outcome character varying(48),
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
CREATE TABLE public.billing_webhook_events (
    webhook_id character varying(160) NOT NULL,
    provider character varying(32) NOT NULL,
    event_type character varying(120) NOT NULL,
    org_id uuid,
    payload_hash character varying(64) NOT NULL,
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
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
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
CREATE TABLE public.organizations (
    id uuid NOT NULL,
    name character varying(200) NOT NULL,
    slug character varying(120) NOT NULL,
    plan_slug character varying(64) NOT NULL,
    credit_balance integer NOT NULL,
    reserved_credits integer NOT NULL,
    retention_days integer NOT NULL,
    owner_user_id uuid NOT NULL,
    created_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL,
    updated_at timestamp with time zone DEFAULT CURRENT_TIMESTAMP NOT NULL
);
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
CREATE TABLE public.runs (
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    project_id uuid NOT NULL,
    environment_id uuid NOT NULL,
    app_model_id uuid,
    baseline_run_id uuid,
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
    id uuid NOT NULL,
    org_id uuid NOT NULL,
    url text NOT NULL,
    secret_hmac character varying(128) NOT NULL,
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
ALTER TABLE ONLY public.app_models
    ADD CONSTRAINT app_models_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.artifacts
    ADD CONSTRAINT artifacts_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.audit_logs
    ADD CONSTRAINT audit_logs_pkey PRIMARY KEY (id);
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
ALTER TABLE ONLY public.llm_spend_ledger
    ADD CONSTRAINT llm_spend_ledger_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.load_authorizations
    ADD CONSTRAINT load_authorizations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.load_tests
    ADD CONSTRAINT load_tests_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.memberships
    ADD CONSTRAINT memberships_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.organizations
    ADD CONSTRAINT organizations_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.personas
    ADD CONSTRAINT personas_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.projects
    ADD CONSTRAINT projects_pkey PRIMARY KEY (id);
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
CREATE INDEX ix_audit_logs_org_id ON public.audit_logs USING btree (org_id);
CREATE INDEX ix_billing_webhook_events_org_id ON public.billing_webhook_events USING btree (org_id);
CREATE INDEX ix_coverage_items_org_id ON public.coverage_items USING btree (org_id);
CREATE INDEX ix_coverage_items_run_id ON public.coverage_items USING btree (run_id);
CREATE INDEX ix_credential_sets_environment_id ON public.credential_sets USING btree (environment_id);
CREATE INDEX ix_credential_sets_org_id ON public.credential_sets USING btree (org_id);
CREATE INDEX ix_credit_ledger_entries_org_id ON public.credit_ledger_entries USING btree (org_id);
CREATE INDEX ix_credit_ledger_entries_reference_id ON public.credit_ledger_entries USING btree (reference_id);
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
CREATE INDEX ix_llm_spend_ledger_bucket ON public.llm_spend_ledger USING btree (bucket);
CREATE INDEX ix_llm_spend_ledger_org_id ON public.llm_spend_ledger USING btree (org_id);
CREATE INDEX ix_llm_spend_ledger_run_id ON public.llm_spend_ledger USING btree (run_id);
CREATE INDEX ix_load_authorizations_environment_id ON public.load_authorizations USING btree (environment_id);
CREATE INDEX ix_load_authorizations_org_id ON public.load_authorizations USING btree (org_id);
CREATE INDEX ix_load_tests_org_id ON public.load_tests USING btree (org_id);
CREATE INDEX ix_load_tests_run_id ON public.load_tests USING btree (run_id);
CREATE INDEX ix_memberships_org_id ON public.memberships USING btree (org_id);
CREATE INDEX ix_memberships_user_id ON public.memberships USING btree (user_id);
CREATE UNIQUE INDEX ix_organizations_slug ON public.organizations USING btree (slug);
CREATE INDEX ix_personas_org_id ON public.personas USING btree (org_id);
CREATE INDEX ix_personas_run_id ON public.personas USING btree (run_id);
CREATE INDEX ix_projects_org_id ON public.projects USING btree (org_id);
CREATE INDEX ix_runs_org_id ON public.runs USING btree (org_id);
CREATE INDEX ix_runs_project_id ON public.runs USING btree (project_id);
CREATE INDEX ix_runs_status ON public.runs USING btree (status);
CREATE INDEX ix_scheduled_runs_org_id ON public.scheduled_runs USING btree (org_id);
CREATE INDEX ix_state_understanding_cache_org_id ON public.state_understanding_cache USING btree (org_id);
CREATE UNIQUE INDEX ix_subscriptions_external_membership_id ON public.subscriptions USING btree (external_membership_id);
CREATE INDEX ix_subscriptions_org_id ON public.subscriptions USING btree (org_id);
CREATE UNIQUE INDEX ix_user_sessions_token_hash ON public.user_sessions USING btree (token_hash);
CREATE INDEX ix_user_sessions_user_id ON public.user_sessions USING btree (user_id);
CREATE UNIQUE INDEX ix_users_email ON public.users USING btree (email);
CREATE INDEX ix_webhooks_org_id ON public.webhooks USING btree (org_id);
CREATE INDEX ix_whop_account_links_org_id ON public.whop_account_links USING btree (org_id);
CREATE UNIQUE INDEX ix_whop_account_links_whop_user_id ON public.whop_account_links USING btree (whop_user_id);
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
ALTER TABLE ONLY public.whop_account_links
    ADD CONSTRAINT whop_account_links_org_id_fkey FOREIGN KEY (org_id) REFERENCES public.organizations(id) ON DELETE CASCADE;
ALTER TABLE ONLY public.whop_account_links
    ADD CONSTRAINT whop_account_links_user_id_fkey FOREIGN KEY (user_id) REFERENCES public.users(id) ON DELETE CASCADE;
ALTER TABLE public.agent_sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_steps ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.app_models ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.coverage_items ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.credential_sets ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.credit_ledger_entries ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.domain_verifications ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.environments ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.finding_clusters ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.findings ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.human_companion_tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.load_authorizations ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.load_tests ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.personas ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.projects ENABLE ROW LEVEL SECURITY;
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
ALTER TABLE public.runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.scheduled_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.state_understanding_cache ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.subscriptions ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.webhooks ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.whop_account_links ENABLE ROW LEVEL SECURITY;
