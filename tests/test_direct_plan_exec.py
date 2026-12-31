import copy
from contextlib import nullcontext
import datetime
from decimal import Decimal
import os
import tempfile
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-direct-plan-exec-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import connections, models, transaction
from django.db.models import Count, F, Q
from django.db.models.base import ModelState
from django.db.transaction import TransactionManagementError
from django.test.utils import CaptureQueriesContext, override_settings
import psycopg
import pytest

import stochelo
from stochelo.bridge import DeferredDbPrep
from stochelo.oplog import (
    _OPS_EMPTY,
    _deepcopy_ops,
    _has_op_kind,
    _has_op_not_in,
    _has_ops,
    _iter_ops,
    _push_op,
)
from stochelo.schema import get_native_schema
from stochelo.upserts import _has_non_defer_ops


class W11Publisher(models.Model):
    name = models.CharField(max_length=64)
    country = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_publisher"
        ordering = ["id"]


class W11Author(models.Model):
    publisher = models.ForeignKey(
        W11Publisher, null=True, on_delete=models.SET_NULL, related_name="authors"
    )
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_author"
        ordering = ["id"]


class W11PublishedBookManager(models.Manager):
    def get_queryset(self):
        return super().get_queryset().filter(published=True)


class W11Book(models.Model):
    author = models.ForeignKey(W11Author, on_delete=models.CASCADE, related_name="books")
    title = models.CharField(max_length=64)
    pages = models.IntegerField()
    published = models.BooleanField(default=True)
    rating = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("4.50"))
    created_at = models.DateTimeField(null=True)

    objects = models.Manager()
    published_only = W11PublishedBookManager()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_book"
        ordering = ["id"]


class W11UnorderedItem(models.Model):
    label = models.CharField(max_length=64)
    weight = models.IntegerField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_unordered_item"


class W11UuidItem(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=64)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w11_uuid_item"
        ordering = ["name"]


_ALL_MODELS = [
    W11Publisher,
    W11Author,
    W11Book,
    W11UnorderedItem,
    W11UuidItem,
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
        "TEST": {},
        **cfg,
    }
    connections.settings[alias] = full_cfg
    settings.DATABASES[alias] = full_cfg


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            user=os.environ.get("PGUSER", ""),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _drop_tables_pg(alias: str) -> None:
    with connections[alias].cursor() as cur:
        for model in reversed(_ALL_MODELS):
            cur.execute(f'DROP TABLE IF EXISTS "{model._meta.db_table}" CASCADE')


def _seed_dataset(alias: str) -> dict:
    p1 = W11Publisher.objects.using(alias).create(name="Pub Alpha", country="US")
    p2 = W11Publisher.objects.using(alias).create(name="Pub Beta", country="FR")
    a1 = W11Author.objects.using(alias).create(publisher=p1, name="Alice", active=True)
    a2 = W11Author.objects.using(alias).create(publisher=p2, name="Bob", active=True)
    a3 = W11Author.objects.using(alias).create(publisher=None, name="Cara", active=False)

    t0 = datetime.datetime(2025, 3, 15, 10, 30, 0, tzinfo=datetime.timezone.utc)
    books = [
        W11Book.objects.using(alias).create(
            author=a1,
            title="Alpha One",
            pages=120,
            published=True,
            rating=Decimal("4.75"),
            created_at=t0,
        ),
        W11Book.objects.using(alias).create(
            author=a1,
            title="Alpha Draft",
            pages=210,
            published=False,
            rating=Decimal("3.25"),
            created_at=t0 + datetime.timedelta(days=1),
        ),
        W11Book.objects.using(alias).create(
            author=a2,
            title="Beta Guide",
            pages=340,
            published=True,
            rating=Decimal("4.90"),
            created_at=t0 + datetime.timedelta(days=2),
        ),
        W11Book.objects.using(alias).create(
            author=a3,
            title="Cara Notes",
            pages=90,
            published=True,
            rating=Decimal("4.10"),
            created_at=None,
        ),
    ]
    items = [
        W11UnorderedItem.objects.using(alias).create(label="first_item", weight=10),
        W11UnorderedItem.objects.using(alias).create(label="second_item", weight=20),
        W11UnorderedItem.objects.using(alias).create(label="third_item", weight=30),
    ]
    u1 = W11UuidItem.objects.using(alias).create(name="uuid_alpha", active=True)
    u2 = W11UuidItem.objects.using(alias).create(name="uuid_beta", active=False)
    return {
        "publishers": [p1, p2],
        "authors": [a1, a2, a3],
        "books": books,
        "items": items,
        "uuids": [u1, u2],
    }


