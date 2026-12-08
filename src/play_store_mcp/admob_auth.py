"""AdMob sign-in: ``play-store-mcp admob-login`` and the token file it writes.

The AdMob API documents only a user's OAuth consent, not service accounts, so it
cannot share the credentials of the other clients. The sign-in is Google's flow
for desktop apps (browser, loopback redirect, PKCE). It asks for read access, and for
write access only with ``--allow-writes``.

The token file holds a refresh token and the OAuth client's id and secret. It is
created with mode 0600. Nothing here prints or logs any of its content.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import webbrowser
from pathlib import Path
from typing import Any, cast

import requests
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow, WSGITimeoutError
from oauthlib.oauth2 import OAuth2Error
from requests.adapters import HTTPAdapter

from play_store_mcp.errors import PlayStoreClientError

ADMOB_SCOPES = ["https://www.googleapis.com/auth/admob.readonly"]
# From the reference pages of the v1beta methods; the discovery document omits it.
ADMOB_WRITE_SCOPE = "https://www.googleapis.com/auth/admob.monetization"
SIGN_IN_FILE_ENV = "PLAY_STORE_MCP_ADMOB_TOKEN_FILE"
LOGIN_COMMAND = "play-store-mcp admob-login CLIENT_FILE"
LOGIN_TIMEOUT_S = 300
REQUEST_TIMEOUT_S = 30
# The client file names these itself; another address would receive the secrets.
_GOOGLE_ENDPOINTS = {
    "auth_uri": {
        "https://accounts.google.com/o/oauth2/auth",
        "https://accounts.google.com/o/oauth2/v2/auth",
    },
    "token_uri": {"https://oauth2.googleapis.com/token"},
}
_TOKEN_FIELDS = ("refresh_token", "client_id", "client_secret")


def token_path() -> Path:
    """The configured token file, else the one in $XDG_CONFIG_HOME (or ~/.config)."""
    configured = os.environ.get(SIGN_IN_FILE_ENV, "").strip()
    if configured:
        return Path(configured).expanduser()
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", "").strip())
    # The XDG specification: ignore a relative path. It could lie in a repository.
    base = config_home if config_home.is_absolute() else Path.home() / ".config"
    return base / "play-store-mcp" / "admob-token.json"


def file_version() -> tuple[int, int] | None:
    """Changes whenever the token file is written; None if there is none to see."""
    try:
        status = token_path().stat()
    except OSError:
        return None
    return status.st_ino, status.st_mtime_ns


def _read_object(path: Path, what: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError) as e:
        # Only the kind of failure: the text of a JSON error can quote the file.
        raise PlayStoreClientError(f"Cannot read the {what} {path}: {type(e).__name__}") from None
    if not isinstance(data, dict):
        raise PlayStoreClientError(f"The {what} {path} is not a JSON object")
    return data


def is_configured() -> bool:
    """Whether AdMob was set up: a token file exists, or one is named explicitly."""
    return bool(os.environ.get(SIGN_IN_FILE_ENV, "").strip()) or file_version() is not None


def _scopes(*, writes: bool) -> list[str]:
    return [*ADMOB_SCOPES, ADMOB_WRITE_SCOPE] if writes else list(ADMOB_SCOPES)


def _read_sign_in() -> dict[str, Any]:
    """The checked content of the token file."""
    path = token_path()
    try:
        path.stat()
    except FileNotFoundError:
        raise PlayStoreClientError(
            f"AdMob is not set up: run '{LOGIN_COMMAND}' once on this machine. It needs an OAuth "
            "client of type 'Desktop app'; a service account does not work."
        ) from None
    except OSError:
        pass  # reading it gives the same failure, which names the file
    info = _read_object(path, "AdMob token file")
    if not all(isinstance(info.get(name), str) and info[name] for name in _TOKEN_FIELDS):
        raise PlayStoreClientError(
            f"The AdMob token file {path} is incomplete. Run '{LOGIN_COMMAND}' again."
        )
    return info


def _includes_writes(info: dict[str, Any]) -> bool:
    # A file from before write access existed has no scopes: it can only read.
    scopes = info.get("scopes")
    return isinstance(scopes, list) and ADMOB_WRITE_SCOPE in scopes


def allows_writes() -> bool:
    """Whether the stored sign-in includes write access."""
    return _includes_writes(_read_sign_in())


def load_credentials() -> Credentials:
    """The stored sign-in. Its access token is fetched with the first request."""
    info = _read_sign_in()
    return cast(
        "Credentials",
        Credentials.from_authorized_user_info(
            {name: info[name] for name in _TOKEN_FIELDS},
            scopes=_scopes(writes=_includes_writes(info)),
        ),
    )


def _client_config(path: Path) -> dict[str, Any]:
    """The OAuth client file from Google Cloud, checked before it is used."""
    data = _read_object(path, "OAuth client file")
    client = data.get("installed")
    if not isinstance(client, dict):
        kind = "a service account key" if data.get("type") == "service_account" else "another type"
        kind = "a web application" if "web" in data else kind
        raise PlayStoreClientError(
            f"{path} is for {kind}. Create an OAuth client of type 'Desktop app' in Google Cloud "
            "and download its JSON file."
        )
    for name in ("client_id", "client_secret"):
        if not isinstance(client.get(name), str) or not client[name]:
            raise PlayStoreClientError(f"{path} has no {name}")
    for name, allowed in _GOOGLE_ENDPOINTS.items():
        if not isinstance(client.get(name), str) or client[name] not in allowed:
            raise PlayStoreClientError(f"{path} does not name Google's address as {name}")
    return {"installed": client}


def _save(credentials: Credentials, scopes: list[str]) -> Path:
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fields: dict[str, Any] = {name: getattr(credentials, name) for name in _TOKEN_FIELDS}
    content = json.dumps(fields | {"scopes": scopes})
    handle, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)  # mode 0600
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(content)
        Path(name).replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(name).unlink()
        raise
    return path


class _TimeoutAdapter(HTTPAdapter):
    """Limits the token request, which the library sends without a timeout."""

    def send(self, *args: Any, **kwargs: Any) -> requests.Response:
        return super().send(*args, **{**kwargs, "timeout": REQUEST_TIMEOUT_S})


def login(client_file: Path, *, open_browser: bool = True, writes: bool = False) -> Path:
    """Run the sign-in and store its refresh token; returns the token file."""
    scopes = _scopes(writes=writes)
    flow = InstalledAppFlow.from_client_config(_client_config(client_file), scopes=scopes)
    flow.oauth2session.mount("https://", _TimeoutAdapter())
    try:
        credentials = flow.run_local_server(
            host="127.0.0.1",
            port=0,
            open_browser=open_browser,
            timeout_seconds=LOGIN_TIMEOUT_S,
            authorization_prompt_message="Sign in to AdMob in your browser:\n{url}\n",
            success_message="You can close this page and return to the terminal.",
            prompt="select_account consent",
        )
    except WSGITimeoutError:
        raise PlayStoreClientError(f"No sign-in within {LOGIN_TIMEOUT_S} seconds") from None
    except webbrowser.Error:
        raise PlayStoreClientError(
            "No browser could be opened. Use --no-browser and open the address yourself."
        ) from None
    except OAuth2Error as e:
        raise PlayStoreClientError(f"Google refused the sign-in: {e.error}") from None
    except (requests.RequestException, OSError, ValueError, KeyError, Warning) as e:
        # Warning: oauthlib raises one when the granted scope is not the requested one.
        # KeyError: the token answer lacks a field.
        raise PlayStoreClientError(f"The sign-in failed: {type(e).__name__}") from None
    if not credentials.refresh_token:
        raise PlayStoreClientError("Google returned no refresh token; sign in again")
    try:
        return _save(credentials, scopes)
    except OSError as e:
        raise PlayStoreClientError(
            f"Cannot write the AdMob token file {token_path()}: {type(e).__name__}"
        ) from None


def main(argv: list[str]) -> int:
    """Run ``admob-login``; returns the process exit code."""
    parser = argparse.ArgumentParser(
        prog="play-store-mcp admob-login",
        description="Sign in to AdMob and store the sign-in for the AdMob tools.",
    )
    parser.add_argument(
        "client_file",
        type=Path,
        help="JSON file of an OAuth client of type 'Desktop app' (Google Cloud > Clients)",
    )
    parser.add_argument(
        "--no-browser", action="store_true", help="Only print the address to open on this machine"
    )
    parser.add_argument(
        "--allow-writes",
        action="store_true",
        help="Also ask for access to create and change ad units and mediation (default: read only)",
    )
    args = parser.parse_args(argv)
    try:
        path = login(args.client_file, open_browser=not args.no_browser, writes=args.allow_writes)
    except PlayStoreClientError as e:
        sys.stderr.write(f"admob-login: {e}\n")
        return 1
    except KeyboardInterrupt:
        sys.stderr.write("admob-login: cancelled\n")
        return 130
    access = "read and write" if args.allow_writes else "read"
    sys.stdout.write(
        f"Signed in with {access} access. Saved to {path} (private to your user).\n"
        "Run 'play-store-mcp doctor' to check the access.\n"
    )
    return 0
