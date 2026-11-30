"""Bounded offline contract for fleet_context_projection._json_list.

The helper normalizes tailnet-derived JSON/list fields into canonical string
lists before they become fleet-node capabilities/roles/IPs. It is pure and
in-memory; these cases pin the behavior the code actually has, without a
database, network or model call.
"""
from assistx import fleet_context_projection as projection


def test_list_input_is_stringified_deduped_and_sorted():
    result = projection._json_list(["b", "a", "b", 7, "", "   "])
    assert result == ["7", "a", "b"]


def test_list_items_are_filtered_on_stripped_value_but_returned_unstripped():
    # The strip() is used only as an emptiness filter; the returned item keeps
    # its original whitespace. Pin the observed contract, do not "fix" it.
    assert projection._json_list([" b ", "a"]) == [" b ", "a"]


def test_json_array_string_is_decoded_then_normalized():
    assert projection._json_list('["z", "a", "a", " "]') == ["a", "z"]


def test_blank_malformed_or_non_list_json_yields_empty():
    for value in ("", "   ", "not json", "null", "123", '{"a": 1}'):
        assert projection._json_list(value) == [], value


def test_nested_json_string_recurses_into_inner_list():
    # Recursion applies when a decoded top-level JSON value is itself a string;
    # a JSON array whose items are strings is normalized but not re-decoded.
    assert projection._json_list(r'"[\"x\",\"y\"]"') == ["x", "y"]
    assert projection._json_list('["[\\"x\\",\\"y\\"]"]') == ['["x","y"]']


def test_non_list_non_string_inputs_yield_empty():
    for value in (None, 5, {"a": 1}, ("x",), object()):
        assert projection._json_list(value) == []
