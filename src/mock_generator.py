"""
A module for generating a mock service based on the OpenAPI specification.

Generates a FastAPI service with stubs for each endpoint,
leaving specially marked areas for user logic.
"""

from __future__ import annotations

import ast
import re

import yaml
from pathlib import Path

DEFAULT_USER_LOGIC_COMMENTS = [
    "# Custom request handling logic can be implemented here.",
    "# This block will NOT be overwritten when the specification updates."
]

# HTTP method → FastAPI decorator
METHOD_TO_DECORATOR = {
    "get":     "app.get",
    "post":    "app.post",
    "put":     "app.put",
    "patch":   "app.patch",
    "delete":  "app.delete",
    "head":    "app.head",
    "options": "app.options",
}

# HTTP method → status
DEFAULT_STATUS = {
    "get":    200,
    "post":   201,
    "put":    200,
    "patch":  200,
    "delete": 204,
    "head":   200,
    "options":200,
}

HTTP_METHODS = set(METHOD_TO_DECORATOR.keys())


def _path_to_func_name(path: str, method: str) -> str:
    """
    Transforms a path and method into a valid Python function name.
    Example: /users/{user_id} GET → get_users_by_user_id
    """
    clean = path.replace("{", "by_").replace("}", "")
    clean = re.sub(r"[^0-9A-Za-z_]+", "_", clean).strip("_")
    return f"{method.lower()}_{clean or 'root'}"


def _generate_mock_response(operation: dict, method: str) -> str:
    """
    Generates a mock response based on the endpoint description.
    Returns an empty response for DELETE, and a dictionary for others.
    """
    status = DEFAULT_STATUS.get(method, 200)

    if status == 204:
        return "    return Response(status_code=204)"

    # trying to pull the example out of spec
    responses = operation.get("responses", {})
    ok_resp   = responses.get("200") or responses.get("201") or {}
    content   = ok_resp.get("content", {})
    json_resp = content.get("application/json", {})
    example   = json_resp.get("example")

    if example:
        return f"    return {repr(example)}"

#TODO customizable returns + stateful
    schema = json_resp.get("schema", {})
    if schema.get("type") == "array":
        return '    return []'

    return '    return {"message": "mock response", "status": "ok"}'


def generate_mock_service(spec: dict, output_path: str) -> None:
    """
    Generates a FastAPI mock service file based on an OpenAPI specification.
    Creates a dedicated handler function for each endpoint.

    Zones between # USER_LOGIC_START / # USER_LOGIC_END markers
    are protected from being overwritten during later updates.
    """
    title   = spec.get("info", {}).get("title", "Mock Service")
    version = spec.get("info", {}).get("version", "1.0.0")
    paths   = spec.get("paths", {})

    lines: list[str] = []
    seen_names: dict[str, str] = {}

    # ── File title ──
    lines += [
        '"""',
        f"Mock Service: {title}",
        f"Specification Version: {version}",
        "",
        "WARNING: This file is partially auto-generated.",
        "Do not modify code outside the USER_LOGIC_START/USER_LOGIC_END zones —",
        "they will be overwritten during the next update.",
        '"""',
        "",
        "from fastapi import FastAPI, HTTPException, Response",
        "from typing import Any",
        "",
        "app = FastAPI(",
        f'    title="{title}",',
        f'    version="{version}",',
        ")",
        "",
        "",
    ]


    # ── Endpoint Handlers ──
    for path, path_item in paths.items():
        for method, operation in path_item.items():
            if method not in HTTP_METHODS:
                continue

            func_name  = _path_to_func_name(path, method)
            if func_name in seen_names:
                raise ValueError(
                    f"Handler name collision: '{func_name}' for "
                    f"'{method.upper()} {path}' and '{seen_names[func_name]}'"
                )
            seen_names[func_name] = f"{method.upper()} {path}"
            decorator  = METHOD_TO_DECORATOR[method]
            status     = DEFAULT_STATUS.get(method, 200)
            summary    = operation.get("summary", "")
            safe_summary = summary.replace('"""', r'\"\"\"').replace('\\', r'\\')
            mock_resp  = _generate_mock_response(operation, method)

            # function parameters from path parameters
            # TODO: check resolusion
            raw_params = operation.get("parameters", [])
            py_params_list = []

            for p in raw_params:
                # if "$ref" in p:
                #     ref_name = p["$ref"].split("/")[-1]
                #     py_params_list.append(f"{ref_name}: Any")
                if p.get("in") == "path":
                    # standard param
                    py_params_list.append(f"{p['name']}: {_openapi_type_to_python(p)}")

            py_params = ", ".join(py_params_list)
            if py_params:
                py_params = ", " + py_params

            return_type = "Response" if status == 204 else "Any"
            safe_path = path.replace('"', r'\"')

            lines += [
                f'@{decorator}("{safe_path}", status_code={status})',
                f"async def {func_name}({py_params.lstrip(', ')}) -> {return_type}:",
                f'    """',
                f'    {safe_summary or safe_path + " " + method.upper()}',
                f'    Auto-generated from the OpenAPI specification.',
                f'    """',
                f"    # USER_LOGIC_START:{func_name}",
                f"    {DEFAULT_USER_LOGIC_COMMENTS[0]}",
                f"    {DEFAULT_USER_LOGIC_COMMENTS[1]}",
                f"    # USER_LOGIC_END:{func_name}",
                f"",
                mock_resp,
                "",
                "",
            ]

    # ── Entry point ──
    lines += [
        'if __name__ == "__main__":',
        "    import uvicorn",
        '    uvicorn.run("mock_service:app", host="127.0.0.1", port=8000, reload=True)',
        "",
    ]

    source = "\n".join(lines)
    try:
        ast.parse(source)
    except SyntaxError as e:
        raise RuntimeError(
            f"Generated code contains a syntax error ({e}); file was not written"
        ) from e

    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(source, encoding="utf-8")
    print(f"[GENERATOR] Mock service generated: {output_path}")
    print(f"[GENERATOR] Number of endpoints: {_count_endpoints(paths)}")


def _count_endpoints(paths: dict) -> int:
    return sum(
        1 for p in paths.values()
        for m in p if m in HTTP_METHODS
    )


def _openapi_type_to_python(param: dict) -> str:
    """Converts the OpenAPI parameter type to a Python annotation."""
    schema = param.get("schema", {})
    t = schema.get("type", "str")
    mapping = {"integer": "int", "number": "float",
               "boolean": "bool", "string": "str"}
    return mapping.get(t, "str")