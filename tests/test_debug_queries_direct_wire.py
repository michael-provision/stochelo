from contextlib import contextmanager
import datetime
from decimal import Decimal
import functools
import logging
import os
import re
import statistics
import time
from typing import Any, Iterator

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-debug-queries-direct-wire-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import DatabaseError, IntegrityError, connections, models, transaction
from django.db.backends.utils import CursorDebugWrapper, CursorWrapper
from django.db.models import Avg, Count, Sum
from django.db.transaction import TransactionManagementError
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext, override_settings
import pytest

import stochelo
from stochelo.wire import (
    DirectWireCursorWrapper,
    _is_debug_cursor_wrapper_instrumented,
)


class DbgCategory(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dbg_category"
        ordering = ["id"]


class DbgTag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dbg_tag"
        ordering = ["id"]


class DbgAuthor(models.Model):
    name = models.CharField(max_length=64)
    category = models.ForeignKey(
        DbgCategory, on_delete=models.SET_NULL, null=True, related_name="authors"
    )
    tags = models.ManyToManyField(DbgTag, related_name="authors")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dbg_author"
        ordering = ["id"]


class DbgProfile(models.Model):
    author = models.OneToOneField(DbgAuthor, on_delete=models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dbg_profile"
        ordering = ["id"]


class DbgArticle(models.Model):
    author = models.ForeignKey(DbgAuthor, on_delete=models.CASCADE, related_name="articles")
    title = models.CharField(max_length=96)
    code = models.CharField(max_length=48, unique=True)
    score = models.IntegerField(default=0)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("9.99"))
    active = models.BooleanField(default=True)
    published_on = models.DateField(null=True, default=None)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_dbg_article"
        ordering = ["id"]


DBG_MODELS = [DbgCategory, DbgTag, DbgAuthor, DbgProfile, DbgArticle]
DBG_TABLES_DROP_ORDER = [
    "stochelo_dbg_article",
    "stochelo_dbg_profile",
    "stochelo_dbg_author_tags",
    "stochelo_dbg_author",
    "stochelo_dbg_tag",
    "stochelo_dbg_category",
]
_TIME_RE = re.compile(r"^\d+\.\d{3}$")


def _register_db_alias(alias: str, cfg: dict[str, Any]) -> None:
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
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_db_alias(alias: str) -> None:
    try:
        if alias in connections.databases:
            conn = connections[alias]
            conn._close()
            conn.connection = None
    except Exception:
        pass
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)
    connections.databases.pop(alias, None)


def _pg_base_cfg(engine: str) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }
    if os.environ.get("PGUSER"):
        cfg["USER"] = os.environ["PGUSER"]
    if os.environ.get("PGPASSWORD"):
        cfg["PASSWORD"] = os.environ["PGPASSWORD"]
    return cfg


def _seed_dbg_data(alias: str) -> dict[str, Any]:
    c1 = DbgCategory.objects.using(alias).create(name="Systems", code="sys")
    c2 = DbgCategory.objects.using(alias).create(name="Databases", code="db")

    t1 = DbgTag.objects.using(alias).create(slug="rust", label="Rust")
    t2 = DbgTag.objects.using(alias).create(slug="postgres", label="PostgreSQL")
    t3 = DbgTag.objects.using(alias).create(slug="debug", label="Debug")

    a1 = DbgAuthor.objects.using(alias).create(name="Ada O'Brien", category=c1)
    a2 = DbgAuthor.objects.using(alias).create(name="Grace", category=c2)
    a1.tags.set([t1, t2])
    a2.tags.set([t2, t3])

    DbgProfile.objects.using(alias).create(author=a1, bio="Ada bio")
    DbgProfile.objects.using(alias).create(author=a2, bio="Grace bio")

    arts = [
        DbgArticle.objects.using(alias).create(
            author=a1,
            title="Wire O'Fast",
            code="dbg-art-1",
            score=80,
            price=Decimal("12.50"),
            active=True,
            published_on=datetime.date(2026, 7, 1),
        ),
        DbgArticle.objects.using(alias).create(
            author=a1,
            title="Low Score",
            code="dbg-art-2",
            score=25,
            price=Decimal("7.25"),
            active=True,
            published_on=datetime.date(2026, 7, 2),
        ),
        DbgArticle.objects.using(alias).create(
            author=a2,
            title="Archived",
            code="dbg-art-3",
            score=95,
            price=Decimal("19.00"),
            active=False,
            published_on=None,
        ),
        DbgArticle.objects.using(alias).create(
            author=a2,
            title="Logging",
            code="dbg-art-4",
            score=60,
            price=Decimal("15.00"),
            active=True,
            published_on=datetime.date(2026, 7, 4),
        ),
    ]
    return {"categories": [c1, c2], "tags": [t1, t2, t3], "authors": [a1, a2], "articles": arts}


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_dbg_wire") / "dbg_wire.sqlite3"
    std_alias = "dbg_sqlite_std"
    uni_alias = "dbg_sqlite_uni"
    _register_db_alias(std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)})
    _register_db_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)})
    conn = connections[uni_alias]
    with conn.schema_editor() as ed:
        for mdl in DBG_MODELS:
            ed.create_model(mdl)
    seeded = _seed_dbg_data(uni_alias)
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(uni_alias)
        _unregister_db_alias(std_alias)


