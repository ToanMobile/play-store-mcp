"""Builds the AdMob API requests that create or change something.

Nothing here sends a request. All input is checked first, so that a preview shows
exactly what would be sent. Names and limits are those of the v1beta discovery
document. The API cannot delete apps, ad units or mediation groups.
"""

from __future__ import annotations

import re
from typing import Any, Literal, NamedTuple

from pydantic import BaseModel, ConfigDict, Field

from play_store_mcp.errors import PlayStoreClientError

Platform = Literal["ANDROID", "IOS"]
AdFormat = Literal[
    "APP_OPEN", "BANNER", "INTERSTITIAL", "NATIVE", "REWARDED", "REWARDED_INTERSTITIAL"
]
AdType = Literal["RICH_MEDIA", "VIDEO"]
AndroidStore = Literal[
    "GOOGLE_PLAY_APP_STORE",
    "AMAZON_APP_STORE",
    "OPPO_APP_STORE",
    "SAMSUNG_APP_STORE",
    "VIVO_APP_STORE",
    "XIAOMI_APP_STORE",
]
IdfaTargeting = Literal["ALL", "AVAILABLE", "NOT_AVAILABLE"]
MAX_MAPPINGS = 100
_MICROS = 1_000_000


class AdUnitMapping(BaseModel):
    """Connects an ad unit to the matching unit of another ad network."""

    model_config = ConfigDict(extra="forbid")

    ad_unit_id: str = Field(..., description='AdMob ad unit, "ca-app-pub-.../123"')
    adapter_id: str = Field(..., description='From admob_list_resources("adapters")')
    configuration: dict[str, str] = Field(
        ..., description="The settings that the adapter asks for, such as its own unit id"
    )
    display_name: str | None = Field(None, description="Name of the mapping")


