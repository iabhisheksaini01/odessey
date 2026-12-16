import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from urmp_contracts.prompts import lock_prompts
from urmp_contracts.schemas import export_schemas
from urmp_contracts.skill_pack import read_pack_version
from urmp_contracts.skills import export_skill_schemas


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="urmp-contracts")
    commands = parser.add_subparsers(dest="command", required=True)
    export = commands.add_parser("export-schemas", help="write schemas/*.json from the models")
    export.add_argument("--out", type=Path, default=Path("schemas"))
    export.add_argument(
        "--check", action="store_true", help="report differences without writing (for CI)"
    )
    skills = commands.add_parser(
        "export-skill-schemas", help="write schema.json for skills that name a canonical type"
    )
    skills.add_argument("--skills", type=Path, default=Path("skills"))
    skills.add_argument(
        "--check", action="store_true", help="report differences without writing (for CI)"
    )
    lock = commands.add_parser(
        "lock-prompts", help="pin new and unreleased prompt versions in prompts/lock.json"
    )
    lock.add_argument("--skills", type=Path, default=Path("skills"))
    args = parser.parse_args(argv)
    if args.command == "export-skill-schemas":
        problems = export_skill_schemas(args.skills, check=args.check)
    elif args.command == "lock-prompts":
        problems = lock_prompts(args.skills, read_pack_version(args.skills))
    else:
        problems = export_schemas(args.out, check=args.check)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
