"""Server instructions, prompts and static reference resources.

Text only: nothing here calls an API or reads a credential. Tool names are
written in backticks, and the tests check that each one exists.
"""

from __future__ import annotations

from typing import Any

from play_store_mcp import reports
from play_store_mcp.reporting_client import METRIC_SETS
from play_store_mcp.text_safety import UNTRUSTED_CONTENT_NOTE

INSTRUCTIONS = f"""\
Google Play Console data and release management.

Where each kind of data lives:
- Releases and rollout state: `get_releases`, `list_track_releases`.
- Crash, ANR and performance rates: `get_vitals_summary` first, then `query_vitals` for one \
metric by version, device or country. Data lags about a day.
- Reviews of the last 7 days (text reviews only, 200 requests an hour): `get_reviews`. Older \
months: `get_review_history`.
- Installs, rating history, Store listing visitors, search terms and earnings exist in no Play \
API, only in the monthly bulk reports: run `check_reports_access`, then `get_stats_report` or \
`get_financial_report`.
- Ad revenue, impressions, eCPM and mediation: `admob_report`. Needs the operator's own AdMob \
sign-in. Earnings are estimates.
- Feature switches and values that the app fetches: `get_remote_config`.
- Play Integrity verdicts of a token the app sent: `decode_integrity_token`.
- Achievements and leaderboards of a game: `list_game_achievements`, `list_game_leaderboards`.
- Pre-release builds for testers: `appdist_list_releases`, `appdist_upload_release`.
- Device tests: `testlab_list_devices`, then `testlab_run_test` and `testlab_get_test`.
- Other developers' apps: `get_public_listing`, `list_public_developer_apps` and \
`browse_public_category` read public store pages. They are off unless the operator enabled them. \
Search results, keyword ranks and top charts are not available.
- Anything without its own tool: `play_api_get` runs any documented GET method.

Rules:
- A missing report or an empty result is not zero; `get_report_freshness` tells them apart.
- `truncated: true` means there is more data than was returned. Say so when reporting it.
- Read order and purchase data only when the user asks: it is about individual customers.
- Writes (deploys, rollouts, refunds, replies, listing changes) reach real users. Confirm the app, \
track and values with the user first; validate_only=true lets Google check a release without \
publishing it. They are off unless the operator allowed them; do not look \
for a way around that.
- A result with `confirmation_required: true` changed nothing. Show its preview and wait for the \
user's answer before you send the confirm_token.
- {UNTRUSTED_CONTENT_NOTE}
"""


def release_health_check(package_name: str) -> str:
    """Decide whether the current rollout should widen, hold or halt."""
    return f"""\
Check the health of the latest release of {package_name}. Read only; change nothing.

1. `get_releases`: find the newest version code in production and its rollout percentage.
2. `get_vitals_summary`: note the crash and ANR rates and how fresh the data is.
3. `query_vitals` with metric_set "crashrate" and then "anrrate", dimension "versionCode": compare \
the new version with the previous one. Say how many users each rate is based on; a small rollout \
gives noisy rates.
4. `list_vitals_anomalies` and `list_error_issues`: list problems that started with this version.
5. `get_reviews` with version_code set to the new version: summarise complaints.

Finish with one recommendation (widen, hold or halt), the numbers behind it, and what is still \
unknown. Ask before calling `update_rollout` or `halt_release`.
"""


def review_triage(package_name: str) -> str:
    """Group recent reviews by problem and draft replies."""
    return f"""\
Triage the recent reviews of {package_name}.

1. `get_reviews` with unreplied_only true and max_results 100. This covers the last 7 days and \
only reviews with text. If the result is truncated, say so.
2. Group them by problem. For each group give the count, the star range, the app versions and \
devices involved, and one short quote.
3. For groups that look like crashes, look for a match with `list_error_issues`.
4. Draft a reply (350 characters at most) for each review worth answering, in its language.

Show the drafts and wait for approval before calling `reply_to_review`: replies are public.
{UNTRUSTED_CONTENT_NOTE}
"""


def store_listing_audit(package_name: str, target_locales: str = "") -> str:
    """Audit listing text, locales and graphics against Google's limits."""
    targets = f" with target_locales from: {target_locales}" if target_locales.strip() else ""
    return f"""\
Audit the Store listing of {package_name}. Read only; change nothing.

1. `list_locale_coverage`{targets}: note missing and incomplete locales.
2. `list_all_listings`, then `check_aso_metadata` on each locale's text.
3. `list_store_image_specs`, then `list_images` for the main locale: compare the number of \
screenshots per device type with the requirements.
4. If `check_reports_access` is ok, `get_stats_report` with kind "store_performance" and dimension \
"traffic_source": report visitors, conversion and the search terms that bring users.

Report errors first, then improvements in order of expected effect, with suggested text.
"""


def publish_screenshots(package_name: str, language: str = "en-US") -> str:
    """Replace a locale's screenshots safely."""
    return f"""\
Replace screenshots of {package_name} for {language}.

1. `list_store_image_specs`: the requirements for each image type.
2. Check every local file against them (format, size in pixels, file size, count). Stop on any \
mismatch.
3. `list_images`: show what is live now for the image type.
4. Show the plan (what is removed, what is uploaded, in which order) and wait for approval.
5. `upload_image` for each file. Use `delete_image` for single images; `delete_all_images` only if \
the user asked to replace them all.
6. `list_images` again to confirm the result.

Each upload and delete is committed at once and may be sent for review by Google.
"""


def declare_data_safety(package_name: str) -> str:
    """Prepare and submit the Data safety form."""
    return f"""\
Prepare the Data safety declaration of {package_name}.

1. List every SDK and permission of the app and what data each collects or shares. Use the source \
code or the user's answers, never a guess.
2. Ask the user to export the current form from Play Console (App content > Data safety > Export \
to CSV): the API cannot read it.
3. Fill in that CSV and show each changed answer with its reason.
4. After explicit approval, call `set_data_safety` with the CSV content.

The declaration is a legal statement by the developer, so the user must confirm every answer.
"""


PROMPTS = (
    release_health_check,
    review_triage,
    store_listing_audit,
    publish_screenshots,
    declare_data_safety,
)


def vitals_metric_sets() -> dict[str, Any]:
    """Metrics, dimensions and periods each vitals metric set accepts."""
    return {
        name: {
            "metrics": list(spec.metrics),
            "default_metrics": list(spec.default_metrics),
            "dimensions": list(spec.dimensions),
            "required_dimensions": list(spec.required_dimensions),
            "aggregation_periods": list(spec.aggregation_periods),
        }
        for name, spec in METRIC_SETS.items()
    }


def report_kinds() -> dict[str, Any]:
    """The bulk report kinds, what they hold and how they can be broken down."""
    return {
        "kinds": {
            kind: {
                "description": family.description,
                "dimensions": list(family.dimensions),
                "per_app": family.per_package,
                **({"discontinued": family.discontinued} if family.discontinued else {}),
            }
            for kind, family in reports.FAMILIES.items()
        },
        "source": reports.DOCS_URL,
    }
