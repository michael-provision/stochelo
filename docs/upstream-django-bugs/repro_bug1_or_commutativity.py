#!/usr/bin/env python3
"""Standalone minimal reproducer for upstream Django 6.0.11 Bug 1:
OR non-commutativity on negated lookups across a nullable ForeignKey.

Uses only stock Django (no third-party or stochelo dependency).

Usage:
    python docs/upstream-django-bugs/repro_bug1_or_commutativity.py
    python docs/upstream-django-bugs/repro_bug1_or_commutativity.py --database postgres
    python docs/upstream-django-bugs/repro_bug1_or_commutativity.py --assert-fixed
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

    class Author(models.Model):
        name = models.CharField(max_length=64)
        country = models.CharField(max_length=32, null=True)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_bug_repro1_author"

    class Book(models.Model):
        title = models.CharField(max_length=64)
        author = models.ForeignKey(Author, on_delete=models.CASCADE, null=True)

        class Meta:
            app_label = "contenttypes"
            db_table = "stochelo_bug_repro1_book"

    tables = (Book._meta.db_table, Author._meta.db_table)
    drop_suffix = " CASCADE" if connection.vendor == "postgresql" else ""

    def drop_tables() -> None:
        with connection.cursor() as cursor:
            for table in tables:
                cursor.execute(f'DROP TABLE IF EXISTS "{table}"{drop_suffix}')

    drop_tables()
    try:
        with connection.schema_editor() as editor:
            editor.create_model(Author)
            editor.create_model(Book)

        a1 = Author.objects.create(name="Ada", country="UK")
        a2 = Author.objects.create(name="Bob", country=None)
        Book.objects.create(title="B1", author=a1)
        Book.objects.create(title="B2", author=a2)
        Book.objects.create(title="B3", author=None)

        qs_a = Book.objects.filter(
            ~Q(author__country=None) | ~Q(author__name="Ada")
        ).order_by("id")
        qs_b = Book.objects.filter(
            ~Q(author__name="Ada") | ~Q(author__country=None)
        ).order_by("id")

        sql_a, params_a = qs_a.query.sql_with_params()
        sql_b, params_b = qs_b.query.sql_with_params()
        rows_a = list(qs_a.values_list("title", flat=True))
        rows_b = list(qs_b.values_list("title", flat=True))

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
        print("Query A: Book.objects.filter(~Q(author__country=None) | ~Q(author__name='Ada'))")
        print(f"  SQL   : {sql_a}")
        print(f"  Params: {params_a!r}")
        print(f"  Rows  : {rows_a}")
        print()
        print("Query B: Book.objects.filter(~Q(author__name='Ada') | ~Q(author__country=None))")
        print(f"  SQL   : {sql_b}")
        print(f"  Params: {params_b!r}")
        print(f"  Rows  : {rows_b}")
        print()
        print("Expected for both A and B: ['B1', 'B2', 'B3']")

        if rows_a != rows_b or rows_a != ["B1", "B2", "B3"]:
            print(
                f"STATUS: BUG REPRODUCED (OR is non-commutative: A={rows_a} != B={rows_b})"
            )
            return 1 if args.assert_fixed else 0

        print("STATUS: PASS (A == B == ['B1', 'B2', 'B3'])")
        return 0
    finally:
        drop_tables()


if __name__ == "__main__":
    sys.exit(main())
