from contextlib import contextmanager
from decimal import Decimal
import functools
import os
import statistics
import subprocess
import sys
import time
from typing import Any, Iterator

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-apm-observability-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import (
    DatabaseError,
    IntegrityError,
    connections,
    models,
    transaction,
)
from django.db.backends.utils import CursorWrapper
from django.db.models import Avg, Count, Sum
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.wire import (
    DirectWireCursorWrapper,
    _is_cursor_wrapper_instrumented,
    can_pipeline_pg_batch,
)


class W22Category(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_category"
        ordering = ["id"]


class W22Tag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_tag"
        ordering = ["id"]


class W22Author(models.Model):
    name = models.CharField(max_length=64)
    category = models.ForeignKey(
        W22Category, on_delete=models.SET_NULL, null=True, related_name="authors"
    )
    tags = models.ManyToManyField(W22Tag, related_name="authors")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_author"
        ordering = ["id"]


class W22Profile(models.Model):
    author = models.OneToOneField(W22Author, on_delete=models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_profile"
        ordering = ["id"]


class W22Article(models.Model):
    author = models.ForeignKey(W22Author, on_delete=models.CASCADE, related_name="articles")
    title = models.CharField(max_length=96)
    code = models.CharField(max_length=48, unique=True)
    score = models.IntegerField(default=0)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("9.99"))
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w22_article"
        ordering = ["id"]


W22_MODELS = [W22Category, W22Tag, W22Author, W22Profile, W22Article]
W22_TABLES_DROP_ORDER = [
    "stochelo_w22_article",
    "stochelo_w22_profile",
    "stochelo_w22_author_tags",
    "stochelo_w22_author",
    "stochelo_w22_tag",
    "stochelo_w22_category",
]


class ApmBlockedError(RuntimeError):
    pass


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


def _seed_w22_data(alias: str) -> dict[str, Any]:
    c1 = W22Category.objects.using(alias).create(name="Systems", code="sys")
    c2 = W22Category.objects.using(alias).create(name="Databases", code="db")

    t1 = W22Tag.objects.using(alias).create(slug="rust", label="Rust")
    t2 = W22Tag.objects.using(alias).create(slug="postgres", label="PostgreSQL")
    t3 = W22Tag.objects.using(alias).create(slug="tracing", label="Tracing")

    a1 = W22Author.objects.using(alias).create(name="Ada", category=c1)
    a2 = W22Author.objects.using(alias).create(name="Grace", category=c2)
    a1.tags.set([t1, t2])
    a2.tags.set([t2, t3])

    W22Profile.objects.using(alias).create(author=a1, bio="Ada bio")
    W22Profile.objects.using(alias).create(author=a2, bio="Grace bio")

    arts = [
        W22Article.objects.using(alias).create(
            author=a1, title="Wire Fast", code="art-1", score=80, price=Decimal("12.50"), active=True
        ),
        W22Article.objects.using(alias).create(
            author=a1, title="Low Score", code="art-2", score=25, price=Decimal("7.25"), active=True
        ),
        W22Article.objects.using(alias).create(
            author=a2, title="Archived", code="art-3", score=95, price=Decimal("19.00"), active=False
        ),
        W22Article.objects.using(alias).create(
            author=a2, title="Tracing", code="art-4", score=60, price=Decimal("15.00"), active=True
        ),
    ]
    return {"categories": [c1, c2], "tags": [t1, t2, t3], "authors": [a1, a2], "articles": arts}


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w22") / "w22_apm.sqlite3"
    std_alias = "w22_sqlite_std"
    uni_alias = "w22_sqlite_uni"
    _register_db_alias(std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)})
    _register_db_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)})
    conn = connections[uni_alias]
    with conn.schema_editor() as ed:
        for mdl in W22_MODELS:
            ed.create_model(mdl)
    seeded = _seed_w22_data(uni_alias)
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(uni_alias)
        _unregister_db_alias(std_alias)


