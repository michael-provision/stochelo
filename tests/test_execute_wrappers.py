from decimal import Decimal
import os
import statistics
import time

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-execute-wrappers-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import DatabaseError, IntegrityError, connections, models, transaction
from django.db.models import Avg, Count, Sum
from django.test.utils import CaptureQueriesContext
import pytest

import stochelo
from stochelo.wire import _DirectWireCursorShim, run_with_execute_wrappers


class W17Category(models.Model):
    name = models.CharField(max_length=64)
    code = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_category"
        ordering = ["id"]


class W17Tag(models.Model):
    slug = models.CharField(max_length=48, unique=True)
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_tag"
        ordering = ["id"]


class W17Author(models.Model):
    name = models.CharField(max_length=64)
    category = models.ForeignKey(
        W17Category, on_delete=models.SET_NULL, null=True, related_name="authors"
    )
    tags = models.ManyToManyField(W17Tag, related_name="authors")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_author"
        ordering = ["id"]


class W17Profile(models.Model):
    author = models.OneToOneField(W17Author, on_delete=models.CASCADE, related_name="profile")
    bio = models.CharField(max_length=128)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_profile"
        ordering = ["id"]


class W17Article(models.Model):
    author = models.ForeignKey(W17Author, on_delete=models.CASCADE, related_name="articles")
    title = models.CharField(max_length=96)
    code = models.CharField(max_length=48, unique=True)
    score = models.IntegerField(default=0)
    price = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("9.99"))
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w17_article"
        ordering = ["id"]


W17_MODELS = [W17Category, W17Tag, W17Author, W17Profile, W17Article]
W17_TABLES_DROP_ORDER = [
    "stochelo_w17_article",
    "stochelo_w17_profile",
    "stochelo_w17_author_tags",
    "stochelo_w17_author",
    "stochelo_w17_tag",
    "stochelo_w17_category",
]


class QueryBlockedError(RuntimeError):
    pass


def _register_db_alias(alias: str, cfg: dict) -> None:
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


