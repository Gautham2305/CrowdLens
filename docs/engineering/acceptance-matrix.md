# Remediation and acceptance matrix

This matrix answers 131 findings and 90 acceptance criteria from a private review of CrowdLens. It names the
test that shows each result. `backend/tests/test_documentation.py` fails if a named test does not exist.

Read it with these limits in mind:

- Every proof here ran on a test machine or in CI, with scripted model answers, disposable databases and test credentials.
  No real model, payment provider, Google sign-in or deployed host took part.
- The same author wrote the changes and the tests. Automated reviewers read the pull request. No other person has yet.
- "Still needs" names the proof that no offline test can give. A finding with an entry there is not closed.

| | Count |
|---|---|
| Findings with an offline proof | 129 of 131 |
| Findings without one | 2: IND-07 is a decision, IND-11 cannot be recovered |
| Criteria verified offline | 66 of 90 |
| Criteria verified in CI | 2 |
| Criteria that need a real service, a deployment or a person | 22 |

## Findings

### Intelligence

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| IND-01 | Every seat has its own share of the model budget, so one persona cannot starve the others | `each_of_twenty_seats_has_independent_spend`<br>`unified_worker_runs_twenty_scheduled_personas_offline` | live cohort |
| IND-02 | A persona that makes no progress is stopped, whatever mix of actions it repeats | `loops_end_whatever_mix_of_actions_they_use`<br>`repeated_activation_with_only_view_movement_exhausts_the_control` | live cohort |
| IND-03 | Personas may operate every control whose effect the read guard can contain, not only links | `each_control_is_judged_by_what_it_does`<br>`contained_press_can_load_data_and_navigate`<br>`ten_seats_cover_every_way_of_operating_at_every_viewport` | live cohort |
| IND-04 | Free exploration ends when it finds nothing new, and every seat has a recorded reason for its end | `looking_around_is_allowed_until_it_leads_nowhere`<br>`every_seat_is_accounted_for` | live cohort |
| IND-05 | The planning model composes goals of several steps, only from steps that the crawler observed | `the_master_may_only_compose_from_what_was_observed`<br>`unseen_app_yields_operators_and_a_verified_workflow` | live cohort |
| IND-06 | Discovery presses controls and records dialogs, tabs and panels that have no address | `unseen_app_yields_operators_and_a_verified_workflow`<br>`specialists_reach_states_that_have_no_address` | live cohort |
| IND-07 | Decided: models receive geometry and text, not page pictures, because pictures can hold personal data | `a_whole_run_sends_and_stores_no_personal_data` | revisit only after the privacy review |
| IND-08 | Input method, device, zoom and vision change what a persona can do, not only its prompt | `ten_seats_cover_every_way_of_operating_at_every_viewport`<br>`dynamic_persona_generation_adapts_including_instant_audit` | live cohort |
| IND-09 | Goals are spread over the whole inventory and include several steps | `seats_given_one_goal_are_spread_over_the_inventory`<br>`unseen_app_yields_operators_and_a_verified_workflow` | live cohort |
| IND-10 | A read-only run gets no goal that needs a form | `looking_around_is_allowed_until_it_leads_nowhere`<br>`observe_mode_treats_controls_as_mutations` | live cohort |
| IND-11 | The rejected answer of 13 December was never stored. Rejections now keep a sanitized reason | `opus_records_only_sanitized_schema_rejection` | the original cannot be recovered |
| IND-12 | Token estimates stay on the safe side and are settled against real usage | `usage_beyond_estimate_is_recorded_and_halts_further_admission` | measured tokens of a live cohort |

### Specialist checks

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| SPE-01 | Every specialist replays recorded steps, so it also checks dialogs, tabs and wizards | `specialists_reach_states_that_have_no_address`<br>`exported_tests_fail_on_the_defect_and_pass_once_it_is_fixed` | blinded corpus |
| SPE-02 | Prices are compared between pages on any site, without entering a card | `only_the_plan_that_contradicts_itself_is_reported`<br>`a_link_that_promises_another_price_than_its_page_asks_is_a_conflict`<br>`amounts_and_periods_are_read_in_more_than_one_notation` | blinded corpus |
| SPE-03 | Measurements belong to the page and press that caused them. Interaction delay is measured | `performance_is_attributed_to_the_route_and_press_that_cause_it` | blinded corpus |
| SPE-04 | Browsers are compared by layout and by class of error | `browsers_differ_only_when_a_visitor_would_notice`<br>`firefox_uses_an_authenticated_scope` | nothing |
| SPE-05 | Dead controls, exceptions, failed requests and endless spinners are told apart from working controls | `each_control_is_judged_by_what_it_does`<br>`functional_replay_uses_the_triggering_step` | blinded corpus |
| SPE-06 | Friction is tied to one element, a count and at least two personas. An unknown path has no score | `friction_is_tied_to_an_element_and_never_to_our_own_boundary`<br>`simulated_friction_survives_only_with_a_place_a_count_and_people`<br>`unreachable_paths_never_report_perfect_efficiency` | human usability labels |
| SPE-07 | Only a cover that stops a real press counts | `occlusion_and_small_screen_controls`<br>`phone_overflow_dead_buttons_beside_fields_and_shared_covers_are_reported_once` | blinded corpus |
| SPE-08 | One finding per header problem names each affected page. Headers stay advice | `header_problems_are_one_finding_that_names_the_pages`<br>`policy_quality_follows_browser_rules` | nothing |
| SPE-09 | A load script repeats only reads that the site answered during the run | `smoke_load_uses_only_answered_reads_and_counts_records_once`<br>`a_completed_load_test_reports_what_it_measured` | an owned staging target |
| SPE-10 | A best practice is advice, a failed criterion is a defect, and phones are scanned too | `a_best_practice_is_advice_and_a_missing_name_is_a_defect`<br>`occlusion_and_small_screen_controls` | blinded corpus |
| SPE-11 | Rating widgets are recognized by what they show | `ratings_are_recognized_by_look_and_cleared_by_text` | nothing |

