"""Firebase Remote Config API client: read, change and roll back the client template.

The API has no method to change one value: an update replaces the whole template. So
each change starts from the current template, keeps everything else as Google sent
it, and is refused by Google (``If-Match``) if somebody published in between.

googleapiclient has no bundled description of this API and drops the ETag header,
so the requests are built here, after Google's v1 discovery document.
"""

from __future__ import annotations

import copy
import json
import os
import threading
from typing import Any, Literal, NamedTuple
from urllib.parse import urlencode

import google_auth_httplib2
import structlog
from googleapiclient.http import HttpRequest
from pydantic import BaseModel, ConfigDict, Field

from play_store_mcp.client import (
    DEFAULT_HTTP_TIMEOUT,
    HTTP_TIMEOUT_ENV,
    MalformedAnswerError,
    PlayStoreClientError,
    _new_http,
    _path_id,
    _send,
    _timeout_from_env,
)
from play_store_mcp.credentials import load_service_account_credentials
from play_store_mcp.text_safety import clean_json

logger = structlog.get_logger(__name__)

REMOTE_CONFIG_SCOPES = ["https://www.googleapis.com/auth/firebase.remoteconfig"]
_ROOT = "https://firebaseremoteconfig.googleapis.com/v1/projects"
MAX_VERSIONS = 300


class ParameterChange(BaseModel):
    """A new value for one parameter."""

    model_config = ConfigDict(extra="forbid")

    key: str = Field(
        ..., pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,255}$", description="Name of the parameter"
    )
    value: str = Field(..., description='Always text, e.g. "true" or "1767225600000"')
    condition: str | None = Field(
        None, description="Change the value for this condition, not the default value"
    )
    value_type: Literal["STRING", "BOOLEAN", "NUMBER", "JSON"] | None = Field(
        None, description="Only for a new parameter (default: STRING)"
    )


class Template(NamedTuple):
    """A template as Google sent it, and the ETag that stands for this state."""

    etag: str
    content: dict[str, Any]


