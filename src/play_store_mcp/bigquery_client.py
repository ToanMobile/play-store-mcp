"""Google BigQuery API client: list datasets/tables, ad-hoc SQL, delete rows.

Same google-api-python-client discovery pattern as ReportingClient. Everything but
the deletion of rows is scoped to bigquery.readonly, so it can never mutate data.
"""

from __future__ import annotations

import os
import re
import threading
import time
import uuid
from typing import TYPE_CHECKING, Any, cast

import google_auth_httplib2
import structlog
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from play_store_mcp.client import (
    DEFAULT_HTTP_TIMEOUT,
    HTTP_TIMEOUT_ENV,
    PlayStoreClientError,
    _execute_once,
    _new_http,
    _run_with_backoff,
    _send,
    _timeout_from_env,
)
from play_store_mcp.credentials import load_service_account_credentials

if TYPE_CHECKING:
    from googleapiclient._apis.bigquery.v2 import BigqueryResource

logger = structlog.get_logger(__name__)

BIGQUERY_SCOPES = ["https://www.googleapis.com/auth/bigquery.readonly"]
BIGQUERY_WRITE_SCOPES = ["https://www.googleapis.com/auth/bigquery"]
MAX_DELETE_TABLES = 50
# How long to wait for one deletion to finish.
DELETE_WAIT_SECONDS = 120.0
_POLL_MS = 10_000

# Client-side cost guardrail on top of the read-only scope: a query that would
# scan more than this many bytes fails instead of running.
DEFAULT_MAX_BYTES_BILLED = 1_000_000_000  # 1 GB


