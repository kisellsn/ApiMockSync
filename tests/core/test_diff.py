from src.diff_analyzer import (analyze, diff_paths, diff_schemas, diff_parameters, load_spec,
                               ChangeKind, Operation, ChangeTarget, ApiChange)


def test_diff_paths_add_endpoint():
    paths_v1 = {"/users": {"get": {}}}
    paths_v2 = {"/users": {"get": {}, "post": {}}}

    changes = diff_paths(paths_v1, paths_v2)

    assert len(changes) == 1
    assert changes[0].operation == Operation.ADD
    assert changes[0].method == "POST"
    assert changes[0].target == ChangeTarget.ENDPOINT


def test_diff_paths_remove_endpoint():
    paths_v1 = {"/users": {"get": {}}}
    paths_v2 = {}

    changes = diff_paths(paths_v1, paths_v2)

    assert len(changes) == 1
    assert changes[0].operation == Operation.REMOVE
    assert changes[0].kind == ChangeKind.BREAKING


def test_diff_parameters_make_required():
    params_v1 = [{"name": "id", "required": False}]
    params_v2 = [{"name": "id", "required": True}]

    changes = diff_parameters("/users", "GET", params_v1, params_v2)

    assert len(changes) == 1
    assert changes[0].operation == Operation.MODIFY
    assert changes[0].target == ChangeTarget.PARAMETER
    assert changes[0].kind == ChangeKind.BREAKING

def test_diff_parameters_remove_param():
    """Перевірка, чи видалення параметра класифікується як BREAKING і стосується PARAMETER."""
    params_v1 = [{"name": "api_key", "required": False}]
    params_v2 = []

    changes = diff_parameters("/data", "GET", params_v1, params_v2)

    assert len(changes) == 1
    assert changes[0].operation == Operation.REMOVE
    assert changes[0].target == ChangeTarget.PARAMETER
    assert changes[0].kind == ChangeKind.BREAKING


def test_diff_schemas_add_schema():
    """Перевірка додавання нової схеми."""
    schemas_v1 = {}
    schemas_v2 = {"User": {"type": "object", "properties": {"id": {"type": "integer"}}}}

    changes = diff_schemas(schemas_v1, schemas_v2)

    assert len(changes) == 1
    assert changes[0].operation == Operation.ADD
    assert changes[0].target == ChangeTarget.SCHEMA
    assert changes[0].kind == ChangeKind.NON_BREAKING


def test_diff_schemas_remove_field():
    """Перевірка видалення поля зі схеми (має бути BREAKING)."""
    schemas_v1 = {"User": {"type": "object", "properties": {"name": {"type": "string"}}}}
    schemas_v2 = {"User": {"type": "object", "properties": {}}}

    changes = diff_schemas(schemas_v1, schemas_v2)

    assert len(changes) == 1
    assert changes[0].operation == Operation.REMOVE
    assert changes[0].target == ChangeTarget.SCHEMA
    assert changes[0].kind == ChangeKind.BREAKING

def test_path_normalization_avoids_false_diffs():
    """
    Renaming a path parameter should not create a new or removed endpoint.
    """
    paths_v1 = {
        "/users/{id}": {
            "get": {
                "parameters": [
                    {
                        "name": "id",
                        "in": "path",
                    }
                ]
            }
        }
    }

    paths_v2 = {
        "/users/{userId}": {
            "get": {
                "parameters": [
                    {
                        "name": "userId",
                        "in": "path",
                    }
                ]
            }
        }
    }

    changes = diff_paths(paths_v1, paths_v2)

    endpoint_changes = [
        change for change in changes
        if change.target.value == "ENDPOINT"
    ]

    # no false ADD/REMOVE, but the rename is reported (not silent)
    assert all(c.operation == Operation.MODIFY for c in endpoint_changes)
    assert len(endpoint_changes) == 1
    assert endpoint_changes[0].kind == ChangeKind.NON_BREAKING
    assert endpoint_changes[0].details["old_path"] == "/users/{id}"

    parameter_changes = [
        change for change in changes
        if change.target.value == "PARAMETER"
    ]

    assert len(parameter_changes) > 0


def test_jsonref_resolves_schema_references(tmp_path):
    """
    The specification loader should resolve JSON references into dictionaries.
    """
    yaml_content = """
    openapi: 3.0.0
    info:
      title: Test API
      version: 1.0.0
    paths:
      /items:
        get:
          responses:
            '200':
              description: OK
              content:
                application/json:
                  schema:
                    $ref: '#/components/schemas/Item'
    components:
      schemas:
        Item:
          type: object
          properties:
            id:
              type: integer
    """

    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(yaml_content)

    spec = load_spec(str(spec_file))

    resolved_schema = (
        spec["paths"]["/items"]["get"]["responses"]["200"]
        ["content"]["application/json"]["schema"]
    )

    assert "$ref" not in resolved_schema
    assert resolved_schema["type"] == "object"
    assert "id" in resolved_schema["properties"]


def test_removed_method_on_existing_path_is_breaking():
    v1 = {"paths": {"/u": {"get": {}, "delete": {}}}}
    v2 = {"paths": {"/u": {"get": {}}}}
    [c] = analyze(v1, v2)
    assert (c.kind, c.operation, c.target) == (
        ChangeKind.BREAKING, Operation.REMOVE, ChangeTarget.ENDPOINT)
    assert c.method == "DELETE" and c.path == "/u"