@pytest.fixture(scope="module")
def pg_aliases():
    uni_alias = "w22_pg_uni"
    std_alias = "w22_pg_std"
    _register_db_alias(uni_alias, _pg_base_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            for tbl in W22_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as ed:
        for mdl in W22_MODELS:
            ed.create_model(mdl)
    seeded = _seed_w22_data(uni_alias)
    _register_db_alias(std_alias, _pg_base_cfg("django.db.backends.postgresql"))
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in W22_TABLES_DROP_ORDER:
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
    breadcrumbs: list[dict[str, Any]] | None = None,
    *,
    use_functools_wraps: bool = False,
    events: list[str] | None = None,
    tag: str = "sentry",
) -> Iterator[None]:
    orig_execute = CursorWrapper.execute
    orig_executemany = CursorWrapper.executemany

    def _sentry_execute(self: Any, sql: Any, params: Any = None) -> Any:
        if events is not None:
            events.append(f"enter:{tag}")
        t0 = time.perf_counter_ns()
        err: BaseException | None = None
        try:
            return orig_execute(self, sql, params)
        except BaseException as exc:
            err = exc
            raise
        finally:
            duration_ns = time.perf_counter_ns() - t0
            span = {
                "op": "db",
                "sql": sql,
                "params": params,
                "db_vendor": self.db.vendor,
                "db_alias": self.db.alias,
                "db_name": self.db.settings_dict.get("NAME"),
                "duration_ns": duration_ns,
                "rowcount": getattr(self, "rowcount", None),
                "last_query": getattr(self, "last_query", None),
                "is_cursor_wrapper": isinstance(self, CursorWrapper),
                "is_direct_wire_wrapper": isinstance(self, DirectWireCursorWrapper),
                "many": False,
                "error": err,
            }
            spans.append(span)
            if breadcrumbs is not None:
                breadcrumbs.append(
                    {
                        "category": "query",
                        "message": sql,
                        "data": {
                            "db.system": self.db.vendor,
                            "db.alias": self.db.alias,
                            "db.name": self.db.settings_dict.get("NAME"),
                        },
                    }
                )
            if events is not None:
                events.append(f"exit:{tag}")

    def _sentry_executemany(self: Any, sql: Any, param_list: Any) -> Any:
        t0 = time.perf_counter_ns()
        err: BaseException | None = None
        try:
            return orig_executemany(self, sql, param_list)
        except BaseException as exc:
            err = exc
            raise
        finally:
            spans.append(
                {
                    "op": "db",
                    "sql": sql,
                    "params": param_list,
                    "db_vendor": self.db.vendor,
                    "db_alias": self.db.alias,
                    "db_name": self.db.settings_dict.get("NAME"),
                    "duration_ns": time.perf_counter_ns() - t0,
                    "rowcount": getattr(self, "rowcount", None),
                    "last_query": getattr(self, "last_query", None),
                    "is_cursor_wrapper": isinstance(self, CursorWrapper),
                    "is_direct_wire_wrapper": isinstance(self, DirectWireCursorWrapper),
                    "many": True,
                    "error": err,
                }
            )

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


