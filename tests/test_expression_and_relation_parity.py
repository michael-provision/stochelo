"""Parity tests for RawSQL, JSONArray, multi-column ForeignObject joins,
boolean filter expressions, NegatedExpression, FilteredRelation conditions,
and transform projections across SQLite and live PostgreSQL 18.
"""

import datetime
from decimal import Decimal
import os
import uuid
from unittest.mock import PropertyMock, patch

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-expression-relation-parity",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
        USE_TZ=False,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.core.exceptions import FieldError
from django.db import IntegrityError, NotSupportedError, connections, models, transaction
from django.db.models import (
    BooleanField,
    Case,
    CharField,
    Count,
    DecimalField,
    Expression,
    ExpressionWrapper,
    F,
    FilteredRelation,
    FloatField,
    IntegerField,
    Q,
    Value,
    When,
)
from django.db.models.expressions import Col, RawSQL
from django.db.models.fields.tuple_lookups import (
    TupleExact,
    TupleGreaterThan,
    TupleGreaterThanOrEqual,
    TupleIn,
    TupleIsNull,
    TupleLessThan,
    TupleLessThanOrEqual,
)
from django.db.models.functions import (
    Cast,
    Coalesce,
    Concat,
    Greatest,
    JSONObject,
    Least,
    Lower,
    NullIf,
)
from django.db.models.lookups import Exact, GreaterThan, IExact, In, IStartsWith
import pytest

try:
    from django.db.models.functions import JSONArray
except ImportError:
    JSONArray = None

import stochelo


class ErpItem(models.Model):
    name = models.CharField(max_length=64)
    alias = models.CharField(max_length=64, null=True)
    score = models.IntegerField(default=0)
    amount = models.DecimalField(max_digits=10, decimal_places=2, default=Decimal("0.00"))
    active = models.BooleanField(default=True)
    created_on = models.DateField(default=datetime.date(2025, 1, 15))

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_item"
        ordering = ["id"]


class ErpItemNote(models.Model):
    item = models.ForeignKey(ErpItem, on_delete=models.CASCADE, related_name="notes")
    body = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_item_note"
        ordering = ["id"]


class ErpBasePlace(models.Model):
    base_title = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_base_place"
        ordering = ["id"]


class ErpShop(ErpBasePlace):
    floor_area = models.IntegerField(default=100)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_shop"
        ordering = ["erpbaseplace_ptr_id"]


class ErpTenant(models.Model):
    code = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_tenant"
        ordering = ["id"]


