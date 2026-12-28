from contextlib import nullcontext
from decimal import Decimal
import os

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import DatabaseError, connections, models
from django.db.models import (
    Avg,
    BooleanField,
    Case,
    Count,
    DecimalField,
    Exists,
    ExpressionWrapper,
    F,
    FloatField,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    Sum,
    TextField,
    When,
    Window,
)
from django.db.models.expressions import Col
from django.db.models.fields.json import KT, KeyTextTransform, KeyTransform
from django.db.models.functions import Cast, Coalesce, FirstValue, Length, Lower, NullIf, Substr
import pytest

import stochelo


class EajTarget(models.Model):
    label = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_eaj_target"
        ordering = ["id"]


class EajDocument(models.Model):
    code = models.CharField(max_length=64)
    body = models.TextField(default="")
    target = models.ForeignKey(
        EajTarget, null=True, on_delete=models.SET_NULL, related_name="documents"
    )
    meta = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_eaj_document"
        ordering = ["id"]


class EajEntry(models.Model):
    group = models.CharField(max_length=32)
    title = models.CharField(max_length=128)
    subtitle = models.CharField(max_length=128, default="")
    code = models.CharField(max_length=32)
    checksum = models.CharField(max_length=64, null=True)
    description = models.TextField(default="")
    notes = models.TextField(null=True)
    qty = models.IntegerField(null=True)
    rate = models.FloatField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    active = models.BooleanField(default=True)
    doc = models.ForeignKey(
        EajDocument, null=True, on_delete=models.SET_NULL, related_name="entries"
    )
    meta = models.JSONField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_eaj_entry"
        ordering = ["id"]


class EajTag(models.Model):
    entry = models.ForeignKey(EajEntry, on_delete=models.CASCADE, related_name="tags")
    kind = models.CharField(max_length=32)
    flagged = models.BooleanField(default=False)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_eaj_tag"
        ordering = ["id"]


EAJ_MODELS = (EajTarget, EajDocument, EajEntry, EajTag)
EAJ_DROP_TABLES = (
    "stochelo_eaj_tag",
    "stochelo_eaj_entry",
    "stochelo_eaj_document",
    "stochelo_eaj_target",
)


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
    connections.databases[alias] = full_cfg
    if hasattr(connections._connections, alias):
        delattr(connections._connections, alias)


def _unregister_alias(alias: str) -> None:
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


def _create_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for mdl in EAJ_MODELS:
            ed.create_model(mdl)


