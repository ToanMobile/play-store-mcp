"""Firebase Remote Config: reading, changing values, rolling back."""

from __future__ import annotations

import copy
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from play_store_mcp import remote_config_client, server

PROJECT = "my-project"
PATH = f"/v1/projects/{PROJECT}/remoteConfig"
TEMPLATE: dict[str, Any] = {
    "conditions": [{"name": "Vietnam", "expression": "device.country in ['VN']"}],
    "parameters": {
        "cutoff": {"defaultValue": {"value": "0"}, "valueType": "NUMBER", "description": "UTC"},
        "in_app": {"defaultValue": {"useInAppDefault": True}},
        "unknown_to_us": {"defaultValue": {"futureValue": {"x": 1}}, "futureField": [1]},
    },
    "parameterGroups": {
        "Ads": {
            "description": "Switches",
            "parameters": {
                "ads_on": {
                    "defaultValue": {"value": "false"},
                    "conditionalValues": {"Vietnam": {"value": "true"}},
                    "valueType": "BOOLEAN",
                }
            },
        }
    },
    "version": {"versionNumber": "41", "updateTime": "2026-12-01T00:00:00Z"},
}
OLD = copy.deepcopy(TEMPLATE)
OLD["parameters"]["cutoff"]["defaultValue"]["value"] = "5"
del OLD["parameters"]["in_app"]
OLD["conditions"] = []


class Firebase:
    """Plays the API: the published template, its ETag and one older version."""

    def __init__(self) -> None:
        self.template = copy.deepcopy(TEMPLATE)
        self.etag = "etag-41"
        self.put: Any = None  # answer to a real update, instead of the default one
        self.sent: list[tuple[str, str, dict[str, Any], Any, str | None]] = []

    def request(
        self, uri: str, method: str = "GET", body: Any = None, headers: Any = None, **_: Any
    ) -> Any:
        parts = urlsplit(uri)
        query = {name: values[0] for name, values in parse_qs(parts.query).items()}
        content = json.loads(body) if body else None
        self.sent.append((method, parts.path, query, content, headers.get("If-Match")))
        answer = self._answer(method, parts.path, query, content, headers)
        if isinstance(answer, Exception):
            raise answer
        status, result = answer if isinstance(answer, tuple) else (200, answer)
        raw = result if isinstance(result, bytes) else json.dumps(result).encode()
        return httplib2.Response({"status": status, "etag": self.etag}), raw

    def _answer(self, method: str, path: str, query: Any, content: Any, headers: Any) -> Any:
        if path == f"{PATH}:listVersions":
            versions = [{"versionNumber": "41", "description": "why‮"}, {"versionNumber": "40"}]
            return {"versions": versions, "nextPageToken": "more"}
        if path == f"{PATH}:rollback":
            return {"version": {"versionNumber": "42", "rollbackSource": content["versionNumber"]}}
        assert path == PATH
        if method == "GET":
            return OLD if query.get("versionNumber") == "40" else self.template
        if headers["If-Match"] != self.etag:
            return 409, {"error": {"code": 409, "message": "version mismatch"}}
        if query == {"validateOnly": "true"}:
            return content
        return self.put or content | {"version": {"versionNumber": "42"}}

    def close(self) -> None:
        pass

    @property
    def writes(self) -> list[Any]:
        return [r for r in self.sent if r[0] != "GET" and r[2] != {"validateOnly": "true"}]


@pytest.fixture
def firebase(monkeypatch):
    fake = Firebase()
    client = remote_config_client.RemoteConfigClient(credentials_json={"type": "service_account"})
    client._http = fake
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server, "get_remote_config_client_from_context", lambda: client)
    return fake


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, {"project_id": PROJECT, **arguments})
    data: dict[str, Any] = result.structured_content
    return data


# --- reading -----------------------------------------------------------------------------


@pytest.mark.usefixtures("firebase")
async def test_parameters_of_groups_are_included():
    result = await _call("get_remote_config")
    assert list(result["parameters"]) == ["cutoff", "in_app", "unknown_to_us", "ads_on"]
    assert result["parameters"]["cutoff"] == TEMPLATE["parameters"]["cutoff"]
    assert result["conditions"] == TEMPLATE["conditions"]
    assert result["version"]["versionNumber"] == "41"


@pytest.mark.usefixtures("firebase")
async def test_only_the_wanted_keys():
    result = await _call("get_remote_config", keys=["ads_on", "typo"], version=40)
    assert list(result["parameters"]) == ["ads_on"]
    assert result["missing_keys"] == ["typo"]


async def test_versions(firebase):
    result = await _call("list_remote_config_versions", max_results=2)
    assert [v["versionNumber"] for v in result["versions"]] == ["41", "40"]
    assert result["versions"][0]["description"] == "why"
    assert result["truncated"] is True
    assert firebase.sent[-1][2] == {"pageSize": "2"}
    assert (
        "between 1 and 300" in (await _call("list_remote_config_versions", max_results=0))["error"]
    )


# --- changing ------------------------------------------------------------------------------

CHANGES = [
    {"key": "cutoff", "value": "1767225600000"},
    {"key": "ads_on", "value": "false", "condition": "Vietnam"},
    {"key": "fresh", "value": "{}", "value_type": "JSON"},
]


