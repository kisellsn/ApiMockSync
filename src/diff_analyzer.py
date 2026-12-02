"""Semantic diff of two OpenAPI versions. Every change is BREAKING or NON-BREAKING"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from urllib.parse import unquote, urlparse

import jsonref
import yaml


# --------- Kinds of changes

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")


class ChangeKind(Enum):
    BREAKING = "BREAKING"
    NON_BREAKING = "NON-BREAKING"


class Operation(Enum):
    ADD = "ADD"
    REMOVE = "REMOVE"
    MODIFY = "MODIFY"


class ChangeTarget(Enum):
    ENDPOINT = "ENDPOINT"
    PARAMETER = "PARAMETER"
    SCHEMA = "SCHEMA"
    REQUEST_BODY = "REQUEST_BODY"
    RESPONSE = "RESPONSE"


class Direction(Enum):
    REQUEST = "request"
    RESPONSE = "response"
    BOTH = "both"           # component schemas, used in both directions


B, N = ChangeKind.BREAKING, ChangeKind.NON_BREAKING     # short names for the many rules below


@dataclass
class ApiChange:
    kind: ChangeKind
    operation: Operation
    target: ChangeTarget
    path: str                   # the endpoint path, or #/components/schemas/<name>
    method: str                 # GET, POST, ... or "SCHEMA"
    description: str
    details: dict = field(default_factory=dict)     # (old_path, renamed_from etc)

    def __str__(self) -> str:
        return (f"[{self.kind.value:<12}] {self.operation.value:<6} {self.method:<8} "
                f"{self.path:<30} — {self.description}")

    def to_dict(self) -> dict:
        return {"kind": self.kind.value, "operation": self.operation.value,
                "target": self.target.value, "method": self.method, "path": self.path,
                "description": self.description, "details": self.details}


def _schema_change(kind, op, name: str, description: str, **details) -> ApiChange:
    return ApiChange(kind, op, ChangeTarget.SCHEMA, f"#/components/schemas/{name}",
                     "SCHEMA", description, details)


# --------- Loading a spec

def _local_ref_loader(uri: str):
    """loads the target of a $ref to another file (only local)"""
    u = urlparse(uri)
    if u.scheme not in ("", "file"):
        raise ValueError(f"remote $ref is not allowed: {uri}")
    path = Path(unquote(u.path))
    if path.suffix.lower() not in (".yaml", ".yml", ".json"):
        raise ValueError(f"$ref must point to a .yaml/.yml/.json file: {path}")
    if not path.is_file():
        raise ValueError(f"referenced file not found: {path}")
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_spec(filepath: str) -> dict:
    with open(filepath, encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    if not isinstance(raw, dict) or "paths" not in raw:
        raise ValueError(f"'{filepath}' is not an OpenAPI specification: "
                         f"the 'paths' section is missing")
    try:
        return jsonref.replace_refs(raw, base_uri=Path(filepath).resolve().as_uri(),
                                    loader=_local_ref_loader, lazy_load=False)
    except jsonref.JsonRefError as e:
        raise ValueError(f"Cannot resolve $ref in '{filepath}': {e}") from e


# --------- Parameters

def effective_parameters(path_item: dict | None, operation: dict | None) -> list[dict]:
    # operation-level params override path-level ones with the same (name, in)
    merged: dict[tuple, dict] = {}
    for source in ((path_item or {}).get("parameters"), (operation or {}).get("parameters")):
        for p in source or []:
            merged[(p.get("name"), p.get("in"))] = p
    return list(merged.values())


def _params_to_dict(params: list | None) -> dict:
    return {(p["name"], p.get("in")): p for p in params or []}


def _param_type(p: dict) -> str | None:
    return (p.get("schema") or {}).get("type")


def detect_param_renames(d1: dict, d2: dict, old_path: str | None,
                         new_path: str | None) -> dict[tuple, tuple]:
    """detects renamed parameters? returns {old_key: new_key}
    path params by position, others if one disappeared and one appeared
    """
    removed = [k for k in d1 if k not in d2]
    added = [k for k in d2 if k not in d1]
    renames: dict[tuple, tuple] = {}
    if old_path and new_path:
        n1 = re.findall(r"\{([^{}]+)\}", old_path)
        n2 = re.findall(r"\{([^{}]+)\}", new_path)
        if len(n1) == len(n2):
            for a, b in zip(n1, n2, strict=True):
                ka, kb = (a, "path"), (b, "path")
                if a != b and ka in removed and kb in added:
                    renames[ka] = kb
    for loc in ("query", "header", "cookie"):
        r = [k for k in removed if k[1] == loc and k not in renames]
        a = [k for k in added if k[1] == loc and k not in renames.values()]
        if len(r) == 1 and len(a) == 1:
            p1, p2 = d1[r[0]], d2[a[0]]
            if (_param_type(p1) == _param_type(p2)
                    and bool(p1.get("required")) == bool(p2.get("required"))):
                renames[r[0]] = a[0]
    return renames


def diff_parameters(path: str, method: str, params_v1: list | None,
                    params_v2: list | None, old_path: str | None = None) -> list[ApiChange]:
    d1, d2 = _params_to_dict(params_v1), _params_to_dict(params_v2)
    renames = detect_param_renames(d1, d2, old_path or path, path)
    out: list[ApiChange] = []

    def add(kind, op, description, details=None):
        out.append(ApiChange(kind, op, ChangeTarget.PARAMETER, path, method, description,
                             details or {}))

    for ka, kb in renames.items():
        add(N if ka[1] == "path" else B, Operation.MODIFY,
            f"Parameter '{ka[0]}' renamed to '{kb[0]}' ({ka[1]})",
            {"renamed_from": ka[0], "renamed_to": kb[0], "in": ka[1]})
        t1, t2 = _param_type(d1[ka]), _param_type(d2[kb])
        if t1 and t2 and t1 != t2:
            add(B, Operation.MODIFY, f"Parameter '{kb[0]}': type changed '{t1}' → '{t2}'")

    for key in d1:
        if key not in d2 and key not in renames:
            add(B, Operation.REMOVE, f"Parameter '{key[0]}' deleted")

    renamed_new = set(renames.values())
    for key, param in d2.items():
        if key not in d1 and key not in renamed_new:
            required = param.get("required", False)
            add(B if required else N, Operation.ADD,
                f"Parameter '{key[0]}' added ({'required' if required else 'optional'})")

    for key in (k for k in d1 if k in d2):           # parameters both versions have
        name, p1, p2 = key[0], d1[key], d2[key]
        r1, r2 = p1.get("required", False), p2.get("required", False)
        if r1 != r2:
            add(B if r2 else N, Operation.MODIFY, f"Parameter '{name}': 'required' changed {r1} → {r2}")
        t1, t2 = _param_type(p1), _param_type(p2)
        if t1 and t2 and t1 != t2:
            add(B, Operation.MODIFY, f"Parameter '{name}': type changed '{t1}' → '{t2}'")
    return out


# --------- Schema helpers

_MAX_DEPTH = 3          # max depth of inline schema comparison


def ref_of(schema) -> str | None:
    """return the $ref a schema was resolved from"""
    if not isinstance(schema, dict):
        return None
    ref = getattr(schema, "__reference__", None)
    if isinstance(ref, dict) and "$ref" in ref:
        return ref["$ref"]
    r = schema.get("$ref")
    return r if isinstance(r, str) else None


def ref_name(ref: str) -> str:
    """#/components/schemas/User -> User"""
    return ref.rsplit("/", 1)[-1]


