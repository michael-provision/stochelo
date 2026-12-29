import asyncio
from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
import sys

from asgiref.sync import async_to_sync
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

ROOT = Path(__file__).resolve().parent.parent
ORACLE_BIN = ROOT / "formal" / ".lake" / "build" / "bin" / "stochelo_oracle"
REPRO_DIR = ROOT / "docs" / "upstream-django-bugs"

SQLITE_DB_CONFIG = {
    "ENGINE": "django.db.backends.sqlite3",
    "NAME": ":memory:",
}
POSTGRES_DB_CONFIG = {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": POSTGRES_TEST_DATABASE,
    "HOST": os.environ.get("PGHOST", "localhost"),
    "PORT": os.environ.get("PGPORT", "5432"),
}

if not settings.configured:
    settings.configure(
        DATABASES={
            "default": SQLITE_DB_CONFIG,
            "postgres": POSTGRES_DB_CONFIG,
        },
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import IntegrityError, connections, models, transaction
from django.db.models import Q
import pytest

import stochelo


def _ensure_db_aliases() -> tuple[str, str]:
    sqlite_alias = None
    pg_alias = None
    for alias, cfg in connections.databases.items():
        engine = cfg.get("ENGINE", "")
        if "sqlite3" in engine and sqlite_alias is None:
            sqlite_alias = alias
        elif "postgresql" in engine and pg_alias is None:
            pg_alias = alias

    if sqlite_alias is None:
        sqlite_alias = "stochelo_bug_sqlite"
        merged = {**connections.databases, sqlite_alias: dict(SQLITE_DB_CONFIG)}
        configured = connections.configure_settings(merged)
        connections.databases[sqlite_alias] = configured[sqlite_alias]
        settings.DATABASES[sqlite_alias] = configured[sqlite_alias]
    if pg_alias is None:
        pg_alias = "stochelo_bug_postgres"
        merged = {**connections.databases, pg_alias: dict(POSTGRES_DB_CONFIG)}
        configured = connections.configure_settings(merged)
        connections.databases[pg_alias] = configured[pg_alias]
        settings.DATABASES[pg_alias] = configured[pg_alias]

    return sqlite_alias, pg_alias


SQLITE_ALIAS, POSTGRES_ALIAS = _ensure_db_aliases()
ENGINE_ALIASES = [
    pytest.param(SQLITE_ALIAS, id="sqlite"),
    pytest.param(POSTGRES_ALIAS, id="postgres"),
]


class UpstreamBugAuthor(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_bug_authors"
        ordering = ["id"]


class UpstreamBugBook(models.Model):
    title = models.CharField(max_length=64)
    author = models.ForeignKey(UpstreamBugAuthor, on_delete=models.CASCADE, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_bug_books"
        ordering = ["id"]


class UpstreamBugPublisher(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_bug_publishers"
        ordering = ["id"]


class UpstreamBugWriter(models.Model):
    name = models.CharField(max_length=64)
    publisher = models.ForeignKey(
        UpstreamBugPublisher, on_delete=models.CASCADE, null=False
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_bug_writers"
        ordering = ["id"]


class UpstreamBugVolume(models.Model):
    title = models.CharField(max_length=64)
    writer = models.ForeignKey(UpstreamBugWriter, on_delete=models.SET_NULL, null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_bug_volumes"
        ordering = ["id"]


BUG_TABLES = (
    "stochelo_bug_books",
    "stochelo_bug_authors",
    "stochelo_bug_volumes",
    "stochelo_bug_writers",
    "stochelo_bug_publishers",
)

BUG1_AUTHOR_ROWS = [
    {"id": 1, "name": "Ada", "country": "UK"},
    {"id": 2, "name": "Bob", "country": None},
]
BUG1_BOOK_ROWS = [
    {"id": 1, "title": "B1", "author_id": 1},
    {"id": 2, "title": "B2", "author_id": 2},
    {"id": 3, "title": "B3", "author_id": None},
]

BUG2_PUBLISHER_ROWS = [
    {"id": 1, "name": "P1"},
    {"id": 2, "name": "P2"},
]
BUG2_WRITER_ROWS = [
    {"id": 1, "name": "W1", "publisher_id": 1},
    {"id": 2, "name": "W2", "publisher_id": 2},
]
BUG2_VOLUME_ROWS = [
    {"id": 1, "title": "V1", "writer_id": 1},
    {"id": 2, "title": "V2", "writer_id": 2},
    {"id": 3, "title": "V3", "writer_id": None},
]


def _drop_bug_tables(db_alias: str) -> None:
    conn = connections[db_alias]
    suffix = " CASCADE" if conn.vendor == "postgresql" else ""
    with conn.cursor() as cursor:
        for table in BUG_TABLES:
            cursor.execute(f'DROP TABLE IF EXISTS "{table}"{suffix}')


def _setup_db(db_alias: str) -> None:
    conn = connections[db_alias]
    _drop_bug_tables(db_alias)
    with conn.schema_editor() as editor:
        editor.create_model(UpstreamBugAuthor)
        editor.create_model(UpstreamBugBook)
        editor.create_model(UpstreamBugPublisher)
        editor.create_model(UpstreamBugWriter)
        editor.create_model(UpstreamBugVolume)

    UpstreamBugAuthor.objects.using(db_alias).bulk_create(
        [UpstreamBugAuthor(**row) for row in BUG1_AUTHOR_ROWS]
    )
    UpstreamBugBook.objects.using(db_alias).bulk_create(
        [UpstreamBugBook(**row) for row in BUG1_BOOK_ROWS]
    )
    UpstreamBugPublisher.objects.using(db_alias).bulk_create(
        [UpstreamBugPublisher(**row) for row in BUG2_PUBLISHER_ROWS]
    )
    UpstreamBugWriter.objects.using(db_alias).bulk_create(
        [UpstreamBugWriter(**row) for row in BUG2_WRITER_ROWS]
    )
    UpstreamBugVolume.objects.using(db_alias).bulk_create(
        [UpstreamBugVolume(**row) for row in BUG2_VOLUME_ROWS]
    )


@pytest.fixture(scope="module", autouse=True)
def setup_bug_tables():
    assert ORACLE_BIN.exists(), f"Lean oracle binary missing at {ORACLE_BIN}"
    try:
        for alias in (SQLITE_ALIAS, POSTGRES_ALIAS):
            _setup_db(alias)
        yield
    finally:
        for alias in (SQLITE_ALIAS, POSTGRES_ALIAS):
            _drop_bug_tables(alias)


def _run_lean_oracle(payload: dict) -> dict:
    proc = subprocess.run(
        [str(ORACLE_BIN)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _dialect_for(db_alias: str) -> str:
    return "postgres" if connections[db_alias].vendor == "postgresql" else "sqlite"


def _lean_bug1_eval(filter_ir: dict, dialect: str) -> dict:
    return _run_lean_oracle(
        {
            "op": "join_select",
            "dialect": dialect,
            "table": UpstreamBugBook._meta.db_table,
            "columns": [
                {"name": "id", "nullable": False},
                {"name": "title", "nullable": False},
                {"name": "author_id", "nullable": True},
            ],
            "joins": [
                {
                    "fk_col": "author_id",
                    "target_table": UpstreamBugAuthor._meta.db_table,
                    "target_alias": "j1",
                    "target_pk_col": "id",
                    "fk_nullable": True,
                    "target_columns": [
                        {"name": "id", "nullable": False},
                        {"name": "name", "nullable": False},
                        {"name": "country", "nullable": True},
                    ],
                }
            ],
            "filter": filter_ir,
            "select_refs": [
                {"col": "id", "join_idx": None},
                {"col": "title", "join_idx": None},
            ],
            "rows": BUG1_BOOK_ROWS,
            "target_rows": [BUG1_AUTHOR_ROWS],
        }
    )


def _lean_bug2_eval(filter_ir: dict, dialect: str) -> dict:
    return _run_lean_oracle(
        {
            "op": "join_select",
            "dialect": dialect,
            "table": UpstreamBugVolume._meta.db_table,
            "columns": [
                {"name": "id", "nullable": False},
                {"name": "title", "nullable": False},
                {"name": "writer_id", "nullable": True},
            ],
            "joins": [
                {
                    "fk_col": "writer_id",
                    "target_table": UpstreamBugWriter._meta.db_table,
                    "target_alias": "j1",
                    "target_pk_col": "id",
                    "fk_nullable": True,
                    "target_columns": [
                        {"name": "id", "nullable": False},
                        {"name": "name", "nullable": False},
                        {"name": "publisher_id", "nullable": False},
                    ],
                }
            ],
            "filter": filter_ir,
            "select_refs": [
                {"col": "id", "join_idx": None},
                {"col": "title", "join_idx": None},
            ],
            "rows": BUG2_VOLUME_ROWS,
            "target_rows": [BUG2_WRITER_ROWS],
        }
    )


def _lean_multihop_eval(filter_ir: dict, dialect: str) -> dict:
    return _run_lean_oracle(
        {
            "op": "multihop_select",
            "dialect": dialect,
            "table": UpstreamBugVolume._meta.db_table,
            "columns": [
                {"name": "id", "nullable": False},
                {"name": "title", "nullable": False},
                {"name": "writer_id", "nullable": True},
            ],
            "edges": [
                {
                    "parent_idx": None,
                    "fk_col": "writer_id",
                    "target_table": UpstreamBugWriter._meta.db_table,
                    "target_alias": "j1",
                    "target_pk_col": "id",
                    "fk_nullable": True,
                    "is_multi_valued": False,
                    "target_columns": [
                        {"name": "id", "nullable": False},
                        {"name": "name", "nullable": False},
                        {"name": "publisher_id", "nullable": False},
                    ],
                },
                {
                    "parent_idx": 0,
                    "fk_col": "publisher_id",
                    "target_table": UpstreamBugPublisher._meta.db_table,
                    "target_alias": "j2",
                    "target_pk_col": "id",
                    "fk_nullable": False,
                    "is_multi_valued": False,
                    "target_columns": [
                        {"name": "id", "nullable": False},
                        {"name": "name", "nullable": False},
                    ],
                },
            ],
            "filter": filter_ir,
            "select_refs": [
                {"col": "id", "join_idx": None},
                {"col": "title", "join_idx": None},
            ],
            "rows": BUG2_VOLUME_ROWS,
            "target_rows": [BUG2_WRITER_ROWS, BUG2_PUBLISHER_ROWS],
        }
    )


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_bug1_stock_django_or_non_commutative(db_alias):
    qs_a = (
        UpstreamBugBook.objects.using(db_alias)
        .filter(~Q(author__country=None) | ~Q(author__name="Ada"))
        .order_by("id")
    )
    qs_b = (
        UpstreamBugBook.objects.using(db_alias)
        .filter(~Q(author__name="Ada") | ~Q(author__country=None))
        .order_by("id")
    )

    sql_a = str(qs_a.query)
    sql_b = str(qs_b.query)
    assert "LEFT OUTER JOIN" in sql_a
    assert "IS NOT NULL" not in sql_a
    assert "LEFT OUTER JOIN" in sql_b
    assert "IS NOT NULL" in sql_b

    rows_a = [b.title for b in qs_a]
    rows_b = [b.title for b in qs_b]
    assert rows_a == ["B1", "B2"]
    assert rows_b == ["B1", "B2", "B3"]
    assert rows_a != rows_b
    assert (
        UpstreamBugBook.objects.using(db_alias)
        .filter(~Q(author__country=None) | ~Q(author__name="Ada"))
        .count()
        == 2
    )
    assert (
        UpstreamBugBook.objects.using(db_alias)
        .filter(~Q(author__name="Ada") | ~Q(author__country=None))
        .count()
        == 3
    )


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_joined_expression_exclusion_writes_only_selected_books(db_alias, operation):
    with transaction.atomic(using=db_alias):
        with stochelo.patch_django():
            books = UpstreamBugBook.objects.using(db_alias)
            fallback = models.functions.Coalesce("author__country", models.Value("B3"))
            match = books.filter(title=fallback)
            target = books.exclude(pk__in=match.values("pk")).annotate(marker=models.Value(1))
            selected = {book.pk for book in target}
            if operation == "update":
                affected = target.update(title="changed")
            else:
                affected, _ = target.delete()

        unchanged = UpstreamBugBook.objects.using(db_alias).exclude(title="changed")
        actual = {1, 2, 3} - set(unchanged.values_list("pk", flat=True))
        assert actual == selected
        assert affected == len(selected)
        assert selected == {1, 2, 3}
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("annotated_lhs", [False, True])
@pytest.mark.parametrize("lookup", ["exact", "iexact", "range", "case", "concat", "nested"])
def test_joined_expression_matches_django(db_alias, annotated_lhs, lookup):
    fallback = models.functions.Coalesce("author__country", models.Value("B3"))
    if lookup == "case":
        value = models.Case(
            models.When(author__country=None, then=models.Value("B3")), default="title"
        )
        lookup = "exact"
    elif lookup == "nested":
        value = models.functions.Upper(fallback)
        lookup = "exact"
    elif lookup == "concat":
        value = models.functions.Concat("author__country", models.Value("B3"))
        lookup = "exact"
    elif lookup == "range":
        value = (fallback, models.Value("Z"))
    else:
        value = fallback

    def ids():
        books = UpstreamBugBook.objects.using(db_alias)
        field = "title"
        if annotated_lhs:
            books = books.alias(label=models.functions.Upper("title"))
            field = "label"
        return {book.pk for book in books.filter(**{f"{field}__{lookup}": value})}

    expected = ids()
    assert (3 in expected) == annotated_lhs
    with stochelo.patch_django():
        assert ids() == expected


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_joined_expression_keeps_optional_joins(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        fallback = models.functions.Coalesce("author__country", models.Value("B3"))
        alias = books.alias(label=fallback).filter(title=models.F("label"))
        assert {book.pk for book in alias} == {3}
        assert {book.pk for book in books.filter(Q(title=fallback) | Q(pk=1))} == {1, 3}
        assert books.filter(title=models.F("author__name"))._native_plan is not None


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["update", "bulk_update", "delete", "_raw_delete"])
@pytest.mark.parametrize("subquery", [False, True])
@pytest.mark.parametrize("return_native", [False, True])
@pytest.mark.parametrize("sample_rate", [0.0, 1.0])
def test_shadow_writes_target_the_rows_returned_by_reads(
    db_alias, operation, subquery, return_native, sample_rate
):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).filter(
            ~Q(author__country=None) | ~Q(author__name="Ada")
        )
        if subquery:
            books = UpstreamBugBook.objects.using(db_alias).filter(pk__in=books.values("pk"))
        with stochelo.shadow_check(sample_rate=sample_rate, return_native=return_native):
            selected = list(books.values_list("id", flat=True))
            assert selected == ([1, 2, 3] if return_native else [1, 2])
            if operation == "update":
                affected = books.update(title="changed")
            elif operation == "bulk_update":
                rows = [UpstreamBugBook(id=i, title="changed") for i in (1, 2, 3)]
                affected = books.bulk_update(rows, ["title"])
            elif operation == "delete":
                affected, _ = books.delete()
            else:
                affected = books._raw_delete(db_alias)

        assert affected == len(selected)
        remaining = UpstreamBugBook.objects.using(db_alias).exclude(title="changed")
        assert set(remaining.values_list("id", flat=True)) == {1, 2, 3} - set(selected)
        assert books.count() == UpstreamBugBook.objects.using(db_alias).count()
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["get_or_create", "update_or_create"])
@pytest.mark.parametrize("return_native", [False, True])
def test_shadow_upserts_respect_subquery_filters(db_alias, operation, return_native):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        matching = books.filter(~Q(author__country=None) | ~Q(author__name="Ada"))
        filtered = books.filter(pk__in=matching.values("pk"))
        with stochelo.shadow_check(return_native=return_native):
            upsert = getattr(filtered, operation)
            if return_native:
                book, created = upsert(pk=3, defaults={"title": "changed"})
                assert book.pk == 3 and not created
            else:
                with pytest.raises(IntegrityError):
                    upsert(pk=3, defaults={"title": "changed"})
        changed = return_native and operation == "update_or_create"
        assert books.get(pk=3).title == ("changed" if changed else "B3")
        transaction.set_rollback(True, using=db_alias)


def _nullable_author_filter():
    return ~Q(author__country=None) | ~Q(author__name="Ada")


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize(
    "shape",
    [
        "distinct", "exclude", "exists", "not_exists", "difference", "case_projection",
        "filtered_count", "having", "in_with_null",
    ],
)
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_native_filter_survives_django_write_fallback(db_alias, shape, operation):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        matching = books.filter(_nullable_author_filter())
        if shape == "exclude":
            target = books.exclude(pk__in=matching.values("pk")).annotate(marker=models.Value(1))
        elif shape == "exists":
            subquery = matching.filter(pk=models.OuterRef("pk"))
            target = books.filter(models.Exists(subquery)).distinct()
        elif shape == "not_exists":
            subquery = matching.filter(pk=models.OuterRef("pk"))
            target = books.filter(~models.Exists(subquery)).distinct()
        elif shape == "difference":
            ids = books.order_by().values("pk").difference(matching.order_by().values("pk"))
            target = books.filter(pk__in=ids).distinct()
        elif shape == "case_projection":
            key = models.Case(models.When(_nullable_author_filter(), then="pk"), default=-1)
            ids = books.order_by().annotate(key=key).values("key")
            target = books.filter(pk__in=ids).distinct()
        elif shape == "filtered_count":
            count = models.Count("pk", filter=_nullable_author_filter())
            target = books.annotate(n=count).filter(n=1)
        elif shape == "having":
            target = matching.annotate(n=models.Count("author__name")).filter(n=0)
        elif shape == "in_with_null":
            target = books.filter(
                ~Q(author__country=None) | ~Q(author__name__in=["Bob", None])
            ).distinct()
        else:
            target = matching.distinct()

        selected = {book.pk for book in target}
        assert selected == {
            "distinct": {1, 2, 3},
            "exclude": set(),
            "exists": {1, 2, 3},
            "not_exists": set(),
            "difference": set(),
            "case_projection": {1, 2, 3},
            "filtered_count": {1, 2, 3},
            "having": {3},
            "in_with_null": {1} if django.VERSION >= (6, 1) else {1, 3},
        }[shape]
        original = target.query
        sql = original.get_compiler(using=db_alias).as_sql()
        if operation == "update":
            affected = target.update(title="changed")
        else:
            affected, _ = target.delete()
        assert affected == len(selected)
        assert set(books.exclude(title="changed").values_list("id", flat=True)) == {1, 2, 3} - selected
        assert original.get_compiler(using=db_alias).as_sql() == sql
        assert target.query is original
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("method", ["alias", "annotate"])
@pytest.mark.parametrize("expression", ["constant", "column", "count"])
def test_joined_update_uses_model_key_with_pk_alias(db_alias, method, expression):
    books = UpstreamBugBook.objects.using(db_alias)
    alias = {
        "constant": models.Value(1),
        "column": models.F("id") + 1,
        "count": models.Count("id"),
    }[expression]
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        target = getattr(books, method)(pk=alias).filter(author__name="Ada").distinct()
        original = target.query
        assert list(target.values_list("id", flat=True)) == [1]
        assert target.update(title="changed") == 1
        assert dict(books.values_list("id", "title")) == {1: "changed", 2: "B2", 3: "B3"}
        assert target.query is original
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_joined_update_preserves_assignment_from_pk_alias(db_alias):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        target = books.alias(pk=models.Value("label")).filter(
            author__name="Bob", pk="label"
        ).distinct()
        assert target.update(title=models.F("pk")) == 1
        assert dict(books.values_list("id", "title")) == {1: "B1", 2: "label", 3: "B3"}
        transaction.set_rollback(True, using=db_alias)


def test_async_joined_update_uses_model_key_with_pk_alias():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            target = books.alias(pk=models.Value(1)).filter(author__name="Ada").distinct()
            assert await target.aupdate(title="changed") == 1
            assert {book.id: book.title async for book in books} == {1: "changed", 2: "B2", 3: "B3"}
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).get(pk=1).title == "B1"


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_delete_signal_fallback_restores_filter_on_error(db_alias):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        target = books.filter(_nullable_author_filter()).annotate(marker=models.Value("tag"))
        original = target.query
        sql = original.get_compiler(using=db_alias).as_sql()

        def veto(instance, origin, **kwargs):
            assert origin is target
            assert instance.marker == "tag"
            if instance.pk == 3:
                raise ValueError("veto")

        models.signals.pre_delete.connect(veto, sender=UpstreamBugBook)
        try:
            with pytest.raises(ValueError, match="veto"), transaction.atomic(using=db_alias):
                target.delete()
        finally:
            models.signals.pre_delete.disconnect(veto, sender=UpstreamBugBook)

        assert target.query is original
        assert original.get_compiler(using=db_alias).as_sql() == sql
        assert target.count() == 3
        assert books.count() == 3
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("return_native", [False, True])
def test_single_shadow_read_preserves_chosen_filter(db_alias, return_native):
    with stochelo.patch_django(), stochelo.shadow_check(return_native=return_native):
        books = UpstreamBugBook.objects.using(db_alias)
        target = books.filter(_nullable_author_filter()).order_by("?")
        assert sorted(book.pk for book in target) == ([1, 2, 3] if return_native else [1, 2])


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("mode", ["native", "shadow_native", "shadow_django"])
@pytest.mark.parametrize("exclude", [False, True])
def test_async_stream_matches_filtered_write(db_alias, mode, exclude):
    shadow = nullcontext()
    if mode != "native":
        shadow = stochelo.shadow_check(sample_rate=0.0, return_native=mode == "shadow_native")
    with transaction.atomic(using=db_alias), stochelo.patch_django(), shadow:
        books = UpstreamBugBook.objects.using(db_alias)
        matching = books.filter(_nullable_author_filter())
        target = books.exclude(pk__in=matching.values("pk")) if exclude else matching
        original = target.query
        expected = [1, 2] if mode == "shadow_django" else [1, 2, 3]
        if exclude:
            expected = sorted({1, 2, 3}.difference(expected))

        async def read():
            stream = target.aiterator(chunk_size=1)
            try:
                first = await anext(stream, None)
                assert (first.pk if first else None) == next(iter(expected), None)
            finally:
                await stream.aclose()
            return [book.pk async for book in target.aiterator(chunk_size=2)]

        assert async_to_sync(read)() == expected
        assert target._result_cache is None
        assert target.query is original
        assert target.count() == len(expected)
        assert target.update(title="changed") == len(expected)
        assert list(books.filter(title="changed").values_list("pk", flat=True)) == expected
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["distinct", "slice", "having", "exclude", "difference"])
@pytest.mark.parametrize("mode", ["native", "shadow_native", "shadow_django"])
def test_aggregate_fallback_preserves_selected_rows(db_alias, shape, mode):
    shadow = nullcontext()
    if mode != "native":
        shadow = stochelo.shadow_check(sample_rate=0.0, return_native=mode == "shadow_native")
    with stochelo.patch_django(), shadow:
        books = UpstreamBugBook.objects.using(db_alias)
        matching = books.filter(_nullable_author_filter())
        if shape == "distinct":
            target = matching.distinct()
        elif shape == "slice":
            target = matching.order_by("id")[1:3]
        elif shape == "having":
            target = matching.annotate(n=models.Count("author__name")).filter(n=0)
        elif shape == "exclude":
            target = books.exclude(pk__in=matching.values("pk")).distinct()
        else:
            target = books.order_by().difference(matching.order_by())

        original = target.query
        selected = [book.pk for book in target.all()]
        assert target.aggregate(n=models.Count("*")) == {"n": len(selected)}
        if shape != "difference" or mode != "shadow_django":
            expected = {"n": len(selected), "total": sum(selected) if selected else None}
            aggregates = {"n": models.Count("pk"), "total": models.Sum("pk")}
            assert target.aggregate(**aggregates) == expected
            assert async_to_sync(target.aaggregate)(**aggregates) == expected
        assert target.query is original
        assert target._result_cache is None
        assert [book.pk for book in target] == selected


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize(
    ("operation", "ids"),
    [("union", [1, 2, 3]), ("intersection", [2]), ("difference", [1])],
)
def test_aggregate_uses_combined_columns(db_alias, operation, ids):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        combined = getattr(books.filter(pk__lte=2), operation)(books.filter(pk__gte=2))
        assert combined.aggregate(
            models.Sum("pk"),
            authors=models.Count("author_id"),
            latest=models.Max("title"),
            weight=models.Sum(models.F("id") + 1, filter=Q(pk__gte=2), default=0),
        ) == {
            "pk__sum": sum(ids),
            "authors": sum(pk != 3 for pk in ids),
            "latest": f"B{max(ids)}",
            "weight": sum(pk + 1 for pk in ids if pk >= 2),
        }
        assert sorted(book.pk for book in combined) == ids


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_aggregate_preserves_combined_projection_and_multiplicity(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        projected = books.annotate(weight=models.F("pk") * 10).values("weight", "pk")
        combined = projected.union(projected.filter(pk=2), all=True)
        assert combined.order_by("-pk")[1:3].aggregate(
            total=models.Sum("pk"), weight_sum=models.Sum("weight")
        ) == {"total": 4, "weight_sum": 40}
        assert combined.aggregate(total=models.Sum("pk")) == {"total": 8}
        assert books.union(books).values_list("title", "pk").aggregate(
            total=models.Sum("pk")
        ) == {"total": 6}
        titles = books.values("title")
        with pytest.raises(FieldError, match="combined projection"):
            titles.union(titles).aggregate(total=models.Sum("pk"))
        first = books.filter(pk__in=[]).values("pk")
        assert first.union(books.values("author_id")).aggregate(total=models.Sum("pk")) == {
            "total": 3,
        }
        empty = books.difference(books)
        assert empty.aggregate(models.Count("pk"), total=models.Sum("pk", default=42)) == {
            "pk__count": 0,
            "total": 42,
        }


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize(
    ("operation", "ids"),
    [("union", [1, 2, 3]), ("intersection", [2]), ("difference", [1])],
)
def test_reordered_combined_columns_keep_their_names(db_alias, operation, ids):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by().values("id", "title")
        rows = getattr(books.filter(pk__lte=2), operation)(books.filter(pk__gte=2)).order_by()
        assert list(rows.order_by("id").values("title", "id")) == [
            {"title": f"B{pk}", "id": pk} for pk in ids
        ]
        titles = rows.values_list("title", flat=True)
        assert sorted(titles) == [f"B{pk}" for pk in ids]
        assert list(books.filter(title__in=titles).order_by("id").values_list("id", flat=True)) == ids
        assert list(rows.order_by("id")) == [{"id": pk, "title": f"B{pk}"} for pk in ids]


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("nested", [False, True])
def test_ordered_combination_keeps_requested_fields_on_reuse(db_alias, nested):
    with stochelo.patch_django(), stochelo.direct_driver():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        first = books.filter(pk__lte=2)
        if nested:
            first = first.intersection(first).order_by()
        rows = first.union(books.filter(pk__gte=2)).order_by("-id")
        titles = rows.values("title")
        expected = [{"title": f"B{pk}"} for pk in (3, 2, 1)]
        assert list(titles.iterator()) == expected
        assert list(titles.iterator()) == expected
        assert titles.count() == 3
        assert list(titles) == expected
        tuples = [(row["title"],) for row in expected]
        assert list(rows.values_list("title")) == tuples
        named = list(rows.values_list("title", named=True))
        assert named == tuples
        assert named[0]._fields == ("title",)
        assert named[0].title == "B3"


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_nested_set_ordering_preserves_membership_before_projection(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by().annotate(marker=models.Value(7))
        tail = books.filter(pk__gte=2)
        rows = books.filter(pk__lte=2).union(tail.union(tail).order_by())
        markers = rows.values_list("marker", flat=True).order_by("id")
        assert markers.count() == 3
        assert markers.aggregate(n=models.Count("*")) == {"n": 3}
        assert markers[2:].exists()
        assert not markers[3:].exists()
        assert list(markers) == [7, 7, 7]


def test_async_ordered_combination_returns_only_requested_tuple_fields():
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
            for first in (books, books.union(books).order_by()):
                rows = first.union(books).order_by("id")
                for named in (False, True):
                    titles = rows.values_list("title", named=named)
                    assert [row async for row in titles] == [("B1",), ("B2",), ("B3",)]

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_combined_columns_use_first_branch_names_across_models(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by().values("id", "title")
        authors = UpstreamBugAuthor.objects.using(db_alias).order_by().values("id", "name")
        rows = books.union(authors, all=True).order_by("title")
        named = list(rows.values_list("title", "id", named=True))
        assert [(item.title, item.id) for item in named] == [
            ("Ada", 1), ("B1", 1), ("B2", 2), ("B3", 3), ("Bob", 2),
        ]
        assert [row["title"] for row in rows.values("title")] == [item.title for item in named]
        empty = books.filter(pk__in=[])
        assert list(empty.union(authors).order_by("id").values_list("title", flat=True)) == ["Ada", "Bob"]


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_combined_projection_matches_field_aliases(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by().values("title", "id", "author_id")
        rows = books.union(books).order_by("id")
        assert list(rows.values_list("pk", "author")) == [(1, 1), (2, 2), (3, None)]
        assert rows.values("pk").aggregate(n=models.Sum("pk")) == {"n": 6}
        titles = books.values("title")
        with pytest.raises(FieldError, match="combined projection"):
            list(titles.union(titles).order_by().values("pk"))


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_combined_annotation_projection_matches_aggregate(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        first = books.annotate(weight=models.F("id") * 2).values("id", "weight")
        second = books.annotate(weight=models.F("id") * 3).values("id", "weight")
        weights = first.union(second).order_by().values_list("weight", flat=True)
        assert sorted(weights) == [2, 3, 4, 6, 6, 9]
        assert weights.aggregate(total=models.Sum("weight")) == {"total": sum(weights)}


def test_async_combined_aggregate_uses_output_columns():
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
            combined = books.union(books.filter(pk=2), all=True)
            assert await combined.aaggregate(
                models.Sum("id"), authors=models.Count("author_id")
            ) == {"id__sum": 8, "authors": 3}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def test_async_compiled_aggregate_preserves_selected_rows():
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            matching = books.filter(_nullable_author_filter())
            missing = matching.annotate(n=models.Count("author__name")).filter(n=0)
            assert await missing.aaggregate(n=models.Count("id")) == {"n": 1}
            excluded = books.order_by().difference(matching.order_by())
            assert await excluded.aaggregate(n_books=models.Count("*")) == {"n_books": 0}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("method", ["alias", "annotate"])
def test_bulk_operations_use_model_identity_when_pk_is_an_alias(db_alias, method):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        target = getattr(books, method)(pk=models.Value(1))
        original = target.query
        assert {key: obj.title for key, obj in target.in_bulk([1]).items()} == {1: "B1"}
        assert target.bulk_update([UpstreamBugBook(pk=1, title="changed")], ["title"]) == 1
        assert dict(books.values_list("id", "title")) == {1: "changed", 2: "B2", 3: "B3"}
        assert target.query is original
        assert target.filter(pk=1).count() == 3
        transaction.set_rollback(True, using=db_alias)


def test_model_key_projection_follows_patch_lifetime():
    def read():
        books = UpstreamBugBook.objects.using(SQLITE_ALIAS)
        return books.extra(select={"id": "2"}).get(id=1).pk

    stock = read()
    with stochelo.patch_django():
        assert read() == 1
        stochelo.set_enabled(False)
        try:
            assert read() == stock
        finally:
            stochelo.set_enabled(True)
    assert read() == stock


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("alias", ["pk", "id"])
@pytest.mark.parametrize("method", ["get", "get_or_create", "update_or_create"])
def test_model_key_survives_extra_columns(db_alias, alias, method):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        rows = books.extra(select={alias: "2", "marker": "77"}).filter(id=1)
        if method == "get":
            book = rows.get()
        else:
            book, created = getattr(rows, method)(defaults={"title": "changed"})
            assert not created
        if method != "update_or_create":
            book.title = "changed"
            book.save(update_fields=["title"])
        assert dict(books.values_list("id", "title")) == {1: "changed", 2: "B2", 3: "B3"}
        assert (book.pk, book.marker) == (1, 77)
        assert rows.values_list(alias, "marker").get() == (2, 77)
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_annotated_model_key_keeps_alias_for_filtering_and_values(db_alias):
    seen = []

    def capture(sender, instance, **kwargs):
        seen.append(instance.pk)

    books = UpstreamBugBook.objects.using(db_alias)
    models.signals.post_init.connect(capture, sender=UpstreamBugBook)
    try:
        with stochelo.patch_django(), transaction.atomic(using=db_alias):
            rows = books.annotate(pk=models.F("id") + 1, marker=models.Value(77)).filter(pk=2)
            book = next(rows.iterator())
            assert seen == [1]
            assert (book.pk, book.marker) == (1, 77)
            assert rows.values("pk", "marker").get() == {"pk": 2, "marker": 77}
            book.delete()
            assert list(books.order_by("id").values_list("id", flat=True)) == [2, 3]
            transaction.set_rollback(True, using=db_alias)
    finally:
        models.signals.post_init.disconnect(capture, sender=UpstreamBugBook)


@pytest.mark.parametrize("method", ["aget_or_create", "aupdate_or_create"])
def test_async_upsert_retains_model_key_under_annotation(method):
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            rows = books.annotate(pk=models.F("id") + 1, marker=models.Value(77))
            book, created = await getattr(rows, method)(pk=2, defaults={"title": "changed"})
            assert not created
            if method == "aget_or_create":
                book.title = "changed"
                await book.asave(update_fields=["title"])
            assert [b.pk async for b in books.filter(title="changed")] == [1]
            assert (book.pk, book.marker) == (1, 77)
            assert await rows.values("pk", "marker").aget(id=1) == {"pk": 2, "marker": 77}
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
    assert dict(books.values_list("id", "title")) == {1: "B1", 2: "B2", 3: "B3"}


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("alias", ["pk", "id"])
@pytest.mark.parametrize("field_name", ["pk", "id"])
def test_in_bulk_masks_extra_identity_columns(db_alias, alias, field_name):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        rows = books.extra(select={alias: "2", "marker": "77"})
        original = rows.query
        selected = rows.in_bulk([1], field_name=field_name)
        assert [(key, obj.pk, obj.title, obj.marker) for key, obj in selected.items()] == [
            (1, 1, "B1", 77)
        ]
        selected[1].title = "changed"
        assert books.bulk_update(selected.values(), ["title"]) == 1
        assert dict(books.values_list("id", "title")) == {1: "changed", 2: "B2", 3: "B3"}
        assert rows.query is original
        assert set(original.extra_select) == {alias, "marker"}
        transaction.set_rollback(True, using=db_alias)


def test_async_in_bulk_masks_extra_identity_columns():
    async def read():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        rows = books.extra(select={"id": "2", "marker": "77"})
        selected = await rows.ain_bulk([1, 3])
        assert sorted((key, obj.pk, obj.marker) for key, obj in selected.items()) == [
            (1, 1, 77), (3, 3, 77)
        ]

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_bulk_update_preserves_existing_filter_on_pk_alias(db_alias):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        target = books.alias(pk=models.F("id") + 1).filter(pk=2)
        assert sorted(target.in_bulk([1, 2])) == [1]
        items = [UpstreamBugBook(pk=i, title=f"new{i}") for i in (1, 2, 3)]
        assert target.bulk_update(items, ["title"], batch_size=1) == 1
        assert dict(books.values_list("id", "title")) == {1: "new1", 2: "B2", 3: "B3"}
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("project", [False, True])
def test_bulk_update_keeps_explicit_pk_expression(db_alias, project):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        target = books.annotate(pk=models.Value("label"))
        if project:
            target = target.values("pk", "title")
        item = UpstreamBugBook(pk=2, title=models.F("pk"))
        assert target.bulk_update([item], ["title"]) == 1
        assert item.title == models.F("pk")
        assert dict(books.values_list("id", "title")) == {1: "B1", 2: "label", 3: "B3"}
        transaction.set_rollback(True, using=db_alias)


def test_async_bulk_operations_use_model_identity_with_pk_alias():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            target = books.alias(pk=models.Value(1))
            assert sorted(await target.ain_bulk([2])) == [2]
            items = [UpstreamBugBook(pk=i, title=f"new{i}") for i in (1, 2)]
            assert await target.abulk_update(items, ["title"]) == 2
            assert {book.id: book.title async for book in books} == {1: "new1", 2: "new2", 3: "B3"}
            target = books.alias(pk=models.Value("label"))
            item = UpstreamBugBook(pk=3, title=models.F("pk"))
            assert await target.abulk_update([item], ["title"]) == 1
            assert (await books.aget(id=3)).title == "label"
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).get(pk=1).title == "B1"


def _count_filtered_books(db_alias):
    return UpstreamBugBook.objects.using(db_alias).annotate(
        n=models.Count("pk", filter=Q(pk=2))
    ).filter(n=1)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["update", "bulk_update", "delete"])
def test_count_filtered_writes_target_selected_books(db_alias, operation):
    books = UpstreamBugBook.objects.using(db_alias)
    original = dict(books.values_list("pk", "title"))
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        matches = _count_filtered_books(db_alias)
        assert [book.pk for book in matches] == [2]
        if operation == "delete":
            assert matches.delete() == (1, {UpstreamBugBook._meta.label: 1})
        elif operation == "bulk_update":
            items = [UpstreamBugBook(pk=pk, title="changed") for pk in original]
            assert matches.bulk_update(items, ["title"], batch_size=1) == 1
        else:
            assert matches.update(title="changed") == 1
        expected = {1: "B1", 3: "B3"}
        if operation != "delete":
            expected[2] = "changed"
        assert dict(books.values_list("pk", "title")) == expected
        transaction.set_rollback(True, using=db_alias)
    assert dict(books.values_list("pk", "title")) == original


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_count_filtered_update_preserves_query_and_assignments(db_alias):
    from django.test.utils import CaptureQueriesContext

    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        books = UpstreamBugBook.objects.using(db_alias)
        matches = books.alias(
            n=models.Count("id", filter=Q(pk=2)),
            label=models.functions.Lower("title"),
        ).filter(Q(n=1) | Q(pk=3))
        original = matches.query
        with CaptureQueriesContext(connections[db_alias]) as statements:
            assert matches.update(title=models.F("label")) == 2
        assert len(statements) == 1
        assert matches.query is original
        assert list(books.order_by("pk").values_list("title", flat=True)) == ["B1", "b2", "b3"]
        assert sorted(book.pk for book in matches) == [2, 3]
        assert matches.filter(pk=1).update(title="unexpected") == 0
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("operation", ["aupdate", "abulk_update", "adelete"])
def test_async_count_filtered_writes_target_selected_books(operation):
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            matches = _count_filtered_books(POSTGRES_ALIAS)
            if operation == "adelete":
                assert (await matches.adelete())[0] == 1
            elif operation == "abulk_update":
                items = [UpstreamBugBook(pk=i, title="changed") for i in (1, 2, 3)]
                assert await matches.abulk_update(items, ["title"], batch_size=1) == 1
            else:
                assert await matches.aupdate(title="changed") == 1
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            expected = {1: "B1", 3: "B3"}
            if operation != "adelete":
                expected[2] = "changed"
            assert {book.pk: book.title async for book in books} == expected
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).get(pk=2).title == "B2"


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("sample_rate", [0.0, 1.0])
@pytest.mark.parametrize("operation", ["update", "bulk_update", "ranked", "delete"])
def test_stock_shadow_writes_keep_selected_keys(db_alias, sample_rate, operation):
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        books = UpstreamBugBook.objects.using(db_alias)
        target = books.alias(pk=models.Value(1)).filter(author__name="Ada").distinct()
        with stochelo.shadow_check(sample_rate=sample_rate, return_native=False):
            if operation == "update":
                assert target.update(title="changed") == 1
            elif operation == "bulk_update":
                item = UpstreamBugBook(pk=1, title="changed")
                assert books.alias(pk=models.Value(1)).bulk_update([item], ["title"]) == 1
            elif operation == "ranked":
                matches = _ranked_books(db_alias).filter(position=1)
                items = [UpstreamBugBook(pk=pk, title="changed") for pk in (1, 2, 3)]
                assert matches.bulk_update(items, ["title"], batch_size=1) == 1
            else:
                assert _count_filtered_books(db_alias).delete()[0] == 1
        expected = {1: "B1", 3: "B3"} if operation == "delete" else {
            1: "changed", 2: "B2", 3: "B3",
        }
        assert dict(books.values_list("id", "title")) == expected
        transaction.set_rollback(True, using=db_alias)


def _ranked_books(db_alias):
    return UpstreamBugBook.objects.using(db_alias).annotate(
        position=models.Window(
            models.functions.RowNumber(), order_by=models.F("title").asc()
        ),
    )


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["update", "bulk_update", "delete"])
def test_window_filtered_writes_target_ranked_books(db_alias, operation):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        matches = _ranked_books(db_alias).filter(position__lte=2)
        assert sorted(book.pk for book in matches) == [1, 2]
        if operation == "delete":
            assert matches.delete()[0] == 2
        elif operation == "bulk_update":
            items = [UpstreamBugBook(pk=pk, title=f"Z{pk}") for pk in (1, 2, 3)]
            assert matches.bulk_update(items, ["title"], batch_size=1) == 2
        else:
            assert matches.update(title="changed") == 2
        expected = {3: "B3"}
        if operation == "bulk_update":
            expected.update({1: "Z1", 2: "Z2"})
        elif operation == "update":
            expected.update({1: "changed", 2: "changed"})
        assert dict(books.values_list("pk", "title")) == expected
        transaction.set_rollback(True, using=db_alias)
    assert list(books.order_by("id").values_list("title", flat=True)) == ["B1", "B2", "B3"]


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_window_bulk_update_ranks_after_having_before_limiting_keys(db_alias):
    books = UpstreamBugBook.objects.using(db_alias)
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        matches = _ranked_books(db_alias).annotate(
            n=models.Count("id", filter=Q(id__gte=2)),
        ).filter(n=1, position=1)
        assert [book.pk for book in matches] == [2]
        items = [UpstreamBugBook(pk=pk, title="Z") for pk in (1, 2, 3)]
        assert matches.bulk_update(items, ["title"], batch_size=1) == 1
        assert dict(books.values_list("pk", "title")) == {1: "B1", 2: "Z", 3: "B3"}
        transaction.set_rollback(True, using=db_alias)


def test_window_bulk_update_respects_sqlite_parameter_limit():
    import sqlite3

    books = UpstreamBugBook.objects.using(SQLITE_ALIAS)
    with transaction.atomic(using=SQLITE_ALIAS):
        books.bulk_create(UpstreamBugBook(pk=i, title=f"B{i:02}") for i in range(4, 91))
        connection = connections[SQLITE_ALIAS].connection
        limit = sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER
        original_limit = connection.setlimit(limit, 48)
        try:
            with stochelo.patch_django():
                matches = _ranked_books(SQLITE_ALIAS).filter(position__lte=51)
                expected = {book.pk for book in matches}
                items = [UpstreamBugBook(pk=i, title="Z") for i in range(1, 91)]
                assert matches.bulk_update(items, ["title"], batch_size=5) == 51
                assert set(books.filter(title="Z").values_list("pk", flat=True)) == expected
        finally:
            connection.setlimit(limit, original_limit)
        transaction.set_rollback(True, using=SQLITE_ALIAS)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("joined", [False, True])
def test_update_keeps_window_filter_after_replacing_annotation(db_alias, joined):
    books = UpstreamBugBook.objects.using(db_alias)
    with stochelo.patch_django(), transaction.atomic(using=db_alias):
        matches = _ranked_books(db_alias).filter(position=1).alias(position=models.Value(7))
        if joined:
            matches = matches.filter(author__name__isnull=False)
        assert [row.pk for row in matches.all()] == [1]
        assert matches.update(title="changed") == 1
        assert dict(books.values_list("pk", "title")) == {1: "changed", 2: "B2", 3: "B3"}
        transaction.set_rollback(True, using=db_alias)
    assert books.get(pk=1).title == "B1"


@pytest.mark.parametrize("batch_size", [None, 1, 3])
def test_async_update_keeps_window_filter_after_replacing_annotation(batch_size):
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            matches = _ranked_books(POSTGRES_ALIAS).filter(position=1).annotate(
                position=models.F("id"),
            )
            if batch_size is None:
                assert await matches.aupdate(title="changed") == 1
            else:
                items = [UpstreamBugBook(pk=pk, title="changed") for pk in (1, 2, 3)]
                assert await matches.abulk_update(items, ["title"], batch_size=batch_size) == 1
            assert {b.pk: b.title async for b in books} == {1: "changed", 2: "B2", 3: "B3"}
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).get(pk=1).title == "B1"


def test_async_window_filtered_writes_keep_the_same_rank_across_batches():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = _ranked_books(POSTGRES_ALIAS)
            matches = books.filter(position__lte=2)
            items = [UpstreamBugBook(pk=pk, title=f"Z{pk}") for pk in (1, 2, 3)]
            assert await matches.abulk_update(items, ["title"], batch_size=1) == 2
            assert {row.pk: row.title async for row in books} == {1: "Z1", 2: "Z2", 3: "B3"}
            assert await books.filter(position=2).aupdate(title="changed") == 1
            assert (await books.filter(position=1).adelete())[0] == 1
            assert {row.pk: row.title async for row in books.all()} == {1: "changed", 2: "Z2"}
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).count() == 3


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_count_combined_models_with_multiple_related_rows(db_alias):
    with transaction.atomic(using=db_alias):
        UpstreamBugBook.objects.using(db_alias).create(pk=4, title="extra", author_id=1)
        with stochelo.patch_django():
            authors = UpstreamBugAuthor.objects.using(db_alias).order_by()
            rows = authors.union(authors).order_by("upstreambugbook__id")
            assert sorted(obj.pk for obj in rows.all()) == [1, 1, 2]
            assert rows.count() == rows[:10].count() == 3
            assert rows.aggregate(total=models.Count("*")) == {"total": 3}
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["offset", "having", "extra", "constant", "empty", "distinct", "first"])
def test_grouped_exists_keeps_the_selected_groups(db_alias, shape):
    def page():
        books = UpstreamBugBook.objects.using(db_alias)
        if shape in ("constant", "empty"):
            if shape == "empty":
                books = books.filter(pk__lt=0)
            keys = books.order_by().annotate(key=models.Value(1)).values("key")
            rows = keys.annotate(n=models.Count("id")).values("n")
            return rows[1:] if shape == "constant" else rows
        groups = books.values("author__country").annotate(n=models.Count("id"))
        if shape == "distinct":
            return groups.filter(n__gte=2).distinct()
        groups = groups.order_by("id")
        if shape == "first":
            return groups.filter(n__gte=2).distinct()[:1]
        if shape == "extra":
            groups = groups.extra(where=["1 = 1"])
        if shape == "having":
            return groups.filter(n__gte=2)
        return groups.values("n")[2:]

    expected = bool(list(page()))
    assert expected is (shape in ("offset", "extra", "empty"))

    async def verify():
        async with stochelo.aatomic(using=db_alias):
            assert await page().aexists() is expected

    with stochelo.patch_django(), stochelo.direct_driver():
        books = UpstreamBugBook.objects.using(db_alias)
        assert page().exists() is expected
        assert books.filter(models.Exists(page())).exists() is expected
        assert books.annotate(present=models.Exists(page())).get(pk=1).present is expected
        if db_alias == POSTGRES_ALIAS and shape != "extra":
            asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["update", "bulk", "delete"])
def test_grouped_exists_restricts_write_targets(db_alias, operation):
    books = UpstreamBugBook.objects.using(db_alias)
    before = list(books.values_list("pk", "title"))
    with transaction.atomic(using=db_alias), stochelo.patch_django(), stochelo.direct_driver():
        inner = (
            UpstreamBugBook.objects.using(db_alias)
            .order_by("pk").values("author__country").annotate(n=models.Count("pk"))
            .filter(n__gt=1)
        )
        assert list(inner) == []
        target = UpstreamBugBook.objects.using(db_alias).filter(models.Exists(inner))
        if operation == "update":
            changed = target.update(title="changed")
        elif operation == "bulk":
            rows = [UpstreamBugBook(pk=pk, title="changed") for pk, _ in before]
            changed = target.bulk_update(rows, ["title"], batch_size=1)
        else:
            changed = target.delete()[0]
        assert list(books.values_list("pk", "title")) == before
        assert changed == 0
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("kind", ["count", "window"])
@pytest.mark.parametrize(
    "operation,projection",
    [
        ("update", "extra"), ("bulk", "extra"), ("delete", "extra"),
        ("update", "annotation"), ("bulk", "annotation"), ("update", "alias"),
    ],
)
def test_extra_id_writes_use_physical_keys(db_alias, kind, operation, projection):
    books = UpstreamBugBook.objects.using(db_alias)
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        target = books.filter(id=1)
        if kind == "count":
            target = target.annotate(n=models.Count("id")).filter(n=1)
        else:
            rank = models.Window(models.functions.RowNumber(), order_by="id")
            target = target.annotate(n=rank).filter(n=1)
        if projection == "extra":
            target = target.extra(select={"id": "2"})
        elif projection == "annotation":
            target = target.values("title").annotate(id=models.Value(2))
        else:
            target = target.values("title").alias(id=models.Value(2))
        if operation == "bulk":
            rows = [UpstreamBugBook(pk=i, title="changed") for i in (1, 2)]
            changed = target.bulk_update(rows, ["title"], batch_size=1)
        elif operation == "delete":
            changed = target.delete()[0]
        else:
            changed = target.update(title="changed")
        expected = [(2, "B2"), (3, "B3")]
        if operation != "delete":
            expected.insert(0, (1, "changed"))
        assert list(books.values_list("id", "title")) == expected
        assert changed == 1
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("kind", ["annotation", "expression", "extra", "column"])
def test_delete_collects_model_keys_when_projection_shadows_pk(db_alias, kind):
    authors = UpstreamBugAuthor.objects.using(db_alias)
    books = UpstreamBugBook.objects.using(db_alias)
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        target = authors.filter(id=1)
        if kind == "extra":
            target = target.extra(select={"pk": "2"})
        elif kind == "column":
            target = target.extra(select={"id": "2"})
        elif kind == "expression":
            target = target.annotate(pk=models.F("id") + 1).filter(pk=2)
        else:
            target = target.annotate(pk=models.Value(2))
        original = target.query
        assert target.delete() == (
            2, {UpstreamBugAuthor._meta.label: 1, UpstreamBugBook._meta.label: 1}
        )
        assert target.query is original
        assert list(authors.values_list("id", flat=True)) == [2]
        assert list(books.values_list("id", flat=True)) == [2, 3]
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_delete_signals_see_the_filtered_book_with_a_pk_annotation(db_alias):
    seen = []

    def capture(sender, instance, signal, using, **kwargs):
        seen.append((signal, using, instance.pk, instance.title, instance.label))

    signals = (models.signals.pre_delete, models.signals.post_delete)
    books = UpstreamBugBook.objects.using(db_alias)
    for signal in signals:
        signal.connect(capture, sender=UpstreamBugBook)
    try:
        with transaction.atomic(using=db_alias), stochelo.patch_django():
            target = books.annotate(pk=models.Value(2), label=models.Value("note")).filter(id=1)
            assert target.delete() == (1, {UpstreamBugBook._meta.label: 1})
            assert seen == [(signal, db_alias, 1, "B1", "note") for signal in signals]
            assert list(books.values_list("id", flat=True)) == [2, 3]
            transaction.set_rollback(True, using=db_alias)
    finally:
        for signal in signals:
            signal.disconnect(capture, sender=UpstreamBugBook)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["selected", "ordered"])
