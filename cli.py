from __future__ import annotations

import argparse


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Autonomous AI developer for 1C:Enterprise")
    parser.add_argument("task", nargs="?", help="Natural-language development task")
    return parser


def main() -> None:
    args = build_parser().parse_args()
    if not args.task:
        raise SystemExit("Provide a task. Example: python cli.py \"Add validation to Order\"")
    raise SystemExit("Agent runtime is not implemented yet. See GitHub Issues for the MVP plan.")


if __name__ == "__main__":
    main()