def flatten_schema(schema, _depth: int = 0):
    """merge allOf into one schema"""
    if not isinstance(schema, dict) or "allOf" not in schema or _depth > 8:
        return schema
    out = {k: v for k, v in schema.items() if k != "allOf"}
    props = dict(out.get("properties") or {})
    req = list(out.get("required") or [])
    for raw_part in schema.get("allOf") or []:
        part = flatten_schema(raw_part, _depth + 1)
        if not isinstance(part, dict):
            continue
        for k, v in part.items():
            if k == "properties" and isinstance(v, dict):
                for pk, pv in v.items():
                    props.setdefault(pk, pv)
            elif k == "required" and isinstance(v, list):
                req += [r for r in v if r not in req]
            else:
                out.setdefault(k, v)
    if props:
        out["properties"] = props
        out.setdefault("type", "object")
    if req:
        out["required"] = req
    return out


def _variant_key(schema) -> str:
    ref = ref_of(schema)
    if ref:
        return ref_name(ref)
    if not isinstance(schema, dict):
        return repr(schema)
    s = flatten_schema(schema)
    if s.get("title"):
        return f"'{s['title']}'"
    props = sorted((s.get("properties") or {}).keys())
    return f"{s.get('type', 'any')}{{{','.join(props)}}}" if props else str(s.get("type", "any"))


