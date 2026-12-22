import os
import pickle
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pr23-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import (
    DataError,
    IntegrityError,
    ProgrammingError,
    connections,
    models,
    transaction,
)
import psycopg
import pytest

import stochelo
from stochelo.wire import get_wire_telemetry


class Pr23Parent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code = models.CharField(max_length=64, unique=True)
    amount = models.IntegerField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr23_parent"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__gt=0),
                name="stochelo_pr23_parent_amount_pos",
            ),
        ]


class Pr23Child(models.Model):
    parent = models.ForeignKey(Pr23Parent, on_delete=models.CASCADE)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pr23_child"


PR23_STOCK_ALIAS = "pr23_pg_stock"
PR23_UNIFIED_ALIAS = "pr23_pg_unified"
PR23_DROP_TABLES = [
    "stochelo_pr23_child",
    "stochelo_pr23_parent",
]


def _register_alias(alias: str, cfg: dict) -> None:
    full_cfg = {
        "ATOMIC_REQUESTS": False,
        "AUTOCOMMIT": True,
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": False,
        "OPTIONS": {},
        "TIME_ZONE": None,
        "USER": "",
        "PASSWORD": "",
        "HOST": "",
        "PORT": "",
        **cfg,
    }
    settings.DATABASES[alias] = full_cfg
    connections.databases[alias] = full_cfg
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass


def _unregister_alias(alias: str) -> None:
    try:
        conn = getattr(connections._connections, alias, None)
        if conn is not None:
            conn.close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    settings.DATABASES.pop(alias, None)
    connections.databases.pop(alias, None)


def _pg_base_cfg() -> dict:
    return {
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", "postgres"),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _drop_tables(conn) -> None:
    with conn.cursor() as cur:
        for table in PR23_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}" CASCADE')


def _diag_snapshot(cause: psycopg.Error) -> dict[str, object]:
    d = cause.diag
    return {
        "type": type(cause),
        "sqlstate": cause.sqlstate,
        "severity": d.severity,
        "severity_nonlocalized": d.severity_nonlocalized,
        "diag_sqlstate": d.sqlstate,
        "message_primary": d.message_primary,
        "message_detail": d.message_detail,
        "message_hint": d.message_hint,
        "statement_position": d.statement_position,
        "internal_position": d.internal_position,
        "internal_query": d.internal_query,
        "context": d.context,
        "schema_name": d.schema_name,
        "table_name": d.table_name,
        "column_name": d.column_name,
        "datatype_name": d.datatype_name,
        "constraint_name": d.constraint_name,
        "source_file": d.source_file,
        "source_line": d.source_line,
        "source_function": d.source_function,
    }


@pytest.fixture(scope="module")
def pg_dual():
    base = _pg_base_cfg()
    _register_alias(PR23_STOCK_ALIAS, {"ENGINE": "django.db.backends.postgresql", **base})
    _register_alias(PR23_UNIFIED_ALIAS, {"ENGINE": "stochelo.backends.postgresql", **base})
    stock = connections[PR23_STOCK_ALIAS]
    unified = connections[PR23_UNIFIED_ALIAS]
    try:
        stock.ensure_connection()
        unified.ensure_connection()
    except Exception as exc:
        _unregister_alias(PR23_STOCK_ALIAS)
        _unregister_alias(PR23_UNIFIED_ALIAS)
        pytest.skip(f"PostgreSQL unavailable: {exc}")

    _drop_tables(stock)
    with stock.schema_editor() as editor:
        editor.create_model(Pr23Parent)
        editor.create_model(Pr23Child)

    yield stock, unified

    _drop_tables(stock)
    _unregister_alias(PR23_STOCK_ALIAS)
    _unregister_alias(PR23_UNIFIED_ALIAS)


def _capture_orm_and_dbapi_error(alias: str, fn):
    with pytest.raises(Exception) as exc_info:
        with transaction.atomic(using=alias):
            fn(alias)
    return exc_info.value


