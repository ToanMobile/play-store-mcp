"""Firebase App Distribution: pre-release builds, testers and tester groups.

An app is named by its Firebase app ID, ``1:<project number>:android:<hash>``
(Firebase console > Project settings); the project number in it is the one the
testers and groups belong to. The service account needs the role Firebase App
Distribution Admin. Tester e-mail addresses are never logged.
"""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from googleapiclient.http import MediaFileUpload

from play_store_mcp.client import PlayStoreClientError, _pages_in_budget, confine_upload_path
from play_store_mcp.google_api import GoogleApiClient, page_size, segment
from play_store_mcp.text_safety import clean_json

APP_DISTRIBUTION_SCOPES = ["https://www.googleapis.com/auth/cloud-platform"]
MAX_EMAILS = 999  # per request, as Google documents
MAX_RELEASES_PER_DELETE = 100
MAX_LIST = 1000
_PAGE = 100
_MAX_PAGES = 50
# How long an upload is followed after the file arrived; Google keeps working on it.
UPLOAD_WAIT_SECONDS = 300.0
_POLL_SECONDS = 5.0

_OPERATION = re.compile(r"projects/\d+/apps/[^/\s]+/releases/[^/\s]+/operations/[^/\s]+")
_SAFE_SEGMENT = re.compile(r"[A-Za-z0-9:._~-]+")
_APP_ID = re.compile(r"1:(\d+):android:[0-9a-f]+")
_EMAIL = re.compile(r"[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+")
_ALIAS = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_BINARY_TYPES = {
    ".apk": "application/vnd.android.package-archive",
    ".aab": "application/octet-stream",
}


def app_name(app_id: str) -> str:
    """``projects/<number>/apps/<app id>`` for an Android Firebase app ID."""
    app_id = (app_id or "").strip()
    match = _APP_ID.fullmatch(app_id)
    if match is None:
        raise PlayStoreClientError(
            "app_id must be an Android Firebase app ID like 1:1234567890:android:0a1b2c3d4e5f "
            "(Firebase console > Project settings > Your apps)"
        )
    return f"projects/{match.group(1)}/apps/{app_id}"


def project_name(project_number: str) -> str:
    project_number = (project_number or "").strip()
    if not project_number.isdigit():
        raise PlayStoreClientError(
            "project_number is the Firebase project number, digits only (the part after "
            "'1:' in an app ID)"
        )
    return f"projects/{project_number}"


def release_name(app_id: str, release_id: str) -> str:
    return f"{app_name(app_id)}/releases/{segment(release_id, 'release_id')}"


def release_names(app_id: str, release_ids: list[str]) -> list[str]:
    """The resource names of 1 to 100 releases, each once."""
    names = list(dict.fromkeys(release_name(app_id, r) for r in release_ids))
    if not names or len(names) > MAX_RELEASES_PER_DELETE:
        raise PlayStoreClientError(
            f"Give 1 to {MAX_RELEASES_PER_DELETE} release IDs (appdist_list_releases)"
        )
    return names


def group_name(project_number: str, alias: str) -> str:
    alias = (alias or "").strip()
    if not _ALIAS.fullmatch(alias):
        raise PlayStoreClientError(
            "alias is the group ID: lowercase letters, digits and '-', up to 63 characters"
        )
    return f"{project_name(project_number)}/groups/{alias}"


def emails(values: list[str] | None, *, required: bool = True) -> list[str]:
    """The addresses, stripped, without repeats, checked for an e-mail's shape."""
    cleaned: list[str] = []
    for value in values or []:
        value = value.strip()
        if not _EMAIL.fullmatch(value):
            raise PlayStoreClientError(f"Not an e-mail address: {value[:80]!r}")
        if value.lower() not in (seen.lower() for seen in cleaned):
            cleaned.append(value)
    if required and not cleaned:
        raise PlayStoreClientError("Give at least one e-mail address")
    if len(cleaned) > MAX_EMAILS:
        raise PlayStoreClientError(f"At most {MAX_EMAILS} e-mail addresses per call")
    return cleaned


def aliases(values: list[str] | None) -> list[str]:
    result = []
    for value in values or []:
        value = value.strip()
        if not _ALIAS.fullmatch(value):
            raise PlayStoreClientError(f"Not a group alias: {value[:80]!r}")
        result.append(value)
    return list(dict.fromkeys(result))


def _release(release: dict[str, Any]) -> dict[str, Any]:
    """A release as Google sent it, with its short ID; the download link is left out."""
    result = {key: value for key, value in release.items() if key != "binaryDownloadUri"}
    result["release_id"] = str(release.get("name", "")).rsplit("/", 1)[-1]
    return clean_json(result)  # type: ignore[no-any-return]


