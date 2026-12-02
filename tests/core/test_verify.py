import json
import subprocess
import sys
from pathlib import Path

import yaml

from src.mock_generator import generate_mock_service
from src.verifier import verify_source

ROOT = Path(__file__).resolve().parents[2]

SPEC = {"info": {"title": "T", "version": "1"},
        "paths": {"/users": {"get": {}, "post": {}},
                  "/users/{id}": {"get": {"parameters": [
                      {"name": "id", "in": "path", "required": True,
                       "schema": {"type": "integer"}}]}}}}


def _src(tmp_path, spec=SPEC):
    out = tmp_path / "svc.py"
    generate_mock_service(spec, str(out))
    return out, out.read_text(encoding="utf-8")


def _kinds(report):
    return sorted(i.kind.value for i in report.issues)


def test_generated_service_is_fully_consistent(tmp_path):
    _, src = _src(tmp_path)
    r = verify_source(src, SPEC)
    assert r.ok and r.consistency == 1.0


def test_missing_handler(tmp_path):
    _, src = _src(tmp_path)
    spec = {**SPEC, "paths": {**SPEC["paths"], "/new": {"get": {}}}}
    r = verify_source(src, spec)
    assert _kinds(r) == ["MISSING"] and r.consistency < 1.0


def test_extra_handler(tmp_path):
    _, src = _src(tmp_path)
    spec = {**SPEC, "paths": {"/users": SPEC["paths"]["/users"]}}
    assert _kinds(verify_source(src, spec)) == ["EXTRA"]


def test_signature_drift(tmp_path):
    _, src = _src(tmp_path)
    bad = src.replace("(id: int)", "(user: str)")
    assert _kinds(verify_source(bad, SPEC)) == ["SIGNATURE"]


def test_status_drift(tmp_path):
    _, src = _src(tmp_path)
    bad = src.replace('@app.post("/users", status_code=201)', '@app.post("/users", status_code=200)')
    assert _kinds(verify_source(bad, SPEC)) == ["STATUS"]


def test_name_drift(tmp_path):
    _, src = _src(tmp_path)
    bad = src.replace("get_users_by_id", "fetch_user")
    assert _kinds(verify_source(bad, SPEC)) == ["NAME"]


def test_route_drift(tmp_path):
    _, src = _src(tmp_path)
    bad = src.replace('"/users/{id}"', '"/users/{uid}"')
    assert _kinds(verify_source(bad, SPEC)) == ["ROUTE"]


def test_duplicate_handler(tmp_path):
    _, src = _src(tmp_path)
    dup = src.replace('if __name__', src[src.index('@app.get("/users",'):src.index('@app.post("/users"')] + '\nif __name__', 1)
    assert "DUPLICATE" in _kinds(verify_source(dup, SPEC))


def test_user_logic_does_not_affect_verification(tmp_path):
    _, src = _src(tmp_path)
    src = src.replace("# USER_LOGIC_START:get_users\n", "# USER_LOGIC_START:get_users\n    x = 42\n")
    assert verify_source(src, SPEC).ok


def test_cli_verify_exit_codes(tmp_path):
    out, _ = _src(tmp_path)
    good = tmp_path / "good.yaml"
    good.write_text(yaml.safe_dump({"openapi": "3.0.0", **SPEC}), encoding="utf-8")
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"openapi": "3.0.0", **SPEC,
                                   "paths": {**SPEC["paths"], "/z": {"get": {}}}}),
                   encoding="utf-8")

    def run(spec):
        return subprocess.run([sys.executable, "-m", "src.main", "verify", "--spec", str(spec),
                               "--out", str(out), "--format", "json"],
                              capture_output=True, text=True, encoding="utf-8", cwd=ROOT)

    r = run(good)
    assert r.returncode == 0 and json.loads(r.stdout)["consistency"] == 1.0
    r = run(bad)
    assert r.returncode == 1 and json.loads(r.stdout)["issues"][0]["kind"] == "MISSING"


def test_issue_kinds_are_enum_members(tmp_path):
    from src.verifier import IssueKind
    _, src = _src(tmp_path)
    bad = src.replace("get_users_by_id", "fetch_user")
    (issue,) = verify_source(bad, SPEC).issues
    assert issue.kind is IssueKind.NAME
    assert issue.to_dict()["kind"] == "NAME"
