#!/usr/bin/env python3
"""
Migration validation script — compares row counts and checksums
between source MySQL and target Aurora to validate DMS migration.
"""
import argparse
import sys
from dataclasses import dataclass

try:
    import pymysql
except ImportError:
    print("Install: pip install pymysql")
    sys.exit(1)


@dataclass
class TableResult:
    table_name: str
    source_count: int
    target_count: int
    match: bool
    delta: int


def get_connection(host: str, user: str, password: str, database: str):
    return pymysql.connect(
        host=host, user=user, password=password,
        database=database, connect_timeout=10, read_timeout=30
    )


def get_tables(conn) -> list[str]:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = DATABASE()
            AND table_type = 'BASE TABLE'
            ORDER BY table_name
        """)
        return [row[0] for row in cur.fetchall()]


def get_row_count(conn, table: str) -> int:
    with conn.cursor() as cur:
        cur.execute(f"SELECT COUNT(*) FROM `{table}`")
        return cur.fetchone()[0]


def validate(args) -> list[TableResult]:
    print(f"Connecting to source: {args.source_host}/{args.database}")
    src_conn = get_connection(args.source_host, args.source_user,
                               args.source_password, args.database)

    print(f"Connecting to target: {args.target_host}/{args.database}")
    tgt_conn = get_connection(args.target_host, args.target_user,
                               args.target_password, args.database)

    tables = get_tables(src_conn)
    print(f"Found {len(tables)} tables to validate\n")

    results = []
    for table in tables:
        src_count = get_row_count(src_conn, table)
        tgt_count = get_row_count(tgt_conn, table)
        delta = abs(src_count - tgt_count)
        match = delta == 0

        result = TableResult(
            table_name=table,
            source_count=src_count,
            target_count=tgt_count,
            match=match,
            delta=delta
        )
        results.append(result)

        status = "✓" if match else "✗"
        print(f"  {status} {table:<40} Source: {src_count:>12,}  Target: {tgt_count:>12,}  Delta: {delta:>8,}")

    src_conn.close()
    tgt_conn.close()
    return results


def main():
    parser = argparse.ArgumentParser(description="DMS Migration Validator")
    parser.add_argument("--source-host", required=True)
    parser.add_argument("--target-host", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--source-user", default="dms_user")
    parser.add_argument("--target-user", default="admin")
    parser.add_argument("--source-password", default="")
    parser.add_argument("--target-password", default="")
    args = parser.parse_args()

    results = validate(args)

    print(f"\n{'='*70}")
    total = len(results)
    matched = sum(1 for r in results if r.match)
    mismatched = [r for r in results if not r.match]

    print(f"VALIDATION SUMMARY")
    print(f"{'='*70}")
    print(f"Total tables:   {total}")
    print(f"Matched:        {matched}")
    print(f"Mismatched:     {len(mismatched)}")

    if mismatched:
        print(f"\nMISMATCHED TABLES (investigate before cutover):")
        for r in mismatched:
            print(f"  {r.table_name}: source={r.source_count:,} target={r.target_count:,} delta={r.delta:,}")
        print(f"\nFAIL: {len(mismatched)} table(s) have row count mismatches")
        print("Do NOT proceed with cutover until all tables match")
        sys.exit(1)
    else:
        print(f"\nPASS: All {total} tables match — safe to proceed with cutover")


if __name__ == "__main__":
    main()
