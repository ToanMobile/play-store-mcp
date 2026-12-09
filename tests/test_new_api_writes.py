"""Writes of the new APIs: sent once, confirmations bound to what was shown, partial results.

Covers Play Integrity, Play Games, App Distribution and Test Lab through their MCP tools,
with services built from Google's bundled discovery documents over a fake transport.
"""

from __future__ import annotations

import copy
from typing import Any

import pytest
from fastmcp import Client

from play_store_mcp import (
    app_distribution_client,
    failure_log,
    games_client,
    integrity_client,
    server,
    test_lab_client,
)
from tests.fake_transport import RecordingHttp, service

APP = "1:123456789:android:0a1b2c3d"
OPERATION = f"projects/123456789/apps/{APP}/releases/-/operations/op1"
RELEASE = {"name": f"projects/123456789/apps/{APP}/releases/r1", "displayVersion": "1.0"}
DONE = {"name": OPERATION, "done": True, "response": {"release": RELEASE}}
UNCLEAR = (503, {"error": {"code": 503, "message": "busy"}})
DEVICE = {"model": "oriole", "version": "33"}


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as mcp_client:
        result = await mcp_client.call_tool(tool, arguments)
    data: dict[str, Any] = result.structured_content
    return data


@pytest.fixture
def install(monkeypatch):
    """Put a client of ``kind`` over a scripted transport behind its getter."""

    def _install(kind: str, *script: Any) -> RecordingHttp:
        http = RecordingHttp(*script)
        credentials = {"credentials_json": {"type": "service_account"}}
        if kind == "games":
            client: Any = games_client.GamesClient(**credentials)
            client._service = service("gamesConfiguration", "v1configuration", http)
        elif kind == "integrity":
            client = integrity_client.IntegrityClient(**credentials)
            client._service = service("playintegrity", "v1", http)
        elif kind == "appdist":
            client = app_distribution_client.AppDistributionClient(**credentials)
            client._service = service("firebaseappdistribution", "v1", http)
            client._upload_http = http
            monkeypatch.setattr(app_distribution_client.time, "sleep", lambda _s: None)
        else:
            client = test_lab_client.TestLabClient(**credentials)
            client._service = service("testing", "v1", http)
        monkeypatch.setattr(server, "READ_ONLY", False)
        getter = {
            "games": "get_games_client_from_context",
            "integrity": "get_integrity_client_from_context",
            "appdist": "get_app_distribution_client_from_context",
            "testlab": "get_test_lab_client_from_context",
        }[kind]
        monkeypatch.setattr(server, getter, lambda: client)
        return http

    return _install


@pytest.fixture
def build_file(tmp_path):
    path = tmp_path / "app.apk"
    path.write_bytes(b"apk")
    return str(path)


# --- a write without a clear answer is sent once and says it may have been applied ------


async def _confirmed(tool: str, **arguments: Any) -> dict[str, Any]:
    first = await _call(tool, **arguments)
    return await _call(tool, **arguments, confirm_token=first["confirm_token"])


@pytest.mark.parametrize(
    ("kind", "tool", "arguments", "confirm"),
    [
        (
            "games",
            "create_game_achievement",
            {"application_id": "1", "name": {"en": "A"}, "description": {"en": "B"}},
            False,
        ),
        ("games", "create_game_leaderboard", {"application_id": "1", "name": {"en": "A"}}, False),
        (
            "appdist",
            "appdist_distribute_release",
            {"app_id": APP, "release_id": "r1", "tester_emails": ["a@example.com"]},
            False,
        ),
        (
            "appdist",
            "appdist_add_testers",
            {"project_number": "1", "emails": ["a@example.com"]},
            False,
        ),
        (
            "appdist",
            "appdist_add_group_members",
            {"project_number": "1", "alias": "qa", "emails": ["a@example.com"]},
            False,
        ),
        (
            "appdist",
            "appdist_create_group",
            {"project_number": "1", "alias": "qa", "display_name": "QA"},
            False,
        ),
        (
            "appdist",
            "appdist_remove_testers",
            {"project_number": "1", "emails": ["a@example.com"]},
            True,
        ),
        (
            "integrity",
            "write_device_recall",
            {
                "package_name": "com.example.app",
                "integrity_token": "tok",
                "bit_first": True,
                "bit_second": True,
                "bit_third": False,
            },
            True,
        ),
        (
            "testlab",
            "testlab_run_test",
            {
                "project_id": "p",
                "app_gcs_path": "gs://bkt/app.apk",
                "devices": [DEVICE],
                "results_gcs_path": "gs://bkt/r/",
            },
            True,
        ),
        ("testlab", "testlab_cancel_test", {"project_id": "p", "matrix_id": "m"}, False),
    ],
)
async def test_a_write_without_a_clear_answer_is_sent_once(install, kind, tool, arguments, confirm):
    http = install(kind, UNCLEAR)
    result = await (_confirmed(tool, **arguments) if confirm else _call(tool, **arguments))
    assert "may have been applied" in result["error"]
    writes = [m for m in http.methods if m != "GET"]
    assert len(writes) == 1