def test_grouped_key_alias_after_values_preserves_related_groups(db_alias, shape):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = authors.annotate(n=models.Count("upstreambugbook")).values("name", "n")
        book = models.F("upstreambugbook__id")
        if shape == "selected":
            rows = rows.annotate(id=book).order_by()
        else:
            rows = rows.alias(id=book).order_by(models.F("id").asc())
        target = rows.filter(n__gt=1)
        assert list(target.all()) == []
        assert target.update(name="changed") == 0
        items = [UpstreamBugAuthor(pk=i, name="changed") for i in (1, 2)]
        assert target.bulk_update(items, ["name"], batch_size=1) == 0
        assert list(authors.values_list("name", flat=True)) == ["Ada", "Bob"]
        transaction.set_rollback(True, using=db_alias)


def test_grouped_key_alias_constant_ordering_uses_group_columns():
    authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
    with transaction.atomic(using=POSTGRES_ALIAS), stochelo.patch_django():
        rows = authors.annotate(n=models.Count("id"), pk=models.Value(2))
        target = rows.filter(n=1).order_by(models.F("pk").asc())
        assert target.update(name="changed") == 2
        transaction.set_rollback(True, using=POSTGRES_ALIAS)


def _grouped_key_alias(authors, shape):
    rows = authors.annotate(n=models.Count("upstreambugbook"))
    book = models.F("upstreambugbook__id")
    if shape == "selected":
        return rows.annotate(pk=book).order_by()
    return rows.alias(pk=book).order_by("-pk")


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["selected", "ordered"])
def test_grouped_key_alias_uses_original_groups_for_batches(db_alias, shape):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = _grouped_key_alias(authors, shape)
        items = [UpstreamBugAuthor(pk=i, name="changed") for i in (1, 2)]
        assert rows.filter(n__gt=1).in_bulk([1, 2]) == {}
        assert rows.filter(n__gt=1).bulk_update(items, ["name"], batch_size=1) == 0
        assert list(authors.values_list("name", flat=True)) == ["Ada", "Bob"]
        found = rows.filter(n=1).in_bulk([1, 2])
        assert {key: obj.n for key, obj in found.items()} == {1: 1, 2: 1}
        assert rows.filter(n=1).bulk_update(items, ["name"], batch_size=1) == 2
        assert list(authors.values_list("name", flat=True)) == ["changed", "changed"]
        transaction.set_rollback(True, using=db_alias)


