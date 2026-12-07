"""play_api_get, default package, prompts/resources, doctor and the ASO tools."""

from __future__ import annotations

import json
import re
from unittest.mock import MagicMock, patch

import httplib2
import pytest
from fastmcp import Client, FastMCP
from google.auth.exceptions import RefreshError
from googleapiclient.discovery import build
from googleapiclient.discovery_cache import get_static_doc

import play_store_mcp.client as client_module
import play_store_mcp.gcs_reports_client as gcs_module
import play_store_mcp.reporting_client as reporting_module
import play_store_mcp.server as server
from tests.fake_transport import FakeHttp, publisher, reporting

PKG = "com.example.app"
NEW_TOOLS = ("play_api_get", "check_aso_metadata", "list_locale_coverage", "list_store_image_specs")


@pytest.fixture(autouse=True)
def _no_default_package(monkeypatch):
    monkeypatch.delenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", raising=False)


def _publisher_client(transport: FakeHttp):
    client = client_module.PlayStoreClient(credentials_json={"type": "service_account"})
    client._service = publisher(transport)
    return client


def _get(transport: FakeHttp, method: str, params: dict | None = None, **kwargs) -> dict:
    client = _publisher_client(transport)
    vitals = reporting_module.ReportingClient(credentials_json={"type": "service_account"})
    vitals._service = reporting(transport)
    with (
        patch.object(server, "get_client_from_context", return_value=client),
        patch.object(server, "get_reporting_client_from_context", return_value=vitals),
    ):
        return server.play_api_get(method, params, **kwargs)


# --- play_api_get -------------------------------------------------------------


def test_get_runs_a_documented_method():
    transport = FakeHttp((200, {"productId": "pro"}))
    out = _get(transport, "monetization.subscriptions.get", {"productId": "pro"}, package_name=PKG)
    assert out == {
        "method": "monetization.subscriptions.get",
        "truncated": False,
        "response": {"productId": "pro"},
    }
    assert transport.methods == ["GET"]
    assert transport.path() == f"/androidpublisher/v3/applications/{PKG}/subscriptions/pro"


def test_get_runs_reporting_methods_with_dotted_parameters():
    transport = FakeHttp((200, {"errorIssues": []}))
    params = {
        "parent": f"apps/{PKG}",
        "interval.startTime.year": 2026,
        "fields": "errorIssues/name",
    }
    out = _get(transport, "vitals.errors.issues.search", params, api="reporting")
    assert out["response"] == {"errorIssues": []}
    assert transport.query()["interval.startTime.year"] == ["2026"]
    assert transport.query()["fields"] == ["errorIssues/name"]


def test_edit_reads_use_a_temporary_edit_that_is_deleted():
    transport = FakeHttp((200, {"id": "tmp"}), (200, {"tracks": []}), (200, {}))
    out = _get(transport, "edits.tracks.list", package_name=PKG)
    assert out["response"] == {"tracks": []}
    assert transport.methods == ["POST", "GET", "DELETE"]
    assert transport.path(0).endswith("/edits")
    assert transport.path(2).endswith("/edits/tmp")


def test_temporary_edit_is_deleted_when_the_read_fails():
    transport = FakeHttp(
        (200, {"id": "tmp"}), (404, {"error": {"message": "no such track"}}), (200, {})
    )
    out = _get(transport, "edits.tracks.get", {"track": "qa"}, package_name=PKG)
    assert "HTTP 404: no such track" in out["error"]
    assert transport.methods == ["POST", "GET", "DELETE"]


@pytest.mark.parametrize(
    "failure",
    [httplib2.ServerNotFoundError("no DNS"), OSError(51, "unreachable"), RefreshError("denied")],
    ids=lambda e: type(e).__name__,
)
def test_network_loss_is_reported_not_raised(failure):
    out = _get(FakeHttp(failure), "reviews.list", package_name=PKG)
    assert type(failure).__name__ in out["error"]


def test_a_given_edit_is_used_and_kept():
    transport = FakeHttp((200, {"id": "mine"}))
    _get(transport, "edits.get", {"editId": "mine"}, package_name=PKG)
    assert transport.methods == ["GET"]


def _all_methods(api: str, version: str) -> dict[str, dict]:
    found: dict[str, dict] = {}

    def walk(node: dict, prefix: str) -> None:
        for name, spec in node.get("methods", {}).items():
            found[prefix + name] = spec
        for name, child in node.get("resources", {}).items():
            walk(child, f"{prefix}{name}.")

    walk(json.loads(get_static_doc(api, version)), "")
    return found