def test_sentry_cursor_wrapper_full_orm_surface(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]
    art0 = seeded["articles"][0]

    assert _is_cursor_wrapper_instrumented() is False
    spans: list[dict[str, Any]] = []
    breadcrumbs: list[dict[str, Any]] = []

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(spans, breadcrumbs):
            assert _is_cursor_wrapper_instrumented() is True
            if vendor == "postgresql":
                assert can_pipeline_pg_batch(conn) is False

            filtered = list(W22Article.objects.using(uni_alias).filter(active=True).order_by("id"))
            assert [a.code for a in filtered] == ["art-1", "art-2", "art-4"]

            got = W22Article.objects.using(uni_alias).get(pk=art0.pk)
            assert got.code == "art-1"

            cnt = W22Article.objects.using(uni_alias).filter(active=True).count()
            assert cnt == 3

            ex = W22Article.objects.using(uni_alias).filter(code="art-3").exists()
            assert ex is True

            agg = W22Article.objects.using(uni_alias).aggregate(
                total=Sum("score"), avg=Avg("score"), n=Count("id")
            )
            assert agg["total"] == 260
            assert agg["n"] == 4

            sr = list(
                W22Article.objects.using(uni_alias)
                .select_related("author", "author__category")
                .order_by("id")
            )
            assert sr[0].author.name == "Ada"
            assert sr[0].author.category.code == "sys"

            pf_authors = list(
                W22Author.objects.using(uni_alias)
                .prefetch_related("category", "profile", "articles", "tags")
                .order_by("id")
            )
            assert pf_authors[0].category.code == "sys"
            assert pf_authors[0].profile.bio == "Ada bio"
            assert [a.code for a in pf_authors[0].articles.all()] == ["art-1", "art-2"]
            assert [t.slug for t in pf_authors[0].tags.all()] == ["rust", "postgres"]

            vals = list(
                W22Article.objects.using(uni_alias)
                .filter(score__gte=60)
                .values("code", "score")
                .order_by("id")
            )
            assert vals == [
                {"code": "art-1", "score": 80},
                {"code": "art-3", "score": 95},
                {"code": "art-4", "score": 60},
            ]

            vlist_flat = list(
                W22Article.objects.using(uni_alias)
                .filter(active=True)
                .values_list("code", flat=True)
                .order_by("id")
            )
            assert vlist_flat == ["art-1", "art-2", "art-4"]

            vlist_tuples = list(
                W22Article.objects.using(uni_alias)
                .filter(active=True)
                .values_list("code", "score")
                .order_by("id")
            )
            assert vlist_tuples == [("art-1", 80), ("art-2", 25), ("art-4", 60)]

            first_art = W22Article.objects.using(uni_alias).filter(active=True).order_by("score").first()
            assert first_art is not None and first_art.code == "art-2"

            bulk_map = W22Article.objects.using(uni_alias).in_bulk(
                [art0.pk, seeded["articles"][1].pk]
            )
            assert set(bulk_map.keys()) == {art0.pk, seeded["articles"][1].pk}

            created = W22Article.objects.using(uni_alias).create(
                author=author, title="Created", code="w22-c1", score=10, price=Decimal("5.00")
            )
            assert created.pk is not None

            created.score = 15
            created.save(using=uni_alias)
            created.title = "SavedUF"
            created.save(using=uni_alias, update_fields=["title"])
            created.refresh_from_db(using=uni_alias)
            assert created.score == 15 and created.title == "SavedUF"

            updated_n = W22Article.objects.using(uni_alias).filter(pk=created.pk).update(score=20)
            assert updated_n == 1

            bulk_no_pk = W22Article.objects.using(uni_alias).bulk_create(
                [
                    W22Article(author=author, title="B1", code="w22-b1", score=1),
                    W22Article(author=author, title="B2", code="w22-b2", score=2),
                    W22Article(author=author, title="B3", code="w22-b3", score=3),
                ]
            )
            assert all(obj.pk is not None for obj in bulk_no_pk)

            base_pk = max(obj.pk for obj in bulk_no_pk) + 1000
            bulk_with_pk = W22Article.objects.using(uni_alias).bulk_create(
                [
                    W22Article(id=base_pk, author=author, title="BP1", code="w22-bp1", score=4),
                    W22Article(id=base_pk + 1, author=author, title="BP2", code="w22-bp2", score=5),
                ]
            )
            assert len(bulk_with_pk) == 2

            bulk_no_pk[0].score = 11
            bulk_no_pk[1].score = 22
            bu_n = W22Article.objects.using(uni_alias).bulk_update(bulk_no_pk[:2], ["score"])
            assert bu_n == 2

            goc_obj, goc_created = W22Article.objects.using(uni_alias).get_or_create(
                code="w22-goc",
                defaults={"author": author, "title": "GOC", "score": 33},
            )
            assert goc_created is True
            goc_obj2, goc_created2 = W22Article.objects.using(uni_alias).get_or_create(
                code="w22-goc",
                defaults={"author": author, "title": "GOC", "score": 99},
            )
            assert goc_created2 is False and goc_obj2.pk == goc_obj.pk

            uoc_obj, uoc_created = W22Article.objects.using(uni_alias).update_or_create(
                code="w22-goc",
                defaults={"score": 44},
            )
            assert uoc_created is False and uoc_obj.score == 44

            with transaction.atomic(using=uni_alias):
                tx_obj = W22Article.objects.using(uni_alias).create(
                    author=author, title="TxObj", code="w22-tx1", score=55
                )
                assert W22Article.objects.using(uni_alias).get(pk=tx_obj.pk).score == 55
                W22Article.objects.using(uni_alias).filter(pk=tx_obj.pk).update(score=56)
                W22Article.objects.using(uni_alias).filter(pk=tx_obj.pk).delete()

            del_inst = created.delete(using=uni_alias)
            assert del_inst[0] == 1

            del_qs = W22Article.objects.using(uni_alias).filter(code__startswith="w22-").delete()
            assert del_qs[0] == 6

            temp_author = W22Author.objects.using(uni_alias).create(name="TempCas")
            W22Profile.objects.using(uni_alias).create(author=temp_author, bio="TempBio")
            W22Article.objects.using(uni_alias).create(
                author=temp_author, title="TempArt", code="w22-cas-art", score=7
            )
            cas_n, cas_map = W22Author.objects.using(uni_alias).filter(pk=temp_author.pk).delete()
            assert cas_n == 3
            assert cas_map.get("contenttypes.W22Author") == 1
            assert cas_map.get("contenttypes.W22Profile") == 1
            assert cas_map.get("contenttypes.W22Article") == 1

        tsnap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

        assert _is_cursor_wrapper_instrumented() is False
        if vendor == "postgresql":
            assert can_pipeline_pg_batch(conn) is True
            stochelo.reset_wire_telemetry()
            list(
                W22Author.objects.using(uni_alias)
                .prefetch_related("category", "profile", "articles", "tags")
                .order_by("id")
            )
            wsnap_uninst = stochelo.get_wire_telemetry()
            assert wsnap_uninst.pipelined_batches >= 1

    orm_spans = [s for s in spans if not _is_tx_control_sql(s["sql"])]
    assert len(orm_spans) >= 34, f"Expected all ORM queries captured on {vendor}, got {len(orm_spans)}"
    assert len(breadcrumbs) == len(spans)
    assert all(s["error"] is None for s in spans)
    assert all(s["many"] is False for s in spans)
    assert all(s["db_vendor"] == vendor for s in orm_spans)
    assert all(s["db_alias"] == uni_alias for s in orm_spans)
    assert all(s["db_name"] == conn.settings_dict["NAME"] for s in orm_spans)
    assert all(s["duration_ns"] >= 0 for s in orm_spans)
    assert all(s["is_cursor_wrapper"] for s in orm_spans)
    assert all(s["is_direct_wire_wrapper"] for s in orm_spans)
    assert all(isinstance(s["sql"], str) and len(s["sql"].strip()) > 0 for s in orm_spans)
    assert all(s["last_query"] == s["sql"] for s in orm_spans)
    assert wsnap.direct_wire_executions == len(orm_spans), (vendor, wsnap, len(orm_spans))
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert wsnap.pipelined_batches == 0, (vendor, wsnap)
    assert tsnap.fallback_executions == 0, (vendor, tsnap)
    assert any("SELECT" in s["sql"].upper() for s in orm_spans)
    assert any("INSERT" in s["sql"].upper() for s in orm_spans)
    assert any("UPDATE" in s["sql"].upper() for s in orm_spans)
    assert any("DELETE" in s["sql"].upper() for s in orm_spans)