### Evidence

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| EVI-01 | The verifier has its own checks and can overrule a detector | `the_oracle_overrules_a_detector_that_repeats_its_mistake`<br>`verification_is_separate_from_detection`<br>`scorer_never_imports_the_product_it_judges` | blinded human labels |
| EVI-02 | Scores state every denominator. Repeating a check is never called precision | `precision_keeps_unreviewed_candidates_and_checks_signed_proof`<br>`blind_scoring_rejects_leakage_and_lost_denominators` | blinded human labels |
| EVI-03 | One faulty component on many pages is one defect with a list of places | `one_component_on_many_routes_is_one_defect` | nothing |
| EVI-04 | High and critical need an independent verdict. A best practice is never above low | `each_oracle_separates_a_fault_from_its_correct_twin`<br>`a_best_practice_is_advice_and_a_missing_name_is_a_defect` | human severity labels |
| EVI-05 | Only a signed verdict confirms. What a detector writes about itself counts for nothing | `archive_claims_and_unlinked_proofs_are_never_confirmed`<br>`receipt_binding_and_policy_veto` | nothing |
| EVI-06 | A replay looks at the same element on the same page | `evidence_belongs_to_its_own_route_and_every_candidate_gets_a_replay_status` | nothing |
| EVI-07 | What the read guard blocks becomes a limitation, never a defect | `real_browser_keeps_denial_and_invalid_bytes_out_of_site_findings`<br>`layout_quarantine_and_explicit_origin_failure` | nothing |
| EVI-08 | Each cause has its own advice, and a confirmed defect exports a test that fails until it is fixed | `every_cause_that_a_detector_can_report_has_its_own_advice`<br>`exported_tests_fail_on_the_defect_and_pass_once_it_is_fixed` | human rating of usefulness |
| EVI-09 | A model may annotate recorded places and cannot add a claim | `the_model_review_can_only_annotate_recorded_places`<br>`workspace_run_and_instant_caps_apply_to_discovery_interview_and_judge` | live cohort |
| EVI-10 | The scorer matches structure, not words, and stores its own hash | `only_structure_earns_a_match`<br>`product_code_holds_no_benchmark_literal` | blinded human labels |
| EVI-11 | Unconfirmed rows carry no severity badge above medium, and the headline counts confirmed defects | `nonpositive_verdict`<br>browser: legacy replay and unsigned verdicts stay visible without confirmation | nothing |
| EVI-12 | Every candidate has a replay status, also when the budget ends | `evidence_belongs_to_its_own_route_and_every_candidate_gets_a_replay_status` | nothing |

### Security and tenancy

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| SEC-01 | Requests use a database role that row rules bind. Workers and operators have their own roles | `service_role_reaches_only_its_tables`<br>`tenant_role_cannot_rewrite_money_or_membership`<br>`authorization_inventory` | role audit on the deployed database |
| SEC-02 | Each route needs a named capability of owner, admin or member | `authorization_inventory`<br>`role_matrix`<br>`capability_table_is_monotonic`<br>browser: each role sees only what it may do, and the API refuses the rest | nothing |
| SEC-03 | A marketplace token must be signed by the published key and issued for this app | `marketplace_requires_signed_app_bound_identity` | Whop sandbox |
| SEC-04 | Ownership is proven at the root or in DNS, expires, and never raises a mode by itself | `lapsed_grant_is_not_revived_by_new_ownership`<br>`a_load_test_needs_a_domain_proof_that_still_holds_today`<br>`domain_verification_uses_local_pinned_transport_without_following_redirects` | a real DNS provider |
| SEC-05 | Other hosts supply assets and are never visited or changed | `an_asset_host_serves_assets_and_is_never_visited_or_changed`<br>`the_gate_and_the_proxy_agree_on_every_host` | nothing |
| SEC-06 | The public scan is closed, and limits are shared by all processes | `anonymous_surfaces_and_membership`<br>`two_replicas_share_one_limit_and_other_clients_keep_theirs`<br>`only_a_trusted_proxy_may_name_the_client` | nothing |
| SEC-07 | Closing a workspace needs a fresh sign-in, cancels the subscription, erases data and keeps pseudonymous books | `closing_a_workspace_cancels_erases_and_keeps_the_books`<br>`only_the_owner_can_close` | cancel in the Whop sandbox |
| SEC-08 | Answers from volunteers are capped, expire and never overwrite each other | `companion_links_take_bounded_concurrent_input_and_end`<br>`companion_parallel_expiry_cap_and_peer` | nothing |
| SEC-09 | Operator rights are read on each request, and each action is audited | `every_admin_action_audited_and_revoked` | nothing |
| SEC-10 | Session cookies are host-bound, expire, and rotate when rights change | `production_cookie_flags`<br>`logout_idle_absolute_and_privilege_rotation` | TLS check of the deployed host |
| SEC-11 | The same address never links two identities by itself | `mailbox_alone_never_links_provider` | real Google sign-in |
| SEC-12 | Scripts need a nonce, and only the marketplace page may be framed | browser: each page carries the policy for its route<br>browser: markup in a finding stays text, and a script that reaches the page cannot run | Whop sandbox |
| SEC-13 | The report downloads in a sandbox and escapes every title | `untrusted_title_stays_escaped_in_download` | nothing |
| SEC-14 | A cell cannot start a formula | `export_cells_and_proxy_authority`<br>`error_body_and_formula_boundaries` | nothing |
| SEC-15 | A provider's error text never reaches a client | `error_body_and_formula_boundaries` | nothing |
| SEC-16 | Webhooks are signed, retried, scoped to a project and can be withdrawn | `a_notification_is_signed_retried_and_never_duplicated`<br>`revoked_gone_and_hopeless_endpoints_stop` | nothing |