def _seed_eaj_data(alias: str) -> dict[str, list[int]]:
    t1 = EajTarget.objects.using(alias).create(label="target_one")
    t2 = EajTarget.objects.using(alias).create(label="target_two")

    d1 = EajDocument.objects.using(alias).create(
        code="DOC-A",
        body="Alpha document body with searchable excerpt text",
        target=t1,
        meta={
            "original_hash": "hash_alpha",
            "nested": {"id": 101, "tag": "deep_a", "flag": True},
            "rank": 2,
        },
    )
    d2 = EajDocument.objects.using(alias).create(
        code="DOC-B",
        body="Beta body shorter",
        target=t2,
        meta={
            "original_hash": "hash_beta",
            "nested": {"id": 202, "tag": "deep_b", "flag": False},
            "rank": 1,
        },
    )
    d3 = EajDocument.objects.using(alias).create(
        code="DOC-C",
        body="Gamma document body content",
        target=None,
        meta={
            "original_hash": None,
            "nested": {"id": 303, "tag": None},
            "rank": 3,
        },
    )
    d4 = EajDocument.objects.using(alias).create(
        code="DOC-D",
        body="Delta doc",
        target=t1,
        meta=None,
    )

    e1 = EajEntry.objects.using(alias).create(
        group="g1",
        title="First Entry",
        subtitle="SubOne",
        code="AbC",
        checksum="hash_alpha",
        description="Long description for first entry exceeding twenty chars",
        notes="non-empty note for first",
        qty=3,
        rate=2.5,
        amount=Decimal("10.00"),
        active=True,
        doc=d1,
        meta={
            "k": "val_str",
            "num": 42,
            "flag": True,
            "obj": {"a": "nested_a", "b": 7},
            "arr": [10, 20],
            "jnull": None,
            "rank": 3,
        },
    )
    e2 = EajEntry.objects.using(alias).create(
        group="g1",
        title="Second",
        subtitle="Sub2",
        code="abc",
        checksum="mismatch",
        description="Second entry description text here",
        notes="",
        qty=3,
        rate=1.5,
        amount=Decimal("20.00"),
        active=False,
        doc=d2,
        meta={
            "k": 5,
            "num": 12,
            "flag": False,
            "obj": {"a": "nested_b", "b": 9},
            "arr": [30],
            "jnull": "not_null",
            "rank": 1,
        },
    )
    e3 = EajEntry.objects.using(alias).create(
        group="g2",
        title="Third Entry Title",
        subtitle="",
        code="XYZ",
        checksum="hash_beta",
        description="Third entry description",
        notes=None,
        qty=4,
        rate=3.0,
        amount=None,
        active=True,
        doc=d2,
        meta={
            "k": True,
            "obj": {"a": "nested_c"},
            "jnull": None,
            "rank": 2,
        },
    )
    e4 = EajEntry.objects.using(alias).create(
        group="g2",
        title="Fourth",
        subtitle="Four",
        code="xyz",
        checksum="null",
        description="Fourth short",
        notes="has note with null amount",
        qty=2,
        rate=4.5,
        amount=None,
        active=True,
        doc=d3,
        meta={
            "k": None,
            "rank": 4,
        },
    )
    e5 = EajEntry.objects.using(alias).create(
        group="g3",
        title="Fifth",
        subtitle="Five",
        code="DEF",
        checksum="hash_alpha",
        description="Fifth description text",
        notes="",
        qty=5,
        rate=2.0,
        amount=None,
        active=False,
        doc=d4,
        meta={"other": "missing_k", "rank": 5},
    )
    e6 = EajEntry.objects.using(alias).create(
        group="g3",
        title="Sixth",
        subtitle="Six",
        code="def",
        checksum=None,
        description="Sixth description text",
        notes=None,
        qty=None,
        rate=None,
        amount=Decimal("10.00"),
        active=True,
        doc=None,
        meta=None,
    )

    EajTag.objects.using(alias).create(entry=e1, kind="dup", flagged=True)
    EajTag.objects.using(alias).create(entry=e3, kind="dup", flagged=False)
    EajTag.objects.using(alias).create(entry=e4, kind="dup", flagged=True)

    return {
        "targets": [t1.id, t2.id],
        "docs": [d1.id, d2.id, d3.id, d4.id],
        "entries": [e1.id, e2.id, e3.id, e4.id, e5.id, e6.id],
    }


@pytest.fixture(scope="module")
def sqlite_db():
    alias = "default"
    _create_tables(alias)
    ids = _seed_eaj_data(alias)
    yield alias, ids


@pytest.fixture(scope="module")
def sqlite_unified_db():
    alias = "eaj_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
    _create_tables(alias)
    ids = _seed_eaj_data(alias)
    try:
        yield alias, ids
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_db():
    alias = "eaj_pg_stock"
    try:
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            for tbl in EAJ_DROP_TABLES:
                cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        _create_tables(alias)
        ids = _seed_eaj_data(alias)
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    try:
        yield alias, ids
    finally:
        stochelo.close_direct_connections()
        try:
            conn = connections[alias]
            with conn.cursor() as cur:
                for tbl in EAJ_DROP_TABLES:
                    cur.execute(f'DROP TABLE IF EXISTS "{tbl}" CASCADE')
        finally:
            _unregister_alias(alias)


@pytest.fixture(scope="module")
def pg_unified_db(pg_db):
    stock_alias, ids = pg_db
    alias = "eaj_pg_unified"
    try:
        _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
        conn = connections[alias]
        with conn.cursor() as cur:
            cur.execute("SELECT 1")
    except Exception as exc:
        _unregister_alias(alias)
        pytest.skip(f"PostgreSQL unified unavailable: {exc}")
    try:
        yield stock_alias, alias, ids
    finally:
        stochelo.close_direct_connections()
        _unregister_alias(alias)


def _assert_equiv(
    fn,
    stock_alias: str,
    native_alias: str | None = None,
    *,
    expect_fallbacks: int = 0,
    expect_native_min: int = 1,
):
    eff_native = native_alias or stock_alias
    stock = fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn(eff_native)
        snap = stochelo.get_telemetry()
    assert native == stock, f"Result mismatch:\n  native={native!r}\n  stock ={stock!r}"
    assert snap.fallback_executions == expect_fallbacks, (
        f"Expected {expect_fallbacks} fallbacks, got {snap}"
    )
    if expect_native_min > 0:
        assert snap.native_executions + snap.native_empty_short_circuits >= expect_native_min, (
            f"Expected >= {expect_native_min} native executions, got {snap}"
        )
    return native


