"""Command line interface of volumen-events."""

from __future__ import annotations

import argparse
import re
import sys
from datetime import timedelta
from importlib.metadata import PackageNotFoundError, version

from .analyze import analyze
from .kube import CLIS, DEFAULT_TIMEOUT, Kubectl, KubectlError, detect_cli, load_snapshots
from .render import render_json, render_text

EXIT_OK, EXIT_PROBLEMS, EXIT_FAILURE = 0, 1, 2


def parse_duration(value: str) -> timedelta:
    m = re.fullmatch(r"(\d+)([smhd]?)", value.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"invalid duration {value!r} (e.g. 30s, 15m, 2h, 1d)")
    unit = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m[2]]
    return timedelta(seconds=int(m[1]) * unit)


def positive_duration(value: str) -> timedelta:
    d = parse_duration(value)
    if not d:
        raise argparse.ArgumentTypeError(f"invalid duration {value!r} (must be > 0)")
    return d


def non_negative_int(value: str) -> int:
    if not value.isdigit():
        raise argparse.ArgumentTypeError(f"invalid count {value!r} (0 = all)")
    return int(value)


def _version() -> str:
    try:
        return version("volumen-events")
    except PackageNotFoundError:
        return "unknown"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="volumen-events",
        description="Show recent events pointing to errors or warnings for all volumes "
        "(PVCs, their PVs and the pods mounting them) in one or more namespaces. "
        "Prints OK and exits 0 if all volumes are fine, exits 1 on problems, 2 on errors.",
    )
    p.add_argument("--version", action="version", version=f"%(prog)s {_version()}")
    scope = p.add_mutually_exclusive_group()
    scope.add_argument(
        "-n",
        "--namespace",
        action="append",
        metavar="NS",
        help="namespace to check, repeatable (default: namespace of the current context)",
    )
    scope.add_argument("-A", "--all-namespaces", action="store_true", help="check all namespaces")
    p.add_argument("--cli", choices=CLIS, help="client binary to call (default: kubectl, else oc)")
    p.add_argument("--context", help="kubeconfig context")
    p.add_argument("--kubeconfig", help="path to kubeconfig")
    p.add_argument(
        "--timeout",
        type=positive_duration,
        default=timedelta(seconds=DEFAULT_TIMEOUT),
        metavar="DUR",
        help=f"timeout per API request (default {DEFAULT_TIMEOUT:g}s)",
    )
    p.add_argument(
        "-e",
        "--events",
        type=non_negative_int,
        default=3,
        metavar="N",
        help="events shown per object, 0 = all (default 3)",
    )
    p.add_argument("--since", type=parse_duration, metavar="DUR", help="ignore events older than DUR (e.g. 30m)")
    p.add_argument(
        "--grace",
        type=parse_duration,
        default=timedelta(seconds=30),
        metavar="DUR",
        help="pending PVCs younger than this count as provisioning (default 30s)",
    )
    p.add_argument("-o", "--output", choices=["text", "json"], default="text")
    p.add_argument("-q", "--quiet", action="store_true", help="hide INFO findings")
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    try:
        kubectl = Kubectl(
            context=args.context,
            kubeconfig=args.kubeconfig,
            cli=args.cli or detect_cli(),
            timeout=args.timeout.total_seconds(),
        )
        if args.all_namespaces:
            namespaces = None
        else:
            # dict.fromkeys drops repeated -n values but keeps their order.
            namespaces = list(dict.fromkeys(args.namespace or [kubectl.current_namespace()]))
        snaps = load_snapshots(kubectl, namespaces)
    except KubectlError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(EXIT_FAILURE)
    except KeyboardInterrupt:
        sys.exit(130)

    reports = [analyze(snap, grace=args.grace, since=args.since) for snap in snaps]
    multi = namespaces is None or len(namespaces) > 1
    if args.output == "json":
        print(render_json(reports, args.events, multi=multi))
    else:
        print(render_text(reports, args.events, args.quiet, multi=multi))
    sys.exit(EXIT_OK if all(r.ok for r in reports) else EXIT_PROBLEMS)
