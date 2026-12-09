"""Tests for read-only mode (flag, env parsing, guard helper, write gating)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import play_store_mcp.server as server

# ---------------------------------------------------------------------------
# Core: env parsing, guard helper, setter
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("Yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("no", False),
        ("", False),
        ("off", False),
        ("maybe", True),  # a typo in a protection must not remove it
    ],
)
def test_env_read_only_parsing(monkeypatch, value, expected):
    monkeypatch.setenv("PLAY_STORE_MCP_READ_ONLY", value)
    assert server._env_read_only() is expected


def test_env_read_only_unset(monkeypatch):
    monkeypatch.delenv("PLAY_STORE_MCP_READ_ONLY", raising=False)
    assert server._env_read_only() is False


def test_read_only_block_returns_none_when_disabled(monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", False)
    assert server._read_only_block("deploy_app") is None


def test_read_only_block_returns_error_when_enabled(monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    result = server._read_only_block("deploy_app")
    assert result is not None
    assert "read-only" in result["error"].lower()
    assert "deploy_app" in result["error"]


def test_set_read_only_updates_global(monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", False)
    server.set_read_only(True)
    assert server.READ_ONLY is True
    server.set_read_only(False)
    assert server.READ_ONLY is False


# ---------------------------------------------------------------------------
# Write tools are blocked; read tools are not
# ---------------------------------------------------------------------------

# (tool_name, kwargs) — kwargs satisfy each signature; the guard returns
# before any argument is used, so values are arbitrary but well-typed.
WRITE_TOOLS = [
    (
        "deploy_app",
        {"package_name": "com.example.app", "track": "internal", "file_path": "app.aab"},
    ),
    (
        "deploy_app_multilang",
        {
            "package_name": "com.example.app",
            "track": "internal",
            "file_path": "app.aab",
            "release_notes": {"en-US": "notes"},
        },
    ),
    (
        "promote_release",
        {
            "package_name": "com.example.app",
            "from_track": "internal",
            "to_track": "alpha",
            "version_code": 1,
        },
    ),
    ("halt_release", {"package_name": "com.example.app", "track": "production", "version_code": 1}),
    (
        "update_rollout",
        {
            "package_name": "com.example.app",
            "track": "production",
            "version_code": 1,
            "rollout_percentage": 50.0,
        },
    ),
    (
        "reply_to_review",
        {"package_name": "com.example.app", "review_id": "r1", "reply_text": "thanks"},
    ),
    ("update_listing", {"package_name": "com.example.app", "language": "en-US"}),
    (
        "update_testers",
        {"package_name": "com.example.app", "track": "internal", "google_groups": []},
    ),
    (
        "batch_deploy",
        {"package_name": "com.example.app", "file_path": "app.aab", "tracks": ["internal"]},
    ),
    (
        "acknowledge_product_purchase",
        {"package_name": "com.example.app", "product_id": "sku1", "purchase_token": "tok"},
    ),
    (
        "consume_product_purchase",
        {"package_name": "com.example.app", "product_id": "sku1", "purchase_token": "tok"},
    ),
    ("refund_order", {"package_name": "com.example.app", "order_id": "GPA.1"}),
    (
        "cancel_subscription_purchase",
        {"package_name": "com.example.app", "purchase_token": "tok"},
    ),
    (
        "defer_subscription_purchase",
        {
            "package_name": "com.example.app",
            "purchase_token": "tok",
            "defer_duration": "604800s",
            "etag": "e",
        },
    ),
    (
        "revoke_subscription_purchase",
        {"package_name": "com.example.app", "purchase_token": "tok"},
    ),
    (
        "create_in_app_product",
        {"package_name": "com.example.app", "product": {"sku": "sku1"}},
    ),
    (
        "update_in_app_product",
        {"package_name": "com.example.app", "sku": "sku1", "product": {"sku": "sku1"}},
    ),
    (
        "patch_in_app_product",
        {"package_name": "com.example.app", "sku": "sku1", "product": {"status": "active"}},
    ),
    ("delete_in_app_product", {"package_name": "com.example.app", "sku": "sku1"}),
    (
        "batch_delete_in_app_products",
        {"package_name": "com.example.app", "skus": ["sku1", "sku2"]},
    ),
    (
        "patch_one_time_product",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "product": {"productId": "coins_pack"},
            "update_mask": "listings",
        },
    ),
    (
        "delete_one_time_product",
        {"package_name": "com.example.app", "product_id": "coins_pack"},
    ),
    (
        "batch_update_one_time_products",
        {"package_name": "com.example.app", "requests": [{"oneTimeProduct": {}}]},
    ),
    (
        "batch_delete_one_time_products",
        {"package_name": "com.example.app", "requests": [{"productId": "coins_pack"}]},
    ),
    (
        "create_subscription",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "subscription": {"productId": "premium_monthly"},
        },
    ),
    (
        "patch_subscription",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "subscription": {"productId": "premium_monthly"},
            "update_mask": "basePlans",
        },
    ),
    (
        "delete_subscription",
        {"package_name": "com.example.app", "product_id": "premium_monthly"},
    ),
    (
        "batch_update_subscriptions",
        {"package_name": "com.example.app", "requests": [{"subscription": {}}]},
    ),
    (
        "activate_base_plan",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
        },
    ),
    (
        "deactivate_base_plan",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
        },
    ),
    (
        "delete_base_plan",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
        },
    ),
    (
        "migrate_base_plan_prices",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "request": {"regionsVersion": {"version": "2022/02"}},
        },
    ),
    (
        "batch_migrate_base_plan_prices",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "requests": [{"basePlanId": "monthly"}],
        },
    ),
    (
        "batch_update_base_plan_states",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "requests": [{"activateBasePlanRequest": {"basePlanId": "monthly"}}],
        },
    ),
    (
        "create_subscription_offer",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "offer_id": "intro",
            "offer": {"offerId": "intro"},
        },
    ),
    (
        "patch_subscription_offer",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "offer_id": "intro",
            "offer": {"offerId": "intro"},
            "update_mask": "phases",
        },
    ),
    (
        "activate_subscription_offer",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "offer_id": "intro",
        },
    ),
    (
        "deactivate_subscription_offer",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "offer_id": "intro",
        },
    ),
    (
        "delete_subscription_offer",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "offer_id": "intro",
        },
    ),
    (
        "batch_update_subscription_offers",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "requests": [{"subscriptionOffer": {}}],
        },
    ),
    (
        "batch_update_subscription_offer_states",
        {
            "package_name": "com.example.app",
            "product_id": "premium_monthly",
            "base_plan_id": "monthly",
            "requests": [{"activateSubscriptionOfferRequest": {"offerId": "intro"}}],
        },
    ),
    (
        "batch_delete_purchase_options",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "requests": [{"purchaseOptionId": "opt1"}],
        },
    ),
    (
        "batch_update_purchase_option_states",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "requests": [{"activatePurchaseOptionRequest": {"purchaseOptionId": "opt1"}}],
        },
    ),
    (
        "activate_purchase_option_offer",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "purchase_option_id": "opt1",
            "offer_id": "intro",
        },
    ),
    (
        "deactivate_purchase_option_offer",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "purchase_option_id": "opt1",
            "offer_id": "intro",
        },
    ),
    (
        "cancel_purchase_option_offer",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "purchase_option_id": "opt1",
            "offer_id": "intro",
        },
    ),
    (
        "batch_update_purchase_option_offers",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "purchase_option_id": "opt1",
            "requests": [{"oneTimeProductOffer": {}}],
        },
    ),
    (
        "batch_update_purchase_option_offer_states",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "purchase_option_id": "opt1",
            "requests": [{"activateOneTimeProductOfferRequest": {"offerId": "intro"}}],
        },
    ),
    (
        "batch_delete_purchase_option_offers",
        {
            "package_name": "com.example.app",
            "product_id": "coins_pack",
            "purchase_option_id": "opt1",
            "requests": [{"offerId": "intro"}],
        },
    ),
    (
        "create_external_transaction",
        {
            "package_name": "com.example.app",
            "external_transaction_id": "tx123",
            "transaction": {"originalPreTaxAmount": {"currencyCode": "USD", "units": "1"}},
        },
    ),
    (
        "refund_external_transaction",
        {
            "package_name": "com.example.app",
            "external_transaction_id": "tx123",
            "refund": {"fullRefund": {}},
        },
    ),
    (
        "create_device_tier_config",
        {
            "package_name": "com.example.app",
            "config": {"deviceGroups": [{"name": "high"}]},
        },
    ),
    (
        "set_data_safety",
        {
            "package_name": "com.example.app",
            "safety_labels": {"safetyLabels": "csv"},
        },
    ),
    (
        "create_app_recovery",
        {
            "package_name": "com.example.app",
            "recovery": {"remoteInAppUpdate": {"isRemoteInAppUpdateRequested": True}},
        },
    ),
    (
        "deploy_app_recovery",
        {"package_name": "com.example.app", "app_recovery_id": "123"},
    ),
    (
        "cancel_app_recovery",
        {"package_name": "com.example.app", "app_recovery_id": "123"},
    ),
    (
        "add_app_recovery_targeting",
        {
            "package_name": "com.example.app",
            "app_recovery_id": "123",
            "targeting": {"targetingUpdate": {"allUsers": {}}},
        },
    ),
    (
        "create_system_apk_variant",
        {
            "package_name": "com.example.app",
            "version_code": 42,
            "variant": {"deviceSpec": {"screenDensity": 480}},
        },
    ),
    (
        "upload_internal_app_sharing_apk",
        {"package_name": "com.example.app", "apk_path": "app.apk"},
    ),
    (
        "upload_internal_app_sharing_bundle",
        {"package_name": "com.example.app", "bundle_path": "app.aab"},
    ),
    ("upload_apk", {"package_name": "com.example.app", "apk_path": "app.apk"}),
    ("upload_bundle", {"package_name": "com.example.app", "bundle_path": "app.aab"}),
    (
        "upload_deobfuscation_file",
        {"package_name": "com.example.app", "version_code": 1, "file_path": "mapping.txt"},
    ),
    (
        "upload_expansion_file",
        {"package_name": "com.example.app", "version_code": 1, "file_path": "main.obb"},
    ),
    (
        "upload_image",
        {
            "package_name": "com.example.app",
            "language": "en-US",
            "image_type": "icon",
            "image_path": "icon.png",
        },
    ),
    (
        "delete_image",
        {
            "package_name": "com.example.app",
            "language": "en-US",
            "image_type": "icon",
            "image_id": "img-1",
        },
    ),
    (
        "delete_all_images",
        {
            "package_name": "com.example.app",
            "language": "en-US",
            "image_type": "phoneScreenshots",
        },
    ),
    ("create_user", {"developer_id": "dev123", "user": {"email": "a@b.com"}}),
    (
        "update_user",
        {
            "developer_id": "dev123",
            "email": "a@b.com",
            "user": {"developerAccountPermissions": []},
            "update_mask": "developerAccountPermissions",
        },
    ),
    ("delete_user", {"developer_id": "dev123", "email": "a@b.com"}),
    (
        "create_grant",
        {"developer_id": "dev123", "email": "a@b.com", "grant": {"packageName": "com.example.app"}},
    ),
    (
        "update_grant",
        {
            "developer_id": "dev123",
            "email": "a@b.com",
            "package_name": "com.example.app",
            "grant": {"appLevelPermissions": []},
            "update_mask": "appLevelPermissions",
        },
    ),
    (
        "delete_grant",
        {"developer_id": "dev123", "email": "a@b.com", "package_name": "com.example.app"},
    ),
    (
        "close_crashlytics_issue",
        {
            "project_id": "my-project",
            "app_id": "1:1234567890:android:abcdef",
            "issue_id": "c07d6e046632025ecd72f628ee1bf2ce",
        },
    ),
    ("update_app_details", {"package_name": "com.example.app", "contact_phone": ""}),
    ("delete_listing", {"package_name": "com.example.app", "language": "vi"}),
    ("delete_all_listings", {"package_name": "com.example.app", "confirm_token": "t"}),
    ("create_track", {"package_name": "com.example.app", "track": "qa-team"}),
    (
        "update_release_notes",
        {
            "package_name": "com.example.app",
            "track": "production",
            "version_code": 1,
            "release_notes": {"vi": "x"},
        },
    ),
    (
        "set_expansion_file_reference",
        {"package_name": "com.example.app", "version_code": 2, "references_version": 1},
    ),
    ("add_externally_hosted_apk", {"package_name": "com.example.app", "apk": {}}),
    (
        "batch_update_in_app_products",
        {"package_name": "com.example.app", "products": [{"sku": "sku1"}]},
    ),
    (
        "acknowledge_subscription_purchase",
        {"package_name": "com.example.app", "subscription_id": "s", "purchase_token": "tok"},
    ),
    (
        "review_refund",
        {
            "package_name": "com.example.app",
            "order_id": "GPA.1",
            "pending_refund_token": "t",
            "refund_preference": "DECLINE",
            "sample_content_provided": False,
        },
    ),
    ("admob_create_app", {"platform": "ANDROID", "display_name": "App"}),
    (
        "admob_create_ad_unit",
        {"app_id": "ca-app-pub-1~2", "display_name": "Unit", "ad_format": "BANNER"},
    ),
    ("admob_create_ad_unit_mappings", {"mappings": []}),
    (
        "admob_create_mediation_group",
        {
            "display_name": "Group",
            "platform": "ANDROID",
            "ad_format": "BANNER",
            "ad_unit_ids": [],
            "lines": [],
        },
    ),
    ("admob_update_mediation_group", {"mediation_group_id": "1"}),
    (
        "admob_create_mediation_experiment",
        {
            "mediation_group_id": "1",
            "display_name": "Test",
            "treatment_percentage": 50,
            "treatment_lines": [],
        },
    ),
    ("admob_stop_mediation_experiment", {"mediation_group_id": "1", "keep": "A"}),
    (
        "bigquery_delete_rows",
        {"project_id": "p", "dataset_id": "d", "table_ids": ["t"], "where": "TRUE"},
    ),
    ("update_remote_config", {"project_id": "p", "changes": []}),
    ("rollback_remote_config", {"project_id": "p", "version": 1}),
    (
        "schedule_subscription_plan_transition",
        {
            "package_name": "com.example.app",
            "purchase_token": "t",
            "product_id": "p",
            "earliest_transition_time": "2027-01-01T00:00:00Z",
        },
    ),
    (
        "cancel_subscription_plan_transition",
        {"package_name": "com.example.app", "purchase_token": "t", "product_id": "p"},
    ),
    (
        "activate_subscription_offer_targeting",
        {"package_name": "com.example.app", "purchase_token": "t", "offer_id": "o"},
    ),
    (
        "deactivate_subscription_offer_targeting",
        {"package_name": "com.example.app", "purchase_token": "t", "offer_id": "o"},
    ),
    (
        "write_device_recall",
        {
            "package_name": "com.example.app",
            "integrity_token": "t",
            "bit_first": True,
            "bit_second": False,
            "bit_third": False,
        },
    ),
    (
        "create_game_achievement",
        {"application_id": "1", "name": {"en-US": "A"}, "description": {"en-US": "B"}},
    ),
    ("update_game_achievement", {"achievement_id": "a", "point_value": 10}),
    ("delete_game_achievement", {"achievement_id": "a"}),
    ("create_game_leaderboard", {"application_id": "1", "name": {"en-US": "A"}}),
    ("update_game_leaderboard", {"leaderboard_id": "l", "score_order": "SMALLER_IS_BETTER"}),
    ("delete_game_leaderboard", {"leaderboard_id": "l"}),
    ("appdist_upload_release", {"app_id": "1:1:android:a", "file_path": "app.apk"}),
    (
        "appdist_distribute_release",
        {"app_id": "1:1:android:a", "release_id": "r", "tester_emails": ["a@example.com"]},
    ),
    ("appdist_update_release_notes", {"app_id": "1:1:android:a", "release_id": "r", "text": "x"}),
    ("appdist_delete_releases", {"app_id": "1:1:android:a", "release_ids": ["r"]}),
    ("appdist_add_testers", {"project_number": "1", "emails": ["a@example.com"]}),
    ("appdist_remove_testers", {"project_number": "1", "emails": ["a@example.com"]}),
    ("appdist_create_group", {"project_number": "1", "alias": "qa", "display_name": "QA"}),
    ("appdist_delete_group", {"project_number": "1", "alias": "qa"}),
    (
        "appdist_add_group_members",
        {"project_number": "1", "alias": "qa", "emails": ["a@example.com"]},
    ),
    (
        "appdist_remove_group_members",
        {"project_number": "1", "alias": "qa", "emails": ["a@example.com"]},
    ),
    (
        "testlab_run_test",
        {
            "project_id": "p",
            "app_gcs_path": "gs://b/app.apk",
            "devices": [],
            "results_gcs_path": "gs://b/r/",
        },
    ),
    ("testlab_cancel_test", {"project_id": "p", "matrix_id": "m"}),
]


@pytest.mark.parametrize(("tool_name", "kwargs"), WRITE_TOOLS)
def test_write_tool_blocked_in_read_only(monkeypatch, tool_name, kwargs):
    monkeypatch.setattr(server, "READ_ONLY", True)
    mock_ctx = MagicMock()  # get_client_from_context must NOT be called
    monkeypatch.setattr(server, "get_client_from_context", mock_ctx)
    monkeypatch.setattr(server, "get_admob_client_from_context", mock_ctx)
    monkeypatch.setattr(server, "get_bigquery_client_from_context", mock_ctx)
    monkeypatch.setattr(server, "get_remote_config_client_from_context", mock_ctx)
    for getter in (
        "get_integrity_client_from_context",
        "get_games_client_from_context",
        "get_app_distribution_client_from_context",
        "get_test_lab_client_from_context",
    ):
        monkeypatch.setattr(server, getter, mock_ctx)

    result = getattr(server, tool_name)(**kwargs)

    assert "error" in result
    assert "read-only" in result["error"].lower()
    assert tool_name in result["error"]
    mock_ctx.assert_not_called()


def test_read_tool_not_blocked_in_read_only(monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    mock_client = MagicMock()
    mock_client.get_releases.return_value = []
    monkeypatch.setattr(server, "get_client_from_context", lambda: mock_client)

    result = server.get_releases("com.example.app")

    assert result == []
    mock_client.get_releases.assert_called_once_with("com.example.app")


# ---------------------------------------------------------------------------
# main() flag / env reconciliation
# ---------------------------------------------------------------------------


def test_main_read_only_flag_sets_global(monkeypatch):
    monkeypatch.delenv("PLAY_STORE_MCP_READ_ONLY", raising=False)
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server.mcp, "run", MagicMock())

    server.main(["--read-only"])

    assert server.READ_ONLY is True


def test_main_defaults_to_env_read_only(monkeypatch):
    monkeypatch.setenv("PLAY_STORE_MCP_READ_ONLY", "1")
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server.mcp, "run", MagicMock())

    server.main([])

    assert server.READ_ONLY is True


def test_main_read_only_by_default(monkeypatch):
    monkeypatch.delenv("PLAY_STORE_MCP_READ_ONLY", raising=False)
    monkeypatch.delenv("PLAY_STORE_MCP_ALLOW_WRITES", raising=False)
    monkeypatch.setattr(server, "READ_ONLY", False)  # ensure main() actively sets it
    monkeypatch.setattr(server.mcp, "run", MagicMock())

    server.main([])

    assert server.READ_ONLY is True


async def test_every_tool_declares_read_or_write_annotations() -> None:
    """Clients (and CodeMode's single `execute`) need per-tool hints: the 74 tools that
    honour read-only mode must say destructive, every other tool must say read-only."""
    import ast
    import inspect

    from play_store_mcp import server

    src = inspect.getsource(server)
    writes = {
        node.name
        for node in ast.parse(src).body
        if isinstance(node, ast.FunctionDef)
        and "_read_only_block(" in ast.get_source_segment(src, node)
        and any("mcp.tool" in ast.unparse(d) for d in node.decorator_list)
    }
    assert writes == {t[0] if isinstance(t, tuple) else t for t in WRITE_TOOLS}
    for node in ast.parse(src).body:
        if not isinstance(node, ast.FunctionDef):
            continue
        decos = [ast.unparse(d) for d in node.decorator_list if "mcp.tool" in ast.unparse(d)]
        if not decos:
            continue
        expected = "_WRITE_TOOL" if node.name in writes else "_READ_TOOL"
        assert decos == [f"mcp.tool(annotations={expected})"], (node.name, decos)
    assert (
        server._WRITE_TOOL.destructive_hint is True and server._WRITE_TOOL.read_only_hint is False
    )
    assert server._READ_TOOL.read_only_hint is True
