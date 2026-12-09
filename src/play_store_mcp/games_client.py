"""Play Games Services: achievements and leaderboards (Publishing API, v1configuration).

The service account's Play Developer scope is enough. ``application_id`` is the
Play Games Services project ID (Play Console > Play Games Services > Setup), a
number, not the package name.

Google's update replaces the whole configuration. So an update reads the current
one, changes the fields the caller named in its draft and sends everything else
back as Google sent it.
"""

from __future__ import annotations

import copy
from typing import Any, Literal

from play_store_mcp.client import PlayStoreClientError
from play_store_mcp.google_api import GoogleApiClient, page_size, segment
from play_store_mcp.text_safety import clean_json

GAMES_SCOPES = ["https://www.googleapis.com/auth/androidpublisher"]
MAX_RESULTS = 200
_PAGE = 200
_MAX_PAGES = 50

Kind = Literal["achievement", "leaderboard"]
ACHIEVEMENT_TYPES = ("STANDARD", "INCREMENTAL")
INITIAL_STATES = ("REVEALED", "HIDDEN")
SCORE_ORDERS = ("LARGER_IS_BETTER", "SMALLER_IS_BETTER")
NUMBER_FORMATS = ("NUMERIC", "TIME_DURATION", "CURRENCY")


def localized(texts: dict[str, str], field: str) -> dict[str, Any]:
    """``{"en-US": "Hero"}`` as a LocalizedStringBundle."""
    if not texts:
        raise PlayStoreClientError(f"{field} needs a text for at least one locale")
    translations = []
    for locale, value in texts.items():
        if not locale.strip() or not str(value).strip():
            raise PlayStoreClientError(f"{field} has an empty locale or text")
        translations.append(
            {"kind": "gamesConfiguration#localizedString", "locale": locale.strip(), "value": value}
        )
    return {"kind": "gamesConfiguration#localizedStringBundle", "translations": translations}


def _choice(value: str, allowed: tuple[str, ...], field: str) -> str:
    normalized = value.strip().upper()
    if normalized not in allowed:
        raise PlayStoreClientError(f"{field} must be one of {', '.join(allowed)}")
    return normalized


def score_format(
    number_format: str, decimal_places: int | None = None, currency_code: str | None = None
) -> dict[str, Any]:
    """A GamesNumberFormatConfiguration; decimals only for NUMERIC, a code only for CURRENCY."""
    kind = _choice(number_format, NUMBER_FORMATS, "score_format")
    result: dict[str, Any] = {"numberFormatType": kind}
    if decimal_places is not None:
        if kind != "NUMERIC" or not 0 <= decimal_places <= 9:
            raise PlayStoreClientError("decimal_places is 0-9 and only for NUMERIC scores")
        result["numDecimalPlaces"] = decimal_places
    if (currency_code is not None) != (kind == "CURRENCY"):
        raise PlayStoreClientError("currency_code is needed for CURRENCY scores, and only there")
    if currency_code is not None:
        code = currency_code.strip().upper()
        if len(code) != 3 or not code.isascii() or not code.isalpha():
            raise PlayStoreClientError("currency_code is a three-letter ISO 4217 code")
        result["currencyCode"] = code
    return result


def achievement_body(
    *,
    name: dict[str, str],
    description: dict[str, str],
    achievement_type: str,
    initial_state: str,
    point_value: int,
    steps_to_unlock: int | None,
) -> dict[str, Any]:
    kind = _choice(achievement_type, ACHIEVEMENT_TYPES, "achievement_type")
    if (steps_to_unlock is not None) != (kind == "INCREMENTAL"):
        raise PlayStoreClientError(
            "steps_to_unlock is needed for an INCREMENTAL achievement, and only there"
        )
    body: dict[str, Any] = {
        "kind": "gamesConfiguration#achievementConfiguration",
        "achievementType": kind,
        "initialState": _choice(initial_state, INITIAL_STATES, "initial_state"),
        "draft": {
            "kind": "gamesConfiguration#achievementConfigurationDetail",
            "name": localized(name, "name"),
            "description": localized(description, "description"),
            "pointValue": _points(point_value),
        },
    }
    if steps_to_unlock is not None:
        body["stepsToUnlock"] = _steps(steps_to_unlock)
    return body


def _points(value: int) -> int:
    # Play Console: multiples of 5, at most 1000 per game in total.
    if not 0 <= value <= 1000 or value % 5:
        raise PlayStoreClientError("point_value is a multiple of 5 from 0 to 1000")
    return value


def _steps(value: int) -> int:
    if value < 2:
        raise PlayStoreClientError("steps_to_unlock must be at least 2")
    return value


def leaderboard_body(
    *,
    name: dict[str, str],
    score_order: str,
    format_: dict[str, Any],
    score_min: int | None,
    score_max: int | None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "kind": "gamesConfiguration#leaderboardConfiguration",
        "scoreOrder": _choice(score_order, SCORE_ORDERS, "score_order"),
        "draft": {
            "kind": "gamesConfiguration#leaderboardConfigurationDetail",
            "name": localized(name, "name"),
            "scoreFormat": format_,
        },
    }
    _limits(body, score_min, score_max)
    return body


def _limits(body: dict[str, Any], score_min: int | None, score_max: int | None) -> None:
    low = int(body["scoreMin"]) if score_min is None and "scoreMin" in body else score_min
    high = int(body["scoreMax"]) if score_max is None and "scoreMax" in body else score_max
    if low is not None and high is not None and low > high:
        raise PlayStoreClientError("score_min is greater than score_max")
    if score_min is not None:
        body["scoreMin"] = str(score_min)
    if score_max is not None:
        body["scoreMax"] = str(score_max)


