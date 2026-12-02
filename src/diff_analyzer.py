"""OpenAPI spec diff engine.

Compares two spec versions structurally and semantically,
classifying all detected changes.
"""


from __future__ import annotations

import yaml, re, jsonref
from dataclasses import dataclass, field
from enum import Enum


# ─────────────────────────────────────────────
# Types of changes
# ─────────────────────────────────────────────

class ChangeKind(Enum):
    BREAKING     = "BREAKING"
    NON_BREAKING = "NON-BREAKING"


class Operation(Enum):
    ADD    = "ADD"
    REMOVE = "REMOVE"
    MODIFY = "MODIFY"


class ChangeTarget(Enum):
    ENDPOINT = "ENDPOINT"
    PARAMETER = "PARAMETER"
    SCHEMA = "SCHEMA"


@dataclass
class ApiChange:
    """An atomic change between spec versions."""
    kind:        ChangeKind
    operation:   Operation
    target:      ChangeTarget
    path:        str
    method:      str
    description: str
    details:     dict = field(default_factory=dict)

    def __str__(self) -> str:
        return (
            f"[{self.kind.value:<12}] "
            f"{self.operation.value:<6} "
            f"{self.method:<8} "
            f"{self.path:<30} "
            f"— {self.description}"
        )


# ─────────────────────────────────────────────
# Download specs
# ─────────────────────────────────────────────

def load_spec(filepath: str) -> dict:
    """Loads the OpenAPI specification YAML file and resolves all $ref."""
    with open(filepath, encoding="utf-8") as f:
        raw_spec = yaml.safe_load(f)

    if not isinstance(raw_spec, dict) or "paths" not in raw_spec:
        raise ValueError(
            f"'{filepath}' is not an OpenAPI specification: "
            f"the 'paths' section is missing"
        )
    return jsonref.replace_refs(raw_spec)

# ─────────────────────────────────────────────
# Parameter comparison
# ─────────────────────────────────────────────

def _params_to_dict(params: list | None) -> dict:
    """Converts a list of parameters into a dictionary {name: param}."""
    if not params:
        return {}
    return {p["name"]: p for p in params}


def diff_parameters(
    path: str,
    method: str,
    params_v1: list | None,
    params_v2: list | None,
) -> list[ApiChange]:
    """Compares the parameters between versions of the same endpoint."""
    changes: list[ApiChange] = []
    d1 = _params_to_dict(params_v1)
    d2 = _params_to_dict(params_v2)

    # deleted parameters → breaking
    for name in d1:
        if name not in d2:
            changes.append(ApiChange(
                kind=ChangeKind.BREAKING,
                operation=Operation.REMOVE,
                target=ChangeTarget.PARAMETER,
                path=path,
                method=method,
                description=f"Parameter '{name}' deleted",
            ))

    # new parameters
    for name, param in d2.items():
        if name not in d1:
            required = param.get("required", False)
            changes.append(ApiChange(
                kind=ChangeKind.BREAKING if required else ChangeKind.NON_BREAKING,
                operation=Operation.ADD,
                target=ChangeTarget.PARAMETER,
                path=path,
                method=method,
                description=(
                    f"Parameter '{name}' added (required)"
                    if required
                    else f"Parameter '{name}' added (optional)"
                ),
            ))

    # changes in existing parameters
    for name in d1:
        if name not in d2:
            continue
        p1, p2 = d1[name], d2[name]

        r1 = p1.get("required", False)
        r2 = p2.get("required", False)

        # requirement change
        if r1 != r2:
            # BREAKING if it became required (False -> True)
            kind = ChangeKind.BREAKING if r2 else ChangeKind.NON_BREAKING

            changes.append(ApiChange(
                kind=kind,
                operation=Operation.MODIFY,
                target=ChangeTarget.PARAMETER,
                path=path,
                method=method,
                description=(
                    f"Parameter '{name}': 'required' changed "
                    f"{r1} → {r2}"
                ),
            ))

        # type change → breaking
        type_v1 = (p1.get("schema") or {}).get("type")
        type_v2 = (p2.get("schema") or {}).get("type")
        if type_v1 and type_v2 and type_v1 != type_v2:
            changes.append(ApiChange(
                kind=ChangeKind.BREAKING,
                operation=Operation.MODIFY,
                target=ChangeTarget.PARAMETER,
                path=path,
                method=method,
                description=(
                    f"Parameter '{name}': type changed "
                    f"'{type_v1}' → '{type_v2}'"
                ),
            ))

    return changes