@pytest.mark.parametrize(
    ("api", "document"),
    [
        ("publisher", ("androidpublisher", "v3")),
        ("reporting", ("playdeveloperreporting", "v1beta1")),
    ],
)
def test_every_write_and_download_method_is_refused(api, document):
    refused = [
        name
        for name, spec in _all_methods(*document).items()
        if spec["httpMethod"] != "GET" or spec.get("supportsMediaDownload")
    ]
    assert refused
    for name in refused:
        transport = FakeHttp()
        out = _get(transport, name, {}, api=api, package_name=PKG)
        assert "only runs GET" in out["error"] or "downloads a file" in out["error"], name
        assert transport.requests == [], name


@pytest.mark.parametrize(
    ("method", "params", "message"),
    [
        ("reviews.nope", {}, "Available: reviews.get, reviews.list"),
        ("", {}, "Unknown publisher method"),
        ("__class__.list", {}, "Unknown publisher method"),
        ("edits", {}, "Unknown publisher method"),
        ("reviews.list", {"packageName": PKG, "alt": "media"}, "Unknown parameter"),
        ("reviews.list", {"packageName": PKG, "access_token": "x"}, "Unknown parameter"),
        ("reviews.get", {"packageName": PKG}, "Missing required parameter(s): reviewId"),
        ("reviews.list", {}, "Missing required parameter(s): packageName"),
        ("reviews.list", {"packageName": "../x"}, "Invalid value for packageName"),
        ("reviews.list", {"packageName": "nodots"}, "Invalid package name"),
        ("reviews.get", {"packageName": PKG, "reviewId": "a/b"}, "Invalid value for reviewId"),
        ("reviews.get", {"packageName": PKG, "reviewId": "a?alt=media"}, "Invalid value"),
        ("reviews.get", {"packageName": PKG, "reviewId": ".."}, "Invalid value"),
        ("reviews.get", {"packageName": PKG, "reviewId": ["a"]}, "must be a string"),
        ("users.list", {"parent": "developers/../applications"}, "Invalid value for parent"),
        ("users.list", {"parent": "applications/1"}, "Invalid parameters"),
        ("reviews.list", {"packageName": PKG, "maxResults": "many"}, "Invalid parameters"),
        (
            "edits.images.list",
            {"packageName": PKG, "language": "en-US", "imageType": "bogus"},
            "Invalid parameters",
        ),
        (
            "edits.expansionfiles.get",
            {"packageName": PKG, "apkVersionCode": "x", "expansionFileType": "main"},
            "Invalid parameters",
        ),
        ("edits.tracks.get", {"packageName": PKG}, "Missing required parameter(s): track"),
    ],
)
def test_bad_input_is_refused_before_any_request(method, params, message):
    transport = FakeHttp()
    assert message in _get(transport, method, params)["error"]
    assert transport.requests == []


def test_unknown_api_is_refused():
    assert "api must be one of" in _get(FakeHttp(), "reviews.list", api="drive")["error"]


def test_long_response_is_cut_with_a_notice(monkeypatch):
    from play_store_mcp import api_get

    monkeypatch.setattr(api_get, "MAX_RESPONSE_CHARS", 50)
    out = _get(FakeHttp((200, {"reviews": ["x" * 200]})), "reviews.list", package_name=PKG)
    assert out["truncated"] is True
    assert len(out["response_text"]) == 50
    assert out["response_chars"] > 200
    assert "response" not in out


def test_raw_reviews_are_cleaned_and_labelled():
    transport = FakeHttp((200, {"reviews": [{"authorName": "A\x1b[2J‮"}]}))
    out = _get(transport, "reviews.list", package_name=PKG)
    assert out["response"]["reviews"][0]["authorName"] == "A"
    assert out["untrusted_content_note"]


# --- default package ----------------------------------------------------------


async def test_default_package_applies_to_read_tools_only(monkeypatch):
    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", f" {PKG} ")
    client = MagicMock()
    client.list_all_listings.return_value = []
    with patch.object(server, "get_client_from_context", return_value=client):
        async with Client(server.mcp) as mcp_client:
            used = await mcp_client.call_tool("list_locale_coverage", {})
            explicit = await mcp_client.call_tool(
                "list_locale_coverage", {"package_name": "com.other.app"}
            )
            write = await mcp_client.call_tool(
                "reply_to_review", {"review_id": "r", "reply_text": "t"}, raise_on_error=False
            )
    assert used.structured_content["package_name"] == PKG
    assert explicit.structured_content["package_name"] == "com.other.app"
    assert write.is_error
    client.reply_to_review.assert_not_called()