def _run_expr_aggregate_suite(stock_alias: str, native_alias: str | None = None) -> None:
    eff_native = native_alias or stock_alias

    # 1. Sum over arithmetic + Length + Coalesce + Cast(JSONField, TextField())
    _assert_equiv(
        lambda a: EajEntry.objects.using(a).aggregate(
            total=Sum(
                Length("title")
                + Length("subtitle")
                + Coalesce(Length(Cast("meta", TextField())), 0)
            )
        ),
        stock_alias,
        native_alias,
    )

    # 2. Sum(Length("doc__body")), Avg(F("qty") * F("rate")), Count(Lower("code"), distinct=True)
    _assert_equiv(
        lambda a: EajEntry.objects.using(a).aggregate(
            body_chars=Sum(Length("doc__body")),
            avg_total=Avg(F("qty") * F("rate")),
            distinct_codes=Count(Lower("code"), distinct=True),
            distinct_qty_sum=Sum("qty", distinct=True),
            distinct_qty_avg=Avg("qty", distinct=True),
        ),
        stock_alias,
        native_alias,
    )

    # 3. Explicit output_field on expression aggregates
    _assert_equiv(
        lambda a: EajEntry.objects.using(a).aggregate(
            sum_as_float=Sum(Length("title"), output_field=FloatField()),
            sum_as_dec=Sum(F("qty") * F("qty"), output_field=DecimalField()),
            avg_as_dec=Avg(F("qty"), output_field=DecimalField()),
            cnt_as_float=Count(Lower("code"), distinct=True, output_field=FloatField()),
        ),
        stock_alias,
        native_alias,
    )

    # 4. GROUP BY values().annotate(...) with Max(Cast(Exists(subq), IntegerField())),
    #    Max(Substr("doc__body", 1, 20)), filtered Sum(F("qty") * F("rate")), HAVING, and ORDER BY
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .values("group")
            .annotate(
                has_dup=Max(
                    Cast(
                        Exists(
                            EajTag.objects.using(a).filter(entry_id=OuterRef("pk"), flagged=True)
                        ),
                        IntegerField(),
                    )
                ),
                excerpt=Max(Substr("doc__body", 1, 20)),
                active_total=Sum(F("qty") * F("rate"), filter=Q(active=True)),
                min_code_len=Min(Length(Lower("code")), default=0),
                distinct_codes=Count(Lower("code"), distinct=True),
            )
            .order_by("group")
        ),
        stock_alias,
        native_alias,
    )

    # 5. Clause parameter ordering: SELECT expr params + FILTER params + default + WHERE + HAVING + ORDER BY
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .filter(qty__gte=2)
            .values("group")
            .annotate(
                has_dup=Max(
                    Cast(
                        Exists(
                            EajTag.objects.using(a).filter(entry_id=OuterRef("pk"), flagged=True)
                        ),
                        IntegerField(),
                    )
                ),
                score=Sum(
                    Length(Substr("doc__body", 1, 10)) + Coalesce(F("qty"), 0),
                    filter=Q(active=True),
                    default=0,
                ),
            )
            .filter(score__gt=0)
            .order_by("-score", "group")
        ),
        stock_alias,
        native_alias,
    )

    # 6. Empty queryset default handling
    _assert_equiv(
        lambda a: EajEntry.objects.using(a)
        .filter(group="nonexistent")
        .aggregate(
            s=Sum(Length("title"), default=7),
            c=Count(Lower("code"), distinct=True),
            m=Max(Substr("title", 1, 5), default="empty"),
        ),
        stock_alias,
        native_alias,
    )

    # 7. Nested aggregates must match stock Django rejection (FieldError / DatabaseError)
    with pytest.raises(FieldError):
        list(EajEntry.objects.using(stock_alias).annotate(bad=Sum(Count("id"))))
    with pytest.raises(FieldError):
        list(
            EajEntry.objects.using(stock_alias)
            .annotate(c=Count("id"))
            .annotate(bad=Sum("c"))
        )
    with pytest.raises(DatabaseError):
        EajEntry.objects.using(stock_alias).aggregate(bad=Sum(Count("id")))
    with stochelo.patch_django():
        with pytest.raises(FieldError):
            list(EajEntry.objects.using(eff_native).annotate(bad=Sum(Count("id"))))
        with pytest.raises(FieldError):
            list(
                EajEntry.objects.using(eff_native)
                .annotate(c=Count("id"))
                .annotate(bad=Sum("c"))
            )
        with pytest.raises(DatabaseError):
            EajEntry.objects.using(eff_native).aggregate(bad=Sum(Count("id")))