@pytest.fixture(scope="module", params=["sqlite", "postgres"])
def dual_backend(request):
    backend = request.param
    stock_alias = f"w11_stock_{backend}"
    uni_alias = f"w11_uni_{backend}"
    tmpdir = None

    if backend == "sqlite":
        tmpdir = tempfile.TemporaryDirectory(prefix="stochelo_w11_test_")
        db_path = os.path.join(tmpdir.name, "test.sqlite3")
        _register_alias(
            stock_alias, {"ENGINE": "django.db.backends.sqlite3", "NAME": db_path}
        )
        _register_alias(
            uni_alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_path}
        )
    else:
        if not _pg_available():
            pytest.skip("PostgreSQL test database is not available")
        pg_base = {
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "USER": os.environ.get("PGUSER", ""),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        }
        _register_alias(
            stock_alias, {"ENGINE": "django.db.backends.postgresql", **pg_base}
        )
        _register_alias(
            uni_alias, {"ENGINE": "stochelo.backends.postgresql", **pg_base}
        )
        _drop_tables_pg(stock_alias)

    with connections[stock_alias].schema_editor() as ed:
        for model in _ALL_MODELS:
            ed.create_model(model)

    data = _seed_dataset(stock_alias)
    try:
        yield backend, stock_alias, uni_alias, data
    finally:
        stochelo.close_direct_connections()
        if backend == "postgres":
            try:
                _drop_tables_pg(stock_alias)
            except Exception:
                pass
        for alias in (stock_alias, uni_alias):
            try:
                connections[alias].close()
            except Exception:
                pass
            try:
                del connections[alias]
            except Exception:
                pass
            connections.settings.pop(alias, None)
            settings.DATABASES.pop(alias, None)
        if tmpdir is not None:
            tmpdir.cleanup()


@pytest.mark.parametrize("flat", [False, True])
def test_sqlite_direct_text_preserves_unicode_and_declines_invalid_utf8(flat):
    from contextlib import closing

    from stochelo.wire import COERCE_NONE, COERCE_STR, RustSqliteSession

    with closing(RustSqliteSession(":memory:")) as session:
        sql = "SELECT 'first' UNION ALL SELECT CAST(%s AS TEXT)"
        for tag in (COERCE_NONE, COERCE_STR):
            for data in (b"", "naïve\0猫🌐".encode(), b"bad\xff", b"\xed\xa0\x80", b"after"):
                rows = session.exec_values_list(sql, (data,), bytes([tag]), flat)
                try:
                    text = data.decode()
                except UnicodeDecodeError:
                    assert rows is None
                else:
                    assert rows == (["first", text] if flat else [("first",), (text,)])


def test_sqlite_plan_and_sql_reads_rebind_cached_placeholders():
    from contextlib import closing

    from stochelo.wire import COERCE_NONE, RustSqliteSession

    with stochelo.patch_django(), closing(RustSqliteSession(":memory:")) as session:
        session.exec_write("CREATE TABLE stochelo_w11_publisher (id INTEGER PRIMARY KEY, name TEXT, country TEXT)", ())
        session.exec_write("INSERT INTO stochelo_w11_publisher VALUES (1, 'Alpha', 'US'), (2, 'Beta', 'FR')", ())
        coercions = bytes([COERCE_NONE])
        for country, expected in (("US", ["Alpha"]), ("FR", ["Beta"]), ("%s", []), ("US", ["Alpha"])):
            query = W11Publisher.objects.filter(country=country).values_list("name", flat=True)
            plan = query._native_plan
            _, sql, params = plan.compile_select("sqlite")
            assert session.exec_plan_values_list(plan, coercions, True, None, False) == expected
            assert session.exec_values_list(sql, (), coercions, True) is None
            assert session.exec_values_list(sql, params, coercions, True) == expected


def test_direct_plan_select_count_exists_first_last_parity(dual_backend):
    _backend, stock_alias, uni_alias, data = dual_backend
    books = data["books"]

    def _run_queries(alias: str) -> dict:
        qs_models = list(
            W11Book.objects.using(alias).filter(published=True).order_by("id")
        )
        qs_sr1 = list(
            W11Book.objects.using(alias)
            .select_related("author")
            .order_by("id")
        )
        qs_sr2 = list(
            W11Book.objects.using(alias)
            .select_related("author__publisher")
            .order_by("id")
        )
        qs_vals = list(
            W11Book.objects.using(alias)
            .filter(pages__gte=100)
            .order_by("id")
            .values("id", "title", "pages", "rating")
        )
        qs_vals_join = list(
            W11Book.objects.using(alias)
            .filter(published=True)
            .order_by("id")
            .values("title", "author__name")
        )
        qs_vlist = list(
            W11Book.objects.using(alias)
            .filter(published=True)
            .order_by("-pages")
            .values_list("title", "pages")
        )
        qs_vlist_flat = list(
            W11Book.objects.using(alias)
            .filter(published=True)
            .order_by("id")
            .values_list("title", flat=True)
        )
        cnt_match = W11Book.objects.using(alias).filter(published=True).count()
        cnt_zero = W11Book.objects.using(alias).filter(pages__gt=9999).count()
        ex_true = W11Book.objects.using(alias).filter(published=True).exists()
        ex_false = W11Book.objects.using(alias).filter(pages__gt=9999).exists()

        ord_first = W11Book.objects.using(alias).filter(published=True).order_by("pages").first()
        ord_last = W11Book.objects.using(alias).filter(published=True).order_by("pages").last()
        ord_none = W11Book.objects.using(alias).filter(pages__gt=9999).first()

        unord_first = W11UnorderedItem.objects.using(alias).first()
        unord_last = W11UnorderedItem.objects.using(alias).last()
        sr_first = (
            W11Book.objects.using(alias)
            .select_related("author")
            .filter(published=True)
            .order_by("pages")
            .first()
        )
        val_first = (
            W11Book.objects.using(alias)
            .filter(published=True)
            .order_by("pages")
            .values("title", "pages")
            .first()
        )
        vflat_last = (
            W11Book.objects.using(alias)
            .filter(published=True)
            .order_by("pages")
            .values_list("title", flat=True)
            .last()
        )

        return {
            "models": [(b.pk, b.title, b.pages, b.published, b.rating) for b in qs_models],
            "sr1": [(b.pk, b.author.name, b.author.active) for b in qs_sr1],
            "sr2": [
                (
                    b.pk,
                    b.author.name,
                    b.author.publisher.name if b.author.publisher is not None else None,
                )
                for b in qs_sr2
            ],
            "vals": qs_vals,
            "vals_join": qs_vals_join,
            "vlist": qs_vlist,
            "vlist_flat": qs_vlist_flat,
            "cnt_match": cnt_match,
            "cnt_zero": cnt_zero,
            "ex_true": ex_true,
            "ex_false": ex_false,
            "ord_first": ord_first.pk if ord_first else None,
            "ord_last": ord_last.pk if ord_last else None,
            "ord_none": ord_none,
            "unord_first": unord_first.pk if unord_first else None,
            "unord_last": unord_last.pk if unord_last else None,
            "sr_first": (sr_first.pk, sr_first.author.name) if sr_first else None,
            "val_first": val_first,
            "vflat_last": vflat_last,
        }

    expected = _run_queries(stock_alias)

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        actual = _run_queries(uni_alias)
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert actual == expected
    assert snap.fallback_executions == 0
    assert snap.native_executions == 19
    assert wsnap.direct_wire_executions == 19
    assert wsnap.direct_wire_fallbacks == 0
    assert len(books) == 4


