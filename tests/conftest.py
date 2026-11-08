from datetime import UTC, datetime

import pytest

from mkbot.runtime.clock import ManualClock
from mkbot.runtime.kernel import Kernel


def restore_v20_memory_dependency_schema(connection):
    connection.execute("ALTER TABLE memory_evidence DROP COLUMN role")
    connection.execute(
        "UPDATE memory_versions SET snapshot=json_remove(snapshot,"
        "'$.source_roles','$.evidence_refs','$.scope_refs')"
    )


def restore_v19_diagnostic_schema(connection):
    restore_v20_memory_dependency_schema(connection)
    connection.execute("DROP TABLE model_input_snapshots")
    connection.execute("DROP TABLE activity_prompt_layout")
    connection.execute("DELETE FROM config_revisions WHERE name='diagnostics'")


def restore_v18_curiosity_schema(connection):
    restore_v19_diagnostic_schema(connection)
    assert connection.execute("SELECT count(*) FROM curiosity_questions").fetchone()[0] == 0
    for table in (
        "curiosity_selections",
        "curiosity_updates",
        "curiosity_open_keys",
        "curiosity_questions",
    ):
        connection.execute(f"DROP TABLE {table}")
    connection.execute("DELETE FROM config_revisions WHERE name='curiosity'")


def restore_v17_outreach_schema(connection):
    restore_v18_curiosity_schema(connection)
    assert connection.execute("SELECT count(*) FROM outreach_requests").fetchone()[0] == 0
    for table in (
        "outreach_seen_targets",
        "outreach_runs",
        "outreach_requests",
        "outreach_targets",
    ):
        connection.execute(f"DROP TABLE {table}")
    connection.execute("DELETE FROM config_revisions WHERE name='outreach'")


def restore_v16_commitment_schema(connection):
    restore_v17_outreach_schema(connection)
    assert connection.execute("SELECT count(*) FROM commitment_feedback").fetchone()[0] == 0
    for table in ("activity_commitment_refs", "commitment_followups", "commitment_feedback"):
        connection.execute(f"DROP TABLE {table}")
    connection.execute("DROP INDEX commitments_person")
    connection.execute("ALTER TABLE activity_plans DROP COLUMN feedback_revision")
    connection.execute("ALTER TABLE activity_plans DROP COLUMN announcement_activity_id")


def restore_v15_budget_schema(connection):
    restore_v16_commitment_schema(connection)
    assert connection.execute("SELECT count(*) FROM root_budget_changes").fetchone()[0] == 0
    for table in (
        "model_usage_reviews",
        "root_budget_blocks",
        "root_budget_changes",
        "root_budgets",
    ):
        connection.execute(f"DROP TABLE {table}")
    connection.execute("ALTER TABLE activity_plans DROP COLUMN run_limit_base")
    connection.execute("DROP INDEX activities_root")
    connection.execute("DROP INDEX reservations_scope")
    connection.execute("DELETE FROM config_revisions WHERE name='renewal'")


def restore_v14_plan_schema(connection):
    restore_v15_budget_schema(connection)
    connection.execute("DROP TABLE plan_changes")
    connection.execute("ALTER TABLE activity_plans DROP COLUMN terms_revision")
    connection.execute("ALTER TABLE activity_plans DROP COLUMN progress_terms_revision")
    assert (
        connection.execute("SELECT count(*) FROM plan_evidence WHERE terms_revision!=1").fetchone()[
            0
        ]
        == 0
    )
    connection.execute("ALTER TABLE plan_evidence RENAME TO plan_evidence_v15")
    connection.execute(
        "CREATE TABLE plan_evidence (plan_id TEXT NOT NULL REFERENCES "
        "activity_plans(activity_id), source_id TEXT NOT NULL REFERENCES "
        "memory_sources(id), activity_id TEXT NOT NULL REFERENCES activities(id), "
        "recorded_at TEXT NOT NULL, PRIMARY KEY(plan_id,source_id))"
    )
    connection.execute(
        "INSERT INTO plan_evidence SELECT plan_id,source_id,activity_id,recorded_at "
        "FROM plan_evidence_v15"
    )
    connection.execute("DROP TABLE plan_evidence_v15")


def restore_v13_plan_schema(connection):
    """升级测试回退到真实的旧表结构，不能只改 user_version。"""
    restore_v14_plan_schema(connection)
    connection.execute("DROP TABLE plan_evidence")
    connection.execute("DROP TABLE plan_dependencies")
    for column in (
        "deadline_at",
        "acceptance_criteria",
        "completion_mode",
        "beneficiary_id",
        "commitment_note",
        "announcement_text",
        "announcement_delivery_id",
        "fulfillment_delivery_id",
        "completion_note",
        "completion_receipt",
    ):
        connection.execute(f"ALTER TABLE activity_plans DROP COLUMN {column}")


@pytest.fixture
def clock():
    return ManualClock(datetime(2026, 11, 6, 1, tzinfo=UTC))


@pytest.fixture
def kernel(tmp_path, clock):
    instance = Kernel(tmp_path / "instance", clock)
    yield instance
    instance.close()