def _run_json_key_suite(
    stock_alias: str, is_pg: bool, native_alias: str | None = None
) -> None:
    eff_native = native_alias or stock_alias

    # 1. Joined alias(orig=KeyTextTransform("original_hash", "doc__meta")).filter(orig=F("checksum"))
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(orig=KeyTextTransform("original_hash", "doc__meta"))
            .filter(orig=F("checksum"))
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )

    # 2. KeyTextTransform filter against string literal
    # On SQLite stock Django raises OperationalError("malformed JSON") due to
    # KeyTextTransform inheriting KeyTransformExact; native compiles cleanly on both.
    if is_pg:
        _assert_equiv(
            lambda a: list(
                EajEntry.objects.using(a)
                .alias(orig=KeyTextTransform("original_hash", "doc__meta"))
                .filter(orig="hash_alpha")
                .order_by("id")
                .values_list("title", flat=True)
            ),
            stock_alias,
            native_alias,
        )
    else:
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            titles = list(
                EajEntry.objects.using(eff_native)
                .alias(orig=KeyTextTransform("original_hash", "doc__meta"))
                .filter(orig="hash_alpha")
                .order_by("id")
                .values_list("title", flat=True)
            )
            snap = stochelo.get_telemetry()
        assert titles == ["First Entry"]
        assert snap.fallback_executions == 0
        assert snap.native_executions >= 1

    # 3. KeyTextTransform & KT values across str, int, bool, dict, list, JSON null, missing, SQL NULL
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(
                k_text=KeyTextTransform("k", "meta"),
                k_kt=KT("meta__k"),
                nested_a=KeyTextTransform("a", KeyTransform("obj", "meta")),
                nested_kt=KT("meta__obj__a"),
                joined_nested=KeyTextTransform("tag", KeyTransform("nested", "doc__meta")),
            )
            .order_by("id")
            .values("title", "k_text", "k_kt", "nested_a", "nested_kt", "joined_nested")
        ),
        stock_alias,
        native_alias,
    )

    # 4. KeyTransform & F("json_col__key") across all JSON types + joined nested paths
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(
                k_val=KeyTransform("k", "meta"),
                obj_val=KeyTransform("obj", "meta"),
                arr_val=KeyTransform("arr", "meta"),
                jnull_val=KeyTransform("jnull", "meta"),
                orig_f=F("doc__meta__original_hash"),
                nested_id=F("doc__meta__nested__id"),
                nested_flag=F("doc__meta__nested__flag"),
            )
            .order_by("id")
            .values(
                "title",
                "k_val",
                "obj_val",
                "arr_val",
                "jnull_val",
                "orig_f",
                "nested_id",
                "nested_flag",
            )
        ),
        stock_alias,
        native_alias,
    )

    # 5. Direct values() and order_by() with JSON path strings
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .values("title", "meta__k", "meta__obj__a", "doc__meta__nested__id")
            .order_by("meta__rank", "id")
        ),
        stock_alias,
        native_alias,
    )

    # 6. KeyTransform alias filtering: exact str/int, exact None (JSON null only),
    #    isnull=True (missing / SQL NULL only), exclude, and nested path lookup
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(kv=KeyTransform("k", "meta"))
            .filter(kv="val_str")
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(kv=KeyTransform("k", "meta"))
            .filter(kv=5)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(kv=KeyTransform("k", "meta"))
            .filter(kv=None)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(kv=KeyTransform("k", "meta"))
            .filter(kv__isnull=True)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(kv=KeyTransform("k", "meta"))
            .exclude(kv="val_str")
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .alias(sub=KeyTransform("obj", "meta"))
            .filter(sub__a="nested_b")
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(orig=KeyTextTransform("original_hash", "doc__meta"))
            .filter(orig__icontains="beta")
            .order_by("id")
            .values("title", "orig")
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(rank_txt=KeyTextTransform("rank", "meta"))
            .order_by("rank_txt", "id")
            .values_list("title", "rank_txt")
        ),
        stock_alias,
        native_alias,
    )

    # 8. Subquery / Coalesce / Case / NullIf / Window propagating JSON key coercion
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .values(
                "title",
                sig=Subquery(
                    EajDocument.objects.using(a)
                    .filter(pk=OuterRef("doc_id"))
                    .values("meta__original_hash")[:1]
                ),
                nested_obj=Subquery(
                    EajDocument.objects.using(a)
                    .filter(pk=OuterRef("doc_id"))
                    .values("meta__nested")[:1]
                ),
                k_val=F("meta__k"),
            )
            .order_by("id")
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(
                coal_obj=Coalesce(F("meta__obj"), F("meta__other")),
                case_obj=Case(
                    When(active=True, then=F("meta__obj")),
                    default=F("meta__other"),
                ),
                nullif_other=NullIf(F("meta__other"), F("meta__obj__a")),
                first_obj=Window(
                    FirstValue(F("meta__obj")),
                    partition_by=[F("group")],
                    order_by=F("id").asc(),
                ),
            )
            .order_by("id")
            .values("title", "coal_obj", "case_obj", "nullif_other", "first_obj")
        ),
        stock_alias,
        native_alias,
    )
    if is_pg:
        # Stock Django's JSONField.from_db_value only skips json.loads for non-str on direct
        # KeyTransform (not Subquery/Coalesce/Case/Window), so numeric JSON keys via wrappers
        # only work on PostgreSQL where jsonb is returned as JSON text.
        _assert_equiv(
            lambda a: list(
                EajEntry.objects.using(a)
                .values(
                    "title",
                    nested_id=Subquery(
                        EajDocument.objects.using(a)
                        .filter(pk=OuterRef("doc_id"))
                        .values("meta__nested__id")[:1]
                    ),
                    nested_flag=Subquery(
                        EajDocument.objects.using(a)
                        .filter(pk=OuterRef("doc_id"))
                        .values("meta__nested__flag")[:1]
                    ),
                )
                .order_by("id")
            ),
            stock_alias,
            native_alias,
        )
        _assert_equiv(
            lambda a: list(
                EajEntry.objects.using(a)
                .annotate(
                    coal_k=Coalesce(F("meta__k"), F("meta__other")),
                    case_k=Case(
                        When(active=True, then=F("meta__k")),
                        default=F("meta__other"),
                    ),
                    nullif_k=NullIf(F("meta__k"), F("meta__other")),
                    first_k=Window(
                        FirstValue(F("meta__k")),
                        partition_by=[F("group")],
                        order_by=F("id").asc(),
                    ),
                )
                .order_by("id")
                .values("title", "coal_k", "case_k", "nullif_k", "first_k")
            ),
            stock_alias,
            native_alias,
        )

    if native_alias is not None:
        stochelo.reset_wire_telemetry()
        stochelo.install()
        try:
            with stochelo.direct_driver():
                rows = list(
                    EajEntry.objects.using(native_alias)
                    .values(
                        "title",
                        sig=Subquery(
                            EajDocument.objects.using(native_alias)
                            .filter(pk=OuterRef("doc_id"))
                            .values("meta__original_hash")[:1]
                        ),
                        k_val=F("meta__k"),
                        obj_val=F("meta__obj"),
                    )
                    .order_by("id")
                )
            wt = stochelo.get_wire_telemetry()
            assert rows[0]["sig"] == "hash_alpha"
            assert wt.direct_wire_executions >= 1
            assert wt.direct_wire_fallbacks == 0
        finally:
            stochelo.uninstall()