async def test_a_game_delete_without_a_clear_answer_is_sent_once(install):
    http = install("games", (200, {"id": "a"}), (200, {"id": "a"}), ConnectionResetError("gone"))
    result = await _confirmed("delete_game_achievement", achievement_id="a")
    assert "may have been applied" in result["error"]
    assert http.methods.count("DELETE") == 1


# --- a confirm_token is bound to what the preview showed ----------------------------------


@pytest.mark.parametrize(
    ("kind", "tool", "arguments", "changed"),
    [
        (
            "testlab",
            "testlab_run_test",
            {
                "project_id": "p",
                "app_gcs_path": "gs://bkt/app.apk",
                "devices": [DEVICE],
                "results_gcs_path": "gs://bkt/r/",
            },
            {"devices": [DEVICE, {"model": "tab", "version": "34"}]},
        ),
        (
            "appdist",
            "appdist_remove_testers",
            {"project_number": "1", "emails": ["a@example.com"]},
            {"emails": ["b@example.com"]},
        ),
        (
            "integrity",
            "write_device_recall",
            {
                "package_name": "com.example.app",
                "integrity_token": "tok",
                "bit_first": True,
                "bit_second": True,
                "bit_third": False,
            },
            {"integrity_token": "other-device"},
        ),
    ],
)
async def test_a_token_for_other_arguments_is_refused(install, kind, tool, arguments, changed):
    http = install(kind, (200, {}))
    token = (await _call(tool, **arguments))["confirm_token"]
    result = await _call(tool, **{**arguments, **changed}, confirm_token=token)
    assert "not valid" in result["error"]
    assert [m for m in http.methods if m != "GET"] == []


@pytest.mark.parametrize(
    ("kind", "tool", "arguments", "before", "after"),
    [
        (
            "games",
            "delete_game_leaderboard",
            {"leaderboard_id": "l"},
            {"id": "l", "scoreOrder": "LARGER_IS_BETTER"},
            {"id": "l", "scoreOrder": "SMALLER_IS_BETTER"},
        ),
        (
            "appdist",
            "appdist_delete_group",
            {"project_number": "1", "alias": "qa"},
            {"name": "projects/1/groups/qa", "testerCount": 3},
            {"name": "projects/1/groups/qa", "testerCount": 40},
        ),
        (
            "appdist",
            "appdist_delete_releases",
            {"app_id": APP, "release_ids": ["r1"]},
            RELEASE,
            {**RELEASE, "displayVersion": "2.0"},
        ),
    ],
)
async def test_a_token_is_refused_when_the_thing_changed(
    install, kind, tool, arguments, before, after
):
    http = install(kind, (200, before), (200, after))
    token = (await _call(tool, **arguments))["confirm_token"]
    result = await _call(tool, **arguments, confirm_token=token)
    assert "not valid" in result["error"]
    assert [m for m in http.methods if m != "GET"] == []


async def test_deleting_releases_binds_the_ids(install):
    http = install("appdist", (200, RELEASE))
    token = (await _call("appdist_delete_releases", app_id=APP, release_ids=["r1"]))[
        "confirm_token"
    ]
    result = await _call(
        "appdist_delete_releases", app_id=APP, release_ids=["r1", "r1 "], confirm_token=token
    )
    # The same release named twice is still the same deletion.
    assert result == {"success": True, "deleted": ["r1"]}
    assert http.methods.count("POST") == 1


# --- an upload that worked is reported as such, whatever fails after it -----------------


async def test_a_lost_poll_says_the_build_was_uploaded(install, build_file):
    install("appdist", (200, {"name": OPERATION, "done": False}), ConnectionResetError("gone"))
    result = await _call("appdist_upload_release", app_id=APP, file_path=build_file)
    upload = result["upload"]
    assert upload["done"] is False
    assert upload["operation"] == OPERATION
    assert "do not upload it again" in upload["note"]
    assert "success" not in result


async def test_failed_notes_keep_the_release_and_name_the_step(install, build_file):
    http = install("appdist", (200, DONE), UNCLEAR)
    result = await _call(
        "appdist_upload_release",
        app_id=APP,
        file_path=build_file,
        release_notes="Fixes",
        group_aliases=["qa"],
    )
    assert result["upload"]["release"]["release_id"] == "r1"
    assert result["failed_step"] == "release_notes"
    assert "may have been applied" in result["error"]
    assert result["not_done"] == ["testers"]
    assert http.methods == ["POST", "PATCH"]


