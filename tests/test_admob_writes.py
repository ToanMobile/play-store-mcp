"""AdMob: the tools that create or change something, and the sign-in they need."""

from __future__ import annotations

import json
from typing import Any, get_args

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from play_store_mcp import admob_auth, admob_client, admob_writes, server
from tests.test_admob import (  # noqa: F401 - the fixtures are used by name
    ACCOUNT,
    TOKEN,
    _discovery,
    _login,
    admob,
    client_file,
    google,
)

APP = f"ca-app-{ACCOUNT}~11"
UNIT = f"ca-app-{ACCOUNT}/22"
PARENT = f"accounts/{ACCOUNT}"
MAPPING = f"{PARENT}/adUnits/22/adUnitMappings/33"
GROUP = f"/v1beta/{PARENT}/mediationGroups/44"
LINE = {"ad_source_id": "55", "cpm_mode": "MANUAL", "cpm_usd": 1.1}
NEW_LINE = {"adSourceId": "55", "cpmMode": "MANUAL", "cpmMicros": "1100000", "state": "ENABLED"}


@pytest.fixture
def writes(admob, monkeypatch):  # noqa: F811
    """AdMob behind a FakeHttp, signed in with write access, on a server that may write."""

    def install(*, signed_in_for_writes: bool = True, **answers: Any) -> Any:
        monkeypatch.setattr(server, "READ_ONLY", False)
        monkeypatch.setattr("play_store_mcp.admob_auth.allows_writes", lambda: signed_in_for_writes)
        return admob(**answers)

    return install


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as client:
        result = await client.call_tool(f"admob_{tool}", arguments)
    data: dict[str, Any] = result.structured_content
    return data