def _run_q_annotation_and_shadowing_suite(
    stock_alias: str, native_alias: str | None = None
) -> None:
    # 1. Direct Q(...) annotation with OR across NULL columns (3VL True / False / None)
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(has_data=Q(amount__isnull=False) | Q(notes__gt=""))
            .order_by("id")
            .values("title", "has_data")
        ),
        stock_alias,
        native_alias,
    )

    # 2. ExpressionWrapper(Q(...), BooleanField()) and negated ~Q(...) with NULL columns
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(
                is_big_active=ExpressionWrapper(
                    Q(qty__gt=2) & Q(active=True),
                    output_field=BooleanField(),
                ),
                is_ten=Q(amount=Decimal("10.00")),
                not_ten=~Q(amount=Decimal("10.00")),
            )
            .order_by("id")
            .values("title", "is_big_active", "is_ten", "not_ten")
        ),
        stock_alias,
        native_alias,
    )

    # 3. Filter, exclude, isnull, and order_by on Q(...) boolean annotations
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(has_data=Q(amount__isnull=False) | Q(notes__gt=""))
            .filter(has_data=True)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(has_data=Q(amount__isnull=False) | Q(notes__gt=""))
            .exclude(has_data=True)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(is_ten=Q(amount=Decimal("10.00")))
            .filter(is_ten__isnull=True)
            .order_by("id")
            .values_list("title", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(has_data=Q(amount__isnull=False) | Q(notes__gt=""))
            .order_by("has_data", "id")
            .values("title", "has_data")
        ),
        stock_alias,
        native_alias,
    )

    # 4. Alias-shadowed values(...).annotate(description=Substr("description", 1, 20), ...)
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .values("id", "group")
            .annotate(
                ref_target_id=F("doc__target_id"),
                description=Substr("description", 1, 20),
                notes=Substr("notes", 1, 15),
            )
            .order_by("id")
        ),
        stock_alias,
        native_alias,
    )

    # 5. Empty .values().annotate(description=Substr("description", 1, 12)) overwrites key cleanly
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .values()
            .annotate(description=Substr("description", 1, 12))
            .order_by("id")
        ),
        stock_alias,
        native_alias,
    )

    # 6. values_list().annotate(description=Substr("description", 1, 12))
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .values_list("id", "group")
            .annotate(description=Substr("description", 1, 12))
            .order_by("id")
        ),
        stock_alias,
        native_alias,
    )

    # 7. Col expression in annotation
    title_field = EajEntry._meta.get_field("title")
    _assert_equiv(
        lambda a: list(
            EajEntry.objects.using(a)
            .annotate(raw_title=Col(EajEntry._meta.db_table, title_field))
            .order_by("id")
            .values("id", "raw_title")
        ),
        stock_alias,
        native_alias,
    )