class BigQueryClient:
    """Client for the Google BigQuery API (list/describe/query, delete rows)."""

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
    ) -> None:
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._service: BigqueryResource | None = None
        self._write_service: Any = None
        self._http_lock = threading.Lock()
        self._logger = logger.bind(component="BigQueryClient")

    def _get_service(self) -> BigqueryResource:
        if self._service is not None:
            return self._service

        self._logger.info("Initializing BigQuery API client")
        try:
            credentials = load_service_account_credentials(
                credentials_json=self._credentials_json,
                credentials_path=self._credentials_path,
                scopes=BIGQUERY_SCOPES,
                api_label="BigQuery API",
            )

            self._service = build(
                "bigquery",
                "v2",
                credentials=credentials,
                cache_discovery=False,
            )
            self._logger.info("BigQuery API client initialized successfully")
            return self._service  # type: ignore[return-value]
        except Exception as e:
            if isinstance(e, PlayStoreClientError):
                raise
            self._logger.exception("Failed to initialize BigQuery API client", error=str(e))
            raise PlayStoreClientError(f"Failed to initialize BigQuery API client: {e}") from e

    def _get_write_service(self) -> Any:
        """A service of its own, so that queries keep the read-only scope."""
        if self._write_service is None:
            credentials = load_service_account_credentials(
                credentials_json=self._credentials_json,
                credentials_path=self._credentials_path,
                scopes=BIGQUERY_WRITE_SCOPES,
                api_label="BigQuery API",
            )
            timeout = _timeout_from_env(HTTP_TIMEOUT_ENV, DEFAULT_HTTP_TIMEOUT)
            http = google_auth_httplib2.AuthorizedHttp(credentials, http=_new_http(timeout))
            self._write_service = build("bigquery", "v2", http=http, cache_discovery=False)
        return self._write_service

    def _execute(self, request: Any) -> dict[str, Any]:
        method = (getattr(request, "method", "") or "").upper()
        retry_server_errors = method in ("GET", "HEAD", "OPTIONS", "PUT", "DELETE")

        def _locked_execute() -> Any:
            with self._http_lock:
                return _execute_once(request)

        # googleapiclient's execute() returns the decoded JSON body (a dict);
        # the retry helper is untyped, so pin the type here once for every caller.
        return cast(
            "dict[str, Any]",
            _run_with_backoff(_locked_execute, retry_server_errors=retry_server_errors),
        )

    def list_datasets(self, project_id: str) -> dict[str, Any]:
        service = self._get_service()
        try:
            return self._execute(service.datasets().list(projectId=project_id))
        except HttpError as e:
            self._logger.exception("datasets.list failed", error=str(e))
            raise PlayStoreClientError(f"Failed to list datasets: {e.reason}") from e

    def list_tables(
        self, project_id: str, dataset_id: str, max_results: int = 50
    ) -> dict[str, Any]:
        service = self._get_service()
        try:
            return self._execute(
                service.tables().list(
                    projectId=project_id, datasetId=dataset_id, maxResults=max_results
                )
            )
        except HttpError as e:
            self._logger.exception("tables.list failed", error=str(e))
            raise PlayStoreClientError(f"Failed to list tables: {e.reason}") from e

    def get_table_schema(self, project_id: str, dataset_id: str, table_id: str) -> dict[str, Any]:
        service = self._get_service()
        try:
            table = self._execute(
                service.tables().get(projectId=project_id, datasetId=dataset_id, tableId=table_id)
            )
        except HttpError as e:
            self._logger.exception("tables.get failed", error=str(e))
            raise PlayStoreClientError(f"Failed to get table schema: {e.reason}") from e
        return {
            "tableId": table_id,
            "numRows": table.get("numRows"),
            "numBytes": table.get("numBytes"),
            "schema": table.get("schema", {}).get("fields", []),
        }

    def execute_query(
        self,
        project_id: str,
        query: str,
        max_results: int = 100,
        max_bytes_billed: int = DEFAULT_MAX_BYTES_BILLED,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Run a read-only SQL query (standard SQL).

        The bigquery.readonly scope on this client's credentials already
        blocks INSERT/UPDATE/DELETE/DDL server-side; max_bytes_billed is an
        additional client-side cost guardrail on top of that.
        """
        service = self._get_service()
        body = {
            "query": query,
            "useLegacySql": False,
            "maxResults": max_results,
            "maximumBytesBilled": str(max_bytes_billed),
            "dryRun": dry_run,
        }
        try:
            return self._execute(service.jobs().query(projectId=project_id, body=body))
        except HttpError as e:
            self._logger.exception("jobs.query failed", error=str(e))
            raise PlayStoreClientError(f"Query failed: {e.reason}") from e

    def plan_deletion(
        self, project_id: str, dataset_id: str, table_ids: list[str], where: str, max_bytes: int
    ) -> dict[str, Any]:
        """The DELETE statements for the matching rows, checked by BigQuery but not run."""
        if not re.fullmatch(r"[a-z0-9.:-]+", project_id) or not re.fullmatch(r"\w+", dataset_id):
            raise PlayStoreClientError("project_id or dataset_id is not valid")
        if not 1 <= len(table_ids) <= MAX_DELETE_TABLES or len(set(table_ids)) != len(table_ids):
            raise PlayStoreClientError(f"Give 1 to {MAX_DELETE_TABLES} tables, each once")
        for table_id in table_ids:
            if not re.fullmatch(r"[\w-]+", table_id):
                raise PlayStoreClientError(
                    f"Table {table_id[:80]!r} is not valid. A deletion needs full names, "
                    "not a wildcard."
                )
        if not where.strip():
            raise PlayStoreClientError("where must not be empty")
        names = {table_id: f"`{project_id}.{dataset_id}.{table_id}`" for table_id in table_ids}
        # S608: BigQuery checks below that each text is one DELETE, and the count runs with
        # the read-only scope. The condition gets lines of its own, as it can end in a comment.
        condition = f"WHERE (\n{where}\n)"
        statements = {
            table: f"DELETE FROM {name} {condition}"  # noqa: S608
            for table, name in names.items()
        }
        scanned = sum(self._check_deletion(project_id, sql) for sql in statements.values())
        if scanned > max_bytes:
            raise PlayStoreClientError(
                f"The deletion would scan {scanned} bytes, more than max_bytes_billed. "
                "Nothing was deleted."
            )
        counts = self.execute_query(
            project_id,
            "\nUNION ALL\n".join(
                f"SELECT '{table}', COUNT(*), (SELECT COUNT(*) FROM {name}) FROM {name} {condition}"  # noqa: S608
                for table, name in names.items()
            ),
            max_results=MAX_DELETE_TABLES,
            max_bytes_billed=max_bytes,
        )
        if not counts.get("jobComplete"):
            raise PlayStoreClientError("Counting the rows took too long. Use fewer tables.")
        rows = {
            table: (int(matching), int(total))
            for table, matching, total in (
                [cell["v"] for cell in row["f"]] for row in counts.get("rows", [])
            )
        }
        tables = [
            {
                "table": table,
                "matching_rows": rows[table][0],
                "rows_in_table": rows[table][1],
                "statement": sql,
            }
            for table, sql in statements.items()
            if rows[table][0]
        ]
        return {
            "dataset": f"{project_id}.{dataset_id}",
            "matching_rows": sum(matching for matching, _ in rows.values()),
            "tables": tables,
            "bytes_scanned": scanned,
        }

    def _check_deletion(self, project_id: str, sql: str) -> int:
        """Have BigQuery check ``sql`` without running it; returns the bytes it would scan.

        Besides errors and missing permissions this finds a condition that smuggles in
        further statements: the text is then a script, not one DELETE.
        """
        configuration = {"dryRun": True, "query": {"query": sql, "useLegacySql": False}}
        request = (
            self._get_write_service()
            .jobs()
            .insert(projectId=project_id, body={"configuration": configuration})
        )
        job = _send(request, self._http_lock, "check the deletion", changes=False)
        statistics = job.get("statistics", {})
        if statistics.get("query", {}).get("statementType") != "DELETE":
            raise PlayStoreClientError("where is more than a condition. Nothing was deleted.")
        return int(statistics.get("totalBytesProcessed", 0))

    def run_deletion(self, project_id: str, plan: dict[str, Any], max_bytes: int) -> dict[str, Any]:
        """Run the statements of ``plan_deletion`` one by one, up to the first failure."""
        deleted: list[dict[str, Any]] = []
        for entry in plan["tables"]:
            try:
                count = self._delete(project_id, entry["statement"], max_bytes)
            except PlayStoreClientError as e:
                names = [table["table"] for table in plan["tables"]]
                return {
                    "error": f"{entry['table']}: {e}",
                    "deleted": deleted,
                    "not_tried": names[len(deleted) + 1 :],
                }
            deleted.append({"table": entry["table"], "deleted_rows": count})
        return {
            "success": True,
            "deleted_rows": sum(entry["deleted_rows"] for entry in deleted),
            "deleted": deleted,
        }

    def _delete(self, project_id: str, sql: str, max_bytes: int) -> int:
        service = self._get_write_service()
        job_id = f"play_store_mcp_{uuid.uuid4().hex}"
        body = {
            "jobReference": {"projectId": project_id, "jobId": job_id},
            "configuration": {
                "query": {
                    "query": sql,
                    "useLegacySql": False,
                    "maximumBytesBilled": str(max_bytes),
                }
            },
        }
        request = service.jobs().insert(projectId=project_id, body=body)
        job = _send(request, self._http_lock, "delete the rows", changes=True)
        location = job.get("jobReference", {}).get("location")
        deadline = time.monotonic() + DELETE_WAIT_SECONDS
        while time.monotonic() < deadline:
            request = service.jobs().getQueryResults(
                projectId=project_id,
                jobId=job_id,
                maxResults=0,
                timeoutMs=_POLL_MS,
                **({"location": location} if location else {}),
            )
            # A statement that fails deletes nothing; its reason comes as the answer here.
            result = _send(request, self._http_lock, f"finish the job {job_id}", changes=False)
            if result.get("jobComplete"):
                return int(result.get("numDmlAffectedRows", 0))
        raise PlayStoreClientError(
            f"The job {job_id} is still running, so the rows may still be deleted. Count them "
            "again later."
        )
