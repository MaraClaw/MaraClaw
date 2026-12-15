"""Check a PostgreSQL connection budget offline. Run from engine/: python scripts/db_pool_budget.py --help."""

import argparse
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class DeploymentGroup:
    name: str
    processes: int
    main_max: int
    durable_max: int


def _parse_group(value: str) -> DeploymentGroup:
    fields = value.split(":")
    if len(fields) != 6 or not fields[0].strip():
        raise argparse.ArgumentTypeError("expected NAME:REPLICAS:PROCESSES_PER_REPLICA:SURGE:MAIN_MAX:DURABLE_MAX")
    name, raw_replicas, raw_processes, raw_surge, raw_main, raw_durable = fields
    try:
        replicas, processes, surge, main_max, durable_max = map(
            int, (raw_replicas, raw_processes, raw_surge, raw_main, raw_durable)
        )
    except ValueError:
        raise argparse.ArgumentTypeError(
            "replicas, processes per replica, surge and pool maxima must be integers"
        ) from None
    if replicas < 0 or surge < 0 or min(processes, main_max, durable_max) < 1:
        raise argparse.ArgumentTypeError(
            "replicas and surge must be nonnegative; processes per replica and pool maxima must be positive"
        )
    return DeploymentGroup(name.strip(), replicas * processes + surge, main_max, durable_max)


class _Arguments(argparse.Namespace):
    max_connections: int
    headroom: int
    group: list[DeploymentGroup]


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    _ = parser.add_argument("--max-connections", required=True, type=int, help="PostgreSQL max_connections")
    _ = parser.add_argument(
        "--headroom",
        required=True,
        type=int,
        help="slots reserved for admin, PostgreSQL, migrations and other services",
    )
    _ = parser.add_argument(
        "--group",
        required=True,
        action="append",
        type=_parse_group,
        metavar="NAME:REPLICAS:PROCESSES_PER_REPLICA:SURGE:MAIN_MAX:DURABLE_MAX",
        help="repeat for each deployment group; SURGE is the number of extra processes, not replicas",
    )
    args = parser.parse_args(argv, namespace=_Arguments())
    if args.max_connections < 1:
        parser.error("--max-connections must be positive")
    if not 0 <= args.headroom <= args.max_connections:
        parser.error("--headroom must be between zero and --max-connections")

    demand = 0
    for group in args.group:
        cost = group.processes * (group.main_max + group.durable_max)
        demand += cost
        print(
            f"{group.name}: {group.processes} processes x ({group.main_max} main + {group.durable_max} durable)"
            f" = {cost} connections"
        )
    available = args.max_connections - args.headroom
    print(f"Pool demand: {demand} / {available} available")
    print(
        f"With headroom: {demand + args.headroom} / {args.max_connections} max_connections ({args.headroom} reserved)"
    )
    if demand > available:
        print(f"Over budget by {demand - available} connections")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