def test_async_grouped_key_alias_preserves_batch_membership():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            rows = _grouped_key_alias(authors, "ordered").filter(n__gt=1)
            assert await rows.ain_bulk([1, 2]) == {}
            items = [UpstreamBugAuthor(pk=i, name="changed") for i in (1, 2)]
            assert await rows.abulk_update(items, ["name"], batch_size=1) == 0
            assert [row.name async for row in authors] == ["Ada", "Bob"]
            scalar = authors.annotate(n=models.Count("id"), pk=models.Value(2))
            target = scalar.filter(n=1).order_by(models.F("pk").asc())
            assert await target.abulk_update(items, ["name"], batch_size=1) == 2
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).count() == 3


def _ranked_authors(db_alias, function):
    authors = UpstreamBugAuthor.objects.using(db_alias)
    return authors.annotate(
        pos=models.Window(function, order_by="id")
    ).order_by("upstreambugbook__id")


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["update", "bulk", "delete"])
@pytest.mark.parametrize("default", [False, True])
def test_related_ordering_before_ranked_writes(db_alias, operation, default, monkeypatch):
    if default:
        monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        books.create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        if default:
            ranked = authors.annotate(pos=models.Window(models.functions.RowNumber(), order_by="id"))
        else:
            ranked = _ranked_authors(db_alias, models.functions.RowNumber())
        assert ranked.filter(pos=3).exists()
        assert not ranked.order_by().filter(pos=3).exists()
        target = ranked.filter(pos__lte=2)
        assert [obj.id for obj in target.all()] == [1, 1]
        if operation == "delete":
            assert target.delete()[0] == 3
            assert list(authors.values_list("id", flat=True)) == [2]
            assert list(books.values_list("id", flat=True)) == [2, 3]
        else:
            if operation == "bulk":
                items = [UpstreamBugAuthor(pk=i, name="changed") for i in (1, 2)]
                changed = target.bulk_update(items, ["name"], batch_size=1)
            else:
                changed = target.update(name="changed")
            assert changed == 1
            assert list(authors.order_by("id").values_list("name", flat=True)) == ["changed", "Bob"]
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_related_ordering_before_ranked_distinct_pages(db_alias):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        ranked = _ranked_authors(db_alias, models.functions.Rank()).filter(pos=1).distinct()
        assert [obj.id for obj in ranked.all()] == [1, 1]
        assert ranked.count() == 2
        assert ranked[1:].exists()
        assert not ranked[2:].exists()
        for offset, expected in [(0, 2), (1, 2), (2, 0)]:
            assert authors.filter(models.Exists(ranked[offset:])).count() == expected
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_ranked_projection_retains_repeated_fields(db_alias):
    with stochelo.patch_django(), stochelo.direct_driver():
        rows = UpstreamBugAuthor.objects.using(db_alias).order_by()
        position = models.Window(models.functions.RowNumber(), order_by="id")
        rows = rows.annotate(books=models.Count("upstreambugbook"), rn=position)
        rows = rows.filter(rn__lte=2).annotate(identity=models.F("id"), other=models.F("id"))
        pairs = rows.order_by("identity").values_list("id", "identity", "other")
        expected = [(1, 1, 1), (2, 2, 2)]
        assert list(pairs.iterator(chunk_size=1)) == expected
        assert list(pairs) == expected

        async def read():
            async with stochelo.aatomic(using=db_alias):
                return [pair async for pair in pairs.all()]

        if db_alias == POSTGRES_ALIAS:
            assert asyncio.run(read()) == expected


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_ranked_projection_preserves_named_columns(db_alias):
    from django.db.models.sql.compiler import SQLCompiler

    def rows():
        authors = UpstreamBugAuthor.objects.using(db_alias).order_by()
        position = models.Window(models.functions.RowNumber(), order_by="id")
        ranked = authors.annotate(books=models.Count("upstreambugbook"), rn=position)
        return ranked.filter(rn__lte=2).annotate(qual0=models.Value(77), col1=models.Value(-1))

    def values():
        return list(rows().values_list("id", "qual0"))

    stock = values()
    original = SQLCompiler.get_qualify_sql
    with stochelo.patch_django():
        stochelo.set_enabled(False)
        try:
            assert values() == stock
        finally:
            stochelo.set_enabled(True)
        assert sorted(values()) == [(1, 77), (2, 77)]
        ordered = rows().order_by(models.functions.Lower("name"))
        assert [(a.id, a.qual0, a.col1) for a in ordered] == [(1, 77, -1), (2, 77, -1)]
        assert ordered.distinct().aggregate(points=models.Sum("qual0")) == {"points": 154}
    assert SQLCompiler.get_qualify_sql is original
    assert values() == stock


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("prefetch", [False, True])
def test_async_ranked_cascade_uses_model_key_with_joined_pk_alias(grouped, prefetch):
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.filter(id=2).aupdate(author_id=1)
            rows = authors.order_by()
            if grouped:
                rows = rows.annotate(n=models.Count("upstreambugbook")).filter(n=1)
            position = models.Window(models.functions.RowNumber(), order_by="id")
            target = rows.annotate(pos=position).filter(pos__lte=2)
            target = target.annotate(pk=models.F("upstreambugbook__id"))
            if prefetch:
                target = target.prefetch_related("upstreambugbook_set")
            deleted, counts = await target.adelete()
            assert deleted == 3
            assert counts[UpstreamBugAuthor._meta.label] == 1
            assert counts[UpstreamBugBook._meta.label] == 2
            assert [obj.id async for obj in authors] == [2]
            assert [obj.id async for obj in books] == [3]
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert list(UpstreamBugAuthor.objects.using(POSTGRES_ALIAS).values_list("id", flat=True)) == [1, 2]


