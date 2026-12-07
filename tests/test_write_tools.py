"""Read-only default, the wave 6 write tools and their two-step confirmation."""

from __future__ import annotations

import importlib
import json
import os
import socket
import subprocess
import sys
import threading
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock
from urllib.parse import unquote, urlsplit

import httplib2
import pytest
from fastmcp import Client

import play_store_mcp.client as client_module
from play_store_mcp import server
from tests.fake_transport import publisher

if TYPE_CHECKING:
    from collections.abc import Iterator

PKG = "com.example.app"
ROOT = f"/androidpublisher/v3/applications/{PKG}"
EDIT = f"{ROOT}/edits/e1"
LISTINGS = [
    {"language": "en-US", "title": "App", "shortDescription": "S", "fullDescription": "Full"},
    {"language": "vi", "title": "Ứng dụng", "shortDescription": "N", "fullDescription": "Dài"},
]


class Api:
    """Answers by method and path; unknown requests fail the test."""

    def __init__(self) -> None:
        self.answers: dict[tuple[str, str], Any] = {
            ("POST", f"{ROOT}/edits"): {"id": "e1"},
            ("POST", f"{EDIT}:commit"): {"id": "e1"},
            ("DELETE", EDIT): {},
            ("GET", f"{EDIT}/listings"): {"listings": LISTINGS},
        }
        self.sent: list[tuple[str, str, Any]] = []

    def request(self, uri: str, method: str = "GET", body: Any = None, **_: Any) -> Any:
        path = unquote(urlsplit(uri).path)
        self.sent.append((method, path, json.loads(body) if body else None))
        answer = self.answers[method, path]
        if isinstance(answer, Exception):
            raise answer
        status, payload = answer if isinstance(answer, tuple) else (200, answer)
        return httplib2.Response({"status": status}), json.dumps(payload).encode()

    def close(self) -> None:
        pass

    def count(self, method: str, path: str) -> int:
        return sum((m, p) == (method, path) for m, p, _ in self.sent)

    def body(self, method: str, path: str) -> Any:
        [body] = [b for m, p, b in self.sent if (m, p) == (method, path)]
        return body

    @property
    def commits(self) -> int:
        return self.count("POST", f"{EDIT}:commit")


def _error(status: int) -> tuple[int, dict[str, Any]]:
    return status, {"error": {"code": status, "message": f"refused {status}"}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> Api:
    fake = Api()
    client = client_module.PlayStoreClient(credentials_json={"type": "service_account"})
    client._service = publisher(fake)
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server, "get_client_from_context", lambda: client)
    return fake


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, {"package_name": PKG, **arguments})
    data: dict[str, Any] = result.structured_content
    return data


# --- AC-1: read-only by default ----------------------------------------------


@pytest.mark.parametrize(
    ("read_only", "allow", "flags", "expected"),
    [
        (None, None, [], True),
        (None, "1", [], False),
        (None, " Yes ", [], False),
        (None, "0", [], True),
        (None, "maybe", [], True),
        (None, None, ["--allow-writes"], False),
        ("0", None, [], True),
        ("0", "1", [], False),
        ("", "1", [], False),
        ("1", "1", [], True),
        ("1", None, ["--allow-writes"], True),
        ("enabled", "1", ["--allow-writes"], True),
        (None, "1", ["--read-only"], True),
        (None, None, ["--read-only", "--allow-writes"], True),
    ],
)
def test_writes_need_permission_and_read_only_wins(
    monkeypatch: pytest.MonkeyPatch,
    read_only: str | None,
    allow: str | None,
    flags: list[str],
    expected: bool,
) -> None:
    for name, value in (
        ("PLAY_STORE_MCP_READ_ONLY", read_only),
        ("PLAY_STORE_MCP_ALLOW_WRITES", allow),
    ):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "READ_ONLY", not expected)
    monkeypatch.setattr(server.mcp, "run", MagicMock())
    server.main(flags)
    assert server.READ_ONLY is expected


