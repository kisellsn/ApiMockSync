from textwrap import dedent

from src.diff_analyzer import ApiChange, ChangeKind, ChangeTarget, Operation
from src.mock_updater import extract_user_logic, update_mock_service


def test_update_preserves_user_logic_and_is_idempotent(tmp_path):
    initial_code = dedent("""
        from fastapi import FastAPI

        app = FastAPI()

        @app.get("/old_endpoint", status_code=200)
        async def get_old_endpoint() -> Any:
            # USER_LOGIC_START:get_old_endpoint
            return {"my": "custom data"}
            # USER_LOGIC_END:get_old_endpoint
    """).strip()

    output_file = tmp_path / "mock_service.py"
    output_file.write_text(initial_code)

    changes = [
        ApiChange(
            kind=ChangeKind.NON_BREAKING,
            operation=Operation.ADD,
            target=ChangeTarget.ENDPOINT,
            path="/new_endpoint",
            method="POST",
            description="New one",
        )
    ]

    spec_v2 = {
        "paths": {
            "/new_endpoint": {
                "post": {}
            }
        }
    }

    update_mock_service(str(output_file), changes, spec_v2)

    content_after_first_update = output_file.read_text()

    assert 'return {"my": "custom data"}' in content_after_first_update
    assert "async def post_new_endpoint" in content_after_first_update

    update_mock_service(str(output_file), changes, spec_v2)

    content_after_second_update = output_file.read_text()

    assert content_after_second_update.count(
        "async def post_new_endpoint"
    ) == 1


def test_extract_user_logic_ignores_default_placeholder():
    source_code = dedent("""
        # USER_LOGIC_START:get_users
        # Custom request handling logic can be implemented here.
        # USER_LOGIC_END:get_users

        # USER_LOGIC_START:post_users
        # My custom database query
        # USER_LOGIC_END:post_users
    """)

    logic = extract_user_logic(source_code)

    assert "get_users" not in logic
    assert "post_users" in logic


def test_update_archives_removed_endpoint_logic(tmp_path):
    initial_code = dedent("""
        from fastapi import FastAPI

        app = FastAPI()

        @app.get("/old")
        async def get_old():
            # USER_LOGIC_START:get_old
            return "valuable code"
            # USER_LOGIC_END:get_old
    """)

    output_file = tmp_path / "mock_service.py"
    output_file.write_text(initial_code)

    changes = [
        ApiChange(
            kind=ChangeKind.BREAKING,
            operation=Operation.REMOVE,
            target=ChangeTarget.ENDPOINT,
            path="/old",
            method="GET",
            description="",
        )
    ]

    update_mock_service(str(output_file), changes, {})

    content = output_file.read_text()

    assert '@app.get("/old")' not in content
    assert "# --- SAVED ORPHANED LOGIC ---" in content
    assert '#     return "valuable code"' in content


def test_update_ignores_parameter_changes(tmp_path):
    initial_code = dedent("""
        from fastapi import FastAPI

        app = FastAPI()

        @app.get("/users")
        async def get_users():
            pass
    """)

    output_file = tmp_path / "mock_service.py"
    output_file.write_text(initial_code)

    changes = [
        ApiChange(
            kind=ChangeKind.BREAKING,
            operation=Operation.REMOVE,
            target=ChangeTarget.PARAMETER,
            path="/users",
            method="GET",
            description="",
        )
    ]

    spec_v2 = {
        "paths": {
            "/users": {
                "get": {}
            }
        }
    }

    update_mock_service(str(output_file), changes, spec_v2)

    content = output_file.read_text()

    assert "async def get_users():" in content