# Tool, arguments, whether it needs a confirmation, and the request it must send.
CASES: list[tuple[str, dict[str, Any], bool, tuple[str, str, Any]]] = [
    (
        "create_app",
        {"platform": "ANDROID", "display_name": "Draft"},
        False,
        (
            "POST",
            f"/v1beta/{PARENT}/apps",
            {"platform": "ANDROID", "manualAppInfo": {"displayName": "Draft"}},
        ),
    ),
    (
        "create_app",
        {
            "platform": "ANDROID",
            "store_id": "com.example.app",
            "android_stores": ["GOOGLE_PLAY_APP_STORE"],
            "account_id": ACCOUNT,
        },
        True,
        (
            "POST",
            f"/v1beta/{PARENT}/apps",
            {
                "platform": "ANDROID",
                "linkedAppInfo": {
                    "appStoreId": "com.example.app",
                    "androidAppStores": ["GOOGLE_PLAY_APP_STORE"],
                },
            },
        ),
    ),
    (
        "create_ad_unit",
        {
            "app_id": APP,
            "display_name": "Coins",
            "ad_format": "REWARDED",
            "ad_types": ["RICH_MEDIA", "VIDEO"],
            "reward_amount": 10,
            "reward_item": "coins",
        },
        False,
        (
            "POST",
            f"/v1beta/{PARENT}/adUnits",
            {
                "appId": APP,
                "displayName": "Coins",
                "adFormat": "REWARDED",
                "adTypes": ["RICH_MEDIA", "VIDEO"],
                "rewardSettings": {"unitAmount": "10", "unitType": "coins"},
            },
        ),
    ),
    (
        "create_ad_unit_mappings",
        {"mappings": [{"ad_unit_id": UNIT, "adapter_id": "66", "configuration": {"unit": "x"}}]},
        False,
        (
            "POST",
            f"/v1beta/{PARENT}/adUnitMappings:batchCreate",
            {
                "requests": [
                    {
                        "parent": f"{PARENT}/adUnits/22",
                        "adUnitMapping": {
                            "adapterId": "66",
                            "adUnitConfigurations": {"unit": "x"},
                        },
                    }
                ]
            },
        ),
    ),
    (
        "create_mediation_group",
        {
            "display_name": "Banners",
            "platform": "IOS",
            "ad_format": "BANNER",
            "ad_unit_ids": [UNIT],
            "lines": [LINE, {"ad_source_id": "56", "cpm_mode": "LIVE"}],
            "targeted_regions": ["VN"],
            "idfa_targeting": "ALL",
            "enabled": False,
        },
        False,
        (
            "POST",
            f"/v1beta/{PARENT}/mediationGroups",
            {
                "displayName": "Banners",
                "state": "DISABLED",
                "targeting": {
                    "platform": "IOS",
                    "format": "BANNER",
                    "adUnitIds": [UNIT],
                    "targetedRegionCodes": ["VN"],
                    "idfaTargeting": "ALL",
                },
                "mediationGroupLines": {
                    "-1": {"id": "-1", **NEW_LINE},
                    "-2": {
                        "id": "-2",
                        "adSourceId": "56",
                        "cpmMode": "LIVE",
                        "state": "ENABLED",
                    },
                },
            },
        ),
    ),
    (
        "update_mediation_group",
        {
            "mediation_group_id": "44",
            "change_lines": {"77": {"cpm_usd": 0.29, "ad_unit_mappings": {UNIT: MAPPING}}},
            "add_lines": [LINE],
            "ad_unit_ids": [UNIT],
        },
        False,
        (
            "PATCH",
            GROUP,
            {
                "mediationGroupLines": {
                    "77": {"id": "77", "cpmMicros": "290000", "adUnitMappings": {UNIT: MAPPING}},
                    "-1": {"id": "-1", **NEW_LINE},
                },
                "targeting": {"adUnitIds": [UNIT]},
            },
        ),
    ),
    (
        "update_mediation_group",
        {"mediation_group_id": "44", "remove_line_ids": ["77"]},
        True,
        ("PATCH", GROUP, {"mediationGroupLines": {"77": {"id": "77", "state": "REMOVED"}}}),
    ),
    (
        "create_mediation_experiment",
        {
            "mediation_group_id": "44",
            "display_name": "Test",
            "treatment_percentage": 20,
            "treatment_lines": [LINE],
        },
        False,
        (
            "POST",
            f"{GROUP}/mediationAbExperiments",
            {
                "displayName": "Test",
                "treatmentTrafficPercentage": "20",
                "treatmentMediationLines": [{"mediationGroupLine": {"id": "-1", **NEW_LINE}}],
            },
        ),
    ),
    (
        "stop_mediation_experiment",
        {"mediation_group_id": "44", "keep": "B"},
        True,
        (
            "POST",
            f"{GROUP}/mediationAbExperiments:stop",
            {"variantChoice": "VARIANT_CHOICE_B"},
        ),
    ),
]


def _answer_key(path: str) -> str:
    return path.rsplit("/", 1)[-1].split(":", maxsplit=1)[0]


def _changes(http: Any) -> list[Any]:
    return [r for r in http.requests if r[0] != "GET"]


def _check_schema(value: Any, schema: dict[str, Any], schemas: dict[str, Any]) -> None:
    """``value`` uses only fields, types and enum values of the discovery document."""
    if "$ref" in schema:
        schema = schemas[schema["$ref"]]
    if schema["type"] == "array":
        assert isinstance(value, list)
        for item in value:
            _check_schema(item, schema["items"], schemas)
    elif schema["type"] == "object":
        assert isinstance(value, dict)
        for name, item in value.items():
            field = schema["properties"][name] if "properties" in schema else None
            assert not (field or {}).get("readOnly"), name
            _check_schema(item, field or schema["additionalProperties"], schemas)
    else:
        assert isinstance(value, str)  # int64 is sent as text
        assert value in schema.get("enum", [value])


@pytest.mark.parametrize(("tool", "arguments", "confirmed", "expected"), CASES)
async def test_each_tool_sends_its_documented_request(writes, tool, arguments, confirmed, expected):
    method, path, body = expected
    http = writes(**{_answer_key(path): {"name": "new‮"}})
    result = await _call(tool, **arguments)
    if confirmed:
        assert result["confirmation_required"] is True
        assert result["preview"]["request"]["body"] == body
        assert _changes(http) == []
        token = result["confirm_token"]
        result = await _call(tool, **arguments, confirm_token=token)
        again = await _call(tool, **arguments, confirm_token=token)
        assert "not valid" in again["error"]
    assert result == {"success": True, "result": {"name": "new"}}
    [(sent_method, sent_path, _query, sent_body)] = _changes(http)
    assert (sent_method, sent_path, sent_body) == (method, path, body)


