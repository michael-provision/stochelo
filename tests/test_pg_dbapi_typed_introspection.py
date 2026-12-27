import asyncio
from contextlib import closing, nullcontext
import datetime
from decimal import Decimal
import os
import struct
import uuid

from postgres_integer_binding import integer_binding_error
from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-pti-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import DatabaseError, DataError, InterfaceError, ProgrammingError, connections, models, transaction
from django.db.models import Max, Value
from django.db.models.functions import Substr
import psycopg
from psycopg import sql
from psycopg.types.json import Json, Jsonb
import pytest

import stochelo
from stochelo.backends.postgresql.base import (
    Column,
    _compose_pg_sql,
    _server_params,
    _quote_pg_literal,
    _RustPgDbapiCursor,
)


class PtiRecord(models.Model):
    uid = models.UUIDField(unique=True)
    unit = models.CharField(max_length=64)
    small_code = models.SmallIntegerField()
    big_count = models.BigIntegerField()
    amount = models.DecimalField(max_digits=20, decimal_places=6)
    ratio = models.FloatField()
    elapsed = models.DurationField(null=True)
    payload = models.JSONField(default=dict)
    created_at = models.DateTimeField()
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_pti_record"
        ordering = ["id"]


PTI_STOCK_ALIAS = "pti_pg_stock"
PTI_UNIFIED_ALIAS = "pti_pg_unified"
PTI_DROP_TABLES = [
    "stochelo_pti_record",
    "stochelo_pti_intro_types",
    "stochelo_pti_execmany",
    "stochelo_pti_ddl_cache",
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
        if alias in connections.databases:
            connections[alias].close()
    except Exception:
        pass
    try:
        delattr(connections._connections, alias)
    except AttributeError:
        pass
    connections.databases.pop(alias, None)
    settings.DATABASES.pop(alias, None)


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _drop_pg_tables(alias: str) -> None:
    with connections[alias].cursor() as cur:
        for tbl in PTI_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')


@pytest.fixture(scope="module")
def pg_pair():
    _register_alias(PTI_STOCK_ALIAS, _pg_cfg("django.db.backends.postgresql"))
    _register_alias(PTI_UNIFIED_ALIAS, _pg_cfg("stochelo.backends.postgresql"))
    try:
        with connections[PTI_STOCK_ALIAS].cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
    except Exception as exc:
        _unregister_alias(PTI_STOCK_ALIAS)
        _unregister_alias(PTI_UNIFIED_ALIAS)
        pytest.skip(f"PostgreSQL not reachable: {exc}")

    _drop_pg_tables(PTI_STOCK_ALIAS)
    with connections[PTI_STOCK_ALIAS].schema_editor() as editor:
        editor.create_model(PtiRecord)

    u1 = uuid.UUID("11111111-2222-4333-8444-555555555501")
    u2 = uuid.UUID("11111111-2222-4333-8444-555555555502")
    u3 = uuid.UUID("11111111-2222-4333-8444-555555555503")
    base_dt = datetime.datetime(2026, 4, 15, 10, 30, 0, tzinfo=datetime.timezone.utc)
    PtiRecord.objects.using(PTI_STOCK_ALIAS).bulk_create(
        [
            PtiRecord(
                uid=u1,
                unit="kilogram-metric-standard",
                small_code=7,
                big_count=100_000,
                amount=Decimal("12345.678901"),
                ratio=1.25,
                elapsed=datetime.timedelta(hours=2, minutes=15),
                payload={"tier": "gold", "tags": ["a", "b"]},
                created_at=base_dt,
                active=True,
            ),
            PtiRecord(
                uid=u2,
                unit="meter-linear-extended",
                small_code=42,
                big_count=9_000_000_000,
                amount=Decimal("-0.000500"),
                ratio=2.5,
                elapsed=datetime.timedelta(seconds=90),
                payload={"tier": "silver"},
                created_at=base_dt + datetime.timedelta(days=1),
                active=True,
            ),
            PtiRecord(
                uid=u3,
                unit="box",
                small_code=-5,
                big_count=12,
                amount=Decimal("0.000000"),
                ratio=0.0,
                elapsed=None,
                payload={},
                created_at=base_dt + datetime.timedelta(days=2),
                active=False,
            ),
        ]
    )

    try:
        yield PTI_STOCK_ALIAS, PTI_UNIFIED_ALIAS, (u1, u2, u3)
    finally:
        stochelo.close_direct_connections()
        try:
            _drop_pg_tables(PTI_STOCK_ALIAS)
        finally:
            _unregister_alias(PTI_STOCK_ALIAS)
            _unregister_alias(PTI_UNIFIED_ALIAS)


def _first_column(cursor):
    return lambda values: values[0]


_scalar_row = getattr(psycopg.rows, "scalar_row", _first_column)


def _results(cursor):
    if hasattr(cursor, "results"):
        yield from cursor.results()
    else:
        yield cursor
        while cursor.nextset():
            yield cursor


@pytest.mark.parametrize("named", [False, True])
@pytest.mark.parametrize(
    "factory",
    [psycopg.rows.dict_row, psycopg.rows.namedtuple_row, _scalar_row],
)
def test_pg_row_factory_overrides_and_reuse(pg_pair, named, factory):
    def read(alias):
        conn = connections[alias]
        conn.ensure_connection()
        raw = conn.connection
        options = {"name": "pti_rows", "withhold": True} if named else {}
        with raw.cursor(row_factory=factory, **options) as cur:
            cur.execute("SELECT i AS id, i * 2 AS value FROM generate_series(1, 4) AS t(i)")
            first = cur.fetchone()
            fields = getattr(first, "_fields", None)
            batch = cur.fetchmany(2)
            cur.row_factory = psycopg.rows.dict_row
            rest = cur.fetchall()
            cur.execute('SELECT 5 AS "fifth"')
            return first, fields, batch, rest, list(cur)

    stock, unified, _ = pg_pair
    assert read(unified) == read(stock)


@pytest.mark.parametrize("named", [False, True])
def test_pg_row_factory_errors_and_none_results(pg_pair, named):
    def read(alias):
        events = []

        def factory(cursor):
            events.append([c.name for c in cursor.description])

            def make(values):
                events.append((type(values), values[0]))
                if values[0] == 2:
                    raise ValueError("second row")
                return values[0]

            return make

        conn = connections[alias]
        conn.ensure_connection()
        opts = {"name": "pti_fail", "withhold": True} if named else {}
        with conn.connection.cursor(row_factory=factory, **opts) as cur:
            cur.execute("SELECT i AS id FROM generate_series(1, 4) AS t(i)")
            with pytest.raises(ValueError, match="second row"):
                cur.fetchmany(2)
            cur.row_factory = psycopg.rows.tuple_row
            remaining = cur.fetchall()
            cur.row_factory = _scalar_row
            cur.execute("SELECT NULL::int UNION ALL SELECT 2")
            return events, remaining, cur.fetchall() if alias == stock else list(cur)

    stock, unified, _ = pg_pair
    expected = read(stock)
    assert expected[-1] == [None, 2]
    assert read(unified) == expected


def test_pg_row_factory_failure_on_server_cursor_never_returns_unconverted_rows(pg_pair):
    def reject(cursor):
        raise ValueError("no result")

    for alias in pg_pair[:2]:
        conn = connections[alias]
        conn.ensure_connection()
        with conn.connection.cursor(name="pti_reject", withhold=True, row_factory=reject) as cur:
            with pytest.raises(ValueError, match="no result"):
                cur.execute("SELECT 1")
            for _ in range(2):
                with pytest.raises(ValueError, match="no result"):
                    cur.fetchone()
            cur.row_factory = psycopg.rows.tuple_row
            assert cur.fetchone() == (1,)


def test_pg_row_factory_on_open_connection_applies_to_orm(pg_pair):
    _, alias, uids = pg_pair
    conn = connections[alias]
    conn.ensure_connection()
    raw = conn.connection
    with raw.cursor() as existing:
        try:
            raw.row_factory = psycopg.rows.args_row(lambda label: (label.upper(),))
            existing.execute("SELECT 'old'")
            assert existing.fetchone() == ("old",)
            with stochelo.patch_django(), stochelo.direct_driver():
                q = PtiRecord.objects.using(alias).filter(uid=uids[2]).values_list("unit", flat=True)
                assert list(q) == ["BOX"]
                assert list(q.iterator(chunk_size=1)) == ["BOX"]
        finally:
            raw.row_factory = psycopg.rows.tuple_row


def test_column_namedtuple_and_lazy_cursor_description():
    col = Column("unit", 1043, 42, None, None, None, None)
    assert len(col) == 7
    assert col.name == "unit"
    assert col.type_code == 1043
    assert col.display_size == 42
    assert col.internal_size is None
    assert col.precision is None
    assert col.scale is None
    assert col.null_ok is None
    assert col[0] == "unit"
    assert col[1] == 1043
    assert col[:3] == ("unit", 1043, 42)
    assert tuple(col) == ("unit", 1043, 42, None, None, None, None)

    class _FakeSession:
        def dbapi_execute(self, sql, params, use_tz=False, tz=None, text_loader=None, client_binding=False, nextsets=None, many=False, native_sql=False, deferred=False):
            if sql.startswith("SELECT"):
                return [("ok",)], [("label", 1043, 42, None, None, None)], 1
            return [], None, 1

    from stochelo.backends.postgresql.base import _PgAdapters

    class _FakeConn:
        _session = _FakeSession()
        adapters = _PgAdapters(psycopg.adapters)
        load_text = None

        def result_formats(self):
            return None

        def _check_open(self):
            pass

    class _FakeWrapper:
        settings_dict = {}
        timezone = datetime.timezone.utc

    cur = _RustPgDbapiCursor(_FakeConn(), _FakeWrapper())
    assert cur.description is None
    cur.execute("SELECT 1")
    assert cur._description_cache is None
    desc = cur.description
    assert desc is not None and len(desc) == 1
    assert isinstance(desc[0], Column)
    assert desc[0].name == "label"
    assert desc[0].display_size == 42
    assert cur._description_cache is desc
    cur.execute("DELETE FROM t")
    assert cur.description is None


def test_pg_sql_composition_helpers():
    u = uuid.UUID("12345678-1234-4567-89ab-123456789abc")
    assert _quote_pg_literal(None) == "NULL"
    assert _quote_pg_literal(True) == "true"
    assert _quote_pg_literal(u) == f"'{u}'::uuid"
    assert _quote_pg_literal(Jsonb({"k": 1})) == '\'{"k": 1}\'::jsonb'
    sql, ordered = _server_params("SELECT %(a)s, %(b)s, %(a)s", {"a": 1, "b": "x"})
    assert sql == "SELECT $1, $2, $1"
    assert ordered == [1, "x"]
    assert _compose_pg_sql("SELECT %s, %s", (1, u)) == f"SELECT 1, '{u}'::uuid"


def test_pg_substring_int_overload_dbapi_and_orm(pg_pair):
    stock_alias, unified_alias, _ = pg_pair

    sql = 'SELECT MAX(SUBSTRING("stochelo_pti_record"."unit", %s, %s)) FROM "stochelo_pti_record"'
    with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
        for params in ((1, 40), (1, 4), (2, 5), (1, 100_000)):
            sc.execute(sql, params)
            uc.execute(sql, params)
            assert uc.fetchall() == sc.fetchall(), params

    stock_agg = PtiRecord.objects.using(stock_alias).aggregate(
        max_40=Max(Substr("unit", 1, 40)),
        max_4=Max(Substr("unit", 1, 4)),
    )
    stock_vals = list(
        PtiRecord.objects.using(stock_alias)
        .annotate(short_unit=Substr("unit", 1, 4))
        .order_by("id")
        .values_list("short_unit", flat=True)
    )
    assert stock_agg["max_40"] == "meter-linear-extended"
    assert stock_agg["max_4"] == "mete"
    assert stock_vals == ["kilo", "mete", "box"]

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock_alias, unified_alias):
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            got_agg = PtiRecord.objects.using(alias).aggregate(
                max_40=Max(Substr("unit", 1, 40)),
                max_4=Max(Substr("unit", 1, 4)),
            )
            got_vals = list(
                PtiRecord.objects.using(alias)
                .annotate(short_unit=Substr("unit", 1, 4))
                .order_by("id")
                .values_list("short_unit", flat=True)
            )
            wsnap = stochelo.get_wire_telemetry()
            assert got_agg == stock_agg, alias
            assert got_vals == stock_vals, alias
            assert wsnap.direct_wire_fallbacks == 0, (alias, wsnap)