# ─────────────────────────────────────────────
# Schema comparison
# ─────────────────────────────────────────────

def diff_schemas(
    schemas_v1: dict,
    schemas_v2: dict,
) -> list[ApiChange]:
    """Compares the components/schemas section of two versions."""
    changes: list[ApiChange] = []

    for schema_name, schema_v2 in schemas_v2.items():
        schema_v1 = schemas_v1.get(schema_name)
        if schema_v1 is None:
            changes.append(ApiChange(
                kind=ChangeKind.NON_BREAKING,
                operation=Operation.ADD,
                target=ChangeTarget.SCHEMA,
                path=f"#/components/schemas/{schema_name}",
                method="SCHEMA",
                description=f"Schema '{schema_name}' added",
            ))
            continue

        required_v1 = set(schema_v1.get("required", []))
        required_v2 = set(schema_v2.get("required", []))
        props_v1    = schema_v1.get("properties", {})
        props_v2    = schema_v2.get("properties", {})

        # new required fields → breaking
        for field_name in required_v2 - required_v1:
            changes.append(ApiChange(
                kind=ChangeKind.BREAKING,
                operation=Operation.ADD,
                target=ChangeTarget.SCHEMA,
                path=f"#/components/schemas/{schema_name}",
                method="SCHEMA",
                description=(
                    f"Field '{field_name}' has become required in schema "
                    f"'{schema_name}'"
                ),
            ))

        # deleted fields → breaking
        for field_name in props_v1:
            if field_name not in props_v2:
                changes.append(ApiChange(
                    kind=ChangeKind.BREAKING,
                    operation=Operation.REMOVE,
                    target=ChangeTarget.SCHEMA,
                    path=f"#/components/schemas/{schema_name}",
                    method="SCHEMA",
                    description=(
                        f"Field '{field_name}' removed from schema "
                        f"'{schema_name}'"
                    ),
                ))

        # new optional fields → non-breaking
        for field_name in props_v2:
            if field_name not in props_v1 and field_name not in required_v2:
                changes.append(ApiChange(
                    kind=ChangeKind.NON_BREAKING,
                    operation=Operation.ADD,
                    target=ChangeTarget.SCHEMA,
                    path=f"#/components/schemas/{schema_name}",
                    method="SCHEMA",
                    description=(
                        f"Field '{field_name}' added (optional) "
                        f"to schema '{schema_name}'"
                    ),
                ))

    # deleted schemes → breaking
    for schema_name in schemas_v1:
        if schema_name not in schemas_v2:
            changes.append(ApiChange(
                kind=ChangeKind.BREAKING,
                operation=Operation.REMOVE,
                target=ChangeTarget.SCHEMA,
                path=f"#/components/schemas/{schema_name}",
                method="SCHEMA",
                description=f"Schema '{schema_name}' has been deleted.",
            ))

    return changes


# ─────────────────────────────────────────────
# Comparing paths
# ─────────────────────────────────────────────