def test_async_related_ordering_before_ranked_cascade():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            ranked = _ranked_authors(POSTGRES_ALIAS, models.functions.RowNumber())
            assert await ranked.filter(pos=3).aexists()
            assert (await ranked.filter(pos__lte=2).adelete())[0] == 3
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            assert [obj.id async for obj in authors] == [2]
            assert [obj.id async for obj in books] == [2, 3]
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())


def _ordered_authors(db_alias, shape, minimum):
    authors = UpstreamBugAuthor.objects.using(db_alias)
    if shape == "extra":
        authors = authors.extra(where=["1 = 1"])
    rows = authors.annotate(n=models.Count("upstreambugbook")).filter(n__gte=minimum)
    if shape == "selected":
        return rows.annotate(book_title=models.F("upstreambugbook__title")).order_by()
    rows = rows.order_by("upstreambugbook__id")
    return rows.distinct() if shape == "distinct" else rows


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["ordering", "selected", "extra", "distinct"])
@pytest.mark.parametrize("operation", ["update", "bulk", "delete"])
def test_author_writes_preserve_related_groups(db_alias, shape, operation):
    with transaction.atomic(using=db_alias):
        books = UpstreamBugBook.objects.using(db_alias)
        books.create(pk=4, author_id=1, title="extra")
        rows = _ordered_authors(db_alias, shape, 2)
        assert list(rows) == []
        with stochelo.patch_django():
            authors = UpstreamBugAuthor.objects.using(db_alias)
            target = _ordered_authors(db_alias, shape, 2)
            if operation == "update":
                changed = target.update(name="changed")
            elif operation == "bulk":
                items = [UpstreamBugAuthor(pk=pk, name="changed") for pk in (1, 2)]
                changed = target.bulk_update(items, ["name"], batch_size=1)
            else:
                changed = target.delete()[0]
            assert list(authors.values_list("pk", "name")) == [(1, "Ada"), (2, "Bob")]
            assert list(books.values_list("pk", flat=True)) == [1, 2, 3, 4]
            assert changed == 0
            assert _ordered_authors(db_alias, shape, 1).update(name="matched") == 2
            assert list(authors.values_list("name", flat=True)) == ["matched", "matched"]
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("operation", ["aupdate", "abulk_update", "adelete"])
def test_async_author_writes_preserve_related_groups(operation):
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            target = _ordered_authors(POSTGRES_ALIAS, "ordering", 2)
            if operation == "adelete":
                changed = (await target.adelete())[0]
            elif operation == "abulk_update":
                items = [UpstreamBugAuthor(pk=pk, name="changed") for pk in (1, 2)]
                changed = await target.abulk_update(items, ["name"], batch_size=1)
            else:
                changed = await target.aupdate(name="changed")
            assert {row.pk: row.name async for row in authors} == {1: "Ada", 2: "Bob"}
            assert [row.pk async for row in books] == [1, 2, 3, 4]
            assert changed == 0
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).count() == 3


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["model", "extra", "flat"])
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_ordered_offset_exists_preserves_correlated_write_targets(db_alias, shape, operation):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        books.create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        ordered = authors.order_by("upstreambugbook__id")
        if shape == "extra":
            ordered = ordered.extra(where=["1 = 1"])
        elif shape == "flat":
            ordered = ordered.values_list("id", flat=True)
        assert ordered[2:].exists()
        assert not ordered[3:].exists()
        second = ordered.filter(id=models.OuterRef("pk"))[1:]
        assert list(authors.filter(models.Exists(second)).values_list("id", flat=True)) == [1]
        target = authors.filter(~models.Exists(second))
        if operation == "update":
            assert target.update(name="changed") == 1
            assert list(authors.values_list("name", flat=True)) == ["Ada", "changed"]
        else:
            assert target.delete()[0] == 2
            assert list(authors.values_list("id", flat=True)) == [1]
            assert list(books.values_list("id", flat=True)) == [1, 3, 4]
        transaction.set_rollback(True, using=db_alias)


def test_async_ordered_offset_exists_preserves_correlated_write_targets():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            ordered = authors.order_by("upstreambugbook__id")
            assert await ordered[2:].aexists()
            second = ordered.filter(id=models.OuterRef("pk"))[1:]
            assert await authors.filter(~models.Exists(second)).aupdate(name="changed") == 1
            assert [a.name async for a in authors] == ["Ada", "changed"]
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())


def test_async_correlated_group_offset_selects_the_write_targets():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            peers = (
                books.filter(author_id=models.OuterRef("author_id"))
                .values("author_id").annotate(n=models.Count("pk")).order_by("pk")
            )
            target = books.filter(models.Exists(peers[1:]))
            assert await target.aupdate(title="changed") == 2
            assert {book.pk: book.title async for book in books} == {
                1: "changed", 2: "B2", 3: "B3", 4: "changed",
            }
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert list(UpstreamBugBook.objects.using(POSTGRES_ALIAS).values_list("title", flat=True)) == [
        "B1", "B2", "B3",
    ]


