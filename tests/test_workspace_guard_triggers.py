from __future__ import annotations

import sqlalchemy as sa

from inator_backend_kit import (
    PostgresTriggerDefinition,
    workspace_guard_triggers,
)


def _steam_shaped_metadata() -> sa.MetaData:
    """Tables shaped like Steaminator's: the cases its release gate derives."""

    metadata = sa.MetaData()

    def key(target: str) -> sa.ForeignKey:
        return sa.ForeignKey(f"{target}.id")

    sa.Table("users", metadata, sa.Column("id", sa.Integer, primary_key=True))
    sa.Table("workspaces", metadata, sa.Column("id", sa.Integer, primary_key=True))
    # Owns a workspace_id but is the membership itself; Steaminator excludes it.
    sa.Table(
        "workspace_memberships",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, key("workspaces")),
        sa.Column("user_id", sa.Integer, key("users")),
    )
    sa.Table(
        "proxies",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, key("workspaces")),
    )
    sa.Table(
        "steam_accounts",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, key("workspaces")),
        sa.Column("proxy_id", sa.Integer, key("proxies")),
        sa.Column("created_by_user_id", sa.Integer, key("users")),
    )
    sa.Table(
        "cs_farm_servers",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, key("workspaces")),
    )
    sa.Table(
        "cs_farm_agent_credentials",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, key("workspaces")),
        sa.Column("server_id", sa.Integer, key("cs_farm_servers")),
    )
    sa.Table(
        "cs_farm_week_accounts",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("workspace_id", sa.Integer, key("workspaces")),
        sa.Column("server_id", sa.Integer, key("cs_farm_servers")),
        sa.Column("steam_account_id", sa.Integer, key("steam_accounts")),
        sa.Column("membership_id", sa.Integer, key("workspace_memberships")),
    )
    # No workspace of its own: its reference to an owned table is not guarded.
    sa.Table(
        "price_history",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("steam_account_id", sa.Integer, key("steam_accounts")),
    )
    return metadata


def _immutable(table: str) -> tuple[tuple[str, str], PostgresTriggerDefinition]:
    return (table, f"trg_{table}_workspace_immutable"), PostgresTriggerDefinition(
        "BEFORE UPDATE OF workspace_id", "steaminator_reject_workspace_move()"
    )


def _reference(
    table: str, column: str, target: str
) -> tuple[tuple[str, str], PostgresTriggerDefinition]:
    return (table, f"trg_{table}_{column}_workspace"), PostgresTriggerDefinition(
        f"BEFORE INSERT OR UPDATE OF {column}, workspace_id",
        f"steaminator_guard_workspace_reference('{column}', '{target}')",
    )


def test_derives_steaminators_guards_from_its_table_shapes() -> None:
    guards = workspace_guard_triggers(
        _steam_shaped_metadata(),
        immutable_call="steaminator_reject_workspace_move()",
        reference_call="steaminator_guard_workspace_reference('{column}', '{target}')",
        exclude=("workspace_memberships",),
    )

    assert guards == dict(
        [
            _immutable("proxies"),
            _immutable("steam_accounts"),
            _reference("steam_accounts", "proxy_id", "proxies"),
            _immutable("cs_farm_servers"),
            _immutable("cs_farm_agent_credentials"),
            _reference("cs_farm_agent_credentials", "server_id", "cs_farm_servers"),
            _immutable("cs_farm_week_accounts"),
            _reference("cs_farm_week_accounts", "server_id", "cs_farm_servers"),
            _reference("cs_farm_week_accounts", "steam_account_id", "steam_accounts"),
        ]
    )


def test_an_unexcluded_membership_table_is_guarded_and_referenced() -> None:
    guards = workspace_guard_triggers(
        _steam_shaped_metadata(),
        immutable_call="reject()",
        reference_call="guard('{column}', '{target}')",
    )

    assert (
        "workspace_memberships",
        "trg_workspace_memberships_workspace_immutable",
    ) in (guards)
    assert guards[
        ("cs_farm_week_accounts", "trg_cs_farm_week_accounts_membership_id_workspace")
    ] == PostgresTriggerDefinition(
        "BEFORE INSERT OR UPDATE OF membership_id, workspace_id",
        "guard('membership_id', 'workspace_memberships')",
    )


def test_without_a_reference_call_only_immutable_guards_are_derived() -> None:
    # For applications that keep references in the workspace with composite
    # (id, workspace_id) foreign keys instead of reference triggers.
    guards = workspace_guard_triggers(
        _steam_shaped_metadata(),
        immutable_call="steaminator_reject_workspace_move()",
        reference_call=None,
        exclude=("workspace_memberships",),
    )

    assert guards == dict(
        [
            _immutable("proxies"),
            _immutable("steam_accounts"),
            _immutable("cs_farm_servers"),
            _immutable("cs_farm_agent_credentials"),
            _immutable("cs_farm_week_accounts"),
        ]
    )


def test_trigger_names_and_calls_follow_the_applications_templates() -> None:
    guards = workspace_guard_triggers(
        _steam_shaped_metadata(),
        immutable_call="{table}_keep_workspace()",
        reference_call="app_assert_workspace_link()",
        exclude=("workspace_memberships",),
        immutable_name="{table}_workspace_guard",
        reference_name="{table}_{column}_to_{target}_link",
    )

    assert guards[("proxies", "proxies_workspace_guard")] == (
        PostgresTriggerDefinition(
            "BEFORE UPDATE OF workspace_id", "proxies_keep_workspace()"
        )
    )
    assert guards[
        (
            "cs_farm_agent_credentials",
            "cs_farm_agent_credentials_server_id_to_cs_farm_servers_link",
        )
    ] == PostgresTriggerDefinition(
        "BEFORE INSERT OR UPDATE OF server_id, workspace_id",
        "app_assert_workspace_link()",
    )
