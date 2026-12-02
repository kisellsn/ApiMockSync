import importlib.util
import sys

from fastapi.testclient import TestClient

from src.mock_generator import (generate_mock_service, render_dockerfile, render_requirements,
                                write_docker_files)

SPEC = {
    "openapi": "3.0.3",
    "info": {"title": "Books", "version": "1.0.0"},
    "paths": {
        "/books/{id}": {
            "get": {
                "parameters": [{"name": "id", "in": "path", "required": True,
                                "schema": {"type": "integer"}}],
                "responses": {"200": {"description": "ok", "content": {"application/json": {
                    "schema": {"type": "object",
                               "properties": {"id": {"type": "integer"},
                                              "title": {"type": "string"}}}}}}},
            }
        }
    },
}


def test_dockerfile_runs_the_generated_module():
    text = render_dockerfile("books_mock")
    assert "COPY books_mock.py ." in text
    assert '"books_mock:app"' in text
    assert '"--host", "0.0.0.0"' in text


def test_image_runs_as_unprivileged_user_with_healthcheck():
    text = render_dockerfile("books_mock")
    assert "USER mock" in text
    assert text.index("USER mock") > text.index("COPY books_mock.py")
    assert "HEALTHCHECK" in text and "/openapi.json" in text


def test_requirements_are_pinned():
    lines = render_requirements().splitlines()
    assert [ln.split("==")[0] for ln in lines] == ["fastapi", "uvicorn"]
    assert all("==" in ln and ln.split("==")[1] for ln in lines)


def test_docker_files_are_written_next_to_the_service(tmp_path):
    service = tmp_path / "mock" / "mock_service.py"
    generate_mock_service(SPEC, str(service))
    written = write_docker_files(str(service))
    assert {p.name for p in written} == {"Dockerfile", "requirements.txt", ".dockerignore"}
    ignore = (service.parent / ".dockerignore").read_text()
    # only the service and requirements go into the image
    assert ignore.splitlines() == ["*", "!requirements.txt", "!mock_service.py"]


def test_existing_dockerfile_is_kept(tmp_path):
    service = tmp_path / "mock_service.py"
    generate_mock_service(SPEC, str(service))
    (tmp_path / "Dockerfile").write_text("# edited by hand\n")
    written = write_docker_files(str(service))
    assert (tmp_path / "Dockerfile").read_text() == "# edited by hand\n"
    assert "Dockerfile" not in {p.name for p in written}


def test_service_in_image_answers(tmp_path):
    service = tmp_path / "mock_service.py"
    generate_mock_service(SPEC, str(service))
    spec = importlib.util.spec_from_file_location("mock_service", service)
    module = importlib.util.module_from_spec(spec)
    sys.modules["mock_service"] = module
    spec.loader.exec_module(module)
    client = TestClient(module.app)
    assert client.get("/books/5").status_code == 200
    # the endpoint used by HEALTHCHECK
    assert client.get("/openapi.json").status_code == 200