def _schema_fp(schema, depth: int = 0) -> str:
    if not isinstance(schema, dict):
        return "?"
    ref = ref_of(schema)
    if ref:
        return "ref:" + ref_name(ref)
    schema = flatten_schema(schema)
    t = schema.get("type") or ("object" if "properties" in schema else "any")
    if depth >= 2:
        return str(t)
    if t == "array":
        return f"array<{_schema_fp(schema.get('items'), depth + 1)}>"
    props = schema.get("properties") or {}
    if isinstance(props, dict) and props:
        inner = ",".join(f"{k}:{_schema_fp(v, depth + 1)}" for k, v in sorted(props.items()))
        return f"object{{{inner}}}"
    for kw in ("oneOf", "anyOf"):
        if isinstance(schema.get(kw), list):
            return f"{kw}[" + "|".join(sorted(_variant_key(x) for x in schema[kw])) + "]"
    return str(t)


def detect_field_renames(props_v1: dict, props_v2: dict,
                         req_v1: set, req_v2: set) -> dict[str, str]:
    """returns {old: new} if one property disappeared and one with the same shape appeared"""
    gone = [n for n in props_v1 if n not in props_v2]
    new = [n for n in props_v2 if n not in props_v1]
    if len(gone) != 1 or len(new) != 1:
        return {}
    a, b = gone[0], new[0]
    if _schema_fp(props_v1[a]) != _schema_fp(props_v2[b]) or (a in req_v1) != (b in req_v2):
        return {}
    return {a: b}


# --------- Comparing schemas

def _enum_set(schema: dict) -> set | None:
    e = schema.get("enum")
    return {repr(v) for v in e} if isinstance(e, list) else None


def _node_changes(a: dict, b: dict, label: str, direction: Direction):
    """compares type, format and enum"""
    resp = direction is Direction.RESPONSE
    ta, tb = a.get("type"), b.get("type")
    if ta and tb and ta != tb:
        yield B, f"{label}: type changed '{ta}' → '{tb}'", {}
    fa, fb = a.get("format"), b.get("format")
    if fa and fb and fa != fb:
        yield B, f"{label}: format changed '{fa}' → '{fb}'", {}
    ea, eb = _enum_set(a), _enum_set(b)
    if ea is not None and eb is not None and ea != eb:
        if ea - eb:
            yield (N if resp else B), f"{label}: enum values removed {sorted(ea - eb)}", {}
        if eb - ea:
            yield (B if resp else N), f"{label}: enum values added {sorted(eb - ea)}", {}
    elif ea is None and eb is not None:
        yield (N if resp else B), f"{label}: enum restriction added", {}
    elif ea is not None and eb is None:
        yield (B if resp else N), f"{label}: enum restriction removed", {}


def _composition_changes(a: dict, b: dict, label: str, direction: Direction, depth: int):
    """compares oneOf/anyOf variants
    added oneOf/anyOf variant is breaking in a response, removed one in a request
    """
    resp = direction is Direction.RESPONSE
    for kw in ("oneOf", "anyOf"):
        va, vb = a.get(kw), b.get(kw)
        if va is None and vb is None:
            continue
        if not isinstance(va, list) or not isinstance(vb, list):
            yield B, f"{label}: '{kw}' composition {'added' if va is None else 'removed'}", {}
            continue
        ka, kb = [_variant_key(x) for x in va], [_variant_key(x) for x in vb]
        for k in ka:
            if k not in kb:
                yield (N if resp else B), f"{label}: {kw} variant {k} removed", {}
        for k in kb:
            if k not in ka:
                yield (B if resp else N), f"{label}: {kw} variant {k} added", {}
        if depth < _MAX_DEPTH:
            for x in va:
                kx = _variant_key(x)
                if kx in kb and not ref_of(x):
                    y = vb[kb.index(kx)]
                    yield from _walk_schema(x, y, f"{label}<{kw}:{kx}>", direction, depth + 1)


