"""Call any GET method of the two Play APIs by its discovery name.

An escape hatch for fields and methods no dedicated tool covers. The method is
looked up in the discovery document bundled with google-api-python-client, so
only documented GET methods can run: anything else (a write, a media download,
an unknown name or parameter) is refused before a request is built.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol

from googleapiclient.discovery import key2param
from googleapiclient.discovery_cache import get_static_doc
from googleapiclient.errors import HttpError

from play_store_mcp.client import _NETWORK_ERRORS, _validate_package_name
from play_store_mcp.errors import PlayStoreClientError
from play_store_mcp.text_safety import UNTRUSTED_CONTENT_NOTE, clean_json

APIS = {
    "publisher": ("androidpublisher", "v3"),
    "reporting": ("playdeveloperreporting", "v1beta1"),
}
MAX_RESPONSE_CHARS = 100_000
# ValueError: an undecodable response body.
_CALL_ERRORS: tuple[type[Exception], ...] = (ValueError, *_NETWORK_ERRORS)
_UNSAFE_PATH_RE = re.compile(r"[?#%\\\x00-\x20\x7f]")


class _ApiClient(Protocol):
    def _get_service(self) -> Any: ...
    def _execute(self, request: Any) -> Any: ...


@dataclass(frozen=True)
class GetMethod:
    """A GET method of a discovery document."""

    path: tuple[str, ...]
    parameters: dict[str, dict[str, Any]]

    @property
    def needs_edit(self) -> bool:
        return "editId" in self.parameters


@lru_cache(maxsize=len(APIS))
def _document(api: str) -> dict[str, Any]:
    name, version = APIS[api]
    content = get_static_doc(name, version)
    if content is None:
        raise PlayStoreClientError(f"No bundled discovery document for {name} {version}")
    document: dict[str, Any] = json.loads(content)
    return document


def list_get_methods(api: str) -> list[str]:
    """Dotted names of every method ``play_api_get`` can call."""

    def _walk(node: dict[str, Any], prefix: tuple[str, ...]) -> list[str]:
        names = [
            ".".join((*prefix, name))
            for name, spec in node.get("methods", {}).items()
            if spec.get("httpMethod") == "GET" and not spec.get("supportsMediaDownload")
        ]
        for name, child in node.get("resources", {}).items():
            names.extend(_walk(child, (*prefix, name)))
        return names

    return sorted(_walk(_document(api), ()))


def resolve(api: str, method: str) -> GetMethod:
    """The GET method ``method`` names, or PlayStoreClientError saying why not."""
    if api not in APIS:
        raise PlayStoreClientError(f"api must be one of {', '.join(APIS)}, got {api[:40]!r}")
    path = tuple(method.strip().split("."))
    node = _document(api)
    for name in path[:-1]:
        node = node.get("resources", {}).get(name, {})
    spec = node.get("methods", {}).get(path[-1])
    if spec is None:
        root = path[0]
        similar = [name for name in list_get_methods(api) if name.split(".")[0] == root]
        hint = similar or sorted({name.split(".")[0] for name in list_get_methods(api)})
        raise PlayStoreClientError(
            f"Unknown {api} method {method[:120]!r}. Available: {', '.join(hint)}"
        )
    if spec.get("httpMethod") != "GET":
        raise PlayStoreClientError(
            f"{method} is a {spec.get('httpMethod')} method; play_api_get only runs GET methods."
        )
    if spec.get("supportsMediaDownload"):
        raise PlayStoreClientError(f"{method} downloads a file; use the dedicated download tool.")
    return GetMethod(path=path, parameters=spec.get("parameters", {}))


def _check_path_value(name: str, spec: dict[str, Any], value: Any) -> None:
    """Refuse a path parameter that could point the request somewhere else."""
    if isinstance(value, bool) or not isinstance(value, str | int):
        raise PlayStoreClientError(f"{name} must be a string or a whole number")
    text = str(value)
    segments = text.split("/")
    if (
        _UNSAFE_PATH_RE.search(text)
        or any(segment in {"", ".", ".."} for segment in segments)
        # Only the "apps/<package>/..." style parameters contain slashes.
        or (len(segments) > 1 and not spec.get("pattern"))
    ):
        raise PlayStoreClientError(f"Invalid value for {name}: {text[:120]!r}")


def check_params(method: GetMethod, params: dict[str, Any]) -> None:
    """Validate ``params`` against the discovery document (``fields`` is also allowed)."""
    known = method.parameters
    unknown = sorted(set(params) - set(known) - {"fields"})
    if unknown:
        raise PlayStoreClientError(
            f"Unknown parameter(s) {', '.join(unknown)[:200]}. "
            f"Allowed: {', '.join(sorted([*known, 'fields']))}"
        )
    missing = [
        name
        for name, spec in known.items()
        if spec.get("required") and params.get(name) is None and name != "editId"
    ]
    if missing:
        raise PlayStoreClientError(f"Missing required parameter(s): {', '.join(missing)}")
    for name, value in params.items():
        if known.get(name, {}).get("location") == "path" and value is not None:
            _check_path_value(name, known[name], value)
    if params.get("packageName") is not None:
        _validate_package_name(str(params["packageName"]))


def _build_request(client: _ApiClient, method: GetMethod, params: dict[str, Any]) -> Any:
    resource = client._get_service()
    for name in method.path[:-1]:
        resource = getattr(resource, name)()
    kwargs = {key2param(name): value for name, value in params.items() if value is not None}
    try:
        request = getattr(resource, method.path[-1])(**kwargs)
    except (TypeError, ValueError) as e:
        # googleapiclient's own type / pattern / enum checks.
        raise PlayStoreClientError(f"Invalid parameters: {e}") from e
    if request.method != "GET":
        raise PlayStoreClientError(f"Refusing to send a {request.method} request")
    return request


def _shape_response(name: str, response: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"method": name}
    if name.startswith("reviews."):
        result["untrusted_content_note"] = UNTRUSTED_CONTENT_NOTE
    response = clean_json(response)
    text = json.dumps(response, ensure_ascii=False)
    if len(text) <= MAX_RESPONSE_CHARS:
        return {**result, "truncated": False, "response": response}
    return {
        **result,
        "truncated": True,
        "response_chars": len(text),
        "note": (
            f"Response cut to its first {MAX_RESPONSE_CHARS} characters (not valid JSON). Ask "
            "for less with params.fields (a Google field mask) or a smaller page size."
        ),
        "response_text": text[:MAX_RESPONSE_CHARS],
    }


def call(client: Any, api: str, name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run one GET method.

    ``edits.*`` reads need an edit. Without an ``editId`` a temporary one is
    created and always deleted; it is never committed, so nothing is published.
    """
    name = name.strip()
    method = resolve(api, name)
    check_params(method, params)
    temporary_edit: str | None = None
    try:
        if method.needs_edit and params.get("editId") is None:
            # Let googleapiclient check the other values before an edit exists.
            _build_request(client, method, {**params, "editId": "0"})
            temporary_edit = client._create_edit(params["packageName"])
            params = {**params, "editId": temporary_edit}
        response = client._execute(_build_request(client, method, params))
    except HttpError as e:
        raise PlayStoreClientError(f"{name} failed: HTTP {e.resp.status}: {e.reason}") from e
    except _CALL_ERRORS as e:
        raise PlayStoreClientError(f"{name} failed: {type(e).__name__}: {e}") from e
    finally:
        if temporary_edit is not None:
            client._delete_edit(params["packageName"], temporary_edit)
    return _shape_response(name, response)
