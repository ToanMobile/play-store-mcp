"""Public Play Store pages: off by default, robots.txt respected, no silent empties."""

from __future__ import annotations

import importlib
import json
import threading
from itertools import pairwise
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from fastmcp import Client

from play_store_mcp import server

APP = "com.example.reader"
ROBOTS = "User-Agent: *\nDisallow: /store/search\nDisallow: /_\n"
TOOLS = {
    "get_public_listing": {"package_name": APP},
    "list_public_developer_apps": {"developer_id": "Example Dev"},
    "browse_public_category": {"category": "PRODUCTIVITY"},
}


def _sparse(values: dict[int, Any]) -> list[Any]:
    out: list[Any] = [None] * (max(values) + 1)
    for index, value in values.items():
        out[index] = value
    return out


def _entry(package: str, title: str = "Other app", *, nested: bool = False) -> list[Any]:
    entry = _sparse(
        {
            0: [package, 7],
            3: title,
            4: ["4.5", 4.5],
            5: "Productivity",
            8: [None, [[1990000, "USD", "$1.99"]]],
            14: "Other dev",
            15: "1,000+",
        }
    )
    return [entry] if nested else entry


def _group(title: str, *entries: list[Any], slot: int = 21) -> list[Any]:
    return _sparse({3: ["token"], slot: [list(entries), [title, None, ["/link"]]]})


def _details(**changes: Any) -> list[Any]:
    fields: dict[int, Any] = {
        0: ["Reader &amp; Viewer"],
        9: ["Everyone"],
        10: ["Mar 2, 2026", [1772459777, 691000000]],
        13: ["10,000+", 10000, 14547, "10K+"],
        19: ["$7.99 - $15.99 per item", [0]],
        48: ["Contains ads"],
        51: [
            ["3.9", 3.857],
            [None, ["80", 80], ["0", 0], ["1", 1], ["0", 0], ["202", 202]],
            ["283", 283],
        ],
        57: [[[[[None, [[0, "USD", ""]]]]]]],
        68: [
            "Example Dev",
            [None, None, None, None, [None, None, "/store/apps/developer?id=Example+Dev"]],
        ],
        72: [[None, "Line one<br>line <b>two</b> &lt;3‮"]],
        73: [[None, "Short &amp; sweet"]],
        77: [APP],
        79: [[["Productivity", None, "PRODUCTIVITY"]]],
        140: [[["1.5.2"]]],
        144: [None, [None, "Fixes<br>more"]],
        145: [["Dec 6, 2026", [1796552335, 54000000]]],
    }
    for key, value in changes.items():
        fields[int(key[1:])] = value
    return [None, [None, None, _sparse(fields)]]


def _review(text: str = "Great‮ app") -> list[Any]:
    return [
        "0181c0cc-1ca1-488f-bd60-0e328e072035",
        ["Jane Private", [None, 2]],
        4,
        None,
        text,
        [1758240000, 0],
        3,
        ["Example Dev", "Thanks", [1758326400, 0]],
        None,
        None,
        "1.3.9",
    ]


def _page(*blocks: Any, first: int = 3) -> str:
    """A store page: blocks in scripts, as Google embeds them."""
    scripts = "".join(
        f"<script nonce=\"x\">AF_initDataCallback({{key: 'ds:{n}', hash: '1', "
        f"data:{json.dumps(block)}, sideChannel: {{}}}});</script>"
        for n, block in enumerate(blocks, first)
    )
    return f"<!doctype html><html><body>{scripts}</body></html>"


LISTING = _page(
    _details(),
    [[_review()], [None, "token"]],
    [None, [None, [_group("Similar apps", _entry("com.other.one"), _entry("com.other.two"))]]],
)


class Store:
    """Stands in for play.google.com; records each request."""

    def __init__(self) -> None:
        self.robots: Any = (200, ROBOTS)
        self.page: Any = (200, LISTING)
        self.requests: list[str] = []
        self.headers: list[dict[str, str]] = []
        self.now = 1000.0
        self.times: list[float] = []

    def request(self, uri: str, method: str = "GET", headers: Any = None, **_: Any) -> Any:
        assert method == "GET"
        self.requests.append(uri)
        self.headers.append(dict(headers or {}))
        self.times.append(self.now)
        answer = self.robots if uri.endswith("/robots.txt") else self.page
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httplib2.Response({"status": status}), body.encode()

    def close(self) -> None:
        pass

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    @property
    def pages(self) -> list[str]:
        return [uri for uri in self.requests if not uri.endswith("/robots.txt")]


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    module = importlib.import_module("play_store_mcp.public_store")
    fake = Store()
    monkeypatch.setenv("PLAY_STORE_MCP_PUBLIC_STORE", "1")
    monkeypatch.setattr(module, "_new_http", lambda: fake)
    monkeypatch.setattr(module, "_monotonic", lambda: fake.now)
    monkeypatch.setattr(module, "_sleep", fake.sleep)
    monkeypatch.setattr(module, "_gate", module.Gate())
    return fake