@pytest.mark.parametrize("method", ["execute", "batch", "named"])
@pytest.mark.parametrize("value,error", [("a\x00b", psycopg.DataError), ("\ud800", UnicodeEncodeError)])
def test_pg_invalid_text_is_rejected_before_prepare(pg_pair, method, value, error):
    stock, unified, _ = pg_pair

    def write(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(prepare_threshold=0, server_side_binding=True)
            conn.ensure_connection()
            db = conn.connection
            with db.cursor() as cur:
                cur.execute("CREATE TEMP TABLE pending_text (id integer)")
                conn.set_autocommit(False)
                cur.execute("INSERT INTO pending_text VALUES (1)")
                sql = "SELECT pg_typeof(%s)"
                with pytest.raises(error):
                    if method == "batch":
                        cur.executemany(sql, [(value,)])
                    elif method == "named":
                        with db.cursor(name="invalid_text") as named:
                            named.execute(sql, (value,))
                    else:
                        cur.execute(sql, (value,))
                cur.execute("INSERT INTO pending_text VALUES (2)")
                conn.commit()
                cur.execute("SELECT id FROM pending_text ORDER BY id")
                return cur.fetchall()

    assert write(stock) == [(1,), (2,)]
    assert write(unified) == [(1,), (2,)]


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("finish", ["rollback", "savepoint", "api", "commit"])
def test_pg_prepared_literals_respect_transaction_scope(pg_pair, server_binding, finish):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                prepare_threshold=0, server_side_binding=server_binding
            )
            with conn.cursor() as cur:
                cur.execute("SET DateStyle TO 'ISO, MDY'")
                cur.execute("BEGIN")
                cur.execute("SAVEPOINT before_date")
                cur.execute("SET LOCAL DateStyle TO 'ISO, DMY'")

                def dates():
                    cur.execute("SELECT date '03/09/2025'")
                    first = cur.fetchone()
                    cur.execute("SELECT date $$03/09/2025$$ + %s::int", [1])
                    return first[0], cur.fetchone()[0]

                before = dates()
                if finish == "api":
                    conn.rollback()
                elif finish == "savepoint":
                    cur.execute("ROLLBACK TO SAVEPOINT before_date")
                elif finish == "commit":
                    cur.execute("COMMIT")
                else:
                    cur.execute("ROLLBACK")
                after = dates()
                if finish == "savepoint":
                    cur.execute("ROLLBACK")
                return before, after

    expected = read(stock)
    assert expected[0] == (datetime.date(2025, 9, 3), datetime.date(2025, 9, 4))
    if server_binding and finish == "commit":
        assert expected[1] == expected[0]
    else:
        assert expected[1] == (datetime.date(2025, 3, 9), datetime.date(2025, 3, 10))
    assert read(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("server_binding", [True, False])
@pytest.mark.parametrize(
    ("statement", "params"),
    [
        ("INSERT INTO binding_history VALUES ($1)", None),
        ("SELECT $1::text", ()),
        ("SELECT %s::int, $2::int", (3,)),
        ("SELECT %(value)s::int, $2::int", {"value": 3}),
    ],
)
def test_pg_rollback_releases_transaction_after_unbound_parameter(
    pg_pair, threshold, server_binding, statement, params
):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                prepare_threshold=threshold, server_side_binding=server_binding
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE binding_history (v int)")
                pid = conn.connection.info.backend_pid
                conn.set_autocommit(False)
                cur.execute("INSERT INTO binding_history VALUES (1)")
                with pytest.raises(DatabaseError) as exc:
                    cur.execute(statement, params)
                conn.rollback()
                with connections[stock].cursor() as observer:
                    observer.execute(
                        "SELECT xact_start IS NULL FROM pg_stat_activity WHERE pid = %s", [pid]
                    )
                    released = observer.fetchone()
                cur.execute("INSERT INTO binding_history VALUES (2)")
                conn.commit()
                cur.execute("SELECT v FROM binding_history ORDER BY v")
                return exc.value.__cause__.sqlstate, released, cur.fetchall()

    expected = read(stock)
    assert expected[0] in ("42P02", "08P01")
    assert expected[1:] == ((True,), [(2,)])
    assert read(unified) == expected


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("method", ["single", "many", "named"])
def test_pg_json_binding_error_keeps_transaction(pg_pair, server_binding, method):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(server_side_binding=server_binding, prepare_threshold=0)
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE json_history (qty int)")
                conn.set_autocommit(False)
                cur.execute("INSERT INTO json_history VALUES (42)")
                statement = "SELECT %s::text, COALESCE(ARRAY[1], %s)"
                params = ("label", Jsonb({"amount": Decimal("1.25")}))
                with pytest.raises(TypeError):
                    if method == "many":
                        cur.executemany(statement, [params, params])
                    elif method == "named":
                        with conn.connection.cursor(name="json_error") as named:
                            named.execute(statement, params)
                    else:
                        cur.execute(statement, params)
                cur.execute("SELECT qty FROM json_history")
                return cur.fetchall()

    assert read(stock) == read(unified) == [(42,)]


def test_pg_prepared_json_batch_keeps_parameter_order(pg_pair):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(server_side_binding=True, prepare_threshold=0)
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE json_order (n int, left_doc json, tag text, right_doc jsonb)")
                params = [
                    (1, Json({"a": 1}), "first", Jsonb({"b": 2})),
                    (2, None, "second", Jsonb({"b": 3})),
                    (3, Json({"a": 4}), "third", None),
                ]
                cur.executemany("INSERT INTO json_order VALUES (%s, %s, %s, %s)", params)
                cur.execute("SELECT n, left_doc ->> 'a', tag, right_doc ->> 'b' FROM json_order ORDER BY n")
                return cur.fetchall()

    assert read(stock) == read(unified) == [
        (1, "1", "first", "2"),
        (2, None, "second", "3"),
        (3, "4", "third", None),
    ]


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("cast", ["%s::integer", "CAST(%s AS integer)"])
def test_pg_cast_error_order(pg_pair, server_binding, cast):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
            with conn.cursor() as cur:
                with pytest.raises(DatabaseError) as exc:
                    cur.execute(f"SELECT 'text'::text = {cast}", ["invalid"])
                cur.execute("SELECT 1")
                return exc.value.__cause__.sqlstate, cur.fetchone()

    expected = read(stock)
    assert expected == ("42883" if server_binding else "22P02", (1,))
    assert read(unified) == expected


@pytest.mark.parametrize("bound", [False, True])
def test_pg_text_results_execute_the_prepared_statement_once(pg_pair, bound):
    stock, unified, _ = pg_pair

    def write(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=True, prepare_threshold=0
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE text_returning (v int)")
                statement = (
                    "INSERT INTO text_returning VALUES "
                    + ("(%s::int)" if bound else "(1)")
                    + " RETURNING v, pg_typeof(v), date '03/09/2025'"
                )
                cur.execute("SET DateStyle TO 'ISO, DMY'")
                cur.execute(statement, [1] if bound else None)
                first = cur.fetchone()
                cur.execute("SET DateStyle TO 'ISO, MDY'")
                cur.execute(statement, [2] if bound else None)
                second = cur.fetchone()
                cur.execute("SELECT v FROM text_returning ORDER BY v")
                return first, second, cur.fetchall()

    expected = write(stock)
    assert expected[0] == (1, "integer", datetime.date(2025, 9, 3))
    assert expected[1] == (2 if bound else 1, "integer", expected[0][2])
    assert expected[2] == [(1,), (2 if bound else 1,)]
    assert write(unified) == expected


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("use_transaction", [False, True])
def test_pg_executemany_rejects_statement_batches_before_writing(
    pg_pair, server_binding, streamed, use_transaction
):
    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                prepare_threshold=None, server_side_binding=server_binding
            )
            conn.ensure_connection()
            raw = conn.connection
            with raw.cursor() as cur:
                cur.execute("CREATE TEMP TABLE batch_writes (id int, tag text)")
                cur.executemany("INSERT INTO batch_writes VALUES (%s, 'a;b');", [(1,)])
                rejected = []
                for sql, rows in (
                    ("INSERT INTO batch_writes VALUES (2, 'b'); SELECT 1", [()]),
                    ("INSERT INTO batch_writes VALUES (%s, 'c'); SELECT 1", [(3,), (4,)]),
                    ("INSERT INTO batch_writes VALUES (%(v)s, 'd'); SELECT 1", [{"v": 5}]),
                ):
                    if use_transaction:
                        cur.execute("BEGIN")
                    with pytest.raises(psycopg.ProgrammingError) as error:
                        cur.executemany(sql, iter(rows) if streamed else rows)
                    rejected.append((error.value.sqlstate, raw.info.transaction_status))
                    if use_transaction:
                        cur.execute("COMMIT")
                cur.execute("SELECT * FROM batch_writes ORDER BY id")
                return rejected, cur.fetchall()

    expected = run(stock)
    assert [code for code, _ in expected[0]] == ["42601"] * 3
    assert expected[1] == [(1, "a;b")]
    assert run(unified) == expected


@pytest.mark.parametrize("streamed", [False, True])
def test_pg_executemany_accepts_empty_parameter_sets(pg_pair, streamed):
    for alias in pg_pair[:2]:
        with closing(connections[alias].copy()) as conn:
            conn.ensure_connection()
            with conn.connection.cursor() as cur:
                cur.execute("CREATE TEMP TABLE empty_params (v int)")
                rows = [(), {}, []]
                cur.executemany(
                    "INSERT INTO empty_params VALUES (1)", iter(rows) if streamed else rows
                )
                assert cur.rowcount == 3
                cur.execute("SELECT count(*) FROM empty_params")
                assert cur.fetchone() == (3,)


@pytest.mark.parametrize("streamed", [False, True])
def test_pg_executemany_rejects_mixed_missing_parameters(pg_pair, streamed):
    with closing(connections[pg_pair[1]].copy()) as conn:
        conn.ensure_connection()
        with conn.connection.cursor() as cur:
            cur.execute("CREATE TEMP TABLE missing_params (v int)")
            rows = [None, ()]
            with pytest.raises(TypeError):
                cur.executemany(
                    "INSERT INTO missing_params VALUES (1)", iter(rows) if streamed else rows
                )
            cur.execute("SELECT count(*) FROM missing_params")
            assert cur.fetchone() == (0,)


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_executemany_returns_each_result(pg_pair, streamed, server_binding):
    stock, unified, _ = pg_pair

    def write(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
            conn.ensure_connection()
            with conn.connection.cursor(row_factory=psycopg.rows.dict_row) as cur:
                cur.execute("CREATE TEMP TABLE batch_returning (v int primary key)")
                rows = [{"v": 2}, {"v": 2}, {"v": 5}]
                sql = (
                    "INSERT INTO batch_returning VALUES (%(v)s) "
                    "ON CONFLICT DO NOTHING RETURNING v"
                )
                assert cur.executemany(sql, iter(rows) if streamed else rows, returning=True) is None
                result = [(c.rowcount, c.rownumber, c.fetchall()) for c in _results(cur)]
                assert cur.executemany(sql, [{"v": 6}]) is None
                assert cur.nextset() is None
                assert cur.description is None
                assert cur.rowcount == 1
                cur.execute("SELECT * FROM batch_returning ORDER BY v")
                return result, cur.fetchall()

    expected = write(stock)
    assert expected[0] == [(1, 0, [{"v": 2}]), (0, 0, []), (1, 0, [{"v": 5}])]
    assert write(unified) == expected


def test_pg_executemany_preserves_completed_results_after_rollback(pg_pair):
    for alias in pg_pair[:2]:
        with closing(connections[alias].copy()) as conn:
            conn.ensure_connection()
            with conn.connection.cursor() as cur:
                cur.execute("CREATE TEMP TABLE batch_unique (v int primary key)")
                with pytest.raises(psycopg.errors.UniqueViolation):
                    cur.executemany(
                        "INSERT INTO batch_unique VALUES (%s) RETURNING v",
                        [(1,), (2,), (1,)],
                        returning=True,
                    )
                assert [c.fetchall() for c in _results(cur)] == [[(1,)], [(2,)]]
                cur.execute("SELECT * FROM batch_unique")
                assert cur.fetchall() == []


def test_pg_executemany_rolls_back_returning_on_iterator_error(pg_pair):
    def rows():
        yield (1,)
        raise ValueError("iterator failed")

    with closing(connections[pg_pair[1]].copy()) as conn:
        conn.ensure_connection()
        with conn.connection.cursor() as cur:
            cur.execute("CREATE TEMP TABLE batch_iterator (v int)")
            with pytest.raises(ValueError, match="iterator failed"):
                cur.executemany(
                    "INSERT INTO batch_iterator VALUES (%s) RETURNING v",
                    rows(),
                    returning=True,
                )
            assert cur.fetchall() == [(1,)]
            cur.execute("SELECT * FROM batch_iterator")
            assert cur.fetchall() == []


def test_pg_backend_pid_is_available_after_statement_error(pg_pair):
    for alias in pg_pair[:2]:
        with closing(connections[alias].copy()) as conn:
            conn.ensure_connection()
            raw = conn.connection
            with raw.cursor() as cur:
                cur.execute("BEGIN")
                cur.execute("SELECT pg_backend_pid()")
                pid = cur.fetchone()[0]
                with pytest.raises(psycopg.errors.DivisionByZero):
                    cur.execute("SELECT 1/0")
                assert raw.info.backend_pid == pid
                assert raw.info.transaction_status == psycopg.pq.TransactionStatus.INERROR
                cur.execute("ROLLBACK")
                assert raw.info.backend_pid == pid


@pytest.mark.parametrize("key", ["backend_pid", "server_version"])
def test_pg_closed_connection_rejects_cached_metadata(pg_pair, key):
    for alias in pg_pair[:2]:
        conn = connections[alias].copy()
        with closing(conn):
            conn.ensure_connection()
            info = conn.connection.info
            assert getattr(info, key) > 0
        with pytest.raises(psycopg.OperationalError):
            getattr(info, key)


@pytest.mark.parametrize("bound", [False, True])
@pytest.mark.parametrize("transactional", [False, True])
def test_pg_unnamed_text_only_output_runs_once(pg_pair, bound, transactional):
    stock, unified, _ = pg_pair

    def insert(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                prepare_threshold=None, server_side_binding=True
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE once_only (id serial primary key, v int)")
                if transactional:
                    cur.execute("BEGIN")
                cur.execute(
                    "INSERT INTO once_only (v) VALUES "
                    + ("(%s)" if bound else "(7)")
                    + " RETURNING id, makeaclitem(10, 10, 'SELECT', false)",
                    [7] if bound else None,
                )
                inserted = cur.fetchall()
                if transactional:
                    cur.execute("COMMIT")
                cur.execute("SELECT * FROM once_only")
                return inserted, cur.fetchall()

    expected = insert(stock)
    assert expected[1] == [(1, 7)]
    assert insert(unified) == expected


@pytest.mark.parametrize("threshold", [None, 0])
def test_pg_named_cursor_reads_text_only_arrays(pg_pair, threshold):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            conn.ensure_connection()
            with conn.connection.cursor(name="access_rows", withhold=True) as cur:
                cur.execute(
                    "SELECT i, ARRAY[makeaclitem(10, 10, 'SELECT', false)] AS grants "
                    "FROM generate_series(1, 3) t(i)"
                )
                return cur.fetchone(), cur.fetchall(), cur.rownumber

    assert read(unified) == read(stock)


def test_pg_parameter_status_follows_transaction_scope(pg_pair):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn, conn.cursor() as cur:
            info = conn.connection.info
            cur.execute("SET application_name = 'session'")
            initial = [
                info.parameter_status(key)
                for key in ("IntervalStyle", "DateStyle", "server_encoding", "timezone", "unknown")
            ]
            cur.execute("BEGIN")
            cur.execute("SET LOCAL application_name = 'local'")
            cur.execute("SET LOCAL IntervalStyle = iso_8601")
            during = info.parameter_status("application_name"), info.parameter_status("IntervalStyle")
            cur.execute("ROLLBACK")
            after = info.parameter_status("application_name"), info.parameter_status("IntervalStyle")
        with pytest.raises(psycopg.OperationalError):
            info.parameter_status("application_name")
        return initial, during, after

    expected = read(stock)
    assert expected[1] == ("local", "iso_8601")
    assert expected[2] == ("session", expected[0][0])
    assert read(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_temporal_loaders_follow_session_changes(pg_pair, threshold):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            with conn.cursor() as cur:
                cur.execute("SET DateStyle TO 'SQL, MDY'")
                cur.execute("SET IntervalStyle TO postgres")

                def read_date():
                    cur.execute(
                        "SELECT pg_typeof(1), date '2025-09-03', "
                        "ARRAY[timestamp '2025-09-03 11:16:54.414124', NULL]"
                    )
                    return cur.fetchone()

                first = read_date()
                cur.execute("BEGIN")
                cur.execute("SET LOCAL DateStyle TO 'SQL, DMY'")
                second = read_date()
                cur.execute("SET LOCAL IntervalStyle TO iso_8601")
                for query in (
                    "SELECT pg_typeof(1), interval '2 days'",
                    "SELECT ARRAY[interval '2 days', NULL]",
                    "SELECT timestamptz '2025-09-03 11:16:54+00'",
                ):
                    with pytest.raises(NotImplementedError):
                        cur.execute(query)
                        cur.fetchone()
                cur.execute("ROLLBACK")
                after = read_date()
                cur.execute("SELECT pg_typeof(1), interval '2 days'")
                return first, second, after, cur.fetchone()

    expected = read(stock)
    assert expected[0] == expected[1] == expected[2]
    assert expected[0][1] == datetime.date(2025, 9, 3)
    assert expected[3][1] == datetime.timedelta(days=2)
    assert read(unified) == expected


def test_pg_text_results_load_intervals_with_session_settings(pg_pair):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = 0
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT pg_typeof(1), interval '-1 mon 02:55:13.456789', "
                    "ARRAY[interval '-3 days', NULL]"
                )
                return cur.fetchone()

    assert read(unified) == read(stock)


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("factory", [psycopg.rows.tuple_row, psycopg.rows.dict_row])
def test_pg_batch_preserves_independent_typed_results(pg_pair, server_binding, factory):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=None
            )
            conn.ensure_connection()
            with conn.connection.cursor(row_factory=factory) as cur:
                cur.execute("CREATE TEMP TABLE batch_values (v int)")
                cur.execute(
                    "SELECT n AS first FROM generate_series(1, 2) t(n);"
                    "INSERT INTO batch_values VALUES (4);"
                    "SELECT v, v::numeric(7, 2) AS amount FROM batch_values;"
                    "SELECT v AS empty FROM batch_values WHERE false;"
                    "UPDATE batch_values SET v=3 WHERE false"
                )
                result = []
                while True:
                    desc = None if cur.description is None else list(map(tuple, cur.description))
                    result.append((cur.rowcount, cur.rownumber, desc))
                    if desc is None:
                        with pytest.raises(psycopg.ProgrammingError):
                            cur.fetchall()
                    else:
                        result.append(cur.fetchone())
                    if cur.nextset() is None:
                        break
                cur.execute("SELECT 1 AS a; SELECT 2 AS b")
                cur.execute("SELECT v AS c FROM batch_values")
                assert cur.nextset() is None
                return result, cur.fetchall()

    assert read(unified) == read(stock)


def test_pg_batch_can_revisit_results_and_change_factory(pg_pair):
    for alias in pg_pair[:2]:
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = False
            conn.ensure_connection()
            with conn.connection.cursor() as cur:
                if alias == pg_pair[0] and not hasattr(cur, "set_result"):
                    continue
                cur.execute("SELECT 1 AS first; SELECT 'x;y' AS second")
                assert cur.set_result(-1).fetchall() == [("x;y",)]
                cur.row_factory = psycopg.rows.dict_row
                assert [item.fetchall() for item in cur.set_result(0).results()] == [
                    [{"first": 1}], [{"second": "x;y"}]
                ]
                with pytest.raises(IndexError):
                    cur.set_result(2)
                cur.execute("SELECT 3")
                with pytest.raises(IndexError):
                    cur.set_result(1)


@pytest.mark.parametrize("params", [None, (), {}])
@pytest.mark.parametrize("server_binding, threshold", [(True, 0), (True, None), (True, 2), (False, 0)])
def test_pg_batch_respects_server_preparation_before_writing(pg_pair, params, server_binding, threshold):
    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=threshold
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE batch_log (n int)")
                cur.execute("INSERT INTO batch_log VALUES (1); -- one statement", params)
                errors = []
                for _ in range(3):
                    cur.execute("BEGIN")
                    try:
                        cur.execute("INSERT INTO batch_log VALUES (2); SELECT 1", params)
                    except ProgrammingError as exc:
                        errors.append(exc.__cause__.sqlstate)
                    cur.execute("COMMIT")
                cur.execute("SELECT n FROM batch_log ORDER BY n")
                return errors, cur.fetchall()

    expected = run(stock)
    if server_binding and threshold == 0:
        assert expected == (["42601"] * 3, [(1,)])
    else:
        assert expected == ([], [(1,), (2,), (2,), (2,)])
    assert run(unified) == expected


@pytest.mark.parametrize("threshold", [0, None, 2])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_row_description_does_not_depend_on_result_size(pg_pair, threshold, server_binding):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=threshold
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE result_rows (n int)")
                cur.execute("INSERT INTO result_rows VALUES (1), (2)")
                results = []
                for sql, params in [
                    ("SELECT FROM result_rows", None),
                    ("SELECT FROM result_rows WHERE n > %s", (2,)),
                    ("SELECT n AS label, n::numeric(8, 2) AS amount FROM result_rows WHERE FALSE", None),
                    ("UPDATE result_rows SET n=n WHERE n > %s RETURNING n", (2,)),
                    ("WITH items AS (SELECT 1) UPDATE result_rows SET n=n WHERE false", None),
                    ("UPDATE result_rows SET n=n WHERE n > %s /* RETURNING n */", (2,)),
                ]:
                    for _ in range(3):
                        cur.execute(sql, params)
                        if cur.description is None:
                            with pytest.raises(ProgrammingError):
                                cur.fetchall()
                            results.append((cur.rowcount, None, None))
                        else:
                            results.append((cur.rowcount, list(map(tuple, cur.description)), cur.fetchall()))
                cur.execute(
                    "WITH added AS (INSERT INTO result_rows VALUES (3) RETURNING n) "
                    "SELECT n FROM added WHERE false"
                )
                assert cur.description[0].name == "n"
                assert cur.fetchall() == []
                cur.execute("SELECT count(*) FROM result_rows")
                assert cur.fetchone() == (3,)
                return results

    expected = read(stock)
    assert expected[0] == (2, [], [(), ()])
    assert read(unified) == expected


@pytest.mark.parametrize("threshold", [None, 0])
@pytest.mark.parametrize("projection", ["", "n::numeric(6, 2) AS amount"])
def test_pg_empty_named_cursor_metadata(pg_pair, threshold, projection):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            conn.ensure_connection()
            with conn.connection.cursor(name="empty_results", withhold=True) as cur:
                cur.execute(f"SELECT {projection} FROM generate_series(1, 0) t(n)")
                before = None if cur.description is None else list(map(tuple, cur.description))
                assert cur.fetchall() == []
                return before, list(map(tuple, cur.description))

    assert read(unified) == read(stock)


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_decimal_exponent_limits(pg_pair, threshold):
    from django.db import DataError

    stock, _, _ = pg_pair
    alias = "pg_dbapi_decimal_exponents"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold}
    _register_alias(alias, cfg)
    try:
        with connections[stock].cursor() as sc, connections[alias].cursor() as uc:
            for value in ("1e-16383", "1e131071", "-1.2345678e-8", "1.00e-2", "-0.000"):
                sc.execute("SELECT numeric_send(%s::text::numeric)", (value,))
                uc.execute("SELECT numeric_send(%s::numeric)", (Decimal(value),))
                assert bytes(uc.fetchone()[0]) == bytes(sc.fetchone()[0])
            for value in ("1e-16384", "1e131072"):
                with pytest.raises(DataError) as exc:
                    uc.execute("SELECT %s::numeric", (Decimal(value),))
                assert exc.value.__cause__.sqlstate == "22003"
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_time_parameters_require_a_resolvable_offset(pg_pair, threshold, server_binding):
    from zoneinfo import ZoneInfo

    stock, unified, _ = pg_pair
    wall = datetime.time(12, 34, 56, 789123)
    unknown = wall.replace(tzinfo=ZoneInfo("America/Toronto"))
    fixed = wall.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    fractional = wall.replace(tzinfo=datetime.timezone(datetime.timedelta(seconds=-150, microseconds=5)))

    def write(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=threshold
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE clocks (v time)")
                insert = "INSERT INTO clocks VALUES (%s)"
                cur.execute(insert, [wall])
                cur.execute(insert, [fixed])
                try:
                    cur.execute(insert, [unknown])
                    error = None
                except (DataError, AssertionError, TypeError) as exc:
                    error = type(exc), str(exc)
                if server_binding:
                    cur.execute("SELECT %s::timetz::text", [fractional])
                    offset = cur.fetchone()
                else:
                    with pytest.raises(DataError):
                        cur.execute(insert, [fractional])
                    offset = None
                cur.execute("SELECT v FROM clocks")
                return cur.fetchall(), offset, error

    expected = write(stock)
    assert expected[0] == [(wall,)] * (3 if expected[2] is None else 2)
    if expected[2] is not None and expected[2][0] is DataError:
        assert "without a date" in expected[2][1]
    assert write(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_text_results_keep_parameter_types(pg_pair, threshold, server_binding):
    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=threshold
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE products (n bigint)")
                try:
                    cur.execute(
                        "INSERT INTO products SELECT %s * %s RETURNING pg_typeof(n)", [300, 300]
                    )
                    outcome = cur.fetchall()
                except DataError:
                    outcome = DataError
                cur.execute("SELECT n FROM products")
                stored = cur.fetchall()
                types = []
                for value in (
                    -32768, 2**31, 3.0, 2.5, 1e20, datetime.date(2026, 1, 12),
                    datetime.time(12, 34), datetime.datetime(2026, 1, 12, 12, 34),
                    [1, None, 2], [True, False], [Decimal("1.25"), None],
                ):
                    cur.execute("SELECT pg_typeof(%s), %s", [value, value])
                    types.append(cur.fetchone())
                cur.execute("SELECT %s + %s = %s", [0.1, 0.2, 0.3])
                equal = cur.fetchone()[0]
                return outcome, stored, types, equal

    expected = run(stock)
    assert expected[1] == ([] if server_binding else [(90000,)])
    assert expected[3] is (not server_binding)
    assert run(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_integer_arithmetic_uses_configured_binding(pg_pair, threshold, server_binding):
    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding,
                prepare_threshold=threshold,
            )
            with conn.cursor() as cur:
                results = []
                for n in (-32769, -32768, -300, 0, 2, 300, 32767, 32768, 2**31):
                    cur.execute("SELECT pg_typeof(%s)::text", [n])
                    kind = cur.fetchone()[0]
                    try:
                        cur.execute("SELECT %(x)s * %(x)s", {"x": n})
                        product = cur.fetchone()[0]
                    except DataError:
                        product = DataError
                    results.append((kind, product))
                cur.execute("CREATE TEMP TABLE int_products (id serial, kind text, n bigint)")
                values = (2, 3, 4) if server_binding else (300, 32767, 32768)
                cur.executemany(
                    "INSERT INTO int_products (kind, n) SELECT pg_typeof(%s)::text, %s * %s",
                    [(n, n, n) for n in values],
                )
                cur.execute("SELECT kind, n FROM int_products ORDER BY id")
                return results, cur.fetchall()

    expected = run(stock)
    assert expected[0][5] == (("smallint", DataError) if server_binding else ("integer", 90000))
    assert run(unified) == expected


@pytest.mark.parametrize("patched", [False, True], ids=["native", "django"])
@pytest.mark.parametrize("width", [16, 32])
@pytest.mark.parametrize("method", ["positional", "named", "many", "array"])
def test_pg_rejects_truncated_binary_integer_parameters(pg_pair, patched, method, width):
    from django.db.backends.postgresql.base import ServerBindingCursor
    from psycopg.types.numeric import Int2, Int4

    alias = pg_pair[0] if patched else pg_pair[1]
    integer = Int2 if width == 16 else Int4

    class Derived(integer):
        pass

    field = models.SmallIntegerField() if width == 16 else models.IntegerField()
    upper = 1 << (width - 1)
    failures = {n: type(integer_binding_error(pg_pair[0], field, n)) for n in (-upper - 1, upper)}
    original = ServerBindingCursor._convert_query, getattr(ServerBindingCursor, "_query_cls", None)
    with closing(connections[alias].copy()) as conn:
        conn.settings_dict["OPTIONS"]["server_side_binding"] = True
        conn.ensure_connection()
        with (stochelo.patch_django() if patched else nullcontext()), conn.cursor() as cur:
            cur.execute("CREATE TEMP TABLE narrow_binding (value bigint)")
            insert = "INSERT INTO narrow_binding VALUES (%s)"
            cur.execute(insert, [integer(-upper)])
            for value, error in failures.items():
                param = integer(value)
                with pytest.raises(error) as failure:
                    if method == "positional":
                        prefix = 1 if width == 16 else 100_000
                        cur.execute("INSERT INTO narrow_binding SELECT %s::bigint + %s", [prefix, param])
                    elif method == "named":
                        cur.execute("INSERT INTO narrow_binding VALUES (%(v)s)", {"v": Derived(value)})
                    elif method == "array":
                        cur.execute("INSERT INTO narrow_binding SELECT unnest(%b)", [[[None, param]]])
                    else:
                        cur.executemany(
                            "INSERT INTO narrow_binding SELECT %s WHERE %s", [(integer(0), False), (param, True)]
                        )
                assert getattr(failure.value.__cause__, "sqlstate", None) is None
            cur.execute(insert, [integer(upper - 1)])
            cur.execute("SELECT value FROM narrow_binding ORDER BY value")
            assert cur.fetchall() == [(-upper,), (upper - 1,)]
    assert original == (ServerBindingCursor._convert_query, getattr(ServerBindingCursor, "_query_cls", None))


@pytest.mark.parametrize("field,width", [(models.SmallIntegerField, 16), (models.IntegerField, 32)])
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
def test_server_bound_iterators_reject_wrapped_integer_filters(pg_pair, field, width, use_async):
    from asgiref.sync import async_to_sync
    from django.db.backends.postgresql.base import DatabaseWrapper

    alias = "pti_stream_binding"
    cfg = _pg_cfg("django.db.backends.postgresql")
    cfg["OPTIONS"] = {"server_side_binding": True}
    _register_alias(alias, cfg)
    original = DatabaseWrapper.create_cursor

    async def read(rows):
        return [n async for n in rows.aiterator(chunk_size=1)]

    def stream(value):
        rows = PtiRecord.objects.using(alias).filter(small_code=Value(value, output_field=field()))
        codes = rows.values_list("small_code", flat=True)
        return async_to_sync(read)(codes) if use_async else list(codes.iterator(chunk_size=1))

    try:
        invalid = (1 << width) - 5
        error = type(integer_binding_error(pg_pair[0], field(), invalid))
        connections[alias].ensure_connection()
        connection = connections[alias].connection
        factory = connection.server_cursor_factory
        with stochelo.patch_django():
            with pytest.raises(error):
                stream(invalid)
            assert stream(-5) == [-5]
            assert connection.server_cursor_factory is factory
        assert DatabaseWrapper.create_cursor is original
    finally:
        _unregister_alias(alias)


def test_server_bound_stream_preserves_custom_cursor_factory(pg_pair):
    class Custom(psycopg.ServerCursor):
        pass

    with closing(connections[pg_pair[0]].copy()) as conn:
        conn.settings_dict["OPTIONS"]["server_side_binding"] = True
        conn.ensure_connection()
        conn.connection.server_cursor_factory = Custom
        with stochelo.patch_django(), conn.chunked_cursor() as cur:
            assert type(cur.cursor) is Custom
            cur.execute("SELECT %s", [42])
            assert cur.fetchone() == (42,)
        assert conn.connection.server_cursor_factory is Custom


@pytest.mark.parametrize("patched", [False, True], ids=["native", "django"])
def test_server_bound_custom_integer_dumper_can_widen_values(pg_pair, patched):
    from psycopg.types.numeric import Int2

    class Wide(psycopg.adapt.Dumper):
        oid = 20
        format = psycopg.pq.Format.BINARY

        def dump(self, obj):
            return obj.to_bytes(8, "big", signed=True)

    alias = pg_pair[0] if patched else pg_pair[1]
    with closing(connections[alias].copy()) as conn:
        conn.settings_dict["OPTIONS"]["server_side_binding"] = True
        with (stochelo.patch_django() if patched else nullcontext()), conn.cursor() as cur:
            cur.adapters.register_dumper(Int2, Wide)
            cur.execute("SELECT %s, %b", [Int2(32768), Int2(-32769)])
            assert cur.fetchone() == (32768, -32769)


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_explicit_integer_widths(pg_pair, threshold, server_binding):
    from psycopg.types.numeric import Int2, Int4, Int8, IntNumeric

    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=threshold
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE integer_widths (id serial, kind text)")
                values = [Int2(300), Int4(300), Int8(300), IntNumeric(300)]
                cur.executemany(
                    "INSERT INTO integer_widths (kind) SELECT pg_typeof(%s)::text",
                    [(n,) for n in values],
                )
                cur.execute("SELECT kind FROM integer_widths ORDER BY id")
                kinds = [row[0] for row in cur.fetchall()]
                cur.execute("TRUNCATE integer_widths")
                cur.executemany(
                    "INSERT INTO integer_widths (kind) SELECT pg_typeof(%s)::text",
                    [([n],) for n in (*values, 1, 40000, 2**31)],
                )
                cur.execute("SELECT kind FROM integer_widths ORDER BY id")
                results = [cur.fetchall()]
                for n in [*values, Int2(-32769), Int4(2**31), Int8(2**63), IntNumeric(2**80)]:
                    try:
                        cur.execute("SELECT pg_typeof(%s)::text, %s * %s", [n, n, n])
                        results.append(cur.fetchone())
                    except (DataError, struct.error, OverflowError) as exc:
                        results.append(type(exc))
                for array in (
                    *([None, n] for n in values),
                    [Int4(2**63)], [1, Int2(32768)], [Int2(1), Int8(2)],
                ):
                    try:
                        cur.execute("SELECT pg_typeof(%s)::text, %s", [array, array])
                        results.append(cur.fetchone())
                    except (DataError, struct.error, OverflowError) as exc:
                        results.append(type(exc))
                return kinds, results

    expected = run(stock)
    assert expected[0] == (
        ["smallint", "integer", "bigint", "numeric"] if server_binding else ["integer"] * 4
    )
    assert run(unified) == expected


@pytest.mark.parametrize("threshold", [None, 0])
@pytest.mark.parametrize("method", ["single", "many", "named"])
def test_pg_server_binding_preserves_explicit_scalar_types(pg_pair, threshold, method):
    from psycopg.types.numeric import Float4, Oid

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(server_side_binding=True, prepare_threshold=threshold)
            conn.ensure_connection()
            values = (Oid(7), Float4(1.234567891234), (1, 2), [Oid(7), None])
            select = "SELECT pg_typeof(%s)::text, %s::float8, %s::text, pg_typeof(%s)::text"
            if method == "named":
                with conn.connection.cursor(name="typed_values", withhold=True) as cur:
                    cur.execute(select, values)
                    return cur.fetchall()
            with conn.connection.cursor() as cur:
                cur.execute("CREATE TEMP TABLE typed_values (kind text, n float8, pair text, array_kind text)")
                insert = "INSERT INTO typed_values " + select
                if method == "many":
                    cur.executemany(insert, [values, values])
                else:
                    cur.execute(insert, values)
                cur.execute("SELECT * FROM typed_values")
                return cur.fetchall()

    stock, unified, _ = pg_pair
    expected = read(stock)
    assert expected[0] == ("oid", 1.2345678806304932, "(1,2)", "oid[]")
    assert read(unified) == expected


def test_pg_values_cte_uuid_and_all_param_types(pg_pair):
    stock_alias, unified_alias, (u1, u2, _u3) = pg_pair
    d = datetime.date(2026, 6, 15)
    t_naive = datetime.time(9, 15, 30, 123456)
    t_aware = datetime.time(9, 15, 30, 123456, tzinfo=datetime.timezone(datetime.timedelta(hours=2)))
    dt_naive = datetime.datetime(2026, 6, 15, 9, 15, 30, 654321)
    dt_aware = datetime.datetime(2026, 6, 15, 9, 15, 30, 654321, tzinfo=datetime.timezone.utc)
    td = datetime.timedelta(days=3, seconds=45, microseconds=500)
    big_int = 2**80 + 7

    with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
        cte_sql = (
            "WITH targets(id) AS (VALUES (%s), (%s)) "
            'SELECT r.uid, r.unit FROM targets t '
            'JOIN "stochelo_pti_record" r ON t.id = r.uid ORDER BY r.id'
        )
        sc.execute(cte_sql, (u1, u2))
        uc.execute(cte_sql, (u1, u2))
        assert uc.fetchall() == sc.fetchall() == [
            (u1, "kilogram-metric-standard"),
            (u2, "meter-linear-extended"),
        ]

        typeof_sql = "WITH v(x) AS (VALUES (%s)) SELECT pg_typeof(x)::text, x FROM v"
        typed_cases = [
            ("bool", True),
            ("int2_min", -32768),
            ("int2_max", 32767),
            ("int4", 100_000),
            ("int8", 9_000_000_000),
            ("bigint_numeric", big_int),
            ("float8", 3.25),
            ("decimal", Decimal("1234.567890")),
            ("bytes", b"\x00\x01\xff"),
            ("bytearray", bytearray(b"abc")),
            ("memoryview", memoryview(b"xyz")),
            ("uuid", u1),
            ("date", d),
            ("time_naive", t_naive),
            ("time_aware", t_aware),
            ("dt_naive", dt_naive),
            ("dt_aware", dt_aware),
            ("timedelta", td),
            ("jsonb", Jsonb({"a": 1, "b": [2, 3]})),
            ("json", Json({"k": "v"})),
            ("list_uuid", [u1, u2]),
            ("list_none_uuid", [None, u1]),
            ("list_bool", [True, False, None]),
            ("list_int2", [1, 2, -3]),
            ("list_int_mixed_i32", [1, 100_000]),
            ("list_int_mixed_i64", [1, 9_000_000_000]),
            ("list_float", [1.5, 2.5]),
            ("list_decimal", [Decimal("1.25"), Decimal("2.50")]),
            ("list_date", [d, datetime.date(2026, 7, 1)]),
            ("str", "plain-text"),
            ("none", None),
        ]
        # Compare server-side extended-protocol pg_typeof AND values directly against psycopg 3
        raw_pg_conn = connections[stock_alias].connection
        server_conn = connections[unified_alias].copy()
        server_conn.settings_dict["OPTIONS"]["server_side_binding"] = True
        with (
            closing(server_conn),
            psycopg.Cursor(raw_pg_conn) as srv_cur,
            server_conn.cursor() as server_cursor,
        ):
            for label, val in typed_cases:
                srv_cur.execute(typeof_sql, (val,))
                server_cursor.execute(typeof_sql, (val,))
                s_row = srv_cur.fetchone()
                u_row = server_cursor.fetchone()
                assert u_row[0] == s_row[0], (label, u_row[0], s_row[0])
                if label in ("bytes", "bytearray", "memoryview"):
                    assert bytes(u_row[1]) == bytes(s_row[1]), label
                else:
                    assert u_row[1] == s_row[1], (label, u_row[1], s_row[1])


@pytest.mark.parametrize("threshold", [None, 0])
@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("named", [False, True])
def test_pg_cursor_dumper_scope(pg_pair, threshold, server_binding, named):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                prepare_threshold=threshold, server_side_binding=server_binding
            )
            conn.ensure_connection()
            db = conn.connection

            class Offset(psycopg.adapt.Dumper):
                oid = 23

                def dump(self, obj):
                    assert self.connection is db
                    return str(obj + 10).encode()

            class BinaryOffset(Offset):
                format = psycopg.pq.Format.BINARY

                def dump(self, obj):
                    assert self.connection is db
                    return (obj + 20).to_bytes(4, "big", signed=True)

            def values(cur):
                cur.execute("SELECT %s::int, %t::int, %b::int", (1, 2, 3))
                return cur.fetchall()[0]

            name = "dump_scope" if named else None
            with conn.create_cursor(name=name) as old:
                db.adapters.register_dumper(int, Offset)
                before = values(old)
            with conn.create_cursor(name=name) as inherited:
                after = values(inherited)
            with conn.create_cursor(name=name) as local:
                local.adapters.register_dumper(int, BinaryOffset)
                overridden = values(local)
            with conn.create_cursor(name=name) as sibling:
                return before, after, overridden, values(sibling)

    expected = read(stock)
    assert expected[0] == (1, 2, 3)
    assert expected[1] == expected[3] == ((11, 12, 3) if server_binding else (11, 12, 13))
    assert expected[2] == ((21, 12, 23) if server_binding else (11, 12, 13))
    assert read(unified) == expected


@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_cursor_dumper_batch_state(pg_pair, server_binding):
    stock, unified, _ = pg_pair

    class Numbered(psycopg.adapt.Dumper):
        oid = 23
        count = 0

        def dump(self, obj):
            self.count += 1
            if obj < 0:
                raise ValueError("rejected input")
            return str(obj + self.count).encode()

    def write(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
            conn.ensure_connection()
            with conn.connection.cursor() as cur:
                cur.execute("CREATE TEMP TABLE numbered (value int)")
                cur.adapters.register_dumper(int, Numbered)
                insert = "INSERT INTO numbered VALUES (%s)"
                with pytest.raises(ValueError, match="rejected input"):
                    cur.execute(insert, (-1,))
                cur.executemany(insert + " RETURNING value", [(3,), (3,), (3,)], returning=True)
                values = [result.fetchone() for result in _results(cur)]
                with cur.copy("COPY numbered FROM STDIN") as copy:
                    copy.write_row((8,))
                with conn.connection.cursor() as observer:
                    observer.execute("SELECT value FROM numbered ORDER BY value")
                    return values, observer.fetchall()

    assert write(stock) == write(unified) == ([(4,), (5,), (6,)], [(4,), (5,), (6,), (9,)])


@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_cursor_dumper_rejection_rolls_back_native_batch(pg_pair, server_binding):
    _, alias, _ = pg_pair

    class Reject(psycopg.adapt.Dumper):
        def dump(self, value):
            if value == "stop":
                raise ValueError("rejected input")
            return value.encode()

    with closing(connections[alias].copy()) as conn:
        conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
        conn.ensure_connection()
        with conn.connection.cursor() as cur:
            cur.execute("CREATE TEMP TABLE rejected (value text)")
            cur.adapters.register_dumper(str, Reject)
            with pytest.raises(ValueError, match="rejected input"):
                cur.executemany("INSERT INTO rejected VALUES (%s)", [("first",), ("stop",)])
            cur.execute("SELECT * FROM rejected")
            assert cur.fetchall() == []


def test_pg_cursor_dumper_applies_to_named_fetch_count(pg_pair):
    stock, unified, _ = pg_pair

    class Extra(psycopg.adapt.Dumper):
        def dump(self, obj):
            return str(obj + 1).encode()

        def quote(self, obj):
            return self.dump(obj)

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.ensure_connection()
            with conn.create_cursor(name="fetch_count") as cur:
                conn.connection.adapters.register_dumper(int, Extra)
                cur.execute("SELECT generate_series(1, 4)")
                return cur.fetchmany(1), cur.fetchall()

    assert read(unified) == read(stock) == ([(1,), (2,)], [(3,), (4,)])


def test_pg_extension_array_adapters_keep_direct_reads(pg_pair):
    _, alias, _ = pg_pair
    conn = connections[alias]
    conn.ensure_connection()
    try:
        psycopg.types.TypeInfo("citext", 0, 800001).register(conn.connection)
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            rows = PtiRecord.objects.using(alias).filter(unit="box").values_list("unit", flat=True)
            assert list(rows) == ["box"]
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1
    finally:
        conn.close()


def test_pg_cursor_dumper_applies_to_direct_orm(pg_pair):
    _, alias, _ = pg_pair

    class Alias(psycopg.adapt.Dumper):
        def dump(self, value):
            return b"box" if value == "carton" else value.encode()

    conn = connections[alias]
    conn.ensure_connection()
    try:
        conn.connection.adapters.register_dumper(str, Alias)
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = PtiRecord.objects.using(alias).filter(unit="carton").values_list("unit", flat=True)
            assert list(rows) == ["box"]
            assert list(rows.iterator(chunk_size=1)) == ["box"]
    finally:
        conn.close()


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("named", [False, True])
def test_pg_cursors_keep_independent_text_loaders(pg_pair, threshold, named):
    stock, unified, _ = pg_pair

    class Tagged(psycopg.adapt.Loader):
        def load(self, data):
            return self.oid, bytes(data).decode()

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            conn.ensure_connection()
            db = conn.connection
            kwargs = {"name": "read_types", "withhold": True} if named else {}
            query = (
                "SELECT %s::int AS n, ARRAY[3, NULL] AS a, '2'::json AS j, "
                "date '2025-05-01' AS d, timestamptz '2025-01-02 00:00+00' AS t, "
                "interval '2 days' AS i, NULL::int AS missing"
            )

            def values(cur):
                cur.execute(query, (5,))
                return cur.fetchone()

            with db.cursor(**kwargs) as old:
                for name in ("int4", "json", "date", "timestamptz", "interval"):
                    db.adapters.register_loader(name, Tagged)
                before = values(old)
            with db.cursor(**kwargs) as inherited:
                after = values(inherited)
            with db.cursor(row_factory=psycopg.rows.dict_row, **kwargs) as local:
                local.adapters.register_loader(db.adapters.types["int4"].array_oid, Tagged)
                overridden = values(local)
            with db.cursor(**kwargs) as sibling:
                return before, after, overridden, values(sibling)

    expected = read(stock)
    assert expected[0][0] == 5
    assert expected[1][0] == (23, "5")
    assert expected[2]["a"] == (1007, "{3,NULL}")
    assert expected[3] == expected[1]
    assert read(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("named", [False, True])
def test_pg_cursor_can_change_a_loader_between_fetches(pg_pair, threshold, named):
    stock, unified, _ = pg_pair

    class Tag(psycopg.adapt.Loader):
        def load(self, data):
            return "value-" + bytes(data).decode()

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            conn.ensure_connection()
            db = conn.connection
            kwargs = {"name": "read_late", "withhold": True} if named else {}
            with db.cursor() as control:
                control.execute("CREATE TEMP SEQUENCE fetch_counter")
                with db.cursor(**kwargs) as cur:
                    cur.execute(
                        "SELECT i, nextval('fetch_counter') "
                        "FROM generate_series(1, %s) s(i)",
                        (3,),
                    )
                    first = cur.fetchone()
                    cur.adapters.register_loader("int4", Tag)
                    rest = cur.fetchall()
                control.execute("SELECT last_value FROM fetch_counter")
                return first, rest, control.fetchone()

    expected = ((1, 1), [("value-2", 2), ("value-3", 3)], (3,))
    assert read(unified) == expected
    if psycopg.__version__.startswith(("3.1.", "3.2.")):
        assert read(stock) == ((1, 1), [(2, 2), (3, 3)], (3,))
    else:
        assert read(stock) == expected


@pytest.mark.parametrize("custom", [True, False])
@pytest.mark.parametrize(
    ("zone", "value"),
    [("America/Chicago", datetime.datetime.max), ("Europe/Berlin", datetime.datetime.min)],
)
def test_pg_timestamptz_at_local_datetime_limits(pg_pair, custom, zone, value):
    from django.test.utils import override_settings

    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn, conn.cursor() as cur:
            if custom:
                cur.adapters.register_loader("int4", psycopg.types.string.TextLoader)
            cur.execute("SELECT %s::timestamptz, ARRAY[%s::timestamptz]", (value, value))
            return cur.fetchone()

    with override_settings(USE_TZ=False, TIME_ZONE=zone):
        assert read(unified) == read(stock) == (value, [value])


def test_pg_result_loaders_release_closed_connection(pg_pair):
    import gc
    import weakref

    _, unified, _ = pg_pair

    def read():
        with closing(connections[unified].copy()) as conn, conn.cursor() as cur:
            cur.adapters.register_loader("int4", psycopg.types.string.TextLoader)
            cur.execute("SELECT 1, CURRENT_DATE")
            assert cur.fetchone()[0] == "1"
            return weakref.ref(conn)

    ref = read()
    gc.collect()
    assert ref() is None


def test_pg_caller_can_load_an_out_of_range_date_as_text(pg_pair):
    stock, unified, _ = pg_pair

    def read(alias):
        with connections[alias].cursor() as cur:
            cur.execute("SELECT 'infinity'::date")
            cur.adapters.register_loader("date", psycopg.types.string.TextLoader)
            return cur.fetchone()

    assert read(unified) == ("infinity",)
    if psycopg.__version__.startswith(("3.1.", "3.2.")):
        with pytest.raises(DataError):
            read(stock)
    else:
        assert read(stock) == ("infinity",)


def test_pg_cursor_loaders_run_at_fetch_for_each_result(pg_pair):
    stock, unified, _ = pg_pair

    def read(alias):
        calls = []

        class Record(psycopg.adapt.Loader):
            def load(self, data):
                assert self.connection is conn.connection
                calls.append(int(data))
                return -int(data)

        with closing(connections[alias].copy()) as conn:
            conn.ensure_connection()
            with conn.connection.cursor() as cur:
                cur.adapters.register_loader("int4", Record)
                cur.executemany("SELECT %s::int, NULL::int", [(4,), (9,)], returning=True)
                assert not calls
                rows = [result.fetchall() for result in _results(cur)]
                return rows, calls

    assert read(unified) == read(stock) == ([[(-4, None)], [(-9, None)]], [4, 9])


def test_pg_connection_loaders_apply_to_direct_orm_reads(pg_pair):
    _, alias, uids = pg_pair

    class Upper(psycopg.adapt.Loader):
        def load(self, data):
            return bytes(data).decode().upper()

    conn = connections[alias]
    conn.ensure_connection()
    try:
        conn.connection.adapters.register_loader("varchar", Upper)
        with stochelo.patch_django(), stochelo.direct_driver():
            q = PtiRecord.objects.using(alias).filter(uid=uids[2]).values_list("unit", flat=True)
            assert list(q) == ["BOX"]
            assert list(q.iterator(chunk_size=1)) == ["BOX"]
    finally:
        conn.close()


@pytest.mark.parametrize("wrapper, kind", [(Json, "json"), (Jsonb, "jsonb")])
@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("method", ["single", "many", "named"])
def test_pg_json_byte_dumper(pg_pair, wrapper, kind, server_binding, method):
    import json

    def dump(value):
        return json.dumps({"label": value.upper()}, ensure_ascii=False).encode()

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
            conn.force_debug_cursor = True
            conn.ensure_connection()
            value = wrapper("l'été", dumps=dump)
            select = "SELECT pg_typeof(%s)::text, %s ->> 'label'"
            if method == "named":
                with conn.connection.cursor(name="json_values", withhold=True) as cur:
                    cur.execute(select, (value, value))
                    return cur.fetchall()
            with conn.cursor() as cur:
                if method == "many":
                    cur.execute("CREATE TEMP TABLE json_values (kind text, label text)")
                    cur.executemany("INSERT INTO json_values " + select, [(value, value)] * 2)
                    cur.execute("SELECT * FROM json_values")
                else:
                    cur.execute(select, (value, value))
                return cur.fetchall()

    stock, unified, _ = pg_pair
    expected = read(stock)
    assert expected == [(kind, "L'ÉTÉ")] * (2 if method == "many" else 1)
    assert read(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_json_uses_registered_loader(pg_pair, threshold):
    stock, _, _ = pg_pair
    alias = "pg_json_results"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold}
    _register_alias(alias, cfg)
    queries = (
        ("SELECT %s::json, %s::jsonb", (Json({"x": [True, None]}), Jsonb({"n": 1}))),
        ("SELECT json_build_object('x', 2), array_to_json(ARRAY[1, 2]), 'null'::json", None),
        ("""SELECT ARRAY[['"hi"'::json, 'false'::json], ['null'::json, NULL]]""", None),
        ("SELECT json_build_object('x', 2), ARRAY['1'::json, NULL], point(1, 2)", None),
    )
    try:
        with connections[stock].cursor() as sc, connections[alias].cursor() as uc:
            for query, params in queries:
                sc.execute(query, params)
                uc.execute(query, params)
                assert uc.fetchone() == sc.fetchone(), query
        with connections[alias].chunked_cursor() as cursor:
            cursor.execute("SELECT json_build_object('x', 1), ARRAY['true'::json, NULL]")
            assert cursor.fetchone() == ({"x": 1}, [True, None])

        class CustomLoader(psycopg.adapt.Loader):
            def load(self, data):
                return "custom-" + bytes(data).decode()

        conn = connections[alias]
        conn.close()
        conn.ensure_connection()
        conn.connection.adapters.register_loader("json", CustomLoader)
        for open_cursor in (conn.cursor, conn.chunked_cursor):
            with open_cursor() as cursor:
                cursor.execute("SELECT '2'::json, ARRAY['4'::json, NULL], 'false'::jsonb")
                assert cursor.fetchmany(1) == [("custom-2", ["custom-4", None], "false")]
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("direct", [False, True], ids=["cursor", "direct"])
@pytest.mark.parametrize(
    "field, valid, invalid",
    [
        ("unit", "ok", "x" * 65),
        ("small_code", 7, 32768),
        ("amount", Decimal("1.00"), Decimal("99999999999999.9999995")),
    ],
    ids=["text", "int", "decimal"],
)
def test_warm_update_checks_values_even_when_no_rows_match(pg_pair, direct, field, valid, invalid):
    stock, unified, _ = pg_pair

    def update(alias, value):
        if direct:
            return PtiRecord.objects.using(alias).filter(pk=-1).update(**{field: value})
        with connections[alias].cursor() as cursor:
            cursor.execute(
                f'UPDATE stochelo_pti_record SET "{field}" = %s WHERE id = %s',
                [value, -1],
            )
            return cursor.rowcount

    with pytest.raises(DataError):
        update(stock, invalid)

    with stochelo.patch_django(), stochelo.direct_driver():
        for _ in range(8):
            assert update(unified, valid) == 0
        records = PtiRecord.objects.using(unified)
        with transaction.atomic(using=unified):
            with pytest.raises(DataError), transaction.atomic(using=unified):
                records.update(active=False)
                update(unified, invalid)
            assert records.filter(active=True).count() == 2
            assert update(unified, valid) == 0


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("invalid", [32768, 2**80])
def test_server_bound_bulk_update_reports_first_batch_error(pg_pair, engine, invalid):
    from django.db import IntegrityError

    alias = "pti_ordered_bulk_update"
    cfg = _pg_cfg(engine)
    cfg["OPTIONS"] = {"server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = PtiRecord.objects.using(alias)
            first, second = rows.order_by("pk")[:2]
            original = first.uid
            first.uid = second.uid
            second.small_code = invalid
            with transaction.atomic(using=alias):
                rows.filter(pk=first.pk).update(active=False)
                with pytest.raises(IntegrityError) as failure:
                    rows.bulk_update([first, second], ["uid", "small_code"], batch_size=1)
                assert failure.value.__cause__.sqlstate == "23505"
                assert transaction.get_rollback(using=alias)
            assert rows.filter(pk=first.pk, uid=original, active=True).exists()
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "field,value",
    [("small_code", 32768), ("small_code", "-32769"), ("big_count", 2**63)],
)
@pytest.mark.parametrize("batch_size", [None, 1])
def test_server_bound_bulk_update_validates_inactive_values(pg_pair, use_async, field, value, batch_size):
    alias = "pti_bulk_server_binding"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"server_side_binding": True}
    _register_alias(alias, cfg)
    uid = pg_pair[2][0]
    error = type(integer_binding_error(pg_pair[0], PtiRecord._meta.get_field(field), value))

    async def run_async(rows, objects):
        async with stochelo.aatomic(using=alias):
            assert await rows.none().abulk_update(objects, [field], batch_size=batch_size) == 0
            await rows.filter(uid=uid).aupdate(active=False)
            with pytest.raises(error):
                await rows.abulk_update(objects, [field], batch_size=batch_size)

    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = PtiRecord.objects.using(alias)
            pk = rows.get(uid=uid).pk
            for keys in ((-1,), (pk, pk)):
                objects = [PtiRecord(pk=k, **{field: 1}) for k in keys]
                setattr(objects[-1], field, value)
                if use_async:
                    asyncio.run(run_async(rows, objects))
                else:
                    assert rows.none().bulk_update(objects, [field], batch_size=batch_size) == 0
                    with transaction.atomic(using=alias):
                        rows.filter(uid=uid).update(active=False)
                        with pytest.raises(error):
                            rows.bulk_update(objects, [field], batch_size=batch_size)
                assert rows.get(uid=uid).active
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "field,valid,invalid",
    [("unit", "ok", "é" * 65), ("amount", Decimal("1.50"), Decimal("99999999999999.9999995"))],
    ids=["text", "decimal"],
)
def test_warm_save_validates_assignments_when_no_row_matches(pg_pair, use_async, field, valid, invalid):
    stock, unified, _ = pg_pair
    missing = PtiRecord(pk=-1, **{field: invalid})
    with pytest.raises(DataError):
        missing.save(using=stock, update_fields=[field])

    async def run_async():
        with pytest.raises(DataError):
            async with stochelo.aatomic(using=unified):
                for _ in range(8):
                    async with stochelo.aatomic(using=unified):
                        with pytest.raises(PtiRecord.NotUpdated):
                            await missing.asave(using=unified, update_fields=[field])
                setattr(missing, field, invalid)
                await missing.asave(using=unified, update_fields=[field])

    setattr(missing, field, valid)
    with stochelo.patch_django(), stochelo.direct_driver():
        if use_async:
            asyncio.run(run_async())
        else:
            for _ in range(8):
                with pytest.raises(PtiRecord.NotUpdated):
                    missing.save(using=unified, update_fields=[field])
            setattr(missing, field, invalid)
            with pytest.raises(DataError):
                missing.save(using=unified, update_fields=[field])


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("method", ["create", "save", "get_or_create", "update_or_create", "update_existing"])
@pytest.mark.parametrize("invalid", [32768, "-32769"])
def test_server_bound_insert_uses_field_integer_width(pg_pair, engine, method, invalid):
    stock, _, uids = pg_pair
    uid = uids[0]
    alias = "pti_insert_width"
    cfg = _pg_cfg(engine)
    cfg["OPTIONS"] = {"server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        values = PtiRecord.objects.using(stock).values().get(uid=uid)
        values.pop("id")
        values.pop("uid")
        values["small_code"] = invalid
        expected = integer_binding_error(stock, models.SmallIntegerField(), invalid)
        with stochelo.patch_django(), stochelo.direct_driver():
            rows = PtiRecord.objects.using(alias)
            key = uid if method == "update_existing" else uuid.uuid4()
            with transaction.atomic(using=alias):
                with pytest.raises(type(expected)) as failure:
                    if method == "create":
                        rows.create(uid=key, **values)
                    elif method == "save":
                        PtiRecord(uid=key, **values).save(using=alias)
                    elif method == "get_or_create":
                        rows.get_or_create(uid=key, defaults=values)
                    else:
                        rows.update_or_create(uid=key, defaults=values)
                assert getattr(failure.value.__cause__, "sqlstate", None) is None
                assert transaction.get_rollback(using=alias) == (method in {"create", "save"})
            assert rows.filter(uid=key).exists() == (key == uid)
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("value", [2**15, 2**80])
def test_async_delete_binding_error_rolls_back_savepoint(pg_pair, monkeypatch, value):
    stock, alias, (uid, *_) = pg_pair
    monkeypatch.setitem(connections.databases[alias]["OPTIONS"], "server_side_binding", True)
    rows = PtiRecord.objects.using(alias)
    error = type(integer_binding_error(stock, models.SmallIntegerField(), value))
    callbacks = []

    async def delete():
        async with stochelo.aatomic(using=alias):
            transaction.on_commit(lambda: callbacks.append("outer"), using=alias)
            async with stochelo.aatomic(using=alias):
                await rows.filter(uid=uid).aupdate(active=False)
                transaction.on_commit(lambda: callbacks.append("inner"), using=alias)
                with pytest.raises(error) as rejected:
                    await rows.filter(small_code__in=[7, value]).adelete()
                with pytest.raises(transaction.TransactionManagementError) as blocked:
                    await rows.acount()
                assert blocked.value.__cause__ is rejected.value
            assert (await rows.aget(uid=uid)).active

    with stochelo.patch_django(), stochelo.direct_driver():
        asyncio.run(delete())
    assert callbacks == ["outer"]
    assert rows.get(uid=uid).active


def test_server_bound_updates_validate_only_written_integers(pg_pair):
    alias = "pti_server_int_update"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        error = type(integer_binding_error(pg_pair[0], models.SmallIntegerField(), 32768))
        with stochelo.patch_django(), stochelo.direct_driver():
            with connections[alias].cursor() as cursor:
                cursor.execute("SET plan_cache_mode = force_generic_plan")
            missing = PtiRecord(pk=-1, small_code=32768, unit="short")
            with pytest.raises(PtiRecord.NotUpdated):
                missing.save(using=alias, update_fields=["unit"])
            with pytest.raises(error):
                missing.save(using=alias, update_fields=["small_code"])
            with pytest.raises(error):
                PtiRecord.objects.using(alias).filter(pk=-1).update(small_code=32768)
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def test_pg_typed_prepare_where_in_case_any_limit_and_cache_separation(pg_pair):
    stock_alias, unified_alias, (u1, u2, _u3) = pg_pair

    with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
        queries = [
            ('SELECT id FROM "stochelo_pti_record" WHERE small_code = %s', (7,)),
            ('SELECT id FROM "stochelo_pti_record" WHERE big_count = %s', (12,)),
            ('SELECT id FROM "stochelo_pti_record" WHERE amount = %s', (0,)),
            ('SELECT id FROM "stochelo_pti_record" WHERE ratio = %s', (0,)),
            ('SELECT id FROM "stochelo_pti_record" ORDER BY id LIMIT %s OFFSET %s', (2, 1)),
            ("SELECT ARRAY_LENGTH(ARRAY['a','b','c'], %s)", (1,)),
            ("SELECT COALESCE(%s, 0)", (5,)),
            ('SELECT id FROM "stochelo_pti_record" WHERE big_count IN (%s, %s) ORDER BY id', (12, 100_000)),
            ("SELECT CASE WHEN %s THEN %s ELSE %s END", (False, None, u1)),
            ("SELECT CASE WHEN %s THEN %s ELSE %s END", (True, u2, None)),
            ("SELECT CASE WHEN %s THEN %s ELSE %s END", (True, 1, 100_000)),
            ('SELECT uid FROM "stochelo_pti_record" WHERE uid = ANY(%s) ORDER BY id', ([u1, u2],)),
            ('SELECT id FROM "stochelo_pti_record" WHERE big_count = ANY(%s) ORDER BY id', ([12, 100_000],)),
            ('SELECT unit FROM "stochelo_pti_record" WHERE unit = ANY(%s) ORDER BY id', (["box", "missing"],)),
            ('SELECT id FROM "stochelo_pti_record" WHERE big_count = ANY(%s)', ([],)),
        ]
        for sql, params in queries:
            sc.execute(sql, params)
            uc.execute(sql, params)
            assert uc.fetchall() == sc.fetchall(), (sql, params)

        # Consecutive execution of the exact same SQL with changing Python types must never collide
        same_sql = "SELECT %s"
        for val in (
            None,
            u1,
            1,
            100_000,
            9_000_000_000,
            2**80,
            "hello",
            Decimal("3.14"),
            [u1, u2],
            [1, 2],
            [1, 100_000],
            None,
        ):
            sc.execute(same_sql, (val,))
            uc.execute(same_sql, (val,))
            assert uc.fetchall() == sc.fetchall(), val

        # Raw (params=None) vs parameterized (params=()) cache isolation
        sc.execute("SELECT '100%%'")
        uc.execute("SELECT '100%%'")
        assert uc.fetchone() == sc.fetchone() == ("100%%",)
        uc.execute("SELECT 10 %% 3", ())
        assert uc.fetchone() == (1,)


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_float_strings_cannot_store_silent_overflow_or_underflow(pg_pair, threshold):
    alias = "pg_float_input"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold, "server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE float_input (x float4, y float8, z float8[])")
            for values in (
                ("1e50", None, None),
                ("1e-50", None, None),
                (None, "1e999", None),
                (None, "1e-999", None),
                (None, None, ["1e-999", None]),
            ):
                with pytest.raises(DataError) as exc:
                    cursor.execute("INSERT INTO float_input VALUES (%s, %s, %s)", values)
                assert exc.value.__cause__.sqlstate == "22003"
            cursor.execute(
                "INSERT INTO float_input VALUES (%s, %s, %s)",
                ("Infinity", "-Infinity", ["1.25", None]),
            )
            cursor.execute("SELECT * FROM float_input")
            assert cursor.fetchall() == [(float("inf"), float("-inf"), [1.25, None])]
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize(
    "code, rejection",
    [
        ("0A000", "RAISE EXCEPTION 'rejected write' USING ERRCODE = '0A000'"),
        ("26000", "RAISE EXCEPTION 'rejected write' USING ERRCODE = '26000'"),
        ("42P05", "RAISE EXCEPTION 'rejected write' USING ERRCODE = '42P05'"),
        ("42883", "RAISE EXCEPTION 'rejected write' USING ERRCODE = '42883'"),
        ("42883", "RAISE EXCEPTION 'no binary output function available' USING ERRCODE = '42883'"),
        ("42883", "PERFORM pg_temp.missing_function(n)"),
    ],
)
def test_pg_rejected_write_is_never_retried_as_a_stale_plan(pg_pair, threshold, code, rejection):
    alias = "pg_rejected_write"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold, "server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        for db in (pg_pair[0], alias):
            with connections[db].cursor() as cursor:
                cursor.execute("CREATE TEMP TABLE rejected_write (n int)")
                cursor.execute("CREATE TEMP SEQUENCE write_attempts")
                cursor.execute(
                    f"""
                    CREATE FUNCTION pg_temp.reject_first(n int) RETURNS int LANGUAGE plpgsql AS $$
                    BEGIN
                        IF nextval('pg_temp.write_attempts') = 1 THEN
                            {rejection};
                        END IF;
                        RETURN n;
                    END $$
                    """
                )
                with pytest.raises(DatabaseError) as exc:
                    cursor.execute("INSERT INTO rejected_write VALUES (pg_temp.reject_first(%s))", (7,))
                assert exc.value.__cause__.sqlstate == code
                cursor.execute("SELECT last_value, (SELECT count(*) FROM rejected_write) FROM write_attempts")
                assert cursor.fetchone() == (1, 0)
                cursor.execute("DROP FUNCTION pg_temp.reject_first(int)")
                cursor.execute("DROP SEQUENCE pg_temp.write_attempts")
                cursor.execute("DROP TABLE pg_temp.rejected_write")
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize(
    "query, params, extra",
    [
        ("SELECT * FROM plan_rows WHERE n = %s", (1,), ()),
        ("SELECT *, point(1,2) FROM plan_rows WHERE n = %s", (1,), ("(1,2)",)),
        ("SELECT *, point(1,2) FROM plan_rows WHERE n = 1", None, ("(1,2)",)),
    ],
)
def test_pg_recover_invalidated_prepared_statements(pg_pair, query, params, extra):
    alias = "pg_invalidated_statement"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": 0, "server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE plan_rows (n int)")
            cursor.execute("INSERT INTO plan_rows VALUES (1)")
            cursor.execute(
                """
                CREATE FUNCTION pg_temp.extend_table() RETURNS int LANGUAGE plpgsql AS $$
                BEGIN
                    ALTER TABLE plan_rows ADD COLUMN v int DEFAULT 2;
                    RETURN 1;
                END $$
                """
            )
            cursor.execute(
                """
                CREATE FUNCTION pg_temp.discard_statements() RETURNS int LANGUAGE plpgsql AS $$
                BEGIN
                    DEALLOCATE ALL;
                    RETURN 1;
                END $$
                """
            )
            cursor.execute(query, params)
            assert cursor.fetchall() == [(1, *extra)]
            cursor.execute("SELECT pg_temp.extend_table()")
            cursor.execute(query, params)
            assert cursor.fetchall() == [(1, 2, *extra)]
            cursor.execute("SELECT pg_temp.discard_statements()")
            cursor.execute(query, params)
            assert cursor.fetchall() == [(1, 2, *extra)]
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize("threshold", [0, None])
def test_direct_postgres_writes_keep_parameter_types_on_operator_errors(pg_pair, threshold):
    from stochelo import _native
    from stochelo.wire import resolve_pg_dsn

    stock, unified, _ = pg_pair
    dsn, error = resolve_pg_dsn(connections[unified].settings_dict)
    assert error is None and dsn
    records = PtiRecord.objects.using(stock).order_by("id").values_list("unit", flat=True)
    before = list(records)
    sql = "UPDATE stochelo_pti_record SET unit = lower(%s)"
    returning = sql + " RETURNING id"
    params = (7,)
    batch = [(sql, params, None)]

    def rejected(fn, *args):
        with pytest.raises(psycopg.errors.UndefinedFunction):
            fn(*args)
        assert list(records.all()) == before

    with closing(_native.RustPgSession(dsn, prepare_threshold=threshold)) as session:
        session.autocommit = True
        rejected(session.exec_write, sql, params)
        rejected(session.exec_write, returning, params, True)
        rejected(session.exec_write_returning, returning, params, b"\x02")
        rejected(session.exec_write_batch, batch)
        rejected(session.exec_write, "UPDATE stochelo_pti_record SET unit = %s || %s", (True, False))
    try:
        rejected(_native.async_wire_exec_write, dsn, sql, params, False, threshold)
        rejected(_native.async_wire_exec_write, dsn, returning, params, True, threshold)
        rejected(_native.async_wire_exec_write_returning, dsn, returning, params, b"\x02", threshold)
        rejected(_native.async_wire_exec_write_batch, dsn, batch, False, threshold)
        assert _native.async_wire_exec_write(
            dsn,
            "UPDATE stochelo_pti_record SET unit = unit WHERE lower(%s::text) = '7'",
            params,
            False,
            threshold,
        ) == (len(before), None)
        assert list(records.all()) == before
    finally:
        _native.async_wire_close_pools()


@pytest.mark.parametrize("threshold", [0, None])
def test_direct_reads_cannot_change_postgres_operators(pg_pair, threshold):
    from stochelo import _native
    from stochelo.wire import resolve_pg_dsn

    _, unified, _ = pg_pair
    dsn, error = resolve_pg_dsn(connections[unified].settings_dict)
    assert error is None and dsn
    try:
        with closing(_native.RustPgSession(dsn, prepare_threshold=threshold)) as session:
            session.autocommit = True

            def reads(sql, params):
                args = (sql, params, b"\x04", False)
                return [
                    session.exec_values_list(*args),
                    _native.wire_exec_values_list("postgresql", dsn, *args, threshold),
                    _native.async_wire_exec_values_list(dsn, *args, threshold),
                ]

            for expression, params in (
                ("lower(%s)", (7,)),
                ("%s || %s", (True, False)),
                ("%s || %s", (1, 2)),
                ("%s = %s", (True, 1)),
                ("true = %s", (1,)),
                ("%s %% %s", (0.1, 0.1)),
            ):
                assert reads(f"SELECT ({expression})::text", params) == [None] * 3

            sql = "SELECT t FROM (VALUES ('π'::text), ('7')) AS x(t) WHERE t = %s"
            assert reads(sql, (7,)) == [[("7",)]] * 3
            with pytest.raises(psycopg.errors.UndefinedFunction):
                session.dbapi_execute(sql, (7,))
            assert reads("SELECT lower(%s::text)", (7,)) == [[("7",)]] * 3
    finally:
        _native.async_wire_close_pools()
        _native.wire_close_connections()


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_client_binding_unknown_arguments(pg_pair, threshold):
    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["prepare_threshold"] = threshold
            conn.set_autocommit(False)
            try:
                with conn.cursor() as cur:
                    result = []
                    for arg in (None, "O'Brien", "100% 🍓"):
                        cur.execute(
                            "SELECT (%(v)s) IS NOT NULL, %(v)s IS NULL, pg_typeof(%(v)s)",
                            {"v": arg},
                        )
                        result.append(cur.fetchone())
                        cur.execute(
                            "SELECT concat(%s, 'x'), json_build_object('key', %s), count(%s)",
                            [arg, arg, arg],
                        )
                        result.append(cur.fetchone())
                    cur.execute("CREATE TEMP TABLE untyped_values (id serial, missing boolean)")
                    cur.executemany(
                        "INSERT INTO untyped_values (missing) SELECT %s IS NULL",
                        [(None,), ("text",), (1,)],
                    )
                    for rows in ([{"v": "x"}, {"v": None}], iter([{"v": None}])):
                        cur.executemany(
                            "INSERT INTO untyped_values (missing) SELECT %(v)s IS NULL", rows
                        )
                    cur.execute("SELECT missing FROM untyped_values ORDER BY id")
                    result.append(cur.fetchall())
                    return result
            finally:
                conn.rollback()

    expected = run(stock)
    assert expected[-1] == [(v,) for v in (True, False, False, False, True, True)]
    assert run(unified) == expected


@pytest.mark.parametrize("threshold", [0, None])
@pytest.mark.parametrize("server_binding", [False, True])
def test_pg_undefined_operators_cannot_turn_into_writes(pg_pair, threshold, server_binding):
    stock, unified, _ = pg_pair

    def run(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding, prepare_threshold=threshold
            )
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE operator_values (value text)")
                for expression, values in (
                    ("lower(%s)", [7]),
                    ("%s || %s", [True, False]),
                    ("concat_ws(%s, 'a', 'b')", [datetime.date(2026, 1, 1)]),
                ):
                    with pytest.raises(ProgrammingError) as exc:
                        cur.execute("INSERT INTO operator_values SELECT " + expression, values)
                    assert exc.value.__cause__.sqlstate == "42883"
                cur.execute("SELECT * FROM operator_values")
                assert cur.fetchall() == []
                cur.execute("INSERT INTO operator_values SELECT lower((%s)::text)", [7])
                cur.execute("SELECT * FROM operator_values")
                assert cur.fetchall() == [("7",)]
            with conn.chunked_cursor() as cur:
                with pytest.raises(ProgrammingError) as exc:
                    cur.execute("SELECT lower(%s)", [7])
                assert exc.value.__cause__.sqlstate == "42883"
            with conn.chunked_cursor() as cur:
                cur.execute("SELECT lower((%s)::text)", [7])
                assert cur.fetchall() == [("7",)]

    run(stock)
    run(unified)


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_assignment_type_errors_do_not_retry_with_untyped_values(pg_pair, threshold):
    alias = "pg_assignment_types"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold}
    _register_alias(alias, cfg)
    try:
        for db in (pg_pair[0], alias):
            with connections[db].cursor() as cursor:
                cursor.execute("CREATE TEMP TABLE assignment_types (n integer, b boolean, data bytea)")
                cursor.execute("INSERT INTO assignment_types VALUES (1, false, NULL)")
                for query, value in (
                    ("INSERT INTO assignment_types(n) VALUES (%s)", True),
                    ("INSERT INTO assignment_types(data) VALUES (%s)", 7),
                    ("UPDATE assignment_types SET b = %s", 1),
                ):
                    with pytest.raises(ProgrammingError) as exc:
                        cursor.execute(query, (value,))
                    assert exc.value.__cause__.sqlstate == "42804"
                cursor.execute("SELECT * FROM assignment_types")
                assert cursor.fetchall() == [(1, False, None)]
                cursor.execute("UPDATE assignment_types SET b = %s::integer::boolean", (1,))
                cursor.execute("SELECT b FROM assignment_types")
                assert cursor.fetchall() == [(True,)]
                cursor.execute("DROP TABLE assignment_types")
    finally:
        _unregister_alias(alias)


def test_pg_invalid_integer_string_reports_server_error(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            with pytest.raises(DataError) as exc:
                cursor.execute("SELECT %s::integer", ("invalid",))
            assert exc.value.__cause__.sqlstate == "22P02"


@pytest.mark.parametrize("server_binding", [False, True])
@pytest.mark.parametrize("method", ["execute", "list", "iterator"])
def test_pg_percent_sign_validation_precedes_writes(pg_pair, server_binding, method):
    stock, unified, _ = pg_pair

    def write(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"]["server_side_binding"] = server_binding
            conn.ensure_connection()
            with conn.connection.cursor() as cur:
                cur.execute("CREATE TEMP TABLE percent_rows (v text)")
                errors = []
                for value, params in (
                    ("'100%'", ()),
                    ("'word%off'", {}),
                    ("'missing %(value)s'", {}),
                    ("'literal %%s'", ()),
                    ("'literal %%(key)s'", {}),
                    ("%(key)s::text || %(key)s::text", {"key": 7}),
                    ("'ok' /* %s */", ("text",)),
                    ("%s::text", ("100%",)),
                ):
                    sql = "INSERT INTO percent_rows VALUES (" + value + ")"
                    try:
                        if method == "execute":
                            cur.execute(sql, params)
                        else:
                            rows = [params]
                            cur.executemany(sql, iter(rows) if method == "iterator" else rows)
                    except psycopg.Error as exc:
                        errors.append((value, type(exc), exc.sqlstate))
                cur.execute("SELECT v FROM percent_rows ORDER BY v")
                return errors, cur.fetchall()

    expected = write(stock)
    assert expected[1].count(("100%",)) == 1
    assert write(unified) == expected


@pytest.mark.parametrize("threshold", [None, 0])
@pytest.mark.parametrize("transactional", [False, True])
def test_pg_missing_positional_value_keeps_connection_usable(pg_pair, threshold, transactional):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=True, prepare_threshold=threshold
            )
            conn.ensure_connection()
            raw = conn.connection
            with raw.cursor() as cur:
                if transactional:
                    cur.execute("BEGIN")
                with pytest.raises(psycopg.Error) as error:
                    cur.execute("SELECT %s::int", {})
                state = raw.closed, raw.broken, raw.info.transaction_status
                if transactional:
                    cur.execute("ROLLBACK")
                cur.execute("SELECT 23")
                return type(error.value), error.value.sqlstate, state, cur.fetchone()

    assert read(unified) == read(stock)


def test_pg_quoted_percent_escapes_follow_parameter_mode(pg_pair):
    stock, unified, _ = pg_pair
    sql = """SELECT 'a''b %%s / %%%% / é' AS "cost%%" """
    with connections[stock].cursor() as sc, connections[unified].cursor() as uc:
        for params in (None, (), None, ()):
            sc.execute(sql, params)
            uc.execute(sql, params)
            assert uc.fetchone() == sc.fetchone()
            assert uc.description[0].name == sc.description[0].name

        sql = "SELECT '%%s', %s::text, 10 %% 3"
        for value in ("%%s", "100%"):
            sc.execute(sql, (value,))
            uc.execute(sql, (value,))
            assert uc.fetchone() == sc.fetchone() == ("%s", value, 1)


def test_pg_timestamp_array_values_follow_session_timezone(pg_pair):
    from django.test.utils import override_settings

    stock, unified, _ = pg_pair
    winter = datetime.datetime(2026, 1, 1, 0, 15)
    summer = winter.replace(month=7)
    arrays = (
        [str(winter), str(winter) + "+00", None],
        [[str(winter), None], [str(summer), str(summer) + "+02"]],
        [[winter], [summer]],
        ["2026-01-01 00:15:00.1234567"],
    )
    with override_settings(USE_TZ=False, TIME_ZONE="America/Chicago"):
        for alias in (stock, unified):
            connections[alias].close()
        try:
            with connections[stock].cursor() as sc, connections[unified].cursor() as uc:
                for values in arrays:
                    for sql in ("SELECT %s::timestamptz[]::text", "SELECT %s::timestamp[]::text"):
                        sc.execute(sql, (values,))
                        uc.execute(sql, (values,))
                        assert uc.fetchone() == sc.fetchone(), (sql, values)
                utc = winter.replace(tzinfo=datetime.timezone.utc)
                for values in ([winter, utc], [utc, winter]):
                    sc.execute("SELECT ARRAY[%s::timestamptz, %s::timestamptz]::text", values)
                    uc.execute("SELECT %s::timestamptz[]::text", (values,))
                    assert uc.fetchone() == sc.fetchone()
                for values, expected in (
                    ([winter, None], "timestamp without time zone[]"),
                    ([utc, None], "timestamp with time zone[]"),
                    ([[utc, None], [winter, None]], "timestamp with time zone[]"),
                ):
                    uc.execute("SELECT pg_typeof(%s)::text", (values,))
                    assert uc.fetchone() == (expected,)
                uc.execute(
                    "SELECT %s::timestamptz[]::text",
                    ([[utc, None], [winter, None]],),
                )
                sc.execute(
                    "SELECT ARRAY[[%s::timestamptz, NULL], [%s::timestamptz, NULL]]::text",
                    (utc, winter),
                )
                assert uc.fetchone() == sc.fetchone()
        finally:
            for alias in (stock, unified):
                connections[alias].close()


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_executemany_consumes_each_yielded_row_before_reuse(pg_pair, threshold):
    alias = "pg_streamed_rows"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold}
    _register_alias(alias, cfg)

    def rows(named):
        buffer = bytearray(1)
        row = {"n": 0, "data": buffer} if named else [0, buffer]
        for value in (1, 2, 3):
            row["n" if named else 0] = value
            buffer[0] = value
            yield row

    def interrupted():
        yield (4,)
        raise RuntimeError("input interrupted")

    try:
        for db in (pg_pair[0], alias):
            with connections[db].cursor() as cursor:
                cursor.execute("CREATE TEMP TABLE streamed_rows (n int, data bytea)")
                for named in (False, True):
                    params = "%(n)s, %(data)s" if named else "%s, %s"
                    cursor.executemany(f"INSERT INTO streamed_rows VALUES ({params})", rows(named))
                    assert cursor.rowcount == 3
                    cursor.execute("SELECT n, data FROM streamed_rows ORDER BY n")
                    assert cursor.fetchall() == [(n, bytes([n])) for n in (1, 2, 3)]
                    cursor.execute("TRUNCATE streamed_rows")
                if db == alias:
                    with pytest.raises(RuntimeError, match="input interrupted"):
                        cursor.executemany("INSERT INTO streamed_rows(n) VALUES (%s)", interrupted())
                    cursor.execute("SELECT n FROM streamed_rows")
                    assert cursor.fetchall() == []
                    assert connections[db].connection.autocommit
                cursor.execute("DROP TABLE streamed_rows")
    finally:
        _unregister_alias(alias)


def test_pg_executemany_preserves_mixed_parameter_types(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE mixed_batch (x float4, y float8, z integer)")
            for values in (
                [(1e50, None, None), ("2", None, None)],
                [(1e-50, None, None), ("2", None, None)],
                [(None, Decimal("1e-999"), None), (None, "2", None)],
                [(None, None, 2**31), (None, None, "2")],
            ):
                with pytest.raises(DataError) as exc:
                    cursor.executemany("INSERT INTO mixed_batch VALUES (%s, %s, %s)", values)
                assert exc.value.__cause__.sqlstate == "22003"
            cursor.execute("SELECT * FROM mixed_batch")
            assert cursor.fetchall() == []
            cursor.executemany(
                "INSERT INTO mixed_batch VALUES (%s, %s, %s)",
                [("1.25", 1, 1), (2.5, "2.5", 1.75), (None, None, None)],
            )
            assert cursor.rowcount == 3
            cursor.execute("SELECT * FROM mixed_batch ORDER BY z")
            assert cursor.fetchall() == [(1.25, 1.0, 1), (2.5, 2.5, 2), (None, None, None)]


@pytest.mark.parametrize("engine", ["django.db.backends.postgresql", "stochelo.backends.postgresql"])
@pytest.mark.parametrize("mode", ["plain", "explicit_pk", "ignore", "update"])
@pytest.mark.parametrize("value", [32768, "-32769"])
def test_server_bound_bulk_create_preserves_pending_work(pg_pair, engine, mode, value):
    alias = "pti_insert_binding"
    cfg = _pg_cfg(engine)
    cfg["OPTIONS"] = {"server_side_binding": True}
    _register_alias(alias, cfg)
    rows = PtiRecord.objects.using(alias)
    uid = uuid.uuid4()
    committed = []
    try:
        error = type(integer_binding_error(pg_pair[0], models.SmallIntegerField(), value))
        with stochelo.patch_django(), stochelo.direct_driver():
            pending, invalid = rows.order_by("pk")[:2]
            pending.pk = None
            pending.uid = uid
            invalid.pk = 900000 if mode == "explicit_pk" else None
            invalid.small_code = value
            options = {}
            if mode == "ignore":
                options = {"ignore_conflicts": True}
            elif mode == "update":
                options = {"update_conflicts": True, "unique_fields": ["uid"], "update_fields": ["small_code"]}
            with transaction.atomic(using=alias):
                pending.save(using=alias, force_insert=True)
                transaction.on_commit(lambda: committed.append(uid), using=alias)
                with pytest.raises(error) as failure:
                    rows.bulk_create([invalid], **options)
                assert getattr(failure.value.__cause__, "sqlstate", None) is None
                assert rows.filter(uid=uid).exists()
            assert committed == [uid]
            assert rows.filter(uid=uid).exists()
    finally:
        rows.filter(uid=uid).delete()
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_failed_autocommit_batch_rolls_back_earlier_writes(pg_pair, threshold):
    from django.db import IntegrityError
    from psycopg.pq import TransactionStatus

    alias = "pg_batch_tx"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold}
    _register_alias(alias, cfg)
    try:
        with connections[alias].cursor() as cursor:
            conn = connections[alias].connection
            cursor.execute("CREATE TEMP TABLE batch_tx (n integer PRIMARY KEY, items int[])")
            insert = "INSERT INTO batch_tx(n) VALUES (%s)"
            for statement, values in (
                (insert, [(1,), (2,), (1,)]),
                ("INSERT INTO batch_tx VALUES (%s, %s)", [(1, [1]), (2, [2]), (1, [3])]),
            ):
                with pytest.raises(IntegrityError) as exc:
                    cursor.executemany(statement, values)
                assert exc.value.__cause__.sqlstate == "23505"
                assert conn.autocommit
                assert conn.info.transaction_status == TransactionStatus.IDLE
                cursor.execute("SELECT n FROM batch_tx")
                assert cursor.fetchall() == []
                cursor.executemany(statement, values[:2])
                assert cursor.rowcount == 2
                assert conn.autocommit
                assert conn.info.transaction_status == TransactionStatus.IDLE
                cursor.execute("SELECT n FROM batch_tx ORDER BY n")
                assert cursor.fetchall() == [(1,), (2,)]
                cursor.execute("TRUNCATE batch_tx")

            cursor.execute("BEGIN")
            cursor.executemany(insert, [(1,), (2,)])
            assert conn.info.transaction_status == TransactionStatus.INTRANS
            cursor.execute("ROLLBACK")

            with transaction.atomic(using=alias):
                cursor.execute("INSERT INTO batch_tx(n) VALUES (9)")
                with pytest.raises(IntegrityError):
                    with transaction.atomic(using=alias):
                        cursor.executemany(insert, [(1,), (9,)])
                cursor.execute("SELECT n FROM batch_tx")
                assert cursor.fetchall() == [(9,)]
                cursor.executemany(insert, [(3,), (4,)])
                transaction.set_rollback(True, using=alias)
            cursor.execute("SELECT n FROM batch_tx")
            assert cursor.fetchall() == []
    finally:
        _unregister_alias(alias)


def test_pg_executemany_widened_oids(pg_pair):
    stock_alias, unified_alias, (u1, u2, _u3) = pg_pair

    with connections[stock_alias].cursor() as sc:
        sc.execute(
            'CREATE TABLE "stochelo_pti_execmany" '
            "(id serial PRIMARY KEY, val bigint, uid uuid NULL, note text)"
        )

    rows = [
        (1, None, "first"),
        (100_000, u1, "second"),
        (9_000_000_000, u2, "third"),
    ]
    with connections[unified_alias].cursor() as uc:
        uc.executemany(
            'INSERT INTO "stochelo_pti_execmany" (val, uid, note) VALUES (%s, %s, %s)',
            rows,
        )
        assert uc.rowcount == 3
        uc.executemany(
            'INSERT INTO "stochelo_pti_execmany" (val, uid, note) VALUES (%s, %s, %s)',
            [],
        )
        assert uc.rowcount == 0
        uc.execute('SELECT val, uid, note FROM "stochelo_pti_execmany" ORDER BY id')
        assert uc.fetchall() == rows


def test_pg_cursor_description_and_django_introspection_parity(pg_pair):
    stock_alias, unified_alias, _ = pg_pair

    def expected_metadata(field):
        if psycopg.__version__.startswith("3.1."):
            sizes = {"c_char5": 5, "c_bit8": 8, "c_varbit16": 16}
            if field.name in sizes:
                return field._replace(display_size=sizes[field.name])
            if field.name == "c_num10_m2":
                return field._replace(scale=-2)
        return field

    with connections[stock_alias].cursor() as sc:
        sc.execute(
            """
            CREATE TABLE "stochelo_pti_intro_types" (
                id serial PRIMARY KEY,
                c_bool boolean NOT NULL,
                c_int2 smallint,
                c_int4 integer,
                c_int8 bigint,
                c_float4 float4,
                c_float8 double precision,
                c_num numeric,
                c_num20_6 numeric(20, 6),
                c_num10_0 numeric(10, 0),
                c_num10_m2 numeric(10, -2),
                c_vc varchar,
                c_vc42 varchar(42),
                c_char5 char(5),
                c_text text,
                c_bytea bytea,
                c_uuid uuid,
                c_date date,
                c_time time,
                c_time3 time(3),
                c_timetz timetz,
                c_timetz4 timetz(4),
                c_ts timestamp,
                c_ts6 timestamp(6),
                c_tstz timestamptz,
                c_tstz6 timestamptz(6),
                c_tstz2 timestamptz(2),
                c_iv interval,
                c_iv3 interval(3),
                c_json json,
                c_jsonb jsonb,
                c_inet inet,
                c_cidr cidr,
                c_bit8 bit(8),
                c_varbit16 varbit(16),
                c_oid oid,
                c_name name
            )
            """
        )

    with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
        # Compare on empty table (0 rows must still populate exact Column metadata)
        sc.execute('SELECT * FROM "stochelo_pti_intro_types" LIMIT 1')
        uc.execute('SELECT * FROM "stochelo_pti_intro_types" LIMIT 1')
        assert uc.description is not None
        assert all(isinstance(col, Column) for col in uc.description)
        expected = [expected_metadata(Column(*c)) for c in sc.description]
        assert [tuple(c) for c in uc.description] == expected
        for u_col, s_col in zip(uc.description, expected, strict=True):
            assert u_col.name == s_col.name
            assert u_col.type_code == s_col.type_code
            assert u_col.display_size == s_col.display_size
            assert u_col.internal_size == s_col.internal_size
            assert u_col.precision == s_col.precision
            assert u_col.scale == s_col.scale
            assert u_col.null_ok == s_col.null_ok

        stock_field_info = connections[stock_alias].introspection.get_table_description(
            sc, "stochelo_pti_intro_types"
        )
        unified_field_info = connections[unified_alias].introspection.get_table_description(
            uc, "stochelo_pti_intro_types"
        )
        assert unified_field_info == [expected_metadata(field) for field in stock_field_info]

        # Also check Django introspection on the ORM model table
        stock_model_info = connections[stock_alias].introspection.get_table_description(
            sc, "stochelo_pti_record"
        )
        unified_model_info = connections[unified_alias].introspection.get_table_description(
            uc, "stochelo_pti_record"
        )
        assert unified_model_info == stock_model_info


def test_pg_noparam_select_cache_ddl_invalidation_and_direct_wire_writes(pg_pair):
    stock_alias, unified_alias, (u1, _u2, _u3) = pg_pair

    with connections[unified_alias].cursor() as uc:
        uc.execute('CREATE TABLE "stochelo_pti_ddl_cache" (id integer PRIMARY KEY, label varchar(16))')
        uc.execute("INSERT INTO \"stochelo_pti_ddl_cache\" VALUES (1, 'a')")
        for _ in range(3):
            uc.execute('SELECT * FROM "stochelo_pti_ddl_cache" ORDER BY id')
            assert uc.fetchall() == [(1, "a")]
            assert [c.name for c in uc.description] == ["id", "label"]
            assert uc.description[1].display_size == 16

        uc.execute('ALTER TABLE "stochelo_pti_ddl_cache" ADD COLUMN extra numeric(12, 3) DEFAULT 1.500')
        uc.execute('SELECT * FROM "stochelo_pti_ddl_cache" ORDER BY id')
        assert uc.fetchall() == [(1, "a", Decimal("1.500"))]
        assert [c.name for c in uc.description] == ["id", "label", "extra"]
        assert uc.description[2].precision == 12
        assert uc.description[2].scale == 3

    # Direct wire read + write + atomic + truncate cycle with zero wire fallbacks
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        new_uid = uuid.UUID("22222222-3333-4444-8555-666666666601")
        with transaction.atomic(using=unified_alias):
            rec = PtiRecord.objects.using(unified_alias).create(
                uid=new_uid,
                unit="ton-metric-verified",
                small_code=9,
                big_count=50_000,
                amount=Decimal("99.123456"),
                ratio=4.5,
                elapsed=datetime.timedelta(minutes=5),
                payload={"created": True},
                created_at=datetime.datetime(2026, 8, 1, 0, 0, tzinfo=datetime.timezone.utc),
                active=True,
            )
            fetched = PtiRecord.objects.using(unified_alias).get(uid=new_uid)
            assert fetched.pk == rec.pk
            assert fetched.uid == new_uid
            assert fetched.amount == Decimal("99.123456")
            assert fetched.elapsed == datetime.timedelta(minutes=5)
            PtiRecord.objects.using(unified_alias).filter(pk=rec.pk).update(
                unit="ton-updated",
                small_code=11,
            )
            updated = (
                PtiRecord.objects.using(unified_alias)
                .filter(uid=new_uid)
                .annotate(prefix=Substr("unit", 1, 3))
                .values_list("prefix", "small_code")
            )
            assert list(updated) == [("ton", 11)]
            PtiRecord.objects.using(unified_alias).filter(pk=rec.pk).delete()

        # Verify original row still readable via UUID filter
        got_u1 = PtiRecord.objects.using(unified_alias).get(uid=u1)
        assert got_u1.unit == "kilogram-metric-standard"
        wsnap = stochelo.get_wire_telemetry()
        assert wsnap.direct_wire_executions >= 4
        assert wsnap.direct_wire_fallbacks == 0, wsnap


@pytest.mark.parametrize("threshold", [0, None])
def test_pg_date_time_strings_use_server_parsing(pg_pair, threshold):
    stock, _, _ = pg_pair
    alias = "pg_temporal_strings"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold, "server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        with connections[stock].cursor() as sc, connections[alias].cursor() as uc:
            for query, value in (
                ("SELECT %s::date", "20250201"),
                ("SELECT %s::date", "2025-04-20 23:45:00"),
                ("SELECT %s::time", "12:35 PM"),
                ("SELECT %s::time", "01:23:45.1234567"),
                ("SELECT %s::date[]", [["20240229", None]]),
                ("SELECT %s::time[]", ["03:45 PM", "12:22:33.1234567", None]),
            ):
                sc.execute(query, (value,))
                uc.execute(query, (value,))
                assert uc.fetchone() == sc.fetchone(), (query, value)
            for query, value in (("SELECT %s::date", "2025-02-29"), ("SELECT %s::time", "25:00")):
                with pytest.raises(DataError) as exc:
                    uc.execute(query, (value,))
                assert exc.value.__cause__.sqlstate == "22008"
    finally:
        _unregister_alias(alias)


def test_pg_timestamp_strings_follow_session_timezone(pg_pair):
    from django.test.utils import override_settings

    stock, unified, _ = pg_pair
    with override_settings(USE_TZ=False, TIME_ZONE="America/Chicago"):
        for alias in (stock, unified):
            connections[alias].close()
        try:
            with connections[stock].cursor() as sc, connections[unified].cursor() as uc:
                for value in (
                    "2025-01-01 00:15:00",
                    "2025-07-01 00:15:00",
                    "2025-07-01 00:15:00+00",
                    "2025-07-01 00:15:00.1234567",
                ):
                    for sql in ("SELECT (%s::timestamptz)::timestamp", "SELECT %s::timestamp"):
                        sc.execute(sql, (value,))
                        uc.execute(sql, (value,))
                        assert uc.fetchone() == sc.fetchone(), (sql, value)
        finally:
            for alias in (stock, unified):
                connections[alias].close()


def test_pg_invalid_timestamp_strings_raise_data_error(pg_pair):
    from django.db import DataError

    _, unified, _ = pg_pair
    with connections[unified].cursor() as cursor:
        for value, sqlstate in (
            ("2026-06-1é 12:34:56", "22007"),
            ("2025-02-29 00:00:00", "22008"),
            ("2025-07-01 00:15:00+19", "22009"),
        ):
            with pytest.raises(DataError) as exc:
                cursor.execute("SELECT %s::timestamptz", (value,))
            assert exc.value.__cause__.sqlstate == sqlstate
        cursor.execute("SELECT 1")
        assert cursor.fetchone() == (1,)


@pytest.mark.parametrize("server_cursor", [False, True])
def test_pg_naive_results_follow_set_local(pg_pair, server_cursor):
    from django.test.utils import override_settings

    stock, unified, _ = pg_pair

    def read(alias):
        conn = connections[alias]
        with transaction.atomic(using=alias), conn.cursor() as control:
            results = []
            for zone in ("UTC", "America/Toronto", "Asia/Kathmandu"):
                control.execute("SELECT set_config('TimeZone', %s, true)", [zone])
                with conn.chunked_cursor() if server_cursor else conn.cursor() as cur:
                    cur.execute(
                        "SELECT t, ARRAY[t, NULL], tstzrange(t, NULL) "
                        "FROM (SELECT timestamptz '2026-01-15 17:00:00+00' AS t) AS times"
                    )
                    if not server_cursor:
                        control.execute("SET LOCAL TIME ZONE 'UTC'")
                    results.append(cur.fetchone())
            return results

    with override_settings(USE_TZ=False, TIME_ZONE="UTC"):
        for alias in (stock, unified):
            connections[alias].close()
        try:
            expected = read(stock)
            assert expected[1][0] == datetime.datetime(2026, 1, 15, 12)
            assert read(unified) == expected
        finally:
            for alias in (stock, unified):
                connections[alias].close()


def test_pg_delayed_fetch_keeps_result_datestyle(pg_pair):
    stock, unified, _ = pg_pair

    def read(alias):
        conn = connections[alias]
        with transaction.atomic(using=alias), conn.cursor() as cur, conn.cursor() as control:
            control.execute("SET LOCAL DateStyle TO 'SQL, DMY'")
            cur.execute("SELECT DATE '2026-09-03', ARRAY[DATE '2026-09-03']")
            control.execute("SET LOCAL DateStyle TO 'SQL, MDY'")
            return cur.fetchone()

    expected = read(stock)
    assert expected == (datetime.date(2026, 9, 3), [datetime.date(2026, 9, 3)])
    assert read(unified) == expected


def test_pg_naive_datetime_roundtrip_non_utc_session_timezone(pg_pair):
    stock_alias, unified_alias, _ = pg_pair
    from django.test.utils import override_settings

    naive_dt = datetime.datetime(2026, 6, 15, 9, 45, 30, 123456)
    with override_settings(USE_TZ=False, TIME_ZONE="America/Chicago"):
        for alias in (stock_alias, unified_alias):
            connections[alias].close()
        try:
            with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
                sc.execute("SELECT (%s::timestamp)::timestamptz", (naive_dt,))
                uc.execute("SELECT (%s::timestamp)::timestamptz", (naive_dt,))
                s_val = sc.fetchone()[0]
                u_val = uc.fetchone()[0]
                assert u_val == s_val == naive_dt
        finally:
            for alias in (stock_alias, unified_alias):
                connections[alias].close()


@pytest.mark.parametrize("threshold", [None, 2])
def test_pg_result_conversion_never_repeats_writes(pg_pair, threshold):
    alias = "pg_single_execution"
    cfg = _pg_cfg("stochelo.backends.postgresql")
    cfg["OPTIONS"] = {"prepare_threshold": threshold, "server_side_binding": True}
    _register_alias(alias, cfg)
    try:
        with connections[alias].cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE events (id serial, mark integer)")
            for i in range(1, 5):
                cursor.execute(
                    "WITH written AS (INSERT INTO events(mark) VALUES (%s) RETURNING id) "
                    "SELECT id, point(1, 2) AS location FROM written",
                    (i,),
                )
                assert cursor.fetchall() == [(i, "(1,2)")]
                assert cursor.description[1].type_code == 600
            cursor.execute("SELECT id, mark FROM events ORDER BY id")
            assert cursor.fetchall() == [(i, i) for i in range(1, 5)]
            cursor.execute(
                "SELECT nextval(pg_get_serial_sequence('events', 'id')), "
                "CASE WHEN i = 1 THEN point(i, 2) END, ARRAY[int4range(i, i+1)] "
                "FROM generate_series(1, 2) AS i ORDER BY i"
            )
            assert cursor.fetchall() == [
                (5, "(1,2)", [psycopg.types.range.Range(1, 2)]),
                (6, None, [psycopg.types.range.Range(2, 3)]),
            ]
            cursor.execute("INSERT INTO events(mark) VALUES (7) RETURNING id, point(3, 4)")
            assert cursor.fetchall() == [(7, "(3,4)")]
            cursor.execute(
                "SELECT ROW(point(3, 4), NULL, ARRAY[1]), "
                "ARRAY[[ROW(1, 'a'::text), NULL], [NULL, ROW(2, 'b'::text)]]"
            )
            assert cursor.fetchall() == [
                (("(3,4)", None, "{1}"), [[("1", "a"), None], [None, ("2", "b")]])
            ]
            if threshold is None:
                cursor.execute("SELECT count(*) FROM pg_prepared_statements")
                assert cursor.fetchone() == (0,)
    finally:
        _unregister_alias(alias)


@pytest.mark.parametrize(
    "server_binding, threshold, params",
    [
        (False, None, (1,)),
        (False, 0, ()),
        (True, None, ()),
        (True, 0, None),
        (True, 2, {}),
        (True, 2, None),
    ],
)
def test_pg_cursor_view_includes_only_active_portals(pg_pair, server_binding, threshold, params):
    stock, unified, _ = pg_pair

    def read(alias):
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"].update(
                server_side_binding=server_binding,
                prepare_threshold=threshold,
            )
            conn.ensure_connection()
            with conn.connection.cursor(name="visible", withhold=True) as held:
                held.execute("SELECT 1")
                with conn.connection.cursor() as cur:
                    condition = "%s" if params else "1"
                    query = (
                        "SELECT name FROM pg_catalog.PG_CURSORS "
                        f"WHERE {condition}::int = 1 ORDER BY name"
                    )
                    return [cur.execute(query, params).fetchall() for _ in range(4)]

    expected = read(stock)
    assert all(("visible",) in names for names in expected)
    assert read(unified) == expected