def test_column_expression_reuse_stays_local_to_the_schema(sqlite_db, monkeypatch):
    from stochelo.bridge import build_native_scalar_expr
    from stochelo.schema import get_native_schema

    alias, _ = sqlite_db

    def resolve(schema, expression):
        meta, reason = build_native_scalar_expr(schema, expression, {}, {})
        assert reason is None and meta is not None
        return meta

    def read():
        return list(
            EajEntry.objects.using(alias).values("id")
            .annotate(qty=F("id") + 1)
            .annotate(doubled=F("qty") * 2)
            .order_by("id")
        )

    expected = read()
    with stochelo.patch_django():
        schema = get_native_schema(EajEntry)
        field = EajEntry._meta.get_field("qty")
        qty = resolve(schema, F("qty"))
        assert resolve(schema, Col(schema.table, field)) is qty
        assert resolve(schema, F("qty")) is qty
        assert resolve(schema, F("doc_id")) is resolve(schema, F("doc"))
        other = resolve(get_native_schema(EajDocument), F("code"))
        assert other.column_spec is not resolve(schema, F("code")).column_spec
        stochelo.reset_telemetry()
        assert read() == expected
        assert stochelo.get_telemetry().native_executions == 1
        monkeypatch.setattr(EajEntry._meta, "ordering", ["-id"])
        updated = get_native_schema(EajEntry)
        assert updated is not schema
        assert resolve(updated, F("qty")) is not qty


def test_cached_json_column_still_checks_allowed_types():
    from stochelo.bridge import build_native_scalar_expr
    from stochelo.schema import get_native_schema

    schema = get_native_schema(EajEntry)
    column, reason = build_native_scalar_expr(schema, F("meta"), {}, {}, allow_other_col=True)
    assert reason is None and column.value_kind == "other"
    assert build_native_scalar_expr(schema, F("meta"), {}, {}) == (
        None, "has_annotations_or_expressions"
    )


class TestEajSqlite:
    def test_expr_aggregates_sqlite(self, sqlite_db):
        alias, _ = sqlite_db
        _run_expr_aggregate_suite(alias)

    def test_json_keys_sqlite(self, sqlite_db):
        alias, _ = sqlite_db
        _run_json_key_suite(alias, is_pg=False)

    def test_q_annotations_and_shadowing_sqlite(self, sqlite_db):
        alias, _ = sqlite_db
        _run_q_annotation_and_shadowing_suite(alias)