class ErpAccount(models.Model):
    name = models.CharField(max_length=64)
    account_tenant_id = models.IntegerField()
    account_tenant = models.ForeignObject(
        ErpTenant,
        from_fields=["account_tenant_id"],
        to_fields=["id"],
        on_delete=models.CASCADE,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_account"
        ordering = ["name", "id"]


class ErpLedgerGroup(models.Model):
    label = models.CharField(max_length=64)
    group_tenant = models.ForeignKey(ErpTenant, on_delete=models.CASCADE)
    members = models.ManyToManyField(
        ErpAccount, related_name="groups", through="ErpLedgerMembership"
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_ledger_group"
        ordering = ["label", "id"]


class ErpLedgerMembership(models.Model):
    membership_tenant = models.ForeignKey(ErpTenant, on_delete=models.CASCADE, null=True)
    note = models.CharField(max_length=64, null=True)
    account_id = models.IntegerField()
    group_id = models.IntegerField(null=True)

    account = models.ForeignObject(
        ErpAccount,
        from_fields=["account_id", "membership_tenant"],
        to_fields=["id", "account_tenant_id"],
        on_delete=models.CASCADE,
    )
    group = models.ForeignObject(
        ErpLedgerGroup,
        from_fields=["group_id", "membership_tenant"],
        to_fields=["id", "group_tenant"],
        on_delete=models.CASCADE,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_ledger_membership"
        ordering = ["id"]


class ErpExtraRestrictionFO(models.ForeignObject):
    def get_extra_restriction(self, alias, related_alias):
        return Exact(Col(alias, self.remote_field.model._meta.get_field("code")), "t1")


class ErpCustomRef(models.Model):
    tenant_ref_id = models.IntegerField()
    custom_tenant = ErpExtraRestrictionFO(
        ErpTenant,
        from_fields=["tenant_ref_id"],
        to_fields=["id"],
        on_delete=models.CASCADE,
    )

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_erp_custom_ref"
        ordering = ["id"]


class CustomSubRawSQL(RawSQL):
    def as_sql(self, compiler, connection):
        sql, params = super().as_sql(compiler, connection)
        return f"({sql} + 1)", params


class CustomPyExpr(Expression):
    output_field = IntegerField()

    def as_sql(self, compiler, connection):
        return "(score + %s)", [7]


ALL_MODELS = (
    ErpItem,
    ErpItemNote,
    ErpBasePlace,
    ErpShop,
    ErpTenant,
    ErpAccount,
    ErpLedgerGroup,
    ErpLedgerMembership,
    ErpCustomRef,
)
ALL_TABLES = tuple(m._meta.db_table for m in ALL_MODELS)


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
        connections[alias].close()
    except Exception:
        pass
    try:
        del connections._connections.__dict__[alias]
    except Exception:
        pass


def _drop_tables(alias: str, is_pg: bool) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for tbl in reversed(ALL_TABLES):
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}"{suffix}')


def _seed_data(alias: str) -> dict:
    i1 = ErpItem.objects.using(alias).create(
        name="Alpha",
        alias="alp",
        score=10,
        amount=Decimal("12.50"),
        active=True,
        created_on=datetime.date(2024, 3, 10),
    )
    i2 = ErpItem.objects.using(alias).create(
        name="Beta",
        alias=None,
        score=25,
        amount=Decimal("20.00"),
        active=False,
        created_on=datetime.date(2025, 7, 22),
    )
    i3 = ErpItem.objects.using(alias).create(
        name="Gamma",
        alias="gam",
        score=40,
        amount=Decimal("5.25"),
        active=True,
        created_on=datetime.date(2026, 11, 5),
    )
    ErpItemNote.objects.using(alias).create(item=i1, body="Poem by Alpha")
    ErpItemNote.objects.using(alias).create(item=i1, body="Essay by Alpha")
    ErpItemNote.objects.using(alias).create(item=i2, body="Draft by Beta")
    ErpShop.objects.using(alias).create(base_title="Central Mart", floor_area=240)

    t1 = ErpTenant.objects.using(alias).create(code="t1")
    t2 = ErpTenant.objects.using(alias).create(code="t2")

    acc_alice = ErpAccount.objects.using(alias).create(name="Alice", account_tenant_id=t1.id)
    acc_bob = ErpAccount.objects.using(alias).create(name="Bob", account_tenant_id=t1.id)
    acc_carol = ErpAccount.objects.using(alias).create(name="Carol", account_tenant_id=t2.id)

    grp_ops = ErpLedgerGroup.objects.using(alias).create(label="Ops", group_tenant=t1)
    grp_fin = ErpLedgerGroup.objects.using(alias).create(label="Finance", group_tenant=t1)
    grp_t2 = ErpLedgerGroup.objects.using(alias).create(label="T2Ops", group_tenant=t2)

    m_valid_1 = ErpLedgerMembership.objects.using(alias).create(
        membership_tenant=t1, account_id=acc_alice.id, group_id=grp_ops.id, note="valid-alice"
    )
    m_valid_2 = ErpLedgerMembership.objects.using(alias).create(
        membership_tenant=t1, account_id=acc_bob.id, group_id=grp_fin.id, note="valid-bob"
    )
    m_mismatch = ErpLedgerMembership.objects.using(alias).create(
        membership_tenant=t2, account_id=acc_alice.id, group_id=grp_ops.id, note="mismatch-tenant"
    )
    m_null_grp = ErpLedgerMembership.objects.using(alias).create(
        membership_tenant=t1, account_id=acc_bob.id, group_id=None, note="null-group"
    )
    m_t2_valid = ErpLedgerMembership.objects.using(alias).create(
        membership_tenant=t2, account_id=acc_carol.id, group_id=grp_t2.id, note="valid-carol"
    )
    ErpCustomRef.objects.using(alias).create(tenant_ref_id=t1.id)
    ErpCustomRef.objects.using(alias).create(tenant_ref_id=t2.id)

    return {
        "items": (i1, i2, i3),
        "tenants": (t1, t2),
        "accounts": (acc_alice, acc_bob, acc_carol),
        "groups": (grp_ops, grp_fin, grp_t2),
        "memberships": (m_valid_1, m_valid_2, m_mismatch, m_null_grp, m_t2_valid),
    }


@pytest.fixture(scope="module")
def sqlite_env(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("erp_sqlite") / "erp.sqlite3")
    stock_alias = "erp_sqlite_stock"
    uni_alias = "erp_sqlite_uni"
    _register_alias(
        stock_alias,
        {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file},
    )
    _register_alias(
        uni_alias,
        {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file},
    )
    _drop_tables(stock_alias, is_pg=False)
    with connections[stock_alias].schema_editor() as se:
        for m in ALL_MODELS:
            se.create_model(m)
    seed = _seed_data(stock_alias)
    try:
        yield stock_alias, uni_alias, seed
    finally:
        for a in (stock_alias, uni_alias):
            try:
                connections[a].close()
            except Exception:
                pass


@pytest.fixture(scope="module")
def pg_env():
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    stock_alias = "erp_pg_stock"
    uni_alias = "erp_pg_uni"
    base_cfg = {
        "NAME": POSTGRES_TEST_DATABASE,
        "HOST": host,
        "PORT": port,
        "USER": user,
        "PASSWORD": password,
    }
    _register_alias(stock_alias, {"ENGINE": "django.db.backends.postgresql", **base_cfg})
    _register_alias(uni_alias, {"ENGINE": "stochelo.backends.postgresql", **base_cfg})
    try:
        connections[stock_alias].ensure_connection()
    except Exception as exc:
        pytest.skip(f"PostgreSQL unavailable: {exc}")
    _drop_tables(stock_alias, is_pg=True)
    with connections[stock_alias].schema_editor() as se:
        for m in ALL_MODELS:
            se.create_model(m)
    seed = _seed_data(stock_alias)
    try:
        yield stock_alias, uni_alias, seed
    finally:
        _drop_tables(stock_alias, is_pg=True)
        for a in (stock_alias, uni_alias):
            try:
                connections[a].close()
            except Exception:
                pass


def _assert_parity(fn, stock_alias: str, native_alias: str, *, expect_native: bool = True):
    assert not stochelo.is_installed()
    stock_res = fn(stock_alias)
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native_res = fn(native_alias)
        snap = stochelo.get_telemetry()
    assert native_res == stock_res
    if expect_native:
        assert snap.fallback_executions == 0, (
            f"Expected 0 fallbacks, got {snap.fallback_executions}: {snap.fallback_reasons}"
        )
        assert snap.native_executions >= 1
    else:
        assert snap.fallback_executions >= 1
    return native_res


def _run_raw_sql_suite(stock_alias: str, native_alias: str) -> None:
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(adj=RawSQL("score + %s", [10], output_field=IntegerField()))
            .values_list("name", "adj")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(tag=RawSQL("%s", ["pinned"]))
            .filter(tag="pinned")
            .values_list("name", "tag")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(
                adj=RawSQL("score + %s", [5], output_field=IntegerField()),
                pct=RawSQL("CASE WHEN score >= %s THEN '100%%' ELSE '0%%' END", [25], output_field=CharField()),
            )
            .filter(
                RawSQL("score > %s", [12], output_field=BooleanField()),
                adj__lt=50,
            )
            .order_by(
                RawSQL(
                    """
                    CASE WHEN score >= %s
                         THEN 0
                         ELSE 1 END
                    """,
                    [30],
                ).asc(),
                "id",
            )
            .values("name", "adj", "pct")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .distinct()
            .order_by(
                RawSQL(
                    """
                    CASE WHEN score > 20
                         THEN score
                         ELSE 0 END
                    """,
                    [],
                ).desc(),
                "id",
            )
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: [
            (o.name, hasattr(o, "hidden_raw"))
            for o in ErpItem.objects.using(a)
            .alias(hidden_raw=RawSQL("score * %s", [2], output_field=IntegerField()))
            .filter(hidden_raw__gte=50)
        ],
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: ErpItem.objects.using(a)
        .annotate(win_raw=RawSQL("SUM(score) OVER (ORDER BY id)", []))
        .aggregate(total=Count("pk")),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(
                dec_val=RawSQL("amount + %s", [Decimal("1.50")], output_field=DecimalField()),
                flag_val=RawSQL("score >= %s", [25], output_field=BooleanField()),
            )
            .values_list("name", "dec_val", "flag_val")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpShop.objects.using(a)
            .annotate(lbl=RawSQL("base_title", ()))
            .values_list("lbl", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(sub=CustomSubRawSQL("score", [], output_field=IntegerField()))
            .values_list("name", "sub")
        ),
        stock_alias,
        native_alias,
        expect_native=False,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(custom=CustomPyExpr())
            .values_list("name", "custom")
        ),
        stock_alias,
        native_alias,
        expect_native=False,
    )
    _assert_parity(
        lambda a: list(
            ErpItemNote.objects.using(a)
            .values("item__name", "body")
            .order_by(RawSQL("stochelo_erp_item.score", []).desc(), "id")
        ),
        stock_alias,
        native_alias,
        expect_native=False,
    )