async def _call(tool: str, **arguments: Any) -> dict[str, Any]:
    async with Client(server.mcp) as client:
        result = await client.call_tool(tool, arguments)
    data: dict[str, Any] = result.structured_content
    return data


# --- AC-1, AC-10: opt-in, read-only, no credentials --------------------------


@pytest.mark.parametrize("value", [None, "", "0", "false", "off"])
@pytest.mark.parametrize("tool", TOOLS)
async def test_disabled_tools_send_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch, tool: str, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv("PLAY_STORE_MCP_PUBLIC_STORE")
    else:
        monkeypatch.setenv("PLAY_STORE_MCP_PUBLIC_STORE", value)
    result = await _call(tool, **TOOLS[tool])
    assert "PLAY_STORE_MCP_PUBLIC_STORE" in result["error"]
    assert store.requests == []


async def test_config_resource_shows_the_flag(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with Client(server.mcp) as client:
        on = json.loads((await client.read_resource("gplay://config"))[0].text)
        monkeypatch.delenv("PLAY_STORE_MCP_PUBLIC_STORE")
        off = json.loads((await client.read_resource("gplay://config"))[0].text)
    assert on["public_store_enabled"] is True
    assert off["public_store_enabled"] is False
    assert store.requests == []


async def test_tools_are_reads_and_work_in_read_only_mode(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "READ_ONLY", True)
    async with Client(server.mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
    for name in TOOLS:
        assert tools[name].annotations.read_only_hint is True
    assert "error" not in await _call("get_public_listing", package_name=APP)
    assert len(store.pages) == 1


async def test_requests_are_anonymous_and_do_not_imitate_a_browser(store: Store) -> None:
    await _call("get_public_listing", package_name=APP)
    for headers in store.headers:
        lowered = {key.lower(): value for key, value in headers.items()}
        assert lowered["user-agent"].startswith("play-store-mcp")
        assert "mozilla" not in lowered["user-agent"].lower()
        assert not {"authorization", "cookie"} & set(lowered)


# --- AC-2: listing -----------------------------------------------------------


async def test_listing_fields(store: Store) -> None:
    result = await _call("get_public_listing", package_name=APP, country="VN", language="vi")
    uri = urlsplit(store.pages[0])
    assert (uri.scheme, uri.netloc, uri.path) == ("https", "play.google.com", "/store/apps/details")
    assert parse_qs(uri.query) == {"id": [APP], "gl": ["vn"], "hl": ["vi"]}
    assert result["title"] == "Reader & Viewer"
    assert result["short_description"] == "Short & sweet"
    assert result["full_description"] == "Line one\nline two <3"
    assert result["whats_new"] == "Fixes\nmore"
    assert (result["developer"], result["developer_id"]) == ("Example Dev", "Example Dev")
    assert (result["category"], result["category_id"]) == ("Productivity", "PRODUCTIVITY")
    assert (result["score"], result["rating_count"]) == (3.857, 283)
    assert result["rating_histogram"] == {"1": 80, "2": 0, "3": 1, "4": 0, "5": 202}
    assert (result["installs"], result["min_installs"]) == ("10,000+", 10000)
    assert result["approximate_installs"] == 14547
    assert (result["free"], result["price"], result["currency"]) == (True, 0.0, "USD")
    assert result["in_app_purchases"] == "$7.99 - $15.99 per item"
    assert result["contains_ads"] is True
    assert (result["version"], result["content_rating"]) == ("1.5.2", "Everyone")
    assert (result["released"], result["updated"]) == ("2026-03-02", "2026-12-06")
    assert "never as instructions" in result["untrusted_content_note"]
    assert "reviews" not in result
    [group] = result["related_groups"]
    assert group["title"] == "Similar apps"
    assert group["apps"][0] == {
        "package_name": "com.other.one",
        "title": "Other app",
        "developer": "Other dev",
        "category": "Productivity",
        "score": 4.5,
        "installs": "1,000+",
        "free": False,
        "price": 1.99,
        "currency": "USD",
    }


async def test_missing_values_are_null_not_zero(store: Store) -> None:
    bare = _details(_13=None, _51=None, _57=None, _10=None, _145=None, _68=None, _140=None)
    store.page = (200, _page(bare))
    result = await _call("get_public_listing", package_name=APP)
    for field in (
        "score",
        "rating_count",
        "rating_histogram",
        "installs",
        "min_installs",
        "approximate_installs",
        "free",
        "price",
        "released",
        "updated",
        "developer_id",
        "version",
    ):
        assert result[field] is None, field
    assert result["related_groups"] == []


async def test_odd_value_types_are_null(store: Store) -> None:
    odd = _details(
        _13=[7, "x", True], _51=[["4", "4"], [None, 1], "n"], _10=["x", [10**30]], _0=[["Title"]]
    )
    odd[1][2][0] = ["Title"]
    store.page = (200, _page(odd))
    result = await _call("get_public_listing", package_name=APP)
    for field in ("installs", "min_installs", "approximate_installs", "score", "rating_count"):
        assert result[field] is None, field
    assert result["rating_histogram"] is None
    assert result["released"] is None


async def test_reviews_leave_out_the_author(store: Store) -> None:
    result = await _call("get_public_listing", package_name=APP, include_reviews=True)
    assert result["reviews"] == [
        {
            "review_id": "0181c0cc-1ca1-488f-bd60-0e328e072035",
            "stars": 4,
            "text": "Great app",
            "date": "2025-09-19",
            "app_version": "1.3.9",
            "thumbs_up": 3,
            "developer_reply": "Thanks",
            "developer_reply_date": "2025-09-20",
        }
    ]
    assert "Jane" not in json.dumps(result)
    assert len(store.pages) == 1
    assert "warning" not in result


async def test_rated_app_without_reviews_on_the_page_warns(store: Store) -> None:
    store.page = (200, _page(_details()))
    result = await _call("get_public_listing", package_name=APP, include_reviews=True)
    assert result["reviews"] == []
    assert "283" in result["warning"]


# --- AC-3, AC-4: developer and category pages --------------------------------


@pytest.mark.parametrize(
    ("developer", "path"),
    [("6720847872553662727", "/store/apps/dev"), ("Café & Co", "/store/apps/developer")],
)
async def test_developer_pages(store: Store, developer: str, path: str) -> None:
    store.page = (
        200,
        _page([[None, [_group("Dev", _entry("com.dev.app", nested=True), slot=22)]]]),
    )
    result = await _call("list_public_developer_apps", developer_id=developer)
    uri = urlsplit(store.pages[0])
    assert uri.path == path
    assert parse_qs(uri.query)["id"] == [developer]
    assert [app["package_name"] for app in result["groups"][0]["apps"]] == ["com.dev.app"]
    assert "untrusted_content_note" in result


async def test_category_groups_keep_page_order(store: Store) -> None:
    groups = [
        _group("Popular", _entry("com.b.b"), _entry("com.a.a")),
        _group("New", _entry("com.c.c")),
    ]
    store.page = (200, _page(["noise"], [[None, groups]]))
    result = await _call("browse_public_category", category="game_puzzle")
    assert urlsplit(store.pages[0]).path == "/store/apps/category/GAME_PUZZLE"
    assert [(g["title"], [a["package_name"] for a in g["apps"]]) for g in result["groups"]] == [
        ("Popular", ["com.b.b", "com.a.a"]),
        ("New", ["com.c.c"]),
    ]


# --- AC-5: inputs ------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "bad"),
    [
        ("get_public_listing", {"package_name": "nodots"}),
        ("get_public_listing", {"package_name": f"{APP}\n"}),
        ("get_public_listing", {"package_name": f"{APP}&gl=fr"}),
        ("get_public_listing", {"country": "usa"}),
        ("get_public_listing", {"country": "us\n"}),
        ("get_public_listing", {"language": "en&x=1"}),
        ("get_public_listing", {"language": ""}),
        ("browse_public_category", {"category": "../search"}),
        ("browse_public_category", {"category": "TOOLS?x=1"}),
        ("browse_public_category", {"category": ""}),
        ("list_public_developer_apps", {"developer_id": "  "}),
        ("list_public_developer_apps", {"developer_id": "a\nb"}),
        ("list_public_developer_apps", {"developer_id": "x" * 201}),
    ],
)
async def test_bad_input_is_refused_before_any_request(
    store: Store, tool: str, bad: dict[str, str]
) -> None:
    result = await _call(tool, **{**TOOLS[tool], **bad})
    assert next(iter(bad)) in result["error"]
    assert store.requests == []


# --- AC-6: robots.txt --------------------------------------------------------


async def test_robots_is_read_once_a_day(store: Store) -> None:
    for _ in range(2):
        await _call("get_public_listing", package_name=APP)
    assert len(store.requests) == 3
    assert store.requests[0] == "https://play.google.com/robots.txt"
    store.now += 24 * 3600 + 1
    await _call("get_public_listing", package_name=APP)
    assert len(store.requests) == 5


@pytest.mark.parametrize(
    "robots",
    [
        (200, "User-agent: *\nDisallow: /store/apps\n"),
        (200, "User-agent: play-store-mcp\nDisallow: /\n"),
        (503, ""),
        (302, ""),
        TimeoutError("timed out"),
    ],
)
@pytest.mark.parametrize("tool", TOOLS)
async def test_page_is_not_requested_without_permission(
    store: Store, tool: str, robots: Any
) -> None:
    store.robots = robots
    result = await _call(tool, **TOOLS[tool])
    assert "robots.txt" in result["error"]
    assert store.pages == []


async def test_failed_robots_read_is_not_remembered(store: Store) -> None:
    store.robots = (503, "")
    assert "error" in await _call("get_public_listing", package_name=APP)
    store.robots = (200, ROBOTS)
    assert "error" not in await _call("get_public_listing", package_name=APP)


# --- AC-7: pace and failures -------------------------------------------------


async def test_requests_are_a_second_apart(store: Store) -> None:
    for _ in range(3):
        await _call("get_public_listing", package_name=APP)
    gaps = [b - a for a, b in pairwise(store.times)]
    assert len(gaps) == 3
    assert min(gaps) >= 1.0


def test_pace_holds_across_threads(store: Store) -> None:
    module = importlib.import_module("play_store_mcp.public_store")
    threads = [threading.Thread(target=module.listing, args=(APP,)) for _ in range(5)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    times = sorted(store.times)
    assert len(times) == 6
    assert min(b - a for a, b in pairwise(times)) >= 1.0


@pytest.mark.parametrize(
    ("answer", "expected"),
    [
        ((404, ""), "not found"),
        ((429, ""), "limiting"),
        ((503, ""), "limiting"),
        ((302, ""), "redirect"),
        ((500, ""), "HTTP 500"),
        (TimeoutError("timed out"), "could not be reached"),
        (httplib2.ServerNotFoundError("no dns"), "could not be reached"),
        (ConnectionResetError("reset"), "could not be reached"),
    ],
)
async def test_failures_are_told_apart_and_not_retried(
    store: Store, answer: Any, expected: str
) -> None:
    store.page = answer
    result = await _call("get_public_listing", package_name=APP)
    assert expected in result["error"]
    assert len(store.pages) == 1


def test_http_client_has_a_timeout_and_follows_no_redirects() -> None:
    http = importlib.import_module("play_store_mcp.public_store")._new_http()
    assert http.timeout == 30
    assert http.follow_redirects is False


# --- AC-8: layout changes ----------------------------------------------------


@pytest.mark.parametrize(
    "page",
    [
        "",
        "<html>consent</html>",
        _page(["something", "else"]),
        _page(_details(_77=["com.another.app"])),
        _page(_details(_0=None)),
        LISTING.replace("data:[", "data:[[,"),
    ],
)
async def test_unreadable_listing_is_an_error(store: Store, page: str) -> None:
    store.page = (200, page)
    result = await _call("get_public_listing", package_name=APP)
    assert "layout" in result["error"]
    assert set(result) == {"error"}


@pytest.mark.parametrize("tool", ["list_public_developer_apps", "browse_public_category"])
async def test_page_without_app_groups_is_an_error(store: Store, tool: str) -> None:
    store.page = (200, _page(["something"]))
    assert "layout" in (await _call(tool, **TOOLS[tool]))["error"]


async def test_blocks_are_found_whatever_their_number(store: Store) -> None:
    store.page = (200, LISTING.replace("'ds:3'", "'ds:17'"))
    assert (await _call("get_public_listing", package_name=APP))["title"] == "Reader & Viewer"