def _pg_base_cfg(engine: str) -> dict:
    cfg = {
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


def _seed_w17_data(alias: str) -> dict:
    c1 = W17Category.objects.using(alias).create(name="Systems", code="sys")
    c2 = W17Category.objects.using(alias).create(name="Databases", code="db")

    t1 = W17Tag.objects.using(alias).create(slug="rust", label="Rust")
    t2 = W17Tag.objects.using(alias).create(slug="postgres", label="PostgreSQL")
    t3 = W17Tag.objects.using(alias).create(slug="apm", label="APM")

    a1 = W17Author.objects.using(alias).create(name="Ada", category=c1)
    a2 = W17Author.objects.using(alias).create(name="Grace", category=c2)
    a1.tags.set([t1, t2])
    a2.tags.set([t2, t3])

    W17Profile.objects.using(alias).create(author=a1, bio="Ada bio")
    W17Profile.objects.using(alias).create(author=a2, bio="Grace bio")

    arts = [
        W17Article.objects.using(alias).create(
            author=a1, title="Wire Fast", code="art-1", score=80, price=Decimal("12.50"), active=True
        ),
        W17Article.objects.using(alias).create(
            author=a1, title="Low Score", code="art-2", score=25, price=Decimal("7.25"), active=True
        ),
        W17Article.objects.using(alias).create(
            author=a2, title="Archived", code="art-3", score=95, price=Decimal("19.00"), active=False
        ),
        W17Article.objects.using(alias).create(
            author=a2, title="Tracing", code="art-4", score=60, price=Decimal("15.00"), active=True
        ),
    ]
    return {"categories": [c1, c2], "tags": [t1, t2, t3], "authors": [a1, a2], "articles": arts}


@pytest.fixture(scope="module")
def sqlite_aliases(tmp_path_factory):
    db_file = tmp_path_factory.mktemp("stochelo_w17") / "w17_wrappers.sqlite3"
    std_alias = "w17_sqlite_std"
    uni_alias = "w17_sqlite_uni"
    _register_db_alias(std_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)})
    _register_db_alias(uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": str(db_file)})
    conn = connections[uni_alias]
    with conn.schema_editor() as ed:
        for mdl in W17_MODELS:
            ed.create_model(mdl)
    seeded = _seed_w17_data(uni_alias)
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        _unregister_db_alias(uni_alias)
        _unregister_db_alias(std_alias)


@pytest.fixture(scope="module")
def pg_aliases():
    uni_alias = "w17_pg_uni"
    std_alias = "w17_pg_std"
    _register_db_alias(uni_alias, _pg_base_cfg("stochelo.backends.postgresql"))
    conn = connections[uni_alias]
    try:
        with conn.cursor() as cur:
            for tbl in W17_TABLES_DROP_ORDER:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
    except Exception as exc:
        _unregister_db_alias(uni_alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    with conn.schema_editor() as ed:
        for mdl in W17_MODELS:
            ed.create_model(mdl)
    seeded = _seed_w17_data(uni_alias)
    _register_db_alias(std_alias, _pg_base_cfg("django.db.backends.postgresql"))
    try:
        yield std_alias, uni_alias, seeded
    finally:
        stochelo.close_direct_connections()
        try:
            with conn.cursor() as cur:
                for tbl in W17_TABLES_DROP_ORDER:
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


def _make_apm_observer(expected_conn, records: list[dict]):
    def apm_wrapper(execute, sql, params, many, context):
        assert isinstance(sql, str) and len(sql.strip()) > 0
        assert context["connection"] == expected_conn
        cursor = context["cursor"]
        assert cursor.db == expected_conn
        assert cursor.connection is not None
        assert hasattr(cursor, "rowcount")
        assert hasattr(cursor, "description")
        t0 = time.perf_counter_ns()
        err = None
        try:
            res = execute(sql, params, many, context)
            return res
        except Exception as exc:
            err = exc
            raise
        finally:
            elapsed_ns = time.perf_counter_ns() - t0
            records.append(
                {
                    "sql": sql,
                    "params": params,
                    "many": many,
                    "rowcount": cursor.rowcount,
                    "query": getattr(cursor, "query", None),
                    "last_query": getattr(cursor, "last_query", None),
                    "is_shim": isinstance(cursor, _DirectWireCursorShim),
                    "elapsed_ns": elapsed_ns,
                    "error": err,
                }
            )

    return apm_wrapper


def test_apm_observer_wrapper_full_orm_surface(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]
    art0 = seeded["articles"][0]

    records: list[dict] = []
    apm = _make_apm_observer(conn, records)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(apm):
            # Reads: filter, select_related, prefetch_related (all kinds), values, values_list,
            # count, exists, aggregate, get, first, in_bulk
            filtered = list(W17Article.objects.using(uni_alias).filter(active=True).order_by("id"))
            assert [a.code for a in filtered] == ["art-1", "art-2", "art-4"]

            sr = list(
                W17Article.objects.using(uni_alias)
                .select_related("author", "author__category")
                .order_by("id")
            )
            assert sr[0].author.name == "Ada"
            assert sr[0].author.category.code == "sys"

            pf_authors = list(
                W17Author.objects.using(uni_alias)
                .prefetch_related("category", "profile", "articles", "tags")
                .order_by("id")
            )
            assert pf_authors[0].category.code == "sys"
            assert pf_authors[0].profile.bio == "Ada bio"
            assert [a.code for a in pf_authors[0].articles.all()] == ["art-1", "art-2"]
            assert [t.slug for t in pf_authors[0].tags.all()] == ["rust", "postgres"]

            vals = list(
                W17Article.objects.using(uni_alias)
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
                W17Article.objects.using(uni_alias)
                .filter(active=True)
                .values_list("code", flat=True)
                .order_by("id")
            )
            assert vlist_flat == ["art-1", "art-2", "art-4"]

            vlist_tuples = list(
                W17Article.objects.using(uni_alias)
                .filter(active=True)
                .values_list("code", "score")
                .order_by("id")
            )
            assert vlist_tuples == [("art-1", 80), ("art-2", 25), ("art-4", 60)]

            cnt = W17Article.objects.using(uni_alias).filter(active=True).count()
            assert cnt == 3

            ex = W17Article.objects.using(uni_alias).filter(code="art-3").exists()
            assert ex is True

            agg = W17Article.objects.using(uni_alias).aggregate(
                total=Sum("score"), avg=Avg("score"), n=Count("id")
            )
            assert agg["total"] == 260
            assert agg["n"] == 4

            got = W17Article.objects.using(uni_alias).get(pk=art0.pk)
            assert got.code == "art-1"

            first_art = W17Article.objects.using(uni_alias).filter(active=True).order_by("score").first()
            assert first_art is not None and first_art.code == "art-2"

            bulk_map = W17Article.objects.using(uni_alias).in_bulk([art0.pk, seeded["articles"][1].pk])
            assert set(bulk_map.keys()) == {art0.pk, seeded["articles"][1].pk}

            # Writes: create, save (full + update_fields), update, bulk_create (with & without PKs),
            # bulk_update, get_or_create, update_or_create, refresh_from_db, delete
            created = W17Article.objects.using(uni_alias).create(
                author=author, title="Created", code="w17-c1", score=10, price=Decimal("5.00")
            )
            assert created.pk is not None

            created.score = 15
            created.save(using=uni_alias)
            created.title = "SavedUF"
            created.save(using=uni_alias, update_fields=["title"])
            created.refresh_from_db(using=uni_alias)
            assert created.score == 15 and created.title == "SavedUF"

            updated_n = W17Article.objects.using(uni_alias).filter(pk=created.pk).update(score=20)
            assert updated_n == 1

            bulk_no_pk = W17Article.objects.using(uni_alias).bulk_create(
                [
                    W17Article(author=author, title="B1", code="w17-b1", score=1),
                    W17Article(author=author, title="B2", code="w17-b2", score=2),
                    W17Article(author=author, title="B3", code="w17-b3", score=3),
                ]
            )
            assert all(obj.pk is not None for obj in bulk_no_pk)

            base_pk = max(obj.pk for obj in bulk_no_pk) + 1000
            bulk_with_pk = W17Article.objects.using(uni_alias).bulk_create(
                [
                    W17Article(id=base_pk, author=author, title="BP1", code="w17-bp1", score=4),
                    W17Article(id=base_pk + 1, author=author, title="BP2", code="w17-bp2", score=5),
                ]
            )
            assert len(bulk_with_pk) == 2

            bulk_no_pk[0].score = 11
            bulk_no_pk[1].score = 22
            bu_n = W17Article.objects.using(uni_alias).bulk_update(bulk_no_pk[:2], ["score"])
            assert bu_n == 2

            goc_obj, goc_created = W17Article.objects.using(uni_alias).get_or_create(
                code="w17-goc",
                defaults={"author": author, "title": "GOC", "score": 33},
            )
            assert goc_created is True
            goc_obj2, goc_created2 = W17Article.objects.using(uni_alias).get_or_create(
                code="w17-goc",
                defaults={"author": author, "title": "GOC", "score": 99},
            )
            assert goc_created2 is False and goc_obj2.pk == goc_obj.pk

            uoc_obj, uoc_created = W17Article.objects.using(uni_alias).update_or_create(
                code="w17-goc",
                defaults={"score": 44},
            )
            assert uoc_created is False and uoc_obj.score == 44

            # Instance delete + queryset delete + cascade delete
            del_inst = created.delete(using=uni_alias)
            assert del_inst[0] == 1

            del_qs = W17Article.objects.using(uni_alias).filter(code__startswith="w17-").delete()
            assert del_qs[0] == 6

            # Cascade delete on an author with profile + article
            temp_author = W17Author.objects.using(uni_alias).create(name="TempCas")
            W17Profile.objects.using(uni_alias).create(author=temp_author, bio="TempBio")
            W17Article.objects.using(uni_alias).create(
                author=temp_author, title="TempArt", code="w17-cas-art", score=7
            )
            cas_n, cas_map = W17Author.objects.using(uni_alias).filter(pk=temp_author.pk).delete()
            assert cas_n == 3
            assert cas_map.get("contenttypes.W17Author") == 1
            assert cas_map.get("contenttypes.W17Profile") == 1
            assert cas_map.get("contenttypes.W17Article") == 1

        tsnap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    orm_records = [
        r
        for r in records
        if not r["sql"].strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
    ]
    assert len(orm_records) >= 30, f"Expected all queries observed on {vendor}, got {len(orm_records)}"
    assert all(r["error"] is None for r in records)
    assert all(r["many"] is False for r in records)
    assert all(r["is_shim"] for r in orm_records), (vendor, [r for r in orm_records if not r["is_shim"]])
    assert all(r["query"] == r["sql"] for r in orm_records)
    assert all(r["last_query"] == r["sql"] for r in orm_records)
    assert wsnap.direct_wire_executions == len(orm_records), (vendor, wsnap, len(orm_records))
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert tsnap.fallback_executions == 0, (vendor, tsnap)
    assert any("SELECT" in r["sql"].upper() for r in orm_records)
    assert any("INSERT" in r["sql"].upper() for r in orm_records)
    assert any("UPDATE" in r["sql"].upper() for r in orm_records)
    assert any("DELETE" in r["sql"].upper() for r in orm_records)


def test_stock_backend_direct_driver_reads_with_execute_wrapper(backend_pair):
    vendor, std_alias, _uni_alias, seeded = backend_pair
    conn = connections[std_alias]
    art0 = seeded["articles"][0]
    records: list[dict] = []
    apm = _make_apm_observer(conn, records)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(apm):
            rows = list(W17Article.objects.using(std_alias).filter(active=True).order_by("id"))
            assert [r.code for r in rows] == ["art-1", "art-2", "art-4"]
            sr = list(
                W17Article.objects.using(std_alias).select_related("author").order_by("id")
            )
            assert sr[0].author.name == "Ada"
            pf = list(
                W17Author.objects.using(std_alias)
                .prefetch_related("category", "profile", "articles", "tags")
                .order_by("id")
            )
            assert [t.slug for t in pf[0].tags.all()] == ["rust", "postgres"]
            assert list(
                W17Article.objects.using(std_alias).values("code").order_by("id")
            )[0] == {"code": "art-1"}
            assert list(
                W17Article.objects.using(std_alias).values_list("code", flat=True).order_by("id")
            ) == ["art-1", "art-2", "art-3", "art-4"]
            assert W17Article.objects.using(std_alias).count() == 4
            assert W17Article.objects.using(std_alias).filter(code="art-2").exists() is True
            assert W17Article.objects.using(std_alias).aggregate(s=Sum("score")) == {"s": 260}
            assert W17Article.objects.using(std_alias).get(pk=art0.pk).code == "art-1"
            assert W17Article.objects.using(std_alias).order_by("score").first().code == "art-2"
            assert len(W17Article.objects.using(std_alias).in_bulk([art0.pk])) == 1

        tsnap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert len(records) == 15, (vendor, len(records), [r["sql"] for r in records])
    assert wsnap.direct_wire_executions == 15, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)
    assert tsnap.fallback_executions == 0, (vendor, tsnap)


def test_wrapper_without_return_statement_preserves_results(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]
    seen: list[str] = []

    def no_return_wrapper(execute, sql, params, many, context):
        seen.append(sql)
        execute(sql, params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(no_return_wrapper):
            objs = list(W17Article.objects.using(uni_alias).filter(active=True).order_by("id"))
            assert len(objs) == 3
            cnt = W17Article.objects.using(uni_alias).count()
            assert cnt == 4
            tmp = W17Article.objects.using(uni_alias).create(
                author=author, title="NoRet", code="w17-noret", score=5
            )
            assert tmp.pk is not None
            updated = W17Article.objects.using(uni_alias).filter(pk=tmp.pk).update(score=6)
            assert updated == 1
            deleted, _ = W17Article.objects.using(uni_alias).filter(pk=tmp.pk).delete()
            assert deleted == 1
        wsnap = stochelo.get_wire_telemetry()

    orm_seen = [
        s
        for s in seen
        if not s.strip().upper().startswith(("BEGIN", "SAVEPOINT", "RELEASE", "ROLLBACK"))
    ]
    assert len(orm_seen) == 5, (vendor, seen)
    assert wsnap.direct_wire_executions == 5
    assert wsnap.direct_wire_fallbacks == 0


def test_multi_wrapper_lifo_nesting_matches_stock_django(backend_pair):
    vendor, std_alias, uni_alias, _seeded = backend_pair

    def run_nested(alias: str) -> list[str]:
        events: list[str] = []

        def make_w(name: str):
            def _w(execute, sql, params, many, context):
                events.append(f"enter:{name}")
                try:
                    return execute(sql, params, many, context)
                finally:
                    events.append(f"exit:{name}")

            return _w

        conn = connections[alias]
        with (
            conn.execute_wrapper(make_w("outer")),
            conn.execute_wrapper(make_w("middle")),
            conn.execute_wrapper(make_w("inner")),
        ):
            list(W17Article.objects.using(alias).filter(active=True).order_by("id"))
            W17Article.objects.using(alias).filter(active=True).count()
        return events

    stock_events = run_nested(std_alias)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_events = run_nested(uni_alias)
        wsnap = stochelo.get_wire_telemetry()

    assert wire_events == stock_events, (vendor, wire_events, stock_events)
    assert wire_events == [
        "enter:outer",
        "enter:middle",
        "enter:inner",
        "exit:inner",
        "exit:middle",
        "exit:outer",
        "enter:outer",
        "enter:middle",
        "enter:inner",
        "exit:inner",
        "exit:middle",
        "exit:outer",
    ]
    assert wsnap.direct_wire_executions == 2
    assert wsnap.direct_wire_fallbacks == 0


def test_sqlcommenter_sql_mutation_stays_on_direct_wire_and_reaches_db(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]

    # 1. OpenTelemetry sqlcommenter append + leading comment with unmatched single quote
    comment_suffix = (
        " /* traceparent='00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01',"
        "route='/articles' */"
    )
    comment_prefix = "/* user's trace */ "
    inner_seen: list[str] = []

    def sqlcommenter_wrapper(execute, sql, params, many, context):
        mutated = f"{comment_prefix}{sql}{comment_suffix}"
        return execute(mutated, params, many, context)

    def inner_observer(execute, sql, params, many, context):
        inner_seen.append(sql)
        return execute(sql, params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(sqlcommenter_wrapper), conn.execute_wrapper(inner_observer):
            rows = list(W17Article.objects.using(uni_alias).filter(active=True).order_by("id"))
            assert [r.code for r in rows] == ["art-1", "art-2", "art-4"]
            assert W17Article.objects.using(uni_alias).filter(score__gte=60).count() == 3
            assert W17Article.objects.using(uni_alias).filter(code="art-1").exists() is True
            agg = W17Article.objects.using(uni_alias).aggregate(s=Sum("score"))
            assert agg == {"s": 260}
            with transaction.atomic(using=uni_alias):
                obj = W17Article.objects.using(uni_alias).create(
                    author=author, title="Commented", code="w17-cmt-1", score=77
                )
                W17Article.objects.using(uni_alias).filter(pk=obj.pk).update(score=88)
                obj.refresh_from_db(using=uni_alias)
                assert obj.score == 88
                W17Article.objects.using(uni_alias).filter(pk=obj.pk).delete()
        wsnap = stochelo.get_wire_telemetry()

    orm_seen = [
        s for s in inner_seen if any(k in s.upper() for k in ("SELECT", "INSERT", "UPDATE", "DELETE"))
    ]
    assert len(orm_seen) == 8, (vendor, orm_seen)
    for seen_sql in orm_seen:
        assert seen_sql.startswith(comment_prefix)
        assert seen_sql.endswith(comment_suffix)
    assert wsnap.direct_wire_executions == 8, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)

    # 2. Functional proof that mutated SQL is sent verbatim to the database on direct wire:
    # append an extra SQL predicate + comment to the WHERE clause and verify rows change.
    def predicate_mutator(execute, sql, params, many, context):
        if "ORDER BY" in sql:
            head, tail = sql.split("ORDER BY", 1)
            mutated = f'{head} AND "stochelo_w17_article"."score" > 50 ORDER BY{tail} /* pred=gt50 */'
            return execute(mutated, params, many, context)
        return execute(sql, params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(predicate_mutator):
            mutated_rows = list(
                W17Article.objects.using(uni_alias).filter(active=True).order_by("id")
            )
        wsnap_mut = stochelo.get_wire_telemetry()

    assert [r.code for r in mutated_rows] == ["art-1", "art-4"], (vendor, mutated_rows)
    assert wsnap_mut.direct_wire_executions == 1
    assert wsnap_mut.direct_wire_fallbacks == 0

    # 3. On PostgreSQL, also verify the server literally sees the comment in current_query()
    # when executing a mutated SELECT on direct wire!
    if vendor == "postgresql":
        pg_marker = "/* pg_wire_traceparent=00-deadbeef-01 */"

        def pg_current_query_mutator(execute, sql, params, many, context):
            mutated = (
                f'SELECT current_query() FROM "stochelo_w17_article" LIMIT 1 {pg_marker}'
            )
            return execute(mutated, (), many, context)

        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_wire_telemetry()
            with conn.execute_wrapper(pg_current_query_mutator):
                seen_by_pg = list(
                    W17Article.objects.using(uni_alias).values_list("title", flat=True)[:1]
                )
            wsnap_pg = stochelo.get_wire_telemetry()

        assert len(seen_by_pg) == 1
        assert pg_marker in seen_by_pg[0], seen_by_pg
        assert wsnap_pg.direct_wire_executions == 1
        assert wsnap_pg.direct_wire_fallbacks == 0


@pytest.mark.parametrize(
    ("expression", "params", "expected"),
    [("X'6801'", None, b"h\x01"), ("'%s'", (), "?"), ("'100%%'", None, "100%%")],
)
def test_sqlite_rewritten_returning_executes_once(sqlite_aliases, expression, params, expected):
    _, unified, _ = sqlite_aliases
    conn = connections[unified]

    def rewrite(execute, sql, args, many, context):
        sql = f"INSERT INTO wrapped_data VALUES ({expression}) RETURNING v"
        return execute(sql, params, many, context)

    with transaction.atomic(using=unified), conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE wrapped_data(v)")
        with stochelo.patch_django(), stochelo.direct_driver(), conn.execute_wrapper(rewrite):
            rows = list(W17Article.objects.using(unified).values_list("code", flat=True))
        cur.execute("SELECT v FROM wrapped_data")
        assert cur.fetchall() == [(expected,)]
        cur.execute("DROP TABLE wrapped_data")
    assert rows == [expected]


@pytest.fixture
def pg_unprepared_alias(pg_aliases):
    alias = "w17_unprepared"
    config = _pg_base_cfg("stochelo.backends.postgresql")
    config["OPTIONS"] = {"prepare_threshold": None}
    _register_db_alias(alias, config)
    try:
        yield alias
    finally:
        _unregister_db_alias(alias)


@pytest.mark.parametrize("instrumented", [False, True])
@pytest.mark.parametrize("expression", ["point(1, 2)", "ROW(v, 1)", "'0/0'::pg_lsn"])
def test_pg_rewritten_returning_executes_once(
    pg_aliases, pg_unprepared_alias, monkeypatch, instrumented, expression
):
    from django.db.backends.utils import CursorWrapper

    stock, _, _ = pg_aliases
    unified = pg_unprepared_alias
    calls = []
    spans = []
    with connections[stock].cursor() as cur:
        cur.execute(f"SELECT {expression} FROM (VALUES ('test')) AS input(v)")
        expected = cur.fetchone()[0]

    def rewrite(execute, sql, params, many, context):
        calls.append(sql)
        return execute(
            f"INSERT INTO wrapped_data VALUES (%s) RETURNING {expression}",
            ("test",),
            many,
            context,
        )

    original = CursorWrapper.execute

    def observe(self, sql, params=None):
        spans.append(sql)
        return original(self, sql, params)

    conn = connections[unified]
    with transaction.atomic(using=unified), conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE wrapped_data(v text) ON COMMIT DROP")
        with stochelo.patch_django(), stochelo.direct_driver(), monkeypatch.context() as patch:
            if instrumented:
                patch.setattr(CursorWrapper, "execute", observe)
            with conn.execute_wrapper(rewrite):
                rows = list(W17Article.objects.using(unified).values_list("code", flat=True))
        cur.execute("SELECT v FROM wrapped_data")
        assert cur.fetchall() == [("test",)]
    assert rows == [expected]
    assert len(calls) == 1
    assert len(spans) == int(instrumented)


@pytest.mark.parametrize("params", [None, ()])
def test_pg_rewritten_percent_preserves_parameter_presence(pg_unprepared_alias, params):
    unified = pg_unprepared_alias
    conn = connections[unified]

    def rewrite(execute, sql, args, many, context):
        return execute("INSERT INTO wrapped_percent VALUES ('100%') RETURNING v", params, many, context)

    with transaction.atomic(using=unified), conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE wrapped_percent(v text) ON COMMIT DROP")
        with stochelo.patch_django(), stochelo.direct_driver(), conn.execute_wrapper(rewrite):
            query = W17Article.objects.using(unified).values_list("code", flat=True)
            if params is None:
                assert list(query) == ["100%"]
            else:
                with pytest.raises(DatabaseError):
                    list(query)
        cur.execute("SELECT v FROM wrapped_percent")
        assert cur.fetchall() == ([("100%",)] if params is None else [])


def test_pg_wrapper_flag_cannot_turn_execute_into_a_batch(pg_unprepared_alias):
    conn = connections[pg_unprepared_alias]

    def rewrite(execute, sql, params, many, context):
        return execute("INSERT INTO wrapped_flags VALUES (%s)", [("a",), ("b",)], True, context)

    with transaction.atomic(using=pg_unprepared_alias), conn.cursor() as cur:
        cur.execute("CREATE TEMP TABLE wrapped_flags(v text) ON COMMIT DROP")
        with stochelo.patch_django(), stochelo.direct_driver(), conn.execute_wrapper(rewrite):
            with pytest.raises(DatabaseError):
                list(W17Article.objects.using(pg_unprepared_alias).values_list("code", flat=True))
        cur.execute("SELECT v FROM wrapped_flags")
        assert cur.fetchall() == []


def test_wrapper_param_mutation_takes_effect_on_direct_wire(backend_pair):
    vendor, _std_alias, uni_alias, _seeded = backend_pair
    conn = connections[uni_alias]

    def swap_code_param(execute, sql, params, many, context):
        if params and "art-1" in params:
            new_params = tuple("art-2" if p == "art-1" else p for p in params)
            return execute(sql, new_params, many, context)
        return execute(sql, params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(swap_code_param):
            got = W17Article.objects.using(uni_alias).get(code="art-1")
            assert got.code == "art-2" and got.score == 25

            vals = list(
                W17Article.objects.using(uni_alias)
                .filter(code="art-1")
                .values_list("code", "score")
            )
            assert vals == [("art-2", 25)]

            # Mutate UPDATE target param too, then restore score cleanly
            W17Article.objects.using(uni_alias).filter(code="art-1").update(score=26)
        wsnap = stochelo.get_wire_telemetry()

        assert W17Article.objects.using(uni_alias).get(code="art-1").score == 80
        assert W17Article.objects.using(uni_alias).get(code="art-2").score == 26
        W17Article.objects.using(uni_alias).filter(code="art-2").update(score=25)

    assert wsnap.direct_wire_executions == 3, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)


def test_blocker_wrapper_raises_with_zero_db_exec_and_zero_fallback(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]
    inner_calls: list[str] = []
    outer_events: list[str] = []

    def outer_wrapper(execute, sql, params, many, context):
        outer_events.append("enter")
        try:
            return execute(sql, params, many, context)
        except QueryBlockedError:
            outer_events.append("caught_blocked")
            raise
        finally:
            outer_events.append("exit")

    def blocker_wrapper(execute, sql, params, many, context):
        raise QueryBlockedError(f"Blocked query: {sql[:32]}")

    def inner_wrapper(execute, sql, params, many, context):
        inner_calls.append(sql)
        return execute(sql, params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with (
            conn.execute_wrapper(outer_wrapper),
            conn.execute_wrapper(blocker_wrapper),
            conn.execute_wrapper(inner_wrapper),
        ):
            with pytest.raises(QueryBlockedError):
                list(W17Article.objects.using(uni_alias).all())
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).get(code="art-1")
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).count()
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).exists()
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).aggregate(s=Sum("score"))
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).create(
                    author=author, title="Blocked", code="w17-blk-1", score=1
                )
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).filter(code="art-1").update(score=999)
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).bulk_create(
                    [W17Article(author=author, title="BB", code="w17-blk-2", score=1)]
                )
            with pytest.raises(QueryBlockedError):
                W17Article.objects.using(uni_alias).filter(code="art-1").delete()
        wsnap = stochelo.get_wire_telemetry()

        # Verify database was completely untouched
        assert W17Article.objects.using(uni_alias).count() == 4
        assert W17Article.objects.using(uni_alias).get(code="art-1").score == 80

    assert inner_calls == [], (vendor, inner_calls)
    assert outer_events.count("caught_blocked") == 9
    assert wsnap.direct_wire_executions == 0, (vendor, wsnap)
    assert wsnap.direct_wire_fallbacks == 0, (vendor, wsnap)