@pytest.mark.parametrize(
    ("allow", "read_only", "expected"),
    [(None, None, "True"), ("1", None, "False"), ("1", "1", "True"), ("1", "enabled", "True")],
)
def test_default_holds_without_main(
    allow: str | None, read_only: str | None, expected: str
) -> None:
    settings = {"PLAY_STORE_MCP_ALLOW_WRITES": allow, "PLAY_STORE_MCP_READ_ONLY": read_only}
    env = {key: value for key, value in os.environ.items() if key not in settings}
    env |= {key: value for key, value in settings.items() if value}
    code = "from play_store_mcp import server; print(server.READ_ONLY)"
    done = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=True
    )
    assert done.stdout.strip().splitlines()[-1] == expected


async def test_refusal_says_how_to_enable_writes(api: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server, "READ_ONLY", True)
    result = await _call("create_track", track="qa-team")
    assert "PLAY_STORE_MCP_ALLOW_WRITES" in result["error"]
    assert "read-only mode" in result["error"]
    assert api.sent == []


# --- AC-2: what each tool sends ----------------------------------------------


async def test_update_app_details_sends_given_fields_only(api: Api) -> None:
    api.answers["PATCH", f"{EDIT}/details"] = {"contactEmail": "a@example.com"}
    result = await _call("update_app_details", contact_email="a@example.com", contact_phone="")
    assert api.body("PATCH", f"{EDIT}/details") == {
        "contactEmail": "a@example.com",
        "contactPhone": "",
    }
    assert result["success"] is True
    assert api.commits == 1


@pytest.mark.parametrize(
    ("track", "form_factor"),
    [("qa-team", "DEFAULT"), ("wear:team", "WEAR"), ("automotive:team", "AUTOMOTIVE")],
)
async def test_create_track(api: Api, track: str, form_factor: str) -> None:
    api.answers["POST", f"{EDIT}/tracks"] = {"track": track}
    result = await _call("create_track", track=track, form_factor=form_factor.lower())
    assert api.body("POST", f"{EDIT}/tracks") == {
        "track": track,
        "type": "CLOSED_TESTING",
        "formFactor": form_factor,
    }
    assert result["track"] == track
    assert api.commits == 1


async def test_release_notes_keep_everything_else(api: Api) -> None:
    old = {"status": "completed", "versionCodes": ["9"], "name": "old"}
    new = {
        "status": "inProgress",
        "userFraction": 0.1,
        "versionCodes": ["10", "11"],
        "inAppUpdatePriority": 3,
        "releaseNotes": [{"language": "en-US", "text": "a"}, {"language": "vi", "text": "b"}],
    }
    api.answers["GET", f"{EDIT}/tracks/production"] = {
        "track": "production",
        "releases": [new, old],
    }
    api.answers["PUT", f"{EDIT}/tracks/production"] = {}
    result = await _call(
        "update_release_notes",
        track="production",
        version_code=11,
        release_notes={"vi": "mới", "de-DE": "neu"},
    )
    notes = [
        {"language": "en-US", "text": "a"},
        {"language": "vi", "text": "mới"},
        {"language": "de-DE", "text": "neu"},
    ]
    sent = api.body("PUT", f"{EDIT}/tracks/production")
    assert sent["releases"] == [{**new, "releaseNotes": notes}, old]
    assert result["release_notes"] == {n["language"]: n["text"] for n in notes}
    assert api.commits == 1


async def test_release_notes_of_an_unknown_version_change_nothing(api: Api) -> None:
    api.answers["GET", f"{EDIT}/tracks/beta"] = {"track": "beta"}
    result = await _call(
        "update_release_notes", track="beta", version_code=5, release_notes={"vi": "x"}
    )
    assert "5" in result["error"]
    assert api.commits == 0
    assert api.count("DELETE", EDIT) == 1