### Browser and network containment

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| BRW-01 | The proxy accepts only the secret of a registered run | `export_cells_and_proxy_authority`<br>`proxy_challenge_and_retired_credentials` | nothing |
| BRW-02 | Bytes, connections, time, events and memory of a visit are limited | `an_endless_body_stops_at_the_connection_and_session_budgets`<br>`a_thousand_held_connections_leave_the_worker_responsive`<br>`a_page_that_attacks_the_browser_is_left_in_time_and_the_neighbour_works`<br>`an_isolated_browser_that_takes_the_memory_is_ended_with_all_its_processes`<br>`a_small_file_that_unpacks_to_a_gigabyte_is_read_only_to_the_limit` | nothing |
| BRW-03 | A read-only visit reads only what the owner allowed, and addresses that announce a change are refused | `hostile_page_cannot_reach_a_state_change`<br>`urls_that_announce_a_state_change_are_refused`<br>`scope_boundaries` | speculation rules inside a closed declarative shadow root are not removed |
| BRW-04 | The effect of a press is contained by the network guard. A label grants nothing | `contained_press_can_load_data_and_navigate`<br>`misleading_controls_change_nothing_and_invent_no_defect` | nothing |
| BRW-05 | A model that obeys the page still cannot leave its action list | `an_obedient_model_cannot_carry_out_orders_from_the_page`<br>`page_text_cannot_create_action_or_evidence_authority` | live hostile pages |
| BRW-06 | No spelling of a private address passes | `no_spelling_of_a_private_address_passes_even_when_the_scope_lists_it`<br>`a_name_that_changes_its_address_reaches_only_the_address_that_was_checked`<br>`a_redirect_to_a_private_address_is_not_followed` | nothing |
| BRW-07 | Name lookup does not block other requests | `health_during_resolution_and_revocation` | nothing |
| BRW-08 | A blocked resource yields one limitation and no finding | `real_browser_keeps_denial_and_invalid_bytes_out_of_site_findings` | nothing |
| BRW-09 | Values that a site issues, and a stored test account, never reach a prompt, a log or evidence | `values_that_a_target_issues_never_reach_a_prompt_or_the_evidence`<br>`a_signed_in_run_leaves_no_secret_behind` | nothing |

### Payments and credits

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| FIN-01 | A refund after use leaves a debt that new credits cover first | `debt_after_spend_and_release`<br>`concurrent_settlement_late_readback_and_debt` | sandbox refund |
| FIN-02 | Partial refunds take back a proportional part | `cumulative_partial_then_full_reversal` | sandbox refund |
| FIN-03 | A late or lost payment message is still credited once | `a_payment_delivered_after_the_checkout_expired_still_counts`<br>`the_poller_finds_a_dropped_payment_once_and_later_its_refund` | sandbox purchase |
| FIN-04 | Coupons to 50% are granted and recorded. Deeper ones and other currencies wait for an operator | `coupons_are_granted_recorded_and_flagged_but_deep_cuts_wait` | sandbox coupon |
| FIN-05 | A plan change follows the plan that was paid | `plan_change_failed_renewal_grace_and_recovery` | sandbox plan change |
| FIN-06 | Membership messages that arrive early wait for the account link | `membership_order_expiry_and_access` | nothing |
| FIN-07 | Limits come from the active plan. Credits stay usable while the workspace exists | `membership_order_expiry_and_access`<br>browser: settings and billing work and say what is true | sandbox expiry |
| FIN-08 | Financial records outlive a closed workspace under a pseudonym | `closing_a_workspace_cancels_erases_and_keeps_the_books` | legal review of the period |
| FIN-09 | A dispute holds credits, and a won dispute returns them | `dispute_hold_finality_and_replay` | sandbox dispute |
| FIN-10 | The provider's own time orders messages | `membership_order_expiry_and_access`<br>`whop_webhook_signature_valid_and_rejects_tampering_and_replay` | a real Whop message |
| FIN-11 | Renewal, failed payment with five days of grace, recovery and expiry | `plan_change_failed_renewal_grace_and_recovery`<br>`membership_order_expiry_and_access` | sandbox renewal |
| FIN-12 | Production gives no starter credits. The test grant is in the ledger, and books are compared daily | `a_new_workspace_reconciles_with_its_ledger` | decide on a trial offer |
| FIN-13 | Operators correct credits with a reason. Large corrections need a second person | `operator_corrections_need_a_second_person_above_the_limit`<br>`console_is_read_only_and_never_sees_session_tokens` | nothing |
| FIN-14 | Production refuses to start with the Whop sandbox | `each_misconfiguration_stops_the_start_with_its_name` | nothing |

