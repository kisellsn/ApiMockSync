"""
Main module for the automated mock API generation
and differential update tool.

Usage:
    python main.py generate  --spec specs/openapi_v1.yaml
    python main.py update    --old specs/openapi_v1.yaml --new specs/openapi_v2.yaml
    python main.py diff      --old specs/openapi_v1.yaml --new specs/openapi_v2.yaml
"""

import argparse
import json
import sys
from src.diff_analyzer import load_spec, analyze, print_report, ChangeKind
from src.mock_generator import generate_mock_service
from src.mock_updater import update_mock_service, MarkerError

OUTPUT_FILE = "../output/mock_service.py"


def _change_to_dict(c) -> dict:
    return {
        "kind": c.kind.value,
        "operation": c.operation.value,
        "target": c.target.value,
        "method": c.method,
        "path": c.path,
        "description": c.description,
        "details": c.details,
    }


def cmd_diff(args) -> None:
    """Display the specification diff report only."""
    v1 = load_spec(args.old)
    v2 = load_spec(args.new)
    changes = analyze(v1, v2)

    if args.format == "json":
        print(json.dumps([_change_to_dict(c) for c in changes],
                         ensure_ascii=False, indent=2))
    else:
        print_report(changes)

    # exit code 1 lets CI fail the build on breaking API changes
    if args.fail_on_breaking and any(c.kind == ChangeKind.BREAKING for c in changes):
        sys.exit(1)


def cmd_generate(args) -> None:
    spec = load_spec(args.spec)
    generate_mock_service(spec, args.out)


def cmd_update(args) -> None:
    """
    Full differential update cycle:
    - Analyze changes between v1 and v2
    - Display the diff report
    - Incrementally update the mock service file
    """
    v1 = load_spec(args.old)
    v2 = load_spec(args.new)

    print("\n[MAIN] Step 1: Analyzing specification differences...")
    changes = analyze(v1, v2)
    print_report(changes)

    print(f"\n[MAIN] Step 2: Incrementally updating mock service{' (DRY RUN)' if args.dry_run else ''}...")
    update_mock_service(args.out, changes, v2, dry_run=args.dry_run)

    if not args.dry_run:
        print("\n[MAIN] Update complete! Check the output file:", args.out)



def main() -> None:
    parser = argparse.ArgumentParser(
        description="Tool for generating and updating mock API services"
    )
    subparsers = parser.add_subparsers(dest="command")

    # diff
    p_diff = subparsers.add_parser("diff", help="Show differences between specifications")
    p_diff.add_argument("--old", required=True, help="Path to v1 specification")
    p_diff.add_argument("--new", required=True, help="Path to v2 specification")
    p_diff.add_argument("--format", choices=["text", "json"], default="text",
                        help="Report format")
    p_diff.add_argument("--fail-on-breaking", action="store_true",
                        help="Exit with code 1 if breaking changes are found")

    # generate
    p_gen = subparsers.add_parser("generate", help="Generate a mock service")
    p_gen.add_argument("--spec", required=True, help="Path to OpenAPI specification")
    p_gen.add_argument("--out", default=OUTPUT_FILE, help="Output file path")

    # update
    p_upd = subparsers.add_parser("update", help="Incrementally update the mock service")
    p_upd.add_argument("--old", required=True, help="Previous specification version")
    p_upd.add_argument("--new", required=True, help="New specification version")
    p_upd.add_argument("--out", default=OUTPUT_FILE, help="Output file path")
    p_upd.add_argument("--dry-run", action="store_true", help="Preview changes without saving")

    args = parser.parse_args()

    try:
        if args.command == "diff":
            cmd_diff(args)
        elif args.command == "generate":
            cmd_generate(args)
        elif args.command == "update":
            cmd_update(args)
        else:
            parser.print_help()
    except (MarkerError, RuntimeError, ValueError, FileNotFoundError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()