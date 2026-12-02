"""
JSON Schema (OpenAPI) helpers for the generator:

- `sample_value`      builds an example value from a schema (mock responses);
- `ModelRegistry`     turns request-body schemas into Pydantic model classes,
                      so FastAPI validates incoming bodies;
- `body_annotation`   the annotation of the `body` parameter of a handler.

allOf is merged into one schema, oneOf/anyOf become a Union (models) or the
first variant (samples). Recursion through $ref is cut by a reference stack.
"""

from __future__ import annotations

import ast
import json
import keyword
import pprint
import re

from src.diff_analyzer import _ref_of, flatten_schema

MAX_SAMPLE_DEPTH = 3
MAX_SAMPLE_PROPS = 20
HARD_SAMPLE_DEPTH = 8

_STRING_FORMATS = {
    "date-time": "2026-01-01T12:00:00Z",
    "date": "2026-01-01",
    "time": "12:00:00",
    "email": "user@example.com",
    "uri": "https://example.com",
    "url": "https://example.com",
    "uuid": "3fa85f64-5717-4562-b3fc-2c963f66afa6",
    "ipv4": "192.0.2.1",
    "ipv6": "2001:db8::1",
    "hostname": "example.com",
    "byte": "U3dhZ2dlciByb2Nrcw==",
    "binary": "",
    "password": "********",
}


def json_safe(value):
    """Spec values (YAML may give dates, jsonref gives proxies) -> plain JSON values."""
    return json.loads(json.dumps(value, default=str))


def _schema_type(s: dict):
    t = s.get("type")
    if isinstance(t, list):                       # OpenAPI 3.1: ["string", "null"]
        t = next((x for x in t if x != "null"), None)
    if t is None:
        if "properties" in s or "additionalProperties" in s:
            return "object"
        if "items" in s:
            return "array"
    return t


def _nullable(s: dict) -> bool:
    t = s.get("type")
    return bool(s.get("nullable")) or (isinstance(t, list) and "null" in t)


# ─────────────────────────────────────────
# Example values for mock responses
# ─────────────────────────────────────────

def sample_value(schema, depth: int = 0, stack: tuple = ()):
    """An example value that conforms to the schema (as far as type, format and enum go)."""
    if not isinstance(schema, dict):
        return None
    ref = _ref_of(schema)
    if ref:
        if ref in stack:                          # recursive schema: stop here
            return None
        stack = stack + (ref,)
    s = flatten_schema(schema)
    for key in ("example", "default", "const"):
        if key in s and s[key] is not None:
            return json_safe(s[key])
    if isinstance(s.get("examples"), list) and s["examples"]:
        return json_safe(s["examples"][0])
    if isinstance(s.get("enum"), list) and s["enum"]:
        return json_safe(s["enum"][0])
    for kw in ("oneOf", "anyOf"):
        if isinstance(s.get(kw), list) and s[kw]:
            return sample_value(s[kw][0], depth, stack)

    t = _schema_type(s)
    if t == "object":
        # optional properties: up to MAX_SAMPLE_PROPS and MAX_SAMPLE_DEPTH levels;
        # required ones always, so the example still matches the schema
        required = set(s.get("required") or [])
        if depth >= HARD_SAMPLE_DEPTH:
            return {}
        out = {}
        for i, (name, sub) in enumerate((s.get("properties") or {}).items()):
            if isinstance(sub, dict) and sub.get("writeOnly"):
                continue
            if name not in required and (depth >= MAX_SAMPLE_DEPTH or i >= MAX_SAMPLE_PROPS):
                continue
            value = sample_value(sub, depth + 1, stack)
            if value is None and name not in required:
                continue
            out[str(name)] = value
        return out
    if t == "array":
        if depth >= MAX_SAMPLE_DEPTH:
            return []
        item = sample_value(s.get("items"), depth + 1, stack)
        return [] if item is None else [item]
    if t == "string":
        text = _STRING_FORMATS.get(str(s.get("format")), "string")
        lo, hi = s.get("minLength"), s.get("maxLength")
        if isinstance(lo, int) and len(text) < lo:
            text = text + "x" * (lo - len(text))
        if isinstance(hi, int) and len(text) > hi:
            text = text[:hi]
        return text
    if t in ("integer", "number"):
        lo, hi = s.get("minimum"), s.get("maximum")
        v = lo if isinstance(lo, (int, float)) else (hi if isinstance(hi, (int, float)) and hi < 1 else 1)
        return int(v) if t == "integer" else float(v)
    if t == "boolean":
        return True
    return None