def _run_json_array_and_ordering_suite(stock_alias: str, native_alias: str) -> None:
    if JSONArray is not None:
        _assert_parity(
            lambda a: list(
                ErpItem.objects.using(a)
                .annotate(arr=JSONArray())
                .values_list("arr", flat=True)
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a: list(
                ErpItem.objects.using(a)
                .annotate(
                    arr=JSONArray(
                        Lower("name"),
                        F("alias"),
                        Value(30000.15),
                        F("score") * 2,
                        Cast("score", CharField()),
                    )
                )
                .values_list("arr", flat=True)
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a: list(
                ErpItem.objects.using(a)
                .annotate(
                    nested=JSONArray(
                        F("name"),
                        JSONArray(F("alias"), F("score")),
                        JSONObject(n="name", s=F("score")),
                    ),
                    wrapped=JSONObject(items=JSONArray(F("name"), F("score"))),
                )
                .values_list("nested", "wrapped")
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a: list(
                ErpItem.objects.using(a)
                .annotate(arr=JSONArray(JSONArray(F("name"))))
                .order_by("-arr__0__0")
                .values_list("name", flat=True)
            ),
            stock_alias,
            native_alias,
        )
        _assert_parity(
            lambda a: list(
                ErpItem.objects.using(a)
                .annotate(arr=JSONArray(F("name"), F("score")))
                .order_by("arr__0")
                .values_list("name", flat=True)
            ),
            stock_alias,
            native_alias,
        )
        with pytest.raises(FieldError):
            list(
                ErpItem.objects.using(stock_alias)
                .annotate(arr=JSONArray(F("name"), F("score")))
                .values_list("arr__0", flat=True)
            )
        with stochelo.patch_django():
            with pytest.raises(FieldError):
                list(
                    ErpItem.objects.using(native_alias)
                    .annotate(arr=JSONArray(F("name"), F("score")))
                    .values_list("arr__0", flat=True)
                )
        with stochelo.patch_django():
            with patch.object(
                type(connections[native_alias].features),
                "supports_json_field",
                new_callable=PropertyMock,
                return_value=False,
            ):
                with pytest.raises(NotSupportedError):
                    list(ErpItem.objects.using(native_alias).annotate(arr=JSONArray()))

    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(obj=JSONObject(nested=JSONObject(label=F("name"))))
            .order_by("-obj__nested__label")
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )


def _run_foreign_object_suite(stock_alias: str, native_alias: str, seed: dict) -> None:
    acc_alice, acc_bob, acc_carol = seed["accounts"]
    t1, _ = seed["tenants"]
    grp_ops, _, _ = seed["groups"]

    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .filter(account__name__contains="li")
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .exclude(account__name="Alice")
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .values("note", "account__name")
            .order_by("account__name", "-id")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .order_by("account", "id")
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpAccount.objects.using(a)
            .filter(erpledgermembership__note__startswith="valid")
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpAccount.objects.using(a)
            .exclude(erpledgermembership__note="valid-alice")
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpAccount.objects.using(a)
            .filter(groups__label="Ops")
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpAccount.objects.using(a)
            .exclude(groups__label="Ops")
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerGroup.objects.using(a)
            .filter(members__name="Alice")
            .values_list("label", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .filter(account=acc_alice)
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .filter(account__in=[acc_alice, acc_carol])
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .filter(account__gt=acc_alice)
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .filter(group__isnull=True)
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpLedgerMembership.objects.using(a)
            .filter(group__isnull=False)
            .values_list("note", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    for lkp in (
        TupleExact((F("account_id"), F("membership_tenant_id")), (acc_alice.id, t1.id)),
        TupleGreaterThan((F("account_id"), F("membership_tenant_id")), (acc_alice.id, t1.id)),
        TupleGreaterThanOrEqual((F("account_id"), F("membership_tenant_id")), (acc_bob.id, t1.id)),
        TupleLessThan((F("account_id"), F("membership_tenant_id")), (acc_carol.id, t1.id)),
        TupleLessThanOrEqual((F("account_id"), F("membership_tenant_id")), (acc_bob.id, t1.id)),
        TupleIn(
            (F("account_id"), F("membership_tenant_id")),
            [(acc_alice.id, t1.id), (acc_carol.id, acc_carol.account_tenant_id)],
        ),
        TupleIsNull((F("group_id"), F("membership_tenant_id")), True),
        TupleIsNull((F("group_id"), F("membership_tenant_id")), False),
    ):
        _assert_parity(
            lambda a, lk=lkp: list(
                ErpLedgerMembership.objects.using(a).filter(lk).values_list("note", flat=True)
            ),
            stock_alias,
            native_alias,
        )

    with stochelo.patch_django():
        stochelo.reset_telemetry()
        created = ErpLedgerMembership.objects.using(native_alias).create(
            membership_tenant=t1, account=acc_alice, group=grp_ops, note="temp-create"
        )
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert created.account_id == acc_alice.id
        assert created.group_id == grp_ops.id
        assert created.membership_tenant_id == t1.id
        ErpLedgerMembership.objects.using(native_alias).filter(pk=created.pk).delete()

    _assert_parity(
        lambda a: list(
            ErpCustomRef.objects.using(a)
            .filter(custom_tenant__code="t1")
            .values_list("tenant_ref_id", flat=True)
        ),
        stock_alias,
        native_alias,
        expect_native=False,
    )


def _run_boolean_filtered_rel_and_transform_suite(stock_alias: str, native_alias: str) -> None:
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .filter(~F("active"))
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(neg=~F("active"), req=~Value(False))
            .filter(active=~~F("req"))
            .values_list("name", "neg", "req")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .filter(ExpressionWrapper(Q(score__gt=20), output_field=BooleanField()))
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .filter(
                Case(
                    When(score__gte=25, then=True),
                    default=False,
                    output_field=BooleanField(),
                )
            )
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(
                poem_notes=FilteredRelation(
                    "notes",
                    condition=Q(IStartsWith(F("notes__body"), "poem")),
                )
            )
            .filter(poem_notes__isnull=False)
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(
                no_notes=FilteredRelation("notes", condition=Q(Value(False))),
                exact_notes=FilteredRelation(
                    "notes",
                    condition=Q(
                        ExpressionWrapper(
                            Q(Exact(F("notes__body"), "Draft by Beta")),
                            output_field=BooleanField(),
                        )
                    ),
                ),
            )
            .filter(exact_notes__isnull=False, no_notes__isnull=True)
            .values_list("name", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItemNote.objects.using(a)
            .annotate(
                matching_item=FilteredRelation(
                    "item",
                    condition=Q(body__icontains=F("item__name")),
                )
            )
            .filter(matching_item__isnull=False)
            .values_list("body", flat=True)
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .annotate(
                null_add=F("score") + None,
                null_radd=None + F("score"),
                prod=ExpressionWrapper(F("amount") * F("score"), output_field=FloatField()),
            )
            .values_list("name", "null_add", "null_radd", "prod")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a)
            .alias(d_alias=F("created_on"))
            .annotate(yr=F("d_alias__year"))
            .values_list("name", "yr")
        ),
        stock_alias,
        native_alias,
    )
    _assert_parity(
        lambda a: list(
            ErpItem.objects.using(a).values("name", "created_on__year")
        ),
        stock_alias,
        native_alias,
    )


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_raw_sql_output_fields_use_django_converters(env, request):
    stock, unified, _ = request.getfixturevalue(env)

    def read(alias):
        rows = ErpItem.objects.using(alias).annotate(
            raw_bool=RawSQL("score", [], output_field=BooleanField()),
            raw_text=RawSQL("score", [], output_field=CharField()),
            raw_date=RawSQL("%s", ["2024-04-15"], output_field=models.DateField()),
            raw_duration=RawSQL("score", [], output_field=models.DurationField()),
        )
        keys = ("raw_bool", "raw_text", "raw_date", "raw_duration")
        first = rows.first()
        return list(rows.values_list(*keys)), tuple(getattr(first, key) for key in keys)

    _assert_parity(read, stock, unified)
    with stochelo.direct_driver():
        _assert_parity(read, stock, unified)


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_raw_sql_invalid_json_preserves_conversion_errors(env, request):
    stock, unified, _ = request.getfixturevalue(env)

    def read(alias):
        expr = RawSQL("score", [], output_field=models.JSONField())
        with pytest.raises(TypeError):
            ErpItem.objects.using(alias).annotate(raw=expr).values_list("raw", flat=True).first()

    read(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        read(unified)


@pytest.mark.parametrize(
    "rhs",
    [
        Value("%"),
        Lower(Value("A_B")),
        Value(r"a\b"),
        RawSQL("%s", ["a%b"], output_field=CharField()),
        RawSQL("%s || %s", ["a", "%"], output_field=CharField()),
        RawSQL("%s", [None], output_field=CharField()),
        RawSQL("%s", [True], output_field=CharField()),
        RawSQL("%s", [b"a_b"], output_field=CharField()),
        RawSQL("%s", [bytearray(b"a_b")], output_field=CharField()),
        F("alias"),
    ],
)
def test_sqlite_iexact_expression_prepares_only_first_rhs_parameter(sqlite_env, rhs):
    stock, unified, _ = sqlite_env
    items = ErpItem.objects.using(stock)
    names = ["%", "a_b", "a%b", r"a\b", "ab", "axb", "None", "True", "1", "b'a_b'", "bytearray(b'a_b')"]
    created = items.bulk_create([ErpItem(name=name, alias="a%") for name in names])
    keys = [obj.pk for obj in created]

    def matches(alias):
        return ErpItem.objects.using(alias).filter(pk__in=keys, name__iexact=rhs)

    try:
        expected = list(matches(stock).values_list("name", flat=True))
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            rows = matches(unified)
            assert rows.update(active=False) == len(expected)
            assert list(rows.values_list("name", flat=True)) == expected
            assert stochelo.get_telemetry().fallback_executions == 0
        assert list(items.filter(pk__in=keys, active=False).values_list("name", flat=True)) == expected
    finally:
        items.filter(pk__in=keys).delete()


def test_sqlite_raw_sql_does_not_prepare_parameters_as_model_fields(sqlite_env):
    from django.db import ProgrammingError

    stock, unified, _ = sqlite_env

    def read(alias):
        for value in (datetime.time(12, 34), datetime.timedelta(minutes=30)):
            expr = RawSQL("%s", [value], output_field=IntegerField())
            with pytest.raises(ProgrammingError):
                ErpItem.objects.using(alias).annotate(raw=expr).values_list("raw", flat=True).first()

    read(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        read(unified)


@pytest.mark.parametrize(
    "rhs",
    [
        1,
        uuid.UUID(int=1),
        RawSQL("%s", [1], output_field=CharField()),
    ],
)
def test_postgres_iexact_preserves_non_text_rhs_before_writes(pg_env, rhs):
    from django.db import ProgrammingError

    stock, unified, _ = pg_env
    items = ErpItem.objects.using(stock)
    row = items.create(name="1" if isinstance(rhs, RawSQL) else str(rhs))

    def assert_rejected(alias):
        qs = ErpItem.objects.using("default").filter(pk=row.pk, name__iexact=rhs).using(alias)
        with pytest.raises(ProgrammingError):
            list(qs)
        with pytest.raises(ProgrammingError):
            qs.update(active=False)
        with pytest.raises(ProgrammingError):
            qs.delete()

    try:
        assert_rejected(stock)
        with stochelo.patch_django():
            assert_rejected(unified)
            with stochelo.direct_driver():
                assert_rejected(unified)
        assert items.get(pk=row.pk).active
    finally:
        items.filter(pk=row.pk).delete()


@pytest.mark.parametrize("rhs", [1, uuid.UUID(int=1)])
def test_sqlite_iexact_coerces_integer_and_uuid_values(sqlite_env, rhs):
    stock, unified, _ = sqlite_env
    items = ErpItem.objects.using(stock)
    row = items.create(name=str(rhs))
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            stochelo.reset_telemetry()
            qs = ErpItem.objects.using("default").filter(name__iexact=rhs).using(unified)
            assert qs.get().pk == row.pk
            assert stochelo.get_telemetry().fallback_executions == 0
    finally:
        row.delete()


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("lookup", ["name", "name__in", "name__contains", "lower__iregex"])
def test_unencodable_filters_stay_lazy(env, lookup, request):
    stock, unified, _ = request.getfixturevalue(env)
    value = "path\udc80"
    rhs = [value] if lookup == "name__in" else value

    def check(alias):
        items = ErpItem.objects.using(alias)
        if lookup == "lower__iregex":
            items = items.annotate(lower=models.functions.Lower("name"))
        query = items.filter(**{lookup: rhs})
        assert not list(query.none())
        assert not list(query[:0])
        with pytest.raises(UnicodeEncodeError):
            query.count()

    check(stock)
    with stochelo.patch_django(), stochelo.direct_driver():
        check(unified)


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize(
    "condition",
    [
        Exact(F("alias"), "alp"),
        Exact(F("name"), F("alias")),
        GreaterThan(F("alias"), "b"),
        IExact(F("alias"), Value("ALP")),
        In(F("alias"), ["alp", None]),
    ],
)
def test_negated_explicit_lookups_preserve_sql_nulls(env, condition, request):
    stock, unified, _ = request.getfixturevalue(env)

    def read(alias):
        items = ErpItem.objects.using(alias)
        return (
            list(items.exclude(condition).values_list("name", flat=True)),
            list(items.filter(~condition).values_list("name", flat=True)),
            list(items.exclude(alias__iexact="ALP").values_list("name", flat=True)),
        )

    with stochelo.direct_driver():
        expected, _, by_keyword = _assert_parity(read, stock, unified)
    assert "Beta" not in expected
    assert "Beta" in by_keyword
    items = ErpItem.objects.using(stock)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            count = ErpItem.objects.using(unified).exclude(condition).update(
                score=F("score") + 100
            )
        assert count == len(expected)
        assert list(items.filter(score__gte=100).values_list("name", flat=True)) == expected
    finally:
        items.filter(score__gte=100).update(score=F("score") - 100)


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_concat_untyped_null_respects_backend_validation(env, request):
    from django.db.models.expressions import OutputFieldIsNoneError

    stock, unified, _ = request.getfixturevalue(env)
    row = ErpItem.objects.using(stock).create(name="kept", alias="original")

    def update(alias):
        expr = Concat(F("name"), Value(None), output_field=CharField())
        qs = ErpItem.objects.using(alias).filter(pk=row.pk)
        if connections[alias].vendor == "postgresql":
            with pytest.raises(OutputFieldIsNoneError):
                qs.update(alias=expr)
            with pytest.raises(OutputFieldIsNoneError):
                qs.filter(name__iexact=expr).update(alias="wrong")
        else:
            assert qs.update(alias=expr) == 1

    try:
        update(stock)
        row.refresh_from_db()
        expected = row.alias
        ErpItem.objects.using(stock).filter(pk=row.pk).update(alias="original")
        with stochelo.patch_django(), stochelo.direct_driver():
            update(unified)
            stochelo.reset_telemetry()
            typed = Concat(F("name"), Value(None, output_field=CharField()))
            qs = ErpItem.objects.using(unified).filter(pk=row.pk)
            assert qs.annotate(label=typed).get().label == "kept"
            assert stochelo.get_telemetry().fallback_executions == 0
        row.refresh_from_db()
        assert row.alias == expected
    finally:
        row.delete()


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_integer_bitwise_expressions(request, env):
    from asgiref.sync import async_to_sync

    stock, unified, _ = request.getfixturevalue(env)

    def queries(alias):
        items = ErpItem.objects.using(alias).order_by("pk")
        score = F("score")
        shifted = score.bitleftshift(2).bitand(127).bitrightshift(1)
        yield items.annotate(
            masked=score.bitand(7),
            flags=score.bitor(16),
            toggled=score.bitxor(-1),
            shifted=shifted,
            nullable=NullIf(score, Value(25)).bitxor(2),
        ).values_list("score", "masked", "flags", "toggled", "shifted", "nullable")
        yield items.alias(mask=score.bitand(8)).filter(mask=8).values_list("pk", flat=True)

    expected = [list(rows) for rows in queries(stock)]

    async def verify():
        async with stochelo.aatomic(using=unified):
            for rows, result in zip(queries(unified), expected, strict=True):
                assert await stochelo.alist(rows) == result
            alpha = ErpItem.objects.using(unified).filter(name="Alpha")
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    assert await alpha.aupdate(score=F("score").bitxor(8)) == 1
                    assert (await alpha.aget()).score == 2
                    assert await stochelo.alist(list(queries(unified))[1]) == expected[1][1:]
                    raise RuntimeError("undo")
            assert (await alpha.aget()).score == 10

    with stochelo.patch_django(), stochelo.direct_driver():
        if env == "pg_env":
            async_to_sync(verify)()
        stochelo.reset_telemetry()
        assert [list(rows) for rows in queries(unified)] == expected
        assert stochelo.get_telemetry().fallback_executions == 0


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
@pytest.mark.parametrize("extra", [False, True])
def test_update_resolves_case_in_id_set(env, extra, request):
    stock, unified, seed = request.getfixturevalue(env)
    first, second, third = seed["items"]

    def write(alias):
        items = ErpItem.objects.using(alias)
        keys = {first.pk, Case(When(pk=second.pk, then=Value(second.pk)))}
        with transaction.atomic(using=alias):
            if extra:
                matches = items.extra(where=["1=1"]).filter(Q(id__in=keys))
            else:
                matches = items.filter(id__in=keys)
            count = matches.filter(score__gt=0).update(score=0)
            rows = items.filter(pk__in=[first.pk, second.pk, third.pk])
            scores = list(rows.order_by("pk").values_list("score", flat=True))
            transaction.set_rollback(True, using=alias)
            return count, scores

    expected = write(stock)
    assert expected == (2, [0, 0, third.score])
    with stochelo.patch_django():
        assert write(stock) == expected
        with stochelo.direct_driver():
            assert write(unified) == expected


@pytest.mark.parametrize("env", ["sqlite_env", "pg_env"])
def test_implicit_expression_field_types_before_update(env, request):
    stock, unified, _ = request.getfixturevalue(env)
    row = ErpItem.objects.using(stock).create(name="test", alias="original", score=2)

    def assert_mixed_types_rejected(alias):
        items = ErpItem.objects.using(alias).filter(pk=row.pk)
        text = Value("updated", output_field=models.TextField())
        big = Value(5, output_field=models.BigIntegerField())
        with pytest.raises(FieldError, match="mixed types"):
            items.update(alias=Case(When(active=True, then=F("name")), default=text))
        with pytest.raises(FieldError, match="mixed types"):
            items.alias(large=big).filter(
                score=Case(When(active=True, then=F("score")), default=F("large"))
            ).update(alias="wrong")
        for expr in (
            Coalesce(Lower("name"), text),
            Concat("name", Value(" "), text),
            Greatest("score", big),
            Least(F("score") + 1, big),
            NullIf(F("name")[:2], text),
        ):
            with pytest.raises(FieldError, match="mixed types"):
                list(items.annotate(result=expr).values_list("result", flat=True))

    def valid_values(alias):
        big = Value(5, output_field=models.BigIntegerField())
        text = Value("updated", output_field=models.TextField())
        return ErpItem.objects.using(alias).annotate(
            maximum=Greatest(big, "score"),
            label=Coalesce("name", text, output_field=CharField()),
        ).values_list("maximum", "label").get(pk=row.pk)

    try:
        assert_mixed_types_rejected(stock)
        expected = valid_values(stock)
        with stochelo.patch_django(), stochelo.direct_driver():
            assert_mixed_types_rejected(unified)
            stochelo.reset_telemetry()
            assert valid_values(unified) == expected
            assert stochelo.get_telemetry().fallback_executions == 0
        row.refresh_from_db()
        assert row.alias == "original"
    finally:
        row.delete()


@pytest.mark.parametrize("mode", ["sync", "async", "async_tx"])
@pytest.mark.parametrize(
    "field,sql,match",
    [
        (IntegerField, "CASE WHEN nextval('erp_convert_calls') = 1 THEN 'invalid' ELSE '42' END", "invalid"),
        (FloatField, "CASE WHEN nextval('erp_convert_calls') = 1 THEN 'invalid' ELSE '42' END", "invalid"),
        (IntegerField, "to_jsonb(nextval('erp_convert_calls') + 0.25)", "1[.]25"),
    ],
)
def test_postgres_raw_numeric_conversion_does_not_repeat_query(pg_env, mode, field, sql, match):
    from asgiref.sync import async_to_sync

    stock, unified, seed = pg_env
    pk = seed["items"][0].pk
    expr = RawSQL(sql, [], output_field=field())

    async def read():
        if mode == "async_tx":
            async with stochelo.aatomic(using=unified):
                return await stochelo.alist(rows)
        return await stochelo.alist(rows)

    with connections[stock].cursor() as cur:
        cur.execute("CREATE SEQUENCE erp_convert_calls")
        try:
            with stochelo.patch_django(), stochelo.direct_driver():
                query = ErpItem.objects.using(unified).filter(pk=pk).annotate(number=expr)
                rows = query.values_list("number", flat=True)
                with pytest.raises(ValueError, match=match):
                    if mode == "sync":
                        list(rows)
                    else:
                        async_to_sync(read)()
            cur.execute("SELECT last_value, is_called FROM erp_convert_calls")
            assert cur.fetchone() == (1, True)
        finally:
            cur.execute("DROP SEQUENCE erp_convert_calls")


@pytest.mark.parametrize("value", ["invalid", b"invalid", b"52", "1_000", "9" * 50])
def test_sqlite_raw_numeric_conversion_calls_function_once(sqlite_env, value):
    _, unified, seed = sqlite_env
    conn = connections[unified]
    conn.ensure_connection()
    calls = []

    def next_value():
        calls.append(1)
        return value if len(calls) == 1 else "42"

    conn.connection.create_function("erp_next_value", 0, next_value)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            query = ErpItem.objects.using(unified).filter(pk=seed["items"][0].pk)
            expr = RawSQL("erp_next_value()", [], output_field=IntegerField())
            if value in ("invalid", b"invalid"):
                with pytest.raises(ValueError, match="invalid"):
                    query.annotate(number=expr).get()
            else:
                assert query.annotate(number=expr).get().number == int(value)
            assert len(calls) == 1
    finally:
        conn.close()


@pytest.mark.parametrize("backend", ["stock", "unified"])
@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("shape", ["models", "values", "flat"])
def test_postgres_raw_sql_reads_pending_changes(pg_env, backend, wrapped, shape):
    from asgiref.sync import async_to_sync
    from contextlib import ExitStack

    stock, unified, seed = pg_env
    alias = stock if backend == "stock" else unified
    item = seed["items"][0]
    seen = []

    def observe(execute, sql, params, many, context):
        if "jsonb_build_object" in sql:
            seen.append(params)
        return execute(sql, params, many, context)

    async def read():
        async with stochelo.aatomic(using=alias):
            query = ErpItem.objects.using(alias).filter(pk=item.pk)
            assert await query.aupdate(name="pending") == 1
            rows = query.annotate(
                data=RawSQL(
                    "jsonb_build_object('name', name, 'label', %s::text)",
                    ["O'Reilly %"],
                    output_field=models.JSONField(),
                ),
                payload=RawSQL("convert_to(name, 'UTF8')", [], output_field=models.BinaryField()),
                number=RawSQL("2.75::numeric", [], output_field=IntegerField()),
                label=RawSQL("name", []),
            )
            expected = {"name": "pending", "label": "O'Reilly %"}
            if shape == "flat":
                assert await stochelo.alist(rows.values_list("data", flat=True)) == [expected]
            elif shape == "values":
                assert await stochelo.alist(rows.values_list("data", "payload", "number", "label")) == [
                    (expected, b"pending", 2, "pending")
                ]
            else:
                [row] = await stochelo.alist(rows)
                assert (row.data, row.payload, row.number, row.label) == (expected, b"pending", 2, "pending")
            raise RuntimeError("roll back")

    with stochelo.patch_django(), stochelo.direct_driver(), ExitStack() as stack:
        if wrapped:
            stack.enter_context(connections[alias].execute_wrapper(observe))
        with pytest.raises(RuntimeError, match="roll back"):
            async_to_sync(read)()
    if wrapped:
        [params] = seen
        assert "O'Reilly %" in params
    assert ErpItem.objects.using(stock).get(pk=item.pk).name == item.name


@pytest.mark.parametrize("shape", ["aggregate", "annotation", "wrapper"])
@pytest.mark.parametrize("mode", ["sync", "async_tx"])
@pytest.mark.parametrize(
    "sql,expected",
    [
        ("CASE WHEN nextval('erp_nested_calls') = 1 THEN 'invalid' ELSE '42' END", ValueError),
        ("CASE WHEN nextval('erp_nested_calls') = 1 THEN 'Infinity'::float8 ELSE 42 END", OverflowError),
        ("nextval('erp_nested_calls')::text || '_123'", 1123),
    ],
)
def test_pg_nested_raw_sql_runs_once(pg_env, shape, mode, sql, expected):
    from asgiref.sync import async_to_sync

    stock, unified, seed = pg_env
    raw = RawSQL(sql, [], output_field=IntegerField())
    expr = ExpressionWrapper(raw, output_field=IntegerField()) if shape == "wrapper" else models.Max(raw)

    def read():
        if shape == "aggregate":
            return qs.aggregate(n=expr)["n"]
        return qs.annotate(n=expr).get().n

    async def read_async():
        async with stochelo.aatomic(using=unified):
            if shape == "aggregate":
                return (await qs.aaggregate(n=expr))["n"]
            return (await qs.annotate(n=expr).aget()).n

    with connections[stock].cursor() as cur:
        cur.execute("CREATE SEQUENCE erp_nested_calls")
        try:
            with stochelo.patch_django(), stochelo.direct_driver():
                qs = ErpItem.objects.using(unified).filter(pk=seed["items"][0].pk)
                execute = read if mode == "sync" else async_to_sync(read_async)
                if isinstance(expected, type):
                    with pytest.raises(expected):
                        execute()
                else:
                    assert execute() == expected
            cur.execute("SELECT last_value, is_called FROM erp_nested_calls")
            assert cur.fetchone() == (1, True)
        finally:
            cur.execute("DROP SEQUENCE erp_nested_calls")


@pytest.mark.parametrize("batch_size", [1, None])
def test_joined_bulk_update_in_async_transaction(pg_env, batch_size):
    from asgiref.sync import async_to_sync

    stock, unified, _ = pg_env

    def snapshot(alias):
        return ErpItem.objects.using(alias).order_by("pk").values_list("name", "score")

    initial = list(snapshot(stock))

    async def verify():
        async with stochelo.aatomic(using=unified):
            items = ErpItem.objects.using(unified)
            notes = ErpItemNote.objects.using(unified)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    changes = await stochelo.alist(items.order_by("pk"))
                    changes[0].score = F("score") + 1
                    changes[1].score = 50
                    changes[2].score = 99
                    scope = items.filter(notes__body__contains="by")
                    assert await scope.abulk_update(changes, ["score"], batch_size=batch_size) == 2
                    assert await stochelo.alist(snapshot(unified)) == [
                        ("Alpha", 11), ("Beta", 50), ("Gamma", 40)
                    ]

                    edits = await stochelo.alist(notes.order_by("pk"))
                    for note in edits:
                        note.body = "edited"
                    scope = notes.filter(item__score=11)
                    assert await scope.abulk_update(edits, ["body"], batch_size=batch_size) == 2
                    assert await notes.filter(body="edited").acount() == 2
                    raise RuntimeError("undo")
            assert await stochelo.alist(snapshot(unified)) == initial
            assert not await notes.filter(body="edited").aexists()
            if batch_size == 1:
                changes[1].score = None
                with pytest.raises(IntegrityError):
                    async with stochelo.aatomic(using=unified):
                        await items.filter(notes__body__contains="by").abulk_update(
                            changes, ["score"], batch_size=1
                        )
                assert await stochelo.alist(snapshot(unified)) == initial

    with stochelo.patch_django(), stochelo.direct_driver():
        async_to_sync(verify)()


def test_sqlite_raw_sql_aggregate_does_not_retry_invalid_value(sqlite_env):
    _, unified, seed = sqlite_env
    conn = connections[unified]
    conn.ensure_connection()
    calls = []

    def next_value():
        calls.append(1)
        return "invalid" if len(calls) == 1 else "42"

    conn.connection.create_function("erp_raw_max", 0, next_value)
    try:
        with stochelo.patch_django(), stochelo.direct_driver():
            qs = ErpItem.objects.using(unified).filter(pk=seed["items"][0].pk)
            with pytest.raises(ValueError, match="invalid"):
                qs.aggregate(n=models.Max(RawSQL("erp_raw_max()", [], output_field=IntegerField())))
        assert len(calls) == 1
    finally:
        conn.close()


def test_scoped_bulk_update_in_async_transaction(pg_env):
    from asgiref.sync import async_to_sync

    stock, unified, _ = pg_env

    def scores(alias):
        return ErpItem.objects.using(alias).order_by("pk").values_list("score", flat=True)

    initial = list(scores(stock))

    async def verify():
        items = ErpItem.objects.using(unified)
        async with stochelo.aatomic(using=unified):
            changes = await stochelo.alist(items.order_by("pk"))
            selected = items.alias(adjusted=F("score") + 5).filter(adjusted__lt=40)
            with pytest.raises(RuntimeError, match="undo"):
                async with stochelo.aatomic(using=unified):
                    for item in changes:
                        item.score = F("adjusted")
                    assert await selected.abulk_update(changes, ["score"], batch_size=1) == 2
                    assert await stochelo.alist(scores(unified)) == [15, 30, 40]
                    for item in changes:
                        item.score = F("score") + 1
                    grouped = items.annotate(total=Count("notes")).filter(total__gte=2)
                    assert await grouped.abulk_update(changes, ["score"]) == 1
                    scoped = items.filter(notes__body__contains="by").distinct()
                    assert await scoped.abulk_update(changes, ["score"]) == 2
                    assert await stochelo.alist(scores(unified)) == [17, 31, 40]
                    drafts = items.alias(
                        draft=FilteredRelation("notes", condition=Q(notes__body__startswith="Draft"))
                    ).filter(draft__isnull=False)
                    assert await drafts.abulk_update(changes, ["score"]) == 1
                    assert await stochelo.alist(scores(unified)) == [17, 32, 40]
                    raise RuntimeError("undo")
            assert await stochelo.alist(scores(unified)) == initial
            with pytest.raises(TypeError, match="Cannot filter a query once a slice has been taken"):
                async with stochelo.aatomic(using=unified):
                    await items[:1].abulk_update(changes, ["score"])
            changes[1].score = None
            with pytest.raises(IntegrityError):
                async with stochelo.aatomic(using=unified):
                    await selected.abulk_update(changes, ["score"], batch_size=1)
            assert await stochelo.alist(scores(unified)) == initial

    with stochelo.patch_django(), stochelo.direct_driver():
        async_to_sync(verify)()


def test_postgres_raw_sql_preserves_naive_timestamp(pg_env):
    from django.test import override_settings

    stock, unified, _ = pg_env

    def read(alias):
        stamp = datetime.datetime(2024, 5, 6, 13, 45)
        expr = RawSQL("%s", [stamp], output_field=models.DateTimeField())
        return ErpItem.objects.using(alias).annotate(raw=expr).values_list("raw", flat=True).first()

    with override_settings(USE_TZ=True), stochelo.direct_driver():
        _assert_parity(read, stock, unified)


def test_raw_sql_parity_sqlite(sqlite_env):
    stock_alias, uni_alias, _ = sqlite_env
    _run_raw_sql_suite(stock_alias, stock_alias)
    _run_raw_sql_suite(stock_alias, uni_alias)


def test_json_array_and_ordering_parity_sqlite(sqlite_env):
    stock_alias, uni_alias, _ = sqlite_env
    _run_json_array_and_ordering_suite(stock_alias, stock_alias)
    _run_json_array_and_ordering_suite(stock_alias, uni_alias)


def test_foreign_object_parity_sqlite(sqlite_env):
    stock_alias, uni_alias, seed = sqlite_env
    _run_foreign_object_suite(stock_alias, stock_alias, seed)
    _run_foreign_object_suite(stock_alias, uni_alias, seed)


def test_boolean_filtered_rel_and_transform_parity_sqlite(sqlite_env):
    stock_alias, uni_alias, _ = sqlite_env
    _run_boolean_filtered_rel_and_transform_suite(stock_alias, stock_alias)
    _run_boolean_filtered_rel_and_transform_suite(stock_alias, uni_alias)


def test_raw_sql_parity_postgres(pg_env):
    stock_alias, uni_alias, _ = pg_env
    _run_raw_sql_suite(stock_alias, stock_alias)
    _run_raw_sql_suite(stock_alias, uni_alias)


def test_json_array_and_ordering_parity_postgres(pg_env):
    stock_alias, uni_alias, _ = pg_env
    _run_json_array_and_ordering_suite(stock_alias, stock_alias)
    _run_json_array_and_ordering_suite(stock_alias, uni_alias)


def test_foreign_object_parity_postgres(pg_env):
    stock_alias, uni_alias, seed = pg_env
    _run_foreign_object_suite(stock_alias, stock_alias, seed)
    _run_foreign_object_suite(stock_alias, uni_alias, seed)


def test_boolean_filtered_rel_and_transform_parity_postgres(pg_env):
    stock_alias, uni_alias, _ = pg_env
    _run_boolean_filtered_rel_and_transform_suite(stock_alias, stock_alias)
    _run_boolean_filtered_rel_and_transform_suite(stock_alias, uni_alias)
