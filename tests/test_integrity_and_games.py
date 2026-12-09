"""Play Integrity (decode, device recall) and Play Games Services configuration."""

from __future__ import annotations

import copy
from typing import Any

import pytest
from fastmcp import Client

from play_store_mcp import games_client, integrity_client, server
from tests.fake_transport import RecordingHttp, service

PKG = "com.example.app"
TOKEN = "eyJhbGciOiJBMjU2S1ciLCJlbmMiOiJBMjU2R0NNIn0.integrity-token"
PAYLOAD = {
    "requestDetails": {"requestPackageName": PKG, "nonce": "n1"},
    "appIntegrity": {"appRecognitionVerdict": "PLAY_RECOGNIZED"},
    "deviceIntegrity": {"deviceRecognitionVerdict": ["MEETS_DEVICE_INTEGRITY"]},
    "accountDetails": {"appLicensingVerdict": "LICENSED"},
}


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as mcp_client:
        result = await mcp_client.call_tool(tool, arguments)
    data: dict[str, Any] = result.structured_content
    return data


# --- Play Integrity ---------------------------------------------------------------------


@pytest.fixture
def integrity(monkeypatch):
    def install(*script: Any) -> RecordingHttp:
        http = RecordingHttp(*script)
        client = integrity_client.IntegrityClient(credentials_json={"type": "service_account"})
        client._service = service("playintegrity", "v1", http)
        monkeypatch.setattr(server, "READ_ONLY", False)
        monkeypatch.setattr(server, "get_integrity_client_from_context", lambda: client)
        return http

    return install


@pytest.mark.parametrize(
    ("tool", "verb"),
    [
        ("decode_integrity_token", "decodeIntegrityToken"),
        ("decode_pc_integrity_token", "decodePcIntegrityToken"),
    ],
)
async def test_decode_returns_the_verdicts_and_not_the_token(integrity, tool, verb):
    http = integrity((200, {"tokenPayloadExternal": PAYLOAD}))
    result = await _call(tool, package_name=PKG, integrity_token=TOKEN)
    assert result == {"payload": PAYLOAD}
    assert http.path() == f"/v1/{PKG}:{verb}"
    assert http.bodies[0] == {"integrityToken": TOKEN}
    assert TOKEN not in str(result)


async def test_decode_is_a_read_and_works_in_read_only_mode(integrity, monkeypatch):
    integrity((200, {"tokenPayloadExternal": PAYLOAD}))
    monkeypatch.setattr(server, "READ_ONLY", True)
    result = await _call("decode_integrity_token", package_name=PKG, integrity_token=TOKEN)
    assert result["payload"] == PAYLOAD


@pytest.mark.parametrize("token", ["", "two words", "x" * 70_000])
async def test_a_malformed_token_is_refused_before_any_request(integrity, token):
    http = integrity((200, {}))
    result = await _call("decode_integrity_token", package_name=PKG, integrity_token=token)
    assert "integrity_token" in result["error"]
    assert http.requests == []


async def test_a_package_that_would_change_the_path_is_refused(integrity):
    http = integrity((200, {}))
    result = await _call("decode_integrity_token", package_name="a/b", integrity_token=TOKEN)
    assert "Invalid package name" in result["error"]
    assert http.requests == []


async def test_device_recall_needs_a_confirmation(integrity):
    http = integrity((200, {}))
    arguments = {
        "package_name": PKG,
        "integrity_token": TOKEN,
        "bit_first": True,
        "bit_second": False,
        "bit_third": True,
    }
    first = await _call("write_device_recall", **arguments)
    assert first["confirmation_required"] is True
    assert first["preview"]["new_values"] == [True, False, True]
    assert TOKEN not in str(first)
    assert http.requests == []

    second = await _call("write_device_recall", **arguments, confirm_token=first["confirm_token"])
    assert second["success"] is True
    assert http.path() == f"/v1/{PKG}/deviceRecall:write"
    assert http.bodies[0] == {
        "integrityToken": TOKEN,
        "newValues": {"bitFirst": True, "bitSecond": False, "bitThird": True},
    }