def _walk_schema(a, b, label: str, direction: Direction, depth: int = 0):
    """a $ref is compared by name, its content once in components"""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return
    ra, rb = ref_of(a), ref_of(b)
    if ra or rb:
        if ra != rb:
            yield B, f"{label}: schema reference changed '{ra or 'inline'}' → '{rb or 'inline'}'", {}
        return

    a, b = flatten_schema(a), flatten_schema(b)
    yield from _node_changes(a, b, label, direction)
    yield from _composition_changes(a, b, label, direction, depth)
    if depth >= _MAX_DEPTH:
        return

    resp, req = direction is Direction.RESPONSE, direction is Direction.REQUEST
    pa, pb = a.get("properties") or {}, b.get("properties") or {}
    ra_, rb_ = set(a.get("required") or []), set(b.get("required") or [])
    if pa or pb:
        renames = detect_field_renames(pa, pb, ra_, rb_)
        for old, new in renames.items():
            yield B, f"{label}: property '{old}' renamed to '{new}'", \
                {"renamed_from": old, "renamed_to": new, "top_level": depth == 0}
        for name in sorted(pa.keys() - pb.keys() - renames.keys()):
            yield (B if resp else N), f"{label}: property '{name}' removed", {}
        for name in sorted(pb.keys() - pa.keys() - set(renames.values())):
            if req and name in rb_:
                yield B, f"{label}: required property '{name}' added", {}
            else:
                yield N, f"{label}: property '{name}' added" + (" (required)" if name in rb_ else ""), {}
        for name in sorted(pa.keys() & pb.keys()):
            was, now = name in ra_, name in rb_
            if was != now:
                kind = (B if now else N) if req else (N if now else B)
                yield kind, f"{label}: property '{name}' required {was} → {now}", {}
            yield from _walk_schema(pa[name], pb[name], f"{label}.{name}", direction, depth + 1)
    ia, ib = a.get("items"), b.get("items")
    if ia is not None and ib is not None:
        yield from _walk_schema(ia, ib, f"{label}[]", direction, depth + 1)


def _content_changes(c1: dict | None, c2: dict | None, label: str, direction: Direction,
                     removed_kind: ChangeKind):
    c1, c2 = c1 or {}, c2 or {}
    for mime in sorted(c1.keys() - c2.keys()):
        yield Operation.REMOVE, removed_kind, f"{label}: media type '{mime}' removed", {}
    for mime in sorted(c2.keys() - c1.keys()):
        yield Operation.ADD, N, f"{label}: media type '{mime}' added", {}
    for mime in sorted(c1.keys() & c2.keys()):
        s1, s2 = (c1[mime] or {}).get("schema"), (c2[mime] or {}).get("schema")
        if s1 is not None and s2 is not None:
            for kind, desc, details in _walk_schema(s1, s2, f"{label} [{mime}]", direction):
                yield Operation.MODIFY, kind, desc, details


def diff_request_body(path: str, method: str, op1: dict, op2: dict) -> list[ApiChange]:
    rb1, rb2 = op1.get("requestBody"), op2.get("requestBody")
    out: list[ApiChange] = []

    def add(op, kind, desc, details=None):
        out.append(ApiChange(kind, op, ChangeTarget.REQUEST_BODY, path, method, desc,
                             dict(details or {})))

    if rb1 is None:
        if rb2 is not None:
            req = bool(rb2.get("required", False))
            add(Operation.ADD, B if req else N,
                f"Request body added ({'required' if req else 'optional'})")
        return out
    if rb2 is None:
        add(Operation.REMOVE, N, "Request body removed")
        return out
    r1, r2 = bool(rb1.get("required", False)), bool(rb2.get("required", False))
    if r1 != r2:
        add(Operation.MODIFY, B if r2 else N, f"Request body: 'required' changed {r1} → {r2}")
    for op, kind, desc, details in _content_changes(rb1.get("content"), rb2.get("content"),
                                                    "Request body", Direction.REQUEST, B):
        add(op, kind, desc, details)
    return out


def _is_success(code: str) -> bool:
    return code.startswith("2") or code == "default"


