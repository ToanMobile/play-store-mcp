"""Guard the Android Publisher API surface the client relies on.

Adapted from lusky3/play-store-mcp tests/test_discovery_surface.py (MIT).
The bundled discovery document (inside google-api-python-client) is what
``build()`` uses at runtime; these tests fail if ``client.py`` calls a method
that document lacks or has deprecated, or sends a parameter or body field it
does not know or has deprecated (read from client.py's AST, not a hand list).
"""

from __future__ import annotations

import ast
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


def _enclosing_function(parents: dict[ast.AST, ast.AST], node: ast.AST) -> ast.AST:
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return node
    return node


def _dict_keys(scope: ast.AST, name: str) -> tuple[set[str], bool]:
    """String keys put into dict variable ``name`` in ``scope``.

    Follows ``name = {...}`` literals and ``name["key"] = ...`` stores. The
    flag is True when some key cannot be read statically (a computed key, a
    ``**spread`` or a non-literal assignment).
    """
    keys: set[str] = set()
    opaque = False
    for node in ast.walk(scope):
        if isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id == name and node.value is not None:
                    if isinstance(node.value, ast.Dict):
                        for key in node.value.keys:
                            if isinstance(key, ast.Constant) and isinstance(key.value, str):
                                keys.add(key.value)
                            else:
                                opaque = True
                    else:
                        opaque = True
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == name
                ):
                    if isinstance(target.slice, ast.Constant) and isinstance(
                        target.slice.value, str
                    ):
                        keys.add(target.slice.value)
                    else:
                        opaque = True
    return keys, opaque


def _call_chain(node: ast.Call) -> str | None:
    parts: list[str] = []
    current: ast.AST = node
    while isinstance(current, ast.Call) and isinstance(current.func, ast.Attribute):
        parts.append(current.func.attr)
        current = current.func.value
    if isinstance(current, ast.Name) and current.id == "service":
        return ".".join(reversed(parts))
    return None


def surface_problems(source: str, discovery: dict) -> tuple[list[str], set[str]]:
    """Check every ``service....method(...)`` call in ``source`` against discovery.

    Parameters are read from the call's keywords and from the dict passed as
    ``**kwargs`` (literal keys and ``kwargs["key"] = ...`` stores). Body fields
    are read the same way from ``body=``. Returns the problems found (unknown
    or deprecated parameters, unknown or deprecated body fields, a body sent
    to a method without one) and the methods whose parameters could not be
    read statically.
    """
    methods = _flatten_methods(discovery)
    global_params = set(discovery.get("parameters", {}))
    tree = ast.parse(source)
    parents = {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    problems: list[str] = []
    opaque: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        chain = _call_chain(node)
        if chain is None or chain not in methods:
            continue
        method = methods[chain]
        # googleapiclient exposes "a.b" query parameters as keyword "a_b".
        params = {p.replace(".", "_"): v for p, v in method.get("parameters", {}).items()}
        scope = _enclosing_function(parents, node)
        sent: set[str] = set()
        body: ast.expr | None = None
        for kw in node.keywords:
            if kw.arg == "body":
                body = kw.value
            elif kw.arg:
                sent.add(kw.arg)
            elif isinstance(kw.value, ast.Name):
                keys, unreadable = _dict_keys(scope, kw.value.id)
                sent |= keys - {"body"}
                if unreadable:
                    opaque.add(chain)
            else:
                opaque.add(chain)
        for name in sorted(sent - {"media_body", "media_mime_type"}):
            if name in params:
                if params[name].get("deprecated"):
                    problems.append(f"{chain}: deprecated parameter {name}")
            elif name not in global_params:
                problems.append(f"{chain}: unknown parameter {name}")
        if body is None:
            continue
        ref = method.get("request", {}).get("$ref")
        if not ref:
            problems.append(f"{chain}: sends a body but takes no request")
            continue
        props = discovery["schemas"][ref].get("properties", {})
        if isinstance(body, ast.Name):
            fields, _ = _dict_keys(scope, body.id)
        elif isinstance(body, ast.Dict):
            fields = {k.value for k in body.keys if isinstance(k, ast.Constant)}
        else:
            fields = set()
        for field in sorted(fields):
            if field not in props:
                problems.append(f"{chain}: unknown body field {field}")
            elif props[field].get("deprecated"):
                problems.append(f"{chain}: deprecated body field {field}")
    return problems, opaque


def test_client_sends_only_known_non_deprecated_parameters_and_fields():
    problems, opaque = surface_problems(
        CLIENT_SOURCE.read_text(encoding="utf-8"), _load_discovery()
    )
    assert not problems, problems
    # Every call's parameters were readable, so the check above covered them all.
    assert not opaque, f"parameters not statically readable for: {sorted(opaque)}"


def test_surface_check_catches_bad_calls():
    # Guards the guard: each planted mistake must be reported.
    discovery = _load_discovery()
    deprecated_param = next(
        (method, name)
        for method, definition in _flatten_methods(discovery).items()
        for name, param in definition.get("parameters", {}).items()
        if param.get("deprecated")
    )
    method_path = deprecated_param[0].replace(".", "().")
    source = f"""
def bad(service, pkg):
    kwargs = {{"packageName": pkg}}
    kwargs["maxResultz"] = 5
    service.reviews().list(**kwargs)
    body = {{"price": 1}}
    body["notAField"] = 1
    service.monetization().convertRegionPrices(packageName=pkg, body=body)
    service.reviews().get(packageName=pkg, reviewId="r", body={{}})
    service.{method_path}({deprecated_param[1]}=1)
"""
    problems, _ = surface_problems(source, discovery)
    assert "reviews.list: unknown parameter maxResultz" in problems
    assert "monetization.convertRegionPrices: unknown body field notAField" in problems
    assert "reviews.get: sends a body but takes no request" in problems
    assert f"{deprecated_param[0]}: deprecated parameter {deprecated_param[1]}" in problems


def test_convert_region_prices_body_fields_are_checked():
    source = CLIENT_SOURCE.read_text(encoding="utf-8")
    discovery = _load_discovery()
    props = discovery["schemas"]["ConvertRegionPricesRequest"]["properties"]
    for field in ("price", "productTaxCategoryCode"):
        assert field in props
        assert f'"{field}"' in source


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
