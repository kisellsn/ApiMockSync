from __future__ import annotations

import ast
import json
import keyword
import re
from dataclasses import dataclass, field
from enum import Enum
from importlib.resources import files
from pathlib import Path
from typing import NamedTuple

from src.diff_analyzer import HTTP_METHODS, Direction, effective_parameters
from src.log import log
from src.schema_tools import (JSON_MIME, ModelRegistry, body_annotation, json_safe,
                              python_literal, response_annotation, sample_value)


LOGIC_PLACEHOLDER = "# your code here: this block is kept when the spec changes"

DEFAULT_STATUS = {"get": 200, "post": 201, "put": 200, "patch": 200,
                  "delete": 204, "head": 200, "options": 200}

NO_CONTENT = {204, 205, 304}


def _template(name: str) -> str:
    return (files("src") / "templates" / name).read_text(encoding="utf-8")


ENTRY_POINT_MARKER = 'if __name__ == "__main__":'
ENTRY_POINT = (
    f"{ENTRY_POINT_MARKER}\n"
    "    import uvicorn\n"
    '    uvicorn.run("mock_service:app", host="127.0.0.1", port=8000, reload=True)\n'
)


def handler_name(path: str, method: str) -> str:
    """path and method ещ a function name (GET /users/{user_id} -> get_users_by_user_id)"""
    clean = path.replace("{", "by_").replace("}", "")
    clean = re.sub(r"[^0-9A-Za-z_]+", "_", clean).strip("_")
    return f"{method.lower()}_{clean or 'root'}"


def _usable_name(name: object) -> bool:
    return isinstance(name, str) and name.isidentifier() and not keyword.iskeyword(name)


def _safe_text(text: str) -> str:
    text = " ".join(str(text).split())
    return text.replace("\\", "\\\\").replace('"""', '\\"\\"\\"')


def _dq(text: str) -> str:
    return json.dumps(text, ensure_ascii=False)#double-quoted literal


def iter_operations(paths: dict):
    """(path, method, operation, path_item) for every http op"""
    for path, path_item in (paths or {}).items():
        for method, operation in path_item.items():
            if method in HTTP_METHODS:
                yield path, method, operation, path_item


# --------- Responses

def success_status(operation: dict, method: str) -> int:
    """status of the method if the spec lists it, otherwise the smallest 2xx"""
    default = DEFAULT_STATUS.get(method.lower(), 200)
    codes = sorted({int(c) for c in ((operation or {}).get("responses") or {})
                    if str(c).isdigit() and 200 <= int(c) < 300})
    return default if not codes or default in codes else codes[0]


def _success_media(operation: dict, status: int) -> dict | None:
    """return the json media obj of the success response (or None)"""
    responses = {str(k): v for k, v in ((operation or {}).get("responses") or {}).items()}
    response = {}
    for code in [str(status), *sorted(c for c in responses if c.startswith("2")), "default"]:
        if isinstance(responses.get(code), dict):
            response = responses[code]
            break
    content = response.get("content") or {}
    return next((m for mime, m in content.items()
                 if JSON_MIME.match(str(mime)) and isinstance(m, dict)), None)


def response_schema(operation: dict, status: int):
    media = _success_media(operation, status)
    return media.get("schema") if media else None


def _response_example(operation: dict, status: int):
    """returns example from the spec, otherwise a value built from the schema"""
    media = _success_media(operation, status)
    if media is None:
        return None
    if media.get("example") is not None:
        return json_safe(media["example"])
    examples = media.get("examples")
    if isinstance(examples, dict) and examples:
        first = next(iter(examples.values()))
        if isinstance(first, dict) and first.get("value") is not None:
            return json_safe(first["value"])
    schema = media.get("schema")
    return sample_value(schema) if isinstance(schema, dict) else None


def _mock_response(operation: dict, handler: HandlerSpec) -> str:
    status = handler.status
    if status in NO_CONTENT:
        return f"    return Response(status_code={status})"
    value = _response_example(operation, status)
    if value is not None:
        return "    return " + python_literal(value, indent=11)
    if "body" in [n for n, _, _ in handler.params]:
        return "    return _payload(body)"      # no response schema: echo the request
    return '    return {"message": "mock response", "status": "ok"}'


# ---------- Stateful mode (in-memory store)

STATEFUL_MARKER = "# STATEFUL_STORE"

STORE_SOURCE = _template("store.py.tpl")


class CrudAction(Enum):
    LIST = "list"
    CREATE = "create"
    GET = "get"
    UPDATE = "update"
    DELETE = "delete"


class CrudPlan(NamedTuple):
    """how a stateful handler uses the store"""
    action: CrudAction
    collection: str             # like /users
    id_param: str | None        # user_id for /users/{user_id}, None for the collection