async def test_version_in_two_releases_is_ambiguous(api: Api) -> None:
    releases = [
        {"status": "inProgress", "versionCodes": ["10", "20"]},
        {"status": "completed", "versionCodes": ["10", "19"]},
    ]
    api.answers["GET", f"{EDIT}/tracks/beta"] = {"track": "beta", "releases": releases}
    result = await _call(
        "update_release_notes", track="beta", version_code=10, release_notes={"vi": "x"}
    )
    assert "more than one release" in result["error"]
    assert api.commits == 0
    assert api.count("DELETE", EDIT) == 1


async def test_expansion_file_reference(api: Api) -> None:
    path = f"{EDIT}/apks/12/expansionFiles/patch"
    api.answers["PUT", path] = {"referencesVersion": 10}
    result = await _call(
        "set_expansion_file_reference",
        version_code=12,
        references_version=10,
        expansion_file_type="patch",
    )
    assert api.body("PUT", path) == {"referencesVersion": 10}
    assert result["success"] is True
    assert api.commits == 1


async def test_externally_hosted_apk(api: Api) -> None:
    path = f"{EDIT}/apks/externallyHosted"
    apk = {"versionCode": 3, "externallyHostedUrl": "https://example.com/a.apk"}
    api.answers["POST", path] = {"externallyHostedApk": apk}
    result = await _call("add_externally_hosted_apk", apk=apk)
    assert api.body("POST", path) == {"externallyHostedApk": {**apk, "packageName": PKG}}
    assert result["success"] is True
    assert api.commits == 1


async def test_batch_update_in_app_products(api: Api) -> None:
    path = f"{ROOT}/inappproducts:batchUpdate"
    products = [{"sku": "a", "status": "active"}, {"sku": "b", "purchaseType": "managedUser"}]
    api.answers["POST", path] = {"inappproducts": products}
    result = await _call("batch_update_in_app_products", products=products, allow_missing=True)
    assert api.body("POST", path) == {
        "requests": [
            {
                "packageName": PKG,
                "sku": product["sku"],
                "inappproduct": {**product, "packageName": PKG},
                "allowMissing": True,
                "autoConvertMissingPrices": False,
            }
            for product in products
        ]
    }
    assert result["skus"] == ["a", "b"]


async def test_acknowledge_subscription_purchase(api: Api) -> None:
    path = f"{ROOT}/purchases/subscriptions/pro/tokens/tok-secret:acknowledge"
    api.answers["POST", path] = {}
    result = await _call(
        "acknowledge_subscription_purchase", subscription_id="pro", purchase_token="tok-secret"
    )
    assert api.count("POST", path) == 1
    assert result["success"] is True
    assert "tok-secret" not in json.dumps(result)


# --- AC-3: two-step confirmation ---------------------------------------------

REFUND = {
    "order_id": "GPA.1",
    "pending_refund_token": "pending-secret",
    "refund_preference": "DECLINE",
    "sample_content_provided": True,
    "consumption_percentage": 45.2,
}
REFUND_PATH = f"{ROOT}/orders/GPA.1:reviewrefund"
DELETE_ONE = f"{EDIT}/listings/vi"
DELETE_ALL = f"{EDIT}/listings"
DANGEROUS = [
    ("delete_listing", {"language": "vi"}, ("DELETE", DELETE_ONE)),
    ("delete_all_listings", {}, ("DELETE", DELETE_ALL)),
    ("review_refund", REFUND, ("POST", REFUND_PATH)),
]


@pytest.fixture
def dangerous(api: Api, monkeypatch: pytest.MonkeyPatch) -> Api:
    confirmation = importlib.import_module("play_store_mcp.confirmation")
    monkeypatch.setattr(server, "_confirmations", confirmation.Confirmations())
    api.answers["DELETE", DELETE_ONE] = {}
    api.answers["DELETE", DELETE_ALL] = {}
    api.answers["POST", REFUND_PATH] = {}
    api.answers["GET", f"{ROOT}/orders/GPA.1"] = {
        "orderId": "GPA.1",
        "state": "PROCESSED",
        "purchaseToken": "purchase-secret",
    }
    return api