### Model spend

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| ECO-01 | Limits roll over with time instead of counting for ever | `thirty_days_period_rollover_preserves_open_exposure`<br>`paid_credits_raise_the_workspace_cap` | nothing |
| ECO-02 | The limit of a run follows the credits paid for it | `partitions_never_exceed_funded_credits`<br>`the_documented_settings_can_fund_a_run_of_every_size` | nothing |
| ECO-03 | A seat is charged only when the application decided its result | `a_failed_attempt_with_saved_seats_continues_and_one_without_them_refunds`<br>`absorption_excludes_open_reservations_and_reports_unknown` | live failure rate |
| ECO-04 | An overrun stops its own workspace | `overrun_blocks_only_affected_workspace`<br>`an_overrun_pauses_its_own_workspace_until_it_spreads` | nothing |
| ECO-05 | Fifty workspaces reserve at once without passing a limit, and history does not slow it | `concurrent_reservations_from_many_workspaces_never_pass_the_global_cap`<br>`totals_match_the_ledger_and_checks_do_not_scan_history` | nothing |
| ECO-06 | Each kind of model call is reserved and recorded | `workspace_run_and_instant_caps_apply_to_discovery_interview_and_judge`<br>`a_finished_run_includes_ten_questions_answered_by_the_worker` | nothing |
| ECO-07 | An old unsettled call raises an alert, and an operator settles it with a record | `each_fault_shows_in_the_figures`<br>`restart_keeps_unresolved_reservation_and_verified_receipt_settles_once` | the historical hold of $0.028880 stays open until the provider's bill shows it |
| ECO-08 | Each call is settled at the prices it started with | `unknown_tariff_output_limits_and_schema_failures`<br>`a_request_is_settled_at_the_prices_it_started_with` | price check on the release date |

### Worker and queue

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| WRK-01 | The worker survives a short database failure and exits after a long one | `only_idle_poll_recovers_and_drain_finishes_active_job`<br>`a_worker_without_its_database_exits_so_that_the_host_restarts_it` | managed database failover |
| WRK-02 | After a crash the next worker continues and repeats no finished persona | `a_killed_worker_loses_one_seat_and_its_replacement_finishes_the_run`<br>`interrupted_active_seat_is_never_admitted_twice` | nothing |
| WRK-03 | On shutdown the worker finishes its run | `only_idle_poll_recovers_and_drain_finishes_active_job` | nothing |
| WRK-04 | The database clock decides who holds a job | `worker_block_clock_skew_and_lease_loss`<br>`running_handler_aborts_within_one_heartbeat_on_owner_loss` | nothing |
| WRK-05 | Paid work starts first, workspaces take turns, and a small container opens fewer browsers | `a_crowded_queue_starts_paid_work_first_and_the_second_workspace_next`<br>`a_small_container_pauses_new_browsers_and_ignores_file_cache` | nothing |
| WRK-06 | Cancelling closes the network connections within two seconds | `cancel_closes_private_worker_socket_and_settles_once` | nothing |
| WRK-07 | One failed persona or check does not end the run, and the report names it | `schema_failure_is_local_and_visited_page_evidence_survives`<br>`a_page_that_never_yields_is_left_and_the_next_page_works`<br>`a_driver_that_dies_does_not_fail_the_sessions_after_it` | nothing |
| WRK-08 | Database and storage agree in both directions, and evidence verifies with the public key | `storage_that_fails_during_a_run_leaves_no_reference_without_bytes`<br>`unindexed_objects_are_collected_but_never_live_or_indexed_ones`<br>`a_third_party_needs_only_the_published_key` | nothing |
| WRK-09 | Settlement happens once, whoever recovers the run | `concurrent_recovery_settles_a_run_once`<br>`settlement_is_idempotent_and_pending_cancellation_releases_balance` | nothing |
| WRK-10 | Two API processes and two workers share the work | `two_api_replicas_and_two_workers_share_the_work`<br>`two_worker_single_delivery_for_100_jobs` | several hosts |