# (method, is the last path segment a parameter) -> crud action
_CRUD_ACTIONS = {
    ("get", False): CrudAction.LIST,
    ("post", False): CrudAction.CREATE,
    ("get", True): CrudAction.GET,
    ("put", True): CrudAction.UPDATE,
    ("patch", True): CrudAction.UPDATE,
    ("delete", True): CrudAction.DELETE,
}


def is_stateful(source: str) -> bool:
    return STATEFUL_MARKER in source


def _is_path_param(segment: str) -> bool:
    return re.fullmatch(r"\{[^{}]+\}", segment) is not None


def stateful_plan(path: str, method: str) -> CrudPlan | None:
    """recognize crud ops by convention (/coll and /coll/{id})"""
    segs = [x for x in path.split("/") if x]
    if not segs or any(_is_path_param(x) for x in segs[:-1]):
        return None
    is_item = _is_path_param(segs[-1])
    id_param = None
    if is_item:
        id_param = segs[-1][1:-1]
        if len(segs) < 2 or not _usable_name(id_param):
            return None
        collection = "/" + "/".join(segs[:-1])
    else:
        collection = "/" + "/".join(segs)
    action = _CRUD_ACTIONS.get((method.lower(), is_item))
    return CrudPlan(action, collection, id_param) if action else None


def stateful_collections(paths: dict) -> set[str]:
    """is collection if has POST or an item path"""
    found: set[str] = set()
    for path, method, _op, _item in iter_operations(paths):
        plan = stateful_plan(path, method)
        if plan and plan.action is not CrudAction.LIST:
            found.add(plan.collection)
    return found


def _stateful_response(path: str, method: str,
                       collections: set[str] | None = None, status: int = 204) -> str | None:
    plan = stateful_plan(path, method)
    if plan is None:
        return None
    if plan.action is CrudAction.LIST and collections is not None and plan.collection not in collections:
        return None     # (GET /health is an endpoint, not a collection)
    c, key = _dq(plan.collection), f"str({plan.id_param})"
    if plan.action is CrudAction.DELETE:
        done = (f"Response(status_code={status})" if status in NO_CONTENT
                else f'{{"deleted": {key}}}')
        return f"    store.delete({c}, {key})\n    return {done}"
    return {
        CrudAction.LIST: f"    return store.list({c})",
        CrudAction.CREATE: f"    return store.create({c}, _payload(body))",
        CrudAction.GET: f"    return store.get({c}, {key})",
        CrudAction.UPDATE: f"    return store.update({c}, {key}, _payload(body))",
    }[plan.action]


# ---------- What the spec expects from a handler

@dataclass
class HandlerSpec:
    name: str
    method: str                 # lw case
    route: str
    status: int
    params: list[tuple[str, str, bool]] = field(default_factory=list)  # (name, annotation, has default)
    returns: str = "Any"

    @property
    def signature(self) -> tuple:
        return tuple(self.params)

    @property
    def identity(self) -> tuple:
        # element of H* for the CR
        return (self.method, self.route, self.name, self.status, self.signature)

    def params_source(self) -> str:
        return ", ".join(f"{n}: {t} = None" if d else f"{n}: {t}" for n, t, d in self.params)


_PY_TYPES = {"integer": "int", "number": "float", "boolean": "bool", "string": "str"}


def expected_handler(path: str, method: str, operation: dict,
                     path_item: dict | None = None, stateful: bool = False) -> HandlerSpec:
    """
    build the handler required by the spec
    order: path, required query, required body, optional query, optional body
    """
    method = method.lower()
    path_params: list[tuple[str, str, bool]] = []
    required_q: list[tuple[str, str, bool]] = []
    optional_q: list[tuple[str, str, bool]] = []
    for p in effective_parameters(path_item or {}, operation):
        name = p.get("name")
        if not _usable_name(name):
            continue
        name = str(name)
        py_type = _PY_TYPES.get((p.get("schema") or {}).get("type", "str"), "str")
        if p.get("in") == "path":
            path_params.append((name, py_type, False))
        elif p.get("in") == "query":
            if p.get("required", False):
                required_q.append((name, py_type, False))
            else:
                optional_q.append((name, f"{py_type} | None", True))

    taken = {n for n, _, _ in path_params + required_q + optional_q}
    required_b: list[tuple[str, str, bool]] = []
    optional_b: list[tuple[str, str, bool]] = []
    body = None if "body" in taken else body_annotation(handler_name(path, method), operation)
    if body is not None:
        ann, req = body
        if req:
            required_b.append(("body", ann, False))
        else:
            optional_b.append(("body", f"{ann} | None", True))
    elif stateful and "body" not in taken:
        plan = stateful_plan(path, method)
        if plan and plan.action in (CrudAction.CREATE, CrudAction.UPDATE):
            optional_b.append(("body", "dict[str, Any] | None", True))

    status = success_status(operation, method)
    return HandlerSpec(
        name=handler_name(path, method),
        method=method,
        route=path,
        status=status,
        params=path_params + required_q + required_b + optional_q + optional_b,
        returns="Response" if status in NO_CONTENT else "Any",
    )