def _single_group_total(rows):
    return (
        rows.annotate(bucket=models.Value(1))
        .values("bucket")
        .annotate(total=models.Count("pk"))
        .values_list("total", flat=True)
    )


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("extra", [False, True])
def test_single_group_total_ignores_model_ordering(db_alias, extra):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        if extra:
            books = books.extra(where=["1 = 1"])
        rows = _single_group_total(books)
        assert list(rows.all()) == [3]
        assert rows.count() == 1
        assert rows.exists()
        assert not rows[1:].exists()
        assert list(rows.filter(total__gte=3)) == [3]
        assert not rows.filter(total__gt=3).exists()
        assert list(_single_group_total(books.filter(pk__lt=0))) == [0]
        assert rows.aggregate(total=models.Sum("total")) == {"total": 3}
        assert list(rows.order_by("id")) == [1, 1, 1]
        assert list(rows.distinct()) == [1, 1, 1]
        assert list(rows.all()) == [3]


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_single_group_total_hidden_by_alias_preserves_projection(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        hidden = books.annotate(bucket=models.Value(1)).values("bucket").alias(n=models.Count("id"))
        match = hidden.filter(n=3)
        assert list(match.all()) == [{"bucket": 1}]
        assert list(match.annotate(label=models.Value("kept"))) == [{"bucket": 1, "label": "kept"}]
        assert list(hidden.filter(id__lt=0, n=0)) == [{"bucket": 1}]
        assert match.count() == 1
        assert not hidden.filter(n=2).exists()
        assert list(books.filter(id__in=match).values_list("id", flat=True)) == [1]
        left = match.order_by().values_list("bucket", flat=True)
        right = books.filter(pk=2).order_by().values_list("id", flat=True)
        assert sorted(left.union(right, all=True).order_by()) == [1, 2]


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_single_group_total_keeps_default_ordering_joins(db_alias, monkeypatch):
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = _single_group_total(authors)
        assert list(rows.all()) == [3]
        assert list(rows.order_by()) == [2]
        assert list(rows.order_by("upstreambugbook__id")) == [1, 1, 1]
        assert rows.aggregate(s=models.Sum("total")) == {"s": 3}
        transaction.set_rollback(True, using=db_alias)


def test_async_single_group_total_ignores_model_ordering():
    async def verify():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            rows = _single_group_total(UpstreamBugBook.objects.using(POSTGRES_ALIAS))
            assert [v async for v in rows.all()] == [3]
            assert await rows.acount() == 1
            assert await rows.aexists()
            assert not await rows[1:].aexists()
            assert await rows.aaggregate(s=models.Sum("total")) == {"s": 3}

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["model", "flat", "extra"])
def test_ordering_join_totals_match_model_rows(db_alias, shape):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = authors.order_by("id", "upstreambugbook__id")
        if shape == "flat":
            rows = rows.values_list("id", flat=True)
        elif shape == "extra":
            rows = rows.extra(where=["1 = 1"])
        assert rows.count() == 3
        assert rows.aggregate(num=models.Count("*"), total=models.Sum("id")) == {"num": 3, "total": 4}
        assert rows.order_by("id").count() == 2
        assert rows.order_by().aggregate(total=models.Sum("id")) == {"total": 3}
        assert rows._result_cache is None
        assert len(rows) == rows.count() == 3
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["model", "extra", "expression", "distinct"])
@pytest.mark.parametrize("operation", ["update", "bulk", "delete"])
def test_default_ordering_having_write_targets(db_alias, shape, operation, monkeypatch):
    order = "upstreambugbook__id"
    if shape == "expression":
        order = models.F(order).desc()
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [order])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        books.create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        grouped = authors.annotate(n=models.Count("id"))
        if shape == "extra":
            grouped = grouped.extra(where=["1 = 1"])
        elif shape == "distinct":
            grouped = grouped.distinct()
        rows = grouped.filter(n=1)
        keys = [1, 1, 2] if shape == "distinct" else [2]
        assert sorted(obj.id for obj in rows.all()) == keys
        assert sorted(obj.id for obj in rows.order_by()) == [1, 2]
        if shape != "distinct":
            assert rows.count() == 1
            assert rows.aggregate(num=models.Count("*"), total=models.Sum("id")) == {"num": 1, "total": 2}
            projected = authors.values("id").annotate(n=models.Count("id")).filter(n=1)
            assert projected.aggregate(total=models.Sum("id")) == {"total": 2}
            assert grouped.filter(n=2).exists()
            assert authors.order_by().filter(models.Exists(grouped.filter(n=2))).exists()
        expected = sorted(set(keys))
        if operation == "delete":
            assert rows.delete()[1][UpstreamBugAuthor._meta.label] == len(expected)
            assert list(books.order_by("id").values_list("id", flat=True)) == (
                [3] if shape == "distinct" else [1, 3, 4]
            )
        else:
            if operation == "bulk":
                items = [UpstreamBugAuthor(pk=i, name="changed") for i in (1, 2)]
                changed = rows.bulk_update(items, ["name"], batch_size=1)
            else:
                changed = rows.update(name="changed")
            assert changed == len(expected)
            assert list(authors.filter(name="changed").order_by("id").values_list("id", flat=True)) == expected
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("shape", ["related", "expression", "local"])
def test_async_default_ordering_having_write_targets(monkeypatch, shape):
    order = "upstreambugbook__id"
    if shape == "expression":
        order = models.F(order).desc()
    elif shape == "local":
        order = models.functions.Lower("name")
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [order])

    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            rows = authors.alias(n=models.Count("id")).filter(n=1)
            expected = [1, 2] if shape == "local" else [2]
            assert sorted([obj.id async for obj in rows.all()]) == expected
            assert await rows.acount() == len(expected)
            assert await rows.aaggregate(total=models.Sum("id")) == {"total": sum(expected)}
            assert await rows[1:].aexists() == (len(expected) > 1)
            assert await rows.aupdate(name="changed") == len(expected)
            assert [obj.id async for obj in authors.order_by("id").filter(name="changed")] == expected
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["model", "values", "extra", "expression"])
def test_related_default_ordering_preserves_page_and_write_membership(db_alias, shape, monkeypatch):
    order = "upstreambugbook__id"
    if shape == "expression":
        order = models.functions.Lower("upstreambugbook__title")
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [order])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = authors.all()
        if shape == "values":
            rows = rows.values("id")
        elif shape == "extra":
            rows = rows.extra(where=["1 = 1"])
        assert sorted(rows.values_list("id", flat=True)) == [1, 1, 2]
        assert rows.count() == 3
        assert rows.aggregate(n=models.Count("*"), total=models.Sum("id")) == {"n": 3, "total": 4}
        assert rows[2:].exists()
        assert not rows[3:].exists()
        assert rows.order_by().count() == rows.order_by("id").count() == 2
        second = rows.filter(id=models.OuterRef("pk"))[1:]
        target = authors.order_by().filter(~models.Exists(second))
        assert target.update(name="changed") == 1
        assert list(authors.order_by("id").values_list("name", flat=True)) == ["Ada", "changed"]
        transaction.set_rollback(True, using=db_alias)


def test_async_related_default_ordering_expression_count(monkeypatch):
    order = models.functions.Lower("upstreambugbook__title")
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [order])

    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            assert await authors.acount() == 3
            assert await authors.order_by().acount() == 2
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(read())


def test_async_related_default_ordering_limits_writes(monkeypatch):
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])

    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            rows = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS).all()
            assert await rows.acount() == 3
            assert await rows.aaggregate(total=models.Sum("id")) == {"total": 4}
            assert await rows[2:].aexists()
            second = rows.filter(id=models.OuterRef("pk"))[1:]
            target = rows.order_by().filter(~models.Exists(second))
            assert (await target.adelete())[0] == 2
            assert [book.id async for book in books.order_by("id")] == [1, 3, 4]
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_ordering_join_totals_include_rows_before_ranking(db_alias):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = authors.order_by("upstreambugbook__id").annotate(
            rank=models.Window(models.functions.RowNumber(), order_by="id"),
        ).filter(rank__gt=1)
        assert rows.aggregate(num=models.Count("*"), total=models.Sum("id")) == {"num": 2, "total": 3}
        assert rows.count() == len(rows) == 2
        assert rows.order_by().count() == 1
        transaction.set_rollback(True, using=db_alias)


def test_async_ordering_join_totals_match_model_rows():
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            rows = authors.order_by(models.F("upstreambugbook__id").desc())
            assert await rows.acount() == 3
            assert await rows.aaggregate(total=models.Sum("id")) == {"total": 4}
            assert await rows.order_by().acount() == 2
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(read())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["ordering", "extra", "expr"])
def test_grouped_model_totals_preserve_ordering_keys(db_alias, shape):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        rows = _ordered_authors(db_alias, shape, 1)
        if shape == "expr":
            rows = rows.order_by(models.F("upstreambugbook__id") + 1)
        assert [obj.n for obj in rows.all()] == [1, 1, 1]
        assert rows.count() == 3
        assert rows.aggregate(total=models.Sum("id"), maximum=models.Max("n")) == {
            "total": 4, "maximum": 1,
        }
        empty = rows.filter(n__gt=1)
        assert list(empty.all()) == []
        assert empty.count() == 0
        assert empty[1:].aggregate(num=models.Count("*")) == {"num": 0}
        assert rows.order_by().count() == 2
        transaction.set_rollback(True, using=db_alias)


def test_async_grouped_model_totals_preserve_ordering_keys():
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            rows = _ordered_authors(POSTGRES_ALIAS, "ordering", 1)
            assert await rows.acount() == 3
            assert await rows.aaggregate(total=models.Sum("id"), maximum=models.Max("n")) == {
                "total": 4, "maximum": 1,
            }
            assert await rows.filter(n__gt=1).acount() == 0
            selected = _ordered_authors(POSTGRES_ALIAS, "selected", 1)
            ordered = selected.order_by((models.F("n") + models.F("id")).desc())
            assert await ordered.acount() == 3
            assert await ordered.aaggregate(num=models.Count("*")) == {"num": 3}
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(read())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["default", "explicit", "expr", "extra", "sliced", "constant"])
def test_grouped_totals_without_selected_keys(db_alias, shape):
    def groups():
        books = UpstreamBugBook.objects.using(db_alias)
        if shape == "constant":
            keys = books.order_by().annotate(key=models.Value(1)).values("key")
            return keys.annotate(n=models.Count("id")).values_list("n", flat=True)
        rows = books.values("author__country").annotate(n=models.Count("id")).values_list("n", flat=True)
        if shape == "default":
            return rows
        if shape == "extra":
            rows = rows.extra(where=["1 = 1"])
        if shape == "expr":
            return rows.order_by(models.F("id") + 1)
        rows = rows.order_by("id")
        return rows[1:] if shape == "sliced" else rows

    selected = sorted(groups())
    assert selected == {"default": [1, 2], "sliced": [1, 1], "constant": [3]}.get(shape, [1, 1, 1])
    expected = {"num": len(selected)}
    totals = {"num": models.Count("*"), "largest": models.Max("n")}
    expected_totals = {**expected, "largest": max(selected)}

    async def verify():
        async with stochelo.aatomic(using=db_alias):
            assert await groups().acount() == len(selected)
            assert await groups().aaggregate(num=models.Count("*")) == expected
            assert await groups().aaggregate(**totals) == expected_totals

    with stochelo.patch_django(), stochelo.direct_driver():
        rows = groups()
        assert rows.count() == len(selected)
        assert rows.aggregate(num=models.Count("*")) == expected
        assert rows.aggregate(**totals) == expected_totals
        assert rows._result_cache is None
        assert sorted(rows) == selected
        if db_alias == POSTGRES_ALIAS and shape != "extra":
            asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("case", ["group", "page", "field", "internal"])
def test_aggregate_result_names_preserve_inputs(db_alias, case):
    async def read():
        async with stochelo.aatomic(using=db_alias):
            return await rows.aaggregate(**totals)

    with stochelo.patch_django(), stochelo.direct_driver():
        authors = UpstreamBugAuthor.objects.using(db_alias).order_by()
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        if case == "group":
            rows = books.values("author_id").annotate(n=models.Count("id")).order_by("n")
            totals = {"n": models.Sum("n")}
            expected = {"n": 3}
        elif case == "page":
            rows = books.annotate(mark=models.F("id") + 1).order_by("-mark")[:2]
            totals = {"mark": models.Sum("mark")}
            expected = {"mark": 7}
        elif case == "field":
            rows = books.values("id").distinct()
            totals = {"id": models.Count("*")}
            expected = {"id": 3}
        else:
            rows = authors.annotate(col1=models.Value(7), __col1=models.Value(8)).distinct()
            totals = {"x": models.Sum("col1"), "y": models.Sum("__col1"), "ids": models.Sum("id")}
            expected = {"x": 14, "y": 16, "ids": 3}
        assert rows.aggregate(**totals) == expected
        if db_alias == POSTGRES_ALIAS:
            assert asyncio.run(read()) == expected


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_related_totals_respect_the_selected_page(db_alias):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        books.filter(pk=2).update(author_id=1)
        books.filter(pk=3).update(author_id=2)
        authors = UpstreamBugAuthor.objects.using(db_alias)
        related = "upstreambugbook__id"
        metrics = {"total": models.Sum(related), "n": models.Count(related)}
        first = authors.order_by("id")[:1]
        assert first.aggregate(**metrics) == {"total": 3, "n": 2}
        grouped = authors.annotate(n=models.Count("upstreambugbook"))
        assert grouped.filter(n__gt=1).aggregate(**metrics) == {"total": 3, "n": 2}
        assert grouped.order_by("n", "id")[:1].aggregate(**metrics) == {"total": 3, "n": 1}
        assert authors.order_by(related)[:1].aggregate(**metrics) == {"total": 1, "n": 1}
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_aggregate_result_name_preserves_author_groups(db_alias):
    with transaction.atomic(using=db_alias):
        UpstreamBugBook.objects.using(db_alias).filter(pk=2).update(author_id=1)
        with stochelo.patch_django():
            authors = UpstreamBugAuthor.objects.using(db_alias).order_by()
            groups = authors.annotate(n=models.Count("upstreambugbook"))
            assert sorted(a.n for a in groups) == [0, 2]
            assert groups.all().aggregate(n=models.Count("*")) == {"n": 2}
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("ordering", ["book", "lower", "title"])
def test_distinct_aggregate_names_hidden_ordering_columns(ordering):
    order = {
        "book": "upstreambugbook__id",
        "lower": models.functions.Lower("upstreambugbook__title"),
        "title": "upstreambugbook__title",
    }[ordering]
    totals = {"authors": models.Sum("id"), "points": models.Sum(ordering), "n": models.Count("*")}

    async def verify(page, expected):
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            assert await page.aaggregate(**totals) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
        rows = authors.annotate(**{ordering: models.Value(7), "__order0": models.Value(9)})
        rows = rows.values("id", ordering, "__order0").order_by(order).distinct()
        assert [row["id"] for row in rows.all()] == [1, 2]
        for page, expected in (
            (rows, {"authors": 3, "points": 14, "n": 2}),
            (rows[1:], {"authors": 2, "points": 7, "n": 1}),
        ):
            assert page.aggregate(**totals) == expected
            asyncio.run(verify(page, expected))


@pytest.mark.parametrize("expression", [False, True])
def test_async_distinct_aggregate_uses_visible_id_with_related_ordering(expression):
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            ordering = "upstreambugbook__id"
            if expression:
                ordering = models.F(ordering).desc(nulls_last=True)
            rows = authors.annotate(n=models.Count("upstreambugbook")).order_by(ordering).distinct()
            totals = {"num": models.Count("*"), "total": models.Sum("id"), "books": models.Sum("n")}
            assert await rows.aaggregate(**totals) == {"num": 3, "total": 4, "books": 3}
            assert await rows[1:].aaggregate(**totals) == {"num": 2, "total": 3, "books": 2}
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(read())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["default", "field", "related", "expr", "extra", "group"])
def test_distinct_totals_match_ordered_rows(db_alias, shape):
    def pages():
        books = UpstreamBugBook.objects.using(db_alias)
        if shape == "group":
            return books.order_by("title").values("title").annotate(n=models.Count("pk")).values("n").distinct()
        if shape == "field":
            books = books.order_by("id")
        if shape == "related":
            books = books.order_by("author__country")
        if shape == "expr":
            books = books.order_by(models.F("id") + 3)
        if shape == "extra":
            books = books.extra(where=["1 = 1"]).order_by("id")
        return books.annotate(n=models.Value(7)).values("n").distinct()

    selected = list(pages())
    assert len(selected) == (2 if shape == "related" else 3)
    expected_count = 1 if shape == "default" else len(selected)
    expected = {"num": expected_count, "total": sum(row["n"] for row in selected[:expected_count])}
    totals = {"num": models.Count("*"), "total": models.Sum("n")}

    async def verify():
        async with stochelo.aatomic(using=db_alias):
            assert await pages().acount() == expected_count
            assert await pages().aaggregate(**totals) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert pages().order_by().count() == 1
        rows = pages()
        assert rows.count() == expected_count
        assert rows[:10].count() == len(selected)
        assert rows.aggregate(**totals) == expected
        assert rows._result_cache is None
        assert list(rows) == selected
        if db_alias == POSTGRES_ALIAS and shape != "extra":
            asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("op", ["union", "intersection", "difference"])
def test_count_combined_model_pages(db_alias, op):
    def rows():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        return getattr(books.filter(pk__lte=2), op)(books.filter(pk__gte=2))

    ids = {"union": {1, 2, 3}, "intersection": {2}, "difference": {1}}[op]

    async def verify():
        async with stochelo.aatomic(using=db_alias):
            for ordering in ("title", "author__name"):
                result = rows().order_by(ordering)
                assert await result[:2].acount() == min(2, len(ids))
                assert {row.pk async for row in result} == ids

    with stochelo.patch_django(), stochelo.direct_driver():
        for ordering in ("title", "author__name"):
            result = rows().order_by(ordering)
            assert result[:2].count() == min(2, len(ids))
            assert {row.pk for row in result} == ids
        if db_alias == POSTGRES_ALIAS:
            asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("op", ["union", "intersection", "difference"])