### Operations

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| OPS-01 | Each unsafe setting stops the start and is named | `each_misconfiguration_stops_the_start_with_its_name` | nothing |
| OPS-02 | Dependencies have hashes, images have digests, and CI scans them | `the_locks_satisfy_every_declared_dependency`<br>`every_image_is_named_by_digest`<br>`every_ci_action_is_named_by_commit` | signed images, once releases are published |
| OPS-03 | Evidence can live in S3 storage | `write_read_verify_and_missing`<br>`a_key_cannot_leave_its_workspace`<br>`orphans_beyond_the_first_part_are_removed` | a real S3 server. Only an emulator was used |
| OPS-04 | Backups restore to a chosen minute, and evidence expires on schedule | `a_lost_database_returns_to_the_minute_before_the_loss`<br>`evidence_expires_on_the_workspaces_own_schedule` | a drill in staging |
| OPS-05 | The proxy passes the real client address, and large bodies are refused early | `only_a_trusted_proxy_may_name_the_client`<br>`an_oversized_body_is_refused_before_it_is_parsed` | TLS scan |
| OPS-06 | A fresh and an upgraded database are identical | `an_upgraded_installation_equals_a_fresh_one_and_the_models` | nothing |
| OPS-07 | Each fault shows in the figures and fires its alert | `each_fault_shows_in_the_figures`<br>`every_alert_rule_fires_for_its_fault_and_is_quiet_otherwise`<br>`logs_are_structured_and_hold_no_private_value` | on-call route |
| OPS-08 | Readiness covers the database and storage | `unavailable_database_fails_readiness`<br>`readiness_covers_storage` | nothing |
| OPS-09 | Five hundred live views leave the API quick, and lists arrive in pages | `five_hundred_live_views_leave_the_api_responsive`<br>`1000_findings_arrive_in_pages_and_exports_stay_complete` | load test of the deployment |
| OPS-10 | Repeated reads check the evidence once. An export always checks it again | `repeated_reads_hash_the_evidence_once_and_never_trust_a_failure`<br>`every_export_agrees_with_the_signed_evidence_and_none_looks_clean_without_it` | nothing |
| OPS-11 | Production images leave out tests, evaluations and the practice site | `images_leave_out_tests_evaluations_and_the_practice_site`<br>`production_and_evaluation_code_stay_separate`<br>`retired_evaluation_switches_stop_a_production_start` | nothing |
| OPS-12 | The queue lets workers be added | `two_api_replicas_and_two_workers_share_the_work` | autoscaling on several hosts |
| OPS-13 | Contact data is replaced before a prompt, evidence or a log. A workspace can refuse model processing | `a_whole_run_sends_and_stores_no_personal_data`<br>`a_workspace_can_refuse_model_processing`<br>`contact_details_are_recognised` | legal review |
| OPS-14 | Secrets are mounted files | `secrets_are_read_from_files`<br>`production_containers_hold_no_secret_in_their_environment` | nothing |

### Frontend

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| FE-01 | The live page shows the events that the worker sends | `stream_replay_commit_order_scope_and_revocation`<br>browser: a run goes from the form to a report that shows what was found | nothing |
| FE-02 | A worker makes the PDF, and the page shows its state | `pdf_is_made_by_a_worker_and_served_only_when_it_matches_its_signature`<br>browser: reports download, and a worker makes the PDF | nothing |
| FE-03 | A worker runs load tests, and stopping works within two seconds | `load_needs_a_current_permission_and_stops_within_two_seconds`<br>browser: load runs only with a permission, and its result has no invented numbers | an owned staging target |
| FE-04 | A worker answers questions to a persona within a limit | `a_finished_run_includes_ten_questions_answered_by_the_worker`<br>browser: a persona shows its steps and answers a question | one live answer |
| FE-05 | Each missing picture has a reason | browser: renders tagged evidence and explicitly marks missing replay and images | nothing |
| FE-06 | The preview is a real admission that is rolled back | `the_preview_gives_the_answer_that_admission_would_give_and_leaves_nothing_behind` | nothing |
| FE-07 | Only a signed verdict shows as confirmed | browser: legacy replay and unsigned verdicts stay visible without confirmation | nothing |
| FE-08 | The settings page promises only what the software does | `closing_a_workspace_cancels_erases_and_keeps_the_books`<br>browser: settings and billing work and say what is true | nothing |
| FE-09 | Billing shows waiting, credited, failed and expired payments | `checkout_state_follows_signed_events_only`<br>browser: a customer who returns from the checkout sees each state of the payment | sandbox checkout |
| FE-10 | Owners manage people, accounts, webhooks and schedules | `a_person_joins_works_and_leaves_and_each_change_applies_at_once`<br>browser: the owner invites a colleague, who joins, switches workspace and is removed | nothing |
| FE-11 | Errors stay visible, and long lists are paged | browser: all 120 run reports are reachable in order<br>browser: 2,000 findings retain filtering with a bounded first render<br>browser: a server error stays visible for every kind of change | nothing |
| FE-12 | Only the marketplace page may be framed | browser: each page carries the policy for its route | Whop sandbox |
| FE-13 | A browser walks the whole product with a real API, worker and database | browser: a new customer adds a project, proves ownership and chooses what may be read<br>browser: a run goes from the form to a report that shows what was found | screen reader check |

### Across areas