async def test_a_recall_token_for_other_bits_is_refused(integrity):
    http = integrity((200, {}))
    arguments = {"package_name": PKG, "integrity_token": TOKEN, "bit_second": False}
    first = await _call("write_device_recall", bit_first=True, bit_third=True, **arguments)
    result = await _call(
        "write_device_recall",
        bit_first=False,
        bit_third=True,
        confirm_token=first["confirm_token"],
        **arguments,
    )
    assert "not valid" in result["error"]
    assert http.requests == []


# --- Play Games Services configuration ---------------------------------------------------

ACHIEVEMENT = {
    "kind": "gamesConfiguration#achievementConfiguration",
    "id": "CgkI1",
    "token": "tok",
    "achievementType": "INCREMENTAL",
    "initialState": "REVEALED",
    "stepsToUnlock": 10,
    "draft": {
        "name": {"translations": [{"locale": "en-US", "value": "Collector"}]},
        "description": {"translations": [{"locale": "en-US", "value": "Collect 10"}]},
        "pointValue": 10,
        "sortRank": 3,
        "futureField": {"x": 1},
    },
    "published": {"pointValue": 5},
}
LEADERBOARD = {
    "id": "CgkI2",
    "scoreOrder": "LARGER_IS_BETTER",
    "scoreMin": "0",
    "scoreMax": "1000",
    "draft": {
        "name": {"translations": [{"locale": "en-US", "value": "High scores"}]},
        "scoreFormat": {"numberFormatType": "NUMERIC", "numDecimalPlaces": 0},
    },
    "published": {},
}


@pytest.fixture
def games(monkeypatch):
    def install(*script: Any) -> RecordingHttp:
        http = RecordingHttp(*script)
        client = games_client.GamesClient(credentials_json={"type": "service_account"})
        client._service = service("gamesConfiguration", "v1configuration", http)
        monkeypatch.setattr(server, "READ_ONLY", False)
        monkeypatch.setattr(server, "get_games_client_from_context", lambda: client)
        return http

    return install


async def test_list_achievements_pages_until_max_results(games):
    http = games(
        (200, {"items": [{"id": "a"}, {"id": "b"}], "nextPageToken": "p2"}),
        (200, {"items": [{"id": "c"}], "nextPageToken": "p3"}),
    )
    result = await _call("list_game_achievements", application_id="123", max_results=3)
    assert [a["id"] for a in result["achievements"]] == ["a", "b", "c"]
    assert result["truncated"] is True
    assert http.path(0) == "/games/v1configuration/applications/123/achievements"
    assert http.query(1)["pageToken"] == ["p2"]
    assert http.query(1)["maxResults"] == ["1"]


async def test_create_incremental_achievement(games):
    http = games((200, {"id": "new"}))
    result = await _call(
        "create_game_achievement",
        application_id="123",
        name={"en-US": "First win", "vi": "Thắng trận đầu"},
        description={"en-US": "Win once", "vi": "Thắng một trận"},
        achievement_type="INCREMENTAL",
        steps_to_unlock=5,
        point_value=15,
    )
    assert result["success"] is True
    assert http.methods == ["POST"]
    body = http.bodies[0]
    assert body["achievementType"] == "INCREMENTAL"
    assert body["stepsToUnlock"] == 5
    assert body["draft"]["pointValue"] == 15
    assert body["draft"]["name"]["translations"][1] == {
        "kind": "gamesConfiguration#localizedString",
        "locale": "vi",
        "value": "Thắng trận đầu",
    }


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"point_value": 7}, "multiple of 5"),
        ({"point_value": 1005}, "multiple of 5"),
        ({"steps_to_unlock": 3}, "only there"),
        ({"achievement_type": "INCREMENTAL"}, "only there"),
        ({"name": {}}, "at least one locale"),
    ],
)
async def test_achievement_input_is_checked_before_any_request(games, arguments, message):
    http = games((200, {}))
    result = await _call(
        "create_game_achievement",
        **{
            "application_id": "123",
            "name": {"en-US": "A"},
            "description": {"en-US": "B"},
            **arguments,
        },
    )
    assert message in result["error"]
    assert http.requests == []