def expected_handlers(spec: dict, stateful: bool = False) -> list[HandlerSpec]:
    return [expected_handler(p, m, o, pi, stateful)
            for p, m, o, pi in iter_operations(spec.get("paths", {}))]


# ---------- Handler source


def default_logic_block(func_name: str) -> str:
    return (f"    # USER_LOGIC_START:{func_name}\n"
            f"    {LOGIC_PLACEHOLDER}\n"
            f"    # USER_LOGIC_END:{func_name}")


def render_handler(path: str, method: str, operation: dict,
                   path_item: dict | None = None, logic_block: str | None = None,
                   stateful: bool = False, collections: set[str] | None = None) -> str:
    """return the source of one handler"""
    h = expected_handler(path, method, operation, path_item, stateful)
    summary = _safe_text(operation.get("summary", "")) or _safe_text(f"{method.upper()} {path}")
    if summary.endswith('"'):
        summary += " "                  # separates it from the closing quotes
    block = logic_block if logic_block is not None else default_logic_block(h.name)
    response = ((_stateful_response(path, h.method, collections, h.status) if stateful else None)
                or _mock_response(operation, h))
    return (f"@app.{h.method}({_dq(h.route)}, status_code={h.status})\n"
            f"async def {h.name}({h.params_source()}) -> {h.returns}:\n"
            f'    """{summary}"""\n'
            f"{block}\n"
            f"\n"
            f"{response}")


# ---------- Support region (helpers, error and delay simulation, models)

SUPPORT_START = "# GENERATED_SUPPORT_START"
SUPPORT_END = "# GENERATED_SUPPORT_END"

SUPPORT_HELPERS = _template("support.py.tpl")

SUPPORT_SEED = "\n\n" + _template("seed.py.tpl")


def request_models(spec: dict) -> ModelRegistry:
    reg = ModelRegistry()
    for path, method, operation, _item in iter_operations(spec.get("paths", {})):
        body_annotation(handler_name(path, method), operation, reg)
    return reg


def response_checks(spec: dict) -> tuple[str, dict[str, str]]:
    """return (models source, {handler: annotation})"""
    reg = ModelRegistry(Direction.RESPONSE)
    checks: dict[str, str] = {}
    for path, method, operation, _item in iter_operations(spec.get("paths", {})):
        status = success_status(operation, method)
        if status in NO_CONTENT:
            continue
        name = handler_name(path, method)
        ann = response_annotation(name, response_schema(operation, status), reg)
        if ann:
            checks[name] = ann
    return reg.render(), checks


def render_support(spec: dict, stateful: bool) -> str:
    models = request_models(spec).render()
    resp_models, checks = response_checks(spec)
    parts = [SUPPORT_START + "\n", SUPPORT_HELPERS]
    if stateful:
        parts.append(SUPPORT_SEED)
    if models:
        parts.append("\n\n# Request body models (validation of incoming JSON)\n\n" + models)
    if checks:
        if resp_models:
            parts.append("\n\n# Response models (checking of outgoing JSON)\n\n" + resp_models)
        parts.append("\n\n_RESPONSE_CHECKS.update({\n" + "".join(
            f"    {_dq(name)}: TypeAdapter({ann}),\n" for name, ann in checks.items()) + "})\n")
    # keep the end marker attached to this statement so it isn't treated as part of the next handler
    parts.append("\n_GENERATED_SUPPORT = True  " + SUPPORT_END + "\n")
    return "".join(parts)


def replace_support(source: str, spec: dict, stateful: bool) -> str:
    """files without the region get it right after app = FastAPI(...)"""
    region = render_support(spec, stateful)
    if SUPPORT_START in source and SUPPORT_END in source:
        a = source.index(SUPPORT_START)
        b = source.index(SUPPORT_END) + len(SUPPORT_END)
        if b < len(source) and source[b] == "\n":
            b += 1
        return source[:a] + region + source[b:]
    end = _app_definition_end(source)
    if end is None:
        raise RuntimeError("cannot place the support region: 'app = FastAPI(...)' not found")
    return source[:end] + "\n\n" + region + "\n\n" + source[end:].lstrip("\n")