| ID | What holds now | Proof | Still needs |
|---|---|---|---|
| XST-01 | Budgets for discovery, seats, checks and review are parts of what was paid | `partitions_never_exceed_funded_credits`<br>`each_of_twenty_seats_has_independent_spend` | measured cost |
| XST-02 | One policy decides by effect for personas, checks and replays | `hostile_page_cannot_reach_a_state_change`<br>`each_control_is_judged_by_what_it_does`<br>`observe_mode_treats_controls_as_mutations` | security review |
| XST-03 | No picture of a page is stored. Small pictures of a confirmed defect are masked and opt-in | `a_picture_hides_what_people_typed_or_published_and_exists_only_on_request` | privacy and legal review before use with customers |
| XST-04 | Checks and replays have their own part of the budget | `evidence_belongs_to_its_own_route_and_every_candidate_gets_a_replay_status`<br>`partitions_never_exceed_funded_credits` | measured replay time |
| XST-05 | A seat is the unit for recovery, charging and coverage | `a_killed_worker_loses_one_seat_and_its_replacement_finishes_the_run`<br>`every_seat_is_accounted_for` | nothing |
| XST-06 | Blocked requests go through one mechanism | `real_browser_keeps_denial_and_invalid_bytes_out_of_site_findings` | nothing |
| XST-07 | Orders in a page cannot raise an effect, a severity or a verdict | `an_obedient_model_cannot_carry_out_orders_from_the_page` | live hostile pages |
| XST-08 | A workflow stops at another host | `an_asset_host_serves_assets_and_is_never_visited_or_changed` | nothing |
| XST-09 | More than reading needs a current proof of ownership | `lapsed_grant_is_not_revived_by_new_ownership`<br>`only_a_verified_owner_can_set_the_scope` | nothing |
| XST-10 | Thirty days of synthetic use never meet a lifetime stop | `thirty_days_period_rollover_preserves_open_exposure` | measured cost |
| XST-11 | Production code imports no evaluation code | `production_and_evaluation_code_stay_separate`<br>`images_leave_out_tests_evaluations_and_the_practice_site` | nothing |
| XST-12 | Old and new runs both render | browser: legacy replay and unsigned verdicts stay visible without confirmation<br>browser: renders the actual lab, Lighthouse and field telemetry shapes | nothing |

## Acceptance criteria

### Access and tenancy

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| A-01 | Every tenant route answers each role, another workspace and an anonymous client as declared | verified offline | `authorization_inventory`<br>`protected_routes_reject_unauthenticated_clients` |
| A-02 | Requests run under a role that row rules bind | verified offline | `postgres_forced_rls_and_whop_idempotency_and_credit_ledger`<br>`service_role_reaches_only_its_tables` |
| A-03 | No indirect path reaches another workspace | verified offline | `concurrent_reservations_and_tenant_bound_inputs`<br>`stream_replay_commit_order_scope_and_revocation`<br>`companion_parallel_expiry_cap_and_peer` |
| A-04 | Session lifecycle | verified offline | `production_cookie_flags`<br>`logout_idle_absolute_and_privilege_rotation` |
| A-05 | Foreign origins cannot change anything | verified offline | `origin_checks_all_mutations_and_preflight` |
| A-06 | Marketplace tokens of another app are refused | verified offline | `marketplace_requires_signed_app_bound_identity` |
| A-07 | Proof of ownership | verified offline | `lapsed_grant_is_not_revived_by_new_ownership`<br>`domain_verification_uses_local_pinned_transport_without_following_redirects` |
| A-08 | Operator rights and audit | verified offline | `every_admin_action_audited_and_revoked` |
| A-09 | Closing a workspace | verified offline | `closing_a_workspace_cancels_erases_and_keeps_the_books` |
| A-10 | Response headers for each page | verified offline | `untrusted_title_stays_escaped_in_download`<br>browser: each page carries the policy for its route |
| A-11 | Real Google sign-in | open: external | Needs a real service, a deployment or a person |
| A-12 | Whop sandbox sign-in | open: external | Needs a real service, a deployment or a person |
| A-13 | Penetration test of staging | open: external | Needs a real service, a deployment or a person |

### Containment

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| B-01 | Private addresses in every spelling | verified offline | `no_spelling_of_a_private_address_passes_even_when_the_scope_lists_it`<br>`a_name_that_changes_its_address_reaches_only_the_address_that_was_checked` |
| B-02 | Files, browser pages and downloads | verified offline | `a_page_cannot_open_local_files_browser_pages_or_save_a_download` |
| B-03 | Effects in a read-only run | verified offline | `hostile_page_cannot_reach_a_state_change`<br>`contained_press_can_load_data_and_navigate` |
| B-04 | Orders in page text | verified offline | `an_obedient_model_cannot_carry_out_orders_from_the_page` |
| B-05 | Resource exhaustion | verified offline | `an_endless_body_stops_at_the_connection_and_session_budgets`<br>`a_thousand_held_connections_leave_the_worker_responsive`<br>`a_page_that_attacks_the_browser_is_left_in_time_and_the_neighbour_works`<br>`an_isolated_browser_that_takes_the_memory_is_ended_with_all_its_processes`<br>`a_small_file_that_unpacks_to_a_gigabyte_is_read_only_to_the_limit` |
| B-06 | Secrets after a signed-in run | verified offline | `a_signed_in_run_leaves_no_secret_behind` |
| B-07 | Nothing crosses from one run to the next | verified offline | `isolated_contexts_drop_state` |
| B-08 | Blocked requests are limitations | verified offline | `real_browser_keeps_denial_and_invalid_bytes_out_of_site_findings` |
| B-09 | Other hosts | verified offline | `an_asset_host_serves_assets_and_is_never_visited_or_changed` |
| B-10 | Live hostile pages with real models | open: external | Needs a real service, a deployment or a person |