async def test_a_refused_distribution_keeps_the_notes(install, build_file):
    install(
        "appdist", (200, DONE), (200, RELEASE), (403, {"error": {"code": 403, "message": "no"}})
    )
    result = await _call(
        "appdist_upload_release",
        app_id=APP,
        file_path=build_file,
        release_notes="Fixes",
        tester_emails=["a@example.com"],
    )
    assert result["release"]["release_id"] == "r1"
    assert result["failed_step"] == "testers"
    assert result["not_done"] == []
    assert "success" not in result


async def test_a_finished_upload_without_a_release(install, build_file):
    http = install("appdist", (200, {"name": OPERATION, "done": True, "response": {}}))
    result = await _call(
        "appdist_upload_release", app_id=APP, file_path=build_file, release_notes="x"
    )
    assert result["upload"]["release"] is None
    assert result["not_done"] == ["release_notes"]
    assert http.methods == ["POST"]


@pytest.mark.parametrize(
    "operation",
    [
        f"projects/123/apps/{APP}/releases/-/operations/x?y=1",
        f"projects/123/apps/{APP}/releases/-/operations/x%2F",
        f"projects/123/apps/{APP}/releases/../operations/x",
        "projects/123/apps/a/releases/-/operations/x#y",
    ],
)
async def test_an_unsafe_operation_name_is_refused(install, operation):
    http = install("appdist", (200, DONE))
    result = await _call("appdist_get_upload_status", operation=operation)
    assert "operation must be" in result["error"]
    assert http.requests == []


async def test_listing_stops_after_a_page_limit(install):
    http = install("appdist", (200, {"releases": [], "nextPageToken": "again"}))
    result = await _call("appdist_list_releases", app_id=APP, max_results=5)
    assert result["truncated"] is True
    assert len(http.requests) == app_distribution_client._MAX_PAGES


# --- Play Games updates keep what they were not asked to change --------------------------


async def test_an_update_without_a_draft_starts_from_the_published_version(install):
    published = {
        "name": {"translations": [{"locale": "en", "value": "Hero"}]},
        "description": {"translations": [{"locale": "en", "value": "Win"}]},
        "pointValue": 5,
        "iconUrl": "https://x/icon.png",
        "sortRank": 1,
    }
    current = {"id": "a", "achievementType": "STANDARD", "published": published}
    http = install("games", (200, current), (200, current))
    await _call("update_game_achievement", achievement_id="a", point_value=20)
    draft = http.bodies[1]["draft"]
    assert draft["name"] == published["name"]
    assert draft["description"] == published["description"]
    assert draft["pointValue"] == 20
    assert "iconUrl" not in draft
    assert "published" not in http.bodies[1]


async def test_top_level_fields_stay_top_level(install):
    current = {"id": "a", "achievementType": "STANDARD", "initialState": "REVEALED", "draft": {}}
    http = install("games", (200, current), (200, current))
    await _call("update_game_achievement", achievement_id="a", initial_state="HIDDEN")
    assert http.bodies[1]["initialState"] == "HIDDEN"
    assert "initialState" not in http.bodies[1]["draft"]


async def test_a_numeric_format_change_keeps_the_suffix(install):
    suffix = {"other": {"translations": [{"locale": "en", "value": " pts"}]}}
    current = {
        "id": "l",
        "draft": {"scoreFormat": {"numberFormatType": "NUMERIC", "suffix": copy.deepcopy(suffix)}},
    }
    http = install("games", (200, current), (200, current))
    await _call(
        "update_game_leaderboard", leaderboard_id="l", score_format="NUMERIC", decimal_places=2
    )
    assert http.bodies[1]["draft"]["scoreFormat"] == {
        "numberFormatType": "NUMERIC",
        "numDecimalPlaces": 2,
        "suffix": suffix,
    }


# --- smaller things ----------------------------------------------------------------------


async def test_a_device_version_given_as_a_number_is_accepted(install):
    install("testlab", (200, {}))
    result = await _call(
        "testlab_run_test",
        project_id="p",
        app_gcs_path="gs://bkt/app.apk",
        devices=[{"model": "oriole", "version": 33}],
        results_gcs_path="gs://bkt/r/",
    )
    assert result["preview"]["devices"][0]["version"] == "33"


async def test_cancel_plan_transition_sends_the_etag(monkeypatch):
    from play_store_mcp import client as client_module
    from tests.fake_transport import publisher

    http = RecordingHttp((200, {}))
    client = client_module.PlayStoreClient(credentials_json={"type": "service_account"})
    client._service = publisher(http)
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server, "get_client_from_context", lambda: client)
    await _call(
        "cancel_subscription_plan_transition",
        package_name="com.example.app",
        purchase_token="t",
        product_id="p",
        etag="e7",
    )
    assert http.bodies[0] == {"productId": "p", "etag": "e7"}