@pytest.fixture(scope="module")
def pg_aliases():
    uni_alias = "dbg_pg_uni"
    std_alias = "dbg_pg_std"
    _register_db_alias(uni_alias, _pg_base_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            for tbl in DBG_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as ed:
        for mdl in DBG_MODELS:
            ed.create_model(mdl)
    seeded = _seed_dbg_data(uni_alias)
    _register_db_alias(std_alias, _pg_base_cfg("django.db.backends.postgresql"))
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in DBG_TABLES_DROP_ORDER:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        except Exception:
            pass
        _unregister_db_alias(std_alias)
        _unregister_db_alias(uni_alias)


@pytest.fixture(params=["sqlite", "postgresql"])
def backend_pair(request):
    if request.param == "sqlite":
        return ("sqlite", *request.getfixturevalue("sqlite_aliases"))
    return ("postgresql", *request.getfixturevalue("pg_aliases"))


def _is_tx_control_sql(sql: Any) -> bool:
    if not isinstance(sql, str):
        return False
    return sql.strip().upper().startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE", "ROLLBACK"))


@contextmanager
def _install_sentry_like_patch(
    spans: list[dict[str, Any]],
    *,
    events: list[str] | None = None,
    use_functools_wraps: bool = False,
) -> Iterator[None]:
    orig_execute = CursorWrapper.execute
    orig_executemany = CursorWrapper.executemany

    def _sentry_execute(self: Any, sql: Any, params: Any = None) -> Any:
        if events is not None:
            events.append(f"sentry_enter:{len(self.db.queries_log)}")
        err: BaseException | None = None
        try:
            return orig_execute(self, sql, params)
        except BaseException as exc:
            err = exc
            raise
        finally:
            spans.append(
                {
                    "sql": sql,
                    "params": params,
                    "db_vendor": self.db.vendor,
                    "db_alias": self.db.alias,
                    "is_cursor_wrapper": isinstance(self, CursorWrapper),
                    "is_cursor_debug_wrapper": isinstance(self, CursorDebugWrapper),
                    "is_direct_wire_wrapper": isinstance(self, DirectWireCursorWrapper),
                    "error": err,
                }
            )
            if events is not None:
                events.append(f"sentry_exit:{len(self.db.queries_log)}")

    def _sentry_executemany(self: Any, sql: Any, param_list: Any) -> Any:
        return orig_executemany(self, sql, param_list)

    if use_functools_wraps:
        _sentry_execute = functools.wraps(orig_execute)(_sentry_execute)
        _sentry_executemany = functools.wraps(orig_executemany)(_sentry_executemany)

    CursorWrapper.execute = _sentry_execute
    CursorWrapper.executemany = _sentry_executemany
    try:
        yield
    finally:
        CursorWrapper.execute = orig_execute
        CursorWrapper.executemany = orig_executemany


def _run_full_orm_surface(alias: str, seeded: dict[str, Any], prefix: str) -> dict[str, Any]:
    author = seeded["authors"][0]
    art0 = seeded["articles"][0]
    art1 = seeded["articles"][1]

    filtered = [
        a.code
        for a in DbgArticle.objects.using(alias)
        .filter(active=True, title__contains="O'Fast")
        .order_by("id")
    ]
    sr = [
        (a.code, a.author.name, a.author.category.code)
        for a in DbgArticle.objects.using(alias)
        .select_related("author", "author__category")
        .order_by("id")
    ]
    pf_authors = list(
        DbgAuthor.objects.using(alias)
        .prefetch_related("category", "profile", "articles", "tags")
        .order_by("id")
    )
    pf_summary = [
        (
            au.name,
            au.category.code if au.category else None,
            au.profile.bio,
            [a.code for a in au.articles.all()],
            [t.slug for t in au.tags.all()],
        )
        for au in pf_authors
    ]
    vals = list(
        DbgArticle.objects.using(alias)
        .filter(score__gte=60)
        .values("code", "author__name", "score")
        .order_by("id")
    )
    vlist_tuples = list(
        DbgArticle.objects.using(alias)
        .filter(active=True)
        .values_list("code", "score")
        .order_by("id")
    )
    vlist_flat = list(
        DbgArticle.objects.using(alias)
        .filter(active=True)
        .values_list("code", flat=True)
        .order_by("id")
    )
    got_pk = DbgArticle.objects.using(alias).get(pk=art0.pk).code
    got_code = DbgArticle.objects.using(alias).get(code="dbg-art-2").score
    first_art = DbgArticle.objects.using(alias).filter(active=True).order_by("score").first()
    cnt = DbgArticle.objects.using(alias).filter(active=True).count()
    ex = DbgArticle.objects.using(alias).filter(code="dbg-art-3").exists()
    agg = DbgArticle.objects.using(alias).aggregate(
        total=Sum("score"), avg=Avg("score"), n=Count("id")
    )
    in_bulk_keys = sorted(DbgArticle.objects.using(alias).in_bulk([art0.pk, art1.pk]).keys())

    created = DbgArticle.objects.using(alias).create(
        author=author,
        title="Created O'Item",
        code=f"{prefix}-c1",
        score=10,
        price=Decimal("5.50"),
        active=True,
        published_on=datetime.date(2026, 8, 1),
    )
    created.score = 15
    created.save(using=alias)
    created.title = "SavedUF"
    created.save(using=alias, update_fields=["title"])
    created.refresh_from_db(using=alias)
    refreshed = (created.score, created.title)

    updated_n = DbgArticle.objects.using(alias).filter(pk=created.pk).update(score=22)

    bulk_no_pk = DbgArticle.objects.using(alias).bulk_create(
        [
            DbgArticle(author=author, title="B1", code=f"{prefix}-b1", score=1),
            DbgArticle(author=author, title="B2", code=f"{prefix}-b2", score=2),
            DbgArticle(author=author, title="B3", code=f"{prefix}-b3", score=3),
        ]
    )
    assert all(obj.pk is not None for obj in bulk_no_pk)

    base_pk = max(obj.pk for obj in bulk_no_pk) + 5000
    bulk_with_pk = DbgArticle.objects.using(alias).bulk_create(
        [
            DbgArticle(id=base_pk, author=author, title="BP1", code=f"{prefix}-bp1", score=4),
            DbgArticle(id=base_pk + 1, author=author, title="BP2", code=f"{prefix}-bp2", score=5),
        ]
    )
    assert len(bulk_with_pk) == 2

    bulk_no_pk[0].score = 11
    bulk_no_pk[1].score = 22
    bu_n = DbgArticle.objects.using(alias).bulk_update(bulk_no_pk[:2], ["score"])

    del_single = created.delete(using=alias)[0]
    del_bulk = DbgArticle.objects.using(alias).filter(code__startswith=f"{prefix}-").delete()[0]

    temp_author = DbgAuthor.objects.using(alias).create(name=f"{prefix}-cas-au")
    DbgProfile.objects.using(alias).create(author=temp_author, bio="CasBio")
    DbgArticle.objects.using(alias).create(
        author=temp_author, title="CasArt", code=f"{prefix}-cas-art", score=7
    )
    cas_n, cas_map = DbgAuthor.objects.using(alias).filter(pk=temp_author.pk).delete()

    return {
        "filtered": filtered,
        "sr": sr,
        "pf_summary": pf_summary,
        "vals": vals,
        "vlist_tuples": vlist_tuples,
        "vlist_flat": vlist_flat,
        "got_pk": got_pk,
        "got_code": got_code,
        "first_code": first_art.code if first_art else None,
        "cnt": cnt,
        "ex": ex,
        "agg": agg,
        "in_bulk_keys": in_bulk_keys,
        "refreshed": refreshed,
        "updated_n": updated_n,
        "bu_n": bu_n,
        "del_single": del_single,
        "del_bulk": del_bulk,
        "cas_n": cas_n,
        "cas_map": cas_map,
    }


def test_capture_queries_and_assert_num_queries_full_orm_surface(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    conn_std = connections[std_alias]
    conn_uni = connections[uni_alias]

    with CaptureQueriesContext(conn_std) as stock_ctx:
        stock_out = _run_full_orm_surface(std_alias, seeded, "stock")

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(conn_uni) as wire_ctx:
            wire_out = _run_full_orm_surface(uni_alias, seeded, "wire")
        tsnap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert wire_out == stock_out, (vendor, wire_out, stock_out)
    stock_orm = [q for q in stock_ctx.captured_queries if not _is_tx_control_sql(q["sql"])]
    wire_orm = [q for q in wire_ctx.captured_queries if not _is_tx_control_sql(q["sql"])]
    assert len(wire_ctx.captured_queries) == len(stock_ctx.captured_queries), (
        vendor,
        len(wire_ctx.captured_queries),
        len(stock_ctx.captured_queries),
    )
    assert len(wire_orm) == len(stock_orm) >= 28, (vendor, len(wire_orm))
    for entry in wire_ctx.captured_queries:
        assert set(entry.keys()) == {"sql", "time"}
        assert isinstance(entry["sql"], str) and len(entry["sql"].strip()) > 0
        assert _TIME_RE.match(entry["time"]), entry

    assert any('AS "author__name"' in q["sql"] for q in wire_orm), vendor
    assert any("O''Item" in q["sql"] for q in wire_orm), vendor
    assert any("SELECT" in q["sql"].upper() for q in wire_orm)
    assert any("INSERT" in q["sql"].upper() for q in wire_orm)
    assert any("UPDATE" in q["sql"].upper() for q in wire_orm)
    assert any("DELETE" in q["sql"].upper() for q in wire_orm)

    assert wsnap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert wsnap.direct_wire_executions == len(wire_orm), (vendor, wsnap, len(wire_orm))
    assert tsnap.fallback_executions == 0, (vendor, tsnap)

    # Exercise Django TestCase.assertNumQueries directly on the unified backend
    tc = TransactionTestCase()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with tc.assertNumQueries(6, using=uni_alias):
            list(DbgArticle.objects.using(uni_alias).filter(active=True).order_by("id"))
            list(DbgArticle.objects.using(uni_alias).select_related("author").order_by("id"))
            DbgArticle.objects.using(uni_alias).get(pk=seeded["articles"][0].pk)
            DbgArticle.objects.using(uni_alias).count()
            DbgArticle.objects.using(uni_alias).filter(code="dbg-art-1").exists()
            DbgArticle.objects.using(uni_alias).aggregate(s=Sum("score"))
        wsnap_anq = stochelo.get_wire_telemetry()
    assert wsnap_anq.direct_wire_executions == 6, (vendor, wsnap_anq)
    assert wsnap_anq.direct_wire_fallbacks == 0, (vendor, wsnap_anq)


def test_debug_true_force_debug_cursor_logger_and_stock_backends(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    conn_uni = connections[uni_alias]
    conn_std = connections[std_alias]
    author = seeded["authors"][0]

    # 1. settings.DEBUG=True without force_debug_cursor
    with stochelo.patch_django(), stochelo.direct_driver():
        conn_uni.queries_log.clear()
        stochelo.reset_wire_telemetry()
        with override_settings(DEBUG=True):
            assert conn_uni.force_debug_cursor is False
            assert conn_uni.queries_logged is True
            rows = list(DbgArticle.objects.using(uni_alias).filter(active=True).order_by("id"))
            cnt = DbgArticle.objects.using(uni_alias).count()
            created = DbgArticle.objects.using(uni_alias).create(
                author=author, title="DbgTrue", code="dbg-true-1", score=5
            )
            DbgArticle.objects.using(uni_alias).filter(pk=created.pk).update(score=6)
            DbgArticle.objects.using(uni_alias).filter(pk=created.pk).delete()
            logged_queries = list(conn_uni.queries)
        wsnap = stochelo.get_wire_telemetry()

    assert len(rows) == 3 and cnt == 4
    orm_logged = [q for q in logged_queries if not _is_tx_control_sql(q["sql"])]
    assert len(orm_logged) == 5, (vendor, orm_logged)
    assert wsnap.direct_wire_executions == 5, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert wsnap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0

    # 2. force_debug_cursor=True with DEBUG=False + django.db.backends logger check
    log_records: list[logging.LogRecord] = []

    class _CaptureHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            log_records.append(record)

    db_logger = logging.getLogger("django.db.backends")
    prev_level = db_logger.level
    handler = _CaptureHandler(level=logging.DEBUG)
    db_logger.addHandler(handler)
    db_logger.setLevel(logging.DEBUG)
    try:
        conn_uni.queries_log.clear()
        stochelo.reset_wire_telemetry()
        with stochelo.patch_django(), stochelo.direct_driver():
            conn_uni.force_debug_cursor = True
            try:
                assert settings.DEBUG is False
                assert conn_uni.queries_logged is True
                _ = list(
                    DbgArticle.objects.using(uni_alias).filter(code="dbg-art-1").values("title")
                )
                _ = DbgArticle.objects.using(uni_alias).aggregate(s=Sum("score"))
            finally:
                conn_uni.force_debug_cursor = False
        wsnap_fdc = stochelo.get_wire_telemetry()
    finally:
        db_logger.removeHandler(handler)
        db_logger.setLevel(prev_level)

    assert len(conn_uni.queries_log) == 2
    assert wsnap_fdc.direct_wire_executions == 2
    assert wsnap_fdc.direct_wire_fallbacks == 0
    assert len(log_records) == 2, (vendor, log_records)
    for rec in log_records:
        assert getattr(rec, "alias", None) == uni_alias
        assert isinstance(getattr(rec, "sql", None), str) and "SELECT" in rec.sql.upper()
        assert isinstance(getattr(rec, "duration", None), float)

    # 3. Stock Django backend (django.db.backends.sqlite3 / postgresql) with direct_driver=True,
    #    including starting from a closed connection (conn.connection is None)
    conn_std.close()
    assert conn_std.connection is None
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(conn_std) as std_ctx:
            std_rows = list(
                DbgArticle.objects.using(std_alias).filter(active=True, score__gte=50).order_by("id")
            )
            std_cnt = DbgArticle.objects.using(std_alias).count()
            std_ex = DbgArticle.objects.using(std_alias).filter(code="dbg-art-1").exists()
            std_agg = DbgArticle.objects.using(std_alias).aggregate(total=Sum("score"))
        wsnap_std = stochelo.get_wire_telemetry()

    assert [r.code for r in std_rows] == ["dbg-art-1", "dbg-art-4"]
    assert std_cnt == 4 and std_ex is True and std_agg == {"total": 260}
    assert len(std_ctx.captured_queries) == 4
    assert all(
        isinstance(q["sql"], str) and "SELECT" in q["sql"].upper()
        for q in std_ctx.captured_queries
    )
    assert wsnap_std.direct_wire_executions == 4, (vendor, wsnap_std)
    assert wsnap_std.direct_wire_fallbacks == 0, (vendor, wsnap_std)
    assert wsnap_std.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0


def test_exception_and_broken_transaction_log_failed_queries(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    conn_std = connections[std_alias]
    conn_uni = connections[uni_alias]
    author = seeded["authors"][0]

    # Stock baseline for duplicate IntegrityError + subsequent broken-tx TransactionManagementError
    with CaptureQueriesContext(conn_std) as stock_ctx:
        with transaction.atomic(using=std_alias):
            with pytest.raises(IntegrityError):
                DbgArticle.objects.using(std_alias).create(
                    author=author, title="DupStock", code="dbg-art-1", score=1
                )
            with pytest.raises(TransactionManagementError):
                list(DbgArticle.objects.using(std_alias).all())
            transaction.set_rollback(True, using=std_alias)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(conn_uni) as wire_ctx:
            with transaction.atomic(using=uni_alias):
                with pytest.raises(IntegrityError):
                    DbgArticle.objects.using(uni_alias).create(
                        author=author, title="DupWire", code="dbg-art-1", score=1
                    )
                with pytest.raises(TransactionManagementError):
                    list(DbgArticle.objects.using(uni_alias).all())
                transaction.set_rollback(True, using=uni_alias)
        wsnap = stochelo.get_wire_telemetry()

    assert len(wire_ctx.captured_queries) == len(stock_ctx.captured_queries), (
        vendor,
        wire_ctx.captured_queries,
        stock_ctx.captured_queries,
    )
    wire_orm = [q for q in wire_ctx.captured_queries if not _is_tx_control_sql(q["sql"])]
    assert len(wire_orm) == 2, (vendor, wire_orm)
    assert "INSERT" in wire_orm[0]["sql"].upper() and "dbg-art-1" in wire_orm[0]["sql"]
    assert "SELECT" in wire_orm[1]["sql"].upper()
    assert wsnap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0

    # Invalid SQL via execute_wrapper logs failed query once
    def break_sql(execute, sql, params, many, context):
        return execute("SELECT * FROM nonexistent_stochelo_dbg_xyz", (), many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        with CaptureQueriesContext(conn_uni) as bad_ctx:
            with conn_uni.execute_wrapper(break_sql):
                with pytest.raises(DatabaseError):
                    list(DbgArticle.objects.using(uni_alias).all())
    assert len(bad_ctx.captured_queries) == 1, (vendor, bad_ctx.captured_queries)
    if vendor == "postgresql":
        assert "nonexistent_stochelo_dbg_xyz" in bad_ctx.captured_queries[0]["sql"]


def test_combined_debug_execute_wrappers_and_sentry_no_double_logging(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    conn_std = connections[std_alias]
    conn_uni = connections[uni_alias]
    author = seeded["authors"][0]
    comment_suffix = " /* traceparent=00-1234abcd-01 */"

    def _run_probe(alias: str, prefix: str) -> tuple[list[str], list[dict[str, Any]], list[str], list[dict[str, str]]]:
        conn = connections[alias]
        events: list[str] = []
        spans: list[dict[str, Any]] = []
        wrapper_sqls: list[str] = []

        def sqlcommenter(execute, sql, params, many, context):
            events.append(f"ew_enter:{len(conn.queries_log)}")
            mutated = f"{sql}{comment_suffix}"
            wrapper_sqls.append(mutated)
            try:
                return execute(mutated, params, many, context)
            finally:
                events.append(f"ew_exit:{len(conn.queries_log)}")

        conn.queries_log.clear()
        with override_settings(DEBUG=True):
            with _install_sentry_like_patch(spans, events=events, use_functools_wraps=True):
                with conn.execute_wrapper(sqlcommenter):
                    with CaptureQueriesContext(conn) as ctx:
                        rows = list(
                            DbgArticle.objects.using(alias).filter(active=True).order_by("id")
                        )
                        assert len(rows) == 3
                        assert DbgArticle.objects.using(alias).count() == 4
                        assert DbgArticle.objects.using(alias).filter(code="dbg-art-1").exists() is True
                        assert DbgArticle.objects.using(alias).aggregate(s=Sum("score")) == {"s": 260}
                        created = DbgArticle.objects.using(alias).create(
                            author=author, title="Comb", code=f"{prefix}-comb", score=33
                        )
                        DbgArticle.objects.using(alias).filter(pk=created.pk).update(score=44)
                        DbgArticle.objects.using(alias).filter(pk=created.pk).delete()
        return events, spans, wrapper_sqls, list(ctx.captured_queries)

    stock_events, stock_spans, stock_wrappers, stock_captured = _run_probe(std_alias, "st")

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_events, wire_spans, wire_wrappers, wire_captured = _run_probe(uni_alias, "wr")
        wsnap = stochelo.get_wire_telemetry()

    wire_orm_captured = [q for q in wire_captured if not _is_tx_control_sql(q["sql"])]
    stock_orm_captured = [q for q in stock_captured if not _is_tx_control_sql(q["sql"])]
    wire_orm_spans = [s for s in wire_spans if not _is_tx_control_sql(s["sql"])]
    wire_orm_wrappers = [s for s in wire_wrappers if not _is_tx_control_sql(s)]

    assert len(wire_orm_captured) == len(stock_orm_captured) == 7, (vendor, wire_orm_captured)
    assert len(wire_orm_spans) == 7, (vendor, wire_orm_spans)
    assert len(wire_orm_wrappers) == 7, (vendor, wire_orm_wrappers)
    assert all(s["is_cursor_wrapper"] and s["is_cursor_debug_wrapper"] for s in wire_orm_spans)
    assert all(s["is_direct_wire_wrapper"] for s in wire_orm_spans)
    assert wire_events == stock_events, (vendor, wire_events, stock_events)
    if vendor == "postgresql":
        assert all(comment_suffix.strip() in q["sql"] for q in wire_orm_captured), wire_orm_captured
    assert wsnap.direct_wire_executions == 7, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert wsnap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0

    # Dict-param fallback under DEBUG=True + Sentry + execute_wrapper: zero double-log, zero double-span
    fb_spans: list[dict[str, Any]] = []
    fb_wrappers: list[str] = []

    def dict_param_mutator(execute, sql, params, many, context):
        fb_wrappers.append(sql)
        mutated_sql = (
            'SELECT "stochelo_dbg_article"."code" FROM "stochelo_dbg_article" '
            'WHERE "stochelo_dbg_article"."code" = %(code)s'
        )
        return execute(mutated_sql, {"code": "dbg-art-1"}, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with override_settings(DEBUG=True):
            with _install_sentry_like_patch(fb_spans):
                with conn_uni.execute_wrapper(dict_param_mutator):
                    with CaptureQueriesContext(conn_uni) as fb_ctx:
                        codes = list(
                            DbgArticle.objects.using(uni_alias).values_list("code", flat=True)
                        )
        wsnap_fb = stochelo.get_wire_telemetry()

    assert codes == ["dbg-art-1"]
    assert len(fb_ctx.captured_queries) == 1, (vendor, fb_ctx.captured_queries)
    assert len(fb_spans) == 1, (vendor, fb_spans)
    assert len(fb_wrappers) == 1, (vendor, fb_wrappers)
    assert wsnap_fb.direct_wire_fallbacks == 1


def test_cursor_debug_wrapper_patch_and_make_debug_cursor_override(backend_pair):
    vendor, _std_alias, uni_alias, _seeded = backend_pair
    conn = connections[uni_alias]

    # 1. Monkey-patching CursorDebugWrapper.execute is detected and invoked on direct wire
    assert _is_debug_cursor_wrapper_instrumented(conn) is False
    orig_dbg_exec = CursorDebugWrapper.execute
    dbg_hits: list[str] = []

    def patched_dbg_execute(self, sql, params=None):
        dbg_hits.append(str(sql))
        return orig_dbg_exec(self, sql, params)

    CursorDebugWrapper.execute = patched_dbg_execute
    try:
        assert _is_debug_cursor_wrapper_instrumented(conn) is True
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with CaptureQueriesContext(conn) as ctx:
                rows = list(DbgArticle.objects.using(uni_alias).filter(active=True).order_by("id"))
                cnt = DbgArticle.objects.using(uni_alias).count()
            wsnap = stochelo.get_wire_telemetry()
        assert len(rows) == 3 and cnt == 4
        assert len(dbg_hits) == 2, (vendor, dbg_hits)
        assert len(ctx.captured_queries) == 2, (vendor, ctx.captured_queries)
        assert wsnap.direct_wire_executions == 2, (vendor, wsnap)
        assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    finally:
        CursorDebugWrapper.execute = orig_dbg_exec
    assert _is_debug_cursor_wrapper_instrumented(conn) is False

    # 2. Monkey-patching CursorDebugWrapper.debug_sql is detected and invoked on direct wire
    orig_debug_sql = CursorDebugWrapper.debug_sql
    dsql_hits: list[str] = []

    @contextmanager
    def patched_debug_sql(self, sql=None, params=None, use_last_executed_query=False, many=False):
        dsql_hits.append(str(sql))
        with orig_debug_sql(
            self, sql=sql, params=params, use_last_executed_query=use_last_executed_query, many=many
        ):
            yield

    CursorDebugWrapper.debug_sql = patched_debug_sql
    try:
        assert _is_debug_cursor_wrapper_instrumented(conn) is True
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with CaptureQueriesContext(conn) as ctx:
                assert DbgArticle.objects.using(uni_alias).count() == 4
            wsnap_ds = stochelo.get_wire_telemetry()
        assert len(dsql_hits) == 1
        assert len(ctx.captured_queries) == 1
        assert wsnap_ds.direct_wire_executions == 1
        assert wsnap_ds.direct_wire_fallbacks == 0
    finally:
        CursorDebugWrapper.debug_sql = orig_debug_sql
    assert _is_debug_cursor_wrapper_instrumented(conn) is False

    # 3. Custom conn.make_debug_cursor override defers direct wire safely
    custom_factory_hits: list[int] = []
    orig_bound_mdc = conn.make_debug_cursor

    def custom_make_debug_cursor(cursor):
        custom_factory_hits.append(1)
        return orig_bound_mdc(cursor)

    conn.make_debug_cursor = custom_make_debug_cursor
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with CaptureQueriesContext(conn) as ctx:
                assert DbgArticle.objects.using(uni_alias).count() == 4
                assert len(list(DbgArticle.objects.using(uni_alias).all())) == 4
            wsnap_ov = stochelo.get_wire_telemetry()
        assert len(ctx.captured_queries) == 2
        assert len(custom_factory_hits) == 2
        assert wsnap_ov.direct_wire_executions == 0
        assert wsnap_ov.fallback_reasons.get("debug_cursor_overridden") == 2
    finally:
        del conn.__dict__["make_debug_cursor"]

    # 4. Bounded queries_log deque maxlen and unlogged fast path check
    from collections import deque

    orig_log = conn.queries_log
    conn.queries_log = deque(maxlen=3)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with override_settings(DEBUG=True):
                for _ in range(5):
                    assert DbgArticle.objects.using(uni_alias).count() == 4
            wsnap_dq = stochelo.get_wire_telemetry()
        assert len(conn.queries_log) == 3
        assert wsnap_dq.direct_wire_executions == 5
        assert wsnap_dq.direct_wire_fallbacks == 0
    finally:
        conn.queries_log = orig_log

    # 5. Unlogged DEBUG=False fast path keeps queries_log empty and uses direct wire
    conn.queries_log.clear()
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        assert conn.queries_logged is False
        assert DbgArticle.objects.using(uni_alias).count() == 4
        assert len(list(DbgArticle.objects.using(uni_alias).filter(active=True))) == 3
        wsnap_unlogged = stochelo.get_wire_telemetry()
    assert len(conn.queries_log) == 0
    assert wsnap_unlogged.direct_wire_executions == 2
    assert wsnap_unlogged.direct_wire_fallbacks == 0

    # 6. PostgreSQL queued savepoint flushes cleanly on direct wire under CaptureQueriesContext
    if vendor == "postgresql":
        session = conn._stochelo_rust_session
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with transaction.atomic(using=uni_alias):
                with pytest.raises(RuntimeError):
                    with transaction.atomic(using=uni_alias):
                        assert session.pending_savepoint_count == 1
                        with CaptureQueriesContext(conn) as sp_ctx:
                            DbgArticle.objects.using(uni_alias).count()
                        assert len(sp_ctx.captured_queries) == 1
                        assert session.pending_savepoint_count == 0
                        raise RuntimeError("rollback inner")
            wsnap_sp = stochelo.get_wire_telemetry()
        assert wsnap_sp.direct_wire_executions == 1
        assert wsnap_sp.direct_wire_fallbacks == 0


def test_debug_true_mixed_workload_benchmark(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    art0 = seeded["articles"][0]
    author = seeded["authors"][0]
    iterations = 60 if vendor == "postgresql" else 120

    def _bench(alias: str, tag: str, rounds: int = 3) -> tuple[float, int]:
        conn = connections[alias]
        samples: list[float] = []
        last_q_count = 0
        with override_settings(DEBUG=True):
            for r in range(rounds):
                conn.queries_log.clear()
                t0 = time.perf_counter()
                for i in range(iterations):
                    list(DbgArticle.objects.using(alias).filter(active=True).order_by("id"))
                    list(
                        DbgArticle.objects.using(alias)
                        .select_related("author")
                        .filter(active=True)
                        .order_by("id")
                    )
                    list(
                        DbgArticle.objects.using(alias)
                        .filter(score__gte=50)
                        .values("code", "author__name")
                        .order_by("id")
                    )
                    DbgArticle.objects.using(alias).get(pk=art0.pk)
                    DbgArticle.objects.using(alias).count()
                    DbgArticle.objects.using(alias).aggregate(total=Sum("score"))
                    obj = DbgArticle.objects.using(alias).create(
                        author=author,
                        title="Bench",
                        code=f"bench-{tag}-{r}-{i}",
                        score=i,
                    )
                    DbgArticle.objects.using(alias).filter(pk=obj.pk).update(score=i + 1)
                    DbgArticle.objects.using(alias).filter(pk=obj.pk).delete()
                samples.append(time.perf_counter() - t0)
                last_q_count = len(
                    [q for q in conn.queries_log if not _is_tx_control_sql(q["sql"])]
                )
        return statistics.median(samples), last_q_count

    stock_sec, stock_q = _bench(std_alias, "std")

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_sec, wire_q = _bench(uni_alias, "uni")
        wsnap = stochelo.get_wire_telemetry()

    speedup = stock_sec / wire_sec if wire_sec > 0 else 0.0
    print(
        f"\n[DEBUG=True mixed ORM benchmark - {vendor}] "
        f"stock={stock_sec * 1000:.2f}ms, stochelo_wire={wire_sec * 1000:.2f}ms, "
        f"speedup={speedup:.2f}x (queries_per_round={wire_q}, "
        f"wire_execs={wsnap.direct_wire_executions}, "
        f"wire_fallbacks={wsnap.direct_wire_fallbacks})"
    )
    assert wire_q == stock_q == iterations * 9
    assert wsnap.direct_wire_executions == iterations * 9 * 3
    assert wsnap.direct_wire_fallbacks == 0
    assert wsnap.fallback_reasons.get("debug_cursor_or_queries_logged", 0) == 0