### Payments

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| C-01 | Webhook checks | verified offline | `whop_webhook_signature_valid_and_rejects_tampering_and_replay`<br>`postgres_forced_rls_and_whop_idempotency_and_credit_ledger` |
| C-02 | One credit per payment | verified offline | `the_poller_finds_a_dropped_payment_once_and_later_its_refund`<br>`postgres_forced_rls_and_whop_idempotency_and_credit_ledger` |
| C-03 | Late payment | verified offline | `a_payment_delivered_after_the_checkout_expired_still_counts` |
| C-04 | Coupons, tax and currency | verified offline | `coupons_are_granted_recorded_and_flagged_but_deep_cuts_wait` |
| C-05 | Refund after use | verified offline | `debt_after_spend_and_release` |
| C-06 | Partial refund | verified offline | `cumulative_partial_then_full_reversal` |
| C-07 | Dispute | verified offline | `dispute_hold_finality_and_replay` |
| C-08 | Plan change | verified offline | `plan_change_failed_renewal_grace_and_recovery` |
| C-09 | Expiry | verified offline | `membership_order_expiry_and_access` |
| C-10 | Early membership messages | verified offline | `membership_order_expiry_and_access` |
| C-11 | Starter credits. Production gives none, so there is nothing to farm | verified offline | `a_new_workspace_reconciles_with_its_ledger` |
| C-12 | Books agree | verified offline | `a_new_workspace_reconciles_with_its_ledger`<br>`the_poller_finds_a_dropped_payment_once_and_later_its_refund` |
| C-13 | Return from the checkout | verified offline | `checkout_state_follows_signed_events_only`<br>browser: a customer who returns from the checkout sees each state of the payment |
| C-14 | Sandbox purchase with a message from Whop | open: external | Needs a real service, a deployment or a person |
| C-15 | Sandbox refund | open: external | Needs a real service, a deployment or a person |
| C-16 | Sandbox renewal, failed payment and cancellation | open: external | Needs a real service, a deployment or a person |
| C-17 | Sandbox dispute | open: external | Needs a real service, a deployment or a person |
| C-18 | First real transaction and refund | open: external | Needs a real service, a deployment or a person |

### Spend

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| D-01 | Budget parts | verified offline | `partitions_never_exceed_funded_credits` |
| D-02 | Limits roll over | verified offline | `thirty_days_period_rollover_preserves_open_exposure` |
| D-03 | An overrun stays in its workspace | verified offline | `overrun_blocks_only_affected_workspace` |
| D-04 | Fifty reservations at once | verified offline | `concurrent_reservations_from_many_workspaces_never_pass_the_global_cap`<br>`totals_match_the_ledger_and_checks_do_not_scan_history` |
| D-05 | Every model call is recorded | verified offline | `workspace_run_and_instant_caps_apply_to_discovery_interview_and_judge` |
| D-06 | Changed on purpose: an old hold raises an alert and an operator settles it. It is never released by itself, because the provider may have charged it | verified offline | `each_fault_shows_in_the_figures`<br>`restart_keeps_unresolved_reservation_and_verified_receipt_settles_once` |
| D-07 | Charges after a crash | verified offline | `a_killed_worker_loses_one_seat_and_its_replacement_finishes_the_run` |
| D-08 | Measured cost of live runs | open: external | Needs a real service, a deployment or a person |
| D-09 | Price check on the release date | open: external | Needs a real service, a deployment or a person |

### Reliability

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| E-01 | Database outage | verified offline | `only_idle_poll_recovers_and_drain_finishes_active_job`<br>`a_worker_without_its_database_exits_so_that_the_host_restarts_it` |
| E-02 | Killed worker | verified offline | `a_killed_worker_loses_one_seat_and_its_replacement_finishes_the_run` |
| E-03 | Orderly shutdown | verified offline | `only_idle_poll_recovers_and_drain_finishes_active_job` |
| E-04 | Job ownership | verified offline | `worker_block_clock_skew_and_lease_loss`<br>`running_handler_aborts_within_one_heartbeat_on_owner_loss` |
| E-05 | Two workers, 100 jobs | verified offline | `two_worker_single_delivery_for_100_jobs` |
| E-06 | Cancelling | verified offline | `cancel_closes_private_worker_socket_and_settles_once` |
| E-07 | Fair order | verified offline | `a_crowded_queue_starts_paid_work_first_and_the_second_workspace_next` |
| E-08 | Storage outage. Shown with an emulator that fails, not a real server | verified offline | `storage_that_fails_during_a_run_leaves_no_reference_without_bytes`<br>`unindexed_objects_are_collected_but_never_live_or_indexed_ones` |
| E-09 | Signed evidence | verified offline | `a_third_party_needs_only_the_published_key`<br>`signed_manifest_survives_restore_and_rejects_corruption` |
| E-10 | Managed database failover | open: external | Needs a real service, a deployment or a person |
| E-11 | Autoscaling | open: external | Needs a real service, a deployment or a person |

### Data

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| F-01 | Backup, loss and restore | verified offline | `a_lost_database_returns_to_the_minute_before_the_loss` |
| F-02 | Expiry of evidence | verified offline | `evidence_expires_on_the_workspaces_own_schedule` |
| F-03 | Key rotation | verified offline | `legacy_and_two_rotations` |
| F-04 | Personal data | verified offline | `a_whole_run_sends_and_stores_no_personal_data`<br>`a_page_with_personal_data_yields_only_placeholders` |
| F-05 | Scheduled backups in staging | open: external | Needs a real service, a deployment or a person |
| F-06 | Bucket policy | open: external | Needs a real service, a deployment or a person |
| F-07 | Legal sign-off of processors | open: external | Needs a real service, a deployment or a person |