async def test_decoded_verdicts_lose_terminal_escapes(install):
    install("integrity", (200, {"tokenPayloadExternal": {"x": "\x1b[31mred‮"}}))
    result = await _call(
        "decode_integrity_token", package_name="com.example.app", integrity_token="tok"
    )
    assert result["payload"] == {"x": "red"}


def test_the_failure_log_leaves_out_tester_addresses():
    arguments = {"emails": ["a@example.com"], "tester_emails": ["b@example.com"], "alias": "qa"}
    logged = failure_log._loggable_arguments(arguments)
    assert logged["emails"] == "[redacted]"
    assert logged["tester_emails"] == "[redacted]"
    assert logged["alias"] == "qa"


# --- second review: setup errors, uploads that never left, checks before a preview -------


@pytest.mark.parametrize(
    "client_class",
    [
        integrity_client.IntegrityClient,
        games_client.GamesClient,
        app_distribution_client.AppDistributionClient,
        test_lab_client.TestLabClient,
    ],
)
def test_a_key_with_missing_fields_is_a_clear_error(client_class):
    client = client_class(credentials_json={"type": "service_account", "project_id": "p"})
    with pytest.raises(server.PlayStoreClientError, match="Failed to set up"):
        client._get_service()


async def test_a_tool_reports_a_broken_key_instead_of_failing(monkeypatch):
    broken = games_client.GamesClient(credentials_json={"type": "service_account"})
    monkeypatch.setattr(server, "get_games_client_from_context", lambda: broken)
    result = await _call("list_game_achievements", application_id="1")
    assert "Failed to set up" in result["error"]


async def test_an_upload_that_never_left_is_a_plain_failure(install, build_file):
    import httplib2

    http = install("appdist", httplib2.ServerNotFoundError("no DNS"))
    result = await _call("appdist_upload_release", app_id=APP, file_path=build_file)
    assert "Failed to upload the build" in result["error"]
    assert "may have been applied" not in result["error"]
    assert len(http.requests) == 1


@pytest.mark.parametrize("name", ["ứng-dụng.apk", "app\rx.apk"])
async def test_a_file_name_a_header_cannot_carry_is_left_out(install, tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b"apk")
    http = install("appdist", (200, DONE))
    result = await _call("appdist_upload_release", app_id=APP, file_path=str(path))
    assert result["success"] is True
    assert "X-Goog-Upload-File-Name" not in http.headers[0]


@pytest.mark.parametrize(
    "release_ids", [[], [f"r{i}" for i in range(101)]], ids=["none", "too-many"]
)
async def test_release_ids_are_counted_before_any_request(install, release_ids):
    http = install("appdist", (200, RELEASE))
    result = await _call("appdist_delete_releases", app_id=APP, release_ids=release_ids)
    assert "Give 1 to 100" in result["error"]
    assert http.requests == []


@pytest.mark.parametrize(
    ("kind", "tool", "arguments"),
    [
        (
            "integrity",
            "write_device_recall",
            {
                "package_name": "not a package",
                "integrity_token": "tok",
                "bit_first": True,
                "bit_second": True,
                "bit_third": True,
            },
        ),
        (
            "appdist",
            "appdist_remove_testers",
            {"project_number": "my-project", "emails": ["a@example.com"]},
        ),
        (
            "testlab",
            "testlab_run_test",
            {
                "project_id": "a/b",
                "app_gcs_path": "gs://bkt/app.apk",
                "devices": [DEVICE],
                "results_gcs_path": "gs://bkt/r/",
            },
        ),
    ],
)
async def test_bad_input_gets_no_confirm_token(install, kind, tool, arguments):
    http = install(kind, (200, {}))
    result = await _call(tool, **arguments)
    assert "error" in result
    assert "confirm_token" not in result
    assert http.requests == []


async def test_a_last_page_longer_than_asked_is_truncated(install):
    install("games", (200, {"items": [{"id": "a"}, {"id": "b"}, {"id": "c"}]}))
    result = await _call("list_game_achievements", application_id="1", max_results=2)
    assert result["count"] == 2
    assert result["truncated"] is True


async def test_empty_release_notes_count_as_a_step_not_done(install, build_file, monkeypatch):
    monkeypatch.setattr(app_distribution_client, "UPLOAD_WAIT_SECONDS", 0)
    install("appdist", (200, {"name": OPERATION, "done": False}))
    result = await _call(
        "appdist_upload_release", app_id=APP, file_path=build_file, release_notes=""
    )
    assert result["not_done"] == ["release_notes"]