def test_pg_cursor_binds_and_loads_values_like_stock(pg_pair):
    stock_alias, unified_alias, _ = pg_pair
    queries = [
        ("SELECT %s::boolean, %s::inet", ("of", "192.0.2/24")),
        ("SELECT %s::uuid", ("{18d266ef-90ec-4442-ac5b-168b8769c74f}",)),
        ("SELECT ARRAY[1, 2]::bigint[] = %s::bigint[]", ([1, 2],)),
        ("SELECT %s || ARRAY['b']", (["a"],)),
        ("SELECT '%%', %s", ("%d",)),
        ("SELECT 1 + %s, count(*) FROM generate_series(1, 3) n GROUP BY 1 + %s", (1, 1)),
        ("SELECT DISTINCT n + %s FROM generate_series(1, 3) n ORDER BY n + %s", (1, 1)),
        ("SELECT ARRAY['10.0.0.1', '::1']::inet[]", None),
        ("SELECT ARRAY[int4range(1, 5)]", None),
        ("SELECT 0.44444445::float4, ARRAY[0.1]::float4[]", None),
        ("SELECT name FROM pg_cursors", None),
        (sql.SQL("SELECT {}").format(sql.Literal("composed")), None),
    ]
    with connections[stock_alias].cursor() as sc, connections[unified_alias].cursor() as uc:
        for query, params in queries:
            sc.execute(query, params)
            uc.execute(query, params)
            assert uc.fetchall() == sc.fetchall(), query