def python_literal(value, indent: int) -> str:
    """Source text of a value; continuation lines are indented to `indent` columns."""
    text = pprint.pformat(value, width=88, sort_dicts=False)
    return text.replace("\n", "\n" + " " * indent)


# ─────────────────────────────────────────
# Names
# ─────────────────────────────────────────

def camel(text: str) -> str:
    parts = [p for p in re.split(r"[^0-9A-Za-z]+", str(text)) if p]
    name = "".join(p[:1].upper() + p[1:] for p in parts) or "Schema"
    return ("M" + name) if name[0].isdigit() else name


def model_name_for_ref(ref: str) -> str:
    return camel(ref.rsplit("/", 1)[-1]) + "Model"


def body_model_name(func_name: str) -> str:
    return camel(func_name) + "BodyModel"


_RESERVED_FIELDS = {"model_config", "model_fields", "schema", "json", "dict", "copy",
                    "construct", "validate", "parse_obj", "parse_raw", "fields",
                    "update_forward_refs", "schema_json", "from_orm"}


def field_name(prop: str) -> str:
    name = re.sub(r"[^0-9A-Za-z_]", "_", str(prop)).lstrip("_") or "field"
    if name[0].isdigit():
        name = "f_" + name
    if keyword.iskeyword(name) or name in _RESERVED_FIELDS or name.startswith("model_"):
        name += "_"
    return name


# ─────────────────────────────────────────
# Pydantic models for request bodies
# ─────────────────────────────────────────

def _is_object_like(s: dict) -> bool:
    s = flatten_schema(s)
    return _schema_type(s) == "object" and bool(s.get("properties"))


