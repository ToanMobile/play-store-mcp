"""validate_only: Google checks a release that is then discarded."""

from __future__ import annotations

from typing import Any

import pytest

from play_store_mcp import server
from tests.test_write_tools import EDIT, _call, _error, api  # noqa: F401 - fixture

VALIDATE = ("POST", f"{EDIT}:validate")
RELEASE = {"versionCodes": ["7"], "status": "inProgress", "userFraction": 0.1}
TOOLS: list[tuple[str, dict[str, Any], str]] = [
    ("deploy_app", {"track": "beta"}, "beta"),
    ("deploy_app_multilang", {"track": "beta", "release_notes": {"en-US": "New"}}, "beta"),
    ("promote_release", {"from_track": "beta", "to_track": "production", "version_code": 7}, ""),
    ("update_rollout", {"track": "beta", "version_code": 7, "rollout_percentage": 50.0}, "beta"),
]


@pytest.fixture
def release(api, tmp_path, monkeypatch):  # noqa: F811
    """An app with version 7 on beta, and a file to upload."""
    bundle = tmp_path / "app.aab"
    bundle.write_bytes(b"bundle")
    track = {"track": "beta", "releases": [RELEASE]}
    api.answers |= {
        ("GET", f"{EDIT}/tracks/beta"): track,
        ("PUT", f"{EDIT}/tracks/beta"): track,
        ("PUT", f"{EDIT}/tracks/production"): track,
        VALIDATE: {"id": "e1"},
    }
    client = server.get_client_from_context()
    execute = client._execute

    def without_upload(request: Any, *, upload: bool = False, **kwargs: Any) -> Any:
        return {"versionCode": 7} if upload else execute(request, **kwargs)

    monkeypatch.setattr(client, "_execute", without_upload)
    api.file = {"file_path": str(bundle)}
    return api


def _arguments(release: Any, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return arguments | (release.file if tool.startswith("deploy") else {})


@pytest.mark.parametrize(("tool", "arguments", "track"), TOOLS)
async def test_validation_publishes_nothing(release, tool, arguments, track):
    result = await _call(tool, **_arguments(release, tool, arguments), validate_only=True)
    assert result["success"] is True
    assert result["validated_only"] is True
    assert result["edit_id"] is None
    assert result["track"] == (track or "production")
    assert "nothing was published" in result["message"]
    assert release.commits == 0
    changed = [r[:2] for r in release.sent if r[0] != "GET"]
    assert [r[0] for r in changed] == ["POST", "PUT", "POST", "DELETE"]
    assert changed[-2:] == [VALIDATE, ("DELETE", EDIT)]


@pytest.mark.parametrize(("tool", "arguments", "track"), TOOLS)
async def test_without_it_the_release_is_committed(release, tool, arguments, track):
    result = await _call(tool, **_arguments(release, tool, arguments))
    assert (result["success"], result["validated_only"], result["edit_id"]) == (True, False, "e1")
    assert result["track"] == (track or "production")
    assert release.commits == 1
    assert release.count(*VALIDATE) == 0


@pytest.mark.parametrize(
    ("answer", "message"), [(_error(400), "refused 400"), (TimeoutError("timed out"), "timed out")]
)
async def test_a_failed_validation_is_a_plain_failure(release, answer, message):
    release.answers[VALIDATE] = answer
    result = await _call("update_rollout", **TOOLS[3][1], validate_only=True)
    assert result["success"] is False
    assert message in result["message"]
    assert "may have been applied" not in result["message"]
    assert release.commits == 0
    assert release.count("DELETE", EDIT) == 1


async def test_read_only_mode_blocks_validation_too(release, monkeypatch):
    """It creates an edit and can upload a file."""
    monkeypatch.setattr(server, "READ_ONLY", True)
    result = await _call("update_rollout", **TOOLS[3][1], validate_only=True)
    assert "read-only" in result["error"]
    assert release.sent == []