@pytest.mark.parametrize(("tool", "arguments", "write"), DANGEROUS)
async def test_first_call_only_previews(
    dangerous: Api, tool: str, arguments: dict[str, Any], write: tuple[str, str]
) -> None:
    first = await _call(tool, **arguments)
    assert first["confirmation_required"] is True
    assert first["confirm_token"]
    assert first["preview"]
    assert "secret" not in json.dumps(first)
    assert dangerous.count(*write) == dangerous.commits == 0

    second = await _call(tool, **arguments, confirm_token=first["confirm_token"])
    assert second["success"] is True
    assert dangerous.count(*write) == 1

    again = await _call(tool, **arguments, confirm_token=first["confirm_token"])
    assert "confirm_token" in again["error"]
    assert dangerous.count(*write) == 1


@pytest.mark.parametrize(("tool", "arguments", "write"), DANGEROUS)
@pytest.mark.parametrize("token", ["", "x", "é", "9999999999.abc.def", "1.2"])
async def test_made_up_token_is_refused(
    dangerous: Api, tool: str, arguments: dict[str, Any], write: tuple[str, str], token: str
) -> None:
    assert "confirm_token" in (await _call(tool, **arguments, confirm_token=token))["error"]
    assert dangerous.count(*write) == dangerous.commits == 0


async def test_token_is_bound_to_tool_and_arguments(dangerous: Api) -> None:
    token = (await _call("delete_listing", language="vi"))["confirm_token"]
    assert "error" in await _call("delete_all_listings", confirm_token=token)
    assert "error" in await _call("delete_listing", language="en-US", confirm_token=token)
    token = (await _call("review_refund", **REFUND))["confirm_token"]
    changed = {**REFUND, "refund_preference": "APPROVE"}
    assert "error" in await _call("review_refund", **changed, confirm_token=token)
    assert dangerous.commits == dangerous.count("POST", REFUND_PATH) == 0


@pytest.mark.parametrize(
    ("tool", "arguments"), [("delete_listing", {"language": "vi"}), ("delete_all_listings", {})]
)
async def test_changed_listing_needs_a_new_confirmation(
    dangerous: Api, tool: str, arguments: dict[str, Any]
) -> None:
    token = (await _call(tool, **arguments))["confirm_token"]
    changed = [LISTINGS[0], {**LISTINGS[1], "title": "Khác"}]
    dangerous.answers["GET", f"{EDIT}/listings"] = {"listings": changed}
    assert "error" in await _call(tool, **arguments, confirm_token=token)
    assert dangerous.commits == 0


@pytest.mark.parametrize(
    ("tool", "arguments"), [("delete_listing", {"language": "vi"}), ("delete_all_listings", {})]
)
async def test_listing_changed_after_the_token_check_is_not_deleted(
    dangerous: Api, monkeypatch: pytest.MonkeyPatch, tool: str, arguments: dict[str, Any]
) -> None:
    token = (await _call(tool, **arguments))["confirm_token"]
    redeem = server._confirmations.redeem

    def change_then_redeem(*args: Any) -> bool:
        changed = [LISTINGS[0], {**LISTINGS[1], "title": "Khác"}]
        accepted: bool = redeem(*args)
        dangerous.answers["GET", f"{EDIT}/listings"] = {"listings": changed}
        return accepted

    monkeypatch.setattr(server._confirmations, "redeem", change_then_redeem)
    result = await _call(tool, **arguments, confirm_token=token)
    assert "changed" in result["error"]
    assert dangerous.count("DELETE", DELETE_ONE) == dangerous.count("DELETE", DELETE_ALL) == 0
    assert dangerous.commits == 0