def diff_paths(
    paths_v1: dict,
    paths_v2: dict,
) -> list[ApiChange]:
    """Compare API paths between two specification versions."""
    changes: list[ApiChange] = []

    http_methods = {
        "get",
        "post",
        "put",
        "patch",
        "delete",
        "head",
        "options",
    }

    def normalize_path(path: str) -> str:
        """Normalize path parameters to compare equivalent paths."""
        return re.sub(r"\{[^}]+\}", "{}", path)

    # Map normalized paths to their original path and path item.
    normalized_v1 = {
        normalize_path(path): (path, path_item)
        for path, path_item in paths_v1.items()
    }

    normalized_v2 = {
        normalize_path(path): (path, path_item)
        for path, path_item in paths_v2.items()
    }

    # Detect removed endpoints.
    for normalized_path, (path, path_item) in normalized_v1.items():
        if normalized_path not in normalized_v2:
            for method in path_item:
                if method in http_methods:
                    changes.append(
                        ApiChange(
                            kind=ChangeKind.BREAKING,
                            operation=Operation.REMOVE,
                            target=ChangeTarget.ENDPOINT,
                            path=path,
                            method=method.upper(),
                            description="Endpoint deleted",
                        )
                    )

    # Detect new endpoints and parameter changes.
    for normalized_path, (path_v2, path_item_v2) in normalized_v2.items():
        if normalized_path not in normalized_v1:
            # The entire path is new.
            for method in path_item_v2:
                if method in http_methods:
                    changes.append(
                        ApiChange(
                            kind=ChangeKind.NON_BREAKING,
                            operation=Operation.ADD,
                            target=ChangeTarget.ENDPOINT,
                            path=path_v2,
                            method=method.upper(),
                            description="New endpoint (new path)",
                        )
                    )
            continue

        # The path already exists, even if a parameter name changed.
        path_v1, path_item_v1 = normalized_v1[normalized_path]

        # same route, different parameter names: not ADD/REMOVE, but not silent
        if path_v1 != path_v2:
            for method in path_item_v2:
                if method in http_methods and method in path_item_v1:
                    changes.append(ApiChange(
                        kind=ChangeKind.NON_BREAKING,
                        operation=Operation.MODIFY,
                        target=ChangeTarget.ENDPOINT,
                        path=path_v2,
                        method=method.upper(),
                        description=f"Path template renamed: {path_v1} → {path_v2}",
                        details={"old_path": path_v1},
                    ))

        for method, operation_v2 in path_item_v2.items():
            if method not in http_methods:
                continue

            operation_v1 = path_item_v1.get(method)

            if operation_v1 is None:
                changes.append(
                    ApiChange(
                        kind=ChangeKind.NON_BREAKING,
                        operation=Operation.ADD,
                        target=ChangeTarget.ENDPOINT,
                        path=path_v2,
                        method=method.upper(),
                        description="New endpoint on an existing path",
                    )
                )
                continue

            # Compare parameters for an existing endpoint.
            changes += diff_parameters(
                path_v2,
                method.upper(),
                operation_v1.get("parameters"),
                operation_v2.get("parameters"),
            )

    return changes


# ─────────────────────────────────────────────
# Main analysis function
# ─────────────────────────────────────────────

def analyze(spec_v1: dict, spec_v2: dict) -> list[ApiChange]:
    """
    Performs a full diff between two versions of the OpenAPI specification.

    Returns a list of changes classified as BREAKING or NOT BREAKING.
    """
    changes: list[ApiChange] = []

    paths_v1 = spec_v1.get("paths", {})
    paths_v2 = spec_v2.get("paths", {})
    changes += diff_paths(paths_v1, paths_v2)

    schemas_v1 = (spec_v1.get("components") or {}).get("schemas", {})
    schemas_v2 = (spec_v2.get("components") or {}).get("schemas", {})
    changes += diff_schemas(schemas_v1, schemas_v2)

    return changes


def print_report(changes: list[ApiChange]) -> None:
    """Outputs a report of changes to the console."""
    breaking     = [c for c in changes if c.kind == ChangeKind.BREAKING]
    non_breaking = [c for c in changes if c.kind == ChangeKind.NON_BREAKING]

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

    # print("=" * 70)
    print()