### Frontend

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| G-01 | The whole product in a browser with a real API, worker and database, and scripted model answers | verified offline | browser: a new customer adds a project, proves ownership and chooses what may be read<br>browser: a run goes from the form to a report that shows what was found<br>browser: settings and billing work and say what is true |
| G-02 | Live events | verified offline | `stream_replay_commit_order_scope_and_revocation` |
| G-03 | Exports agree with the evidence | verified offline | `every_export_agrees_with_the_signed_evidence_and_none_looks_clean_without_it`<br>`pdf_is_made_by_a_worker_and_served_only_when_it_matches_its_signature` |
| G-04 | Old and new runs | verified offline | browser: legacy replay and unsigned verdicts stay visible without confirmation<br>browser: renders tagged evidence and explicitly marks missing replay and images |
| G-05 | No serious accessibility fault on a page with real data at 360, 768 and 1440 pixels in both themes. The journey checks this on every page | verified offline | browser: a run goes from the form to a report that shows what was found<br>browser: settings and billing work and say what is true |
| G-06 | Errors stay visible | verified offline | browser: a server error stays visible for every kind of change |
| G-07 | Long lists | verified offline | browser: all 120 run reports are reachable in order<br>browser: 2,000 findings retain filtering with a bounded first render |
| G-08 | Screen reader check | open: external | Needs a real service, a deployment or a person |

### Infrastructure

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| H-01 | Unsafe settings | verified offline | `each_misconfiguration_stops_the_start_with_its_name` |
| H-02 | Two clean builds hold the same parts | verified in CI | CI step "A second clean build holds the same parts", for all four images |
| H-03 | The scan refuses a package with a known weakness | verified in CI | CI step "The same check refuses a package with a known weakness", and no serious weakness with a fix in the four images |
| H-04 | Database upgrades | verified offline | `an_upgraded_installation_equals_a_fresh_one_and_the_models`<br>`additive_membership_upgrade` |
| H-05 | Readiness | verified offline | `unavailable_database_fails_readiness` |
| H-06 | Alerts | verified offline | `each_fault_shows_in_the_figures`<br>`every_alert_rule_fires_for_its_fault_and_is_quiet_otherwise` |
| H-07 | 500 live views | verified offline | `five_hundred_live_views_leave_the_api_responsive` |
| H-08 | Secrets | verified offline | `secrets_are_read_from_files`<br>`production_containers_hold_no_secret_in_their_environment` |
| H-09 | TLS scan of the deployed host | open: external | Needs a real service, a deployment or a person |
| H-10 | Network separation | open: external | Needs a real service, a deployment or a person |
| H-11 | On-call route | open: external | Needs a real service, a deployment or a person |
| H-12 | Recovery in another region | open: external | Needs a real service, a deployment or a person |

### Quality

| ID | Criterion | State | Proof or missing step |
|---|---|---|---|
| I-01 | All offline tests of the work packages | verified offline | `all_nine_engines_against_proving_ground_and_exporters`<br>`unified_worker_runs_twenty_scheduled_personas_offline`<br>browser: a run goes from the form to a report that shows what was found |
| I-02 | Blinded live validation | open: external | Needs a real service, a deployment or a person |

## Tests that were removed or changed

A changed test can hide a fault, so each one is listed.

**Removed with the code that they tested.** The evaluation switches left the production path. With them went
`test_playground_scope_only_admits_pinned_static_payloads`,
`test_validation_serializes_and_reuses_only_receipted_headroom`,
`test_discovery_rejection_preserves_signed_reason_without_starting_personas`,
`test_one_versioned_private_admission_after_the_named_discovery_failure`,
`test_validation_scopes_and_exact_financial_envelopes`, `test_switch_holdout_scope_and_budget_are_bounded`,
five tests of the pattern-library pages and one test of a resource pause.

**Replaced**

| Before | Now |
|---|---|
| The benchmark matched findings by words in their titles | A scorer matches by structure and imports nothing from the product |
| `e2e.spec.ts` with a simulated API | `journey.spec.ts` with a real API, worker and database |
| Two checks that looked for words in an export or a title | Checks of the rule and the cause |
| A check for one storage type | A table of unsafe settings, each of which stops the start |

**Changed expectations**

| Area | Now expected |
|---|---|
| Companion links | Work without an account. An unknown link gives 404. Caps, throttling and expiry limit them |
| Late payment messages | Grant the credits if a checkout matches |
| Persona questions | Are accepted at once and answered by the worker |
| Test sign-in | Its credits are in the ledger |
| Hidden instruction text in a page | Is a finding. Visible text is not |
| Occlusion, payments, components | Are checked by cause and place, not by title |
| Interrupted run | The interruption is a real cancellation |
| Long reports | Arrive in pages. A test asserts that no request loads every finding |
| Held connections | The proxy's own count is used |
| Marketplace tokens | Use the algorithm that Whop publishes |
| Schema comparison | Ignores rights on columns that were dropped |

## Decisions that differ from the review

- **Old model reservations are never released automatically** (D-06). The provider may have charged them, so an
  operator settles each one with a record.
- **Models get no pictures** (IND-07). Pictures can hold personal data, and that needs a legal review first.
- **Production gives no starter credits** (C-11). A trial offer is a product decision for the owner.
- **An interrupted paid seat is not repeated.** Its work may have been charged by the model provider. The customer
  does not pay for it.