async def test_token_expires(dangerous: Api, monkeypatch: pytest.MonkeyPatch) -> None:
    confirmation = importlib.import_module("play_store_mcp.confirmation")
    now = confirmation._now()
    monkeypatch.setattr(confirmation, "_now", lambda: now)
    token = (await _call("delete_listing", language="vi"))["confirm_token"]
    monkeypatch.setattr(confirmation, "_now", lambda: now + 601)
    assert "error" in await _call("delete_listing", language="vi", confirm_token=token)
    assert dangerous.commits == 0


async def test_delete_previews_show_what_is_lost(dangerous: Api) -> None:
    one = (await _call("delete_listing", language="vi"))["preview"]
    assert one["listing"]["full_description"] == "Dài"
    everything = (await _call("delete_all_listings"))["preview"]
    assert everything["languages"] == {"en-US": "App", "vi": "Ứng dụng"}
    assert "fr-FR" in (await _call("delete_listing", language="fr-FR"))["error"]
    assert dangerous.commits == 0


async def test_review_refund_body(dangerous: Api) -> None:
    preview = await _call("review_refund", **REFUND)
    assert preview["preview"]["order"]["order_id"] == "GPA.1"
    await _call("review_refund", **REFUND, confirm_token=preview["confirm_token"])
    assert dangerous.body("POST", REFUND_PATH) == {
        "pendingRefundToken": "pending-secret",
        "refundPreference": "DECLINE",
        "sampleContentProvided": True,
        "consumptionPercentageMilliunits": 45200,
    }


# --- AC-4, AC-7: failures -----------------------------------------------------

EDIT_WRITES = [
    ("update_app_details", {"contact_email": "a@example.com"}, ("PATCH", f"{EDIT}/details")),
    ("create_track", {"track": "qa-team"}, ("POST", f"{EDIT}/tracks")),
    (
        "set_expansion_file_reference",
        {"version_code": 12, "references_version": 10},
        ("PUT", f"{EDIT}/apks/12/expansionFiles/main"),
    ),
    (
        "add_externally_hosted_apk",
        {"apk": {"versionCode": 1, "externallyHostedUrl": "https://example.com/a"}},
        ("POST", f"{EDIT}/apks/externallyHosted"),
    ),
]


@pytest.mark.parametrize(("tool", "arguments", "write"), EDIT_WRITES)
@pytest.mark.parametrize("failure", [_error(403), TimeoutError("timed out")])
async def test_failed_change_discards_the_edit(
    api: Api, tool: str, arguments: dict[str, Any], write: tuple[str, str], failure: Any
) -> None:
    api.answers[write] = failure
    result = await _call(tool, **arguments)
    assert set(result) == {"error"}
    assert "may have been applied" not in result["error"]
    assert api.commits == 0
    assert api.count("DELETE", EDIT) == 1


@pytest.mark.parametrize(("tool", "arguments", "write"), EDIT_WRITES)
@pytest.mark.parametrize("failure", [_error(503), TimeoutError("t"), ConnectionResetError("r")])
async def test_commit_without_an_answer_is_reported_as_unknown(
    api: Api, tool: str, arguments: dict[str, Any], write: tuple[str, str], failure: Any
) -> None:
    api.answers[write] = {}
    api.answers["POST", f"{EDIT}:commit"] = failure
    assert "may have been applied" in (await _call(tool, **arguments))["error"]
    assert api.commits == 1


@pytest.mark.parametrize("failure", [_error(503), TimeoutError("t"), ConnectionResetError("r")])
async def test_unknown_commit_of_listings_and_notes(dangerous: Api, failure: Any) -> None:
    track = f"{EDIT}/tracks/beta"
    dangerous.answers["GET", DELETE_ONE] = LISTINGS[1]
    dangerous.answers["PATCH", DELETE_ONE] = dangerous.answers["PUT", track] = {}
    dangerous.answers["GET", track] = {"releases": [{"versionCodes": ["1"]}]}
    tokens = {
        tool: (await _call(tool, **arguments))["confirm_token"]
        for tool, arguments, _ in DANGEROUS[:2]
    }
    dangerous.answers["POST", f"{EDIT}:commit"] = failure
    results = [
        await _call("update_listing", language="vi", title="x"),
        await _call(
            "update_release_notes", track="beta", version_code=1, release_notes={"vi": "x"}
        ),
        await _call("delete_listing", language="vi", confirm_token=tokens["delete_listing"]),
        await _call("delete_all_listings", confirm_token=tokens["delete_all_listings"]),
    ]
    assert all("may have been applied" in result["error"] for result in results)
    assert dangerous.commits == 4


