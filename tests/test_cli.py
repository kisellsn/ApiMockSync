import json
import subprocess
import sys

import yaml


def _spec(tmp_path, name, paths):
    f = tmp_path / name
    f.write_text(yaml.safe_dump({"openapi": "3.0.0",
                                 "info": {"title": "T", "version": "1"},
                                 "paths": paths}), encoding="utf-8")
    return str(f)


def _run(*args):
    return subprocess.run(
        [sys.executable, "-m", "src.main", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )



def test_diff_json_and_fail_on_breaking(tmp_path):
    old = _spec(tmp_path, "v1.yaml", {"/a": {"get": {}}, "/b": {"get": {}}})
    new = _spec(tmp_path, "v2.yaml", {"/a": {"get": {}}})

    r = _run("diff", "--old", old, "--new", new, "--format", "json")
    assert r.returncode == 0
    data = json.loads(r.stdout)
    assert data[0]["kind"] == "BREAKING" and data[0]["path"] == "/b"

    r = _run("diff", "--old", old, "--new", new, "--fail-on-breaking")
    assert r.returncode == 1


def test_diff_without_breaking_returns_zero(tmp_path):
    old = _spec(tmp_path, "v1.yaml", {"/a": {"get": {}}})
    new = _spec(tmp_path, "v2.yaml", {"/a": {"get": {}, "post": {}}})
    r = _run("diff", "--old", old, "--new", new, "--fail-on-breaking")
    assert r.returncode == 0
