"""Run with python -m extension_sync.reconcile."""

import argparse
import asyncio
from pathlib import Path

from extension_sync.reconcile import reconcile
from extension_sync.reconcile.local import AuditError
from extension_sync.reconcile.report import write_reports


async def run(args):
    from shared.database import engine, session_factory

    try:
        summary, details = await reconcile(args.sqlite, session_factory, as_of_ms=args.as_of_ms)
        write_reports(args.output, args.sqlite, summary, details)
        return summary["readiness"]
    finally:
        await engine.dispose()


def main():
    parser = argparse.ArgumentParser(description="Read-only Burbot workspace reconciliation")
    parser.add_argument("--sqlite", type=Path, required=True, help="Standalone SQLite backup")
    parser.add_argument("--output", type=Path, required=True, help="Report directory")
    parser.add_argument("--as-of-ms", type=int, help="Queue observation time in Unix milliseconds")
    args = parser.parse_args()
    try:
        print(asyncio.run(run(args)))
    except AuditError as exc:
        parser.exit(1, f"{exc}\n")
    except Exception as exc:
        # Database exceptions, DSNs and validation errors can contain submitted values.
        parser.exit(
            1,
            f"Audit failed ({type(exc).__name__}). Check database configuration, schema, "
            "snapshot integrity and output permissions.\n",
        )


if __name__ == "__main__":
    main()