def test_all_bodies_match_the_discovery_document():
    document = _discovery("v1beta")
    bodies = {
        "create_app": "App",
        "create_ad_unit": "AdUnit",
        "create_ad_unit_mappings": "BatchCreateAdUnitMappingsRequest",
        "create_mediation_group": "MediationGroup",
        "update_mediation_group": "MediationGroup",
        "create_mediation_experiment": "MediationAbExperiment",
        "stop_mediation_experiment": "StopMediationAbExperimentRequest",
    }
    assert {case[0] for case in CASES} == set(bodies)
    for tool, _, _, (_, _, body) in CASES:
        _check_schema(body, {"$ref": bodies[tool]}, document["schemas"])
    stores = document["schemas"]["AppLinkedAppInfo"]["properties"]["androidAppStores"]["items"]
    assert list(get_args(admob_writes.AndroidStore)) == stores["enum"][1:]


async def test_the_update_mask_names_only_what_changes(writes):
    http = writes(**{"44": {}})
    await _call(
        "update_mediation_group",
        mediation_group_id="44",
        change_lines={
            "77": {"cpm_mode": "MANUAL", "cpm_usd": 2, "ad_unit_mappings": {UNIT: MAPPING}},
            "78": {"state": "DISABLED", "display_name": "Off"},
        },
        add_lines=[LINE],
        ad_unit_ids=[UNIT],
    )
    [(_, _, query, _)] = _changes(http)
    mask = query["updateMask"][0].split(",")
    assert mask == [
        'mediation_group_lines["77"].cpm_mode',
        'mediation_group_lines["77"].cpm_micros',
        f'mediation_group_lines["77"].ad_unit_mappings["{UNIT}"]',
        'mediation_group_lines["78"].display_name',
        'mediation_group_lines["78"].state',
        'mediation_group_lines["-1"]',
        "targeting.ad_unit_ids",
    ]
    groups = _discovery("v1beta")["resources"]["accounts"]["resources"]["mediationGroups"]
    documented = groups["methods"]["patch"]["parameters"]["updateMask"]["description"]
    for path in mask:
        field = path.rsplit("]", 1)[-1] or "mediation_group_lines["
        assert field in documented


