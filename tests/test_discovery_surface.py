"""Guard the Android Publisher API surface the client relies on.

Adapted from lusky3/play-store-mcp tests/test_discovery_surface.py (MIT).
The bundled discovery document (inside google-api-python-client) is what
``build()`` uses at runtime; these tests fail if ``client.py`` calls a method
that document lacks or has deprecated, or sends a parameter it does not know.
"""

from __future__ import annotations

import json
import re
from importlib import resources
from pathlib import Path

import pytest

CLIENT_SOURCE = Path(__file__).parent.parent / "src" / "play_store_mcp" / "client.py"

# service.<resource>()[.<sub>()...].<method>( -- chains may span lines. Only
# literal ``service.x().y()`` chains are seen, not calls built from a variable.
CHAIN_PATTERN = re.compile(r"service\s*\.\s*(\w+)\(\)((?:\s*\.\s*\w+\(\))*)\s*\.\s*(\w+)\(")
SEGMENT_PATTERN = re.compile(r"\.\s*(\w+)\(\)")

# Request parameters client.py sends, per method: the chain check covers
# method names only.
SENT_PARAMETERS = {
    "applications.tracks.releases.list": {"parent"},
    "edits.countryavailability.get": {"packageName", "editId", "track"},
    "monetization.convertRegionPrices": {"packageName"},
    "reviews.list": {"packageName", "maxResults", "translationLanguage", "token"},
}


def _load_discovery() -> dict:
    document = (
        resources.files("googleapiclient")
        .joinpath("discovery_cache", "documents", "androidpublisher.v3.json")
        .read_text(encoding="utf-8")
    )
    return json.loads(document)


def _flatten_methods(resource: dict, prefix: str = "") -> dict[str, dict]:
    methods: dict[str, dict] = {}
    for name, definition in resource.get("methods", {}).items():
        methods[f"{prefix}{name}"] = definition
    for name, child in resource.get("resources", {}).items():
        methods.update(_flatten_methods(child, f"{prefix}{name}."))
    return methods


def _client_chains() -> set[str]:
    source = CLIENT_SOURCE.read_text(encoding="utf-8")
    chains: set[str] = set()
    for match in CHAIN_PATTERN.finditer(source):
        first, middle, method = match.groups()
        chains.add(".".join([first, *SEGMENT_PATTERN.findall(middle), method]))
    return chains


@pytest.fixture(scope="module")
def bundled_methods() -> dict[str, dict]:
    return _flatten_methods(_load_discovery())


def test_every_client_call_chain_exists_in_bundled_discovery(bundled_methods):
    chains = _client_chains()
    assert len(chains) > 50, f"only {len(chains)} chains found; CHAIN_PATTERN is stale"
    unknown = sorted(chains - bundled_methods.keys())
    assert not unknown, f"client.py calls methods absent from the bundled API: {unknown}"


def test_bundled_methods_accept_the_parameters_the_client_sends(bundled_methods):
    missing = {
        method: lacking
        for method, sent in SENT_PARAMETERS.items()
        if (lacking := sorted(sent - bundled_methods.get(method, {}).get("parameters", {}).keys()))
    }
    assert not missing, f"Bundled API methods lack parameters: {missing}"


def test_no_client_call_uses_a_deprecated_method(bundled_methods):
    deprecated = sorted(
        chain for chain in _client_chains() if bundled_methods.get(chain, {}).get("deprecated")
    )
    assert not deprecated, f"client.py calls deprecated API methods: {deprecated}"


def test_new_read_methods_are_called(bundled_methods):
    chains = _client_chains()
    for method in (
        "applications.tracks.releases.list",
        "edits.countryavailability.get",
        "monetization.convertRegionPrices",
    ):
        assert method in chains, method
        assert method in bundled_methods, method