class GamesClient(GoogleApiClient):
    """Achievement and leaderboard configurations of one Play Games Services project."""

    API_NAME = "gamesConfiguration"
    API_VERSION = "v1configuration"
    SCOPES = GAMES_SCOPES
    LABEL = "Play Games Services Publishing API"

    def _resource(self, kind: Kind) -> Any:
        service = self._get_service()
        if kind == "achievement":
            return service.achievementConfigurations()
        return service.leaderboardConfigurations()

    @staticmethod
    def _id(kind: Kind) -> str:
        return "achievementId" if kind == "achievement" else "leaderboardId"

    def list(self, kind: Kind, application_id: str, max_results: int) -> dict[str, Any]:
        limit = page_size(max_results, MAX_RESULTS * _MAX_PAGES)
        application_id = segment(application_id, "application_id")
        items: list[dict[str, Any]] = []
        token = None
        for _ in range(_MAX_PAGES):
            request = self._resource(kind).list(
                applicationId=application_id,
                maxResults=min(_PAGE, limit - len(items)),
                **({"pageToken": token} if token else {}),
            )
            answer = self._call(request, f"list the {kind}s")
            items.extend(answer.get("items", []))
            token = answer.get("nextPageToken")
            if not token or len(items) >= limit:
                break
        return {
            f"{kind}s": clean_json(items[:limit]),
            "count": min(len(items), limit),
            "truncated": bool(token) or len(items) > limit,
        }

    def get(self, kind: Kind, item_id: str) -> dict[str, Any]:
        request = self._resource(kind).get(**{self._id(kind): segment(item_id, f"{kind}_id")})
        answer: dict[str, Any] = self._call(request, f"read the {kind}")
        return answer

    def insert(self, kind: Kind, application_id: str, body: dict[str, Any]) -> dict[str, Any]:
        request = self._resource(kind).insert(
            applicationId=segment(application_id, "application_id"), body=body
        )
        return clean_json(self._call(request, f"create the {kind}", changes=True))  # type: ignore[no-any-return]

    def update(self, kind: Kind, item_id: str, body: dict[str, Any]) -> dict[str, Any]:
        request = self._resource(kind).update(
            **{self._id(kind): segment(item_id, f"{kind}_id")}, body=body
        )
        return clean_json(self._call(request, f"update the {kind}", changes=True))  # type: ignore[no-any-return]

    def delete(self, kind: Kind, item_id: str) -> None:
        request = self._resource(kind).delete(**{self._id(kind): segment(item_id, f"{kind}_id")})
        self._call(request, f"delete the {kind}", changes=True)


def _editable(current: dict[str, Any]) -> dict[str, Any]:
    """``current`` without the read-only ``published``; a missing draft starts as its copy.

    Without a draft, an update would otherwise send one with only the changed field
    and lose the names and descriptions.
    """
    body = {key: copy.deepcopy(value) for key, value in current.items() if key != "published"}
    if not body.get("draft"):
        body["draft"] = copy.deepcopy(current.get("published") or {})
        for read_only in ("iconUrl", "sortRank"):
            body["draft"].pop(read_only, None)
    return body


def changed_achievement(
    current: dict[str, Any],
    *,
    name: dict[str, str] | None,
    description: dict[str, str] | None,
    initial_state: str | None,
    point_value: int | None,
    steps_to_unlock: int | None,
) -> dict[str, Any]:
    """``current`` with the given fields changed; everything else as Google sent it.

    ``published`` is read-only and stays out of the update.
    """
    body = _editable(current)
    unchanged = copy.deepcopy(body)
    draft = body["draft"]
    if name is not None:
        draft["name"] = localized(name, "name")
    if description is not None:
        draft["description"] = localized(description, "description")
    if point_value is not None:
        draft["pointValue"] = _points(point_value)
    if initial_state is not None:
        body["initialState"] = _choice(initial_state, INITIAL_STATES, "initial_state")
    if steps_to_unlock is not None:
        if body.get("achievementType") != "INCREMENTAL":
            raise PlayStoreClientError("steps_to_unlock is only for an INCREMENTAL achievement")
        body["stepsToUnlock"] = _steps(steps_to_unlock)
    if body == unchanged:
        raise PlayStoreClientError("There is nothing to change")
    return body


def changed_leaderboard(
    current: dict[str, Any],
    *,
    name: dict[str, str] | None,
    score_order: str | None,
    format_: dict[str, Any] | None,
    score_min: int | None,
    score_max: int | None,
) -> dict[str, Any]:
    """``current`` with the given fields changed; everything else as Google sent it.

    ``published`` is read-only and stays out of the update.
    """
    body = _editable(current)
    unchanged = copy.deepcopy(body)
    draft = body["draft"]
    if name is not None:
        draft["name"] = localized(name, "name")
    if format_ is not None:
        old = draft.get("scoreFormat") or {}
        if (
            old.get("numberFormatType") == format_["numberFormatType"] == "NUMERIC"
            and "suffix" in old
        ):
            # Only the type, decimals and currency are given here; keep the suffix.
            format_ = {**format_, "suffix": old["suffix"]}
        draft["scoreFormat"] = format_
    if score_order is not None:
        body["scoreOrder"] = _choice(score_order, SCORE_ORDERS, "score_order")
    _limits(body, score_min, score_max)
    if body == unchanged:
        raise PlayStoreClientError("There is nothing to change")
    return body