class AppDistributionClient(GoogleApiClient):
    """Firebase App Distribution API v1."""

    API_NAME = "firebaseappdistribution"
    API_VERSION = "v1"
    SCOPES = APP_DISTRIBUTION_SCOPES
    LABEL = "Firebase App Distribution API"

    def _list(self, method: Any, key: str, what: str, max_results: int, **params: Any) -> Any:
        limit = page_size(max_results, MAX_LIST)
        found: list[dict[str, Any]] = []
        token = None
        for _ in _pages_in_budget(_MAX_PAGES):
            answer = self._call(
                method(
                    pageSize=min(_PAGE, limit - len(found)),
                    **params,
                    **({"pageToken": token} if token else {}),
                ),
                what,
            )
            found.extend(answer.get(key, []))
            token = answer.get("nextPageToken")
            if not token or len(found) >= limit:
                break
        return found[:limit], bool(token) or len(found) > limit

    # -- releases -------------------------------------------------------------

    def list_releases(self, app_id: str, max_results: int) -> dict[str, Any]:
        releases = self._get_service().projects().apps().releases()
        found, truncated = self._list(
            releases.list, "releases", "list the releases", max_results, parent=app_name(app_id)
        )
        return {"releases": [_release(r) for r in found], "truncated": truncated}

    def upload(self, app_id: str, file_path: str) -> dict[str, Any]:
        """Upload an APK or AAB and follow Google's processing of it for a while."""
        parent = app_name(app_id)
        path = Path(confine_upload_path(str(Path(file_path).expanduser())))
        mimetype = _BINARY_TYPES.get(path.suffix.lower())
        if mimetype is None:
            raise PlayStoreClientError("file_path must be an .apk or .aab file")
        if not path.is_file():
            raise PlayStoreClientError(f"There is no file at {file_path[:300]}")
        request = (
            self._get_service()
            .media()
            .upload(app=parent, media_body=MediaFileUpload(str(path), mimetype=mimetype))
        )
        # Firebase names the release file after this header. A header carries only
        # Latin-1 without line breaks; another name is left to Firebase.
        if path.name.isascii() and path.name.isprintable():
            request.headers["X-Goog-Upload-File-Name"] = path.name
        operation = self._upload(request, "upload the build")
        return self._follow(operation)

    def _follow(self, operation: dict[str, Any], *, wait: bool = True) -> dict[str, Any]:
        operations = self._get_service().projects().apps().releases().operations()
        deadline = time.monotonic() + (UPLOAD_WAIT_SECONDS if wait else 0)
        while not operation.get("done"):
            name = operation.get("name")
            if not isinstance(name, str) or not name or time.monotonic() >= deadline:
                return {
                    "done": False,
                    "operation": name,
                    "note": (
                        "Google is still processing the build. Check it with "
                        "appdist_get_upload_status, or find it in appdist_list_releases."
                    ),
                }
            time.sleep(_POLL_SECONDS)
            try:
                operation = self._call(operations.get(name=name), "follow the upload")
            except PlayStoreClientError as e:
                # The build reached Google; only following it failed.
                return {
                    "done": False,
                    "operation": name,
                    "error": str(e),
                    "note": (
                        "The build was uploaded, but its processing could not be followed. "
                        "Check it with appdist_get_upload_status; do not upload it again."
                    ),
                }
        if "error" in operation:
            error = operation["error"]
            raise PlayStoreClientError(
                f"Google refused the build: {clean_json(error.get('message', error))}"
            )
        response = operation.get("response", {})
        release = response.get("release")
        return {
            "done": True,
            "result": response.get("result"),
            "release": _release(release)
            if isinstance(release, dict) and release.get("name")
            else None,
        }

    def upload_status(self, operation: str) -> dict[str, Any]:
        """The state of an upload operation, without waiting."""
        operation = (operation or "").strip()
        parts = operation.split("/")
        if not _OPERATION.fullmatch(operation) or not all(
            _SAFE_SEGMENT.fullmatch(part) and part not in (".", "..") for part in parts
        ):
            raise PlayStoreClientError(
                "operation must be the name appdist_upload_release returned, "
                "projects/<number>/apps/<app id>/releases/<id>/operations/<id>"
            )
        request = self._get_service().projects().apps().releases().operations().get(name=operation)
        answer = self._call(request, "read the upload")
        return self._follow(answer, wait=False)

    def set_notes(self, app_id: str, release_id: str, text: str) -> dict[str, Any]:
        name = release_name(app_id, release_id)
        request = (
            self._get_service()
            .projects()
            .apps()
            .releases()
            .patch(
                name=name,
                updateMask="release_notes.text",
                body={"name": name, "releaseNotes": {"text": text}},
            )
        )
        return _release(self._call(request, "change the release notes", changes=True))

    def distribute(
        self, app_id: str, release_id: str, tester_emails: list[str], group_aliases: list[str]
    ) -> None:
        if not tester_emails and not group_aliases:
            raise PlayStoreClientError("Give tester_emails, group_aliases or both")
        request = (
            self._get_service()
            .projects()
            .apps()
            .releases()
            .distribute(
                name=release_name(app_id, release_id),
                body={"testerEmails": tester_emails, "groupAliases": group_aliases},
            )
        )
        self._call(request, "distribute the release", changes=True)

    def delete_releases(self, app_id: str, release_ids: list[str]) -> None:
        names = release_names(app_id, release_ids)
        request = (
            self._get_service()
            .projects()
            .apps()
            .releases()
            .batchDelete(parent=app_name(app_id), body={"names": names})
        )
        self._call(request, "delete the releases", changes=True)

    def get_release(self, app_id: str, release_id: str) -> dict[str, Any]:
        request = (
            self._get_service()
            .projects()
            .apps()
            .releases()
            .get(name=release_name(app_id, release_id))
        )
        return _release(self._call(request, "read the release"))

    def list_feedback(self, app_id: str, release_id: str, max_results: int) -> dict[str, Any]:
        reports = self._get_service().projects().apps().releases().feedbackReports()
        found, truncated = self._list(
            reports.list,
            "feedbackReports",
            "list the feedback",
            max_results,
            parent=release_name(app_id, release_id),
        )
        return {"feedback": clean_json(found), "truncated": truncated}

    # -- testers and groups ---------------------------------------------------

    def list_testers(self, project_number: str, max_results: int) -> dict[str, Any]:
        testers = self._get_service().projects().testers()
        found, truncated = self._list(
            testers.list,
            "testers",
            "list the testers",
            max_results,
            parent=project_name(project_number),
        )
        return {"testers": clean_json(found), "truncated": truncated}

    def add_testers(self, project_number: str, addresses: list[str]) -> dict[str, Any]:
        request = (
            self._get_service()
            .projects()
            .testers()
            .batchAdd(project=project_name(project_number), body={"emails": addresses})
        )
        answer = self._call(request, "add the testers", changes=True)
        return {"testers": clean_json(answer.get("testers", []))}

    def remove_testers(self, project_number: str, addresses: list[str]) -> dict[str, Any]:
        request = (
            self._get_service()
            .projects()
            .testers()
            .batchRemove(project=project_name(project_number), body={"emails": addresses})
        )
        answer = self._call(request, "remove the testers", changes=True)
        return {"removed": clean_json(answer.get("emails", []))}

    def list_groups(self, project_number: str, max_results: int) -> dict[str, Any]:
        groups = self._get_service().projects().groups()
        found, truncated = self._list(
            groups.list,
            "groups",
            "list the groups",
            max_results,
            parent=project_name(project_number),
        )
        return {"groups": clean_json(found), "truncated": truncated}

    def get_group(self, project_number: str, alias: str) -> dict[str, Any]:
        request = (
            self._get_service().projects().groups().get(name=group_name(project_number, alias))
        )
        return clean_json(self._call(request, "read the group"))  # type: ignore[no-any-return]

    def create_group(self, project_number: str, alias: str, display_name: str) -> dict[str, Any]:
        if not display_name.strip():
            raise PlayStoreClientError("display_name must not be empty")
        name = group_name(project_number, alias)
        request = (
            self._get_service()
            .projects()
            .groups()
            .create(
                parent=project_name(project_number),
                groupId=name.rsplit("/", 1)[-1],
                body={"displayName": display_name.strip()},
            )
        )
        return clean_json(self._call(request, "create the group", changes=True))  # type: ignore[no-any-return]

    def delete_group(self, project_number: str, alias: str) -> None:
        request = (
            self._get_service().projects().groups().delete(name=group_name(project_number, alias))
        )
        self._call(request, "delete the group", changes=True)

    def join_group(
        self, project_number: str, alias: str, addresses: list[str], *, create_missing: bool
    ) -> None:
        request = (
            self._get_service()
            .projects()
            .groups()
            .batchJoin(
                group=group_name(project_number, alias),
                body={"emails": addresses, "createMissingTesters": create_missing},
            )
        )
        self._call(request, "add the testers to the group", changes=True)

    def leave_group(self, project_number: str, alias: str, addresses: list[str]) -> None:
        request = (
            self._get_service()
            .projects()
            .groups()
            .batchLeave(group=group_name(project_number, alias), body={"emails": addresses})
        )
        self._call(request, "remove the testers from the group", changes=True)