def test_pg_unique_violation_orm_create_and_bulk_create_diagnostics(pg_dual):
    _stock, _unified = pg_dual
    pk = uuid.uuid4()
    Pr23Parent.objects.using(PR23_STOCK_ALIAS).all().delete()
    Pr23Parent.objects.using(PR23_STOCK_ALIAS).create(id=pk, code="alpha", amount=10)

    def dup_pk_create(alias: str):
        Pr23Parent.objects.using(alias).create(id=pk, code="beta", amount=20)

    def dup_pk_bulk(alias: str):
        Pr23Parent.objects.using(alias).bulk_create(
            [Pr23Parent(id=pk, code="gamma", amount=30)]
        )

    def dup_unique_code(alias: str):
        Pr23Parent.objects.using(alias).create(id=uuid.uuid4(), code="alpha", amount=40)

    stock_pk_err = _capture_orm_and_dbapi_error(PR23_STOCK_ALIAS, dup_pk_create)
    stock_bulk_err = _capture_orm_and_dbapi_error(PR23_STOCK_ALIAS, dup_pk_bulk)
    stock_code_err = _capture_orm_and_dbapi_error(PR23_STOCK_ALIAS, dup_unique_code)

    stochelo.install()
    try:
        with stochelo.direct_driver():
            unified_pk_err = _capture_orm_and_dbapi_error(PR23_UNIFIED_ALIAS, dup_pk_create)
            unified_bulk_err = _capture_orm_and_dbapi_error(PR23_UNIFIED_ALIAS, dup_pk_bulk)
            unified_code_err = _capture_orm_and_dbapi_error(PR23_UNIFIED_ALIAS, dup_unique_code)

            for stock_err, unified_err, expected_constraint in (
                (stock_pk_err, unified_pk_err, "stochelo_pr23_parent_pkey"),
                (stock_bulk_err, unified_bulk_err, "stochelo_pr23_parent_pkey"),
                (stock_code_err, unified_code_err, "stochelo_pr23_parent_code_key"),
            ):
                assert isinstance(stock_err, IntegrityError)
                assert isinstance(unified_err, IntegrityError)
                s_cause = stock_err.__cause__
                u_cause = unified_err.__cause__
                assert isinstance(u_cause, psycopg.errors.UniqueViolation)
                assert isinstance(u_cause, psycopg.IntegrityError)
                assert _diag_snapshot(u_cause) == _diag_snapshot(s_cause)
                assert u_cause.diag.sqlstate == "23505"
                assert u_cause.diag.constraint_name == expected_constraint
                assert u_cause.diag.table_name == "stochelo_pr23_parent"
                assert str(u_cause) == str(s_cause)

                roundtripped = pickle.loads(pickle.dumps(u_cause))
                assert type(roundtripped) is psycopg.errors.UniqueViolation
                assert roundtripped.sqlstate == "23505"
                assert roundtripped.diag.constraint_name == expected_constraint

            # Connection stays clean after savepoint rollback on IntegrityError
            before_wire = get_wire_telemetry().direct_wire_executions
            recovered = Pr23Parent.objects.using(PR23_UNIFIED_ALIAS).create(
                id=uuid.uuid4(), code="after-recovery", amount=50
            )
            assert get_wire_telemetry().direct_wire_executions > before_wire
            assert (
                Pr23Parent.objects.using(PR23_UNIFIED_ALIAS)
                .filter(id=recovered.id)
                .count()
                == 1
            )
    finally:
        stochelo.uninstall()