@pytest.mark.parametrize("failure", [_error(503), TimeoutError("t"), ConnectionResetError("r")])
async def test_older_write_tools_report_an_unknown_commit(api: Api, failure: Any) -> None:
    track = f"{EDIT}/tracks/production"
    release = {"status": "inProgress", "userFraction": 0.1, "versionCodes": ["1"]}
    api.answers["GET", track] = {"track": "production", "releases": [release]}
    api.answers["PUT", track] = api.answers["PUT", f"{EDIT}/testers/alpha"] = {}
    api.answers["POST", f"{EDIT}:commit"] = failure
    results = [
        await _call("update_rollout", track="production", version_code=1, rollout_percentage=50),
        await _call("halt_release", track="production", version_code=1),
        await _call("update_testers", track="alpha", google_groups=["a@example.com"]),
    ]
    for result in results:
        assert result["success"] is False
        assert "may have been applied" in result["error"]
    assert api.commits == 3


async def test_refused_commit_is_a_plain_failure(api: Api) -> None:
    api.answers["PATCH", f"{EDIT}/details"] = {}
    api.answers["POST", f"{EDIT}:commit"] = _error(400)
    result = await _call("update_app_details", contact_email="a@example.com")
    assert "refused 400" in result["error"]
    assert "may have been applied" not in result["error"]
    assert api.count("DELETE", EDIT) == 1


@pytest.mark.parametrize("failure", [_error(503), TimeoutError("t"), ConnectionResetError("r")])
async def test_direct_posts_are_sent_once(dangerous: Api, failure: Any) -> None:
    acknowledge = f"{ROOT}/purchases/subscriptions/pro/tokens/tok:acknowledge"
    batch = f"{ROOT}/inappproducts:batchUpdate"
    for path in (acknowledge, batch, REFUND_PATH):
        dangerous.answers["POST", path] = failure
    token = (await _call("review_refund", **REFUND))["confirm_token"]
    results = [
        await _call(
            "acknowledge_subscription_purchase", subscription_id="pro", purchase_token="tok"
        ),
        await _call("batch_update_in_app_products", products=[{"sku": "a"}]),
        await _call("review_refund", **REFUND, confirm_token=token),
    ]
    assert all("may have been applied" in result["error"] for result in results)
    assert [dangerous.count("POST", p) for p in (acknowledge, batch, REFUND_PATH)] == [1, 1, 1]


class DroppingServer:
    """Reads each request, then closes the connection without answering.

    With ``keep_first`` it answers the first request of a connection and drops
    the second, as a server does with an idle connection.
    """

    def __init__(self, *, keep_first: bool = False) -> None:
        self.keep_first = keep_first
        self.requests: list[str] = []
        self.socket = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.socket.getsockname()[1]}"
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @staticmethod
    def _read_request(connection: socket.socket) -> str | None:
        """Read one whole request: closing with unread data would reset the connection."""
        stream = connection.makefile("rb")
        first = stream.readline()
        if not first:
            return None
        length = 0
        while (line := stream.readline()) not in (b"\r\n", b""):
            name, _, value = line.partition(b":")
            if name.lower() == b"content-length":
                length = int(value)
        stream.read(length)
        return first.split(b" ", 1)[0].decode()

    def _run(self) -> None:
        while True:
            try:
                connection, _ = self.socket.accept()
            except OSError:
                return
            with connection:
                for answer in (True, False) if self.keep_first else (False,):
                    method = self._read_request(connection)
                    if method is None:
                        break
                    self.requests.append(method)
                    if answer:
                        connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}")