def diff_responses(path: str, method: str, op1: dict, op2: dict) -> list[ApiChange]:
    r1 = {str(k): v for k, v in (op1.get("responses") or {}).items()}
    r2 = {str(k): v for k, v in (op2.get("responses") or {}).items()}
    out: list[ApiChange] = []

    def add(op, kind, desc, details=None):
        out.append(ApiChange(kind, op, ChangeTarget.RESPONSE, path, method, desc,
                             dict(details or {})))

    for code in sorted(r1.keys() - r2.keys()):
        add(Operation.REMOVE, B if _is_success(code) else N, f"Response {code} removed")
    for code in sorted(r2.keys() - r1.keys()):
        add(Operation.ADD, N, f"Response {code} added")
    for code in sorted(r1.keys() & r2.keys()):
        a, b = r1[code] or {}, r2[code] or {}
        for op, kind, desc, details in _content_changes(
                a.get("content"), b.get("content"), f"Response {code}", Direction.RESPONSE,
                B if _is_success(code) else N):
            add(op, kind, desc, details)
    return out


def diff_schemas(schemas_v1: dict, schemas_v2: dict) -> list[ApiChange]:
    changes: list[ApiChange] = []
    for name, raw_v2 in schemas_v2.items():
        if name not in schemas_v1:
            changes.append(_schema_change(N, Operation.ADD, name, f"Schema '{name}' added"))
            continue
        s1, s2 = flatten_schema(schemas_v1[name]), flatten_schema(raw_v2)
        req1, req2 = set(s1.get("required", [])), set(s2.get("required", []))
        props1, props2 = s1.get("properties", {}), s2.get("properties", {})

        # type / format / enum of the schema itself and of the properties both versions have
        nodes = [(s1, s2, f"Schema '{name}'")]
        nodes += [(props1[p], props2[p], f"Schema '{name}'.{p}")
                  for p in sorted(props1.keys() & props2.keys())]
        for idx, (a, b, label) in enumerate(nodes):
            if not isinstance(a, dict) or not isinstance(b, dict):
                continue
            if ref_of(a) or ref_of(b):
                if idx and ref_of(a) != ref_of(b):
                    changes.append(_schema_change(B, Operation.MODIFY, name,
                                                  f"{label}: schema reference changed"))
                continue
            found = list(_node_changes(a, b, label, Direction.BOTH))
            if idx == 0:
                found += list(_composition_changes(a, b, label, Direction.BOTH, 0))
            changes += [_schema_change(kind, Operation.MODIFY, name, desc)
                        for kind, desc, _ in found]

        renames = detect_field_renames(props1, props2, req1, req2)
        for a, b in renames.items():
            changes.append(_schema_change(B, Operation.MODIFY, name,
                                          f"Field '{a}' renamed to '{b}' in schema '{name}'",
                                          renamed_from=a, renamed_to=b, schema=name))
        for f in sorted(req2 - req1 - set(renames.values())):
            changes.append(_schema_change(B, Operation.ADD, name,
                                          f"Field '{f}' has become required in schema '{name}'"))
        for f in props1:
            if f not in props2 and f not in renames:
                changes.append(_schema_change(B, Operation.REMOVE, name,
                                              f"Field '{f}' removed from schema '{name}'"))
        for f in props2:
            if f not in props1 and f not in req2 and f not in renames.values():
                changes.append(_schema_change(N, Operation.ADD, name,
                                              f"Field '{f}' added (optional) to schema '{name}'"))

    for name in schemas_v1:
        if name not in schemas_v2:
            changes.append(_schema_change(B, Operation.REMOVE, name,
                                          f"Schema '{name}' deleted"))
    return changes


# --------- Moved endpoints

MOVE_THRESHOLD = 0.6        # min similarity of operation features
MOVE_MARGIN = 0.1           # required lead of the best candidate over the next one
MOVE_MIN_FEATURES = 3       # fewer features give too little evidence