def test_short_circuit_wrapper_never_executes_db_or_double_invokes(backend_pair):
    vendor, _std_alias, uni_alias, _seeded = backend_pair
    conn = connections[uni_alias]
    blocked_sqls: list[str] = []
    inner_calls: list[str] = []

    def silent_blocker(execute, sql, params, many, context):
        blocked_sqls.append(sql)
        return None

    def inner_wrapper(execute, sql, params, many, context):
        inner_calls.append(sql)
        return execute(sql, params, many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with conn.execute_wrapper(silent_blocker), conn.execute_wrapper(inner_wrapper):
            assert list(W17Article.objects.using(uni_alias).all()) == []
            assert W17Article.objects.using(uni_alias).count() == 0
            assert W17Article.objects.using(uni_alias).exists() is False
            assert W17Article.objects.using(uni_alias).aggregate(s=Sum("score")) == {"s": None}
            assert W17Article.objects.using(uni_alias).filter(code="art-1").update(score=123) == 0
            assert W17Article.objects.using(uni_alias).filter(code="art-1").delete() == (0, {})
        wsnap = stochelo.get_wire_telemetry()

        # DB untouched
        assert W17Article.objects.using(uni_alias).count() == 4
        assert W17Article.objects.using(uni_alias).get(code="art-1").score == 80

    assert inner_calls == [], (vendor, inner_calls)
    # Every ORM call invoked silent_blocker exactly once (no double-invocation via cursor fallback)
    orm_blocked = [
        s for s in blocked_sqls if any(k in s.upper() for k in ("SELECT", "UPDATE", "DELETE"))
    ]
    assert len(orm_blocked) == 6, (vendor, orm_blocked)
    assert wsnap.direct_wire_executions == 0, (vendor, wsnap)


def test_db_errors_and_invalid_sql_mutation_propagate_through_apm_once(backend_pair):
    vendor, _std_alias, uni_alias, seeded = backend_pair
    conn = connections[uni_alias]
    author = seeded["authors"][0]

    # 1. IntegrityError on duplicate unique write propagates through APM wrapper once
    records: list[dict] = []
    apm = _make_apm_observer(conn, records)
    with stochelo.patch_django(), stochelo.direct_driver():
        with conn.execute_wrapper(apm):
            with pytest.raises(IntegrityError):
                with transaction.atomic(using=uni_alias):
                    W17Article.objects.using(uni_alias).create(
                        author=author, title="Dup", code="art-1", score=1
                    )
    err_records = [r for r in records if r["error"] is not None]
    assert len(err_records) == 1, (vendor, records)
    assert isinstance(err_records[0]["error"], IntegrityError)

    # 2. Wrapper mutating SELECT into invalid SQL raises DatabaseError once without double call
    bad_records: list[dict] = []
    apm_bad = _make_apm_observer(conn, bad_records)

    def break_sql(execute, sql, params, many, context):
        return execute("SELECT * FROM nonexistent_w17_table_xyz", (), many, context)

    with stochelo.patch_django(), stochelo.direct_driver():
        with conn.execute_wrapper(apm_bad), conn.execute_wrapper(break_sql):
            with pytest.raises(DatabaseError):
                list(W17Article.objects.using(uni_alias).all())
    assert len(bad_records) == 1, (vendor, bad_records)
    assert isinstance(bad_records[0]["error"], DatabaseError)


def test_capture_queries_context_and_assert_num_queries_with_execute_wrappers(backend_pair):
    vendor, std_alias, uni_alias, _seeded = backend_pair
    conn_std = connections[std_alias]
    conn_uni = connections[uni_alias]
    wrapper_seen_stock: list[str] = []
    wrapper_seen_wire: list[str] = []

    def make_prepend_comment(sink: list[str]):
        def prepend_comment(execute, sql, params, many, context):
            mutated = f"/* My comment */ {sql}"
            sink.append(mutated)
            return execute(mutated, params, many, context)

        return prepend_comment

    with CaptureQueriesContext(conn_std) as stock_ctx:
        with conn_std.execute_wrapper(make_prepend_comment(wrapper_seen_stock)):
            stock_rows = list(W17Article.objects.using(std_alias).order_by("id"))
            stock_cnt = W17Article.objects.using(std_alias).count()

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(conn_uni) as ctx:
            with conn_uni.execute_wrapper(make_prepend_comment(wrapper_seen_wire)):
                rows = list(W17Article.objects.using(uni_alias).order_by("id"))
                cnt = W17Article.objects.using(uni_alias).count()
        wsnap = stochelo.get_wire_telemetry()

    assert [r.pk for r in rows] == [r.pk for r in stock_rows]
    assert cnt == stock_cnt == 4
    assert len(ctx.captured_queries) == len(stock_ctx.captured_queries) == 2, (
        vendor,
        ctx.captured_queries,
    )
    assert len(wrapper_seen_wire) == 2
    assert all(s.startswith("/* My comment */") for s in wrapper_seen_wire)
    if vendor == "postgresql":
        assert ctx.captured_queries[0]["sql"].startswith("/* My comment */")
        assert ctx.captured_queries[1]["sql"].startswith("/* My comment */")
    assert wsnap.direct_wire_executions == 2
    assert wsnap.direct_wire_fallbacks == 0


def test_cursor_shim_attributes_and_last_executed_query(backend_pair):
    vendor, std_alias, uni_alias, _seeded = backend_pair
    for alias in (std_alias, uni_alias):
        conn = connections[alias]
        seen_last_q: list[str | None] = []

        def inspect_wrapper(execute, sql, params, many, context):
            cur = context["cursor"]
            assert isinstance(cur, _DirectWireCursorShim)
            assert cur.db == conn
            assert cur.connection == conn
            res = execute(sql, params, many, context)
            assert cur.rowcount == 4
            seen_last_q.append(conn.ops.last_executed_query(cur, sql, params))
            return res

        with stochelo.patch_django(), stochelo.direct_driver():
            with conn.execute_wrapper(inspect_wrapper):
                rows = list(W17Article.objects.using(alias).order_by("id"))
        assert len(rows) == 4
        assert len(seen_last_q) == 1, (vendor, alias)

    # Direct unit test for run_with_execute_wrappers fast path when execute_wrappers is empty
    conn_uni = connections[uni_alias]
    assert not conn_uni.execute_wrappers
    status, val = run_with_execute_wrappers(
        conn_uni, "SELECT 1", (), False, lambda s, p: [(1,)]
    )
    assert status == "wire" and val == [(1,)]


def test_microbenchmark_apm_wrapper_sqlite_and_pg(backend_pair):
    vendor, std_alias, uni_alias, seeded = backend_pair
    art0 = seeded["articles"][0]
    iterations = 80 if vendor == "postgresql" else 150

    def noop_apm(execute, sql, params, many, context):
        t0 = time.perf_counter_ns()
        try:
            return execute(sql, params, many, context)
        finally:
            _ = time.perf_counter_ns() - t0

    def bench_reads(alias: str, rounds: int = 3) -> float:
        conn = connections[alias]
        samples: list[float] = []
        with conn.execute_wrapper(noop_apm):
            for _ in range(rounds):
                t0 = time.perf_counter()
                for _i in range(iterations):
                    list(W17Article.objects.using(alias).filter(active=True).order_by("id"))
                    W17Article.objects.using(alias).get(pk=art0.pk)
                    W17Article.objects.using(alias).aggregate(total=Sum("score"))
                samples.append(time.perf_counter() - t0)
        return statistics.median(samples)

    stock_sec = bench_reads(std_alias)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        wire_sec = bench_reads(uni_alias)
        wsnap = stochelo.get_wire_telemetry()

    speedup = stock_sec / wire_sec if wire_sec > 0 else 0.0
    print(
        f"\n[APM wrapper benchmark - {vendor}] "
        f"stock={stock_sec * 1000:.2f}ms, stochelo_wire={wire_sec * 1000:.2f}ms, "
        f"speedup={speedup:.2f}x (wire_execs={wsnap.direct_wire_executions}, "
        f"wire_fallbacks={wsnap.direct_wire_fallbacks})"
    )
    assert wsnap.direct_wire_executions == iterations * 3 * 3
    assert wsnap.direct_wire_fallbacks == 0
