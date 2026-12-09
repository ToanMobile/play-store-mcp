"""Plan transitions and offer targeting of a subscription purchase (subscriptionsv2).

The bundled discovery document lacks these four methods, so the client builds the
requests itself. These tests check what goes over the wire against Google's live
document (revision 20261208), copied below.
"""

from __future__ import annotations

import json
from importlib import resources
from typing import Any

import pytest
from fastmcp import Client

from play_store_mcp import client as client_module
from play_store_mcp import server
from tests.fake_transport import RecordingHttp, publisher

PKG = "com.example.app"
TOKEN = "abc.DEF-ghi_jkl/+="
ROOT = f"/androidpublisher/v3/applications/{PKG}/purchases/subscriptionsv2/tokens/"
ESCAPED = "abc.DEF-ghi_jkl%2F%2B%3D"

# Request fields of each method in Google's live discovery document, revision 20261208.
LIVE_REQUEST_FIELDS = {
    "schedulePlanTransition": {
        "productId",
        "earliestTransitionEffectiveTime",
        "tentativeTransition",
        "definiteTransition",
        "etag",
    },
    "cancelPlanTransition": {"productId", "etag"},
    "activateOfferTargeting": {"offerId"},
    "deactivateOfferTargeting": {"offerId"},
}

PURCHASE = {
    "subscriptionState": "SUBSCRIPTION_STATE_ACTIVE",
    "etag": "purchase-etag-1",
    "lineItems": [
        {
            "productId": "premium",
            "expiryTime": "2027-01-01T00:00:00Z",
            "latestSuccessfulOrderId": "GPA.1",
            "autoRenewingPlan": {"autoRenewEnabled": True},
        }
    ],
}
DETAILS = {"planTransitionDetails": {"productId": "premium", "basePlanId": "yearly"}}


def _client(http: RecordingHttp) -> client_module.PlayStoreClient:
    client = client_module.PlayStoreClient(credentials_json={"type": "service_account"})
    client._service = publisher(http)
    return client


@pytest.fixture
def play(monkeypatch):
    def install(*script: Any) -> RecordingHttp:
        http = RecordingHttp(*script)
        client = _client(http)
        monkeypatch.setattr(server, "READ_ONLY", False)
        monkeypatch.setattr(server, "get_client_from_context", lambda: client)
        return http

    return install


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as mcp_client:
        result = await mcp_client.call_tool(
            tool, {"package_name": PKG, "purchase_token": TOKEN, **arguments}
        )
    data: dict[str, Any] = result.structured_content
    return data


def _verb(http: RecordingHttp, index: int = -1) -> str:
    path = http.path(index)
    assert path.startswith(ROOT + ESCAPED + ":"), path
    return path.rsplit(":", 1)[1]


def test_bundled_document_still_lacks_the_methods():
    """When this fails, the library knows the methods: use them instead of hand-built requests."""
    document = json.loads(
        resources.files("googleapiclient")
        .joinpath("discovery_cache", "documents", "androidpublisher.v3.json")
        .read_text(encoding="utf-8")
    )
    methods = document["resources"]["purchases"]["resources"]["subscriptionsv2"]["methods"]
    assert not {m.lower() for m in LIVE_REQUEST_FIELDS} & set(methods)


async def test_tentative_transition_is_sent_without_confirmation(play):
    http = play((200, DETAILS))
    result = await _call(
        "schedule_subscription_plan_transition",
        product_id="premium",
        earliest_transition_time="2027-01-31T07:00:00+07:00",
        etag="e1",
    )
    assert result["success"] is True
    assert result["details"] == DETAILS
    assert http.methods == ["POST"]
    assert _verb(http) == "schedulePlanTransition"
    assert http.bodies[0] == {
        "productId": "premium",
        "earliestTransitionEffectiveTime": "2027-01-31T00:00:00Z",
        "tentativeTransition": {},
        "etag": "e1",
    }
    assert set(http.bodies[0]) <= LIVE_REQUEST_FIELDS["schedulePlanTransition"]


