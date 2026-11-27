"""单实例 SQLite 数据库（v1 干净基线）；事务中禁止进行模型或网络等待。"""
# ruff: noqa: E501

import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from threading import RLock
from typing import Any

from mkbot.domain.errors import UnsupportedSchema

SCHEMA_VERSION = 1

SCHEMA = BASELINE_SCHEMA = """
CREATE TABLE characters (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, self_id TEXT NOT NULL,
    phase TEXT NOT NULL DEFAULT 'awake', paused INTEGER NOT NULL DEFAULT 0,
    version INTEGER NOT NULL DEFAULT 1, sleep_plan TEXT, wake_at TEXT,
    health TEXT NOT NULL DEFAULT 'healthy', updated_at TEXT NOT NULL
);
CREATE TABLE events (
    id TEXT PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL, sender_id TEXT NOT NULL, kind TEXT NOT NULL,
    payload TEXT NOT NULL, occurred_at TEXT NOT NULL, received_at TEXT NOT NULL,
    UNIQUE(source, external_id)
);
CREATE TABLE inbox (
    event_id TEXT PRIMARY KEY REFERENCES events(id), status TEXT NOT NULL DEFAULT 'pending',
    decision TEXT, reason TEXT, reviewed_at TEXT, revisit_at TEXT,
    recalled_at TEXT, recalled_by TEXT
, review_count INTEGER NOT NULL DEFAULT 0, review_activity_id TEXT REFERENCES activities(id), recovery_root_id TEXT REFERENCES activities(id));
CREATE TABLE activities (
    id TEXT PRIMARY KEY, root_id TEXT NOT NULL, parent_id TEXT REFERENCES activities(id),
    kind TEXT NOT NULL, goal TEXT NOT NULL, origin TEXT NOT NULL,
    conversation_id TEXT, status TEXT NOT NULL DEFAULT 'queued', priority INTEGER NOT NULL,
    due_at TEXT, checkpoint TEXT NOT NULL DEFAULT '{}', version INTEGER NOT NULL DEFAULT 1,
    steps INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
, trigger_event_ids TEXT NOT NULL DEFAULT '[]', pause_requested INTEGER NOT NULL DEFAULT 0);
CREATE TABLE work (
    id TEXT PRIMARY KEY, activity_id TEXT REFERENCES activities(id), kind TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE deliveries (
    id TEXT PRIMARY KEY, action_key TEXT NOT NULL UNIQUE,
    activity_id TEXT REFERENCES activities(id), conversation_id TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    work_id TEXT REFERENCES work(id), receipt TEXT, error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
, memory_refs TEXT NOT NULL DEFAULT '[]', sent_at TEXT);
CREATE TABLE audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_type TEXT NOT NULL,
    entity_id TEXT NOT NULL, data TEXT NOT NULL, occurred_at TEXT NOT NULL
);
CREATE TABLE config_revisions (
    name TEXT NOT NULL, revision INTEGER NOT NULL, content TEXT NOT NULL,
    created_at TEXT NOT NULL, restored_from INTEGER, PRIMARY KEY(name, revision)
);
CREATE TABLE budget_limits (
    scope TEXT NOT NULL, metric TEXT NOT NULL, limit_value INTEGER NOT NULL CHECK(limit_value>=0),
    PRIMARY KEY(scope, metric)
);
CREATE TABLE reservations (
    id TEXT NOT NULL, scope TEXT NOT NULL, metric TEXT NOT NULL,
    reserved INTEGER NOT NULL CHECK(reserved>=0), actual INTEGER CHECK(actual>=0),
    state TEXT NOT NULL DEFAULT 'reserved', created_at TEXT NOT NULL,
    PRIMARY KEY(id, scope, metric),
    FOREIGN KEY(scope,metric) REFERENCES budget_limits(scope,metric)
);
CREATE TABLE model_calls (
    id TEXT PRIMARY KEY, activity_id TEXT NOT NULL REFERENCES activities(id),
    request_key TEXT NOT NULL, fingerprint TEXT NOT NULL, role TEXT NOT NULL,
    route_revision INTEGER NOT NULL, provider TEXT NOT NULL, model TEXT NOT NULL,
    attempt INTEGER NOT NULL, work_id TEXT NOT NULL REFERENCES work(id),
    status TEXT NOT NULL, error_kind TEXT, response TEXT, usage TEXT, prices TEXT NOT NULL,
    started_at TEXT NOT NULL, finished_at TEXT, elapsed_ms INTEGER, retry_at TEXT, usage_source TEXT, provider_request_id TEXT, operation TEXT NOT NULL DEFAULT 'chat',
    UNIQUE(activity_id,request_key,attempt)
);
CREATE TABLE tool_calls (
    id TEXT PRIMARY KEY, activity_id TEXT NOT NULL REFERENCES activities(id),
    invocation_key TEXT NOT NULL, fingerprint TEXT NOT NULL, tool TEXT NOT NULL,
    work_id TEXT NOT NULL REFERENCES work(id), status TEXT NOT NULL,
    result TEXT, started_at TEXT NOT NULL, finished_at TEXT, evidence_kind TEXT NOT NULL DEFAULT 'none', arguments TEXT, effect TEXT, plugin_binding TEXT,
    UNIQUE(activity_id,invocation_key)
);
CREATE TABLE plugin_values (
    plugin TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
    value TEXT NOT NULL, updated_at TEXT NOT NULL,
    PRIMARY KEY(plugin,scope,key)
);
CREATE TABLE run_guards (
    root_id TEXT PRIMARY KEY REFERENCES activities(id), limits TEXT NOT NULL,
    deadline_at TEXT NOT NULL, started_at TEXT NOT NULL
, paused_at TEXT, context_refreshes INTEGER NOT NULL DEFAULT 0);
CREATE TABLE run_steps (
    root_id TEXT NOT NULL REFERENCES activities(id), step_key TEXT NOT NULL,
    PRIMARY KEY(root_id,step_key)
);
CREATE TABLE run_progress (
    root_id TEXT NOT NULL REFERENCES activities(id), fingerprint TEXT NOT NULL,
    occurrences INTEGER NOT NULL, PRIMARY KEY(root_id,fingerprint)
);
CREATE TABLE memory_sources (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, actor_id TEXT NOT NULL,
    conversation_id TEXT, use_scope TEXT NOT NULL, disclosure_scope TEXT NOT NULL,
    occurred_at TEXT NOT NULL, independent INTEGER NOT NULL, content TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE memories (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, subjects TEXT NOT NULL, content TEXT NOT NULL,
    tier TEXT NOT NULL, bucket TEXT NOT NULL DEFAULT 'fifo', origin_scope TEXT NOT NULL,
    use_scope TEXT NOT NULL, disclosure_scope TEXT NOT NULL, confidence TEXT NOT NULL,
    importance REAL NOT NULL, occurred_at TEXT NOT NULL, valid_from TEXT NOT NULL,
    valid_until TEXT, status TEXT NOT NULL DEFAULT 'active', revision INTEGER NOT NULL DEFAULT 1,
    activation REAL NOT NULL DEFAULT 0, activation_at TEXT NOT NULL,
    last_used_at TEXT, protected_until TEXT, superseded_by TEXT REFERENCES memories(id),
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE memory_evidence (
    memory_id TEXT NOT NULL REFERENCES memories(id),
    source_id TEXT NOT NULL REFERENCES memory_sources(id), role TEXT NOT NULL DEFAULT 'legacy' CHECK(role IN ('content','scope','legacy')),
    PRIMARY KEY(memory_id,source_id)
);
CREATE TABLE memory_derivations (
    parent_id TEXT NOT NULL REFERENCES memories(id), child_id TEXT NOT NULL REFERENCES memories(id), kind TEXT NOT NULL DEFAULT 'content',
    PRIMARY KEY(parent_id,child_id)
);
CREATE TABLE memory_versions (
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    snapshot TEXT NOT NULL, changed_at TEXT NOT NULL, PRIMARY KEY(memory_id,revision)
);
CREATE TABLE memory_selections (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    memory_id TEXT NOT NULL REFERENCES memories(id),
    revision INTEGER NOT NULL, claimed_purpose TEXT,
    PRIMARY KEY(activity_id,memory_id,revision)
);
CREATE TABLE memory_uses (
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    root_id TEXT NOT NULL REFERENCES activities(id), trigger_source_id TEXT NOT NULL,
    purpose TEXT NOT NULL, reward REAL NOT NULL, used_at TEXT NOT NULL,
    PRIMARY KEY(memory_id,revision,root_id), UNIQUE(memory_id,revision,trigger_source_id)
);
CREATE TABLE memory_use_triggers (
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    trigger_source_id TEXT NOT NULL REFERENCES memory_sources(id),
    root_id TEXT NOT NULL REFERENCES activities(id),
    PRIMARY KEY(memory_id,revision,trigger_source_id)
);
CREATE TABLE memory_suppression (
    source_id TEXT PRIMARY KEY REFERENCES memory_sources(id), forgotten_at TEXT NOT NULL
);
CREATE TABLE context_invalidations (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    reason TEXT NOT NULL, occurred_at TEXT NOT NULL
);
CREATE TABLE activity_sources (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    source_id TEXT NOT NULL REFERENCES memory_sources(id),
    PRIMARY KEY(activity_id,source_id)
);
CREATE TABLE plugin_source_refs (
    plugin TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
    source_id TEXT NOT NULL REFERENCES memory_sources(id),
    PRIMARY KEY(plugin,scope,key,source_id)
);
CREATE TABLE plugin_memory_refs (
    plugin TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    PRIMARY KEY(plugin,scope,key,memory_id)
);
CREATE TABLE scheduler_state (
    id TEXT PRIMARY KEY, next_idle_at TEXT NOT NULL, next_dispatch_at TEXT,
    idle_day TEXT NOT NULL, idle_started INTEGER NOT NULL DEFAULT 0,
    chat_burst INTEGER NOT NULL DEFAULT 0, wake_cutoff INTEGER,
    last_reason TEXT NOT NULL DEFAULT '尚未启用调度', updated_at TEXT NOT NULL
, prefer_ordinary_chat INTEGER NOT NULL DEFAULT 0);
CREATE TABLE scheduler_jobs (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id), lane TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready', reason TEXT NOT NULL,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE inbox_leases (
    event_id TEXT PRIMARY KEY REFERENCES events(id),
    activity_id TEXT NOT NULL REFERENCES activities(id)
);
CREATE TABLE activity_decisions (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id), kind TEXT NOT NULL,
    payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL
);
CREATE TABLE activity_plans (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    next_step TEXT NOT NULL, progress TEXT NOT NULL DEFAULT '',
    last_result TEXT NOT NULL DEFAULT '',
    creator_id TEXT REFERENCES activities(id), creation_key TEXT, deadline_at TEXT, acceptance_criteria TEXT NOT NULL DEFAULT '', completion_mode TEXT NOT NULL DEFAULT 'reported', beneficiary_id TEXT, commitment_note TEXT NOT NULL DEFAULT '', announcement_text TEXT NOT NULL DEFAULT '', announcement_delivery_id TEXT REFERENCES deliveries(id), fulfillment_delivery_id TEXT REFERENCES deliveries(id), completion_note TEXT NOT NULL DEFAULT '', completion_receipt TEXT NOT NULL DEFAULT '', terms_revision INTEGER NOT NULL DEFAULT 1, progress_terms_revision INTEGER NOT NULL DEFAULT 1, run_limit_base INTEGER, feedback_revision INTEGER NOT NULL DEFAULT 0, announcement_activity_id TEXT REFERENCES activities(id),
    UNIQUE(creator_id,creation_key)
);
CREATE TABLE plan_runs (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    applied INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE people (
    subject_id TEXT PRIMARY KEY, label TEXT NOT NULL DEFAULT '',
    version INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE relationship_changes (
    id TEXT PRIMARY KEY, subject_id TEXT NOT NULL REFERENCES people(subject_id),
    kind TEXT NOT NULL, memory_id TEXT NOT NULL REFERENCES memories(id),
    memory_revision INTEGER NOT NULL,
    activity_id TEXT REFERENCES activities(id), root_id TEXT REFERENCES activities(id),
    status TEXT NOT NULL, requested TEXT NOT NULL DEFAULT '{}', baseline_id TEXT,
    familiarity REAL NOT NULL DEFAULT 0, affinity REAL NOT NULL DEFAULT 0,
    trust REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, applied_at TEXT,
    UNIQUE(root_id,subject_id)
);
CREATE TABLE relationship_triggers (
    subject_id TEXT NOT NULL REFERENCES people(subject_id),
    event_id TEXT NOT NULL REFERENCES events(id),
    change_id TEXT NOT NULL REFERENCES relationship_changes(id), PRIMARY KEY(subject_id,event_id)
);
CREATE TABLE chat_conversations (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE assets (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, name TEXT NOT NULL,
    mime TEXT NOT NULL, kind TEXT NOT NULL, size INTEGER NOT NULL,
    sha256 TEXT NOT NULL, vision INTEGER NOT NULL DEFAULT 0,
    source_ref TEXT, created_at TEXT NOT NULL
);
CREATE TABLE memory_consolidation_sources (
    source_ref TEXT PRIMARY KEY, audience TEXT NOT NULL,
    source_activity_id TEXT, observed_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending', job_id TEXT,
    blocked_revision INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE memory_consolidation_jobs (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id), audience TEXT NOT NULL,
    manual INTEGER NOT NULL DEFAULT 0, source_refs TEXT NOT NULL,
    settings TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready', attempts INTEGER NOT NULL DEFAULT 0,
    created_count INTEGER NOT NULL DEFAULT 0, duplicate_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE memory_consolidation_outputs (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    memory_id TEXT NOT NULL REFERENCES memories(id),
    created INTEGER NOT NULL,
    PRIMARY KEY(activity_id,memory_id)
);
CREATE TABLE activity_context_refs (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    source_activity_id TEXT NOT NULL REFERENCES activities(id),
    source_version INTEGER NOT NULL,
    historical INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(activity_id,source_activity_id),
    CHECK(activity_id != source_activity_id)
);
CREATE TABLE body_state (
    id TEXT PRIMARY KEY, state TEXT NOT NULL, edit_revision INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE body_effects (
    key TEXT PRIMARY KEY, kind TEXT NOT NULL, occurred_at TEXT NOT NULL,
    energy_delta REAL NOT NULL, social_delta REAL NOT NULL,
    unmeasured INTEGER NOT NULL DEFAULT 0, detail TEXT NOT NULL,
    config_revision INTEGER NOT NULL
);
CREATE TABLE affect_state (id TEXT PRIMARY KEY, edit_revision INTEGER NOT NULL);
CREATE TABLE affect_changes (
    id TEXT PRIMARY KEY, kind TEXT NOT NULL, memory_id TEXT NOT NULL REFERENCES memories(id),
    memory_revision INTEGER NOT NULL, activity_id TEXT REFERENCES activities(id),
    root_id TEXT UNIQUE, status TEXT NOT NULL, signal TEXT NOT NULL,
    requested TEXT NOT NULL, manual_revision INTEGER NOT NULL,
    valence REAL NOT NULL DEFAULT 0, tension REAL NOT NULL DEFAULT 0,
    curiosity REAL NOT NULL DEFAULT 0, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
    half_life_hours REAL NOT NULL, applied_at TEXT
);
CREATE TABLE affect_triggers (
    source_ref TEXT PRIMARY KEY, change_id TEXT NOT NULL REFERENCES affect_changes(id)
);
CREATE TABLE memory_comparisons (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    scope_only INTEGER NOT NULL, acknowledged_holds TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY(activity_id,memory_id)
);
CREATE TABLE memory_reviews (
    id TEXT PRIMARY KEY, activity_id TEXT REFERENCES activities(id),
    candidate_id TEXT NOT NULL REFERENCES memories(id), candidate_revision INTEGER NOT NULL,
    existing_id TEXT NOT NULL REFERENCES memories(id), existing_revision INTEGER NOT NULL,
    relation TEXT NOT NULL, reason TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    revision INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL, resolved_at TEXT,
    resolution_reason TEXT NOT NULL DEFAULT '', result_id TEXT REFERENCES memories(id)
);
CREATE TABLE plan_dependencies (
    plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    prerequisite_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    snapshot_version INTEGER,
    PRIMARY KEY(plan_id,prerequisite_id), CHECK(plan_id!=prerequisite_id)
);
CREATE TABLE plan_evidence (
    plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    source_id TEXT NOT NULL REFERENCES memory_sources(id),
    activity_id TEXT NOT NULL REFERENCES activities(id),
    recorded_at TEXT NOT NULL, terms_revision INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY(plan_id,source_id,terms_revision)
);
CREATE TABLE plan_changes (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    kind TEXT NOT NULL, status TEXT NOT NULL, revision INTEGER NOT NULL DEFAULT 1,
    base_terms_revision INTEGER NOT NULL, previous_terms TEXT NOT NULL,
    proposed_terms TEXT NOT NULL, reason TEXT NOT NULL, notice_text TEXT NOT NULL,
    creator_id TEXT REFERENCES activities(id), creation_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL,
    notice_activity_id TEXT REFERENCES activities(id),
    notice_delivery_id TEXT REFERENCES deliveries(id),
    response_event_id TEXT REFERENCES events(id), response_actor TEXT,
    resolution_kind TEXT, response_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL, expires_at TEXT, resolved_at TEXT,
    UNIQUE(plan_id,creation_key)
);
CREATE TABLE root_budgets (
    root_id TEXT PRIMARY KEY REFERENCES activities(id),
    revision INTEGER NOT NULL DEFAULT 1,
    base_limits TEXT NOT NULL, limits TEXT NOT NULL, execution_settings TEXT NOT NULL,
    source TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE root_budget_changes (
    id TEXT PRIMARY KEY, root_id TEXT NOT NULL REFERENCES root_budgets(root_id),
    basis_activity_id TEXT NOT NULL REFERENCES activities(id),
    kind TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    grant_id TEXT REFERENCES root_budget_changes(id),
    plan_id TEXT REFERENCES activity_plans(activity_id),
    delta TEXT NOT NULL, before_limits TEXT NOT NULL, after_limits TEXT NOT NULL,
    usage_snapshot TEXT NOT NULL,
    reason TEXT NOT NULL, redacted INTEGER NOT NULL DEFAULT 0,
    policy_revision INTEGER NOT NULL, created_at TEXT NOT NULL,
    UNIQUE(root_id,request_id)
);
CREATE TABLE root_budget_blocks (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    root_id TEXT NOT NULL REFERENCES activities(id),
    scope TEXT, metric TEXT, limit_value INTEGER, used REAL, requested REAL,
    reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE model_usage_reviews (
    call_id TEXT PRIMARY KEY REFERENCES model_calls(id), request_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL, usage TEXT NOT NULL, reason TEXT NOT NULL,
    redacted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE commitment_feedback (
    id TEXT PRIMARY KEY, plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    terms_revision INTEGER NOT NULL, revision INTEGER NOT NULL, kind TEXT NOT NULL,
    note TEXT NOT NULL, actor_kind TEXT NOT NULL,
    source_ref TEXT NOT NULL REFERENCES memory_sources(id),
    event_id TEXT REFERENCES events(id), delivery_id TEXT REFERENCES deliveries(id),
    request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, created_at TEXT NOT NULL,
    redacted INTEGER NOT NULL DEFAULT 0,
    resolved_by TEXT REFERENCES commitment_feedback(id),
    UNIQUE(plan_id,revision), UNIQUE(plan_id,request_id)
);
CREATE TABLE commitment_followups (
    plan_id TEXT PRIMARY KEY REFERENCES activity_plans(activity_id),
    feedback_id TEXT NOT NULL REFERENCES commitment_feedback(id),
    creator_id TEXT REFERENCES activities(id), creation_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL, UNIQUE(feedback_id,creation_key)
);
CREATE TABLE activity_commitment_refs (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
    terms_revision INTEGER NOT NULL, feedback_revision INTEGER NOT NULL,
    historical INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(activity_id,plan_id)
);
CREATE TABLE outreach_requests (
    id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL REFERENCES outreach_targets(conversation_id),
    root_id TEXT NOT NULL REFERENCES activities(id), creator_id TEXT REFERENCES activities(id),
    request_key TEXT NOT NULL UNIQUE, request_fingerprint TEXT NOT NULL,
    kind TEXT NOT NULL, memories TEXT NOT NULL, content_key TEXT NOT NULL,
    rationale TEXT NOT NULL, decision_reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'waiting', revision INTEGER NOT NULL DEFAULT 1,
    activity_id TEXT NOT NULL REFERENCES activities(id), reviews INTEGER NOT NULL DEFAULT 1,
    not_before TEXT NOT NULL, expires_at TEXT NOT NULL, delivery_id TEXT REFERENCES deliveries(id),
    last_reason TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
, share_claims TEXT NOT NULL DEFAULT '{}', merged_into TEXT REFERENCES outreach_requests(id));
CREATE TABLE outreach_runs (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    request_id TEXT NOT NULL REFERENCES outreach_requests(id),
    target_revision INTEGER, event_sequence INTEGER, applied INTEGER NOT NULL DEFAULT 0
, comparison_refs TEXT);
CREATE TABLE outreach_seen_targets (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    conversation_id TEXT NOT NULL REFERENCES outreach_targets(conversation_id),
    target_revision INTEGER NOT NULL, PRIMARY KEY(activity_id,conversation_id)
);
CREATE TABLE curiosity_questions (
    plan_id TEXT PRIMARY KEY REFERENCES activity_plans(activity_id),
    revision INTEGER NOT NULL DEFAULT 1, question_key TEXT NOT NULL,
    reason TEXT NOT NULL, interest_id TEXT REFERENCES memories(id), interest_revision INTEGER,
    basis_kind TEXT NOT NULL, basis_refs TEXT NOT NULL DEFAULT '[]',
    persona_interest TEXT NOT NULL DEFAULT '', persona_revision INTEGER,
    parent_question_id TEXT REFERENCES curiosity_questions(plan_id),
    resolution_memory_id TEXT REFERENCES memories(id), resolution_memory_revision INTEGER,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE curiosity_open_keys (
    request_key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
    question_id TEXT NOT NULL REFERENCES curiosity_questions(plan_id)
);
CREATE TABLE curiosity_updates (
    id TEXT PRIMARY KEY, question_id TEXT NOT NULL REFERENCES curiosity_questions(plan_id),
    activity_id TEXT REFERENCES activities(id), request_key TEXT NOT NULL UNIQUE,
    fingerprint TEXT NOT NULL, question_revision INTEGER NOT NULL,
    kind TEXT NOT NULL, note TEXT NOT NULL DEFAULT '',
    attempt_step TEXT NOT NULL DEFAULT '', conditions TEXT NOT NULL DEFAULT '{}',
    memory_id TEXT REFERENCES memories(id), memory_revision INTEGER,
    resolves INTEGER NOT NULL DEFAULT 0, status TEXT NOT NULL,
    origin TEXT NOT NULL, created_at TEXT NOT NULL, applied_at TEXT
);
CREATE TABLE curiosity_selections (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    question_id TEXT NOT NULL REFERENCES curiosity_questions(plan_id),
    revision INTEGER NOT NULL, historical INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(activity_id,question_id)
);
CREATE TABLE activity_prompt_layout (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    layout TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE model_input_snapshots (
    call_id TEXT PRIMARY KEY REFERENCES model_calls(id),
    activity_id TEXT NOT NULL REFERENCES activities(id),
    status TEXT NOT NULL, payload TEXT, sections TEXT NOT NULL,
    provenance TEXT, metrics TEXT NOT NULL, request_sha256 TEXT NOT NULL,
    stored_bytes INTEGER NOT NULL DEFAULT 0, config_revision INTEGER NOT NULL,
    captured_at TEXT NOT NULL, expires_at TEXT NOT NULL, removed_at TEXT,
    removal_reason TEXT NOT NULL DEFAULT ''
);
CREATE TABLE memory_selection_history (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    PRIMARY KEY(activity_id,memory_id,revision)
);
CREATE TABLE plugin_memory_history (
    plugin TEXT NOT NULL, scope TEXT NOT NULL, key TEXT NOT NULL,
    memory_id TEXT NOT NULL REFERENCES memories(id), revision INTEGER NOT NULL,
    PRIMARY KEY(plugin,scope,key,memory_id,revision),
    FOREIGN KEY(plugin,scope,key) REFERENCES plugin_values(plugin,scope,key) ON DELETE CASCADE
);
CREATE TABLE plugin_installations (
    id TEXT PRIMARY KEY, descriptor TEXT NOT NULL, signature TEXT NOT NULL,
    enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), revision INTEGER NOT NULL,
    present INTEGER NOT NULL CHECK(present IN (0,1)), source TEXT NOT NULL
);
CREATE TABLE skill_method_versions(plugin_id TEXT NOT NULL REFERENCES plugin_installations(id),revision INTEGER NOT NULL, definition TEXT NOT NULL, updated_at TEXT NOT NULL, restored_from INTEGER,PRIMARY KEY(plugin_id,revision));
CREATE TABLE channel_routes (
    id TEXT PRIMARY KEY, channel TEXT NOT NULL, account TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('private','group')), peer TEXT NOT NULL,
    UNIQUE(channel,account,kind,peer)
);
CREATE TABLE "outreach_targets" (
    conversation_id TEXT PRIMARY KEY REFERENCES channel_routes(id),
    revision INTEGER NOT NULL DEFAULT 1, policy TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE channel_waits (
    delivery_id TEXT PRIMARY KEY REFERENCES deliveries(id), revision INTEGER NOT NULL,
    due_at TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE chat_batch_followups (
    activity_id TEXT NOT NULL REFERENCES activities(id),
    event_id TEXT NOT NULL REFERENCES events(id),
    PRIMARY KEY(activity_id,event_id)
) WITHOUT ROWID;
CREATE TABLE activity_config_versions (
    activity_id TEXT PRIMARY KEY REFERENCES activities(id),
    persona_revision INTEGER NOT NULL, models_revision INTEGER NOT NULL
);
CREATE TABLE scheduler_model_waits (
    activity_id TEXT PRIMARY KEY REFERENCES scheduler_jobs(activity_id),
    kind TEXT NOT NULL CHECK(kind IN ('routes','daily'))
);
CREATE TABLE outreach_proposal_aliases(request_key TEXT PRIMARY KEY,fingerprint TEXT NOT NULL, request_id TEXT NOT NULL REFERENCES outreach_requests(id));
CREATE TABLE outreach_claim_matches(claim TEXT PRIMARY KEY, equivalent_to TEXT NOT NULL, activity_id TEXT NOT NULL REFERENCES activities(id));
CREATE TABLE remote_jobs(
                    call_id TEXT PRIMARY KEY REFERENCES tool_calls(id),
                    token_hash TEXT NOT NULL, state TEXT NOT NULL, remote_id TEXT,
                    remote_hash TEXT, receipt_hash TEXT, outcome TEXT, cost_micro_usd INTEGER,
                    receipt_source TEXT, review_detail TEXT,
                    can_poll INTEGER NOT NULL, next_poll_at TEXT, polls INTEGER NOT NULL DEFAULT 0
                , can_defer INTEGER NOT NULL DEFAULT 0, deferred_until TEXT, sleep_result TEXT, charge_pending INTEGER NOT NULL DEFAULT 0);
CREATE TABLE remote_job_controls(
                    request_key TEXT PRIMARY KEY,
                    call_id TEXT NOT NULL REFERENCES remote_jobs(call_id),
                    kind TEXT NOT NULL, target_at TEXT NOT NULL, state TEXT NOT NULL,
                    requested_at TEXT NOT NULL, deadline_at TEXT, check_at TEXT,
                    confirmed_until TEXT,
                    UNIQUE(call_id,kind,target_at)
                );
CREATE TABLE browser_workspace(
                    id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL DEFAULT 0,
                    url TEXT, audience TEXT, visible INTEGER NOT NULL DEFAULT 0,
                    owner TEXT, expires_at TEXT, state TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                , document TEXT, editor_instance TEXT, page_state TEXT NOT NULL DEFAULT 'closed', editor_state
                    TEXT NOT NULL DEFAULT 'closed');
CREATE TABLE browser_actions(
                    id TEXT PRIMARY KEY, actor TEXT NOT NULL, revision INTEGER NOT NULL,
                    observation TEXT NOT NULL, control INTEGER NOT NULL,
                    state TEXT NOT NULL, updated_at TEXT NOT NULL, detail TEXT NOT NULL DEFAULT ''
                , kind TEXT NOT NULL DEFAULT 'click', document TEXT, base_sha TEXT, target_sha TEXT);
CREATE TABLE memory_vector_spaces(
                    space TEXT PRIMARY KEY, served_model TEXT NOT NULL,
                    dimensions INTEGER NOT NULL);
CREATE TABLE memory_vectors(
                    memory_id TEXT PRIMARY KEY REFERENCES memories(id) ON DELETE CASCADE,
                    revision INTEGER NOT NULL,
                    space TEXT NOT NULL REFERENCES memory_vector_spaces(space),
                    vector BLOB NOT NULL);
CREATE TABLE memory_query_vectors(
                    activity_id TEXT NOT NULL REFERENCES activities(id) ON DELETE CASCADE,
                    query_hash TEXT NOT NULL,
                    space TEXT NOT NULL REFERENCES memory_vector_spaces(space),
                    vector BLOB NOT NULL, PRIMARY KEY(activity_id,query_hash,space));
CREATE TABLE model_circuits(
                    provider TEXT NOT NULL, operation TEXT NOT NULL DEFAULT 'chat',
                    failures INTEGER NOT NULL DEFAULT 0, open_until TEXT, incident TEXT,
                    probes INTEGER NOT NULL DEFAULT 0, extra_probes INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(provider,operation));
CREATE TABLE memory_index_batches(
                    activity_id TEXT PRIMARY KEY REFERENCES activities(id), space TEXT NOT NULL,
                    refs TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                    indexed INTEGER NOT NULL DEFAULT 0, retry_receipt TEXT
                );
CREATE TABLE web_pages(
                    id TEXT PRIMARY KEY REFERENCES memory_sources(id),
                    audience TEXT NOT NULL, url_key TEXT NOT NULL, edition_key TEXT NOT NULL,
                    version INTEGER NOT NULL, url TEXT, name TEXT, body TEXT,
                    sha256 TEXT NOT NULL, size INTEGER NOT NULL, characters INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    first_call TEXT NOT NULL UNIQUE REFERENCES tool_calls(id),
                    UNIQUE(audience,url_key,edition_key), UNIQUE(audience,url_key,version)
                );
CREATE TABLE web_captures(
                    call_id TEXT PRIMARY KEY REFERENCES tool_calls(id),
                    page_id TEXT NOT NULL REFERENCES web_pages(id), event_edge INTEGER NOT NULL
                );
CREATE TABLE pdf_transcripts(
                    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                    page INTEGER NOT NULL,
                    engine TEXT NOT NULL, language TEXT NOT NULL, body TEXT NOT NULL,
                    sha256 TEXT NOT NULL, PRIMARY KEY(asset_id,page)
                );
CREATE TABLE pdf_transcript_reads(
                    call_id TEXT PRIMARY KEY REFERENCES tool_calls(id) ON DELETE CASCADE,
                    asset_id TEXT NOT NULL,
                    page INTEGER NOT NULL, start INTEGER NOT NULL,
                    FOREIGN KEY(asset_id,page) REFERENCES pdf_transcripts(asset_id,page)
                        ON DELETE CASCADE
                );
CREATE TABLE memory_review_members(
                    member_id TEXT PRIMARY KEY REFERENCES memory_reviews(id) ON DELETE CASCADE,
                    review_id TEXT NOT NULL REFERENCES memory_reviews(id) ON DELETE CASCADE,
                    retained INTEGER NOT NULL DEFAULT 0 CHECK(retained IN (0,1))
                );
CREATE TABLE audio_transcripts(
                    asset_id TEXT NOT NULL REFERENCES assets(id) ON DELETE CASCADE,
                    start_ms INTEGER NOT NULL, body TEXT NOT NULL, sha256 TEXT NOT NULL,
                    PRIMARY KEY(asset_id,start_ms)
                );
CREATE TABLE audio_transcript_reads(
                    call_id TEXT PRIMARY KEY REFERENCES tool_calls(id) ON DELETE CASCADE,
                    asset_id TEXT NOT NULL, start_ms INTEGER NOT NULL, start INTEGER NOT NULL,
                    FOREIGN KEY(asset_id,start_ms) REFERENCES audio_transcripts(asset_id,start_ms)
                        ON DELETE CASCADE
                );
CREATE TABLE curiosity_revisions(
                    update_id TEXT PRIMARY KEY REFERENCES curiosity_updates(id) ON DELETE CASCADE,
                    previous_update_id TEXT NOT NULL REFERENCES curiosity_updates(id),
                    observation_refs TEXT NOT NULL
                );
CREATE TABLE idle_opportunity_inputs(
                    call_id TEXT PRIMARY KEY REFERENCES model_calls(id) ON DELETE CASCADE,
                    previous_activity_id TEXT REFERENCES activities(id)
                );
CREATE TABLE idle_input_files(
                    call_id TEXT NOT NULL REFERENCES idle_opportunity_inputs(call_id)
                        ON DELETE CASCADE,
                    asset_id TEXT NOT NULL REFERENCES assets(id),
                    via TEXT NOT NULL CHECK(via IN ('shelf','question')),
                    PRIMARY KEY(call_id,asset_id)
                );
CREATE TABLE idle_input_plans(
                    call_id TEXT NOT NULL REFERENCES idle_opportunity_inputs(call_id)
                        ON DELETE CASCADE,
                    plan_id TEXT NOT NULL REFERENCES activity_plans(activity_id),
                    version INTEGER NOT NULL, goal TEXT NOT NULL, question_revision INTEGER,
                    due_at TEXT,
                    PRIMARY KEY(call_id,plan_id)
                );
CREATE TABLE personal_schedules(
                    tool_id TEXT PRIMARY KEY REFERENCES tool_calls(id),
                    call_id TEXT NOT NULL, plan_id TEXT NOT NULL, compared_plan_id TEXT,
                    planned_version INTEGER NOT NULL, due_at TEXT NOT NULL, reason TEXT NOT NULL,
                    run_id TEXT UNIQUE REFERENCES plan_runs(activity_id),
                    FOREIGN KEY(call_id,plan_id) REFERENCES idle_input_plans(call_id,plan_id)
                        ON DELETE CASCADE,
                    FOREIGN KEY(call_id,compared_plan_id)
                        REFERENCES idle_input_plans(call_id,plan_id) ON DELETE CASCADE,
                    UNIQUE(plan_id,planned_version)
                );
CREATE TABLE reading_list_choices(
                    activity_id TEXT PRIMARY KEY REFERENCES activity_decisions(activity_id),
                    call_id TEXT NOT NULL REFERENCES idle_opportunity_inputs(call_id)
                        ON DELETE CASCADE,
                    tool_id TEXT UNIQUE NOT NULL REFERENCES tool_calls(id),
                    current INTEGER NOT NULL DEFAULT 0 CHECK(current IN (0,1))
                );
CREATE TABLE reading_list_items(
                    activity_id TEXT NOT NULL REFERENCES reading_list_choices(activity_id)
                        ON DELETE CASCADE,
                    asset_id TEXT NOT NULL REFERENCES assets(id),
                    opened_by TEXT REFERENCES tool_calls(id),
                    PRIMARY KEY(activity_id,asset_id)
                );
CREATE TABLE reading_list_inputs(
                    call_id TEXT NOT NULL REFERENCES model_calls(id) ON DELETE CASCADE,
                    choice_id TEXT NOT NULL, asset_id TEXT NOT NULL,
                    PRIMARY KEY(call_id,asset_id),
                    FOREIGN KEY(choice_id,asset_id)
                        REFERENCES reading_list_items(activity_id,asset_id) ON DELETE CASCADE
                );
CREATE TABLE reading_list_positions(
                    activity_id TEXT NOT NULL, asset_id TEXT NOT NULL,
                    after_tool TEXT NOT NULL REFERENCES tool_calls(id),
                    resume TEXT NOT NULL CHECK(json_type(resume)='object'),
                    PRIMARY KEY(activity_id,asset_id),
                    FOREIGN KEY(activity_id,asset_id)
                        REFERENCES reading_list_items(activity_id,asset_id) ON DELETE CASCADE
                );
CREATE TABLE idle_deferred_plans(
                    call_id TEXT NOT NULL,plan_id TEXT NOT NULL,
                    pause_seq INTEGER NOT NULL REFERENCES audit(seq),
                    PRIMARY KEY(call_id,plan_id),
                    FOREIGN KEY(call_id,plan_id) REFERENCES idle_input_plans(call_id,plan_id)
                        ON DELETE CASCADE
                );
CREATE TABLE personal_plan_resumptions(
                    schedule_id TEXT PRIMARY KEY REFERENCES personal_schedules(tool_id)
                        ON DELETE CASCADE,
                    source_tool TEXT NOT NULL REFERENCES tool_calls(id)
                );
CREATE TABLE idle_input_observations(
                    call_id TEXT NOT NULL REFERENCES idle_opportunity_inputs(call_id)
                        ON DELETE CASCADE,
                    source_tool TEXT NOT NULL REFERENCES tool_calls(id),
                    PRIMARY KEY(call_id,source_tool)
                );
CREATE INDEX inbox_status ON inbox(status,revisit_at);
CREATE INDEX activity_due ON activities(status,due_at,priority);
CREATE INDEX work_status ON work(status);
CREATE INDEX delivery_status ON deliveries(status,created_at);
CREATE INDEX event_conversation ON events(conversation_id,received_at);
CREATE INDEX model_activity ON model_calls(activity_id,request_key,attempt);
CREATE INDEX tool_activity ON tool_calls(activity_id,invocation_key);
CREATE INDEX memory_lookup ON memories(status,tier,origin_scope,created_at);
CREATE INDEX memory_root_source ON memory_evidence(source_id,memory_id);
CREATE INDEX activity_source ON activity_sources(source_id,activity_id);
CREATE INDEX scheduler_queue ON scheduler_jobs(status,lane,created_at);
CREATE INDEX inbox_lease_activity ON inbox_leases(activity_id);
CREATE INDEX plan_runs_parent ON plan_runs(plan_id,applied);
CREATE INDEX relationship_person ON relationship_changes(subject_id,status,applied_at);
CREATE INDEX relationship_memory ON relationship_changes(memory_id);
CREATE INDEX asset_conversation ON assets(conversation_id,created_at);
CREATE INDEX audit_entity_event ON audit(entity_id,event_type,seq);
CREATE INDEX memory_consolidation_pending
ON memory_consolidation_sources(status,audience,observed_at);
CREATE INDEX memory_consolidation_audience
ON memory_consolidation_jobs(audience,status);
CREATE UNIQUE INDEX memory_consolidation_active_audience
ON memory_consolidation_jobs(audience)
WHERE status NOT IN ('completed','cancelled','invalidated');
CREATE INDEX activity_context_source ON activity_context_refs(source_activity_id);
CREATE INDEX body_effects_time ON body_effects(occurred_at);
CREATE INDEX affect_changes_time ON affect_changes(status,expires_at);
CREATE INDEX memory_derivations_child ON memory_derivations(child_id,kind);
CREATE INDEX memory_reviews_candidates ON memory_reviews(candidate_id,status);
CREATE INDEX memory_reviews_existing ON memory_reviews(existing_id,status);
CREATE INDEX plan_prerequisites ON plan_dependencies(prerequisite_id);
CREATE UNIQUE INDEX plan_changes_pending ON plan_changes(plan_id) WHERE status='pending';
CREATE INDEX plan_changes_history ON plan_changes(plan_id,created_at);
CREATE INDEX activities_root ON activities(root_id);
CREATE INDEX reservations_scope ON reservations(scope,metric);
CREATE INDEX commitments_person ON activity_plans(beneficiary_id);
CREATE INDEX outreach_due ON outreach_requests(status,not_before);
CREATE INDEX outreach_content ON outreach_requests(content_key,created_at);
CREATE INDEX curiosity_question_key ON curiosity_questions(question_key);
CREATE INDEX model_input_activity ON model_input_snapshots(activity_id,captured_at);
CREATE INDEX model_input_expiry ON model_input_snapshots(status,expires_at);
CREATE INDEX historical_memory_readers ON memory_selection_history(memory_id,activity_id);
CREATE INDEX historical_plugin_readers ON plugin_memory_history(memory_id);
CREATE INDEX model_call_time ON model_calls(started_at);
CREATE INDEX model_calls_provider ON model_calls(provider);
CREATE INDEX outreach_target_time ON outreach_requests(conversation_id,kind,created_at);
CREATE INDEX remote_job_due ON remote_jobs(state,next_poll_at);
CREATE INDEX tool_work_id ON tool_calls(work_id);
CREATE INDEX remote_job_sleep_inbox ON remote_jobs(call_id)
                    WHERE state='received' OR charge_pending=1;
CREATE INDEX job_control_state ON remote_job_controls(state,requested_at);
CREATE INDEX browser_action_state ON browser_actions(state);
CREATE INDEX model_embedding_attempts ON model_calls(provider,route_revision)
                    WHERE operation='embedding';
CREATE INDEX memory_index_activity ON activities(status)
                    WHERE kind='memory_index';
CREATE INDEX web_capture_edge ON web_captures(page_id,event_edge);
CREATE INDEX pdf_reads_by_page ON pdf_transcript_reads(asset_id,page);
CREATE INDEX memory_review_group ON memory_review_members(review_id);
CREATE INDEX inbox_review_owner ON inbox(review_activity_id) WHERE review_activity_id IS NOT NULL;
CREATE INDEX audit_inbox_review_owner ON audit(json_extract(data,'$.activity_id')) WHERE event_type='inbox.reviewed';
CREATE INDEX audio_reads_by_time
                    ON audio_transcript_reads(asset_id,start_ms);
CREATE INDEX curiosity_revisions_previous
                    ON curiosity_revisions(previous_update_id);
CREATE INDEX idle_file_offers ON idle_input_files(asset_id,call_id);
CREATE INDEX reader_opened_asset
                    ON tool_calls(json_extract(result,'$.data.asset_id'),activity_id)
                    WHERE tool='reader__read' AND status='succeeded';
CREATE INDEX personal_schedule_compared
                    ON personal_schedules(compared_plan_id);
CREATE INDEX idle_plan_offers
                    ON idle_input_plans(plan_id,version,call_id);
CREATE UNIQUE INDEX reading_list_current
                    ON reading_list_choices(current) WHERE current=1;
CREATE INDEX reading_list_unopened ON reading_list_items(asset_id)
                    WHERE opened_by IS NULL;
CREATE INDEX personal_resumption_source
                    ON personal_plan_resumptions(source_tool);
CREATE VIEW personal_read_receipts AS
                    SELECT t.id,t.activity_id,t.work_id,json_extract(t.result,'$.data') AS passage,
                           json_extract(t.result,'$.data.asset_id') AS asset_id,
                           json_extract(t.result,'$.data.format') AS format,
                           json_extract(t.result,'$.data.start') AS start,
                           json_extract(t.result,'$.data.end') AS stop,
                           json_extract(t.result,'$.data.pdf_page.number') AS page,
                           json_extract(t.result,'$.data.pdf_page.start') AS page_start,
                           json_extract(t.result,'$.data.audio.start_ms') AS audio_ms,
                           json_type(t.result,'$.data.ocr') IS 'object' AS scanned
                    FROM tool_calls t JOIN work w ON w.id=t.work_id
                    JOIN activities a ON a.id=t.activity_id
                    WHERE t.tool='reader__read' AND t.status='succeeded' AND w.status='succeeded'
                    AND a.conversation_id IS NULL AND json_extract(t.result,'$.ok')=1;
CREATE VIEW observations_before_rest AS
                    SELECT t.id AS source_tool,t.activity_id,done.seq AS observed_seq
                    FROM activity_decisions d JOIN activities a ON a.id=d.activity_id
                    JOIN scheduler_jobs j ON j.activity_id=a.id
                        AND j.lane='idle' AND j.status='done'
                    JOIN tool_calls rest ON rest.activity_id=a.id AND rest.tool=CASE d.kind
                        WHEN 'sleep' THEN 'life__sleep' WHEN 'wait' THEN 'life__wait_until' END
                    JOIN work rw ON rw.id=rest.work_id AND rw.status='succeeded'
                    JOIN model_calls m ON m.activity_id=a.id AND m.status='succeeded'
                        AND rest.invocation_key LIKE
                            replace(m.request_key,':decision:',':tool:')||':%'
                    JOIN work mw ON mw.id=m.work_id AND mw.status='succeeded'
                    JOIN idle_opportunity_inputs i ON i.call_id=m.id
                    JOIN audit sent ON sent.entity_id=m.id AND sent.event_type='model.started'
                    JOIN tool_calls t ON t.activity_id=a.id AND t.status='succeeded'
                    JOIN work w ON w.id=t.work_id AND w.status='succeeded'
                    JOIN audit done ON done.entity_id=t.id AND done.seq<sent.seq
                        AND done.event_type IN ('tool.finished','tool.reconciled')
                        AND json_extract(done.data,'$.status')='succeeded'
                    WHERE d.status='applied' AND d.kind IN ('sleep','wait') AND a.kind='idle'
                        AND a.origin='autonomous' AND a.conversation_id IS NULL
                        AND a.status='completed' AND rest.status='succeeded'
                        AND json_extract(rest.result,'$.ok')=1
                        AND t.evidence_kind IN ('observation','artifact')
                        AND json_extract(t.result,'$.ok')=1;
CREATE TRIGGER internal_chat_route AFTER INSERT ON chat_conversations BEGIN
    INSERT INTO channel_routes VALUES(NEW.id,'internal','','private',NEW.id);
END;
CREATE TRIGGER memory_vector_revision
                    AFTER UPDATE OF revision,status,tier ON memories
                    WHEN NEW.revision != OLD.revision OR NEW.status!='active' OR NEW.tier='archived'
                    BEGIN DELETE FROM memory_vectors WHERE memory_id=NEW.id; END;
CREATE TRIGGER memory_vector_privacy AFTER INSERT ON context_invalidations
                    BEGIN DELETE FROM memory_query_vectors WHERE activity_id=NEW.activity_id; END;
CREATE TRIGGER memory_vector_finished AFTER UPDATE OF status ON activities
                    WHEN NEW.status IN ('completed','cancelled','failed')
                    BEGIN DELETE FROM memory_query_vectors WHERE activity_id=NEW.id; END;
CREATE TRIGGER reading_list_opened AFTER UPDATE OF status ON work
                WHEN NEW.kind='tool' AND NEW.status='succeeded' AND OLD.status!='succeeded'
                BEGIN
                    UPDATE reading_list_items SET opened_by=r.id
                    FROM personal_read_receipts r JOIN reading_list_items i ON i.asset_id=r.asset_id
                    LEFT JOIN reading_list_positions p
                        ON p.activity_id=i.activity_id AND p.asset_id=i.asset_id
                    WHERE r.work_id=NEW.id AND i.opened_by IS NULL
                    AND reading_list_items.rowid=i.rowid
                    AND (p.resume IS NULL OR (r.format='mkbot.reading.v1'
                        AND (json_extract(p.resume,'$.page') IS NULL
                             OR r.page=json_extract(p.resume,'$.page'))
                        AND r.audio_ms IS json_extract(p.resume,'$.audio_ms')
                        AND (json_extract(p.resume,'$.offset') IS NULL
                             OR r.scanned=coalesce(json_extract(p.resume,'$.ocr'),0))
                        AND coalesce(json_extract(p.resume,'$.offset'),r.page_start,0)
                            BETWEEN r.start AND max(r.start,r.stop-1)));
                END;
CREATE TABLE character_journal (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    mood TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    activity_id TEXT,
    closing_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX character_journal_status ON character_journal(status, updated_at DESC);
INSERT OR IGNORE INTO browser_workspace(id,state,owner) VALUES(1,'closed','operator');
"""


