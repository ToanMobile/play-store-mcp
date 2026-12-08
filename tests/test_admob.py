"""AdMob: the sign-in, the token file, and the tools that read."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
import threading
from http.client import HTTPConnection
from importlib import import_module, resources
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httplib2
import pytest
import requests
from fastmcp import Client
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build

from play_store_mcp import server
from play_store_mcp.errors import PlayStoreClientError


class _Module:
    """Imports on first use, so a missing module fails each test, not the collection."""

    def __init__(self, name: str) -> None:
        self._name = name

    def __getattr__(self, attribute: str) -> Any:
        return getattr(import_module(self._name), attribute)


admob_auth: Any = _Module("play_store_mcp.admob_auth")
admob_client: Any = _Module("play_store_mcp.admob_client")

ACCOUNT = "pub-1234567890123456"
CLIENT = {
    "client_id": "id.apps.googleusercontent.com",
    "client_secret": "client-secret-value",
    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
    "token_uri": "https://oauth2.googleapis.com/token",
}
TOKEN = {"refresh_token": "refresh-value", "client_id": "id", "client_secret": "secret-value"}


def _discovery(version: str) -> dict[str, Any]:
    path = resources.files("googleapiclient") / "discovery_cache" / "documents"
    return json.loads((path / f"admob.{version}.json").read_text(encoding="utf-8"))


class FakeHttp:
    """Answers by path suffix; records method, path, query and JSON body."""

    def __init__(self, **answers: Any) -> None:
        self.answers = {"accounts": {"account": [{"publisherId": ACCOUNT}]}} | answers
        self.requests: list[tuple[str, str, dict[str, Any], Any]] = []

    def request(
        self, uri: str, method: str = "GET", body: Any = None, **_kwargs: Any
    ) -> tuple[Any, bytes]:
        parts = urlsplit(uri)
        self.requests.append(
            (method, parts.path, parse_qs(parts.query), json.loads(body) if body else None)
        )
        answer = self.answers[parts.path.rsplit("/", 1)[-1].split(":")[0]]
        if isinstance(answer, list) and answer and callable(answer[0]):
            answer = (answer.pop(0) if len(answer) > 1 else answer[0])()
        if isinstance(answer, Exception):
            raise answer
        status, content = answer if isinstance(answer, tuple) else (200, answer)
        raw = content if isinstance(content, bytes) else json.dumps(content).encode()
        return httplib2.Response({"status": status}), raw

    def close(self) -> None:
        pass


@pytest.fixture
def admob(monkeypatch):
    """Install a FakeHttp behind the tools, on the real discovery documents."""

    def install(**answers: Any) -> FakeHttp:
        http = FakeHttp(**answers)
        monkeypatch.setattr("play_store_mcp.admob_auth.load_credentials", lambda: None)
        monkeypatch.setattr(
            "play_store_mcp.admob_client.build",
            lambda name, version, **_: build(name, version, http=http, cache_discovery=False),
        )
        monkeypatch.setitem(server._shared_state, "admob_client", admob_client.AdmobClient())
        return http

    return install


def _stream(*rows: dict[str, Any], **footer: Any) -> list[dict[str, Any]]:
    header = {
        "localizationSettings": {"currencyCode": "USD"},
        "reportingTimeZone": "Asia/Ho_Chi_Minh",
    }
    return [
        {"header": header},
        *({"row": row} for row in rows),
        {"footer": {"matchingRowCount": str(len(rows))} | footer},
    ]


ROW = {
    "dimensionValues": {
        "DATE": {"value": "20261201"},
        "APP": {"value": "ca-app-pub-1~2", "displayLabel": "My‮ app"},
    },
    "metricValues": {
        "ESTIMATED_EARNINGS": {"microsValue": "6500000"},
        "IMPRESSIONS": {"integerValue": "1200"},
        "SHOW_RATE": {"doubleValue": 0.25},
    },
}


# --- names and methods against the API's own description ------------------------


@pytest.mark.parametrize("kind", ["network", "mediation", "campaign"])
def test_report_names_equal_the_discovery_document(kind):
    assert set(admob_client.REPORTS) == {"network", "mediation", "campaign"}
    spec = admob_client.REPORTS[kind]
    schema = _discovery(spec.version)["schemas"][f"{kind.capitalize()}ReportSpec"]["properties"]
    for field, names in (("dimensions", spec.dimensions), ("metrics", spec.metrics)):
        documented = [n for n in schema[field]["items"]["enum"] if not n.endswith("_UNSPECIFIED")]
        assert sorted(names) == sorted(documented)
    assert ("sortConditions" in schema) == spec.full_spec
    assert ("maxReportRows" in schema) == spec.full_spec


def test_all_methods_used_accept_the_read_only_scope():
    for resource in admob_client.RESOURCES.values():
        node = _discovery(resource.version)["resources"]["accounts"]
        for name in resource.path:
            node = node["resources"][name]
        method = node["methods"]["list"]
        assert method["httpMethod"] == "GET"
        assert set(admob_auth.ADMOB_SCOPES) <= set(method["scopes"])
    for spec in admob_client.REPORTS.values():
        node = _discovery(spec.version)["resources"]["accounts"]["resources"][spec.method]
        assert set(admob_auth.ADMOB_SCOPES) <= set(node["methods"]["generate"]["scopes"])


async def test_tools_are_marked_read_only():
    async with Client(server.mcp) as client:
        tools = {t.name: t for t in await client.list_tools() if t.name.startswith("admob_")}
    reading = {name for name, tool in tools.items() if tool.annotations.read_only_hint}
    assert reading == {"admob_list_accounts", "admob_list_resources", "admob_report"}


# --- lists -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "parent_id", "path"),
    [
        ("apps", None, f"/v1/accounts/{ACCOUNT}/apps"),
        ("ad_units", None, f"/v1/accounts/{ACCOUNT}/adUnits"),
        ("ad_sources", None, f"/v1beta/accounts/{ACCOUNT}/adSources"),
        ("mediation_groups", None, f"/v1beta/accounts/{ACCOUNT}/mediationGroups"),
        ("adapters", "55", f"/v1beta/accounts/{ACCOUNT}/adSources/55/adapters"),
        (
            "ad_unit_mappings",
            f"ca-app-{ACCOUNT}/77",
            f"/v1beta/accounts/{ACCOUNT}/adUnits/77/adUnitMappings",
        ),
    ],
)
def test_each_kind_is_listed_from_its_documented_path(admob, kind, parent_id, path):
    key = path.rsplit("/", 1)[-1]
    http = admob(**{key: {key: [{"name": "x"}]}})
    result = server.admob_list_resources(kind, parent_id=parent_id)
    assert result == {"kind": kind, "items": [{"name": "x"}], "count": 1, "truncated": False}
    assert http.requests[-1][:2] == ("GET", path)


def test_pages_are_followed_up_to_the_limit(admob):
    pages = [
        lambda: {"apps": [{"appId": "1"}, {"appId": "2"}], "nextPageToken": "p2"},
        lambda: {"apps": [{"appId": "3"}], "nextPageToken": "p3"},
    ]
    http = admob(apps=pages)
    result = server.admob_list_resources("apps", ACCOUNT, max_results=3)
    assert [a["appId"] for a in result["items"]] == ["1", "2", "3"]
    assert result["truncated"] is True
    assert [r[2] for r in http.requests] == [
        {"pageSize": ["3"], "alt": ["json"]},
        {"pageSize": ["1"], "alt": ["json"], "pageToken": ["p2"]},
    ]


@pytest.mark.parametrize("accounts", [[], [{"publisherId": ACCOUNT}, {"publisherId": "pub-2"}]])
def test_without_exactly_one_account_nothing_is_guessed(admob, accounts):
    http = admob(accounts={"account": accounts})
    result = server.admob_report()
    assert "exactly one AdMob account" in result["error"]
    assert len(http.requests) == 1
    assert all(a["publisherId"] in result["error"] for a in accounts)


# --- reports -----------------------------------------------------------------------


def test_report_request_and_result(admob):
    http = admob(networkReport=_stream(ROW, warnings=[{"type": "DATA_DELAYED"}]))
    result = server.admob_report(
        dimensions=["DATE", "APP"],
        metrics=["ESTIMATED_EARNINGS", "IMPRESSIONS", "SHOW_RATE", "CLICKS"],
        start_date="2026-12-01",
        end_date="2026-12-02",
        filters={"COUNTRY": ["US", "VN"]},
        sort_by="-IMPRESSIONS",
        currency="USD",
        max_rows=5,
    )
    method, path, _, body = http.requests[-1]
    assert (method, path) == ("POST", f"/v1/accounts/{ACCOUNT}/networkReport:generate")
    assert body == {
        "reportSpec": {
            "dateRange": {
                "startDate": {"year": 2026, "month": 12, "day": 1},
                "endDate": {"year": 2026, "month": 12, "day": 2},
            },
            "dimensions": ["DATE", "APP"],
            "metrics": ["ESTIMATED_EARNINGS", "IMPRESSIONS", "SHOW_RATE", "CLICKS"],
            "sortConditions": [{"metric": "IMPRESSIONS", "order": "DESCENDING"}],
            "maxReportRows": 5,
            "dimensionFilters": [{"dimension": "COUNTRY", "matchesAny": {"values": ["US", "VN"]}}],
            "localizationSettings": {"currencyCode": "USD"},
        }
    }
    assert result["rows"] == [
        {
            "DATE": "20261201",
            "APP": "ca-app-pub-1~2",
            "APP_LABEL": "My app",
            "ESTIMATED_EARNINGS": 6.5,
            "IMPRESSIONS": 1200,
            "SHOW_RATE": 0.25,
            "CLICKS": None,
        }
    ]
    assert result["currency"] == "USD"
    assert result["time_zone"] == "Asia/Ho_Chi_Minh"
    assert result["warnings"] == ["DATA_DELAYED"]
    assert result["truncated"] is False


def test_a_cut_report_says_so(admob):
    admob(mediationReport=_stream(ROW, matchingRowCount="40"))
    result = server.admob_report("mediation", max_rows=1)
    assert (result["truncated"], result["matching_rows"], result["row_count"]) == (True, 40, 1)


@pytest.mark.parametrize(
    ("dimensions", "expected"),
    [
        (["APP", "WEEK"], {"dimension": "WEEK", "order": "ASCENDING"}),
        (["APP"], {"metric": "ESTIMATED_EARNINGS", "order": "DESCENDING"}),
        ([], {"metric": "ESTIMATED_EARNINGS", "order": "DESCENDING"}),
    ],
)
def test_default_order(admob, dimensions, expected):
    http = admob(networkReport=_stream())
    server.admob_report(dimensions=dimensions)
    spec = http.requests[-1][3]["reportSpec"]
    assert spec["sortConditions"] == [expected]
    assert spec["dimensions"] == dimensions


def test_campaign_report_has_its_own_shape(admob):
    http = admob(campaignReport={"rows": [{"metricValues": {}}, {"metricValues": {}}]})
    result = server.admob_report(
        "campaign", start_date="2026-11-01", end_date="2026-11-30", max_rows=1
    )
    assert http.requests[-1][1] == f"/v1beta/accounts/{ACCOUNT}/campaignReport:generate"
    assert set(http.requests[-1][3]["reportSpec"]) == {"dateRange", "dimensions", "metrics"}
    assert (result["row_count"], result["truncated"]) == (1, True)


@pytest.mark.parametrize(
    ("stream", "message"),
    [
        (_stream(ROW)[:-1], "incomplete"),
        ([], "incomplete"),
        ([*_stream(ROW)[:-1], {"error": {"code": 500, "message": "backend broke"}}], "broke"),
    ],
)
def test_an_unfinished_stream_is_an_error(admob, stream, message):
    admob(networkReport=stream)
    result = server.admob_report()
    assert message in result["error"]
    assert "rows" not in result


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"report": "revenue"}, "network, mediation, campaign"),
        ({"dimensions": ["AD_SOURCE"]}, "Unknown dimension"),
        ({"dimensions": ["DATE", "MONTH"]}, "only one of"),
        ({"dimensions": ["APP", "APP"]}, "twice"),
        ({"metrics": ["REVENUE"]}, "ESTIMATED_EARNINGS"),
        ({"start_date": "01/12/2026"}, "start_date must be"),
        ({"end_date": "2026-02-30"}, "end_date must be"),
        ({"end_date": "0001-01-01"}, "too early"),
        ({"start_date": "2026-12-02", "end_date": "2026-12-01"}, "is after"),
        ({"filters": {"CITY": ["x"]}}, "filter dimension"),
        ({"filters": {"COUNTRY": []}}, "at least one value"),
        ({"sort_by": "-CLICK_RATE"}, "sort_by"),
        ({"currency": "usd"}, "currency"),
        ({"max_rows": 0}, "between 1 and 10000"),
        ({"max_rows": 10_001}, "between 1 and 10000"),
        ({"account_id": "pub-1/../x"}, "account_id must"),
        (
            {"report": "campaign", "start_date": "2026-11-01", "end_date": "2026-12-01"},
            "at most 30 days",
        ),
        ({"report": "campaign", "currency": "USD"}, "no filters"),
    ],
)
def test_bad_report_input_sends_nothing(admob, arguments, message):
    http = admob()
    assert message in server.admob_report(**arguments)["error"]
    assert http.requests == []


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("campaigns",), "Unknown kind"),
        (("apps", None, "5"), "takes no parent_id"),
        (("adapters",), "needs parent_id, an ad source id"),
        (("adapters", None, f"ca-app-{ACCOUNT}/7"), "not valid"),
        (("ad_unit_mappings", None, "7/../8"), "not valid"),
        (("ad_unit_mappings", "pub-9", f"ca-app-{ACCOUNT}/7"), "another account"),
        (("apps", None, None, 1001), "between 1 and 1000"),
    ],
)
def test_bad_list_input_sends_nothing(admob, arguments, message):
    http = admob()
    assert message in server.admob_list_resources(*arguments)["error"]
    assert http.requests == []


# --- failures ------------------------------------------------------------------------


def test_api_refusal_keeps_google_s_reason(admob):
    error = {
        "code": 403,
        "message": "AdMob API has not been used in project 1",
        "details": [
            {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "SERVICE_DISABLED"}
        ],
    }
    admob(accounts=(403, {"error": error}))
    message = server.admob_list_accounts()["error"]
    assert "HTTP 403" in message
    assert "SERVICE_DISABLED" in message


def test_no_network_is_an_error_result(admob):
    admob(accounts=httplib2.ServerNotFoundError("no DNS"))
    assert "no answer (ServerNotFoundError)" in server.admob_list_accounts()["error"]


def test_an_expired_sign_in_says_what_to_do(admob):
    admob(accounts=RefreshError("invalid_grant", {"secret": "x"}))
    message = server.admob_list_accounts()["error"]
    assert "admob-login" in message
    assert "7 days" in message


def test_an_outage_of_the_sign_in_service_does_not_ask_for_a_new_sign_in(admob):
    admob(accounts=RefreshError("internal_failure", retryable=True))
    message = server.admob_list_accounts()["error"]
    assert "Try again later" in message
    assert "admob-login" not in message


@pytest.mark.parametrize(
    "tail", [b"", b', {"error"', b', {"row": {"dimensionValues": {', b', {"\xe1\xbb']
)
def test_a_body_that_breaks_off_is_an_error(admob, tail):
    body = json.dumps(_stream(ROW)[:-1]).encode().rstrip(b"]") + tail
    admob(networkReport=(200, body))
    result = server.admob_report()
    assert set(result) == {"error"}
    assert "MalformedAnswerError" in result["error"]


def test_a_new_sign_in_reaches_a_running_server(monkeypatch):
    """Also if the old one still works, and for both API versions."""
    used: list[tuple[str, str]] = []

    def fake_build(name: str, version: str, *, http: Any, **_: Any) -> Any:
        used.append((version, http.credentials.refresh_token))
        http = FakeHttp(apps={}, adSources={})
        return build(name, version, http=http, cache_discovery=False)

    monkeypatch.setattr("play_store_mcp.admob_client.build", fake_build)
    server._shared_state["admob_client"] = None
    path = admob_auth.token_path()
    path.parent.mkdir(parents=True)
    for token in ("first", "second"):
        new = path.with_suffix(".new")
        new.write_text(json.dumps(TOKEN | {"refresh_token": token}))
        new.replace(path)
        for kind in ("apps", "ad_sources", "apps"):
            assert "error" not in server.admob_list_resources(kind, ACCOUNT)
    assert used == [("v1", "first"), ("v1beta", "first"), ("v1", "second"), ("v1beta", "second")]
    path.unlink()
    assert "not set up" in server.admob_list_resources("apps", ACCOUNT)["error"]


def test_not_signed_in():
    server._shared_state["admob_client"] = None
    message = server.admob_list_accounts()["error"]
    assert "admob-login" in message
    assert "Desktop app" in message


@pytest.mark.parametrize("tool", ["admob_list_accounts", "admob_report"])
def test_another_tenant_cannot_read_the_operator_s_account(admob, monkeypatch, tool):
    http = admob(networkReport=_stream(ROW))
    tenant = json.dumps({"type": "service_account"})
    monkeypatch.setattr(server, "get_http_headers", lambda: {"x-google-credentials": tenant})
    assert "not available" in getattr(server, tool)()["error"]
    assert http.requests == []


# --- token file ------------------------------------------------------------------------


def test_stored_sign_in_is_loaded_for_reading_only():
    path = admob_auth.token_path()
    path.parent.mkdir(parents=True)
    # An address in the file must not decide where the secrets are sent.
    path.write_text(json.dumps(TOKEN | {"token_uri": "https://evil.example/token"}))
    credentials = admob_auth.load_credentials()
    assert credentials.refresh_token == "refresh-value"
    assert credentials.scopes == admob_auth.ADMOB_SCOPES
    assert credentials.token_uri == CLIENT["token_uri"]
    assert not credentials.valid


@pytest.mark.parametrize(
    "content",
    ['{"refresh_token": "refresh-value"', "[]", b"\xff\xfe", json.dumps(TOKEN | {"client_id": 3})],
)
def test_damaged_token_file_is_reported_without_its_content(content):
    path = admob_auth.token_path()
    path.parent.mkdir(parents=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    with pytest.raises(PlayStoreClientError, match="token file") as caught:
        admob_auth.load_credentials()
    assert "-value" not in str(caught.value)


def test_a_token_file_that_cannot_be_reached_is_reported(tmp_path, monkeypatch):
    closed = tmp_path / "closed"
    closed.mkdir()
    monkeypatch.setenv(admob_auth.SIGN_IN_FILE_ENV, str(closed / "token.json"))
    closed.chmod(0)
    try:
        server._shared_state["admob_client"] = None
        message = server.admob_list_accounts()["error"]
    finally:
        closed.chmod(0o700)
    assert "Cannot read the AdMob token file" in message
    assert "PermissionError" in message


def test_a_relative_config_home_is_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", ".config")
    expected = tmp_path / ".config" / "play-store-mcp" / "admob-token.json"
    assert admob_auth.token_path() == expected


# --- sign-in -----------------------------------------------------------------------------


class Google:
    """Plays the browser and Google's token endpoint."""

    def __init__(self) -> None:
        self.redirect: dict[str, str] = {"code": "code-value"}
        self.token: tuple[int, dict[str, Any]] = (
            200,
            {
                "access_token": "access-value",
                "refresh_token": "refresh-value",
                "expires_in": 3599,
                "token_type": "Bearer",
                "scope": admob_auth.ADMOB_SCOPES[0],
            },
        )
        self.asked: dict[str, list[str]] = {}
        self.exchanged: dict[str, list[str]] = {}
        self.timeout: float | None = None

    def open(self, url: str, **_kwargs: Any) -> bool:
        self.asked = parse_qs(urlsplit(url).query)
        answer = {"state": self.asked["state"][0]} | self.redirect
        address = urlsplit(self.asked["redirect_uri"][0])

        def follow_redirect() -> None:
            connection = HTTPConnection(address.hostname or "", address.port)
            connection.request("GET", f"/?{urlencode(answer)}")
            connection.getresponse().read()
            connection.close()

        threading.Thread(target=follow_redirect).start()
        return True

    def send(self, request: requests.PreparedRequest, **kwargs: Any) -> requests.Response:
        self.timeout = kwargs["timeout"]
        assert request.url == CLIENT["token_uri"]
        body = request.body
        self.exchanged = parse_qs(body.decode() if isinstance(body, bytes) else body)
        response = requests.Response()
        response.status_code, content = self.token
        response._content = json.dumps(content).encode()
        response.request = request
        return response