def test_sentry_cursor_wrapper_stock_backends_direct_driver_reads(backend_pair):
    vendor, std_alias, _uni_alias, seeded = backend_pair
    art0 = seeded["articles"][0]
    spans: list[dict[str, Any]] = []

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(spans, use_functools_wraps=True):
            rows = list(W22Article.objects.using(std_alias).filter(active=True).order_by("id"))
            assert [r.code for r in rows] == ["art-1", "art-2", "art-4"]
            sr = list(W22Article.objects.using(std_alias).select_related("author").order_by("id"))
            assert sr[0].author.name == "Ada"
            pf = list(
                W22Author.objects.using(std_alias)
                .prefetch_related("category", "profile", "articles", "tags")
                .order_by("id")
            )
            assert [t.slug for t in pf[0].tags.all()] == ["rust", "postgres"]
            assert list(W22Article.objects.using(std_alias).values("code").order_by("id"))[0] == {
                "code": "art-1"
            }
            assert list(
                W22Article.objects.using(std_alias).values_list("code", flat=True).order_by("id")
            ) == ["art-1", "art-2", "art-3", "art-4"]
            assert W22Article.objects.using(std_alias).count() == 4
            assert W22Article.objects.using(std_alias).filter(code="art-2").exists() is True
            assert W22Article.objects.using(std_alias).aggregate(s=Sum("score")) == {"s": 260}
            assert W22Article.objects.using(std_alias).get(pk=art0.pk).code == "art-1"
            assert W22Article.objects.using(std_alias).order_by("score").first().code == "art-2"
            assert len(W22Article.objects.using(std_alias).in_bulk([art0.pk])) == 1

        tsnap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert len(spans) == 15, (vendor, len(spans), [s["sql"] for s in spans])
    assert all(s["db_vendor"] == vendor and s["db_alias"] == std_alias for s in spans)
    assert all(s["is_direct_wire_wrapper"] for s in spans)
    assert wsnap.direct_wire_executions == 15, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert tsnap.fallback_executions == 0, (vendor, tsnap)