class ModelRegistry:
    """
    Collects model classes needed by request bodies (mode "request") or by
    responses (mode "response"); renders them in order. The modes differ in
    names (PetModel / PetResponseModel) and in readOnly / writeOnly fields:
    a client does not send readOnly fields, a server does not return writeOnly ones.
    """

    def __init__(self, mode: str = "request") -> None:
        self.mode = mode
        self.classes: dict[str, str] = {}      # name -> source
        self._building: set[str] = set()

    def _ref_name(self, ref: str) -> str:
        name = model_name_for_ref(ref)
        return name if self.mode == "request" else name[:-5] + "ResponseModel"

    # type expression of a schema; registers model classes on the way
    def type_expr(self, schema, hint: str, stack: tuple = ()) -> str:
        if not isinstance(schema, dict):
            return "Any"
        ref = _ref_of(schema)
        if ref and _is_object_like(schema):
            name = self._ref_name(ref)
            if ref not in stack:
                self.need(name, schema, stack + (ref,))
            return name
        if ref:
            if ref in stack:
                return "Any"
            stack = stack + (ref,)
        s = flatten_schema(schema)
        expr = self._plain_expr(s, hint, stack)
        return f"{expr} | None" if _nullable(s) and expr != "Any" else expr

    def _plain_expr(self, s: dict, hint: str, stack: tuple) -> str:
        for kw in ("oneOf", "anyOf"):
            if isinstance(s.get(kw), list) and s[kw]:
                opts = []
                for i, v in enumerate(s[kw]):
                    e = self.type_expr(v, f"{hint}Option{i + 1}", stack)
                    if e not in opts:
                        opts.append(e)
                return opts[0] if len(opts) == 1 else "Union[" + ", ".join(opts) + "]"
        enum = s.get("enum")
        if isinstance(enum, list) and enum and all(
                isinstance(v, (str, int, bool)) and not isinstance(v, float) for v in enum):
            return "Literal[" + ", ".join(repr(v) for v in enum) + "]"
        t = _schema_type(s)
        if t == "string":
            return "str"
        if t == "integer":
            return "int"
        if t == "number":
            return "float"
        if t == "boolean":
            return "bool"
        if t == "array":
            return f"list[{self.type_expr(s.get('items'), hint + 'Item', stack)}]"
        if t == "object":
            if s.get("properties"):
                name = hint if hint.endswith("Model") else hint + "Model"
                self.need(name, s, stack)
                return name
            ap = s.get("additionalProperties")
            if isinstance(ap, dict) and ap:
                return f"dict[str, {self.type_expr(ap, hint + 'Value', stack)}]"
            return "dict[str, Any]"
        return "Any"

    def need(self, name: str, schema: dict, stack: tuple) -> None:
        if name in self.classes or name in self._building:
            return
        self._building.add(name)
        s = flatten_schema(schema)
        required = set(s.get("required") or [])
        lines = [f"class {name}(BaseModel):",
                 '    model_config = ConfigDict(extra="allow", populate_by_name=True)']
        used: set[str] = set()
        base = name[:-5] if name.endswith("Model") else name
        for prop, sub in (s.get("properties") or {}).items():
            fname = field_name(prop)
            while fname in used:
                fname += "_"
            used.add(fname)
            ann = self.type_expr(sub, base + camel(prop), stack)
            # readOnly fields are set by the server, a client does not send them
            skip_flag = "readOnly" if self.mode == "request" else "writeOnly"
            req = prop in required and not (isinstance(sub, dict) and sub.get(skip_flag))
            alias = f"alias={json.dumps(str(prop), ensure_ascii=False)}" if fname != prop else ""
            if req:
                default = f" = Field({alias})" if alias else ""
                lines.append(f"    {fname}: {json.dumps(ann)}{default}")
            else:
                opt = ann if ann.endswith("| None") or ann == "Any" else f"{ann} | None"
                default = f" = Field(default=None, {alias})" if alias else " = None"
                lines.append(f"    {fname}: {json.dumps(opt)}{default}")
        self._building.discard(name)
        self.classes[name] = "\n".join(lines)

    def render(self) -> str:
        if not self.classes:
            return ""
        names = list(self.classes)
        body = "\n\n\n".join(self.classes[n] for n in names)
        rebuild = "\n".join(f"{n}.model_rebuild()" for n in names)
        return body + "\n\n\n" + rebuild + "\n"


# ─────────────────────────────────────────
# The `body` parameter of a handler
# ─────────────────────────────────────────

JSON_MIME = re.compile(r"^application/(.+\+)?json$|^\*/\*$")


def json_body_schema(operation: dict):
    """(schema, required) of a JSON request body, or None."""
    rb = (operation or {}).get("requestBody")
    if not isinstance(rb, dict):
        return None
    for mime, media in (rb.get("content") or {}).items():
        if JSON_MIME.match(str(mime)) and isinstance(media, dict) and isinstance(media.get("schema"), dict):
            return media["schema"], bool(rb.get("required", False))
    return None


def _canon(expr: str) -> str:
    """The same text `ast.unparse` gives, so the verifier compares like with like."""
    return ast.unparse(ast.parse(expr, mode="eval"))


def body_annotation(func_name: str, operation: dict, registry: ModelRegistry | None = None):
    """
    (annotation, required) of the `body` parameter, or None when the operation
    has no JSON body FastAPI can validate as a body (e.g. a bare string).
    """
    found = json_body_schema(operation)
    if found is None:
        return None
    schema, required = found
    reg = registry or ModelRegistry()
    s = flatten_schema(schema)
    t = _schema_type(s)
    variants = s.get("oneOf") or s.get("anyOf")
    if isinstance(variants, list) and variants:
        if not all(isinstance(v, dict) and _is_object_like(v) for v in variants):
            return None
    elif t not in ("object", "array"):
        return None
    expr = reg.type_expr(schema, body_model_name(func_name))
    if expr == "Any":
        return None
    expr = expr.removesuffix(" | None")
    return _canon(expr), required


def response_annotation(func_name: str, schema, registry: ModelRegistry):
    """Annotation that validates a response body, or None when there is nothing to check."""
    if not isinstance(schema, dict):
        return None
    expr = registry.type_expr(schema, camel(func_name) + "ResponseModel")
    return None if expr == "Any" else expr
