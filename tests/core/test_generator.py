import ast

import pytest
from src.diff_analyzer import load_spec
from src.mock_generator import _path_to_func_name, generate_mock_service


def test_generate_mock_service_creates_file_and_endpoint(tmp_path):
    spec = {
        "info": {"title": "Test API", "version": "1.0"},
        "paths": {
            "/ping": {
                "get": {"summary": "Ping server"}
            }
        }
    }

    output_file = tmp_path / "mock_service.py"

    generate_mock_service(spec, str(output_file))

    assert output_file.exists()

    content = output_file.read_text()

    assert "FastAPI(" in content
    assert 'title="Test API"' in content
    assert '@app.get("/ping"' in content
    assert "async def get_ping(" in content
    assert "# USER_LOGIC_START:get_ping" in content


def test_path_to_func_name_handles_special_paths():
    assert _path_to_func_name("/users/{user-id}", "GET") == "get_users_by_user_id"
    assert _path_to_func_name("/user-profiles", "POST") == "post_user_profiles"
    assert _path_to_func_name("/", "GET") == "get_root"


def test_generate_mock_service_handles_ref_parameters(tmp_path):
    yaml_content = """
    openapi: 3.0.0
    info:
      title: Test API
      version: 1.0.0

    paths:
      /items:
        get:
          parameters:
            - $ref: '#/components/parameters/itemId'

    components:
      parameters:
        itemId:
          name: itemId
          in: path
          required: true
          schema:
            type: string
    """

    spec_file = tmp_path / "spec.yaml"
    spec_file.write_text(yaml_content)

    spec = load_spec(str(spec_file))

    output_file = tmp_path / "mock_service.py"

    generate_mock_service(spec, str(output_file))

    content = output_file.read_text()

    assert "async def get_items(itemId: str)" in content


def test_generate_mock_service_escapes_summary_quotes(tmp_path):
    spec = {
        "paths": {
            "/test": {
                "get": {
                    "summary": 'This is a "test" with """ quotes'
                }
            }
        }
    }

    output_file = tmp_path / "mock_service.py"

    generate_mock_service(spec, str(output_file))

    content = output_file.read_text()

    # Generated source must remain valid Python.
    ast.parse(content)


@pytest.mark.parametrize("path", ["/users.json", "/v1/users:search", "/a b"])
def test_exotic_paths_give_valid_names(tmp_path, path):
    name = _path_to_func_name(path, "get")
    assert name.isidentifier()
    out = tmp_path / "svc.py"
    generate_mock_service({"paths": {path: {"get": {}}}}, str(out))
    ast.parse(out.read_text(encoding="utf-8"))


def test_name_collision_raises(tmp_path):
    spec = {"paths": {"/a/{id}": {"get": {}}, "/a/by_id": {"get": {}}}}
    with pytest.raises(ValueError):
        generate_mock_service(spec, str(tmp_path / "svc.py"))