async def test_default_package_changes_the_schema_of_every_read_tool(monkeypatch):
    before = {t.name: t for t in await _catalog()}
    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", PKG)
    after = {t.name: t for t in await _catalog()}
    assert before.keys() == after.keys()
    changed = 0
    for name, tool in before.items():
        required = "package_name" in tool.parameters.get("required", [])
        still = "package_name" in after[name].parameters.get("required", [])
        if required and tool.annotations.read_only_hint:
            changed += 1
            assert not still, name
            assert after[name].parameters["properties"]["package_name"]["default"] == PKG
            assert after[name].annotations == tool.annotations
        else:
            assert still == required, name
    assert changed > 40


async def _catalog():
    """Every tool as the default-package transform presents it (code-mode excluded)."""
    from play_store_mcp.default_package import DefaultPackageTransform

    return await DefaultPackageTransform().list_tools(await server.mcp.local_provider.list_tools())


async def test_default_package_reaches_tools_called_from_code_mode(monkeypatch):
    from fastmcp.experimental.transforms.code_mode import CodeMode

    from play_store_mcp.default_package import DefaultPackageTransform

    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", PKG)
    app = FastMCP("t", transforms=[DefaultPackageTransform(), CodeMode()])

    @app.tool(annotations=server._READ_TOOL)
    def echo(package_name: str) -> dict:
        return {"package": package_name}

    async with Client(app) as mcp_client:
        result = await mcp_client.call_tool(
            "execute", {"code": "return await call_tool('echo', {})"}
        )
    assert PKG in json.dumps(result.structured_content or str(result.content))


@pytest.mark.parametrize("value", ["", "   ", "nodots", "../etc", "com.example.app; rm"])
async def test_unusable_default_package_is_ignored(monkeypatch, value):
    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", value)
    async with Client(server.mcp) as mcp_client:
        result = await mcp_client.call_tool("list_locale_coverage", {}, raise_on_error=False)
    assert result.is_error
    assert "Missing required" in str(result.content)


@pytest.mark.parametrize("header", ["x-google-credentials", "x-google-credentials-base64"])
def test_requests_with_their_own_credentials_get_no_default(monkeypatch, header):
    from play_store_mcp import default_package

    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", PKG)
    assert default_package.default_package() == PKG
    monkeypatch.setattr(default_package, "get_http_headers", lambda: {header: "{}"})
    assert default_package.default_package() is None


def test_play_api_get_uses_the_default_package(monkeypatch):
    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", PKG)
    transport = FakeHttp((200, {}))
    _get(transport, "reviews.list")
    assert f"/applications/{PKG}/" in transport.path()


# --- instructions, prompts, resources -----------------------------------------


async def test_prompts_and_instructions_name_only_existing_tools():
    from play_store_mcp import guides

    tools = {tool.name for tool in await server.mcp.local_provider.list_tools()}
    texts = {"instructions": server.mcp.instructions}
    async with Client(server.mcp) as mcp_client:
        prompts = await mcp_client.list_prompts()
        assert {p.name for p in prompts} == {p.__name__ for p in guides.PROMPTS}
        for prompt in prompts:
            got = await mcp_client.get_prompt(prompt.name, {"package_name": PKG})
            texts[prompt.name] = got.messages[0].content.text
            assert PKG in texts[prompt.name]
    for name, text in texts.items():
        named = set(re.findall(r"`([a-z_]+)`", text))
        assert named, name
        assert named <= tools, (name, named - tools)


async def _resource(uri: str) -> dict:
    async with Client(server.mcp) as mcp_client:
        [content] = await mcp_client.read_resource(uri)
    return json.loads(content.text)