async def test_update_changes_only_the_given_fields(games):
    http = games((200, copy.deepcopy(ACHIEVEMENT)), (200, ACHIEVEMENT))
    result = await _call("update_game_achievement", achievement_id="CgkI1", point_value=20)
    assert result["success"] is True
    assert http.methods == ["GET", "PUT"]
    sent = http.bodies[1]
    expected = copy.deepcopy(ACHIEVEMENT)
    del expected["published"]
    expected["draft"]["pointValue"] = 20
    assert sent == expected


async def test_update_with_the_same_values_sends_nothing(games):
    http = games((200, copy.deepcopy(ACHIEVEMENT)))
    result = await _call("update_game_achievement", achievement_id="CgkI1", point_value=10)
    assert "nothing to change" in result["error"]
    assert http.methods == ["GET"]


async def test_steps_only_change_for_an_incremental_achievement(games):
    standard = {**copy.deepcopy(ACHIEVEMENT), "achievementType": "STANDARD"}
    http = games((200, standard))
    result = await _call("update_game_achievement", achievement_id="CgkI1", steps_to_unlock=4)
    assert "only for an INCREMENTAL" in result["error"]
    assert http.methods == ["GET"]


async def test_delete_achievement_needs_a_confirmation(games):
    http = games((200, ACHIEVEMENT), (200, ACHIEVEMENT), (204, {}))
    first = await _call("delete_game_achievement", achievement_id="CgkI1")
    assert first["confirmation_required"] is True
    assert http.methods == ["GET"]
    second = await _call(
        "delete_game_achievement", achievement_id="CgkI1", confirm_token=first["confirm_token"]
    )
    assert second == {"success": True, "deleted": "CgkI1"}
    assert http.methods == ["GET", "GET", "DELETE"]
    assert http.path() == "/games/v1configuration/achievements/CgkI1"


async def test_create_currency_leaderboard(games):
    http = games((200, {"id": "lb"}))
    result = await _call(
        "create_game_leaderboard",
        application_id="123",
        name={"en-US": "Richest"},
        score_format="CURRENCY",
        currency_code="usd",
        score_min=0,
        score_max=10**12,
    )
    assert result["success"] is True
    body = http.bodies[0]
    assert body["draft"]["scoreFormat"] == {"numberFormatType": "CURRENCY", "currencyCode": "USD"}
    assert body["scoreMin"] == "0"
    assert body["scoreMax"] == "1000000000000"


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"score_format": "CURRENCY"}, "currency_code is needed"),
        ({"currency_code": "USD"}, "currency_code is needed"),
        ({"score_format": "TIME_DURATION", "decimal_places": 2}, "only for NUMERIC"),
        ({"score_min": 10, "score_max": 1}, "greater than score_max"),
    ],
)
async def test_leaderboard_input_is_checked_before_any_request(games, arguments, message):
    http = games((200, {}))
    result = await _call(
        "create_game_leaderboard", application_id="123", name={"en-US": "A"}, **arguments
    )
    assert message in result["error"]
    assert http.requests == []


async def test_update_leaderboard_keeps_limits_it_was_not_given(games):
    http = games((200, copy.deepcopy(LEADERBOARD)), (200, LEADERBOARD))
    result = await _call(
        "update_game_leaderboard", leaderboard_id="CgkI2", score_order="SMALLER_IS_BETTER"
    )
    assert result["success"] is True
    sent = http.bodies[1]
    assert sent["scoreOrder"] == "SMALLER_IS_BETTER"
    assert (sent["scoreMin"], sent["scoreMax"]) == ("0", "1000")
    assert "published" not in sent


async def test_update_leaderboard_minimum_above_the_kept_maximum_is_refused(games):
    http = games((200, copy.deepcopy(LEADERBOARD)))
    result = await _call("update_game_leaderboard", leaderboard_id="CgkI2", score_min=5000)
    assert "greater than score_max" in result["error"]
    assert http.methods == ["GET"]


async def test_an_id_that_would_change_the_path_is_refused(games):
    http = games((200, {}))
    result = await _call("get_game_leaderboard", leaderboard_id="../achievements/x")
    assert "not allowed" in result["error"]
    assert http.requests == []