@pytest.mark.parametrize("vendor", ["sqlite", "postgresql"])
@pytest.mark.parametrize("use_wraps", [False, True])
def test_sentry_patched_before_stochelo_import_in_fresh_process(tmp_path, vendor, use_wraps):
    if vendor == "sqlite":
        db_cfg = {
            "ENGINE": "stochelo.backends.sqlite3",
            "NAME": str(tmp_path / f"pre_import_{int(use_wraps)}.sqlite3"),
        }
        table_name = f"stochelo_w22_pre_sq_{int(use_wraps)}"
    else:
        db_cfg = _pg_base_cfg("stochelo.backends.postgresql")
        table_name = f"stochelo_w22_pre_pg_{int(use_wraps)}"

    script = f"""
import functools
import sys
import django
from django.conf import settings
settings.configure(
    SECRET_KEY="pre-import-test",
    DATABASES={{"default": {db_cfg!r}}},
    INSTALLED_APPS=["django.contrib.contenttypes"],
    DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
)
django.setup()

from django.db import connections, models
from django.db.backends.utils import CursorWrapper

orig_execute = CursorWrapper.execute
spans = []
def pre_import_sentry_execute(self, sql, params=None):
    spans.append((self.db.vendor, self.db.alias, sql, params))
    return orig_execute(self, sql, params)

if {use_wraps!r}:
    pre_import_sentry_execute = functools.wraps(orig_execute)(pre_import_sentry_execute)

CursorWrapper.execute = pre_import_sentry_execute

import stochelo
import stochelo.wire as wire

if {use_wraps!r}:
    assert wire._STOCK_CURSOR_WRAPPER_EXECUTE is orig_execute
else:
    assert wire._STOCK_CURSOR_WRAPPER_EXECUTE is None
assert wire._is_cursor_wrapper_instrumented() is True

class PreItem(models.Model):
    title = models.CharField(max_length=64)
    score = models.IntegerField(default=0)
    class Meta:
        app_label = "contenttypes"
        db_table = {table_name!r}

conn = connections["default"]
try:
    with conn.cursor() as cur:
        cur.execute('DROP TABLE IF EXISTS "{table_name}"')
except Exception as exc:
    if {vendor!r} == "postgresql":
        print(f"SKIP_PG: {{exc}}")
        sys.exit(0)
    raise

with conn.schema_editor() as ed:
    ed.create_model(PreItem)

try:
    spans.clear()
    stochelo.install()
    stochelo.enable_direct_driver()
    stochelo.reset_wire_telemetry()
    obj = PreItem.objects.create(title="first", score=42)
    got = PreItem.objects.get(pk=obj.pk)
    assert got.title == "first"
    assert PreItem.objects.count() == 1
    PreItem.objects.filter(pk=obj.pk).update(score=99)
    PreItem.objects.filter(pk=obj.pk).delete()
    ws = stochelo.get_wire_telemetry()
    stochelo.disable_direct_driver()
    stochelo.uninstall()

    orm_spans = [
        s for s in spans
        if not s[2].strip().upper().startswith(("BEGIN", "COMMIT", "SAVEPOINT", "RELEASE", "ROLLBACK"))
    ]
    assert len(orm_spans) == 5, orm_spans
    assert all(s[0] == {vendor!r} for s in orm_spans), orm_spans
    assert ws.direct_wire_executions == 5, ws
    assert ws.direct_wire_fallbacks == 0, ws

    CursorWrapper.execute = orig_execute
    assert wire._is_cursor_wrapper_instrumented() is False
    assert wire._STOCK_CURSOR_WRAPPER_EXECUTE is orig_execute
    print("PRE_IMPORT_OK")
finally:
    CursorWrapper.execute = orig_execute
    try:
        with conn.cursor() as cur:
            cur.execute('DROP TABLE IF EXISTS "{table_name}"')
    except Exception:
        pass
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    if "SKIP_PG:" in proc.stdout:
        pytest.skip(proc.stdout.strip())
    assert "PRE_IMPORT_OK" in proc.stdout


def test_sentry_installed_after_stochelo_install(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    art0 = seeded["articles"][0]
    spans: list[dict[str, Any]] = []

    stochelo.install()
    stochelo.enable_direct_driver()
    try:
        stochelo.reset_wire_telemetry()
        assert _is_cursor_wrapper_instrumented() is False
        assert W22Article.objects.using(uni_alias).get(pk=art0.pk).code == "art-1"
        assert len(spans) == 0

        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(spans):
            assert _is_cursor_wrapper_instrumented() is True
            assert W22Article.objects.using(uni_alias).get(pk=art0.pk).code == "art-1"
            assert W22Article.objects.using(uni_alias).count() == 4
            agg = W22Article.objects.using(uni_alias).aggregate(total=Sum("score"))
            assert agg == {"total": 260}
        wsnap = stochelo.get_wire_telemetry()
        assert _is_cursor_wrapper_instrumented() is False
    finally:
        stochelo.disable_direct_driver()
        stochelo.uninstall()

    assert len(spans) == 3, (vendor, spans)
    assert wsnap.direct_wire_executions == 3
    assert wsnap.direct_wire_fallbacks == 0


def test_descriptor_style_wrapt_like_wrapper_detected(backend_pair):
    vendor, _std_alias, uni_alias, _seeded = backend_pair
    orig_execute = CursorWrapper.execute
    captured: list[str] = []

    class _WraptLikeMethodWrapper:
        def __init__(self, wrapped: Any) -> None:
            self.__wrapped__ = wrapped

        def __get__(self, instance: Any, owner: Any = None) -> Any:
            if instance is None:
                return self

            def _bound(sql: Any, params: Any = None) -> Any:
                captured.append(str(sql))
                return self.__wrapped__(instance, sql, params)

            return _bound

    CursorWrapper.execute = _WraptLikeMethodWrapper(orig_execute)
    try:
        assert _is_cursor_wrapper_instrumented() is True
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            rows = list(W22Article.objects.using(uni_alias).filter(active=True).order_by("id"))
            cnt = W22Article.objects.using(uni_alias).count()
            wsnap = stochelo.get_wire_telemetry()
        assert len(rows) == 3
        assert cnt == 4
        assert len(captured) == 2, (vendor, captured)
        assert wsnap.direct_wire_executions == 2
        assert wsnap.direct_wire_fallbacks == 0
    finally:
        CursorWrapper.execute = orig_execute
    assert _is_cursor_wrapper_instrumented() is False


def test_combined_cursor_wrapper_and_execute_wrappers_no_double_invocation(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    conn_uni = connections[uni_alias]
    conn_std = connections[std_alias]
    author = seeded["authors"][0]

    comment_suffix = (
        " /* traceparent='00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01',"
        "route='/articles' */"
    )

    def _run_nesting_probe(alias: str) -> tuple[list[str], list[dict[str, Any]], list[str]]:
        conn = connections[alias]
        events: list[str] = []
        spans: list[dict[str, Any]] = []
        inner_sqls: list[str] = []

        def sqlcommenter(execute, sql, params, many, context):
            events.append("enter:sqlcommenter")
            try:
                return execute(f"{sql}{comment_suffix}", params, many, context)
            finally:
                events.append("exit:sqlcommenter")

        def inner_observer(execute, sql, params, many, context):
            events.append("enter:inner")
            inner_sqls.append(sql)
            try:
                return execute(sql, params, many, context)
            finally:
                events.append("exit:inner")

        with _install_sentry_like_patch(spans, events=events, tag="sentry"):
            with conn.execute_wrapper(sqlcommenter), conn.execute_wrapper(inner_observer):
                rows = list(W22Article.objects.using(alias).filter(active=True).order_by("id"))
                assert [r.code for r in rows] == ["art-1", "art-2", "art-4"]
                assert W22Article.objects.using(alias).count() == 4
                assert W22Article.objects.using(alias).aggregate(s=Sum("score")) == {"s": 260}
        return events, spans, inner_sqls

    stock_events, stock_spans, stock_inner = _run_nesting_probe(std_alias)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_events, wire_spans, wire_inner = _run_nesting_probe(uni_alias)
        wsnap = stochelo.get_wire_telemetry()

    assert wire_events == stock_events, (vendor, wire_events, stock_events)
    assert len(wire_spans) == len(stock_spans) == 3
    assert len(wire_inner) == len(stock_inner) == 3
    assert all(s.endswith(comment_suffix) for s in wire_inner)
    assert all(s["last_query"].endswith(comment_suffix) for s in wire_spans)
    assert wsnap.direct_wire_executions == 3, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)

    # Writes inside atomic() with BOTH Sentry and sqlcommenter execute_wrapper
    write_spans: list[dict[str, Any]] = []
    wrapper_calls: list[str] = []

    def comment_and_count(execute, sql, params, many, context):
        wrapper_calls.append(sql)
        return execute(f"{sql}{comment_suffix}", params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(write_spans):
            with conn_uni.execute_wrapper(comment_and_count):
                with transaction.atomic(using=uni_alias):
                    obj = W22Article.objects.using(uni_alias).create(
                        author=author, title="Combined", code="w22-comb-1", score=70
                    )
                    W22Article.objects.using(uni_alias).filter(pk=obj.pk).update(score=75)
                    obj.refresh_from_db(using=uni_alias)
                    assert obj.score == 75
                    W22Article.objects.using(uni_alias).filter(pk=obj.pk).delete()
        wsnap_w = stochelo.get_wire_telemetry()

    orm_write_spans = [s for s in write_spans if not _is_tx_control_sql(s["sql"])]
    orm_wrapper_calls = [s for s in wrapper_calls if not _is_tx_control_sql(s)]
    assert len(orm_write_spans) == 4, (vendor, orm_write_spans)
    assert len(orm_wrapper_calls) == 4, (vendor, orm_wrapper_calls)
    assert wsnap_w.direct_wire_executions == 4, (vendor, wsnap_w)
    assert wsnap_w.direct_wire_fallbacks == 0, (vendor, wsnap_w)

    # On PostgreSQL, prove the traceparent comment reaches the DB server on Rust direct wire
    if vendor == "postgresql":
        pg_marker = "/* w22_traceparent=00-cafebabe-01 */"
        pg_spans: list[dict[str, Any]] = []
        pg_wrapper_hits: list[str] = []

        def pg_current_query_wrapper(execute, sql, params, many, context):
            pg_wrapper_hits.append(sql)
            mutated = f'SELECT current_query() FROM "stochelo_w22_article" LIMIT 1 {pg_marker}'
            return execute(mutated, (), many, context)

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with _install_sentry_like_patch(pg_spans):
                with conn_uni.execute_wrapper(pg_current_query_wrapper):
                    seen_by_pg = list(
                        W22Article.objects.using(uni_alias).values_list("title", flat=True)[:1]
                    )
            wsnap_pg = stochelo.get_wire_telemetry()

        assert len(seen_by_pg) == 1 and pg_marker in seen_by_pg[0]
        assert len(pg_spans) == 1 and len(pg_wrapper_hits) == 1
        assert wsnap_pg.direct_wire_executions == 1
        assert wsnap_pg.direct_wire_fallbacks == 0

    # Fallback path when execute_wrapper mutates params to dict (non-wire):
    # assert neither Sentry span nor execute_wrapper is ever double-invoked
    fb_spans: list[dict[str, Any]] = []
    fb_wrapper_hits: list[str] = []

    def dict_param_mutator(execute, sql, params, many, context):
        fb_wrapper_hits.append(sql)
        mutated_sql = 'SELECT "stochelo_w22_article"."code" FROM "stochelo_w22_article" WHERE "stochelo_w22_article"."code" = %(code)s'
        return execute(mutated_sql, {"code": "art-1"}, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(fb_spans):
            with conn_uni.execute_wrapper(dict_param_mutator):
                got_codes = list(
                    W22Article.objects.using(uni_alias).values_list("code", flat=True)
                )
        wsnap_fb = stochelo.get_wire_telemetry()

    assert got_codes == ["art-1"]
    assert len(fb_spans) == 1, (vendor, fb_spans)
    assert len(fb_wrapper_hits) == 1, (vendor, fb_wrapper_hits)
    assert wsnap_fb.direct_wire_fallbacks == 1


def test_sentry_sql_and_param_mutation_reaches_direct_wire(backend_pair):
    vendor, _std_alias, uni_alias, _seeded = backend_pair
    orig_execute = CursorWrapper.execute
    seen_sqls: list[str] = []

    def mutating_apm_execute(self, sql, params=None):
        mutated_sql = f"{sql} /* sentry_span=abc123 */"
        mutated_params = (
            tuple("art-2" if p == "art-1" else p for p in params)
            if isinstance(params, (tuple, list)) and "art-1" in params
            else params
        )
        seen_sqls.append(mutated_sql)
        return orig_execute(self, mutated_sql, mutated_params)

    CursorWrapper.execute = mutating_apm_execute
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            got = W22Article.objects.using(uni_alias).get(code="art-1")
            wsnap = stochelo.get_wire_telemetry()
        assert got.code == "art-2" and got.score == 25
        assert len(seen_sqls) == 1 and seen_sqls[0].endswith("/* sentry_span=abc123 */")
        assert wsnap.direct_wire_executions == 1
        assert wsnap.direct_wire_fallbacks == 0
    finally:
        CursorWrapper.execute = orig_execute


def test_stacked_apms_and_internal_execute_patch(backend_pair):
    vendor, _std_alias, uni_alias, _seeded = backend_pair
    events: list[str] = []
    spans_a: list[dict[str, Any]] = []
    spans_b: list[dict[str, Any]] = []

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with (
            _install_sentry_like_patch(spans_a, events=events, tag="apm_inner"),
            _install_sentry_like_patch(spans_b, events=events, tag="apm_outer"),
        ):
            rows = list(W22Article.objects.using(uni_alias).filter(active=True).order_by("id"))
            cnt = W22Article.objects.using(uni_alias).count()
        wsnap = stochelo.get_wire_telemetry()

    assert len(rows) == 3 and cnt == 4
    assert len(spans_a) == 2 and len(spans_b) == 2
    assert events == [
        "enter:apm_outer",
        "enter:apm_inner",
        "exit:apm_inner",
        "exit:apm_outer",
        "enter:apm_outer",
        "enter:apm_inner",
        "exit:apm_inner",
        "exit:apm_outer",
    ]
    assert wsnap.direct_wire_executions == 2
    assert wsnap.direct_wire_fallbacks == 0

    # Patching CursorWrapper._execute directly must also capture spans and avoid double-exec on fallback
    orig_inner = CursorWrapper._execute
    inner_hits: list[str] = []

    def patched_inner(self, sql, params, *ignored_wrapper_args):
        inner_hits.append(str(sql))
        return orig_inner(self, sql, params, *ignored_wrapper_args)

    CursorWrapper._execute = patched_inner
    try:
        assert _is_cursor_wrapper_instrumented() is True
        conn_uni = connections[uni_alias]

        def force_dict_fallback(execute, sql, params, many, context):
            return execute(
                'SELECT "stochelo_w22_article"."code" FROM "stochelo_w22_article" WHERE "stochelo_w22_article"."code" = %(code)s',
                {"code": "art-1"},
                many,
                context,
            )

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            assert W22Article.objects.using(uni_alias).count() == 4
            wsnap_direct = stochelo.get_wire_telemetry()
            with conn_uni.execute_wrapper(force_dict_fallback):
                res = list(W22Article.objects.using(uni_alias).values_list("code", flat=True))
                assert res == ["art-1"]
        assert len(inner_hits) == 2, (vendor, inner_hits)
        assert wsnap_direct.direct_wire_executions == 1
        assert wsnap_direct.direct_wire_fallbacks == 0
    finally:
        CursorWrapper._execute = orig_inner
    assert _is_cursor_wrapper_instrumented() is False


def test_exception_propagation_broken_tx_and_short_circuit(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]

    # 1. IntegrityError on duplicate unique write captured once on APM span and propagated
    spans: list[dict[str, Any]] = []
    with stochelo.patch_django(), stochelo.direct_driver():
        with _install_sentry_like_patch(spans):
            with pytest.raises(IntegrityError):
                with transaction.atomic(using=uni_alias):
                    W22Article.objects.using(uni_alias).create(
                        author=author, title="Dup", code="art-1", score=1
                    )
    err_spans = [s for s in spans if s["error"] is not None]
    assert len(err_spans) == 1, (vendor, spans)
    assert isinstance(err_spans[0]["error"], IntegrityError)

    # 2. Subsequent query in broken atomic block captures TransactionManagementError on APM span
    tx_spans: list[dict[str, Any]] = []
    with stochelo.patch_django(), stochelo.direct_driver():
        with _install_sentry_like_patch(tx_spans):
            with transaction.atomic(using=uni_alias):
                try:
                    W22Article.objects.using(uni_alias).create(
                        author=author, title="Dup2", code="art-1", score=1
                    )
                except IntegrityError:
                    pass
                with pytest.raises(TransactionManagementError):
                    list(W22Article.objects.using(uni_alias).all())
                transaction.set_rollback(True, using=uni_alias)
    tx_errs = [type(s["error"]) for s in tx_spans if s["error"] is not None]
    assert tx_errs == [IntegrityError, TransactionManagementError], (vendor, tx_errs)

    # 3. Invalid SQL mutation raises DatabaseError once without double-span
    bad_spans: list[dict[str, Any]] = []

    def break_sql(execute, sql, params, many, context):
        return execute("SELECT * FROM nonexistent_w22_table_xyz", (), many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        with _install_sentry_like_patch(bad_spans):
            with conn.execute_wrapper(break_sql):
                with pytest.raises(DatabaseError):
                    list(W22Article.objects.using(uni_alias).all())
    assert len(bad_spans) == 1, (vendor, bad_spans)
    assert isinstance(bad_spans[0]["error"], DatabaseError)

    # 4. Blocker and silent short-circuit in CursorWrapper.execute execute zero DB queries
    orig_execute = CursorWrapper.execute
    blocked_sqls: list[str] = []

    def blocker_execute(self, sql, params=None):
        blocked_sqls.append(str(sql))
        raise ApmBlockedError("blocked by APM")

    CursorWrapper.execute = blocker_execute
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with pytest.raises(ApmBlockedError):
                list(W22Article.objects.using(uni_alias).all())
            with pytest.raises(ApmBlockedError):
                W22Article.objects.using(uni_alias).count()
            with pytest.raises(ApmBlockedError):
                W22Article.objects.using(uni_alias).filter(code="art-1").update(score=999)
            wsnap_blk = stochelo.get_wire_telemetry()
        assert len(blocked_sqls) == 3
        assert wsnap_blk.direct_wire_executions == 0
        assert wsnap_blk.direct_wire_fallbacks == 0
    finally:
        CursorWrapper.execute = orig_execute

    silent_sqls: list[str] = []

    def silent_execute(self, sql, params=None):
        silent_sqls.append(str(sql))
        return None

    CursorWrapper.execute = silent_execute
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            assert list(W22Article.objects.using(uni_alias).all()) == []
            assert W22Article.objects.using(uni_alias).count() == 0
            assert W22Article.objects.using(uni_alias).exists() is False
            assert W22Article.objects.using(uni_alias).aggregate(s=Sum("score")) == {"s": None}
            assert W22Article.objects.using(uni_alias).filter(code="art-1").update(score=123) == 0
            wsnap_sil = stochelo.get_wire_telemetry()
        assert len(silent_sqls) == 5
        assert wsnap_sil.direct_wire_executions == 0
    finally:
        CursorWrapper.execute = orig_execute

    assert W22Article.objects.using(uni_alias).count() == 4
    assert W22Article.objects.using(uni_alias).get(code="art-1").score == 80


def test_sentry_with_capture_queries_context_no_double_spans(backend_pair):
    vendor, std_alias, uni_alias, _seeded = backend_pair
    conn_std = connections[std_alias]
    conn_uni = connections[uni_alias]

    stock_spans: list[dict[str, Any]] = []
    with _install_sentry_like_patch(stock_spans):
        with CaptureQueriesContext(conn_std) as stock_ctx:
            stock_rows = list(W22Article.objects.using(std_alias).order_by("id"))
            stock_cnt = W22Article.objects.using(std_alias).count()

    wire_spans: list[dict[str, Any]] = []
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(wire_spans):
            with CaptureQueriesContext(conn_uni) as wire_ctx:
                wire_rows = list(W22Article.objects.using(uni_alias).order_by("id"))
                wire_cnt = W22Article.objects.using(uni_alias).count()
        wsnap = stochelo.get_wire_telemetry()

    assert [r.pk for r in wire_rows] == [r.pk for r in stock_rows]
    assert wire_cnt == stock_cnt == 4
    assert len(wire_ctx.captured_queries) == len(stock_ctx.captured_queries) == 2
    assert len(wire_spans) == len(stock_spans) == 2, (vendor, wire_spans)
    assert wsnap.direct_wire_executions == 2
    assert wsnap.direct_wire_fallbacks == 0


def test_uninstrumented_hotpath_zero_overhead_and_instrumented_benchmark(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    art0 = seeded["articles"][0]

    # 1. Detector latency check when uninstrumented
    assert _is_cursor_wrapper_instrumented() is False
    probe_iters = 50_000
    t0 = time.perf_counter_ns()
    for _ in range(probe_iters):
        _is_cursor_wrapper_instrumented()
    detector_ns = (time.perf_counter_ns() - t0) / probe_iters
    assert detector_ns < 1000.0, f"Detector too slow: {detector_ns:.1f}ns"

    # 2. Direct-wire benchmark: stock+Sentry vs stochelo+Sentry vs stochelo uninstrumented
    iterations = 80 if vendor == "postgresql" else 150

    def _bench(alias: str, rounds: int = 3) -> float:
        samples: list[float] = []
        for _ in range(rounds):
            start = time.perf_counter()
            for _i in range(iterations):
                list(W22Article.objects.using(alias).filter(active=True).order_by("id"))
                W22Article.objects.using(alias).get(pk=art0.pk)
                W22Article.objects.using(alias).aggregate(total=Sum("score"))
            samples.append(time.perf_counter() - start)
        return statistics.median(samples)

    stock_spans: list[dict[str, Any]] = []
    with _install_sentry_like_patch(stock_spans):
        stock_sentry_sec = _bench(std_alias)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        uninst_sec = _bench(uni_alias)
        wsnap_uninst = stochelo.get_wire_telemetry()

        wire_spans: list[dict[str, Any]] = []
        stochelo.reset_wire_telemetry()
        with _install_sentry_like_patch(wire_spans):
            wire_sentry_sec = _bench(uni_alias)
        wsnap_sentry = stochelo.get_wire_telemetry()

    expected_queries = iterations * 3 * 3
    speedup = stock_sentry_sec / wire_sentry_sec if wire_sentry_sec > 0 else 0.0
    print(
        f"\n[Sentry CursorWrapper benchmark - {vendor}] "
        f"detector={detector_ns:.1f}ns, "
        f"stock+sentry={stock_sentry_sec * 1000:.2f}ms, "
        f"stochelo+sentry={wire_sentry_sec * 1000:.2f}ms ({speedup:.2f}x), "
        f"stochelo_uninstrumented={uninst_sec * 1000:.2f}ms "
        f"(sentry_spans={len(wire_spans)}, wire_execs={wsnap_sentry.direct_wire_executions}, "
        f"wire_fallbacks={wsnap_sentry.direct_wire_fallbacks})"
    )
    assert len(wire_spans) == expected_queries
    assert wsnap_sentry.direct_wire_executions == expected_queries
    assert wsnap_sentry.direct_wire_fallbacks == 0
    assert wsnap_uninst.direct_wire_executions == expected_queries
    assert wsnap_uninst.direct_wire_fallbacks == 0