def parameters(template: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """All parameters by key, those in groups too. The values are those of ``template``."""
    found = dict(template.get("parameters", {}))
    for group in template.get("parameterGroups", {}).values():
        found |= group.get("parameters", {})
    return found


def _value(parameter: dict[str, Any] | None, condition: str | None) -> Any:
    """The plain value, else the object that stands for it (in-app default, rollout, ...)."""
    if parameter is None:
        return None
    if condition is None:
        value = parameter.get("defaultValue")
    else:
        value = parameter.get("conditionalValues", {}).get(condition)
    return value.get("value", value) if value else None


def changed_template(
    template: dict[str, Any], changes: list[ParameterChange]
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A copy of ``template`` with ``changes``, and what changes from which value to which."""
    if not changes:
        raise PlayStoreClientError("There is nothing to change")
    if len({(change.key, change.condition) for change in changes}) != len(changes):
        raise PlayStoreClientError("A parameter is given twice")
    before = parameters(template)
    result = copy.deepcopy(template)
    conditions = [condition["name"] for condition in result.get("conditions", [])]
    summary = []
    for change in changes:
        if change.condition is not None and change.condition not in conditions:
            known = ", ".join(conditions) or "none"
            raise PlayStoreClientError(
                f"There is no condition {change.condition[:80]!r}. Conditions: {known}"
            )
        old = before.get(change.key)
        parameter = parameters(result).get(change.key)
        if parameter is None:
            parameter = {"valueType": change.value_type or "STRING"}
            result.setdefault("parameters", {})[change.key] = parameter
        elif old is not None and change.value_type not in (None, old.get("valueType", "STRING")):
            raise PlayStoreClientError(
                f"{change.key} has the type {old.get('valueType', 'STRING')}, which stays as it is"
            )
        if change.condition is None:
            parameter["defaultValue"] = {"value": change.value}
        else:
            parameter.setdefault("conditionalValues", {})[change.condition] = {
                "value": change.value
            }
        entry = {
            "key": change.key,
            "condition": change.condition,
            "before": _value(old, change.condition),
            "after": change.value,
        }
        summary.append(entry | ({"new_parameter": True} if old is None else {}))
    if all(entry["before"] == entry["after"] for entry in summary):
        raise PlayStoreClientError("All parameters already have these values")
    return result, summary


def differences(current: dict[str, Any], target: dict[str, Any]) -> dict[str, Any]:
    """What publishing ``target`` would change."""
    before, after = parameters(current), parameters(target)
    return {
        "parameters": [
            {"key": key, "before": before.get(key), "after": after.get(key)}
            for key in sorted(before.keys() | after.keys())
            if before.get(key) != after.get(key)
        ],
        "conditions_change": current.get("conditions", []) != target.get("conditions", []),
    }


class RemoteConfigClient:
    """Client for the Remote Config template that apps fetch."""

    def __init__(
        self,
        credentials_path: str | None = None,
        credentials_json: str | dict[str, Any] | None = None,
    ) -> None:
        self._credentials_path = credentials_path or os.environ.get(
            "GOOGLE_APPLICATION_CREDENTIALS"
        )
        self._credentials_json = credentials_json or os.environ.get("GOOGLE_PLAY_STORE_CREDENTIALS")
        self._http: Any = None
        self._lock = threading.Lock()  # httplib2 is not thread-safe

    def _transport(self) -> Any:
        if self._http is None:
            credentials = load_service_account_credentials(
                credentials_json=self._credentials_json,
                credentials_path=self._credentials_path,
                scopes=REMOTE_CONFIG_SCOPES,
                api_label="Firebase Remote Config API",
            )
            timeout = _timeout_from_env(HTTP_TIMEOUT_ENV, DEFAULT_HTTP_TIMEOUT)
            self._http = google_auth_httplib2.AuthorizedHttp(credentials, http=_new_http(timeout))
        return self._http

    def _call(
        self,
        method: str,
        project_id: str,
        what: str,
        *,
        suffix: str = "",
        query: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        etag: str | None = None,
        changes: bool = False,
    ) -> Template:
        """Send one request; the answer comes with its ETag ("" if it has none)."""

        def parse(response: Any, content: bytes) -> Template:
            try:
                answer = json.loads(content)
            except ValueError as e:
                raise MalformedAnswerError("malformed answer, not JSON") from e
            if not isinstance(answer, dict):
                raise MalformedAnswerError("malformed answer, not an object")
            return Template(response.get("etag", ""), answer)

        headers = {"accept": "application/json", "user-agent": "play-store-mcp"}
        if body is not None:
            headers["content-type"] = "application/json; charset=utf-8"
        if etag is not None:
            headers["If-Match"] = etag
        uri = f"{_ROOT}/{_path_id(project_id, 'project_id')}/remoteConfig{suffix}"
        request = HttpRequest(
            self._transport(),
            parse,
            uri + (f"?{urlencode(query)}" if query else ""),
            method=method,
            body=None if body is None else json.dumps(body),
            headers=headers,
        )
        answer: Template = _send(request, self._lock, what, changes=changes)
        return answer

    def get(self, project_id: str, version: int | None = None) -> Template:
        """The published template, or an older version of it."""
        query = None if version is None else {"versionNumber": version}
        return self._call("GET", project_id, "read the Remote Config", query=query)

    def list_versions(self, project_id: str, limit: int) -> dict[str, Any]:
        """The newest published versions: number, time, author and description."""
        if not 1 <= limit <= MAX_VERSIONS:
            raise PlayStoreClientError(f"max_results must be between 1 and {MAX_VERSIONS}")
        answer = self._call(
            "GET",
            project_id,
            "list the Remote Config versions",
            suffix=":listVersions",
            query={"pageSize": limit},
        ).content
        versions = answer.get("versions", [])[:limit]
        return {
            "versions": clean_json(versions),
            "truncated": bool(answer.get("nextPageToken")),
        }

    def publish(
        self,
        project_id: str,
        template: Template,
        description: str | None = None,
        *,
        validate_only: bool = False,
    ) -> dict[str, Any]:
        """Replace the template whose ETag ``template`` has; returns the new version."""
        if not template.etag:
            raise PlayStoreClientError("Google sent no ETag, so a safe update is not possible")
        # Google fills in the version, all but its description.
        body = {name: value for name, value in template.content.items() if name != "version"}
        if description is not None:
            body["version"] = {"description": description}
        answer = self._call(
            "PUT",
            project_id,
            "check the new Remote Config" if validate_only else "publish the Remote Config",
            query={"validateOnly": "true"} if validate_only else None,
            body=body,
            etag=template.etag,
            changes=not validate_only,
        )
        version: dict[str, Any] = clean_json(answer.content.get("version", {}))
        return version

    def rollback(self, project_id: str, version: int) -> dict[str, Any]:
        """Publish the content of an older version again; returns the new version."""
        answer = self._call(
            "POST",
            project_id,
            "roll back the Remote Config",
            suffix=":rollback",
            body={"versionNumber": str(version)},
            changes=True,
        )
        new_version: dict[str, Any] = clean_json(answer.content.get("version", {}))
        return new_version
