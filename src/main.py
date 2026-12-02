"""
    apimocksync generate  --spec specs/openapi_v1.yaml [--docker]
    apimocksync update    --old specs/openapi_v1.yaml --new specs/openapi_v2.yaml
    apimocksync diff      --old specs/openapi_v1.yaml --new specs/openapi_v2.yaml
    apimocksync verify    --spec specs/openapi_v2.yaml
    apimocksync orphans   list
    apimocksync orphans   restore get_orders [--to get_purchases]
"""

import argparse
import json
import sys

import yaml

from src.diff_analyzer import MOVE_THRESHOLD, ChangeKind, analyze, load_spec, print_report
from src.log import log, set_quiet
from src.mock_generator import generate_mock_service, write_docker_files
from src.mock_updater import (MarkerError, drop_orphan, list_orphans, restore_orphan,
                              show_orphan, update_mock_service)
from src.verifier import print_probe_report, print_verify_report, probe_service, verify_service

OUTPUT_FILE = "output/mock_service.py"


def cmd_diff(args) -> None:
    """print diff report of two specs"""
    v1 = load_spec(args.old)
    v2 = load_spec(args.new)
    changes = analyze(v1, v2, detect_moves=not args.no_move_detection,
                      move_threshold=args.move_threshold)

    if args.format == "json":
        print(json.dumps([c.to_dict() for c in changes],
                         ensure_ascii=False, indent=2))
    else:
        print_report(changes)

    # exit code 1 lets a CI job fail on breaking changes
    if args.fail_on_breaking and any(c.kind == ChangeKind.BREAKING for c in changes):
        sys.exit(1)


def cmd_generate(args) -> None:
    """generate a mock service from a spec"""
    spec = load_spec(args.spec)
    generate_mock_service(spec, args.out, stateful=args.stateful)
    if args.docker:
        write_docker_files(args.out)


def cmd_update(args) -> None:
    """update the mock service based on a differences bwn specs"""
    v1 = load_spec(args.old)
    v2 = load_spec(args.new)

    log.info("\n[MAIN] Step 1: Analyzing specification differences...")
    changes = analyze(v1, v2, detect_moves=not args.no_move_detection,
                      move_threshold=args.move_threshold)
    if not args.quiet:
        print_report(changes)

    log.info(f"\n[MAIN] Step 2: Incrementally updating mock service{' (DRY RUN)' if args.dry_run else ''}...")
    update_mock_service(args.out, changes, v2, dry_run=args.dry_run)

    if not args.dry_run:
        log.info(f"\n[MAIN] Update complete! Check the output file: {args.out}")


def cmd_verify(args) -> None:
    """check mocks consistency with a spec"""
    spec = load_spec(args.spec)
    report = verify_service(spec, args.out)
    probe = probe_service(spec, args.out) if args.probe else [] #--probe calls GET ops
    if args.format == "json":
        data = report.to_dict()
        if args.probe:
            data["probe"] = [vars(r) for r in probe]
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print_verify_report(report)
        if args.probe:
            print_probe_report(probe)
    if not report.ok or any(r.problem for r in probe):
        sys.exit(1)


def cmd_orphans(args) -> None:
    """archive operations (list, show, restore, drop)"""
    if args.action == "list":
        items = list_orphans(args.out)
        if args.format == "json":
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return
        if not items:
            print("The archive is empty.")
            return
        print(f"Archived logic blocks: {len(items)}")
        for it in items:
            print(f"  {it['name']:<40} {it['lines']:>3} lines   {it['preview'][:50]}")
        return
    if not args.name:
        raise ValueError(f"'orphans {args.action}' needs the name of an archived block")
    if args.action == "show":
        print(show_orphan(args.out, args.name))
    elif args.action == "restore":
        restore_orphan(args.out, args.name, args.to, force=args.force, dry_run=args.dry_run)
    elif args.action == "drop":
        drop_orphan(args.out, args.name)


def _add_move_options(p) -> None:
    p.add_argument("--no-move-detection", action="store_true",
                   help="Report a moved endpoint as REMOVE + ADD")
    p.add_argument("--move-threshold", type=float, default=MOVE_THRESHOLD,
                   help="Minimal similarity (0..1) to treat REMOVE + ADD as a moved endpoint")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Tool for generating and updating mock API services"
    )
    parser.add_argument("-q", "--quiet", action="store_true",
                        help="Print warnings and errors only")
    subparsers = parser.add_subparsers(dest="command")

    # diff
    p_diff = subparsers.add_parser("diff", help="Show differences between specifications")
    p_diff.set_defaults(func=cmd_diff)
    p_diff.add_argument("--old", required=True, help="Path to v1 specification")
    p_diff.add_argument("--new", required=True, help="Path to v2 specification")
    p_diff.add_argument("--format", choices=["text", "json"], default="text",
                        help="Report format")
    p_diff.add_argument("--fail-on-breaking", action="store_true",
                        help="Exit with code 1 if breaking changes are found")
    _add_move_options(p_diff)

    # generate
    p_gen = subparsers.add_parser("generate", help="Generate a mock service")
    p_gen.set_defaults(func=cmd_generate)
    p_gen.add_argument("--spec", required=True, help="Path to OpenAPI specification")
    p_gen.add_argument("--out", default=OUTPUT_FILE, help="Output file path")
    p_gen.add_argument("--stateful", action="store_true",
                       help="In-memory CRUD behaviour for /collection and /collection/{id}")
    p_gen.add_argument("--docker", action="store_true",
                       help="Also write Dockerfile, requirements.txt and .dockerignore next to the service")

    # update
    p_upd = subparsers.add_parser("update", help="Incrementally update the mock service")
    p_upd.set_defaults(func=cmd_update)
    p_upd.add_argument("--old", required=True, help="Previous specification version")
    p_upd.add_argument("--new", required=True, help="New specification version")
    p_upd.add_argument("--out", default=OUTPUT_FILE, help="Output file path")
    p_upd.add_argument("--dry-run", action="store_true", help="Preview changes without saving")
    _add_move_options(p_upd)

    # verify
    p_ver = subparsers.add_parser("verify", help="Check the mock service against a specification")
    p_ver.set_defaults(func=cmd_verify)
    p_ver.add_argument("--spec", required=True, help="Path to OpenAPI specification")
    p_ver.add_argument("--out", default=OUTPUT_FILE, help="Mock service file to check")
    p_ver.add_argument("--format", choices=["text", "json"], default="text",
                       help="Report format")
    p_ver.add_argument("--probe", action="store_true",
                       help="Also call the GET operations and check responses against the schemas")

    # orphans
    p_orph = subparsers.add_parser("orphans", help="Archive of logic from removed handlers")
    p_orph.set_defaults(func=cmd_orphans)
    p_orph.add_argument("action", choices=["list", "show", "restore", "drop"])
    p_orph.add_argument("name", nargs="?", help="Name of the archived block")
    p_orph.add_argument("--to", help="Handler that receives the logic (default: same name)")
    p_orph.add_argument("--force", action="store_true",
                        help="Restore even if the handler has logic (it is archived)")
    p_orph.add_argument("--dry-run", action="store_true", help="Check without saving")
    p_orph.add_argument("--out", default=OUTPUT_FILE, help="Mock service file")
    p_orph.add_argument("--format", choices=["text", "json"], default="text")

    args = parser.parse_args()
    set_quiet(args.quiet)

    if not hasattr(args, "func"):
        parser.print_help()
        return
    try:
        args.func(args)
    except (MarkerError, RuntimeError, ValueError, FileNotFoundError, yaml.YAMLError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()