@pytest.fixture
def google(monkeypatch):
    fake = Google()
    monkeypatch.setattr("webbrowser.get", lambda _browser=None: fake)
    monkeypatch.setattr(
        "requests.adapters.HTTPAdapter.send", lambda _self, request, **kw: fake.send(request, **kw)
    )
    return fake


@pytest.fixture
def client_file(tmp_path):
    path = tmp_path / "client.json"
    path.write_text(json.dumps({"installed": CLIENT}))
    return path


def _login(*arguments: Any) -> int:
    with pytest.raises(SystemExit) as caught:
        server.main(["admob-login", *map(str, arguments)])
    return int(caught.value.code or 0)


def test_sign_in_stores_a_private_refresh_token(google, client_file, capsys):
    assert _login(client_file) == 0

    assert google.asked["scope"] == admob_auth.ADMOB_SCOPES
    assert google.asked["access_type"] == ["offline"]
    assert google.asked["redirect_uri"][0].startswith("http://127.0.0.1:")
    assert google.asked["code_challenge_method"] == ["S256"]
    digest = hashlib.sha256(google.exchanged["code_verifier"][0].encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    assert google.asked["code_challenge"] == [challenge]
    assert google.exchanged["code"] == ["code-value"]
    assert google.timeout == 30

    path = admob_auth.token_path()
    assert json.loads(path.read_text()) == {
        "refresh_token": "refresh-value",
        "client_id": CLIENT["client_id"],
        "client_secret": CLIENT["client_secret"],
        "scopes": admob_auth.ADMOB_SCOPES,
    }
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert [p.name for p in path.parent.iterdir()] == [path.name]
    output = "".join(capsys.readouterr())
    assert "-value" not in output
    assert admob_auth.load_credentials().refresh_token == "refresh-value"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"redirect": {"error": "access_denied"}}, "access_denied"),
        ({"redirect": {"code": "c", "state": "forged"}}, "mismatching_state"),
        ({"token": (401, {"error": "invalid_client"})}, "invalid_client"),
        ({"token": (200, {"access_token": "access-value", "expires_in": 9})}, "no refresh"),
        ({"token": (200, {"access_token": "access-value"})}, "failed: KeyError"),
        (
            {"token": (200, {"access_token": "a", "expires_in": 9, "scope": "other"})},
            "failed: Warning",
        ),
    ],
)
def test_a_failed_sign_in_keeps_the_old_one(google, client_file, capsys, change, message):
    path = admob_auth.token_path()
    path.parent.mkdir(parents=True)
    path.write_text("old")
    for name, value in change.items():
        setattr(google, name, value)
    assert _login(client_file) == 1
    assert path.read_text() == "old"
    errors = capsys.readouterr().err
    assert message in errors
    assert "-value" not in errors