@pytest.fixture
def dropping(request: pytest.FixtureRequest) -> Iterator[DroppingServer]:
    running = DroppingServer(keep_first=getattr(request, "param", False))
    yield running
    running.socket.close()


@pytest.mark.parametrize("method", ["POST", "PATCH"])
def test_transport_sends_a_write_once(dropping: DroppingServer, method: str) -> None:
    http = client_module._new_http(5)
    with pytest.raises(OSError):
        http.request(f"{dropping.url}/refund", method, body="{}")
    assert dropping.requests == [method]


@pytest.mark.parametrize("dropping", [True], indirect=True)
def test_write_does_not_use_an_idle_connection(dropping: DroppingServer) -> None:
    http = client_module._new_http(5)
    for _ in range(3):
        assert http.request(f"{dropping.url}/x", "GET")[0].status == 200
        assert http.request(f"{dropping.url}/x", "POST", body="{}")[0].status == 200
    assert dropping.requests.count("POST") == 3


def test_api_clients_use_that_transport(
    _mock_credentials: MagicMock, _mock_service: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    made: list[float] = []

    def new_http(timeout: float) -> httplib2.Http:
        made.append(timeout)
        return httplib2.Http(timeout=timeout)

    monkeypatch.setattr(client_module, "_new_http", new_http)
    client = client_module.PlayStoreClient(credentials_json={"type": "service_account"})
    client._get_service()
    client._get_upload_http()
    assert len(made) == 2


# --- AC-5: update_listing keeps what it was not given --------------------------


async def test_update_listing_patches_an_existing_listing(api: Api) -> None:
    api.answers["GET", DELETE_ONE] = {**LISTINGS[1], "video": "https://youtu.be/x"}
    api.answers["PATCH", DELETE_ONE] = {}
    assert (await _call("update_listing", language="vi", title="Mới"))["success"] is True
    assert api.body("PATCH", DELETE_ONE) == {"title": "Mới"}
    assert api.commits == 1


async def test_update_listing_creates_a_missing_listing(api: Api) -> None:
    api.answers["GET", DELETE_ONE] = _error(404)
    api.answers["PUT", DELETE_ONE] = {}
    assert (await _call("update_listing", language="vi", title="Mới"))["success"] is True
    assert api.body("PUT", DELETE_ONE) == {"language": "vi", "title": "Mới"}


@pytest.mark.parametrize("failure", [_error(403), _error(500), TimeoutError("timed out")])
async def test_update_listing_stops_when_the_listing_cannot_be_read(api: Api, failure: Any) -> None:
    api.answers["GET", DELETE_ONE] = failure
    assert (await _call("update_listing", language="vi", title="Mới"))["success"] is False
    assert {method for method, path, _ in api.sent if path == DELETE_ONE} == {"GET"}
    assert api.count("DELETE", EDIT) == 1
    assert api.commits == 0


# --- AC-6: input --------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "arguments", "named"),
    [
        ("update_listing", {"language": "vi"}, "title"),
        ("update_listing", {"language": "", "title": "x"}, "language"),
        ("update_listing", {"language": "vi/../x", "title": "x"}, "language"),
        ("update_app_details", {"contact_email": " "}, "contact_email"),
        (
            "update_release_notes",
            {"track": "beta", "version_code": 0, "release_notes": {"vi": "x"}},
            "version_code",
        ),
        ("update_app_details", {}, "contact_email"),
        ("update_app_details", {"default_language": "../x"}, "default_language"),
        ("create_track", {"track": "production"}, "production"),
        ("create_track", {"track": "wear:production", "form_factor": "WEAR"}, "production"),
        ("create_track", {"track": "a/b"}, "track"),
        ("create_track", {"track": "qa", "form_factor": "TV"}, "form_factor"),
        ("create_track", {"track": "qa", "form_factor": "WEAR"}, "wear:"),
        ("create_track", {"track": "wear:qa"}, "form_factor"),
        (
            "update_release_notes",
            {"track": "beta", "version_code": 1, "release_notes": {}},
            "release_notes",
        ),
        (
            "update_release_notes",
            {"track": "beta", "version_code": 1, "release_notes": {"vi": "x" * 501}},
            "500",
        ),
        (
            "set_expansion_file_reference",
            {"version_code": 5, "references_version": 5},
            "references_version",
        ),
        (
            "set_expansion_file_reference",
            {"version_code": 5, "references_version": 4, "expansion_file_type": "../x"},
            "expansion_file_type",
        ),
        ("add_externally_hosted_apk", {"apk": {"versionCode": 1}}, "externallyHostedUrl"),
        (
            "add_externally_hosted_apk",
            {"apk": {"versionCode": 1, "externallyHostedUrl": "https://"}},
            "externallyHostedUrl",
        ),
        (
            "add_externally_hosted_apk",
            {"apk": {"versionCode": 1, "externallyHostedUrl": "https://[bad"}},
            "externallyHostedUrl",
        ),
        *(
            (
                "add_externally_hosted_apk",
                {"apk": {"externallyHostedUrl": "https://example.com/a", **version}},
                "versionCode",
            )
            for version in ({}, {"versionCode": -1}, {"versionCode": "x"}, {"versionCode": True})
        ),
        (
            "add_externally_hosted_apk",
            {"apk": {"versionCode": 1, "externallyHostedUrl": "http://example.com/a"}},
            "https",
        ),
        (
            "add_externally_hosted_apk",
            {
                "apk": {
                    "versionCode": 1,
                    "externallyHostedUrl": "https://example.com/a",
                    "packageName": "com.other.app",
                }
            },
            "packageName",
        ),
        ("batch_update_in_app_products", {"products": []}, "products"),
        (
            "batch_update_in_app_products",
            {"products": [{"sku": f"s{i}"} for i in range(101)]},
            "100",
        ),
        ("batch_update_in_app_products", {"products": [{"sku": "a"}, {"sku": "a"}]}, "different"),
        ("batch_update_in_app_products", {"products": [{"status": "active"}]}, "sku"),
        (
            "batch_update_in_app_products",
            {"products": [{"sku": "a", "purchaseType": "subscription"}]},
            "subscription",
        ),
        (
            "batch_update_in_app_products",
            {"products": [{"sku": "a", "packageName": "com.other.app"}]},
            "packageName",
        ),
        (
            "acknowledge_subscription_purchase",
            {"subscription_id": "", "purchase_token": "t"},
            "subscription_id",
        ),
        (
            "acknowledge_subscription_purchase",
            {"subscription_id": "s", "purchase_token": ""},
            "purchase_token",
        ),
        ("review_refund", {**REFUND, "refund_preference": "MAYBE"}, "refund_preference"),
        ("review_refund", {**REFUND, "consumption_percentage": 100.1}, "consumption_percentage"),
        ("review_refund", {**REFUND, "consumption_percentage": -1}, "consumption_percentage"),
        ("review_refund", {**REFUND, "pending_refund_token": " "}, "pending_refund_token"),
        ("review_refund", {**REFUND, "order_id": ""}, "order_id"),
        ("review_refund", {**REFUND, "usage_events": [{}] * 1001}, "1000"),
        ("delete_listing", {"language": ""}, "language"),
        ("delete_listing", {"language": "vi/../x"}, "language"),
        ("delete_all_listings", {"package_name": "nodots"}, "package name"),
    ],
)
async def test_bad_input_is_refused_before_any_request(
    api: Api, tool: str, arguments: dict[str, Any], named: str
) -> None:
    result = await _call(tool, **arguments)
    assert named in result["error"]
    assert api.sent == []