def test_pg_failed_statement_discards_unread_rows(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            for operation, query, params in (
                (cursor.execute, "SELECT 1 / %s", (0,)),
                (cursor.execute, "SELECT %s", ("a\x00b",)),
                (cursor.executemany, "SELECT 1 / %s", [(0,)]),
            ):
                cursor.execute("SELECT i AS previous FROM generate_series(1, 2) i")
                assert cursor.fetchone() == (1,)
                assert cursor.description[0].name == "previous"
                with pytest.raises(DataError):
                    operation(query, params)
                assert cursor.description is None
                assert cursor.rowcount in (-1, 0)
                for fetch in (cursor.fetchone, cursor.fetchmany, cursor.fetchall):
                    with pytest.raises(ProgrammingError, match="no result available"):
                        fetch()
                cursor.execute("SELECT 1 WHERE FALSE")
                assert cursor.fetchone() is None
                assert cursor.fetchall() == []
                cursor.execute("SELECT 3")
                assert cursor.fetchall() == [(3,)]


def test_pg_copy_discards_unread_rows(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            cursor.execute("SELECT 1 AS previous")
            with cursor.copy("COPY (SELECT 2) TO STDOUT") as copy:
                assert b"".join(copy) == b"2\n"
            with pytest.raises(ProgrammingError):
                cursor.fetchone()
            cursor.execute("SELECT 3")
            assert cursor.fetchone() == (3,)


def test_pg_cursor_rejects_nul_and_use_after_close(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            with pytest.raises(DataError, match="NUL"):
                cursor.execute("SELECT %s", ("a\x00b",))
        assert cursor.closed
        with pytest.raises(InterfaceError, match="the cursor is closed"):
            cursor.execute("SELECT 1")


def test_pg_cursor_copy_round_trips_like_stock(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            cursor.execute("CREATE TEMPORARY TABLE stochelo_copy (id integer, note text)")
            with cursor.copy("COPY stochelo_copy FROM STDIN") as copy:
                copy.write_row((1, "tab\there"))
            assert cursor.rowcount == 1
            with cursor.copy("COPY stochelo_copy FROM STDIN") as copy:
                copy.write("2\tplain\n")
            with cursor.copy("COPY stochelo_copy TO STDOUT") as copy:
                assert list(copy.rows()) == [("1", "tab\there"), ("2", "plain")]
            with cursor.copy("COPY stochelo_copy TO STDOUT") as copy:
                copy.set_types(["int4", "text"])
                assert copy.read_row() == (1, "tab\there")
                assert copy.read_row() == (2, "plain")
                assert copy.read_row() is None
            with pytest.raises(RuntimeError, match="stop"):
                with cursor.copy("COPY stochelo_copy FROM STDIN") as copy:
                    copy.write("3\tdiscarded\n")
                    raise RuntimeError("stop")
            cursor.execute("SELECT count(*) FROM stochelo_copy")
            assert cursor.fetchone() == (2,)
            cursor.execute("DROP TABLE stochelo_copy")


def test_pg_unrepresentable_temporal_results_raise_data_error(pg_pair):
    queries = (
        "SELECT 'infinity'::date",
        "SELECT '24:00:00'::time",
        "SELECT '24:00:00+03'::timetz",
        "SELECT '10000-01-01'::timestamp",
        "SELECT '-infinity'::timestamptz",
        "SELECT interval '1000000000 days'",
        "SELECT ARRAY['infinity'::date, NULL]",
        "SELECT ARRAY['24:00'::time]",
        "SELECT tsrange('2001-01-01', 'infinity')",
        "SELECT 'infinity'::date, point(1, 2)",
        "SELECT '24:00'::time, point(1, 2)",
        "SELECT ARRAY['-infinity'::timestamptz], point(1, 2)",
    )
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cursor:
            for query in queries:
                with pytest.raises(DataError):
                    cursor.execute(query)
                    cursor.fetchone()
            cursor.execute("SELECT '9999-12-31'::date, '23:59:59.999999'::time")
            assert cursor.fetchone() == (datetime.date.max, datetime.time.max)


@pytest.mark.parametrize("threshold", [None, 0])
@pytest.mark.parametrize(
    "expression, value, error",
    [("%s::text", -1, ProgrammingError), ("%s::smallint", -32768, DataError)],
)
def test_pg_negative_literal_cast_rejects_writes(pg_pair, threshold, expression, value, error):
    for alias in pg_pair[:2]:
        with closing(connections[alias].copy()) as conn:
            conn.settings_dict["OPTIONS"] = {"prepare_threshold": threshold}
            with conn.cursor() as cur:
                cur.execute("CREATE TEMP TABLE negative_literals (value text)")
                statement = f"INSERT INTO negative_literals SELECT ({expression})::text"
                with pytest.raises(error):
                    cur.execute(statement, [value])
                with pytest.raises(error):
                    cur.executemany(statement, [(1,), (value,)])
                cur.execute("SELECT value FROM negative_literals")
                assert cur.fetchall() == []


@pytest.mark.parametrize("value", [-0.0, Decimal("-0")])
def test_pg_negative_literal_cast_preserves_signed_zero(pg_pair, value):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cur:
            cur.execute("SELECT (%s::float8)::text", [value])
            assert cur.fetchone() == ("-0",)


def test_pg_negative_literal_double_negation_uses_wider_type(pg_pair):
    for alias in pg_pair[:2]:
        with connections[alias].cursor() as cur:
            cur.execute("SELECT -(%s), -(%s)", [-(2**31), -(2**63)])
            assert cur.fetchone() == (2**31, 2**63)


def test_pg_cursor_reads_timestamps_at_the_edge_of_the_python_range(pg_pair):
    unified = connections[pg_pair[1]]
    tz = datetime.timezone(datetime.timedelta(hours=-5))
    with unified.cursor() as cursor:
        for value in (datetime.datetime.max, datetime.datetime(1, 1, 1, 12)):
            aware = value.replace(tzinfo=tz)
            rows, _, _ = unified.connection._session.dbapi_execute(
                "SELECT %s::timestamptz", (aware.isoformat(),), use_tz=True, tz=tz
            )
            assert rows == [(aware,)]


def test_pg_bulk_create_rejects_over_long_strings_like_stock(pg_pair):
    def build_record(**overrides) -> PtiRecord:
        values = {
            "uid": uuid.uuid4(),
            "unit": "ok",
            "small_code": 1,
            "big_count": 1,
            "amount": Decimal("1.5"),
            "ratio": 0.5,
            "created_at": datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        }
        return PtiRecord(**{**values, **overrides})

    with stochelo.patch_django():
        for alias in pg_pair[:2]:
            manager = PtiRecord.objects.using(alias)
            before = manager.count()
            with pytest.raises(DataError, match="too long"):
                manager.bulk_create([build_record(), build_record(unit="x" * 65)])
            assert manager.count() == before


@pytest.mark.parametrize("month", [1, 7])
def test_tstzrange_naive_bounds_follow_session_timezone(pg_pair, month):
    from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
    from django.test.utils import override_settings

    stock, unified, _ = pg_pair
    start = datetime.datetime(2025, month, 1, 0, 15, 0, 123456)
    end = start + datetime.timedelta(hours=2)
    ranges = [
        DateTimeTZRange(start, end),
        DateTimeTZRange(None, end, "(]"),
        DateTimeTZRange(start, None),
        DateTimeTZRange(start.replace(tzinfo=datetime.timezone.utc), None),
    ]

    def bounds(alias):
        with connections[alias].cursor() as cursor:
            results = []
            for value in ranges:
                cursor.execute(
                    "SELECT lower(r)::timestamp, upper(r)::timestamp, lower_inc(r), upper_inc(r) "
                    "FROM (SELECT %s::tstzrange AS r) AS ranges",
                    (value,),
                )
                results.append(cursor.fetchone())
            return results

    with override_settings(USE_TZ=False, TIME_ZONE="America/Chicago"):
        for alias in (stock, unified):
            connections[alias].close()
        try:
            expected = bounds(stock)
            assert expected[0] == (start, end, True, False)
            assert bounds(unified) == expected
        finally:
            for alias in (stock, unified):
                connections[alias].close()