async def test_definite_transition_needs_a_confirmation(play):
    http = play((200, PURCHASE), (200, PURCHASE), (200, DETAILS))
    arguments = {
        "product_id": "premium",
        "earliest_transition_time": "2027-01-31T00:00:00Z",
        "mode": "definite",
    }
    first = await _call("schedule_subscription_plan_transition", **arguments)
    assert first["confirmation_required"] is True
    assert first["preview"]["current_items"][0]["productId"] == "premium"
    assert http.methods == ["GET"]

    second = await _call(
        "schedule_subscription_plan_transition", **arguments, confirm_token=first["confirm_token"]
    )
    assert second["success"] is True
    assert http.methods == ["GET", "GET", "POST"]
    assert http.bodies[-1]["definiteTransition"] == {}
    assert "tentativeTransition" not in http.bodies[-1]


async def test_definite_confirmation_is_refused_after_the_purchase_changed(play):
    changed = {**PURCHASE, "etag": "purchase-etag-2"}
    http = play((200, PURCHASE), (200, changed))
    arguments = {
        "product_id": "premium",
        "earliest_transition_time": "2027-01-31T00:00:00Z",
        "mode": "definite",
    }
    token = (await _call("schedule_subscription_plan_transition", **arguments))["confirm_token"]
    result = await _call("schedule_subscription_plan_transition", **arguments, confirm_token=token)
    assert "not valid" in result["error"]
    assert "POST" not in http.methods


async def test_definite_transition_of_another_product_is_refused(play):
    http = play((200, PURCHASE))
    result = await _call(
        "schedule_subscription_plan_transition",
        product_id="gold",
        earliest_transition_time="2027-01-31T00:00:00Z",
        mode="definite",
    )
    assert "has no item 'gold'" in result["error"]
    assert "POST" not in http.methods


@pytest.mark.parametrize("when", ["2027-01-31", "2027-01-31T00:00:00", "soon"])
async def test_a_time_without_zone_is_refused_before_any_request(play, when):
    http = play((200, DETAILS))
    result = await _call(
        "schedule_subscription_plan_transition", product_id="premium", earliest_transition_time=when
    )
    assert "time with its zone" in result["error"]
    assert http.requests == []


async def test_cancel_plan_transition(play):
    http = play((200, {}))
    result = await _call("cancel_subscription_plan_transition", product_id="premium")
    assert result["success"] is True
    assert _verb(http) == "cancelPlanTransition"
    assert http.bodies[0] == {"productId": "premium"}
    assert set(http.bodies[0]) <= LIVE_REQUEST_FIELDS["cancelPlanTransition"]


@pytest.mark.parametrize(
    ("tool", "verb"),
    [
        ("activate_subscription_offer_targeting", "activateOfferTargeting"),
        ("deactivate_subscription_offer_targeting", "deactivateOfferTargeting"),
    ],
)
async def test_offer_targeting(play, tool, verb):
    http = play((200, {}))
    result = await _call(tool, offer_id="winback-50")
    assert result["success"] is True
    assert _verb(http) == verb
    assert http.bodies[0] == {"offerId": "winback-50"}
    assert set(http.bodies[0]) <= LIVE_REQUEST_FIELDS[verb]


@pytest.mark.parametrize(
    "failure",
    [(500, {"error": {"code": 500, "message": "boom"}}), ConnectionResetError("gone")],
)
def test_a_write_without_a_clear_answer_is_sent_once_and_says_so(failure):
    http = RecordingHttp(failure)
    result = _client(http).set_subscription_offer_targeting(PKG, TOKEN, "o", active=True)
    assert result.success is False
    assert "may have been applied" in result.message
    assert len(http.requests) == 1


def test_a_refusal_is_reported_with_googles_reason():
    http = RecordingHttp((400, {"error": {"code": 400, "message": "No transition target"}}))
    result = _client(http).cancel_subscription_plan_transition(PKG, TOKEN, "premium")
    assert result.success is False
    assert "No transition target" in result.message
    assert "may have been applied" not in result.message
    assert len(http.requests) == 1


def test_an_invalid_package_is_refused_before_any_request():
    http = RecordingHttp((200, {}))
    result = _client(http).cancel_subscription_plan_transition("not a package", TOKEN, "p")
    assert result.success is False
    assert http.requests == []