def test_ordered_combination_totals_include_hidden_columns(db_alias, op):
    def pages():
        rows = UpstreamBugBook.objects.using(db_alias).order_by().annotate(n=models.Value(7))
        left, right = rows.filter(pk__lte=2), rows.filter(pk__gte=2)
        return getattr(left, op)(right).values_list("n", flat=True).order_by("id")

    values = list(pages())
    assert values == [7] * (3 if op == "union" else 1)
    totals = {"size": models.Count("*"), "amount": models.Sum("n")}
    expected = {"size": len(values), "amount": sum(values)}

    async def verify():
        async with stochelo.aatomic(using=db_alias):
            assert await pages().acount() == len(values)
            assert await pages().aaggregate(**totals) == expected

    with stochelo.patch_django(), stochelo.direct_driver():
        assert list(pages()) == values
        assert pages().count() == pages()[:10].count() == len(values)
        assert pages().aggregate(**totals) == expected
        if db_alias == POSTGRES_ALIAS:
            asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("op", ["union", "intersection", "difference", "empty"])
def test_combined_membership_keeps_related_ordering(db_alias, op):
    def pages():
        books = UpstreamBugBook.objects.using(db_alias).order_by().annotate(n=models.Value(7))
        if op == "empty":
            combined = books.difference(books.filter(pk__in=[]))
        else:
            left, right = books.filter(pk__lte=2), books.filter(pk__gte=2)
            combined = getattr(left, op)(right)
        return combined.values_list("n", flat=True).order_by("author__country")

    size = 2 if op in ("empty", "union") else 1
    expected = [7] * size

    async def verify():
        async with stochelo.aatomic(using=db_alias):
            assert await stochelo.alist(pages()) == expected
            assert await pages().acount() == size
            assert await pages()[size - 1:].aexists()
            assert not await pages()[size:].aexists()
            assert await pages().aaggregate(total=models.Sum("n")) == {"total": sum(expected)}

    with stochelo.patch_django(), stochelo.direct_driver():
        books = UpstreamBugBook.objects.using(db_alias)
        rows = pages()
        assert rows.count() == rows[:10].count() == size
        assert rows.exists()
        assert rows.aggregate(total=models.Sum("n")) == {"total": sum(expected)}
        assert list(rows) == expected
        for offset in (0, size - 1, size):
            assert pages()[offset:].exists() is (offset < size)
            assert books.filter(models.Exists(pages()[offset:])).exists() is (offset < size)
        if db_alias == POSTGRES_ALIAS:
            asyncio.run(verify())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("first", [True, False])
def test_union_all_exists_keeps_distinct_branch(db_alias, first):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        rows = books.annotate(n=models.Value(7)).values_list("n", flat=True)
        left, right = (rows.distinct(), rows) if first else (rows, rows.distinct())
        combined = left.union(right, all=True).order_by()
        assert list(combined.all()) == [7] * 4
        assert books.filter(models.Exists(combined[3:])).exists()
        assert not books.filter(models.Exists(combined[4:])).exists()


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_intersection_exists_matches_hidden_order_columns(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        left = books.filter(pk=1).annotate(n=models.Value(7))
        right = books.filter(pk=2).annotate(n=models.Value(7))
        combined = left.intersection(right).values("n").order_by("id")
        assert list(combined.all()) == []
        assert not combined.exists()
        assert not books.filter(models.Exists(combined)).exists()


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("keep_duplicates", [False, True])
def test_union_existence_skips_unused_expressions(db_alias, keep_duplicates):
    class UnsupportedColumn(models.Func):
        output_field = models.IntegerField()

        def as_sql(self, compiler, connection):
            raise NotImplementedError("unsupported result column")

    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        rows = books.values_list(UnsupportedColumn(), flat=True)
        combined = rows.filter(id=1).union(rows.filter(id=2), all=keep_duplicates)
        assert combined.exists()
        assert books.filter(models.Exists(combined)).exists()
        assert not rows.filter(id=8).union(rows.filter(id=9), all=keep_duplicates).exists()
        if keep_duplicates:
            assert combined[1:].exists()
            assert not combined[2:].exists()
        else:
            with pytest.raises(NotImplementedError, match="unsupported result column"):
                combined[1:].exists()
        with pytest.raises(NotImplementedError, match="unsupported result column"):
            list(combined)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_combined_alias_can_be_selected_by_field(db_alias):
    with stochelo.patch_django():
        authors = UpstreamBugAuthor.objects.using(db_alias).order_by()
        writers = UpstreamBugWriter.objects.using(db_alias).order_by()
        left = authors.values(label=models.F("name"))
        right = writers.values(writer_label=models.F("name"))
        combined = left.union(right).order_by()
        names = ["Ada", "Bob", "W1", "W2"]
        assert sorted(row["name"] for row in combined.values("name")) == names
        assert sorted(combined.values_list("name", flat=True)) == names
        assert sorted(row["label"] for row in combined) == names


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["union", "all", "nested", "projection", "empty"])
def test_combined_exists_respects_offset_and_duplicates(db_alias, shape):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        left, right = books.filter(pk__lte=2), books.filter(pk__gte=2)
        if shape == "all":
            combined = left.distinct().union(right, all=True)
        elif shape == "nested":
            combined = left.intersection(right).order_by().union(left)
        elif shape == "projection":
            first = left.values("id", "title")
            combined = first.union(right.values("id", "title")).values("title", "id")
        elif shape == "empty":
            combined = left.union(books.filter(pk__in=[]))
        else:
            combined = left.union(right)
        combined = combined.order_by()
        count = len(list(combined.all()))
        assert count > 1
        for offset in (0, 1, count - 1, count):
            page = combined[offset:offset + 1]
            expected = offset < count
            assert page.exists() is expected
            assert page._result_cache is None
            assert books.filter(models.Exists(page)).exists() is expected


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("operation", ["intersection", "difference"])
def test_combined_exists_compares_the_projected_columns(db_alias, operation):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        left = books.filter(pk=1).annotate(weight=models.F("id") * 2)
        right = books.filter(pk=2).annotate(weight=models.F("id"))
        result = getattr(left, operation)(right).order_by().values_list("weight", flat=True)
        assert list(result.all()) == ([2] if operation == "intersection" else [])
        assert result.exists() is (operation == "intersection")
        assert books.filter(models.Exists(result)).exists() is (operation == "intersection")


@pytest.mark.parametrize("nested", [False, True])
def test_union_exists_keeps_ordering_of_limited_branches(nested):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
        base = books.union(books) if nested else books
        for order, expected in (("pk", True), ("-pk", False)):
            first = base.order_by(order)[:1]
            page = first.union(books.filter(pk=3)).order_by()[1:]
            assert page.exists() is expected
            assert bool(list(page)) is expected


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["keys", "models", "limited"])
def test_ranked_membership_keeps_joins_before_ranking(db_alias, shape):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = (
            authors.order_by("upstreambugbook__id")
            .annotate(pos=models.Window(models.functions.RowNumber(), order_by="id"))
            .filter(pos__lte=2)
        )
        if shape == "keys":
            inner = rows.values_list("id", flat=True)
            assert list(inner.all()) == [1, 1]
        else:
            inner = rows.distinct()
            if shape == "limited":
                inner = inner[:2]
            assert [obj.id for obj in inner.all()] == [1, 1]
        assert authors.filter(id__in=inner).update(name="changed") == 1
        assert list(authors.values_list("name", flat=True)) == ["changed", "Bob"]
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("extra", [False, True])
def test_in_bulk_preserves_window_membership_across_batches(db_alias, extra, monkeypatch):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        if extra:
            books = books.extra(where=["1 = 1"])
        position = models.Window(models.functions.RowNumber(), order_by="id")
        rows = books.annotate(position=position)
        first = rows.filter(position=1)
        expected = first.in_bulk()
        assert list(expected) == [1]
        assert first.in_bulk([1, 2, 3]) == expected
        monkeypatch.setattr(connections[db_alias].ops, "bulk_batch_size", lambda *args: 1)
        assert first.in_bulk(iter([1, 2, 3])) == expected
        assert first.in_bulk([2]) == {}
        assert rows.in_bulk([3])[3].position == 3
        assert rows.filter(position=2).in_bulk([2])[2].position == 2


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_in_bulk_retains_window_predicates_with_pk_aliases(db_alias):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        position = models.Window(models.functions.RowNumber(), order_by="id")
        second = books.alias(pk=position).filter(pk=2)
        assert list(second.in_bulk([2])) == [2]
        assert second.in_bulk([3]) == {}
        mixed = books.annotate(n=position).filter(Q(n=1) | Q(title="B3"))
        assert list(mixed.in_bulk([2, 3])) == [3]


@pytest.mark.skipif(django.VERSION < (6, 1), reason="Projected in_bulk() requires Django 6.1")
@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_in_bulk_keeps_ranked_projection_keys(db_alias):
    with stochelo.patch_django():
        position = models.Window(models.functions.RowNumber(), order_by="id")
        rows = UpstreamBugBook.objects.using(db_alias).annotate(n=position).filter(n__gt=1)
        assert rows.values("title", "n").in_bulk([3]) == {3: {"title": "B3", "n": 3}}
        assert rows.values_list("n", flat=True).in_bulk([2]) == {2: 2}
        assert rows.values_list("n", "title").in_bulk([2]) == {2: (2, "B2")}
        flat = rows.values_list("n", flat=True)
        with rows._avoid_cloning(), flat._avoid_cloning():
            assert list(rows.in_bulk([3])) == [3]
            assert flat.in_bulk([2]) == {2: 2}
        assert sorted(rows.in_bulk()) == [2, 3]
        assert sorted(flat) == [2, 3]


def test_in_bulk_keeps_distinct_on_representatives(monkeypatch):
    with transaction.atomic(using=POSTGRES_ALIAS), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        books.create(pk=4, author_id=1, title="extra")
        rows = books.order_by("author_id", "-id").distinct("author_id")
        assert sorted(rows.in_bulk()) == [2, 3, 4]
        assert rows.in_bulk([1]) == {}
        monkeypatch.setattr(connections[POSTGRES_ALIAS].ops, "bulk_batch_size", lambda *args: 1)
        assert sorted(rows.in_bulk([1, 4, 2])) == [2, 4]
        assert list(rows.reverse().in_bulk([1, 4])) == [1]
        transaction.set_rollback(True, using=POSTGRES_ALIAS)


def test_async_in_bulk_keeps_window_membership():
    async def lookup():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            position = models.Window(models.functions.RowNumber(), order_by="id")
            rows = books.annotate(n=position)
            assert (await rows.ain_bulk([3]))[3].n == 3
            assert list(await rows.filter(n=2).ain_bulk([2])) == [2]
            if django.VERSION >= (6, 1):
                assert await rows.values_list("n", flat=True).ain_bulk([2]) == {2: 2}
            await books.acreate(pk=4, author_id=1, title="extra")
            distinct = books.order_by("author_id", "-id").distinct("author_id")
            assert not await distinct.ain_bulk([1])
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(lookup())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["first", "second", "mixed", "alias", "selected", "extra"])
def test_contains_uses_the_returned_model_keys(db_alias, shape):
    from django.test.utils import CaptureQueriesContext

    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        position = models.Window(models.functions.RowNumber(), order_by="id")
        ranked = books.annotate(position=position)
        if shape == "first":
            rows = ranked.filter(position=1)
            expected = [1]
        elif shape == "second":
            rows = books.alias(position=position).filter(position=2)
            expected = [2]
        elif shape == "mixed":
            rows = ranked.filter(Q(position=1) | Q(id=3))
            expected = [1, 3]
        elif shape == "extra":
            rows = ranked.extra(where=["1 = 1"]).filter(position__gt=1)
            expected = [2, 3]
        else:
            stored = books.filter(id=2)
            if shape == "alias":
                rows = stored.alias(pk=models.Value(1))
            else:
                rows = stored.annotate(pk=models.Value(1))
            assert rows.filter(pk=1).exists()
            expected = [2]

        objects = [UpstreamBugBook(pk=pk) for pk in (1, 2, 3)]
        with CaptureQueriesContext(connections[db_alias]) as queries:
            uncached = [book.pk for book in objects if rows.contains(book)]
        assert len(queries) == 3
        assert rows._result_cache is None
        assert [book.pk for book in rows] == expected
        with CaptureQueriesContext(connections[db_alias]) as queries:
            cached = [book.pk for book in objects if rows.contains(book)]
        assert len(queries) == 0
        assert uncached == cached == expected


@pytest.mark.parametrize("ranked", [False, True])
def test_contains_keeps_generated_rows(ranked):
    def candidates():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        series = _Series(1, models.F("id") - 1)
        rows = books.annotate(__key0=models.Value(1))
        if ranked:
            position = models.Window(models.functions.RowNumber(), order_by="id")
            return rows.annotate(n=position, generated=series).filter(n__lte=2)
        return rows.annotate(pk=series)

    async def lookup():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            rows = candidates()
            return [pk for pk in (1, 2, 3) if await rows.acontains(UpstreamBugBook(pk=pk))]

    expected = [2] if ranked else [2, 3]
    with stochelo.patch_django(), stochelo.direct_driver():
        rows = candidates()
        assert sorted({book.pk for book in rows.all()}) == expected
        assert [pk for pk in (1, 2, 3) if rows.contains(UpstreamBugBook(pk=pk))] == expected
        assert asyncio.run(lookup()) == expected


@pytest.mark.parametrize("page, expected", [(False, [2, 3]), (True, [3])])
def test_implicit_membership_projects_keys_after_generating_rows(page, expected):
    with transaction.atomic(using=POSTGRES_ALIAS), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by("id")
        rows = books.annotate(n=_Series(1, models.F("id") - 1))
        assert list(books.filter(pk__in=rows.values("id")).values_list("id", flat=True)) == [1, 2, 3]
        assert list(books.filter(pk__in=rows.values("n")).values_list("id", flat=True)) == [1, 2]
        if page:
            rows = rows[1:2]
        assert sorted({book.id for book in rows.all()}) == expected
        assert books.filter(pk__in=rows).update(title="changed") == len(expected)
        assert list(books.filter(title="changed").values_list("id", flat=True)) == expected
        transaction.set_rollback(True, using=POSTGRES_ALIAS)


def test_implicit_generated_membership_respects_database_alias():
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        rows = books.using(SQLITE_ALIAS).annotate(n=_Series(1, models.F("id") - 1))
        with pytest.raises(ValueError) as error:
            books.filter(pk__in=rows).exists()
        assert "different databases" in str(error.value)


def test_async_implicit_membership_projects_keys_after_generating_rows():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by("id")
            rows = books.annotate(pk=_Series(1, models.F("id") - 1))
            assert await books.filter(pk__in=rows).aupdate(title="changed") == 2
            assert [book.id async for book in books.filter(title="changed")] == [2, 3]
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())


def test_contains_respects_the_distinct_on_representative():
    with transaction.atomic(using=POSTGRES_ALIAS), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        extra = books.create(pk=4, author_id=1, title="extra")
        rows = books.order_by("author_id", "id").distinct("author_id")
        first = UpstreamBugBook(pk=1)
        assert rows.contains(first)
        assert not rows.contains(extra)
        assert not rows.reverse().contains(first)
        assert rows.reverse().contains(extra)
        transaction.set_rollback(True, using=POSTGRES_ALIAS)


def test_async_contains_uses_the_returned_model_keys():
    async def lookup():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            extra = await books.acreate(pk=4, author_id=1, title="extra")
            position = models.Window(models.functions.RowNumber(), order_by="id")
            first = UpstreamBugBook(pk=1)
            second = books.alias(position=position).filter(position=2)
            assert not await second.acontains(first)
            assert await second.acontains(UpstreamBugBook(pk=2))
            assert await books.filter(id=1).alias(pk=models.Value(2)).acontains(first)
            distinct = books.order_by("author_id", "-id").distinct("author_id")
            assert not await distinct.acontains(first)
            assert await distinct.acontains(extra)
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(lookup())


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("extra", [False, True])
def test_grouped_get_respects_default_join(db_alias, extra, monkeypatch):
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        if extra:
            authors = authors.extra(where=["1 = 1"])
        rows = authors.alias(n=models.Count("id")).filter(n=1)
        assert [obj.id for obj in rows.all()] == [2]
        assert rows.get().pk == rows.get(pk=2).pk == 2
        assert rows.order_by().get(pk=1).pk == 1
        with pytest.raises(UpstreamBugAuthor.DoesNotExist):
            rows.get(pk=1)
        with pytest.raises(IntegrityError), transaction.atomic(using=db_alias):
            rows.get_or_create(pk=1, defaults={"name": "changed"})
        assert authors.order_by().get(pk=1).name == "Ada"
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("extra", [False, True])
def test_grouped_update_or_create_leaves_excluded_keys_alone(extra, monkeypatch):
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])
    with transaction.atomic(using=SQLITE_ALIAS), stochelo.patch_django():
        UpstreamBugBook.objects.using(SQLITE_ALIAS).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(SQLITE_ALIAS)
        rows = authors.annotate(n=models.Count("id")).filter(n=1)
        if extra:
            rows = rows.extra(where=["1 = 1"])
        with pytest.raises(IntegrityError), transaction.atomic(using=SQLITE_ALIAS):
            rows.update_or_create(pk=1, defaults={"name": "wrong"})
        obj, created = rows.update_or_create(pk=2, defaults={"name": "changed"})
        assert obj.pk == 2 and not created
        assert list(authors.order_by("id").values_list("name", flat=True)) == ["Ada", "changed"]
        transaction.set_rollback(True, using=SQLITE_ALIAS)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("extra", [False, True])
