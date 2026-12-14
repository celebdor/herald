"""CLI entry point: argument parsing and main."""

import argparse
import asyncio
import re
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Optional

import aiohttp

from .app import StatusUpdateApp
from .config import find_scripts_dir, load_prefs
from .fields import show_fields

# Jira issue keys are a project key plus a number, e.g. OCPBUGS-42.
_ISSUE_KEY_RE = re.compile(r"[A-Za-z][A-Za-z0-9]+-\d+")


def _herald_version() -> str:
    try:
        return version("herald-tui")
    except PackageNotFoundError:
        return "unknown"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Jira weekly status update tool",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  herald --project OCPSTRAT --component "Hosted Control Planes"
  herald --project OCPSTRAT --profile ocpstrat-hcp
  herald fields "target version" --issue OCPSTRAT-2666

Environment variables:
  JIRA_USERNAME            Atlassian account email (required)
  JIRA_API_TOKEN           Atlassian API token (required)
  GITHUB_TOKEN             GitHub personal access token (required)
  ANTHROPIC_API_KEY        Direct Anthropic API key
  ANTHROPIC_VERTEX_PROJECT_ID  Use Vertex AI instead of direct API
""",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {_herald_version()}",
    )
    parser.add_argument(
        "--project",
        help="Jira project key (e.g. OCPSTRAT); may come from --profile, "
             "required unless --jql is given",
    )
    parser.add_argument("--component", help="Filter by component")
    parser.add_argument("--label", help="Filter by label")
    parser.add_argument(
        "--jql",
        help="Custom JQL selecting root issues; used verbatim and overrides "
             "--project/--component/--label/--assignee/--exclude",
    )
    parser.add_argument("--assignee", action="append", help="Filter by assignee email (repeatable)")
    parser.add_argument("--exclude", action="append", help="Exclude assignee email (repeatable)")
    parser.add_argument("--days", type=int, default=7, help="Lookback days (default: 7)")
    parser.add_argument("--start-date", dest="start_date", help="Start date YYYY-MM-DD")
    parser.add_argument("--end-date", dest="end_date", help="End date YYYY-MM-DD (default: today)")
    parser.add_argument(
        "--output-dir", dest="output_dir", default=".work/weekly-status",
        help="Output directory for gathered data (default: .work/weekly-status)",
    )
    parser.add_argument(
        "--skip-quiet", dest="skip_quiet", action="store_true",
        help="Skip issues with no significant activity",
    )
    parser.add_argument("--model", help="Anthropic model (default: from prefs or claude-sonnet-5)")
    parser.add_argument("--profile", help="Named profile from prefs.toml")
    parser.add_argument("--prefs", type=Path, help="Path to prefs.toml")
    parser.add_argument("--refresh", action="store_true", help="Force re-gather even if cached data exists")
    parser.add_argument(
        "--redraft", action="store_true",
        help="Regenerate drafts while reusing gathered data when available",
    )
    commands = parser.add_subparsers(dest="command")
    fields = commands.add_parser("fields", help="Find Jira field references for TUI columns")
    fields.add_argument("query", nargs="?", default="", help="Search field names, IDs, or issue values (case-insensitive)")
    fields.add_argument("--issue", help="Issue key whose field values to inspect")
    fields.add_argument("--json", action="store_true", help="Print JSON with full field values")
    fields.add_argument("--prefs", type=Path, default=argparse.SUPPRESS, help="Path to prefs.toml")
    return parser


def _explicit_args(argv: Optional[list[str]]) -> set[str]:
    """Names of the options actually passed on the command line.

    argparse can't tell "not passed" from "passed with the default value", so
    parse once more with every default suppressed and see what was set.
    """
    parser = build_parser()
    for action in parser._actions:
        action.default = argparse.SUPPRESS
    return set(vars(parser.parse_args(argv)))


def apply_profile(
    parser: argparse.ArgumentParser, args: argparse.Namespace, prefs, explicit: set[str],
) -> None:
    """Fill args the user didn't pass from the named profile, and require a project.

    Profile keys are option names with `-` or `_` (`start-date`, `start_date`).
    An unknown key is an error, since it would otherwise be silently ignored.
    """
    if args.profile:
        if args.profile not in prefs.profiles:
            parser.error(f"profile {args.profile!r} not found in prefs.toml")
        known = {action.dest for action in parser._actions if action.dest != "help"}
        profile = {key.replace("-", "_"): value for key, value in prefs.profiles[args.profile].items()}
        unknown = sorted(set(profile) - known)
        if unknown:
            parser.error(
                f"profile {args.profile!r} has unknown option(s): {', '.join(unknown)} "
                f"(valid: {', '.join(sorted(known - {'profile', 'prefs'}))})"
            )
        for key, value in profile.items():
            if key not in explicit:
                setattr(args, key, value)
    if not args.project and not getattr(args, "jql", None):
        parser.error("--project is required (or set project in the --profile, or pass --jql)")


def resolve_args(argv: Optional[list[str]] = None, prefs=None):
    """Parse the command line and apply the selected profile. Returns (args, prefs)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if prefs is None:
        prefs = load_prefs(args.prefs)
    apply_profile(parser, args, prefs, _explicit_args(argv))
    return args, prefs


async def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "fields":
        if args.issue and not _ISSUE_KEY_RE.fullmatch(args.issue):
            parser.error(f"--issue must be a Jira issue key like OCPSTRAT-2666, not {args.issue!r}")
        try:
            prefs = load_prefs(args.prefs)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        try:
            await show_fields(args, prefs)
        except (ValueError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            parser.exit(1, f"herald fields: {str(exc) or 'Jira request timed out'}\n")
        return

    args, prefs = resolve_args()
    scripts_dir = find_scripts_dir(prefs)
    app = StatusUpdateApp(args, prefs, scripts_dir)
    await app.run_async()


def cli() -> None:
    asyncio.run(main())
