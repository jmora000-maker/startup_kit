"""RES-07 unit tests verifying _FieldPatch JSON Schema validity for native structured output."""

import pytest

from src.agentic.resolver import _FieldPatch

_SCHEMA_TYPE_KEYS = ("type", "anyOf", "oneOf", "allOf")


def _assert_schema_node_typed(node: object, path: str = "$") -> None:
    """Recursively assert every JSON Schema node declares type/anyOf/oneOf/allOf (no empty {})."""
    assert isinstance(node, dict), f"{path}: schema node must be a dict, got {type(node).__name__}"
    assert node, f"{path}: schema node must not be empty {{}}"
    assert any(
        key in node for key in _SCHEMA_TYPE_KEYS
    ), f"{path}: schema node missing {_SCHEMA_TYPE_KEYS}: {node!r}"

    if node.get("type") == "object" and "properties" in node:
        for prop_name, prop_schema in node["properties"].items():
            _assert_schema_node_typed(prop_schema, f"{path}.properties.{prop_name}")

    if node.get("type") == "array":
        assert "items" in node, f"{path}: array schema must define 'items'"
        _assert_schema_node_typed(node["items"], f"{path}.items")

    for combinator in ("anyOf", "oneOf", "allOf"):
        if combinator in node:
            assert isinstance(node[combinator], list) and node[combinator], (
                f"{path}.{combinator}: must be a non-empty list"
            )
            for idx, branch in enumerate(node[combinator]):
                _assert_schema_node_typed(branch, f"{path}.{combinator}[{idx}]")


def test_field_patch_json_schema_has_explicit_type_at_every_level():
    schema = _FieldPatch.model_json_schema()
    _assert_schema_node_typed(schema)

    value_schema = schema["properties"]["value"]
    assert "anyOf" in value_schema
    branch_types = {branch.get("type") for branch in value_schema["anyOf"]}
    assert branch_types == {"string", "integer", "number", "boolean", "array", "null"}

    array_branches = [b for b in value_schema["anyOf"] if b.get("type") == "array"]
    assert len(array_branches) == 1
    assert array_branches[0]["items"] == {"type": "string"}


@pytest.mark.parametrize(
    "value",
    [
        "Phase 1",
        "2026-10-01",
        42,
        3.5,
        True,
        ["owner-a", "owner-b"],
        None,
    ],
)
def test_field_patch_accepts_all_supported_value_types(value):
    patch = _FieldPatch(field_path="some.field", value=value)
    assert patch.field_path == "some.field"
    assert patch.value == value