def test_get_keeps_grouping_expressions(db_alias, extra):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        books.create(pk=4, author_id=1, title="extra")
        books.create(pk=5, author_id=1, title="third")
        rows = UpstreamBugAuthor.objects.using(db_alias).order_by(models.F("upstreambugbook__id") % 2)
        if extra:
            rows = rows.extra(where=["1 = 1"])
        grouped = rows.annotate(n=models.Count("id"))
        assert grouped.get(pk=1, n__gt=1).n == 2
        assert grouped.filter(n__gt=1).values_list("id", "n").get() == (1, 2)
        with pytest.raises(UpstreamBugAuthor.MultipleObjectsReturned):
            grouped.filter(n__gte=1).get(pk=1)
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("extra", [False, True])
def test_get_keeps_window_filter_joins(db_alias, extra):
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        rows = UpstreamBugAuthor.objects.using(db_alias).order_by("upstreambugbook__id")
        if extra:
            rows = rows.extra(where=["1 = 1"])
        numbered = rows.annotate(n=models.Window(models.functions.RowNumber(), order_by="id"))
        assert numbered.get(pk=1, n=2).n == 2
        ranked = rows.annotate(n=models.Window(models.functions.Rank(), order_by="id")).filter(n=1)
        with pytest.raises(UpstreamBugAuthor.MultipleObjectsReturned):
            ranked.get_or_create(pk=1)
        assert rows.get(pk=1).pk == 1
        transaction.set_rollback(True, using=db_alias)


def test_async_get_keeps_default_expression_for_window_filter(monkeypatch):
    order = models.F("upstreambugbook__id") % 2
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [order])

    async def lookup():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            numbered = authors.annotate(n=models.Window(models.functions.RowNumber(), order_by="id"))
            second = numbered.filter(n=2)
            assert (await numbered.aget(pk=1, n=2)).pk == 1
            assert await second.acontains(UpstreamBugAuthor(pk=1))
            assert not await second.acontains(UpstreamBugAuthor(pk=2))
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(lookup())


def test_async_get_keeps_grouping_and_window_joins(monkeypatch):
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])

    async def lookup():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            rows = authors.alias(n=models.Count("id")).filter(n=1)
            with pytest.raises(UpstreamBugAuthor.DoesNotExist):
                await rows.aget(pk=1)
            assert (await rows.aget(pk=2)).pk == 2
            explicit = authors.order_by("upstreambugbook__id")
            ranked = explicit.annotate(n=models.Window(models.functions.Rank(), order_by="id"))
            with pytest.raises(UpstreamBugAuthor.MultipleObjectsReturned):
                await ranked.aget(pk=1, n=1)
            with pytest.raises(UpstreamBugAuthor.MultipleObjectsReturned):
                await ranked.filter(n=1).aget_or_create(pk=1)
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(lookup())


@pytest.mark.parametrize("shape", ["explicit", "default", "alias"])
def test_set_returning_ordering_limits_membership(shape, monkeypatch):
    order = _Series(1, models.F("id") - 1)
    if shape == "default":
        monkeypatch.setattr(UpstreamBugBook._meta, "ordering", [order])
    with transaction.atomic(using=POSTGRES_ALIAS), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        rows = books.all()
        if shape == "explicit":
            rows = rows.order_by(order)
        elif shape == "alias":
            rows = rows.alias(n=order).order_by("n")
        keys = rows.values_list("id", flat=True)
        assert sorted(keys.all()) == [2, 3, 3]
        assert books.order_by().filter(pk__in=keys).update(title="changed") == 2
        assert list(books.order_by("id").values_list("title", flat=True)) == ["B1", "changed", "changed"]
        transaction.set_rollback(True, using=POSTGRES_ALIAS)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["default", "expression", "extra", "explicit"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_grouped_membership_keeps_ordering_joins(db_alias, shape, wrapped, monkeypatch):
    from django.db.models.lookups import In

    original = In.get_prep_lookup
    order = "upstreambugbook__id"
    if shape in ("default", "expression"):
        term = order if shape == "default" else models.F(order).desc()
        monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [term])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias)
        books.create(pk=4, author_id=1, title="extra")
        books.create(pk=5, author_id=1, title="third")
        rows = UpstreamBugAuthor.objects.using(db_alias)
        if shape in ("extra", "explicit"):
            rows = rows.order_by(models.F(order) % 2)
            if shape == "extra":
                rows = rows.extra(where=["1 = 1"])
        keys = rows.values("id").annotate(n=models.Count("id")).filter(n__gt=1).values("id")
        authors = rows.order_by("id")
        assert list(keys.all()) == [{"id": 1}]
        assert not keys.order_by().exists()
        target = authors.filter(pk__in=models.Subquery(keys) if wrapped else keys)
        assert list(target.values_list("id", flat=True)) == [1]
        assert target.update(name="changed") == 1
        assert list(authors.values_list("name", flat=True)) == ["changed", "Bob"]
        transaction.set_rollback(True, using=db_alias)
    assert In.get_prep_lookup is original


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("distinct", [False, True])
def test_grouped_scalar_subquery_preserves_default_ordering_keys(db_alias, distinct, monkeypatch):
    order = "upstreambugbook__id"
    term = order if distinct else models.F(order).desc()
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [term])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        grouped = authors.annotate(n=models.Count("id")).filter(n__gt=1)
        if distinct:
            grouped = grouped.distinct()
        expected = [] if distinct else [1]
        assert [obj.id for obj in grouped.all()] == expected
        inner = grouped.filter(pk=models.OuterRef("pk")).values("id")[:1]
        outer = authors.order_by("id").annotate(matched=models.Subquery(inner))
        assert [obj.id for obj in outer if obj.matched == obj.pk] == expected
        target = authors.order_by().filter(pk__in=models.Subquery(inner))
        assert target.update(name="changed") == len(expected)
        assert list(authors.order_by().filter(name="changed").values_list("id", flat=True)) == expected
        transaction.set_rollback(True, using=db_alias)


def test_async_grouped_membership_preserves_default_ordering_keys(monkeypatch):
    monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", ["upstreambugbook__id"])

    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            await books.acreate(pk=4, author_id=1, title="extra")
            authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
            keys = authors.annotate(n=models.Count("id")).filter(n__gt=1).values("id")
            target = authors.order_by().filter(pk__in=keys)
            assert await target.aupdate(name="changed") == 1
            assert [obj.id async for obj in authors.order_by().filter(name="changed")] == [1]
            second = keys.distinct().filter(pk=models.OuterRef("pk"))[:1]
            assert await authors.order_by().filter(pk__in=models.Subquery(second)).aupdate(name="bad") == 0
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())


@pytest.mark.parametrize("field", ["id", "__order0"])
def test_distinct_ordering_columns_stay_hidden_in_scalar_subqueries(field):
    from django.db.models.sql.compiler import SQLCompiler

    original = SQLCompiler.get_extra_select
    with transaction.atomic(using=POSTGRES_ALIAS), stochelo.patch_django(), stochelo.direct_driver():
        UpstreamBugBook.objects.using(POSTGRES_ALIAS).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(POSTGRES_ALIAS)
        rows = authors.extra(where=["1 = 1"]).order_by("upstreambugbook__id")
        if field != "id":
            rows = rows.annotate(**{field: models.F("id")})
        second = rows.filter(pk=models.OuterRef("pk")).values(field).distinct()[1:2]
        values = authors.annotate(other=models.Subquery(second)).values_list("id", "other")
        assert list(values) == [(1, 1), (2, None)]
        assert authors.filter(id__in=models.Subquery(second)).update(name="changed") == 1
        assert list(authors.values_list("name", flat=True)) == ["changed", "Bob"]
        transaction.set_rollback(True, using=POSTGRES_ALIAS)
    assert SQLCompiler.get_extra_select is original


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["model", "values", "default", "grouped", "alias"])
def test_distinct_exists_with_two_id_columns(db_alias, shape, monkeypatch):
    order = "upstreambugbook__id"
    if shape == "default":
        monkeypatch.setattr(UpstreamBugAuthor._meta, "ordering", [models.F(order).desc()])
    with transaction.atomic(using=db_alias), stochelo.patch_django():
        UpstreamBugBook.objects.using(db_alias).create(pk=4, author_id=1, title="extra")
        authors = UpstreamBugAuthor.objects.using(db_alias)
        rows = authors.all()
        if shape != "default":
            rows = rows.extra(where=["1 = 1"]).order_by(order)
        if shape == "values":
            rows = rows.values("id")
        elif shape == "alias":
            rows = rows.values("name").annotate(id=models.F("name")).values("id")
        elif shape == "grouped":
            rows = rows.annotate(n=models.Count("id")).filter(n=1)
        pages = rows.distinct()
        assert len(list(pages.all())) == 3
        outer = authors.order_by("id")
        possible = pages.filter(pk=models.OuterRef("pk"))
        assert list(outer.filter(models.Exists(possible)).values_list("id", flat=True)) == [1, 2]
        assert not outer.filter(models.Exists(possible[2:])).exists()
        assert outer.filter(models.Exists(possible[1:])).update(name="changed") == 1
        assert list(outer.values_list("name", flat=True)) == ["changed", "Bob"]
        transaction.set_rollback(True, using=db_alias)


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
@pytest.mark.parametrize("shape", ["alias", "constant", "ordered", "group", "extra"])
def test_distinct_page_exists_matches_selected_rows(db_alias, shape):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(db_alias).order_by()
        if shape == "alias":
            rows = books.annotate(a=models.F("id") + 1).values("a")
        elif shape == "group":
            rows = (
                UpstreamBugBook.objects.using(db_alias).values("title")
                .annotate(a=models.Count("id")).values("a")
            )
        else:
            rows = books.annotate(code=models.Value(1)).values("code")
            if shape == "extra":
                rows = rows.extra(where=["1 = 1"])
            if shape == "ordered":
                rows = rows.order_by("id")
        pages = rows.distinct()
        count = len(list(pages.all()))
        assert count == (1 if shape in ("constant", "extra") else 3)
        for index in (1, count - 1, count):
            page = pages[index:index + 1]
            assert page.exists() is (index < count)
            assert books.filter(models.Exists(page)).exists() is (index < count)
            assert page._result_cache is None


class _Series(models.Func):
    function = "generate_series"
    output_field = models.IntegerField()
    set_returning = True


@pytest.mark.parametrize("size", [0, 3])
def test_single_group_total_keeps_generated_rows(size, monkeypatch):
    monkeypatch.setattr(UpstreamBugBook._meta, "ordering", ["id", _Series(1, size).desc()])
    with stochelo.patch_django():
        rows = _single_group_total(UpstreamBugBook.objects.using(POSTGRES_ALIAS))
        assert list(rows.all()) == [3] * size
        assert rows.count() == size
        assert rows.exists() is bool(size)
        assert rows[1:].exists() is (size > 1)
        assert rows.aggregate(s=models.Sum("total")) == {"s": 3 * size if size else None}


@pytest.mark.parametrize("book_id, expected", [(1, []), (3, [1, 2])])
def test_exists_preserves_set_returning_annotations(book_id, expected):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
        rows = books.filter(pk=book_id).annotate(n=_Series(1, models.F("id") - 1))
        values = rows.values_list("n", flat=True)
        assert list(values.all()) == expected
        assert rows.values("id").exists()
        assert async_to_sync(values[1:].aexists)() is bool(expected[1:])
        for offset in range(3):
            page = values[offset:]
            assert page.exists() is bool(expected[offset:])
            assert books.filter(models.Exists(page)).exists() is bool(expected[offset:])
            assert page._result_cache is None


@pytest.mark.parametrize("offset, expected", [(0, [1]), (1, [1, 2])])
def test_correlated_set_returning_exists_limits_writes(offset, expected):
    db = POSTGRES_ALIAS
    with stochelo.patch_django(), transaction.atomic(using=db):
        books = UpstreamBugBook.objects.using(db).order_by()
        related = books.filter(pk=models.OuterRef("pk")).annotate(n=_Series(1, models.F("id") - 1))
        target = books.filter(~models.Exists(related[offset:]))
        assert target.update(title="changed") == len(expected)
        assert sorted(books.filter(title="changed").values_list("pk", flat=True)) == expected
        transaction.set_rollback(True, using=db)


@pytest.mark.parametrize("shape", ["selected", "masked", "alias", "expression"])
def test_totals_keep_set_returning_columns(shape):
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
        series = _Series(1, models.F("id") - 1)
        if shape == "expression":
            rows = books.order_by(series.desc())
        elif shape == "alias":
            rows = books.alias(n=series).order_by(models.F("n").desc())
        elif shape == "masked":
            rows = books.annotate(n=series).order_by("n").values("id")
        else:
            rows = books.annotate(n=series)
        for key, expected in ((1, 0), (3, 2)):
            group = rows.filter(id=key)
            assert len(list(group.all())) == expected
            assert group.exists() is bool(expected)
            assert group.count() == expected
            assert group.aggregate(n=models.Count("*")) == {"n": expected}
            assert group.aggregate(total=models.Sum("id")) == {"total": 6 if expected else None}


def test_distinct_on_keeps_set_returning_order_for_offset():
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).filter(pk=3)
        rows = books.annotate(n=_Series(1, 2)).order_by("id").distinct("id")
        page = rows[1:]
        expected = bool(list(page.all()))
        assert page.exists() is expected
        assert books.filter(models.Exists(page)).exists() is expected


@pytest.mark.parametrize("shape", ["default", "explicit", "alias", "extra", "two"])
@pytest.mark.parametrize("direct", [False, True])
def test_get_preserves_set_returning_ordering(shape, direct, monkeypatch):
    from django.db import NotSupportedError

    order = _Series(1, models.F("id") - 1)
    if shape == "default":
        monkeypatch.setattr(UpstreamBugBook._meta, "ordering", [order])
    with (
        transaction.atomic(using=POSTGRES_ALIAS),
        stochelo.patch_django(),
        stochelo.direct_driver() if direct else nullcontext(),
    ):
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        rows = books.all()
        if shape == "explicit":
            rows = rows.order_by(order.desc())
        elif shape == "alias":
            rows = rows.alias(n=order).order_by("n")
        elif shape == "extra":
            rows = rows.extra(where=["1 = 1"]).order_by(order)
        elif shape == "two":
            rows = rows.annotate(n=order).order_by(_Series(1, models.F("id")))
        expected = [1, 2, 2, 3, 3, 3] if shape == "two" else [2, 3, 3]
        assert sorted(obj.pk for obj in rows.all()) == expected
        if shape == "two":
            with pytest.raises(UpstreamBugBook.MultipleObjectsReturned):
                rows.get(pk=2)
            assert rows.get(pk=1).pk == 1
            return
        with pytest.raises(UpstreamBugBook.DoesNotExist):
            rows.get(pk=1)
        assert rows.get(pk=2).pk == 2
        with pytest.raises(UpstreamBugBook.MultipleObjectsReturned):
            rows.filter(pk=3).get()
        with pytest.raises(UpstreamBugBook.MultipleObjectsReturned):
            rows.get_or_create(pk=3)
        with pytest.raises(IntegrityError), transaction.atomic(using=POSTGRES_ALIAS):
            rows.get_or_create(pk=1, defaults={"title": "wrong"})
        with pytest.raises(NotSupportedError) as error, transaction.atomic(using=POSTGRES_ALIAS):
            rows.update_or_create(pk=1, defaults={"title": "wrong"})
        assert "FOR UPDATE" in str(error.value)
        assert rows.order_by().get(pk=1).title == "B1"


