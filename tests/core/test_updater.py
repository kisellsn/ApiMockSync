import json
from textwrap import dedent

import pytest

from src.diff_analyzer import ApiChange, ChangeKind, ChangeTarget, Operation
from src.mock_updater import extract_user_logic, update_mock_service, MarkerError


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
    # archived outside the code, so it is never parsed as live logic
    assert "ORPHANED" not in content
    orphans = json.loads((tmp_path / "mock_service.orphans.json").read_text(encoding="utf-8"))
    assert any('return "valuable code"' in l for l in orphans["get_old"])


def test_update_with_empty_spec_operation_keeps_handler(tmp_path):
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

    assert "async def get_users(" in content


# ───────── regression tests for the invariants of the method ─────────

SERVICE = dedent("""
    \"\"\"
    Mock Service: T
    Specification Version: 1.0.0
    \"\"\"
    from fastapi import FastAPI

    app = FastAPI(
        title="T",
        version="1.0.0",
    )


    @app.get("/orders", status_code=200)
    async def get_orders() -> Any:
        # USER_LOGIC_START:get_orders
        secret = "orders-logic"
        # USER_LOGIC_END:get_orders

        return []


    @app.get("/users", status_code=200)
    async def get_users() -> Any:
        # USER_LOGIC_START:get_users
        info = dict(version="user-owned-1")
        # USER_LOGIC_END:get_users

        return []


    if __name__ == "__main__":
        import uvicorn
""")


def _change(op, path, method="GET", kind=ChangeKind.NON_BREAKING):
    return ApiChange(kind=kind, operation=op, target=ChangeTarget.ENDPOINT,
                     path=path, method=method, description="")


def _spec(version, *paths):
    return {"info": {"version": version},
            "paths": {p: {"get": {}} for p in paths}}


def test_version_bump_never_touches_user_logic(tmp_path):
    f = tmp_path / "mock_service.py"
    f.write_text(SERVICE, encoding="utf-8")
    update_mock_service(str(f), [], _spec("2.0.0", "/users"))
    out = f.read_text(encoding="utf-8")
    assert 'version="2.0.0"' in out                      # header updated
    assert 'info = dict(version="user-owned-1")' in out  # user code untouched
    assert "Specification Version: 2.0.0" in out


def test_update_is_byte_idempotent_with_removal(tmp_path):
    f = tmp_path / "mock_service.py"
    f.write_text(SERVICE, encoding="utf-8")
    changes = [_change(Operation.REMOVE, "/orders", kind=ChangeKind.BREAKING),
               _change(Operation.ADD, "/products")]
    spec = _spec("2.0.0", "/users", "/products")
    update_mock_service(str(f), changes, spec)
    first = f.read_text(encoding="utf-8")
    update_mock_service(str(f), changes, spec)
    update_mock_service(str(f), changes, spec)
    assert f.read_text(encoding="utf-8") == first


def test_orphaned_logic_is_restored_when_endpoint_returns(tmp_path):
    f = tmp_path / "mock_service.py"
    f.write_text(SERVICE, encoding="utf-8")
    update_mock_service(str(f),
        [_change(Operation.REMOVE, "/orders", kind=ChangeKind.BREAKING)],
        _spec("2.0.0", "/users"))
    assert "get_orders" not in f.read_text(encoding="utf-8")

    update_mock_service(str(f), [_change(Operation.ADD, "/orders")],
                        _spec("3.0.0", "/users", "/orders"))
    out = f.read_text(encoding="utf-8")
    assert '    secret = "orders-logic"' in out          # live code, not a comment
    assert not (tmp_path / "mock_service.orphans.json").exists()
    compile(out, "svc", "exec")


@pytest.mark.parametrize("bad", [
    "# USER_LOGIC_START:f\nx = 1\n",                                   # unclosed
    "x = 1\n# USER_LOGIC_END:f\n",                                     # END alone
    "# USER_LOGIC_START:a\n# USER_LOGIC_START:b\n# USER_LOGIC_END:b\n",  # nested
    "# USER_LOGIC_START:a\nx = 1\n# USER_LOGIC_END:b\n",               # mismatch
])
def test_damaged_markers_raise_instead_of_losing_logic(bad):
    with pytest.raises(MarkerError):
        extract_user_logic(bad)


def test_dry_run_writes_nothing(tmp_path):
    f = tmp_path / "mock_service.py"
    f.write_text(SERVICE, encoding="utf-8")
    update_mock_service(str(f),
        [_change(Operation.REMOVE, "/orders", kind=ChangeKind.BREAKING)],
        _spec("2.0.0", "/users"), dry_run=True)
    assert f.read_text(encoding="utf-8") == SERVICE
    assert not (tmp_path / "mock_service.py.bak").exists()
    assert not (tmp_path / "mock_service.orphans.json").exists()