def test_first_last_resolve_only_requested_locks_and_projections(dual_backend, monkeypatch):
    from django.db import transaction
    import stochelo.patch as patch

    _, _, alias, data = dual_backend
    books = data["books"]
    projections = []
    locks = []
    projection = patch._resolve_deferred_projection
    resolve_lock = patch._resolve_for_update_exec

    def observe_projection(*args, **kwargs):
        projections.append(args[1])
        return projection(*args, **kwargs)

    def observe_lock(*args, **kwargs):
        locks.append(args[0])
        return resolve_lock(*args, **kwargs)

    monkeypatch.setattr(patch, "_resolve_deferred_projection", observe_projection)
    monkeypatch.setattr(patch, "_resolve_for_update_exec", observe_lock)
    with stochelo.patch_django(), stochelo.direct_driver():
        ordered = W11Book.objects.using(alias).order_by("pk")
        assert ordered.first() == books[0]
        assert ordered.last() == books[-1]
        assert ordered.values_list("title", flat=True).first() == books[0].title
        assert not projections and not locks
        assert "pages" in ordered.only("title").last().get_deferred_fields()
        assert "author" in ordered.select_related("author").first()._state.fields_cache
        assert len(projections) == 2
        with transaction.atomic(using=alias):
            assert ordered.select_for_update().first() == books[0]
        assert len(locks) == 1