def _app_definition_end(source: str) -> int | None:
    for node in ast.parse(source).body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name) and node.targets[0].id == "app"):
            lines = source.splitlines(keepends=True)
            return sum(len(line) for line in lines[:node.end_lineno])
    return None


# ---------- generate

def _header(title: str, version: str) -> str:
    return "\n".join([
        '"""',
        f"Mock Service: {_safe_text(title)}",
        f"Specification Version: {_safe_text(version)}",
        "",
        "Generated by ApiMockSync. Write your code only between",
        "USER_LOGIC_START and USER_LOGIC_END: the rest of the file is",
        "regenerated when the specification changes.",
        '"""',
        "",
        "from fastapi import FastAPI, HTTPException, Response",
        "from typing import Any",
        "",
        "app = FastAPI(",
        f"    title={_dq(title)},",
        f"    version={_dq(str(version))},",
        ")",
        "",
        "",
        "",
    ])


def generate_mock_service(spec: dict, output_path: str, stateful: bool = False) -> None:
    title = spec.get("info", {}).get("title", "Mock Service")
    version = spec.get("info", {}).get("version", "1.0.0")
    paths = spec.get("paths", {})

    seen: dict[str, str] = {}
    blocks: list[str] = []
    colls = stateful_collections(paths)
    for path, method, operation, path_item in iter_operations(paths):
        name = handler_name(path, method)
        if name in seen:
            raise ValueError(f"Handler name collision: '{name}' for "
                             f"'{method.upper()} {path}' and '{seen[name]}'")
        seen[name] = f"{method.upper()} {path}"
        blocks.append(render_handler(path, method, operation, path_item,
                                     stateful=stateful, collections=colls))

    source = (_header(title, version)
              + render_support(spec, stateful) + "\n\n"
              + ((STORE_SOURCE + "\n\n") if stateful else "")
              + "".join(b + "\n\n\n" for b in blocks)
              + ENTRY_POINT)
    try:
        ast.parse(source)
    except SyntaxError as e:
        raise RuntimeError(f"Generated code contains a syntax error ({e}); file was not written") from e

    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(source, encoding="utf-8")
    log.info(f"[GENERATOR] Mock service generated: {output_path}")
    log.info(f"[GENERATOR] Number of endpoints: {len(blocks)}")


# ---------- Deployment (Docker img of the generated service)

DOCKER_PORT = 8000
DOCKER_PYTHON = "python:3.12-slim"
DOCKER_FALLBACK_VERSIONS = {"fastapi": "0.165.0", "uvicorn": "0.54.0"} #default


def render_requirements() -> str:
    from importlib.metadata import PackageNotFoundError, version
    lines = []
    for package, fallback in DOCKER_FALLBACK_VERSIONS.items():
        try:
            pinned = version(package)
        except PackageNotFoundError:
            pinned = fallback
        lines.append(f"{package}=={pinned}")
    return "\n".join(lines) + "\n"


def render_dockerfile(module: str, port: int = DOCKER_PORT) -> str:
    probe = (f"import urllib.request; "
             f"urllib.request.urlopen('http://127.0.0.1:{port}/openapi.json', timeout=3)")
    return (
        f"FROM {DOCKER_PYTHON}\n"
        "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1\n"
        "WORKDIR /app\n"
        "COPY requirements.txt .\n"
        "RUN pip install --no-cache-dir -r requirements.txt \\\n"
        " && useradd --create-home --uid 10001 mock\n"
        f"COPY {module}.py .\n"
        "USER mock\n"
        f"EXPOSE {port}\n"
        "HEALTHCHECK --interval=10s --timeout=5s --start-period=5s --retries=3 \\\n"
        f'  CMD ["python", "-c", "{probe}"]\n'
        f'CMD ["uvicorn", "{module}:app", "--host", "0.0.0.0", "--port", "{port}"]\n'
    )


def write_docker_files(service_path: str, port: int = DOCKER_PORT) -> list[Path]:
    """write Dockerfile, requirements.txt and .dockerignore next to the service
    only the service goes into the image
    """
    service = Path(service_path)
    contents = {
        "Dockerfile": render_dockerfile(service.stem, port),
        "requirements.txt": render_requirements(),
        ".dockerignore": f"*\n!requirements.txt\n!{service.name}\n",
    }
    written: list[Path] = []
    for name, text in contents.items():
        target = service.with_name(name)
        if target.exists():
            log.info(f"[GENERATOR] {target} already exists, kept as is")
            continue
        target.write_text(text, encoding="utf-8")
        written.append(target)
        log.info(f"[GENERATOR] Docker file written: {target}")
    return written