def test_pg_fk_not_null_check_data_and_programming_diagnostics(pg_dual):
    _stock, _unified = pg_dual
    Pr23Parent.objects.using(PR23_STOCK_ALIAS).all().delete()
    missing_parent_id = uuid.uuid4()
    not_null_id = uuid.uuid4()
    check_id = uuid.uuid4()

    cases = [
        (
            IntegrityError,
            psycopg.errors.ForeignKeyViolation,
            "23503",
            lambda alias: Pr23Child.objects.using(alias).create(
                parent_id=missing_parent_id, label="orphan"
            ),
        ),
        (
            IntegrityError,
            psycopg.errors.NotNullViolation,
            "23502",
            lambda alias: connections[alias]
            .cursor()
            .execute(
                'INSERT INTO "stochelo_pr23_parent" (id, code, amount) VALUES (%s, %s, %s)',
                [not_null_id, None, 5],
            ),
        ),
        (
            IntegrityError,
            psycopg.errors.CheckViolation,
            "23514",
            lambda alias: Pr23Parent.objects.using(alias).create(
                id=check_id, code="neg", amount=-1
            ),
        ),
        (
            DataError,
            psycopg.errors.DivisionByZero,
            "22012",
            lambda alias: connections[alias].cursor().execute("SELECT 1 / 0"),
        ),
        (
            ProgrammingError,
            psycopg.errors.SyntaxError,
            "42601",
            lambda alias: connections[alias].cursor().execute("SELECT * FROM"),
        ),
        (
            ProgrammingError,
            psycopg.errors.UndefinedTable,
            "42P01",
            lambda alias: connections[alias]
            .cursor()
            .execute("SELECT * FROM stochelo_pr23_does_not_exist"),
        ),
    ]

    stochelo.install()
    try:
        with stochelo.direct_driver():
            for expected_dj_exc, expected_pg_exc, expected_sqlstate, trigger in cases:
                stock_err = _capture_orm_and_dbapi_error(PR23_STOCK_ALIAS, trigger)
                unified_err = _capture_orm_and_dbapi_error(PR23_UNIFIED_ALIAS, trigger)
                assert isinstance(stock_err, expected_dj_exc)
                assert isinstance(unified_err, expected_dj_exc)
                s_cause = stock_err.__cause__
                u_cause = unified_err.__cause__
                assert type(s_cause) is expected_pg_exc
                assert type(u_cause) is expected_pg_exc
                assert u_cause.sqlstate == expected_sqlstate
                assert _diag_snapshot(u_cause) == _diag_snapshot(s_cause)
                if expected_sqlstate == "23502":
                    assert u_cause.diag.column_name == "code"
                elif expected_sqlstate == "23514":
                    assert u_cause.diag.constraint_name == "stochelo_pr23_parent_amount_pos"
                elif expected_sqlstate == "42601":
                    assert u_cause.diag.statement_position is not None
    finally:
        stochelo.uninstall()


def test_pg_custom_unknown_sqlstate_and_all_diagnostic_fields(pg_dual):
    _stock, _unified = pg_dual
    plpgsql = """
    DO $$
    BEGIN
        RAISE EXCEPTION 'custom failure'
        USING ERRCODE = '23999',
              DETAIL = 'detail text',
              HINT = 'hint text',
              CONSTRAINT = 'custom_constraint',
              TABLE = 'custom_table',
              COLUMN = 'custom_column',
              SCHEMA = 'public',
              DATATYPE = 'int4';
    END $$;
    """

    def trigger(alias: str):
        with connections[alias].cursor() as cur:
            cur.execute(plpgsql)

    stock_err = _capture_orm_and_dbapi_error(PR23_STOCK_ALIAS, trigger)
    unified_err = _capture_orm_and_dbapi_error(PR23_UNIFIED_ALIAS, trigger)

    assert isinstance(stock_err, IntegrityError)
    assert isinstance(unified_err, IntegrityError)
    s_cause = stock_err.__cause__
    u_cause = unified_err.__cause__
    assert type(u_cause) is type(s_cause)
    assert type(u_cause) is psycopg.IntegrityError
    assert u_cause.sqlstate == "23999"
    assert _diag_snapshot(u_cause) == _diag_snapshot(s_cause)
    assert u_cause.diag.message_primary == "custom failure"
    assert u_cause.diag.message_detail == "detail text"
    assert u_cause.diag.message_hint == "hint text"
    assert u_cause.diag.constraint_name == "custom_constraint"
    assert u_cause.diag.table_name == "custom_table"
    assert u_cause.diag.column_name == "custom_column"
    assert u_cause.diag.schema_name == "public"
    assert u_cause.diag.datatype_name == "int4"
    assert u_cause.diag.context is not None
    assert str(u_cause) == str(s_cause)
