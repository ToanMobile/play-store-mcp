"""bigquery_delete_rows: a preview that BigQuery checked, then one job per table."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httplib2
import pytest
from googleapiclient.discovery import build

from play_store_mcp import bigquery_client, server

PROJECT = "my-project"
ARGUMENTS: dict[str, Any] = {
    "project_id": PROJECT,
    "dataset_id": "analytics_1",
    "table_ids": ["events_20260101", "events_20260102", "events_20260103"],
    "where": "event_name = 'x' -- leaked",
}


def _statement(table: str) -> str:
    return f"DELETE FROM `{PROJECT}.analytics_1.{table}` WHERE (\nevent_name = 'x' -- leaked\n)"  # noqa: S608


class BigQuery:
    """Plays the API. ``counts`` has the matching and all rows of each table."""

    def __init__(self) -> None:
        self.counts = {"events_20260101": 7, "events_20260102": 0, "events_20260103": 2}
        self.statement_type = "DELETE"
        self.bytes = 100
        self.insert: list[Any] = []  # answers to real jobs, before the default one
        self.results: list[Any] = []  # answers to getQueryResults, before the default one
        self.dry_runs: list[str] = []
        self.deleted: list[dict[str, Any]] = []
        self.polled: list[dict[str, list[str]]] = []

    def request(self, uri: str, _method: str = "GET", body: Any = None, **_: Any) -> Any:
        answer = self._answer(urlsplit(uri), json.loads(body) if body else {})
        if isinstance(answer, Exception):
            raise answer
        status, content = answer if isinstance(answer, tuple) else (200, answer)
        return httplib2.Response({"status": status}), json.dumps(content).encode()

    def _answer(self, uri: Any, body: dict[str, Any]) -> Any:
        if uri.path.endswith("/jobs"):
            configuration = body["configuration"]
            if configuration.get("dryRun"):
                self.dry_runs.append(configuration["query"]["query"])
                return {
                    "statistics": {
                        "totalBytesProcessed": str(self.bytes),
                        "query": {"statementType": self.statement_type},
                    }
                }
            self.deleted.append(body)
            default = {"jobReference": {"location": "asia-southeast1"}}
            return self.insert.pop(0) if self.insert else default
        if "/queries/" in uri.path:
            self.polled.append(parse_qs(uri.query))
            default = {"jobComplete": True, "numDmlAffectedRows": "7"}
            return self.results.pop(0) if self.results else default
        assert uri.path.endswith("/queries")  # the count
        self.count_query = body
        rows = [{"f": [{"v": t}, {"v": str(n)}, {"v": "900"}]} for t, n in self.counts.items()]
        return {"jobComplete": True, "rows": rows}

    def close(self) -> None:
        pass


@pytest.fixture
def bigquery(monkeypatch):
    fake = BigQuery()
    client = bigquery_client.BigQueryClient(credentials_json={"type": "service_account"})
    service = build("bigquery", "v2", http=fake, cache_discovery=False)
    client._service = client._write_service = service
    monkeypatch.setattr(server, "READ_ONLY", False)
    monkeypatch.setattr(server, "get_bigquery_client_from_context", lambda: client)
    return fake


def _confirmed(**changes: Any) -> dict[str, Any]:
    arguments = ARGUMENTS | changes
    token = server.bigquery_delete_rows(**arguments)["confirm_token"]
    return server.bigquery_delete_rows(**arguments, confirm_token=token)


def test_the_first_call_only_previews(bigquery):
    result = server.bigquery_delete_rows(**ARGUMENTS)
    assert result["confirmation_required"] is True
    assert result["preview"] == {
        "dataset": f"{PROJECT}.analytics_1",
        "matching_rows": 9,
        "bytes_scanned": 300,
        "tables": [
            {
                "table": table,
                "matching_rows": count,
                "rows_in_table": 900,
                "statement": _statement(table),
            }
            for table, count in (("events_20260101", 7), ("events_20260103", 2))
        ],
    }
    assert bigquery.dry_runs == [_statement(table) for table in ARGUMENTS["table_ids"]]
    assert bigquery.deleted == []


def test_the_second_call_deletes_what_was_previewed(bigquery):
    bigquery.results = [
        {"jobComplete": False},
        {"jobComplete": True, "numDmlAffectedRows": "7"},
        {"jobComplete": True, "numDmlAffectedRows": "2"},
    ]
    result = _confirmed()
    assert result == {
        "success": True,
        "deleted_rows": 9,
        "deleted": [
            {"table": "events_20260101", "deleted_rows": 7},
            {"table": "events_20260103", "deleted_rows": 2},
        ],
    }
    queries = [job["configuration"]["query"] for job in bigquery.deleted]
    assert [q["query"] for q in queries] == [
        _statement("events_20260101"),
        _statement("events_20260103"),
    ]
    assert all(q["maximumBytesBilled"] == "1000000000" for q in queries)
    assert all(query["location"] == ["asia-southeast1"] for query in bigquery.polled)
    assert len({job["jobReference"]["jobId"] for job in bigquery.deleted}) == 2


def test_other_rows_need_a_new_confirmation(bigquery):
    token = server.bigquery_delete_rows(**ARGUMENTS)["confirm_token"]
    bigquery.counts["events_20260103"] = 3
    assert "not valid" in server.bigquery_delete_rows(**ARGUMENTS, confirm_token=token)["error"]
    assert bigquery.deleted == []


def test_a_condition_with_more_statements_is_refused(bigquery):
    bigquery.statement_type = "SCRIPT"
    where = "TRUE); DROP TABLE x; SELECT (1"
    result = server.bigquery_delete_rows(**ARGUMENTS | {"where": where})
    assert "more than a condition" in result["error"]
    assert bigquery.deleted == []


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"table_ids": ["events_*"]}, "not a wildcard"),
        ({"table_ids": ["x` WHERE TRUE; --"]}, "not valid"),
        ({"table_ids": []}, "1 to 50"),
        ({"table_ids": ["a", "a"]}, "each once"),
        ({"dataset_id": "a.b"}, "dataset_id is not valid"),
        ({"project_id": "a`b"}, "project_id or"),
        ({"where": " "}, "must not be empty"),
        ({"max_bytes_billed": 0}, "between 1 and"),
        ({"max_bytes_billed": 10**15}, "operator cap"),
    ],
)
def test_bad_input_sends_nothing(bigquery, changes, message):
    assert message in server.bigquery_delete_rows(**ARGUMENTS | changes)["error"]
    assert bigquery.dry_runs == []


def test_the_cost_limit_covers_all_tables_together(bigquery):
    result = server.bigquery_delete_rows(**ARGUMENTS, max_bytes_billed=299)
    assert "would scan 300 bytes" in result["error"]
    assert bigquery.deleted == []


def test_nothing_matches(bigquery):
    bigquery.counts = dict.fromkeys(bigquery.counts, 0)
    result = server.bigquery_delete_rows(**ARGUMENTS)
    assert "No row matches" in result["error"]
    assert "confirm_token" not in result


REFUSED = (400, {"error": {"code": 400, "message": "would affect rows in the streaming buffer"}})


def test_after_a_failure_the_rest_is_not_tried(bigquery):
    bigquery.results = [REFUSED]
    result = _confirmed()
    assert "events_20260101: " in result["error"]
    assert "streaming buffer" in result["error"]
    assert "may have been applied" not in result["error"]
    assert (result["deleted"], result["not_tried"]) == ([], ["events_20260103"])
    assert len(bigquery.deleted) == 1


@pytest.mark.parametrize("answer", [(503, {}), TimeoutError("timed out"), ConnectionResetError()])
def test_an_unclear_start_is_not_repeated_and_says_so(bigquery, answer):
    bigquery.insert = [{}, answer]
    result = _confirmed()
    assert result["deleted"] == [{"table": "events_20260101", "deleted_rows": 7}]
    assert "events_20260103: " in result["error"]
    assert "may have been applied" in result["error"]
    assert len(bigquery.deleted) == 2


def test_a_job_that_does_not_finish_in_time_says_so(bigquery, monkeypatch):
    monkeypatch.setattr(bigquery_client, "DELETE_WAIT_SECONDS", 0)
    assert "still running" in _confirmed()["error"]
    assert len(bigquery.deleted) == 1


def test_queries_keep_the_read_only_scope(monkeypatch):
    asked = []
    monkeypatch.setattr(
        bigquery_client,
        "load_service_account_credentials",
        lambda *, scopes, **_: asked.append(scopes),
    )
    monkeypatch.setattr(bigquery_client, "build", lambda *_a, **_k: object())
    client = bigquery_client.BigQueryClient()
    assert client._get_service() is not client._get_write_service()
    assert asked == [
        ["https://www.googleapis.com/auth/bigquery.readonly"],
        ["https://www.googleapis.com/auth/bigquery"],
    ]