def encode(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def redact_inbox_reviews(tx: sqlite3.Connection, activity_id: str) -> None:
    reason = "原审阅依据已失效"
    tx.execute(
        "UPDATE inbox SET reason=? WHERE review_activity_id=? AND decision IS NOT NULL",
        (reason, activity_id),
    )
    tx.execute(
        "UPDATE audit SET data=json_set(data,'$.reason',?) WHERE event_type='inbox.reviewed' "
        "AND json_extract(data,'$.activity_id')=?",
        (reason, activity_id),
    )


class Database:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self.connection = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.execute("PRAGMA synchronous=FULL")
        self._init_schema()

    def _init_schema(self) -> None:
        version = self.connection.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self.connection.close()
            raise UnsupportedSchema(f"数据库版本 {version} 高于程序支持的 {SCHEMA_VERSION}")
        if version == 0:
            self.connection.executescript(
                "BEGIN IMMEDIATE;\n" + BASELINE_SCHEMA + "\nPRAGMA user_version=1;\nCOMMIT;"
            )

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """在同一连接锁内读取相关记录；可用于已经开启的事务。"""
        with self._lock:
            yield self.connection

    @contextmanager
    def snapshot(self) -> Iterator[sqlite3.Connection]:
        """用独立的 WAL 只读快照核对多条记录，网关可同时继续记账。"""
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            yield reader

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.connection.execute("BEGIN IMMEDIATE")
            try:
                yield self.connection
            except BaseException:
                self.connection.rollback()
                raise
            else:
                self.connection.commit()

    def rows(self, sql: str, parameters: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(row) for row in self.connection.execute(sql, parameters).fetchall()]

    def close(self) -> None:
        with self._lock:
            self.connection.close()
