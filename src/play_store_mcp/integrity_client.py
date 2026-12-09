"""Play Integrity API: decode the verdicts an app sent, and set device recall bits.

The Cloud project of the service account must be the one linked to the app in Play
Console (App integrity > Play Integrity API), with the Play Integrity API enabled.
Integrity tokens are never logged and never returned.
"""

from __future__ import annotations

from typing import Any

from play_store_mcp.client import PlayStoreClientError, _validate_package_name
from play_store_mcp.google_api import GoogleApiClient
from play_store_mcp.text_safety import clean_json

INTEGRITY_SCOPES = ["https://www.googleapis.com/auth/playintegrity"]
# Standard tokens are a few kB; this only keeps a pasted file out of the request.
MAX_TOKEN_LENGTH = 64_000


def _token(value: str) -> str:
    value = (value or "").strip()
    if not value or len(value) > MAX_TOKEN_LENGTH or any(c.isspace() for c in value):
        raise PlayStoreClientError(
            "integrity_token must be the token the app received, without spaces or line breaks"
        )
    return value


def _package(package_name: str) -> str:
    package_name = (package_name or "").strip()
    _validate_package_name(package_name)
    return package_name


def check_request(package_name: str, integrity_token: str) -> None:
    """Refuse a package or token that could not be sent."""
    _package(package_name)
    _token(integrity_token)


class IntegrityClient(GoogleApiClient):
    """Server-side calls of the Play Integrity API."""

    API_NAME = "playintegrity"
    API_VERSION = "v1"
    SCOPES = INTEGRITY_SCOPES
    LABEL = "Play Integrity API"

    def decode(
        self, package_name: str, integrity_token: str, *, pc: bool = False
    ) -> dict[str, Any]:
        """The verdicts in a token from an Android device, or from Google Play Games for PC."""
        v1 = self._get_service().v1()
        method = v1.decodePcIntegrityToken if pc else v1.decodeIntegrityToken
        request = method(
            packageName=_package(package_name), body={"integrityToken": _token(integrity_token)}
        )
        answer = self._call(request, "decode the integrity token")
        payload: dict[str, Any] = clean_json(answer.get("tokenPayloadExternal", {}))
        return payload

    def write_recall(
        self, package_name: str, integrity_token: str, bits: tuple[bool, bool, bool]
    ) -> None:
        """Store three bits for the device the token came from."""
        first, second, third = bits
        request = (
            self._get_service()
            .deviceRecall()
            .write(
                packageName=_package(package_name),
                body={
                    "integrityToken": _token(integrity_token),
                    "newValues": {"bitFirst": first, "bitSecond": second, "bitThird": third},
                },
            )
        )
        self._call(request, "write the device recall bits", changes=True)