def operation_features(path: str, operation: dict, path_item: dict | None) -> set[str]:
    """ features that do not depend on the URL"""
    op = operation or {}
    f: set[str] = set()
    if op.get("operationId"):
        f.add(f"opid:{op['operationId']}")
    for key in ("summary", "description"):
        if op.get(key):
            f.add(f"{key}:" + " ".join(str(op[key]).lower().split()))
    for t in op.get("tags") or []:
        f.add(f"tag:{t}")
    names = re.findall(r"\{([^{}]+)\}", path)
    for p in effective_parameters(path_item, op):
        t = _param_type(p) or "any"
        if p.get("in") == "path":
            pos = names.index(p.get("name")) if p.get("name") in names else -1
            f.add(f"pathparam:{pos}:{t}")
        else:
            f.add(f"param:{p.get('in')}:{p.get('name')}:{t}:{bool(p.get('required'))}")
    rb = op.get("requestBody")
    if isinstance(rb, dict):
        for mime, c in (rb.get("content") or {}).items():
            f.add(f"body:{mime}:{_schema_fp((c or {}).get('schema'))}")
    for code, r in (op.get("responses") or {}).items():
        content = ((r or {}).get("content") or {}) if isinstance(r, dict) else {}
        if not content:
            f.add(f"resp:{code}")
        for mime, c in content.items():
            f.add(f"resp:{code}:{mime}:{_schema_fp((c or {}).get('schema'))}")
    return f


def similarity(f1: set[str], f2: set[str]) -> float:
    # Jaccard index
    union = f1 | f2
    return len(f1 & f2) / len(union) if union else 0.0


def match_moved_endpoints(removed: list[tuple], added: list[tuple],
                          threshold: float = MOVE_THRESHOLD,
                          margin: float = MOVE_MARGIN) -> list[tuple[int, int, float]]:
    """match removed ops with added ones that are the same operation
    returns [(removed_index, added_index, similarity)], best pairs first
    """
    feats_r = [operation_features(p, o, pi) for p, _, o, pi in removed]
    feats_a = [operation_features(p, o, pi) for p, _, o, pi in added]
    scores: dict[tuple[int, int], float] = {}
    by_removed: dict[int, list[tuple[int, float]]] = {}     # i -> [(j, score)]
    by_added: dict[int, list[tuple[int, float]]] = {}       # j -> [(i, score)]
    for i, (_, mr, _, _) in enumerate(removed):
        if len(feats_r[i]) < MOVE_MIN_FEATURES:
            continue
        for j, (_, ma, _, _) in enumerate(added):
            if ma == mr and len(feats_a[j]) >= MOVE_MIN_FEATURES:
                sc = similarity(feats_r[i], feats_a[j])
                if sc >= threshold:
                    scores[(i, j)] = sc
                    by_removed.setdefault(i, []).append((j, sc))
                    by_added.setdefault(j, []).append((i, sc))

    pairs: list[tuple[int, int, float]] = []
    used_r: set[int] = set()
    used_a: set[int] = set()
    for (i, j), sc in sorted(scores.items(), key=lambda kv: -kv[1]):
        if i in used_r or j in used_a:
            continue
        rivals = [v for y, v in by_removed[i] if y != j and y not in used_a]
        rivals += [v for x, v in by_added[j] if x != i and x not in used_r]
        if rivals and max(rivals) > sc - margin:
            continue                    # ambiguous: left as REMOVE + ADD
        pairs.append((i, j, round(sc, 3)))
        used_r.add(i)
        used_a.add(j)
    return pairs


# --------- Paths

def _operation_changes(path_v2: str, method: str, op1: dict, op2: dict,
                       item1: dict | None, item2: dict | None,
                       old_path: str | None = None) -> list[ApiChange]:
    m = method.upper()
    return (diff_parameters(path_v2, m, effective_parameters(item1, op1),
                            effective_parameters(item2, op2), old_path=old_path)
            + diff_request_body(path_v2, m, op1, op2)
            + diff_responses(path_v2, m, op1, op2))


def _normalize_path(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "{}", path)


