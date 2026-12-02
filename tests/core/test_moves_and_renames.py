"""Moved endpoints and renamed parameters: detection and adaptation of user logic."""

import copy

from src.diff_analyzer import (ChangeKind, ChangeTarget, Operation, analyze,
                               match_moved_endpoints)
from src.mock_generator import generate_mock_service
from src.mock_updater import extract_user_logic, load_orphans, update_mock_service
from src.verifier import verify_source


def _op(summary, op_id, params=(), body=None, schema=None):
    op = {"summary": summary, "operationId": op_id, "tags": ["orders"],
          "parameters": list(params),
          "responses": {"200": {"description": "ok", "content": {"application/json": {
              "schema": schema or {"type": "array", "items": {"type": "object", "properties": {
                  "id": {"type": "integer"}, "total": {"type": "number"}}}}}}}}}
    if body:
        op["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    return op


LIMIT = {"name": "limit", "in": "query", "schema": {"type": "integer"}}
ID = {"name": "order_id", "in": "path", "required": True, "schema": {"type": "integer"}}


def _v1():
    return {"info": {"title": "T", "version": "1"}, "paths": {
        "/orders": {"get": _op("List orders", "listOrders", [LIMIT])},
        "/orders/{order_id}": {"get": _op("Get order", "getOrder", [ID],
                                          schema={"type": "object", "properties": {"id": {"type": "integer"}}})},
        "/health": {"get": {"responses": {"200": {"description": "ok"}}}},
    }}


def _moved():
    v2 = copy.deepcopy(_v1())
    p = v2["paths"]
    p["/purchases"] = p.pop("/orders")
    item = p.pop("/orders/{order_id}")
    item["get"]["parameters"] = [{**ID, "name": "purchase_id"}]
    p["/purchases/{purchase_id}"] = item
    return v2


def _key(c):
    return (c.operation.value, c.target.value, c.method, c.path)


def test_moved_endpoint_is_one_modify_not_remove_and_add():
    changes = analyze(_v1(), _moved())
    keys = {_key(c) for c in changes}
    assert ("MODIFY", "ENDPOINT", "GET", "/purchases") in keys
    assert ("MODIFY", "ENDPOINT", "GET", "/purchases/{purchase_id}") in keys
    assert not any(c.target == ChangeTarget.ENDPOINT and c.operation != Operation.MODIFY
                   for c in changes)
    moved = [c for c in changes if c.details.get("moved")]
    assert all(c.kind == ChangeKind.BREAKING for c in moved)
    assert {c.details["old_path"] for c in moved} == {"/orders", "/orders/{order_id}"}
    # the path parameter is renamed positionally
    assert any(c.details.get("renamed_from") == "order_id"
               and c.details.get("renamed_to") == "purchase_id" for c in changes)


def test_move_detection_can_be_switched_off():
    changes = analyze(_v1(), _moved(), detect_moves=False)
    ops = {(c.operation, c.path) for c in changes if c.target == ChangeTarget.ENDPOINT}
    assert (Operation.REMOVE, "/orders") in ops and (Operation.ADD, "/purchases") in ops


def test_trivial_operations_are_not_paired():
    # too few features: a removed and an added bare GET are not "the same operation"
    v1 = {"paths": {"/a": {"get": {"responses": {"200": {"description": "ok"}}}}}}
    v2 = {"paths": {"/b": {"get": {"responses": {"200": {"description": "ok"}}}}}}
    ops = {c.operation for c in analyze(v1, v2)}
    assert ops == {Operation.REMOVE, Operation.ADD}


def test_different_operations_are_not_paired():
    v1 = {"paths": {"/orders": {"get": _op("List orders", "listOrders", [LIMIT])}}}
    other = _op("Search users", "searchUsers",
                [{"name": "q", "in": "query", "required": True, "schema": {"type": "string"}}],
                schema={"type": "object", "properties": {"name": {"type": "string"}}})
    other["tags"] = ["users"]
    v2 = {"paths": {"/users/search": {"get": other}}}
    assert {c.operation for c in analyze(v1, v2)} == {Operation.REMOVE, Operation.ADD}


def test_ambiguous_candidates_are_left_as_remove_and_add():
    op = _op("List orders", "listOrders", [LIMIT])
    removed = [("/orders", "get", op, {})]
    added = [("/a", "get", copy.deepcopy(op), {}), ("/b", "get", copy.deepcopy(op), {})]
    assert match_moved_endpoints(removed, added) == []


def test_query_parameter_rename_is_detected_heuristically():
    v1 = {"paths": {"/o": {"get": _op("L", "l", [LIMIT])}}}
    v2 = copy.deepcopy(v1)
    v2["paths"]["/o"]["get"]["parameters"] = [{**LIMIT, "name": "page_size"}]
    (c,) = [c for c in analyze(v1, v2) if c.target == ChangeTarget.PARAMETER]
    assert c.operation == Operation.MODIFY and c.kind == ChangeKind.BREAKING
    assert c.details == {"renamed_from": "limit", "renamed_to": "page_size", "in": "query"}


def test_no_rename_when_types_differ():
    v1 = {"paths": {"/o": {"get": _op("L", "l", [LIMIT])}}}
    v2 = copy.deepcopy(v1)
    v2["paths"]["/o"]["get"]["parameters"] = [{"name": "q", "in": "query",
                                               "schema": {"type": "string"}}]
    ops = sorted(c.operation.value for c in analyze(v1, v2) if c.target == ChangeTarget.PARAMETER)
    assert ops == ["ADD", "REMOVE"]


def _service_with_logic(tmp_path):
    f = tmp_path / "svc.py"
    generate_mock_service(_v1(), str(f))
    src = f.read_text(encoding="utf-8")
    src = src.replace(
        "    # USER_LOGIC_START:get_orders\n",
        "    # USER_LOGIC_START:get_orders\n"
        "    rows = [{'id': 1, 'limit': 0}]\n"
        "    cfg = Config(limit=limit)\n"
        "    _ = cfg.limit\n"
        "    return rows[:limit] if limit else rows\n")
    src = src.replace(
        "    # USER_LOGIC_START:get_orders_by_order_id\n",
        "    # USER_LOGIC_START:get_orders_by_order_id\n"
        "    if order_id > 100:\n"
        "        raise HTTPException(404, detail=f'no order {order_id}')\n"
        "    return {'id': order_id}\n")
    f.write_text(src, encoding="utf-8")
    return f


def test_update_moves_logic_and_renames_parameters_in_it(tmp_path):
    f = _service_with_logic(tmp_path)
    v2 = _moved()
    v2["paths"]["/purchases"]["get"]["parameters"] = [{**LIMIT, "name": "page_size"}]
    update_mock_service(str(f), analyze(_v1(), v2), v2)
    out = f.read_text(encoding="utf-8")
    logic = extract_user_logic(out)

    assert set(logic) == {"get_purchases", "get_purchases_by_purchase_id"}
    assert load_orphans(str(f)) == {}                    # nothing went to the archive
    zone = "\n".join(logic["get_purchases"])
    assert "rows[:page_size] if page_size else rows" in zone
    assert "Config(limit=page_size)" in zone             # keyword name is not a variable
    assert "cfg.limit" in zone                           # attribute is not a variable
    assert "'limit': 0" in zone                          # strings are not touched
    zone2 = "\n".join(logic["get_purchases_by_purchase_id"])
    assert "f'no order {purchase_id}'" in zone2          # f-string expressions are code
    assert "order_id" not in zone2
    assert verify_source(out, v2).ok

    # second run: nothing changes
    update_mock_service(str(f), analyze(_v1(), v2), v2)
    assert f.read_text(encoding="utf-8") == out


def test_rename_is_skipped_when_new_name_is_already_used(tmp_path, capsys):
    f = tmp_path / "svc.py"
    v1 = {"paths": {"/o": {"get": _op("L", "l", [LIMIT])}}}
    generate_mock_service(v1, str(f))
    src = f.read_text(encoding="utf-8").replace(
        "    # USER_LOGIC_START:get_o\n",
        "    # USER_LOGIC_START:get_o\n    page_size = 10\n    return limit or page_size\n")
    f.write_text(src, encoding="utf-8")
    v2 = copy.deepcopy(v1)
    v2["paths"]["/o"]["get"]["parameters"] = [{**LIMIT, "name": "page_size"}]
    update_mock_service(str(f), analyze(v1, v2), v2)
    out = f.read_text(encoding="utf-8")
    assert "return limit or page_size" in out            # not merged into one variable
    assert "rename it by hand" in capsys.readouterr().out