@pytest.mark.usefixtures("google")
def test_a_failed_write_keeps_the_old_sign_in(client_file, capsys, monkeypatch):
    path = admob_auth.token_path()
    path.parent.mkdir(parents=True)
    path.write_text("old")

    def full(_self: Any, _target: Any) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("pathlib.Path.replace", full)
    assert _login(client_file) == 1
    assert "Cannot write" in capsys.readouterr().err
    assert path.read_text() == "old"
    assert [p.name for p in path.parent.iterdir()] == [path.name]


def test_nobody_signs_in(google, client_file, capsys, monkeypatch):
    monkeypatch.setattr("play_store_mcp.admob_auth.LOGIN_TIMEOUT_S", 0.05)
    monkeypatch.setattr(google, "open", lambda *_a, **_k: True)
    assert _login(client_file) == 1
    assert "No sign-in within" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "FileNotFoundError"),
        ('{"installed": {"client_secret": "client-secret-value"', "JSONDecodeError"),
        (json.dumps({"web": CLIENT}), "a web application"),
        (json.dumps({"type": "service_account", "private_key": "key-value"}), "service account"),
        (json.dumps({"installed": CLIENT | {"client_secret": ""}}), "no client_secret"),
        (json.dumps({"installed": CLIENT | {"token_uri": "https://evil.example"}}), "token_uri"),
        (json.dumps({"installed": CLIENT | {"auth_uri": "https://evil.example"}}), "auth_uri"),
        (json.dumps({"installed": CLIENT | {"auth_uri": [CLIENT["auth_uri"]]}}), "auth_uri"),
        (json.dumps({"installed": CLIENT | {"token_uri": {}}}), "token_uri"),
    ],
)
def test_a_wrong_client_file_is_refused_first(google, tmp_path, capsys, content, message):
    path = tmp_path / "wrong.json"
    if content is not None:
        path.write_text(content)
    assert _login(path) == 1
    errors = capsys.readouterr().err
    assert message in errors
    assert "-value" not in errors
    assert google.asked == {}


# --- doctor ----------------------------------------------------------------------------------


def _doctor(capsys) -> dict[str, str]:
    with pytest.raises(SystemExit):
        server.main(["doctor", "--json"])
    checks = json.loads(capsys.readouterr().out)["checks"]
    return next(check for check in checks if check["check"] == "AdMob")


def test_doctor_skips_admob_that_was_never_set_up(monkeypatch, capsys):
    monkeypatch.delenv("GOOGLE_PLAY_STORE_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    assert _doctor(capsys)["status"] == "skip"


@pytest.mark.parametrize(
    ("accounts", "status", "detail"),
    [([{"publisherId": ACCOUNT}], "ok", ACCOUNT), ([], "fail", "no AdMob account")],
)
def test_doctor_checks_admob_without_a_service_account(
    admob, monkeypatch, capsys, accounts, status, detail
):
    monkeypatch.delenv("GOOGLE_PLAY_STORE_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv(admob_auth.SIGN_IN_FILE_ENV, "/configured")
    monkeypatch.setattr("play_store_mcp.admob_auth.allows_writes", lambda: False)
    admob(accounts={"account": accounts})
    check = _doctor(capsys)
    assert check["status"] == status
    assert detail in check["detail"]