def test_values_list_uses_its_own_plan_reader(dual_backend, monkeypatch):
    import stochelo.patch as patch

    _, stock, native, _ = dual_backend

    def read(alias):
        books = W11Book.objects.using(alias)
        rows = books.order_by("pages").values_list("author__name", "rating", "published")
        ratings = books.order_by().values_list("rating", flat=True)
        return list(rows), rows.all().first(), rows.last(), ratings.first(), ratings.last()

    expected = read(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        generic = patch.try_execute_wire_plan_select
        calls = []

        def observe(*args, **kwargs):
            calls.append(args[3])
            return generic(*args, **kwargs)

        monkeypatch.setattr(patch, "try_execute_wire_plan_select", observe)
        stochelo.reset_wire_telemetry()
        assert read(native) == expected
        assert stochelo.get_wire_telemetry().direct_wire_executions == 5
        assert not calls
        with CaptureQueriesContext(connections[native]) as queries:
            assert read(native) == expected
        assert len(queries) == 5


def test_direct_plan_empty_short_circuit_telemetry(dual_backend):
    _backend, _stock_alias, uni_alias, _data = dual_backend

    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()

        assert list(W11Book.objects.using(uni_alias).none()) == []
        assert list(W11Book.objects.using(uni_alias).filter(id__in=[])) == []
        assert W11Book.objects.using(uni_alias).none().count() == 0
        assert W11Book.objects.using(uni_alias).filter(id__in=[]).exists() is False
        assert W11Book.objects.using(uni_alias).none().first() is None
        assert list(W11Book.objects.using(uni_alias).none().values("id", "title")) == []
        assert list(W11Book.objects.using(uni_alias).none().values_list("title", flat=True)) == []

        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()

    assert snap.fallback_executions == 0
    assert snap.native_executions == 7
    assert snap.native_empty_short_circuits == 7
    assert wsnap.direct_wire_executions == 0
    assert wsnap.direct_wire_fallbacks == 0


@pytest.mark.parametrize("shape", ["none", "empty_in"])
def test_empty_plan_reads_leave_connections_untouched(dual_backend, shape):
    _backend, stock_alias, uni_alias, _data = dual_backend

    def read(alias):
        books = W11Book.objects.using(alias)
        empty = books.none() if shape == "none" else books.filter(pk__in=[])
        assert empty.count() == 0
        assert not empty.exists()
        assert empty.first() is None
        assert empty.last() is None
        with pytest.raises(W11Book.DoesNotExist):
            empty.get()
        assert empty.in_bulk() == {}
        assert list(empty.values("title")) == []
        assert list(empty.values_list("pk", flat=True)) == []
        assert list(empty) == []

    def exercise(alias):
        conn = connections[alias]
        conn.close()
        assert conn.connection is None
        read(alias)
        assert conn.connection is None
        with transaction.atomic(using=alias):
            transaction.set_rollback(True, using=alias)
            read(alias)
            assert transaction.get_rollback(using=alias)
            with pytest.raises(TransactionManagementError):
                W11Book.objects.using(alias).count()
        assert W11Book.objects.using(alias).exists()

    exercise(stock_alias)
    with stochelo.patch_django(), stochelo.direct_driver():
        stochelo.reset_wire_telemetry()
        exercise(uni_alias)
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1


@pytest.mark.parametrize("direct", [False, True])
def test_empty_projected_aggregate_uses_declared_defaults(dual_backend, direct):
    _backend, stock_alias, uni_alias, _data = dual_backend

    class DatabaseCount(Count):
        empty_result_set_value = NotImplemented

    def exercise(alias):
        conn = connections[alias]
        books = W11Book.objects.using(alias)

        def read():
            missing = books.order_by().filter(pk__in=[])
            other = books.order_by().filter(title__in=[])
            for empty in (
                books[:0], books[1:1], books.none().distinct(),
                missing.union(other), missing.union(other, all=True),
                books.order_by().intersection(missing), missing.difference(books.order_by()),
            ):
                result = empty.aggregate(total=Count("pk"), pages=models.Sum("pages", default=7))
                assert result == {"total": 0, "pages": 7}

        conn.close()
        read()
        assert conn.connection is None
        with transaction.atomic(using=alias):
            transaction.set_rollback(True, using=alias)
            read()
            with pytest.raises(TransactionManagementError):
                books.none().distinct().aggregate(total=DatabaseCount("pk"))

    exercise(stock_alias)
    with stochelo.patch_django(), stochelo.direct_driver() if direct else nullcontext():
        exercise(uni_alias if direct else stock_alias)


@pytest.mark.parametrize("scope", ["class", "instance"])
def test_direct_driver_respects_ensure_connection_on_open_connections(dual_backend, monkeypatch, scope):
    from django.db.backends.base.base import BaseDatabaseWrapper

    _, stock, unified, data = dual_backend
    book = data["books"][0]

    def reject(*args):
        raise RuntimeError("connection hook called")

    with stochelo.patch_django(), stochelo.direct_driver():
        for alias in (stock, unified):
            conn = connections[alias]
            manager = W11Book.objects.db_manager(alias)
            conn.ensure_connection()
            with monkeypatch.context() as hooks:
                if scope == "class":
                    hooks.setattr(BaseDatabaseWrapper, "ensure_connection", reject)
                else:
                    hooks.setitem(conn.__dict__, "ensure_connection", reject)
                stochelo.reset_wire_telemetry()
                assert list(manager.filter(pk__in=[])) == []
                with pytest.raises(RuntimeError, match="connection hook called"):
                    manager.get(pk=book.pk)
                with pytest.raises(RuntimeError, match="connection hook called"):
                    manager.filter(pk=book.pk).update(title=book.title)
                with pytest.raises(RuntimeError, match="connection hook called"):
                    manager.count()
                assert stochelo.get_wire_telemetry().direct_wire_executions == 0
            stochelo.reset_wire_telemetry()
            assert manager.get(pk=book.pk) == book
            assert stochelo.get_wire_telemetry().direct_wire_executions == 1


def test_direct_driver_respects_django_testcase_connection_wrapper(dual_backend, monkeypatch):
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.test import SimpleTestCase
    from django.test.testcases import DatabaseOperationForbidden

    _, _, alias, data = dual_backend
    manager = W11Book.objects.db_manager(alias)
    book = data["books"][0]
    connections[alias].ensure_connection()
    with stochelo.patch_django(), stochelo.direct_driver():
        original = BaseDatabaseWrapper.ensure_connection
        wrapped = SimpleTestCase.ensure_connection_patch_method()
        monkeypatch.setattr(BaseDatabaseWrapper, "ensure_connection", wrapped)
        stochelo.reset_wire_telemetry()
        assert manager.get(pk=book.pk) == book
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1

        connections[alias].close()
        with pytest.raises(DatabaseOperationForbidden):
            manager.get(pk=book.pk)
        assert connections[alias].connection is None
        monkeypatch.setattr(BaseDatabaseWrapper, "ensure_connection", original)
        connections[alias].ensure_connection()

        def reject(self):
            raise RuntimeError("wrapped connection hook")

        monkeypatch.setattr(BaseDatabaseWrapper, "ensure_connection", reject)
        wrapped = SimpleTestCase.ensure_connection_patch_method()
        monkeypatch.setattr(BaseDatabaseWrapper, "ensure_connection", wrapped)
        with pytest.raises(RuntimeError, match="wrapped connection hook"):
            manager.get(pk=book.pk)


def test_manager_pk_keeps_cursor_semantics_without_creating_a_queryset(dual_backend, monkeypatch):
    from django.db import transaction
    from django.db.transaction import TransactionManagementError
    import stochelo.patch as patch

    _, stock, unified, data = dual_backend
    book = data["books"][0]
    item = data["uuids"][0]
    created = []
    track = patch.track_queryset

    def observe(qs):
        created.append(type(qs))
        return track(qs)

    with stochelo.patch_django():
        monkeypatch.setattr(patch, "track_queryset", observe)
        for alias in (stock, unified):
            manager = W11Book.objects.db_manager(alias)
            stochelo.reset_telemetry()
            stochelo.reset_wire_telemetry()
            with CaptureQueriesContext(connections[alias]) as logged:
                loaded = manager.get(pk=book.pk)
                assert loaded._state.db == alias
                assert (loaded.rating, loaded.created_at) == (book.rating, book.created_at)
                assert W11UuidItem.objects.db_manager(alias).get(id=item.pk).pk == item.pk
                with pytest.raises(W11Book.DoesNotExist):
                    manager.get(pk=-1)
            assert len(logged) == stochelo.get_telemetry().native_executions == 3
            assert stochelo.get_wire_telemetry().direct_wire_executions == 0
            assert not created
            with pytest.raises(W11Book.DoesNotExist):
                manager.get(pk=None)
            with transaction.atomic(using=alias):
                transaction.set_rollback(True, using=alias)
                with pytest.raises(TransactionManagementError):
                    manager.get(pk=book.pk)
        hidden = next(row for row in data["books"] if not row.published)
        with pytest.raises(W11Book.DoesNotExist):
            W11Book.published_only.db_manager(stock).get(pk=hidden.pk)


def test_direct_manager_get_on_standard_backends(dual_backend, monkeypatch):
    from django.db import transaction
    from stochelo import patch

    _, stock, _, data = dual_backend
    manager = W11Book.objects.db_manager(stock)
    conn = connections[stock]
    book = data["books"][0]
    item = data["uuids"][0]
    created = []
    track = patch.track_queryset

    def observe(qs):
        created.append(type(qs))
        return track(qs)

    with stochelo.patch_django(), stochelo.direct_driver():
        monkeypatch.setattr(patch, "track_queryset", observe)
        stochelo.reset_wire_telemetry()
        loaded = manager.get(pk=book.pk)
        assert loaded._state.db == stock
        assert (loaded.rating, loaded.created_at) == (book.rating, book.created_at)
        assert W11UuidItem.objects.db_manager(stock).get(id=item.pk) == item
        with pytest.raises(W11Book.DoesNotExist):
            manager.get(pk=-1)
        assert stochelo.get_wire_telemetry().direct_wire_executions == 3
        assert not created
        with CaptureQueriesContext(conn) as queries:
            assert manager.get(id=book.pk) == book
        assert len(queries) == 1
        with transaction.atomic(using=stock):
            manager.filter(pk=book.pk).update(title="uncommitted")
            stochelo.reset_wire_telemetry()
            assert manager.get(pk=book.pk).title == "uncommitted"
            assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 1
            transaction.set_rollback(True, using=stock)
        assert manager.get(pk=book.pk).title == book.title


def test_default_manager_pk_skips_unused_queryset(dual_backend, monkeypatch):
    from django.db import transaction
    from django.db.transaction import TransactionManagementError
    import stochelo.patch as patch

    _, _, alias, data = dual_backend
    conn = connections[alias]
    book = data["books"][0]
    manager = W11Book.objects.db_manager(alias)
    original = models.Manager.get
    created = []
    track = patch.track_queryset

    def observe(qs):
        created.append(type(qs))
        return track(qs)

    with stochelo.patch_django(), stochelo.direct_driver():
        monkeypatch.setattr(patch, "track_queryset", observe)
        stochelo.reset_wire_telemetry()
        assert manager.get(pk=book.pk)._state.db == alias
        assert manager.get(id=book.pk) == book
        with pytest.raises(W11Book.DoesNotExist, match="W11Book matching query does not exist"):
            manager.get(pk=-1)
        item = data["uuids"][0]
        assert W11UuidItem.objects.db_manager(alias).get(id=item.pk) == item
        assert stochelo.get_wire_telemetry().direct_wire_executions == 4
        assert not created
        assert manager.get(pk=book.pk, id=book.pk) == book
        assert created
        created.clear()
        with CaptureQueriesContext(conn) as logged:
            assert manager.get(pk=book.pk) == book
        assert len(logged) == 1
        assert created
        with transaction.atomic(using=alias):
            transaction.set_rollback(True, using=alias)
            with pytest.raises(TransactionManagementError):
                manager.get(pk=book.pk)
    assert models.Manager.get is original


def test_manager_pk_respects_routing_and_custom_lookups(dual_backend, monkeypatch):
    from django.db import router
    from django.db.models.lookups import Exact
    import stochelo.patch as patch

    _, _, alias, data = dual_backend
    book = data["books"][0]
    calls = []

    def route(model, **hints):
        calls.append((model, hints))
        return alias

    class NeverEqual(Exact):
        def as_sql(self, compiler, connection):
            return "0 = 1", ()

    with stochelo.patch_django(), stochelo.direct_driver():
        monkeypatch.setattr(router, "db_for_read", route)
        assert W11Book.objects.get(pk=book.pk) == book
        assert calls == [(W11Book, {})]
        calls.clear()
        assert W11Book.objects.db_manager(hints={"instance": book}).get(pk=book.pk) == book
        assert calls == [(W11Book, {"instance": book})]
        manager = W11Book.objects.db_manager(alias)
        key_field = W11Book._meta.pk
        key_field.register_lookup(NeverEqual)
        try:
            with pytest.raises(W11Book.DoesNotExist):
                manager.get(pk=book.pk)
        finally:
            key_field._unregister_lookup(NeverEqual)
        attempts = []

        def decline(*args, **kwargs):
            attempts.append(args[2])
            return False, None

        monkeypatch.setattr(patch, "try_execute_wire_get_pk", decline)
        assert manager.get(pk=book.pk) == book
        assert attempts == [book.pk]
        monkeypatch.setattr(manager, "get_queryset", lambda: W11Book.objects.using(alias).none())
        with pytest.raises(W11Book.DoesNotExist):
            manager.get(pk=book.pk)


def test_exact_get_composes_filter_ordering_and_limit(dual_backend):
    backend, _, alias, _ = dual_backend
    with stochelo.patch_django():
        books = W11Book.objects.using(alias).filter(pages__gt=50).order_by("-pages", "id")
        plan = books.values_list("title", flat=True)[1:4]._native_plan
        original = plan.compile_select(backend)
        for clear, limit in ((True, 2), (False, 10), (True, 0)):
            filtered = plan.with_simple_eq_filter(None, "published", True, False)
            if clear:
                filtered = filtered.with_order_by([])
            expected = filtered.with_slice(0, limit)
            result = plan.with_exact_get(None, "published", True, clear, limit)
            assert result.compile_select(backend) == expected.compile_select(backend)
            assert result.is_known_empty() == expected.is_known_empty()
            assert plan.compile_select(backend) == original


def test_exact_get_preserves_a_reusable_projection(dual_backend):
    _, _, alias, data = dual_backend
    expected = [book.title for book in sorted(data["books"], key=lambda book: -book.pages)]
    with stochelo.patch_django(), stochelo.direct_driver():
        books = W11Book.objects.using(alias).filter(pages__gt=50).order_by("-pages")
        titles = books.values_list("title", flat=True)
        item = data["uuids"][0]
        stochelo.reset_wire_telemetry()
        assert titles.get(published=False) == data["books"][1].title
        with pytest.raises(W11Book.DoesNotExist):
            titles.get(pk=None)
        with pytest.raises(W11Book.MultipleObjectsReturned):
            titles.get(published=True)
        names = W11UuidItem.objects.using(alias).values("name")
        assert names.get(pk=item.pk) == {"name": item.name}
        assert list(titles) == expected
        stats = stochelo.get_wire_telemetry()
        assert stats.direct_wire_executions == 5
        assert stats.direct_wire_fallbacks == 0


def test_direct_get_pk_and_guards_parity(dual_backend):
    _backend, stock_alias, uni_alias, data = dual_backend
    pub_book = data["books"][0]
    draft_book = data["books"][1]
    author_alice = data["authors"][0]
    u1, u2 = data["uuids"]

    with stochelo.patch_django(), stochelo.direct_driver():
        # 1. int PK hit (via pk= and id=)
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        got_pk = W11Book.objects.using(uni_alias).get(pk=pub_book.pk)
        got_id = W11Book.objects.using(uni_alias).get(id=pub_book.pk)
        assert got_pk.pk == pub_book.pk and got_pk.title == pub_book.title
        assert got_id.pk == pub_book.pk and got_id.rating == pub_book.rating
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions == 2
        assert wsnap.direct_wire_executions == 2
        assert wsnap.direct_wire_fallbacks == 0

        # 2. DoesNotExist on int PK and pk=None
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with pytest.raises(W11Book.DoesNotExist):
            W11Book.objects.using(uni_alias).get(pk=999999)
        with pytest.raises(W11Book.DoesNotExist):
            W11Book.objects.using(uni_alias).get(pk=None)
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()
        assert snap.fallback_executions == 0
        assert wsnap.direct_wire_executions == 2

        # 3. MultipleObjectsReturned on non-PK column
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        with pytest.raises(W11Book.MultipleObjectsReturned) as exc_info:
            W11Book.objects.using(uni_alias).get(published=True)
        assert "it returned 3!" in str(exc_info.value)
        assert stochelo.get_telemetry().fallback_executions == 0
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1

        # 4. UUID PK hit, miss, filtered, and CaptureQueriesContext
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        got_u1 = W11UuidItem.objects.using(uni_alias).get(pk=u1.pk)
        assert got_u1.pk == u1.pk and got_u1.name == u1.name
        with pytest.raises(W11UuidItem.DoesNotExist):
            W11UuidItem.objects.using(uni_alias).get(pk=uuid.uuid4())
        snap = stochelo.get_telemetry()
        wsnap = stochelo.get_wire_telemetry()
        assert snap.fallback_executions == 0
        assert wsnap.direct_wire_executions == 2

        with pytest.raises(W11UuidItem.DoesNotExist):
            W11UuidItem.objects.using(uni_alias).filter(active=True).get(pk=u2.pk)
        got_u2_filtered = W11UuidItem.objects.using(uni_alias).filter(active=False).get(pk=u2.pk)
        assert got_u2_filtered.pk == u2.pk

        # 5. Filtered queryset and custom manager must NOT bypass filters via get_pk
        with pytest.raises(W11Book.DoesNotExist):
            W11Book.objects.using(uni_alias).filter(published=False).get(pk=pub_book.pk)
        with pytest.raises(W11Book.DoesNotExist):
            W11Book.published_only.using(uni_alias).get(pk=draft_book.pk)
        got_pub_mgr = W11Book.published_only.using(uni_alias).get(pk=pub_book.pk)
        assert got_pub_mgr.pk == pub_book.pk

        # 6. select_related, prefetch_related, and _known_related_objects parity
        got_sr = W11Book.objects.using(uni_alias).select_related("author").get(pk=pub_book.pk)
        assert "author" in got_sr._state.fields_cache
        assert got_sr.author.name == "Alice"

        got_pf = (
            W11Author.objects.using(uni_alias)
            .prefetch_related("books")
            .get(pk=author_alice.pk)
        )
        assert "books" in getattr(got_pf, "_prefetched_objects_cache", {})
        assert len(list(got_pf.books.all())) == 2

        alice_uni = W11Author.objects.using(uni_alias).get(pk=author_alice.pk)
        got_rel = alice_uni.books.using(uni_alias).get(pk=pub_book.pk)
        assert got_rel._state.fields_cache.get("author") is alice_uni

        # 7. CaptureQueriesContext logs every query while staying on direct wire
        stochelo.reset_wire_telemetry()
        with CaptureQueriesContext(connections[uni_alias]) as ctx:
            got_cap = W11Book.objects.using(uni_alias).get(pk=pub_book.pk)
            got_u_cap = W11UuidItem.objects.using(uni_alias).get(pk=u1.pk)
        assert got_cap.pk == pub_book.pk
        assert got_u_cap.pk == u1.pk
        assert len(ctx.captured_queries) == 2
        assert stochelo.get_wire_telemetry().direct_wire_executions == 2
        assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

        # 8. execute_wrappers bypasses fused SQL-less plan and stays on direct wire
        wrapped_calls = []

        def _wrapper(execute, sql, params, many, context):
            wrapped_calls.append(sql)
            return execute(sql, params, many, context)

        stochelo.reset_wire_telemetry()
        with connections[uni_alias].execute_wrapper(_wrapper):
            got_w = W11Book.objects.using(uni_alias).get(pk=pub_book.pk)
        assert got_w.pk == pub_book.pk
        assert len(wrapped_calls) == 1
        wsnap_wrap = stochelo.get_wire_telemetry()
        assert wsnap_wrap.direct_wire_executions == 1
        assert wsnap_wrap.direct_wire_fallbacks == 0

        # 9. DEBUG=True logs queries while staying on direct wire
        stochelo.reset_wire_telemetry()
        with override_settings(DEBUG=True):
            connections[uni_alias].queries_log.clear()
            got_dbg = W11Book.objects.using(uni_alias).get(pk=pub_book.pk)
            assert got_dbg.pk == pub_book.pk
            assert len(connections[uni_alias].queries) == 1
        assert stochelo.get_wire_telemetry().direct_wire_executions == 1
        assert stochelo.get_wire_telemetry().direct_wire_fallbacks == 0

        # 10. Shadow mode parity
        with stochelo.shadow_check(sample_rate=1.0, on_mismatch="raise"):
            got_shadow = W11Book.objects.using(uni_alias).get(pk=pub_book.pk)
            assert got_shadow.pk == pub_book.pk

    # Cross-check against stock alias
    assert W11Book.objects.using(stock_alias).get(pk=pub_book.pk).title == pub_book.title


def test_sqlite_primary_key_sql_uses_schema_columns_and_fresh_values():
    from contextlib import closing

    from stochelo._native import NativeSchema
    from stochelo.wire import COERCE_NONE, RustSqliteSession

    table = "book shelf"
    columns = [("book id", False), ("title", False)]
    schema = NativeSchema(table, columns, [], "book id")
    reversed_schema = NativeSchema(table, columns[::-1], [], "book id")
    with closing(RustSqliteSession(":memory:")) as session:
        session.exec_write('CREATE TABLE "book shelf" ("book id" INTEGER PRIMARY KEY, title TEXT)', ())
        session.exec_write('INSERT INTO "book shelf" VALUES (1, %s), (2, %s)', ("first", "second"))

        def read(projection, key, pk="book id"):
            return session.exec_plan_get_pk_rows(table, pk, projection, key, bytes([COERCE_NONE] * 2))

        assert read(schema, 1) == [(1, "first")]
        assert read(schema, 2) == [(2, "second")]
        assert read(reversed_schema, 1) == [("first", 1)]
        assert read(schema, 3) == []
        assert read(schema, 1, pk="title") is None
        assert read(("title", "book id"), 2) == [("second", 2)]


def test_direct_rust_session_exec_plan_methods_and_fallbacks(dual_backend):
    backend, _stock_alias, uni_alias, data = dual_backend
    pub_book = data["books"][0]

    with stochelo.patch_django(), stochelo.direct_driver():
        conn = connections[uni_alias]
        conn.ensure_connection()
        session = conn._stochelo_rust_session
        assert session is not None

        schema = get_native_schema(W11Book)
        from stochelo.wire import _get_model_wire_meta_hybrid

        eligible, coercions_b, use_inline, _ = _get_model_wire_meta_hybrid(schema, conn)
        assert eligible

        # Direct exec_plan_get_pk
        pk_rows = session.exec_plan_get_pk(
            schema.table,
            schema.pk_spec.column,
            schema.columns,
            pub_book.pk,
            W11Book,
            ModelState,
            uni_alias,
            schema.attnames,
            coercions_b,
            use_inline,
        )
        assert pk_rows is not None and len(pk_rows) == 1
        assert pk_rows[0].pk == pub_book.pk and pk_rows[0].title == pub_book.title

        # Direct exec_plan_count / exec_plan_exists / exec_plan_first
        plan = W11Book.objects.using(uni_alias).filter(published=True)._native_plan
        assert session.exec_plan_count(plan) == 3
        assert session.exec_plan_exists(plan) is True
        first_rows = session.exec_plan_first(
            plan,
            None,
            False,
            W11Book,
            ModelState,
            uni_alias,
            schema.attnames,
            coercions_b,
            use_inline,
        )
        assert first_rows is not None and len(first_rows) == 1
        assert first_rows[0].pk == pub_book.pk

        # DeferredDbPrep param in plan -> Rust returns None cleanly so Python falls back
        deferred_val = DeferredDbPrep(schema.fields_by_lookup_name["title"].field, "Alpha One", "exact")
        deferred_plan = W11Book.objects.using(uni_alias).all()._native_plan.with_simple_eq_filter(
            None, "title", deferred_val, False
        )
        assert (
            session.exec_plan_models(
                deferred_plan,
                W11Book,
                ModelState,
                uni_alias,
                schema.attnames,
                coercions_b,
                use_inline,
            )
            is None
        )
        assert session.exec_plan_count(deferred_plan) is None
        assert session.exec_plan_exists(deferred_plan) is None

        # On PG with USE_TZ=True, naive datetime param must decline cleanly (return None)
        if backend == "postgres":
            naive_dt = datetime.datetime(2025, 3, 15, 10, 30, 0)
            naive_plan = W11Book.objects.using(uni_alias).all()._native_plan.with_simple_eq_filter(
                None, "created_at", naive_dt, False
            )
            with override_settings(USE_TZ=True):
                assert session.exec_plan_count(naive_plan) is None
                assert session.exec_plan_exists(naive_plan) is None


def test_persistent_oplog_materialization_sharing_deepcopy_and_upserts(dual_backend):
    _backend, stock_alias, uni_alias, _data = dual_backend

    # Unit-level algebraic invariants of oplog helpers
    assert _iter_ops(_OPS_EMPTY) == ()
    assert not _has_ops(_OPS_EMPTY)
    o1 = _push_op(_OPS_EMPTY, "filter", {"a": 1})
    o2 = _push_op(o1, "order_by", ("id",))
    o3 = _push_op(o2, "only", ("title",))
    assert _has_ops(o3)
    assert _iter_ops(o3) == (
        ("filter", {"a": 1}),
        ("order_by", ("id",)),
        ("only", ("title",)),
    )
    assert _has_op_kind(o3, ("order_by",)) is True
    assert _has_op_kind(o3, ("annotate", "alias")) is False
    assert _has_op_not_in(_push_op(_OPS_EMPTY, "only", ("id",)), ("only", "defer")) is False
    assert _has_op_not_in(o3, ("only", "defer")) is True

    # Deep copy of a 1500-op chain runs iteratively with zero RecursionError and isolates payloads
    deep_ops = _OPS_EMPTY
    for i in range(1500):
        deep_ops = _push_op(deep_ops, "filter", [i])
    copied_ops = _deepcopy_ops(deep_ops, {})
    orig_seq = _iter_ops(deep_ops)
    copy_seq = _iter_ops(copied_ops)
    assert len(copy_seq) == 1500
    assert copy_seq == orig_seq
    copy_seq[0][1].append(999)
    assert orig_seq[0][1] == [0]

    # End-to-end QuerySet chaining (16+ ops), structural sharing, deepcopy, and materialization parity
    def _build_long_chain(alias: str):
        return (
            W11Book.objects.using(alias)
            .filter(pages__gte=50)
            .exclude(title="Nonexistent")
            .filter(Q(published=True) | Q(pages__gt=200))
            .filter(author__name__isnull=False)
            .exclude(pages__lt=10)
            .filter(rating__gte=Decimal("3.00"))
            .annotate(extra_pages=F("pages") + 1)
            .annotate(author_cnt=Count("author"))
            .select_related("author")
            .order_by("pages", "id")
            .reverse()
            .order_by("-pages", "id")
            .defer("created_at")
            .only("id", "title", "pages", "author_id", "published", "rating")
            .distinct()
            .filter(pages__lte=500)[:3]
        )

    stock_qs = _build_long_chain(stock_alias)
    expected_rows = [(b.pk, b.title, b.pages, b.extra_pages) for b in stock_qs]
    expected_sql = str(stock_qs.query)

    with stochelo.patch_django(), stochelo.direct_driver():
        native_qs = _build_long_chain(uni_alias)
        assert len(_iter_ops(native_qs._native_ops)) >= 16

        # Structural sharing across branches
        base = W11Book.objects.using(uni_alias).filter(published=True)
        b1 = base.filter(pages__gt=100)
        b2 = base.filter(pages__lte=100)
        assert b1._native_ops[0] is base._native_ops
        assert b2._native_ops[0] is base._native_ops
        assert [b.title for b in b1] == ["Alpha One", "Beta Guide"]
        assert [b.title for b in b2] == ["Cara Notes"]

        # Deepcopy of native QuerySet keeps cons-cell ops independent
        dc_qs = copy.deepcopy(native_qs)
        assert dc_qs._native_ops is not native_qs._native_ops
        assert _iter_ops(dc_qs._native_ops) == _iter_ops(native_qs._native_ops)

        # Force _materialize_django_query via .query and verify identical SQL and rows
        materialized_sql = str(dc_qs.query)
        assert materialized_sql == expected_sql
        assert [(b.pk, b.title, b.pages, b.extra_pages) for b in dc_qs] == expected_rows

        # Verify upserts._has_non_defer_ops with cons-cell _native_ops
        defer_only_qs = W11Book.objects.using(uni_alias).only("id", "title").defer("rating")
        assert _has_non_defer_ops(defer_only_qs, defer_only_qs._native_plan) is False
        filtered_qs = defer_only_qs.filter(published=True)
        assert _has_non_defer_ops(filtered_qs, filtered_qs._native_plan) is True