def diff_paths(paths_v1: dict, paths_v2: dict, detect_moves: bool = True,
               move_threshold: float = MOVE_THRESHOLD) -> list[ApiChange]:
    v1 = {_normalize_path(p): (p, item) for p, item in paths_v1.items()}
    v2 = {_normalize_path(p): (p, item) for p, item in paths_v2.items()}

    changes: list[ApiChange | tuple[Operation, int]] = []
    removed: list[tuple] = []          # (path, method, operation, path_item, description)
    added: list[tuple] = []

    def remove(path, method, item, desc):
        changes.append((Operation.REMOVE, len(removed)))
        removed.append((path, method, item[method], item, desc))

    def add(path, method, item, desc):
        changes.append((Operation.ADD, len(added)))
        added.append((path, method, item[method], item, desc))

    for key, (path, item) in v1.items():
        if key not in v2:
            for method in item:
                if method in HTTP_METHODS:
                    remove(path, method, item, "Endpoint deleted")

    for key, (path2, item2) in v2.items():
        if key not in v1:
            for method in item2:
                if method in HTTP_METHODS:
                    add(path2, method, item2, "New endpoint (new path)")
            continue
        path1, item1 = v1[key]
        if path1 != path2:              # same route, other names of path params
            for method in item2:
                if method in HTTP_METHODS and method in item1:
                    changes.append(ApiChange(N, Operation.MODIFY, ChangeTarget.ENDPOINT,
                                             path2, method.upper(),
                                             f"Path template renamed: {path1} → {path2}",
                                             {"old_path": path1}))
        for method in item1:
            if method in HTTP_METHODS and method not in item2:
                remove(path1, method, item1, "Operation deleted (path still exists)")
        for method, op2 in item2.items():
            if method not in HTTP_METHODS:
                continue
            op1 = item1.get(method)
            if op1 is None:
                add(path2, method, item2, "New endpoint on an existing path")
            else:
                changes += _operation_changes(path2, method, op1, op2, item1, item2, old_path=path1)

    pairs = (match_moved_endpoints([r[:4] for r in removed], [a[:4] for a in added], move_threshold)
             if detect_moves else [])
    moved_r = {i for i, _, _ in pairs}
    moved_a = {j: (i, sc) for i, j, sc in pairs}

    out: list[ApiChange] = []
    for c in changes:
        if isinstance(c, ApiChange):
            out.append(c)
            continue
        side, idx = c
        if side is Operation.REMOVE:
            if idx not in moved_r:
                path, method, *_, desc = removed[idx]
                out.append(ApiChange(B, Operation.REMOVE, ChangeTarget.ENDPOINT,
                                     path, method.upper(), desc))
            continue
        path, method, op2, item2, desc = added[idx]
        if idx not in moved_a:
            out.append(ApiChange(N, Operation.ADD, ChangeTarget.ENDPOINT, path, method.upper(), desc))
            continue
        i, sc = moved_a[idx]
        old_path, _, op1, item1, _ = removed[i]
        out.append(ApiChange(B,                       # clients still call the old URL
                             Operation.MODIFY, ChangeTarget.ENDPOINT, path, method.upper(),
                             f"Endpoint moved: {old_path} → {path} (similarity {sc:.2f})",
                             {"old_path": old_path, "moved": True, "similarity": sc}))
        out += _operation_changes(path, method, op1, op2, item1, item2, old_path=old_path)
    return out


# --------- Entry points

def analyze(spec_v1: dict, spec_v2: dict, detect_moves: bool = True,
            move_threshold: float = MOVE_THRESHOLD) -> list[ApiChange]:
    """with detect_moves a moved operation is one MODIFY change with old_path"""
    changes = diff_paths(spec_v1.get("paths", {}), spec_v2.get("paths", {}),
                         detect_moves, move_threshold)
    changes += diff_schemas((spec_v1.get("components") or {}).get("schemas", {}),
                            (spec_v2.get("components") or {}).get("schemas", {}))
    return changes


def print_report(changes: list[ApiChange]) -> None:
    breaking = [c for c in changes if c.kind == B]
    non_breaking = [c for c in changes if c.kind == N]

    print("=" * 60)
    print("  OPENAPI SPECIFICATION DIFF REPORT")
    print("=" * 60)
    print(f"\n  Total changes: {len(changes)}")
    print(f"  ├── Breaking (violate compatibility): {len(breaking)}")
    print(f"  └── Non-breaking (backward compatible): {len(non_breaking)}")
    if breaking:
        print("\n🔴  BREAKING CHANGES (require client update / verification):")
        print("-" * 60)
        for c in breaking:
            print(f"  {c}")
    if non_breaking:
        print("\n🟢  NON-BREAKING CHANGES (safe to update):")
        print("-" * 60)
        for c in non_breaking:
            print(f"  {c}")
    print()