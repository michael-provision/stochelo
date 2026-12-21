#!/usr/bin/env python3
"""Standalone minimal reproducer for upstream Django 6.0.11 Bug 2:
Double-negated De Morgan tautology ~Q(~P & P) drops NULL-FK rows.

Uses only stock Django (no third-party or stochelo dependency).

Usage:
    python docs/upstream-django-bugs/repro_bug2_demorgan_tautology.py
    python docs/upstream-django-bugs/repro_bug2_demorgan_tautology.py --database postgres
    python docs/upstream-django-bugs/repro_bug2_demorgan_tautology.py --assert-fixed
"""

from __future__ import annotations

import argparse
import os
import sys

import django
from django.conf import settings


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--database",
        choices=("sqlite", "postgres"),
        default="sqlite",
        help="Database backend to test (default: sqlite).",
    )
    parser.add_argument("--pg-host", default=os.environ.get("PGHOST", "localhost"))
    parser.add_argument("--pg-port", default=os.environ.get("PGPORT", "5432"))
    parser.add_argument("--pg-name", default=os.environ.get("PGDATABASE", "postgres"))
    parser.add_argument("--pg-user", default=os.environ.get("PGUSER", ""))
    parser.add_argument("--pg-password", default=os.environ.get("PGPASSWORD", ""))
    parser.add_argument(
        "--assert-fixed",
        action="store_true",
        help="Exit with code 1 if the bug is reproduced (useful as a regression check).",
    )
    return parser.parse_args()


def configure_django(args: argparse.Namespace) -> None:
    if args.database == "sqlite":
        db_cfg = {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": ":memory:",
        }
    else:
        db_cfg = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": args.pg_name,
            "HOST": args.pg_host,
            "PORT": args.pg_port,
        }
        if args.pg_user:
            db_cfg["USER"] = args.pg_user
        if args.pg_password:
            db_cfg["PASSWORD"] = args.pg_password

    settings.configure(
        DATABASES={"default": db_cfg},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()


def main() -> int:
    args = parse_args()
    configure_django(args)

    from django.db import connection, models
    from django.db.models import Q

    class Writer(models.Model):
        name = models.CharField(max_length=64)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_bug_repro2_writer"

    class Volume(models.Model):
        title = models.CharField(max_length=64)
        writer = models.ForeignKey(Writer, on_delete=models.SET_NULL, null=True)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_bug_repro2_volume"

    tables = (Volume._meta.db_table, Writer._meta.db_table)
    drop_suffix = " CASCADE" if connection.vendor == "postgresql" else ""

    def drop_tables() -> None:
        with connection.cursor() as cursor:
            for table in tables:
                cursor.execute(f'DROP TABLE IF EXISTS "{table}"{drop_suffix}')

    drop_tables()
    try:
        with connection.schema_editor() as editor:
            editor.create_model(Writer)
            editor.create_model(Volume)

        w1 = Writer.objects.create(name="W1")
        w2 = Writer.objects.create(name="W2")
        Volume.objects.create(title="V1", writer=w1)
        Volume.objects.create(title="V2", writer=w2)
        Volume.objects.create(title="V3", writer=None)

        qs_a = Volume.objects.filter(
            ~Q(~Q(writer__name="W1") & Q(writer__name="W1"))
        ).order_by("id")
        qs_b = Volume.objects.filter(
            Q(writer__name="W1") | ~Q(writer__name="W1")
        ).order_by("id")
        qs_swapped = Volume.objects.filter(
            ~Q(Q(writer__name="W1") & ~Q(writer__name="W1"))
        ).order_by("id")

        sql_a, params_a = qs_a.query.sql_with_params()
        sql_b, params_b = qs_b.query.sql_with_params()
        sql_swapped, params_swapped = qs_swapped.query.sql_with_params()

        rows_a = list(qs_a.values_list("title", flat=True))
        rows_b = list(qs_b.values_list("title", flat=True))
        rows_swapped = list(qs_swapped.values_list("title", flat=True))

        with connection.cursor() as cursor:
            if connection.vendor == "postgresql":
                cursor.execute("SELECT version()")
                engine_version = cursor.fetchone()[0]
            else:
                cursor.execute("SELECT sqlite_version()")
                engine_version = f"SQLite {cursor.fetchone()[0]}"

        print(f"Django version : {django.__version__}")
        print(f"Database engine: {connection.vendor} ({engine_version})")
        print()
        print("Query A: Volume.objects.filter(~Q(~Q(writer__name='W1') & Q(writer__name='W1')))")
        print(f"  SQL   : {sql_a}")
        print(f"  Params: {params_a!r}")
        print(f"  Rows  : {rows_a}")
        print()
        print("Query B: Volume.objects.filter(Q(writer__name='W1') | ~Q(writer__name='W1'))")
        print(f"  SQL   : {sql_b}")
        print(f"  Params: {params_b!r}")
        print(f"  Rows  : {rows_b}")
        print()
        print("Swapped: Volume.objects.filter(~Q(Q(writer__name='W1') & ~Q(writer__name='W1')))")
        print(f"  SQL   : {sql_swapped}")
        print(f"  Params: {params_swapped!r}")
        print(f"  Rows  : {rows_swapped}")
        print()
        print("Expected for all three tautologies: ['V1', 'V2', 'V3']")

        if rows_a != rows_b or rows_a != ["V1", "V2", "V3"]:
            print(
                f"STATUS: BUG REPRODUCED (tautology drops NULL-FK row: A={rows_a} != B={rows_b})"
            )
            return 1 if args.assert_fixed else 0

        print("STATUS: PASS (A == B == Swapped == ['V1', 'V2', 'V3'])")
        return 0
    finally:
        drop_tables()


if __name__ == "__main__":
    sys.exit(main())