class MediationLineChange(BaseModel):
    """New values of a mediation line. A field that is not given stays as it is."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = Field(None, description="At most 255 characters")
    cpm_mode: Literal["LIVE", "MANUAL"] | None = Field(
        None, description="LIVE: by auction. MANUAL: the fixed cpm_usd."
    )
    cpm_usd: float | None = Field(
        None, ge=0.01, le=10_000, description="Fixed eCPM in US dollars, only used with MANUAL"
    )
    state: Literal["ENABLED", "DISABLED"] | None = None
    ad_unit_mappings: dict[str, str] | None = Field(
        None,
        description=(
            "Ad unit id to the `name` of its mapping (accounts/.../adUnitMappings/...). Not "
            "used for the AdMob Network."
        ),
    )


class MediationLine(MediationLineChange):
    """A new mediation line: one ad source in a mediation group."""

    ad_source_id: str = Field(..., description='From admob_list_resources("ad_sources")')
    cpm_mode: Literal["LIVE", "MANUAL"] = Field(
        ..., description="LIVE: by auction. MANUAL: the fixed cpm_usd."
    )
    state: Literal["ENABLED", "DISABLED"] = "ENABLED"


class Write(NamedTuple):
    """One request: the collection below ``accounts``, its method and arguments."""

    collection: tuple[str, ...]
    method: str
    arguments: dict[str, Any]
    what: str


def _refuse(message: str) -> PlayStoreClientError:
    return PlayStoreClientError(f"{message}. Nothing was sent.")


def _number(value: str, name: str) -> str:
    if not re.fullmatch(r"[0-9]+", value):
        raise _refuse(f"{name} must be a number")
    return value


def _label(value: str, name: str, limit: int) -> str:
    if not value.strip() or len(value) > limit:
        raise _refuse(f"{name} must have 1 to {limit} characters")
    return value


def _given(**fields: Any) -> dict[str, Any]:
    return {name: value for name, value in fields.items() if value is not None}


def _own_id(value: str, name: str, separator: str, account: str | None = None) -> tuple[str, str]:
    """Account and number of a public id, which must belong to ``account`` if given."""
    match = re.fullmatch(rf"ca-app-(pub-[0-9]+){separator}([0-9]+)", value)
    if match is None:
        raise _refuse(f"{name} must look like ca-app-pub-1234567890123456{separator}1234567890")
    if account not in (None, f"accounts/{match[1]}"):
        raise _refuse(f"{name} belongs to another AdMob account")
    return f"accounts/{match[1]}", match[2]


def _ad_units(ids: list[str], account: str) -> list[str]:
    if not ids or len(set(ids)) != len(ids):
        raise _refuse("ad_unit_ids must name at least one ad unit, each once")
    for ad_unit_id in ids:
        _own_id(ad_unit_id, "ad_unit_ids", "/", account)
    return ids


def _regions(codes: list[str] | None, name: str) -> list[str] | None:
    if codes is not None and not (codes and all(re.fullmatch(r"[A-Z]{2}", c) for c in codes)):
        raise _refuse(f"{name} must be country codes like US")
    return codes


def _line(line: MediationLineChange, account: str) -> dict[str, Any]:
    if line.cpm_mode == "MANUAL" and line.cpm_usd is None:
        raise _refuse("A line with cpm_mode MANUAL needs cpm_usd")
    if line.cpm_mode == "LIVE" and line.cpm_usd is not None:
        raise _refuse("AdMob ignores cpm_usd when cpm_mode is LIVE; leave it out")
    for ad_unit_id, mapping in (line.ad_unit_mappings or {}).items():
        _, number = _own_id(ad_unit_id, "ad_unit_mappings", "/", account)
        if not re.fullmatch(rf"{account}/adUnits/{number}/adUnitMappings/[0-9]+", mapping):
            raise _refuse(f"ad_unit_mappings: {ad_unit_id} needs the `name` of one of its mappings")
    if line.display_name is not None:
        _label(line.display_name, "display_name of a line", 255)
    return _given(
        displayName=line.display_name,
        cpmMode=line.cpm_mode,
        cpmMicros=None if line.cpm_usd is None else str(round(line.cpm_usd * _MICROS)),
        state=line.state,
        adUnitMappings=line.ad_unit_mappings or None,
    )


def _new_lines(lines: list[MediationLine], account: str) -> dict[str, dict[str, Any]]:
    """New lines by placeholder id. The API wants distinct negative numbers."""
    return {
        str(-number): {
            "id": str(-number),
            "adSourceId": _number(line.ad_source_id, "ad_source_id"),
            **_line(line, account),
        }
        for number, line in enumerate(lines, start=1)
    }


def create_app(
    account: str,
    platform: Platform,
    display_name: str | None,
    store_id: str | None,
    android_stores: list[AndroidStore] | None,
) -> Write:
    """An app, linked to its store page if ``store_id`` is given."""
    if store_id is None and display_name is None:
        raise _refuse("Give store_id for a published app, or display_name")
    if store_id is not None:
        pattern = r"[0-9]+" if platform == "IOS" else r"[A-Za-z]\w*(\.[A-Za-z]\w*)+"
        if not re.fullmatch(pattern, store_id, flags=re.ASCII):
            example = "123456789" if platform == "IOS" else "com.example.app"
            raise _refuse(f"store_id for {platform} must look like {example}")
    if android_stores is not None and (platform != "ANDROID" or store_id is None):
        raise _refuse("android_stores is only for an ANDROID app with store_id")
    body: dict[str, Any] = {"platform": platform}
    if display_name is not None:
        body["manualAppInfo"] = {"displayName": _label(display_name, "display_name", 80)}
    if store_id is not None:
        body["linkedAppInfo"] = _given(appStoreId=store_id, androidAppStores=android_stores or None)
    return Write(("apps",), "create", {"parent": account, "body": body}, "create the AdMob app")


def create_ad_unit(
    app_id: str,
    display_name: str,
    ad_format: AdFormat,
    ad_types: list[AdType] | None,
    reward_amount: int | None,
    reward_item: str | None,
) -> Write:
    """An ad unit of an app."""
    account, _ = _own_id(app_id, "app_id", "~")
    if (reward_amount is None) != (reward_item is None):
        raise _refuse("reward_amount and reward_item belong together")
    reward = None
    if reward_amount is not None and reward_item is not None:
        if ad_format != "REWARDED":
            raise _refuse("Only a REWARDED ad unit can have a reward")
        if reward_amount < 1:
            raise _refuse("reward_amount must be at least 1")
        reward = {
            "unitAmount": str(reward_amount),
            "unitType": _label(reward_item, "reward_item", 80),
        }
    body = _given(
        appId=app_id,
        displayName=_label(display_name, "display_name", 80),
        adFormat=ad_format,
        adTypes=ad_types or None,
        rewardSettings=reward,
    )
    arguments = {"parent": account, "body": body}
    return Write(("adUnits",), "create", arguments, "create the ad unit")


def create_ad_unit_mappings(mappings: list[AdUnitMapping]) -> Write:
    """Mappings for ad units of one account, in one request."""
    if not 1 <= len(mappings) <= MAX_MAPPINGS:
        raise _refuse(f"Give 1 to {MAX_MAPPINGS} mappings")
    account, _ = _own_id(mappings[0].ad_unit_id, "ad_unit_id", "/")
    requests = []
    for mapping in mappings:
        _, number = _own_id(mapping.ad_unit_id, "ad_unit_id", "/", account)
        body = _given(
            adapterId=_number(mapping.adapter_id, "adapter_id"),
            adUnitConfigurations=mapping.configuration,
            displayName=mapping.display_name,
        )
        requests.append({"parent": f"{account}/adUnits/{number}", "adUnitMapping": body})
    arguments = {"parent": account, "body": {"requests": requests}}
    return Write(("adUnitMappings",), "batchCreate", arguments, "create the ad unit mappings")


def create_mediation_group(
    account: str,
    display_name: str,
    platform: Platform,
    ad_format: AdFormat,
    ad_unit_ids: list[str],
    lines: list[MediationLine],
    *,
    targeted_regions: list[str] | None,
    excluded_regions: list[str] | None,
    idfa_targeting: IdfaTargeting | None,
    enabled: bool,
) -> Write:
    """A mediation group with its lines."""
    if not lines:
        raise _refuse("A mediation group needs at least one line")
    if targeted_regions is not None and excluded_regions is not None:
        raise _refuse("Use targeted_regions or excluded_regions, not both")
    if idfa_targeting is not None and platform != "IOS":
        raise _refuse("idfa_targeting is only for IOS")
    body = {
        "displayName": _label(display_name, "display_name", 120),
        "state": "ENABLED" if enabled else "DISABLED",
        "targeting": _given(
            platform=platform,
            format=ad_format,
            adUnitIds=_ad_units(ad_unit_ids, account),
            targetedRegionCodes=_regions(targeted_regions, "targeted_regions"),
            excludedRegionCodes=_regions(excluded_regions, "excluded_regions"),
            idfaTargeting=idfa_targeting,
        ),
        "mediationGroupLines": _new_lines(lines, account),
    }
    arguments = {"parent": account, "body": body}
    return Write(("mediationGroups",), "create", arguments, "create the mediation group")


# Field of a line in the body, and its name in an update mask.
_LINE_MASKS = {
    "displayName": "display_name",
    "cpmMode": "cpm_mode",
    "cpmMicros": "cpm_micros",
    "state": "state",
}


def _group_name(account: str, mediation_group_id: str) -> str:
    return f"{account}/mediationGroups/{_number(mediation_group_id, 'mediation_group_id')}"


def update_mediation_group(
    account: str,
    mediation_group_id: str,
    change_lines: dict[str, MediationLineChange] | None,
    add_lines: list[MediationLine] | None,
    remove_line_ids: list[str] | None,
    ad_unit_ids: list[str] | None,
) -> Write:
    """Changes to the lines and ad units of a group; the mask names only what changes."""
    name = _group_name(account, mediation_group_id)
    lines: dict[str, dict[str, Any]] = {}
    mask: list[str] = []
    for line_id, change in (change_lines or {}).items():
        path = f'mediation_group_lines["{_number(line_id, "A line id")}"]'
        fields = _line(change, account)
        if not fields:
            raise _refuse(f"There is no change for line {line_id}")
        lines[line_id] = {"id": line_id, **fields}
        mask += [f"{path}.{masked}" for field, masked in _LINE_MASKS.items() if field in fields]
        mask += [f'{path}.ad_unit_mappings["{unit}"]' for unit in fields.get("adUnitMappings", {})]
    for line_id in remove_line_ids or []:
        if _number(line_id, "A line id") in lines:
            raise _refuse(f"Line {line_id} is named twice")
        lines[line_id] = {"id": line_id, "state": "REMOVED"}
        mask.append(f'mediation_group_lines["{line_id}"].state')
    for line_id, line in _new_lines(add_lines or [], account).items():
        lines[line_id] = line
        mask.append(f'mediation_group_lines["{line_id}"]')
    body: dict[str, Any] = {"mediationGroupLines": lines} if lines else {}
    if ad_unit_ids is not None:
        body["targeting"] = {"adUnitIds": _ad_units(ad_unit_ids, account)}
        mask.append("targeting.ad_unit_ids")
    if not mask:
        raise _refuse("There is nothing to change")
    arguments = {"name": name, "updateMask": ",".join(mask), "body": body}
    return Write(("mediationGroups",), "patch", arguments, "update the mediation group")


def create_experiment(
    account: str,
    mediation_group_id: str,
    display_name: str,
    treatment_percentage: int,
    treatment_lines: list[MediationLine],
) -> Write:
    """An A/B test of a group against other lines (variant B)."""
    if not 1 <= treatment_percentage <= 99:
        raise _refuse("treatment_percentage must be between 1 and 99")
    if not treatment_lines:
        raise _refuse("The experiment needs at least one treatment line")
    body = {
        "displayName": _label(display_name, "display_name", 120),
        "treatmentTrafficPercentage": str(treatment_percentage),
        "treatmentMediationLines": [
            {"mediationGroupLine": line} for line in _new_lines(treatment_lines, account).values()
        ],
    }
    return Write(
        ("mediationGroups", "mediationAbExperiments"),
        "create",
        {"parent": _group_name(account, mediation_group_id), "body": body},
        "create the mediation experiment",
    )


def stop_experiment(account: str, mediation_group_id: str, keep: Literal["A", "B"]) -> Write:
    """End the A/B test of a group and keep the lines of one variant."""
    return Write(
        ("mediationGroups", "mediationAbExperiments"),
        "stop",
        {
            "name": f"{_group_name(account, mediation_group_id)}/mediationAbExperiments",
            "body": {"variantChoice": f"VARIANT_CHOICE_{keep}"},
        },
        "stop the mediation experiment",
    )