GROUP_ARGUMENTS = {
    "display_name": "G",
    "platform": "ANDROID",
    "ad_format": "BANNER",
    "ad_unit_ids": [UNIT],
    "lines": [LINE],
}
EXPERIMENT = {"mediation_group_id": "44", "display_name": "E", "treatment_percentage": 50}


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("create_app", {"platform": "ANDROID"}, "store_id for a published app"),
        ("create_app", {"platform": "ANDROID", "display_name": " "}, "1 to 80"),
        ("create_app", {"platform": "IOS", "store_id": "com.example.app"}, "must look like 1234"),
        ("create_app", {"platform": "ANDROID", "store_id": "123"}, "must look like com."),
        (
            "create_app",
            {"platform": "IOS", "store_id": "1", "android_stores": ["VIVO_APP_STORE"]},
            "only for an ANDROID app",
        ),
        (
            "create_ad_unit",
            {"app_id": UNIT, "display_name": "U", "ad_format": "BANNER"},
            "app_id must look like",
        ),
        (
            "create_ad_unit",
            {"app_id": APP, "display_name": "U" * 81, "ad_format": "BANNER"},
            "1 to 80",
        ),
        (
            "create_ad_unit",
            {"app_id": APP, "display_name": "U", "ad_format": "REWARDED", "reward_amount": 1},
            "belong together",
        ),
        (
            "create_ad_unit",
            {
                "app_id": APP,
                "display_name": "U",
                "ad_format": "BANNER",
                "reward_amount": 1,
                "reward_item": "x",
            },
            "Only a REWARDED",
        ),
        (
            "create_ad_unit",
            {
                "app_id": APP,
                "display_name": "U",
                "ad_format": "REWARDED",
                "reward_amount": 0,
                "reward_item": "x",
            },
            "at least 1",
        ),
        ("create_ad_unit_mappings", {"mappings": []}, "1 to 100"),
        (
            "create_ad_unit_mappings",
            {
                "mappings": [
                    {"ad_unit_id": unit, "adapter_id": "1", "configuration": {}}
                    for unit in (UNIT, "ca-app-pub-9/1")
                ]
            },
            "another AdMob account",
        ),
        (
            "create_ad_unit_mappings",
            {"mappings": [{"ad_unit_id": UNIT, "adapter_id": "x", "configuration": {}}]},
            "adapter_id must be a number",
        ),
        ("create_mediation_group", GROUP_ARGUMENTS | {"lines": []}, "at least one line"),
        ("create_mediation_group", GROUP_ARGUMENTS | {"ad_unit_ids": []}, "at least one ad unit"),
        (
            "create_mediation_group",
            GROUP_ARGUMENTS | {"ad_unit_ids": [UNIT, UNIT]},
            "each once",
        ),
        (
            "create_mediation_group",
            GROUP_ARGUMENTS | {"targeted_regions": ["US"], "excluded_regions": ["VN"]},
            "not both",
        ),
        ("create_mediation_group", GROUP_ARGUMENTS | {"targeted_regions": ["usa"]}, "like US"),
        ("create_mediation_group", GROUP_ARGUMENTS | {"idfa_targeting": "ALL"}, "only for IOS"),
        (
            "create_mediation_group",
            GROUP_ARGUMENTS | {"lines": [{"ad_source_id": "5", "cpm_mode": "MANUAL"}]},
            "needs cpm_usd",
        ),
        (
            "create_mediation_group",
            GROUP_ARGUMENTS | {"lines": [LINE | {"cpm_mode": "LIVE"}]},
            "ignores cpm_usd",
        ),
        (
            "create_mediation_group",
            GROUP_ARGUMENTS | {"lines": [LINE | {"ad_unit_mappings": {UNIT: "33"}}]},
            "needs the `name`",
        ),
        ("update_mediation_group", {"mediation_group_id": "44"}, "nothing to change"),
        ("update_mediation_group", {"mediation_group_id": "4/x"}, "must be a number"),
        (
            "update_mediation_group",
            {"mediation_group_id": "44", "change_lines": {"77": {}}},
            "no change for line 77",
        ),
        (
            "update_mediation_group",
            {"mediation_group_id": "44", "change_lines": {'7"]': {"state": "ENABLED"}}},
            "must be a number",
        ),
        (
            "update_mediation_group",
            {
                "mediation_group_id": "44",
                "change_lines": {"77": {"state": "ENABLED"}},
                "remove_line_ids": ["77"],
            },
            "named twice",
        ),
        ("create_mediation_experiment", EXPERIMENT | {"treatment_lines": []}, "at least one"),
        (
            "create_mediation_experiment",
            EXPERIMENT | {"treatment_percentage": 100, "treatment_lines": [LINE]},
            "between 1 and 99",
        ),
    ],
)
async def test_bad_input_changes_nothing(writes, tool, arguments, message):
    http = writes()
    result = await _call(tool, **arguments)
    assert message in result["error"]
    assert "confirm_token" not in result
    assert _changes(http) == []


@pytest.mark.parametrize(
    "line",
    [
        LINE | {"cpm_usd": 0.001},
        LINE | {"state": "REMOVED"},  # only through remove_line_ids, which asks first
        LINE | {"cpmMicros": "1"},
    ],
)
async def test_a_line_with_unknown_values_is_refused(writes, line):
    http = writes()
    with pytest.raises(ToolError):
        await _call("create_mediation_group", **GROUP_ARGUMENTS | {"lines": [line]})
    assert http.requests == []


# --- access --------------------------------------------------------------------------------


@pytest.mark.parametrize("confirmed", [False, True])
async def test_a_reading_sign_in_cannot_write(writes, confirmed):
    http = writes(signed_in_for_writes=False)
    app = {"store_id": "com.example.app"} if confirmed else {"display_name": "App"}
    result = await _call("create_app", platform="ANDROID", **app)
    assert "admob-login CLIENT_FILE --allow-writes" in result["error"]
    assert http.requests == []