async def test_config_resource_shows_flags_but_no_values(monkeypatch):
    values = {
        "GOOGLE_PLAY_STORE_CREDENTIALS": '{"private_key": "KEY-BODY"}',
        "GOOGLE_APPLICATION_CREDENTIALS": "/secret/path.json",
        "PLAY_STORE_GCS_BUCKET": "pubsite_prod_rev_0123456789",
        "PLAY_STORE_MCP_DEFAULT_PACKAGE": PKG,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(server, "READ_ONLY", True)
    config = await _resource("gplay://config")
    assert config["read_only"] is True
    assert config["server_credentials_configured"] is True
    assert config["bulk_reports_bucket_configured"] is True
    assert config["default_package_configured"] is True
    for value in (*values.values(), "KEY-BODY", "0123456789"):
        assert value not in json.dumps(config)


async def test_spec_resources_are_readable():
    assert "crashrate" in await _resource("gplay://specs/vitals-metric-sets")
    assert "installs" in (await _resource("gplay://specs/report-kinds"))["kinds"]
    images = await _resource("gplay://specs/store-images")
    assert images == server.list_store_image_specs()


# --- doctor -------------------------------------------------------------------


@pytest.fixture
def doctor(monkeypatch):
    from play_store_mcp import doctor as module

    monkeypatch.delenv("PLAY_STORE_GCS_BUCKET", raising=False)
    monkeypatch.setattr(
        module,
        "load_service_account_credentials",
        lambda **_kw: MagicMock(service_account_email="bot@p.iam.gserviceaccount.com"),
    )
    vitals = MagicMock()
    vitals.search_apps.return_value = {"apps": [{"packageName": PKG}], "truncated": False}
    monkeypatch.setattr(module, "ReportingClient", lambda: vitals)
    play = MagicMock()
    monkeypatch.setattr(module, "PlayStoreClient", lambda: play)
    bucket = MagicMock()
    bucket.check_access.return_value = {"ok": True, "directories": {"stats/": {"readable": True}}}
    monkeypatch.setattr(module, "GcsReportsClient", lambda: bucket)
    module.fakes = {"vitals": vitals, "play": play, "bucket": bucket}
    return module


def _run_doctor(capsys, *argv: str) -> tuple[int, dict]:
    with pytest.raises(SystemExit) as stopped:
        server.main(["doctor", "--json", *argv])
    report = json.loads(capsys.readouterr().out)
    return stopped.value.code, report


def test_doctor_passes(doctor, capsys):
    code, report = _run_doctor(capsys, "--package", PKG, "--bucket", "pubsite_prod_rev_1")
    assert code == 0
    assert report["ok"] is True
    assert [c["status"] for c in report["checks"]] == ["ok"] * 4 + ["skip"]
    assert "bot@p.iam.gserviceaccount.com" in report["checks"][0]["detail"]
    doctor.fakes["play"].get_reviews.assert_called_once_with(PKG, max_results=1)


@pytest.mark.usefixtures("doctor")
def test_doctor_skips_what_is_not_configured(capsys):
    code, report = _run_doctor(capsys)
    assert code == 0
    assert [c["status"] for c in report["checks"]] == ["ok", "ok", "skip", "skip", "skip"]


def test_doctor_reports_each_failure_and_goes_on(doctor, capsys):
    doctor.fakes["vitals"].search_apps.side_effect = client_module.PlayStoreClientError(
        "API not enabled [SERVICE_DISABLED]"
    )
    doctor.fakes["play"].get_reviews.side_effect = httplib2.ServerNotFoundError("no DNS")
    doctor.fakes["play"].list_track_releases.side_effect = httplib2.ServerNotFoundError("no DNS")
    doctor.fakes["bucket"].check_access.return_value = {
        "ok": False,
        "directories": {"stats/": {"error": "HTTP 403"}},
        "hint": "set the permission to Global",
    }
    code, report = _run_doctor(capsys, "--package", PKG, "--bucket", "b")
    assert code == 1
    assert [c["status"] for c in report["checks"]] == ["ok", "fail", "fail", "fail", "skip"]
    assert "SERVICE_DISABLED" in report["checks"][1]["detail"]
    assert "HTTP 403 set the permission" in report["checks"][3]["detail"]


@pytest.mark.usefixtures("doctor")
def test_doctor_fails_when_the_app_is_not_visible(capsys):
    code, report = _run_doctor(capsys, "--package", "com.other.app")
    assert code == 1
    assert "no access to com.other.app" in report["checks"][1]["detail"]


def test_doctor_without_credentials_skips_the_rest(monkeypatch, capsys):
    monkeypatch.delenv("GOOGLE_PLAY_STORE_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    code, report = _run_doctor(capsys)
    assert code == 1
    assert [c["status"] for c in report["checks"]] == ["fail"] + ["skip"] * 4


@pytest.mark.parametrize(
    "key",
    [
        '{"type": "service_account", "private_key": "KEY-BODY"}',
        '{"private_key": "KEY-BODY", "client_email": "a@b", "token_uri": '
        '"https://oauth2.googleapis.com/token"}',
        '{"private_key": "KEY-BODY"',
    ],
)
def test_doctor_never_prints_the_key(monkeypatch, capsys, key):
    monkeypatch.setenv("GOOGLE_PLAY_STORE_CREDENTIALS", key)
    with pytest.raises(SystemExit) as stopped:
        server.main(["doctor"])
    captured = capsys.readouterr()
    assert stopped.value.code == 1
    assert "[FAIL] Credentials" in captured.out
    assert "KEY-BODY" not in captured.out + captured.err


@pytest.mark.usefixtures("doctor")
def test_doctor_flags_an_invalid_default_package(monkeypatch, capsys):
    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", "nodots")
    code, report = _run_doctor(capsys)
    assert code == 1
    assert report["checks"][-1]["check"] == "Default package"


def test_plain_launch_still_starts_the_server(monkeypatch):
    run = MagicMock()
    monkeypatch.setattr(server.mcp, "run", run)
    monkeypatch.setattr("sys.argv", ["play-store-mcp"])
    monkeypatch.delenv("MCP_TRANSPORT", raising=False)
    server.main()
    run.assert_called_once_with(transport="stdio")


# --- ASO ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "limit"), [("title", 30), ("short_description", 80), ("full_description", 4000)]
)
def test_text_limits(field, limit):
    at_limit = server.check_aso_metadata(**{field: "a" * limit})
    assert at_limit["valid"] is True
    assert at_limit["lengths"] == {field: {"length": limit, "limit": limit, "remaining": 0}}
    over = server.check_aso_metadata(**{field: "a" * (limit + 1)})
    assert over["valid"] is False
    assert over["errors"] == [f"{field} is {limit + 1} characters; the limit is {limit}"]


def test_empty_text_is_an_error():
    assert server.check_aso_metadata()["valid"] is False
    assert server.check_aso_metadata(title="  ")["errors"] == ["title is empty"]


@pytest.mark.parametrize(
    ("text", "warning"),
    [
        ("Read PDF & Word files, offline.", None),
        ("Đọc tài liệu — nhanh, gọn", None),
        ("Best reader ★", "emoji or symbol"),
        ("Fast!!", "repeated punctuation"),
        ("Line one\nline two", "line break"),
        ("Fast reader\n", "line break"),
        ("Top 1\ufe0f\u20e3 reader", "emoji or symbol"),
        ("Fast\u203c\ufe0f", "emoji or symbol"),
        ("Scan \u2192 PDF", "emoji or symbol"),
        ("Save 50% + read 2 = 1 app", None),
    ],
)
def test_short_description_style(text, warning):
    out = server.check_aso_metadata(short_description=text)
    assert out["valid"] is True
    assert [w for w in out["warnings"] if warning and warning in w] == out["warnings"]
    assert bool(out["warnings"]) is bool(warning)


def test_locale_coverage():
    body = {
        "listings": [
            {"language": "en-US", "title": "T", "shortDescription": "S", "fullDescription": "F"},
            {"language": "vi", "title": "T", "shortDescription": " "},
        ]
    }
    transport = FakeHttp((200, {"id": "e"}), (200, body), (200, {}))
    with patch.object(server, "get_client_from_context", return_value=_publisher_client(transport)):
        out = server.list_locale_coverage(PKG, ["en-us", "ja-JP", " "])
    assert out == {
        "package_name": PKG,
        "present": ["en-US", "vi"],
        "count": 2,
        "incomplete": {"vi": ["short_description", "full_description"]},
        "missing": ["ja-JP"],
        "extra": ["vi"],
    }
    assert transport.methods == ["POST", "GET", "DELETE"]


def test_image_specs_cover_the_api_image_types():
    images = _all_methods("androidpublisher", "v3")["edits.images.list"]
    api_types = set(images["parameters"]["imageType"]["enum"]) - {"appImageTypeUnspecified"}
    out = server.list_store_image_specs()
    assert set(out["image_types"]) == api_types
    assert out["source"].startswith("https://support.google.com/")


# --- annotations / read-only --------------------------------------------------


async def test_new_tools_are_reads_and_work_in_read_only_mode(monkeypatch):
    monkeypatch.setattr(server, "READ_ONLY", True)
    tools = {t.name: t for t in await server.mcp.local_provider.list_tools()}
    for name in NEW_TOOLS:
        assert tools[name].annotations.read_only_hint is True, name
    transport = FakeHttp((200, {"id": "e", "listings": []}))
    calls = {
        "play_api_get": {"method": "edits.listings.list", "package_name": PKG},
        "check_aso_metadata": {"title": "T"},
        "list_locale_coverage": {"package_name": PKG},
        "list_store_image_specs": {},
    }
    with patch.object(server, "get_client_from_context", return_value=_publisher_client(transport)):
        async with Client(server.mcp) as mcp_client:
            for name, arguments in calls.items():
                result = await mcp_client.call_tool(name, arguments)
                assert "error" not in result.structured_content, name
    assert not any(path.endswith(":commit") for _, path in transport.requests)


@pytest.mark.parametrize(
    ("value", "warned"), [("", False), ("  ", False), (PKG, False), ("nodots", True)]
)
def test_only_an_invalid_default_package_is_warned_about(monkeypatch, value, warned):
    from play_store_mcp import default_package

    monkeypatch.setenv("PLAY_STORE_MCP_DEFAULT_PACKAGE", value)
    with patch.object(default_package, "logger") as logger:
        default_package.configured_package()
    assert logger.warning.called is warned


def test_doctor_sends_only_get_requests(monkeypatch, capsys):
    from play_store_mcp import doctor as module

    vitals_http = FakeHttp((200, {"apps": [{"packageName": PKG}]}))
    play_http = FakeHttp((200, {"reviews": []}))
    bucket_http = FakeHttp((200, {"items": [{"name": "stats/x.csv", "size": "1"}]}))
    vitals = reporting_module.ReportingClient(credentials_json={"type": "service_account"})
    vitals._service = reporting(vitals_http)
    bucket = gcs_module.GcsReportsClient(credentials_json={"type": "service_account"})
    bucket._service = build("storage", "v1", http=bucket_http, cache_discovery=False)
    monkeypatch.setattr(
        module,
        "load_service_account_credentials",
        lambda **_kw: MagicMock(spec_set=["service_account_email"]),
    )
    monkeypatch.setattr(module, "ReportingClient", lambda: vitals)
    monkeypatch.setattr(module, "PlayStoreClient", lambda: _publisher_client(play_http))
    monkeypatch.setattr(module, "GcsReportsClient", lambda: bucket)
    code, report = _run_doctor(capsys, "--package", PKG, "--bucket", "pubsite_prod_rev_1")
    assert code == 0, report
    for transport in (vitals_http, play_http, bucket_http):
        assert transport.methods
        assert set(transport.methods) == {"GET"}


@pytest.mark.parametrize(
    "variable", ["GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_PLAY_STORE_CREDENTIALS"]
)
@pytest.mark.parametrize("prefix", ["", "key="])
@pytest.mark.parametrize("length", [10, 5000])
def test_doctor_never_prints_a_key_pasted_where_a_path_belongs(
    monkeypatch, capsys, variable, prefix, length
):
    monkeypatch.delenv("GOOGLE_PLAY_STORE_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.setenv(variable, prefix + json.dumps({"private_key": "KEY-BODY" * length}))
    with pytest.raises(SystemExit) as stopped:
        server.main(["doctor"])
    captured = capsys.readouterr()
    assert stopped.value.code == 1
    assert "[FAIL] Credentials" in captured.out
    assert "KEY-BODY" not in captured.out + captured.err


def test_doctor_accepts_an_account_without_review_access(doctor, capsys):
    play = doctor.fakes["play"]
    play.get_reviews.side_effect = client_module.PlayStoreClientError("no permission")
    code, report = _run_doctor(capsys, "--package", PKG)
    assert code == 0
    assert "can read releases" in report["checks"][2]["detail"]
    assert "not its reviews: no permission" in report["checks"][2]["detail"]
    play.list_track_releases.assert_called_once_with(PKG, "production")


def test_doctor_fails_when_neither_reviews_nor_releases_are_readable(doctor, capsys):
    play = doctor.fakes["play"]
    play.get_reviews.side_effect = client_module.PlayStoreClientError("no reviews")
    play.list_track_releases.side_effect = client_module.PlayStoreClientError("no releases")
    code, report = _run_doctor(capsys, "--package", PKG)
    assert code == 1
    assert report["checks"][2]["status"] == "fail"
    assert "no reviews" in report["checks"][2]["detail"]