async def test_a_change_is_checked_previewed_and_then_published(firebase):
    first = await _call("update_remote_config", changes=CHANGES, description="Listing is live")
    assert first["preview"]["changes"] == [
        {"key": "cutoff", "condition": None, "before": "0", "after": "1767225600000"},
        {"key": "ads_on", "condition": "Vietnam", "before": "true", "after": "false"},
        {
            "key": "fresh",
            "condition": None,
            "before": None,
            "after": "{}",
            "new_parameter": True,
        },
    ]
    assert [r[:3] for r in firebase.sent] == [
        ("GET", PATH, {}),
        ("PUT", PATH, {"validateOnly": "true"}),
    ]
    assert firebase.writes == []

    second = await _call(
        "update_remote_config",
        changes=CHANGES,
        description="Listing is live",
        confirm_token=first["confirm_token"],
    )
    assert second["success"] is True
    assert second["version"] == {"versionNumber": "42"}
    expected = copy.deepcopy(TEMPLATE)
    expected["parameters"]["cutoff"]["defaultValue"] = {"value": "1767225600000"}
    expected["parameters"]["fresh"] = {"valueType": "JSON", "defaultValue": {"value": "{}"}}
    group = expected["parameterGroups"]["Ads"]["parameters"]
    group["ads_on"]["conditionalValues"]["Vietnam"] = {"value": "false"}
    expected["version"] = {"description": "Listing is live"}
    # Everything else is sent back as it came, also what this client does not know.
    assert firebase.writes == [("PUT", PATH, {}, expected, "etag-41")]


async def test_a_publication_in_between_needs_a_new_confirmation(firebase):
    token = (await _call("update_remote_config", changes=CHANGES))["confirm_token"]
    firebase.etag = "etag-42"
    result = await _call("update_remote_config", changes=CHANGES, confirm_token=token)
    assert "not valid" in result["error"]
    assert firebase.writes == []


async def test_a_dynamic_value_is_shown_before_it_is_replaced(firebase):
    result = await _call("update_remote_config", changes=[{"key": "in_app", "value": "x"}])
    assert result["preview"]["changes"][0]["before"] == {"useInAppDefault": True}
    assert firebase.writes == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ([], "nothing to change"),
        ([CHANGES[0], CHANGES[0]], "given twice"),
        ([{"key": "cutoff", "value": "0"}], "already have these values"),
        ([{"key": "cutoff", "value": "1", "condition": "Mars"}], "Conditions: Vietnam"),
        ([{"key": "cutoff", "value": "1", "value_type": "STRING"}], "has the type NUMBER"),
    ],
)
async def test_bad_changes_are_refused(firebase, changes, message):
    assert message in (await _call("update_remote_config", changes=changes))["error"]
    assert [r[0] for r in firebase.sent] == ["GET"]


@pytest.mark.parametrize("change", [{"key": "a-b", "value": "1"}, {"key": "a", "valeu": "1"}])
async def test_a_malformed_change_is_refused(firebase, change):
    with pytest.raises(ToolError):
        await _call("update_remote_config", changes=[change])
    assert firebase.sent == []


async def test_a_config_that_google_refuses_gets_no_token(firebase, monkeypatch):
    refusal = {"error": {"code": 400, "message": "cutoff is not a number"}}
    monkeypatch.setattr(
        firebase, "_answer", lambda method, *_: TEMPLATE if method == "GET" else (400, refusal)
    )
    result = await _call("update_remote_config", changes=CHANGES)
    assert "Failed to check the new Remote Config: HTTP 400: cutoff is not" in result["error"]
    assert "confirm_token" not in result


@pytest.mark.parametrize(
    "answer", [(503, {}), (200, b"<html>"), (200, []), TimeoutError("timed out")]
)
async def test_an_unclear_publication_is_not_repeated_and_says_so(firebase, answer):
    firebase.put = answer
    token = (await _call("update_remote_config", changes=CHANGES))["confirm_token"]
    result = await _call("update_remote_config", changes=CHANGES, confirm_token=token)
    assert "may have been applied" in result["error"]
    assert len(firebase.writes) == 1


async def test_without_an_etag_nothing_is_sent(firebase):
    firebase.etag = ""
    assert "no ETag" in (await _call("update_remote_config", changes=CHANGES))["error"]
    assert [r[0] for r in firebase.sent] == ["GET"]


async def test_the_project_cannot_change_the_address(firebase):
    result = await _call("get_remote_config", project_id="x/../y")
    assert "project_id" in result["error"]
    assert firebase.sent == []


# --- rolling back --------------------------------------------------------------------------


async def test_a_rollback_shows_everything_it_changes(firebase):
    first = await _call("rollback_remote_config", version=40)
    assert first["preview"]["conditions_change"] is True
    changes = {c["key"]: (c["before"], c["after"]) for c in first["preview"]["parameters"]}
    assert changes == {
        "cutoff": (TEMPLATE["parameters"]["cutoff"], OLD["parameters"]["cutoff"]),
        "in_app": (TEMPLATE["parameters"]["in_app"], None),
    }
    assert firebase.writes == []
    result = await _call("rollback_remote_config", version=40, confirm_token=first["confirm_token"])
    assert result == {"success": True, "version": {"versionNumber": "42", "rollbackSource": "40"}}
    assert firebase.writes == [("POST", f"{PATH}:rollback", {}, {"versionNumber": "40"}, None)]


async def test_a_rollback_to_the_same_content_is_refused(firebase):
    assert "same content" in (await _call("rollback_remote_config", version=41))["error"]
    assert firebase.writes == []