def test_manager_get_preserves_set_returning_default(monkeypatch):
    term = _Series(1, models.F("id") - 1).desc()
    monkeypatch.setattr(UpstreamBugBook._meta, "ordering", [term])
    with stochelo.patch_django():
        books = UpstreamBugBook.objects.db_manager(POSTGRES_ALIAS)
        with pytest.raises(UpstreamBugBook.DoesNotExist):
            books.get(pk=1)
        with pytest.raises(UpstreamBugBook.MultipleObjectsReturned):
            books.get(pk=3)
        assert books.order_by("id").get(pk=1).pk == 1


@pytest.mark.parametrize("default", [False, True])
def test_async_get_preserves_set_returning_ordering(default, monkeypatch):
    from django.db import NotSupportedError

    order = _Series(1, models.F("id") - 1)
    if default:
        monkeypatch.setattr(UpstreamBugBook._meta, "ordering", [order])

    async def lookup():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            rows = books if default else books.alias(n=order).order_by("n")
            with pytest.raises(UpstreamBugBook.DoesNotExist):
                await rows.aget(pk=1)
            assert (await rows.aget(pk=2)).pk == 2
            with pytest.raises(UpstreamBugBook.MultipleObjectsReturned):
                await rows.aget_or_create(pk=3)
            with pytest.raises(NotSupportedError) as error:
                async with stochelo.aatomic(using=POSTGRES_ALIAS):
                    await rows.aupdate_or_create(pk=1, defaults={"title": "wrong"})
            assert "FOR UPDATE" in str(error.value)
            assert (await books.order_by().aget(pk=1)).title == "B1"

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(lookup())


def test_set_returning_default_ordering(monkeypatch):
    monkeypatch.setattr(UpstreamBugBook._meta, "ordering", [_Series(1, models.F("id") - 1)])
    with stochelo.patch_django(), stochelo.direct_driver():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
        for key, expected in ((1, 0), (3, 2)):
            rows = books.filter(id=key)
            assert len(list(rows.all())) == expected
            assert rows.exists() is bool(expected)
            assert books.order_by().filter(models.Exists(rows)).exists() is bool(expected)
            assert rows.count() == expected
            assert rows.aggregate(n=models.Count("*")) == {"n": expected}
            assert async_to_sync(rows.aexists)() is bool(expected)
            assert async_to_sync(rows.acount)() == expected
            assert rows.order_by().count() == 1


def test_set_returning_exists_skips_other_result_columns():
    class Unavailable(models.Func):
        output_field = models.IntegerField()

        def as_sql(self, compiler, connection):
            raise NotImplementedError("unused result")

    with stochelo.patch_django():
        books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
        rows = books.filter(pk=1).annotate(a=_Series(1, 2), other=Unavailable())
        assert rows[1:].exists()
        assert not books.filter(models.Exists(rows[2:])).exists()
        with pytest.raises(NotImplementedError, match="unused result"):
            list(rows)


@pytest.mark.parametrize("alias", ["a", "score"])
def test_distinct_on_annotation_exists_inside_transaction(alias):
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            rows = books.annotate(**{alias: models.F("id") + 1}).order_by(alias).distinct(alias)
            assert await rows.aexists()
            assert await rows[1:].aexists()
            assert not await rows[3:].aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def test_async_combined_exists_preserves_rows_before_offset():
    async def read():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS).order_by()
            for rows in (books, books.values("id", "title")):
                combined = rows.filter(pk__lte=2).union(rows.filter(pk__gte=2)).order_by()
                if rows._fields:
                    combined = combined.values_list("title", "id")
                assert await combined[2:3].aexists()
                assert not await combined[3:].aexists()

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(read())


def test_async_compiled_writes_preserve_native_filters():
    async def write():
        async with stochelo.aatomic(using=POSTGRES_ALIAS):
            books = UpstreamBugBook.objects.using(POSTGRES_ALIAS)
            ids = books.filter(_nullable_author_filter()).values("pk")
            excluded = books.exclude(pk__in=ids).annotate(marker=models.Value(1))
            assert await excluded.distinct().aupdate(title="unexpected") == 0
            assert (await excluded.adelete())[0] == 0
            matching = books.filter(pk__in=ids).annotate(marker=models.Value(1))
            book, created = await matching.aupdate_or_create(pk=3, defaults={"title": "changed"})
            assert not created and book.title == "changed"
            raise ValueError("roll back fixture")

    with stochelo.patch_django(), stochelo.direct_driver():
        with pytest.raises(ValueError, match="roll back fixture"):
            asyncio.run(write())
    assert UpstreamBugBook.objects.using(POSTGRES_ALIAS).get(pk=3).title == "B3"


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_bug1_stochelo_commutative_and_matches_lean_oracle(db_alias):
    dialect = _dialect_for(db_alias)
    atom_country_null = {
        "kind": "atom",
        "col": "country",
        "join_idx": 0,
        "op": "exact",
        "value": None,
    }
    atom_name_ada = {
        "kind": "atom",
        "col": "name",
        "join_idx": 0,
        "op": "exact",
        "value": "Ada",
    }
    ir_a = {
        "kind": "or",
        "left": {"kind": "not", "inner": atom_country_null},
        "right": {"kind": "not", "inner": atom_name_ada},
    }
    ir_b = {
        "kind": "or",
        "left": {"kind": "not", "inner": atom_name_ada},
        "right": {"kind": "not", "inner": atom_country_null},
    }

    lean_a = _lean_bug1_eval(ir_a, dialect)
    lean_b = _lean_bug1_eval(ir_b, dialect)
    assert lean_a["django_sql_agree"] is True
    assert lean_b["django_sql_agree"] is True
    assert lean_a["rows"] == lean_b["rows"] == [[1, "B1"], [2, "B2"], [3, "B3"]]
    assert lean_a["count"] == lean_b["count"] == 3

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        q_a = ~Q(author__country=None) | ~Q(author__name="Ada")
        q_b = ~Q(author__name="Ada") | ~Q(author__country=None)
        native_a = [
            [b.id, b.title]
            for b in UpstreamBugBook.objects.using(db_alias)
            .filter(q_a)
            .order_by("id")
        ]
        native_b = [
            [b.id, b.title]
            for b in UpstreamBugBook.objects.using(db_alias)
            .filter(q_b)
            .order_by("id")
        ]
        count_a = UpstreamBugBook.objects.using(db_alias).filter(q_a).count()
        count_b = UpstreamBugBook.objects.using(db_alias).filter(q_b).count()
        snap = stochelo.get_telemetry()

    assert native_a == native_b == lean_a["rows"] == [[1, "B1"], [2, "B2"], [3, "B3"]]
    assert count_a == count_b == lean_a["count"] == 3
    assert snap.native_executions == 4
    assert snap.fallback_executions == 0


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_bug1_nested_conjunction_or_variant(db_alias):
    dialect = _dialect_for(db_alias)
    q_left = (Q(author__country="UK") & Q(title="B1")) | ~Q(author__name="Ada")
    q_right = ~Q(author__name="Ada") | (Q(author__country="UK") & Q(title="B1"))

    stock_left = [
        b.title
        for b in UpstreamBugBook.objects.using(db_alias).filter(q_left).order_by("id")
    ]
    stock_right = [
        b.title
        for b in UpstreamBugBook.objects.using(db_alias).filter(q_right).order_by("id")
    ]
    assert stock_left == ["B1", "B2"]
    assert stock_right == ["B1", "B2", "B3"]

    conj_ir = {
        "kind": "and",
        "left": {
            "kind": "atom",
            "col": "country",
            "join_idx": 0,
            "op": "exact",
            "value": "UK",
        },
        "right": {
            "kind": "atom",
            "col": "title",
            "join_idx": None,
            "op": "exact",
            "value": "B1",
        },
    }
    neg_ada_ir = {
        "kind": "not",
        "inner": {
            "kind": "atom",
            "col": "name",
            "join_idx": 0,
            "op": "exact",
            "value": "Ada",
        },
    }
    lean_left = _lean_bug1_eval(
        {"kind": "or", "left": conj_ir, "right": neg_ada_ir}, dialect
    )
    lean_right = _lean_bug1_eval(
        {"kind": "or", "left": neg_ada_ir, "right": conj_ir}, dialect
    )
    assert lean_left["rows"] == lean_right["rows"] == [[1, "B1"], [2, "B2"], [3, "B3"]]

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_left = [
            [b.id, b.title]
            for b in UpstreamBugBook.objects.using(db_alias)
            .filter(q_left)
            .order_by("id")
        ]
        native_right = [
            [b.id, b.title]
            for b in UpstreamBugBook.objects.using(db_alias)
            .filter(q_right)
            .order_by("id")
        ]
        snap = stochelo.get_telemetry()

    assert native_left == native_right == lean_left["rows"]
    assert snap.native_executions == 2
    assert snap.fallback_executions == 0


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_bug2_stock_django_demorgan_tautology_drops_null_fk(db_alias):
    qs_a = (
        UpstreamBugVolume.objects.using(db_alias)
        .filter(~Q(~Q(writer__name="W1") & Q(writer__name="W1")))
        .order_by("id")
    )
    qs_b = (
        UpstreamBugVolume.objects.using(db_alias)
        .filter(Q(writer__name="W1") | ~Q(writer__name="W1"))
        .order_by("id")
    )
    qs_swapped = (
        UpstreamBugVolume.objects.using(db_alias)
        .filter(~Q(Q(writer__name="W1") & ~Q(writer__name="W1")))
        .order_by("id")
    )

    sql_a = str(qs_a.query)
    sql_b = str(qs_b.query)
    assert "LEFT OUTER JOIN" in sql_a
    assert "IS NOT NULL" not in sql_a
    assert "LEFT OUTER JOIN" in sql_b
    assert "IS NOT NULL" in sql_b

    rows_a = [v.title for v in qs_a]
    rows_b = [v.title for v in qs_b]
    rows_swapped = [v.title for v in qs_swapped]
    assert rows_a == ["V1", "V2"]
    assert rows_b == ["V1", "V2", "V3"]
    assert rows_swapped == ["V1", "V2", "V3"]
    assert (
        UpstreamBugVolume.objects.using(db_alias)
        .filter(~Q(~Q(writer__name="W1") & Q(writer__name="W1")))
        .count()
        == 2
    )
    assert (
        UpstreamBugVolume.objects.using(db_alias)
        .filter(Q(writer__name="W1") | ~Q(writer__name="W1"))
        .count()
        == 3
    )


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_bug2_stochelo_tautology_and_demorgan_matches_lean_oracle(db_alias):
    dialect = _dialect_for(db_alias)
    atom_w1 = {
        "kind": "atom",
        "col": "name",
        "join_idx": 0,
        "op": "exact",
        "value": "W1",
    }
    ir_a = {
        "kind": "not",
        "inner": {
            "kind": "and",
            "left": {"kind": "not", "inner": atom_w1},
            "right": atom_w1,
        },
    }
    ir_b = {
        "kind": "or",
        "left": atom_w1,
        "right": {"kind": "not", "inner": atom_w1},
    }
    ir_swapped = {
        "kind": "not",
        "inner": {
            "kind": "and",
            "left": atom_w1,
            "right": {"kind": "not", "inner": atom_w1},
        },
    }

    lean_a = _lean_bug2_eval(ir_a, dialect)
    lean_b = _lean_bug2_eval(ir_b, dialect)
    lean_swapped = _lean_bug2_eval(ir_swapped, dialect)
    assert lean_a["django_sql_agree"] is True
    assert lean_b["django_sql_agree"] is True
    assert lean_swapped["django_sql_agree"] is True
    expected = [[1, "V1"], [2, "V2"], [3, "V3"]]
    assert lean_a["rows"] == lean_b["rows"] == lean_swapped["rows"] == expected

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        q_a = ~Q(~Q(writer__name="W1") & Q(writer__name="W1"))
        q_b = Q(writer__name="W1") | ~Q(writer__name="W1")
        q_swapped = ~Q(Q(writer__name="W1") & ~Q(writer__name="W1"))
        native_a = [
            [v.id, v.title]
            for v in UpstreamBugVolume.objects.using(db_alias)
            .filter(q_a)
            .order_by("id")
        ]
        native_b = [
            [v.id, v.title]
            for v in UpstreamBugVolume.objects.using(db_alias)
            .filter(q_b)
            .order_by("id")
        ]
        native_swapped = [
            [v.id, v.title]
            for v in UpstreamBugVolume.objects.using(db_alias)
            .filter(q_swapped)
            .order_by("id")
        ]
        counts = (
            UpstreamBugVolume.objects.using(db_alias).filter(q_a).count(),
            UpstreamBugVolume.objects.using(db_alias).filter(q_b).count(),
            UpstreamBugVolume.objects.using(db_alias).filter(q_swapped).count(),
        )
        snap = stochelo.get_telemetry()

    assert native_a == native_b == native_swapped == expected
    assert counts == (3, 3, 3)
    assert snap.native_executions == 6
    assert snap.fallback_executions == 0


@pytest.mark.parametrize("db_alias", ENGINE_ALIASES)
def test_multihop_bug1_and_bug2_stochelo_matches_lean_oracle(db_alias):
    dialect = _dialect_for(db_alias)

    q_mh_or_a = (Q(writer__name="W1") & Q(title="V1")) | ~Q(
        writer__publisher__name="P1"
    )
    q_mh_or_b = ~Q(writer__publisher__name="P1") | (
        Q(writer__name="W1") & Q(title="V1")
    )
    q_mh_taut = ~Q(
        ~Q(writer__publisher__name="P1") & Q(writer__publisher__name="P1")
    )

    # Stock Django drops NULL-FK row V3 on both multi-hop queries.
    assert [
        v.title
        for v in UpstreamBugVolume.objects.using(db_alias)
        .filter(q_mh_or_a)
        .order_by("id")
    ] == ["V1", "V2"]
    assert [
        v.title
        for v in UpstreamBugVolume.objects.using(db_alias)
        .filter(q_mh_or_b)
        .order_by("id")
    ] == ["V1", "V2", "V3"]
    assert [
        v.title
        for v in UpstreamBugVolume.objects.using(db_alias)
        .filter(q_mh_taut)
        .order_by("id")
    ] == ["V1", "V2"]

    atom_pub_p1 = {
        "kind": "atom",
        "col": "name",
        "join_idx": 1,
        "op": "exact",
        "value": "P1",
    }
    mh_conj = {
        "kind": "and",
        "left": {
            "kind": "atom",
            "col": "name",
            "join_idx": 0,
            "op": "exact",
            "value": "W1",
        },
        "right": {
            "kind": "atom",
            "col": "title",
            "join_idx": None,
            "op": "exact",
            "value": "V1",
        },
    }
    lean_mh_or = _lean_multihop_eval(
        {"kind": "or", "left": mh_conj, "right": {"kind": "not", "inner": atom_pub_p1}},
        dialect,
    )
    lean_mh_taut = _lean_multihop_eval(
        {
            "kind": "not",
            "inner": {
                "kind": "and",
                "left": {"kind": "not", "inner": atom_pub_p1},
                "right": atom_pub_p1,
            },
        },
        dialect,
    )
    expected = [[1, "V1"], [2, "V2"], [3, "V3"]]
    assert lean_mh_or["django_sql_agree"] is True
    assert lean_mh_taut["django_sql_agree"] is True
    assert lean_mh_or["rows"] == lean_mh_taut["rows"] == expected

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_mh_or_a = [
            [v.id, v.title]
            for v in UpstreamBugVolume.objects.using(db_alias)
            .filter(q_mh_or_a)
            .order_by("id")
        ]
        native_mh_or_b = [
            [v.id, v.title]
            for v in UpstreamBugVolume.objects.using(db_alias)
            .filter(q_mh_or_b)
            .order_by("id")
        ]
        native_mh_taut = [
            [v.id, v.title]
            for v in UpstreamBugVolume.objects.using(db_alias)
            .filter(q_mh_taut)
            .order_by("id")
        ]
        snap = stochelo.get_telemetry()

    assert native_mh_or_a == native_mh_or_b == native_mh_taut == expected
    assert snap.native_executions == 3
    assert snap.fallback_executions == 0


@pytest.mark.parametrize(
    "script_name",
    [
        "repro_bug1_or_commutativity.py",
        "repro_bug2_demorgan_tautology.py",
    ],
)
@pytest.mark.parametrize("database", ["sqlite", "postgres"])
def test_standalone_reproducer_scripts(script_name, database):
    script = REPRO_DIR / script_name
    assert script.exists()

    proc = subprocess.run(
        [sys.executable, str(script), "--database", database],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "STATUS: BUG REPRODUCED" in proc.stdout

    proc_assert = subprocess.run(
        [sys.executable, str(script), "--database", database, "--assert-fixed"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_assert.returncode == 1
    assert "STATUS: BUG REPRODUCED" in proc_assert.stdout