class TestEajSqliteUnified:
    def test_expr_aggregates_sqlite_unified(self, sqlite_db, sqlite_unified_db):
        stock_alias, _ = sqlite_db
        native_alias, _ = sqlite_unified_db
        _run_expr_aggregate_suite(stock_alias, native_alias)

    def test_json_keys_sqlite_unified(self, sqlite_db, sqlite_unified_db):
        stock_alias, _ = sqlite_db
        native_alias, _ = sqlite_unified_db
        _run_json_key_suite(stock_alias, is_pg=False, native_alias=native_alias)

    def test_q_annotations_and_shadowing_sqlite_unified(self, sqlite_db, sqlite_unified_db):
        stock_alias, _ = sqlite_db
        native_alias, _ = sqlite_unified_db
        _run_q_annotation_and_shadowing_suite(stock_alias, native_alias)


@pytest.mark.parametrize("mode", ["patch", "unified", "direct_driver"])
def test_array_agg_json_elements(pg_unified_db, mode):
    from django.contrib.postgres.aggregates import ArrayAgg

    stock, unified, _ = pg_unified_db

    def results(alias):
        entries = EajEntry.objects.using(alias)
        totals = entries.aggregate(
            keys=ArrayAgg(
                KeyTransform("k", "meta"),
                filter=Q(meta__k__isnull=False),
                order_by="id",
            ),
            text_keys=ArrayAgg(KeyTextTransform("k", "meta"), order_by="id"),
            documents=ArrayAgg("meta", order_by="id"),
            related=ArrayAgg("doc__meta", order_by="id"),
            empty=ArrayAgg("meta", filter=Q(pk__lt=0)),
        )
        groups = list(
            entries.values("group")
            .annotate(keys=ArrayAgg(KeyTransform("k", "meta"), order_by="id"))
            .order_by("group")
        )
        return totals, groups

    expected = results(stock)
    assert expected[0]["keys"] == ["val_str", 5, True, None]
    assert expected[0]["text_keys"] == ["val_str", "5", "true", None, None, None]
    driver = stochelo.direct_driver() if mode == "direct_driver" else nullcontext()
    with stochelo.patch_django(), driver:
        stochelo.reset_telemetry()
        stochelo.reset_wire_telemetry()
        actual = results(unified if mode == "unified" else stock)
        assert actual == expected
        assert stochelo.get_telemetry().fallback_executions == 0
        if mode == "direct_driver":
            assert stochelo.get_wire_telemetry().direct_wire_executions == 2


def test_array_agg_preserves_custom_json_decoder(pg_db, monkeypatch):
    import json

    from django.contrib.postgres.aggregates import ArrayAgg

    class CustomDecoder(json.JSONDecoder):
        def decode(self, value):
            return {"decoded": super().decode(value)}

    monkeypatch.setattr(EajEntry._meta.get_field("meta"), "decoder", CustomDecoder)
    alias, _ = pg_db
    entries = EajEntry.objects.using(alias)
    expected = entries.aggregate(items=ArrayAgg("meta", order_by="id"))
    assert expected["items"][0]["decoded"]["k"] == "val_str"
    with stochelo.patch_django():
        assert entries.aggregate(items=ArrayAgg("meta", order_by="id")) == expected


class TestEajPostgres:
    def test_expr_aggregates_pg(self, pg_db):
        alias, _ = pg_db
        _run_expr_aggregate_suite(alias)

    def test_json_keys_pg(self, pg_db):
        alias, _ = pg_db
        _run_json_key_suite(alias, is_pg=True)

    def test_q_annotations_and_shadowing_pg(self, pg_db):
        alias, _ = pg_db
        _run_q_annotation_and_shadowing_suite(alias)


class TestEajPostgresUnified:
    def test_expr_aggregates_pg_unified(self, pg_unified_db):
        stock_alias, native_alias, _ = pg_unified_db
        _run_expr_aggregate_suite(stock_alias, native_alias)

    def test_json_keys_pg_unified(self, pg_unified_db):
        stock_alias, native_alias, _ = pg_unified_db
        _run_json_key_suite(stock_alias, is_pg=True, native_alias=native_alias)

    def test_q_annotations_and_shadowing_pg_unified(self, pg_unified_db):
        stock_alias, native_alias, _ = pg_unified_db
        _run_q_annotation_and_shadowing_suite(stock_alias, native_alias)