async def test_another_tenant_cannot_change_the_operator_s_account(writes, monkeypatch):
    http = writes()
    tenant = json.dumps({"type": "service_account"})
    monkeypatch.setattr(server, "get_http_headers", lambda: {"x-google-credentials": tenant})
    result = await _call("create_app", platform="ANDROID", display_name="App")
    assert "not available" in result["error"]
    assert http.requests == []


async def test_a_refusal_explains_the_limited_access(writes):
    error = {"error": {"code": 403, "message": "The caller does not have permission"}}
    http = writes(adUnits=(403, error))
    result = await _call("create_ad_unit", app_id=APP, display_name="U", ad_format="BANNER")
    assert "HTTP 403: The caller does not have permission" in result["error"]
    assert "account manager" in result["error"]
    assert "may have been applied" not in result["error"]
    assert len(http.requests) == 1


@pytest.mark.parametrize(
    "answer",
    [
        (500, {"error": {"code": 500, "message": "Internal"}}),
        (503, {"error": {"code": 503, "message": "Unavailable"}}),
        (200, b"<html>proxy</html>"),
        (200, b"caf\xe9"),
        TimeoutError("timed out"),
        ConnectionResetError("reset"),
    ],
)
async def test_an_unclear_outcome_is_not_repeated_and_says_so(writes, answer):
    http = writes(adUnits=answer)
    result = await _call("create_ad_unit", app_id=APP, display_name="U", ad_format="BANNER")
    assert "may have been applied" in result["error"]
    assert len(http.requests) == 1


async def test_a_request_that_was_never_sent_is_a_plain_failure(writes):
    writes(adUnits=ConnectionRefusedError("refused"))
    result = await _call("create_ad_unit", app_id=APP, display_name="U", ad_format="BANNER")
    assert "Failed to create the ad unit" in result["error"]
    assert "may have been applied" not in result["error"]


def test_the_transport_does_not_repeat_writes(monkeypatch):
    """httplib2 alone sends a request again when the connection closes unanswered."""
    transports = []
    monkeypatch.setattr("play_store_mcp.admob_auth.load_credentials", lambda: None)
    monkeypatch.setattr(
        "play_store_mcp.admob_client.build", lambda *_a, http, **_k: transports.append(http)
    )
    admob_client.AdmobClient()._service("v1beta")
    assert type(transports[0].http).__name__ == "_Http"


# --- sign-in ---------------------------------------------------------------------------------


def _store(**extra: Any) -> None:
    path = admob_auth.token_path()
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(TOKEN | extra))


@pytest.mark.parametrize("scopes", [None, "x", [], list(admob_auth.ADMOB_SCOPES)])
def test_a_sign_in_without_the_write_scope_only_reads(scopes):
    _store(**({} if scopes is None else {"scopes": scopes}))
    assert admob_auth.allows_writes() is False
    assert admob_auth.load_credentials().scopes == admob_auth.ADMOB_SCOPES


def test_write_access_is_asked_for_only_on_request(google, client_file, capsys):  # noqa: F811
    scopes = [*admob_auth.ADMOB_SCOPES, admob_auth.ADMOB_WRITE_SCOPE]
    google.token[1]["scope"] = " ".join(scopes)
    assert _login(client_file, "--allow-writes") == 0
    assert google.asked["scope"] == [" ".join(scopes)]
    assert "read and write access" in capsys.readouterr().out
    assert admob_auth.allows_writes() is True
    assert admob_auth.load_credentials().scopes == scopes

    google.token[1]["scope"] = admob_auth.ADMOB_SCOPES[0]
    assert _login(client_file) == 0
    assert google.asked["scope"] == admob_auth.ADMOB_SCOPES
    assert admob_auth.allows_writes() is False


@pytest.mark.usefixtures("google")
def test_unticking_write_access_stores_nothing(client_file, capsys):  # noqa: F811
    """Google lets the user refuse single scopes."""
    assert _login(client_file, "--allow-writes") == 1
    assert "failed: Warning" in capsys.readouterr().err
    assert not admob_auth.token_path().exists()
