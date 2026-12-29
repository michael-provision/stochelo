import copy
import os
import pickle
import tempfile

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-query-proxy-bitwise-union-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.db import DatabaseError, NotSupportedError, connections, models, transaction
from django.db.models import F, Q, Value, sql
from django.db.models.query import EmptyQuerySet
from django.db.models.sql.where import NothingNode
import psycopg
import pytest

import stochelo


class W14Tag(models.Model):
    name = models.CharField(max_length=32, unique=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_tag"


class W14Owner(models.Model):
    label = models.CharField(max_length=64)
    rank = models.IntegerField(null=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_owner"


class W14Item(models.Model):
    owner = models.ForeignKey(
        W14Owner, on_delete=models.CASCADE, related_name="items"
    )
    backup_owner = models.ForeignKey(
        W14Owner, null=True, on_delete=models.SET_NULL, related_name="backup_items"
    )
    name = models.CharField(max_length=64)
    score = models.IntegerField(null=True)
    order = models.IntegerField(default=0)
    tags = models.ManyToManyField(W14Tag, related_name="items")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w14_item"


_ALL_MODELS = [W14Tag, W14Owner, W14Item]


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


def _pg_available() -> bool:
    try:
        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=int(os.environ.get("PGPORT", "5432")),
            user=os.environ.get("PGUSER", "postgres"),
            password=os.environ.get("PGPASSWORD", ""),
            dbname=POSTGRES_TEST_DATABASE,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _drop_models(db_alias: str) -> None:
    conn = connections[db_alias]
    is_pg = conn.vendor == "postgresql"
    tables = [
        W14Item._meta.get_field("tags").remote_field.through._meta.db_table,
        *[m._meta.db_table for m in reversed(_ALL_MODELS)],
    ]
    with conn.cursor() as cur:
        for tbl in tables:
            suffix = " CASCADE" if is_pg else ""
            cur.execute(f'DROP TABLE IF EXISTS "{tbl}"{suffix}')


def _seed_db(db_alias: str) -> dict:
    conn = connections[db_alias]
    _drop_models(db_alias)
    with conn.schema_editor() as se:
        for m in _ALL_MODELS:
            se.create_model(m)

    t_red = W14Tag.objects.using(db_alias).create(name="red")
    t_blue = W14Tag.objects.using(db_alias).create(name="blue")
    t_green = W14Tag.objects.using(db_alias).create(name="green")

    o_split = W14Owner.objects.using(db_alias).create(label="split-owner", rank=10, active=True)
    o_single = W14Owner.objects.using(db_alias).create(label="single-owner", rank=20, active=True)
    o_null = W14Owner.objects.using(db_alias).create(label="null-rank-owner", rank=None, active=True)
    o_empty = W14Owner.objects.using(db_alias).create(label="empty-owner", rank=30, active=False)

    i1 = W14Item.objects.using(db_alias).create(
        owner=o_split, backup_owner=o_single, name="alpha", score=10, order=7
    )
    i2 = W14Item.objects.using(db_alias).create(
        owner=o_split, backup_owner=None, name="beta", score=20, order=5
    )
    i3 = W14Item.objects.using(db_alias).create(
        owner=o_single, backup_owner=o_null, name="alpha", score=20, order=6
    )
    i4 = W14Item.objects.using(db_alias).create(
        owner=o_null, backup_owner=None, name="gamma", score=None, order=-1
    )
    i5 = W14Item.objects.using(db_alias).create(
        owner=o_null, backup_owner=o_empty, name="delta", score=30, order=5
    )

    i1.tags.add(t_red, t_blue)
    i2.tags.add(t_blue, t_green)
    i3.tags.add(t_red)
    i5.tags.add(t_green)

    return {
        "tags": (t_red, t_blue, t_green),
        "owners": (o_split, o_single, o_null, o_empty),
        "items": (i1, i2, i3, i4, i5),
    }


def _assert_parity_zero_fallback(fn, *, require_native: bool = True):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock, f"Mismatch:\n  native={native!r}\n  stock ={stock!r}"
    if require_native:
        assert snap.fallback_executions == 0, f"Unexpected fallback: {snap}"
        assert snap.native_executions > 0, f"Expected native execution: {snap}"
    return native


def _assert_parity_fallback_allowed(fn):
    stock = fn()
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        native = fn()
        snap = stochelo.get_telemetry()
    assert native == stock, f"Mismatch:\n  native={native!r}\n  stock ={stock!r}"
    return native, snap


def _run_all_proxy_bitwise_union_checks(db: str, *, is_pg: bool) -> None:
    _seed_db(db)

    # =========================================================================
    # 1. Non-poisoning read-only qs.query inspection + mutation invalidation
    # =========================================================================

    def _inspect_sql_and_execute():
        qs = W14Item.objects.using(db).filter(score__gte=10).order_by("id")
        assert isinstance(qs.query, sql.Query)
        assert qs.query is qs.query
        sql_s, params = qs.query.sql_with_params()
        text = str(qs.query)
        comp_sql, comp_params = qs.query.get_compiler(qs.db).as_sql()
        assert sql_s == comp_sql and params == comp_params
        assert "stochelo_w14_item" in text
        _ = (
            qs.query.distinct_fields,
            qs.query.is_sliced,
            qs.query.combinator,
            qs.query.select_related,
            qs.query.where,
            qs.query.annotations,
            qs.query.group_by,
            qs.query.annotation_select,
            qs.query.extra_select,
            isinstance(qs, EmptyQuerySet),
        )
        cnt = qs.count()
        ex = qs.exists()
        names = [obj.name for obj in qs]
        return (cnt, ex, names)

    _assert_parity_zero_fallback(_inspect_sql_and_execute)

    def _inspect_order_by_and_rechain():
        qs = W14Item.objects.using(db).filter(score__isnull=False).order_by("-score")
        ordering = tuple(qs.query.order_by)
        return list(qs.order_by(*ordering, "pk").values_list("name", flat=True))

    _assert_parity_zero_fallback(_inspect_order_by_and_rechain)

    def _separate_backup_owner_joins():
        owners = W14Owner.objects.using(db)
        backed = owners.filter(items__backup_owner__isnull=False)
        mixed = backed.filter(items__backup_owner__label__isnull=True)
        combined = (backed | backed).filter(items__backup_owner__label__isnull=True)
        with transaction.atomic(using=db):
            results = (
                sorted(mixed.values_list("label", "items__name")),
                combined.count(),
                mixed.update(active=False),
                sorted(owners.filter(active=False).values_list("label", flat=True)),
            )
            transaction.set_rollback(True, using=db)
            return results

    assert _assert_parity_zero_fallback(_separate_backup_owner_joins) == (
        [("null-rank-owner", "gamma"), ("split-owner", "beta")],
        2,
        2,
        ["empty-owner", "null-rank-owner", "split-owner"],
    )

    def _inspect_clone_detached_from_owner():
        qs = W14Item.objects.using(db).filter(score__gte=10).order_by("id")
        cloned_q = qs.query.clone()
        assert type(cloned_q) is sql.Query
        cloned_q.set_empty()
        chained_q = qs.query.chain()
        assert type(chained_q) is sql.Query
        chained_q.clear_ordering(force=True)
        return list(qs.values_list("name", flat=True))

    _assert_parity_zero_fallback(_inspect_clone_detached_from_owner)

    def _inspect_combinator_query_stays_native():
        q1 = W14Item.objects.using(db).filter(order__gte=6)
        q2 = W14Item.objects.using(db).filter(order__lte=5)
        u = q1.union(q2).order_by("id")
        assert u.query.combinator == "union"
        _ = u.query.sql_with_params()
        _ = str(u.query)
        return (u.count(), u.exists(), [x.name for x in u])

    _assert_parity_zero_fallback(_inspect_combinator_query_stays_native)

    def _inspect_inplace_filter_drops_shadow():
        qs = W14Item.objects.using(db).filter(score__isnull=False)
        _ = qs.query.sql_with_params()
        qs._filter_or_exclude_inplace(False, (), {"score__gte": 20})
        return list(qs.order_by("id").values_list("name", flat=True))

    _assert_parity_zero_fallback(_inspect_inplace_filter_drops_shadow)

    def _inspect_subquery_shadow_stays_native():
        sub = W14Item.objects.using(db).filter(score__gte=20).values("owner_id")
        _ = str(sub.query)
        return list(
            W14Owner.objects.using(db)
            .filter(id__in=sub)
            .order_by("id")
            .values_list("label", flat=True)
        )

    _assert_parity_zero_fallback(_inspect_subquery_shadow_stays_native)

    def _reuse_resolved_subquery():
        sub = W14Item.objects.using(db).filter(score__gte=20).values("owner_id")
        owners = W14Owner.objects.using(db)
        sub.resolve_expression(sql.Query(W14Owner))
        return list(
            owners.filter(id__in=sub).order_by("id").values_list("label", flat=True)
        )

    _assert_parity_zero_fallback(_reuse_resolved_subquery)

    with stochelo.patch_django():
        sub = W14Item.objects.using(db).filter(owner__active=True).values("owner_id")
        source = sub.query
        aliases = copy.deepcopy(source.table_map)
        resolved = sub.resolve_expression(sql.Query(W14Owner))
        assert resolved.table_map != aliases
        assert source.table_map == aliases
        assert sub._native_plan is not None
        source.table_map[W14Item._meta.db_table].append("changed")
        assert W14Owner.objects.using(db).filter(id__in=sub)._native_plan is None

    def _inspect_deepcopy_stays_native():
        qs = W14Item.objects.using(db).filter(score__gte=10).order_by("id")
        _ = qs.query.order_by
        copied = copy.deepcopy(qs)
        return list(copied.values_list("name", flat=True))

    _assert_parity_zero_fallback(_inspect_deepcopy_stays_native)

    # Pickling qs and qs.query produces plain sql.Query and matches stock
    with stochelo.patch_django():
        qs = W14Item.objects.using(db).filter(score__gte=10).order_by("id")
        _ = qs.query.sql_with_params()
        raw_q = pickle.loads(pickle.dumps(qs.query))
        assert type(raw_q) is sql.Query
        assert raw_q.sql_with_params() == qs.query.sql_with_params()
        raw_qs = pickle.loads(pickle.dumps(qs))
        assert type(raw_qs._query) is sql.Query
        assert [x.name for x in raw_qs] == ["alpha", "beta", "alpha", "delta"]

    # Mutation invalidation soundness tests (MUST invalidate and match stock Django)
    def _mutate_add_extra():
        qs = W14Item.objects.using(db).filter(score__gte=20).order_by("id")
        qs.query.add_extra({"extra_num": "42"}, None, None, None, None, None)
        return [(x.name, x.extra_num) for x in qs]

    res, snap = _assert_parity_fallback_allowed(_mutate_add_extra)
    assert res == [("beta", 42), ("alpha", 42), ("delta", 42)]
    assert snap.fallback_executions == 1

    def _mutate_clear_ordering():
        qs = W14Item.objects.using(db).filter(score__isnull=False).order_by("-score")
        qs.query.clear_ordering(force=True)
        return sorted(qs.values_list("name", flat=True))

    _, snap = _assert_parity_fallback_allowed(_mutate_clear_ordering)
    assert snap.fallback_executions == 1

    def _mutate_setattr_low_mark():
        qs = W14Item.objects.using(db).order_by("id")
        qs.query.low_mark = 2
        return list(qs.values_list("name", flat=True))

    res, snap = _assert_parity_fallback_allowed(_mutate_setattr_low_mark)
    assert len(res) == 3
    assert snap.fallback_executions == 1

    def _mutate_set_limits():
        qs = W14Item.objects.using(db).order_by("id")
        qs.query.set_limits(1, 3)
        return list(qs.values_list("name", flat=True))

    res, snap = _assert_parity_fallback_allowed(_mutate_set_limits)
    assert res == ["beta", "alpha"]
    assert snap.fallback_executions == 1

    def _mutate_add_q():
        qs = W14Item.objects.using(db).order_by("id")
        qs.query.add_q(Q(score__gte=30))
        if hasattr(qs, "_native_plan"):
            assert qs._native_plan is None
            assert type(qs._query) is sql.Query
            assert qs._native_fallback_reason == "direct_query_access"
        return list(qs.values_list("name", flat=True))

    res, _ = _assert_parity_fallback_allowed(_mutate_add_q)
    assert res == ["delta"]

    def _mutate_where_children_inplace():
        qs = W14Item.objects.using(db).filter(score__gte=10).order_by("id")
        qs.query.where.children.append(NothingNode())
        return (qs.count(), list(qs.values_list("name", flat=True)))

    res, snap = _assert_parity_fallback_allowed(_mutate_where_children_inplace)
    assert res == (0, [])
    assert snap.fallback_executions >= 1

    def _mutate_where_negated_inplace():
        qs = W14Item.objects.using(db).filter(name="alpha").order_by("id")
        qs.query.where.negated = True
        out = list(qs.values_list("name", flat=True))
        if hasattr(qs, "_native_plan"):
            assert qs._native_plan is None
            assert type(qs._query) is sql.Query
            assert qs._native_fallback_reason == "direct_query_access"
        return out

    res, _ = _assert_parity_fallback_allowed(_mutate_where_negated_inplace)
    assert res == ["beta", "gamma", "delta"]

    def _mutate_annotations_dict_inplace():
        qs = W14Item.objects.using(db).filter(name="beta").order_by("id")
        qs.query.annotations["injected"] = Value(7)
        return [(x.name, getattr(x, "injected", None)) for x in qs]

    res, snap = _assert_parity_fallback_allowed(_mutate_annotations_dict_inplace)
    assert res == [("beta", 7)]
    assert snap.fallback_executions == 1

    def _mutate_extra_dict_inplace():
        qs = W14Item.objects.using(db).filter(name="beta").order_by("id")
        qs.query.extra["ex_col"] = ("99", ())
        return [(x.name, getattr(x, "ex_col", None)) for x in qs]

    res, snap = _assert_parity_fallback_allowed(_mutate_extra_dict_inplace)
    assert res == [("beta", 99)]
    assert snap.fallback_executions == 1

    # =========================================================================
    # 2. Native QuerySet bitwise combinators (|, &, ^)
    # =========================================================================

    bitwise_cases = [
        # Basic OR / AND / XOR
        lambda: list(
            (
                W14Owner.objects.using(db).filter(rank=10)
                | W14Owner.objects.using(db).filter(rank=30)
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (
                W14Owner.objects.using(db).filter(active=True)
                & W14Owner.objects.using(db).filter(rank__gte=20)
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (
                W14Owner.objects.using(db).filter(active=True)
                ^ W14Owner.objects.using(db).filter(rank__gte=20)
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # ALL / EMPTY identities
        lambda: list(
            (W14Owner.objects.using(db).all() | W14Owner.objects.using(db).filter(rank=10))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(rank=10) | W14Owner.objects.using(db).all())
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).all() & W14Owner.objects.using(db).filter(rank=10))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(rank=10) & W14Owner.objects.using(db).all())
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).all() ^ W14Owner.objects.using(db).filter(rank=10))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(rank=10) ^ W14Owner.objects.using(db).all())
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # EmptyQuerySet (.none()) identities
        lambda: list(
            (W14Owner.objects.using(db).none() | W14Owner.objects.using(db).filter(rank=10))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(rank=10) | W14Owner.objects.using(db).none())
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).none() & W14Owner.objects.using(db).filter(rank=10))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(rank=10) & W14Owner.objects.using(db).none())
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).none() ^ W14Owner.objects.using(db).filter(rank=10))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(rank=10) ^ W14Owner.objects.using(db).none())
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # Statically empty IN list with |, &, ^
        lambda: list(
            (W14Owner.objects.using(db).filter(id__in=[]) | W14Owner.objects.using(db).filter(rank=20))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(id__in=[]) & W14Owner.objects.using(db).filter(rank=20))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (W14Owner.objects.using(db).filter(id__in=[]) ^ W14Owner.objects.using(db).filter(rank=20))
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # 3-valued NULL XOR: o_null has rank=None, active=True -> active=True ^ rank>=20 MUST include o_null!
        lambda: list(
            (
                W14Owner.objects.using(db).filter(rank__gte=20)
                ^ W14Owner.objects.using(db).filter(active=True)
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # Chained 3-way XOR
        lambda: list(
            (
                W14Owner.objects.using(db).filter(active=True)
                ^ W14Owner.objects.using(db).filter(rank__gte=10)
                ^ W14Owner.objects.using(db).filter(rank__gte=20)
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # OR join promotion: one-sided reverse FK INNER JOIN MUST promote to LEFT OUTER JOIN
        # so empty-owner (zero items!) is NOT dropped
        lambda: list(
            (
                W14Owner.objects.using(db).filter(items__name="alpha")
                | W14Owner.objects.using(db).filter(label="empty-owner")
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        lambda: list(
            (
                W14Owner.objects.using(db).filter(label="empty-owner")
                | W14Owner.objects.using(db).filter(items__name="alpha")
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # OR join promotion with non-nullable forward FK on one side
        lambda: list(
            (
                W14Item.objects.using(db).filter(owner__label="split-owner")
                | W14Item.objects.using(db).filter(score=30)
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # OR join promotion with nullable forward FK on one side
        lambda: list(
            (
                W14Item.objects.using(db).filter(backup_owner__label="single-owner")
                | W14Item.objects.using(db).filter(score__isnull=True)
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # OR both sides joining same reverse FK
        lambda: list(
            (
                W14Owner.objects.using(db).filter(items__name="alpha")
                | W14Owner.objects.using(db).filter(items__name="beta")
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # AND splitting overlapping multi-valued reverse FK joins (must match split-owner!)
        lambda: list(
            (
                W14Owner.objects.using(db).filter(items__name="alpha")
                & W14Owner.objects.using(db).filter(items__score=20)
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # AND splitting overlapping M2M joins (must match i1 with red + blue!)
        lambda: list(
            (
                W14Item.objects.using(db).filter(tags__name="red")
                & W14Item.objects.using(db).filter(tags__name="blue")
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        lambda: list(
            (
                W14Owner.objects.using(db).filter(items__name="alpha")
                & W14Owner.objects.using(db).filter(items__name="beta")
            ).values_list("label", "items__name")
        ),
        lambda: list(
            (
                W14Item.objects.using(db).filter(tags__name="red")
                & W14Item.objects.using(db).filter(tags__name="blue")
            ).values_list("name", "tags__name")
        ),
        lambda: list(
            (
                W14Item.objects.using(db).filter(tags__name="blue")
                & W14Item.objects.using(db).filter(tags__name="red")
            ).values_list("name", "tags__name")
        ),
        lambda: list(
            W14Item.objects.using(db).filter(tags__name="red").values_list("name", "tags__name")
            & W14Item.objects.using(db).filter(tags__name="blue").values_list("name", "tags__name")
        ),
        lambda: sorted(
            (
                W14Item.objects.using(db).filter(tags__name="red")
                | W14Item.objects.using(db).filter(tags__name="red").filter(tags__name="blue")
            ).values_list("name", "tags__name")
        ),
        lambda: sorted(
            W14Owner.objects.using(db)
            .filter(items__name="alpha")
            .filter(items__name="beta")
            .filter(items__name="alpha")
            .values_list("label", "items__name")
            | W14Owner.objects.using(db)
            .filter(items__name="alpha")
            .filter(items__name="beta")
            .values_list("label", "items__name")
        ),
        # Combined (q1 & q2) | q3 with MV + M2M joins
        lambda: list(
            (
                (
                    W14Item.objects.using(db).filter(tags__name="red")
                    & W14Item.objects.using(db).filter(tags__name="blue")
                )
                | W14Item.objects.using(db).filter(score__isnull=True)
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Ordering preservation (rhs explicit non-empty wins, else lhs kept)
        lambda: list(
            (
                W14Item.objects.using(db).filter(score__gte=10).order_by("-score")
                | W14Item.objects.using(db).filter(name="alpha").order_by("name", "id")
            ).values_list("name", "score")
        ),
        lambda: list(
            (
                W14Item.objects.using(db).filter(score__gte=10).order_by("-score", "id")
                | W14Item.objects.using(db).filter(name="alpha")
            ).values_list("name", "score")
        ),
        # values() / values_list() matching fields + distinct() matching
        lambda: list(
            (
                W14Item.objects.using(db).filter(score=10).values("name", "score")
                | W14Item.objects.using(db).filter(score=30).values("name", "score")
            ).order_by("name")
        ),
        lambda: list(
            (
                W14Owner.objects.using(db).filter(items__name="alpha").distinct()
                | W14Owner.objects.using(db).filter(items__name="beta").distinct()
            )
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # select_related + prefetch_related on LHS and matching select_related on both sides
        lambda: [
            (it.name, it.owner.label)
            for it in (
                W14Item.objects.using(db).select_related("owner").filter(score=10)
                | W14Item.objects.using(db).filter(score=30)
            ).order_by("id")
        ],
        lambda: [
            (it.name, it.owner.label)
            for it in (
                W14Item.objects.using(db).select_related("owner").filter(owner__label="active")
                | W14Item.objects.using(db).select_related("owner").filter(score=30)
            ).order_by("id")
        ],
        lambda: [
            (it.name, it.owner.label)
            for it in (
                W14Item.objects.using(db).select_related("owner").filter(owner__label="active")
                & W14Item.objects.using(db).select_related("owner").filter(score__gte=10)
            ).order_by("id")
        ],
        lambda: [
            (it.name, sorted(t.name for t in it.tags.all()))
            for it in (
                W14Item.objects.using(db).prefetch_related("tags").filter(score=10)
                | W14Item.objects.using(db).filter(score=30)
            ).order_by("id")
        ],
    ]
    for case in bitwise_cases:
        _assert_parity_zero_fallback(case)

    # Non-mutation & .query inspection on combined bitwise QuerySet
    def _bitwise_query_inspection():
        lhs = W14Owner.objects.using(db).filter(items__name="alpha")
        rhs = W14Owner.objects.using(db).filter(label="empty-owner")
        comb = lhs | rhs
        _ = comb.query.sql_with_params()
        return (
            list(comb.order_by("id").values_list("label", flat=True)),
            list(lhs.order_by("id").values_list("label", flat=True)),
            list(rhs.order_by("id").values_list("label", flat=True)),
        )

    _assert_parity_zero_fallback(_bitwise_query_inspection)

    # Error parity on invalid bitwise combinations
    with stochelo.patch_django():
        with pytest.raises(TypeError, match="different base models"):
            _ = W14Owner.objects.using(db).all() | W14Item.objects.using(db).all()
        with pytest.raises(TypeError, match="slice has been taken"):
            _ = W14Owner.objects.using(db).all()[:1] & W14Owner.objects.using(db).all()[:2]
        with pytest.raises(TypeError, match="combined queryset"):
            u = W14Owner.objects.using(db).filter(rank=10).union(
                W14Owner.objects.using(db).filter(rank=20)
            )
            _ = u | W14Owner.objects.using(db).filter(rank=30)
        with pytest.raises(TypeError, match="unique query"):
            _ = (
                W14Owner.objects.using(db).distinct()
                | W14Owner.objects.using(db).all()
            )
        with pytest.raises(TypeError, match="same values"):
            _ = (
                W14Owner.objects.using(db).values("label")
                | W14Owner.objects.using(db).values("rank")
            )

    # =========================================================================
    # 3. Native combinator subqueries in __in + union().values_list().order_by()
    # =========================================================================

    combinator_in_cases = [
        # Plain UNION (values + values_list flat)
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(name="alpha")
                .values("score")
                .union(W14Item.objects.using(db).filter(name="delta").values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                id__in=W14Item.objects.using(db)
                .filter(name="beta")
                .values_list("id", flat=True)
                .union(W14Item.objects.using(db).filter(name="gamma").values_list("id", flat=True))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # UNION ALL
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(name="alpha")
                .values("score")
                .union(
                    W14Item.objects.using(db).filter(name="beta").values("score"),
                    all=True,
                )
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # INTERSECTION
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(score__gte=10)
                .values("score")
                .intersection(W14Item.objects.using(db).filter(score__lte=20).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # DIFFERENCE
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(score__gte=10)
                .values("score")
                .difference(W14Item.objects.using(db).filter(score=20).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Ordered + sliced combinator subquery in __in (SQLite & PG 18!)
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(score__gte=10)
                .values("score")
                .union(W14Item.objects.using(db).filter(score=30).values("score"))
                .order_by("-score")[:2]
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Negated exclude(id__in=union) (non-nullable PK)
        lambda: list(
            W14Item.objects.using(db)
            .exclude(
                id__in=W14Item.objects.using(db)
                .filter(name="alpha")
                .values("id")
                .union(W14Item.objects.using(db).filter(name="delta").values("id"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Negated exclude(score__in=union) on NULLABLE column (non-null subquery -> NULL row INCLUDED!)
        lambda: list(
            W14Item.objects.using(db)
            .exclude(
                score__in=W14Item.objects.using(db)
                .filter(score=10)
                .values("score")
                .union(W14Item.objects.using(db).filter(score=20).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Negated exclude(score__in=union) when subquery CONTAINS NULL (3VL: only NULL row kept!)
        lambda: list(
            W14Item.objects.using(db)
            .exclude(
                score__in=W14Item.objects.using(db)
                .filter(score=10)
                .values("score")
                .union(W14Item.objects.using(db).filter(score__isnull=True).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Bridge path (via Q OR + combinator subquery with inspected shadow)
        lambda: (
            lambda u: (
                u.query.sql_with_params(),
                list(
                    W14Item.objects.using(db)
                    .filter(Q(score__in=u) | Q(name="gamma"))
                    .order_by("id")
                    .values_list("name", flat=True)
                ),
            )[1]
        )(
            W14Item.objects.using(db)
            .filter(score=10)
            .values("score")
            .union(W14Item.objects.using(db).filter(score=30).values("score"))
        ),
        # Empty combinator in filter / exclude
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(id__in=[])
                .values("score")
                .union(W14Item.objects.using(db).filter(id__in=[]).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        lambda: list(
            W14Item.objects.using(db)
            .exclude(
                score__in=W14Item.objects.using(db)
                .filter(id__in=[])
                .values("score")
                .union(W14Item.objects.using(db).filter(id__in=[]).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Nested combinator inside __in: (q1 U q2) \ q3
        lambda: list(
            W14Item.objects.using(db)
            .filter(
                score__in=W14Item.objects.using(db)
                .filter(score=10)
                .values("score")
                .union(W14Item.objects.using(db).filter(score=20).values("score"))
                .difference(W14Item.objects.using(db).filter(score=20).values("score"))
            )
            .order_by("id")
            .values_list("name", flat=True)
        ),
        # Reverse-relation __in with combinator subquery
        lambda: list(
            W14Owner.objects.using(db)
            .filter(
                items__in=W14Item.objects.using(db)
                .filter(name="alpha")
                .values("id")
                .union(W14Item.objects.using(db).filter(name="delta").values("id"))
            )
            .distinct()
            .order_by("id")
            .values_list("label", flat=True)
        ),
        # union().order_by(...).values_list(...) and union().values_list(...).order_by(...)
        lambda: list(
            W14Item.objects.using(db)
            .filter(order__gte=6)
            .union(W14Item.objects.using(db).filter(order__lte=5))
            .order_by("-pk")
            .values_list("order", flat=True)
        ),
        lambda: list(
            W14Item.objects.using(db)
            .filter(order__gte=6)
            .union(W14Item.objects.using(db).filter(order__lte=5))
            .values_list("order", flat=True)
            .order_by("-pk")
        ),
        lambda: list(
            W14Item.objects.using(db)
            .filter(order__gte=6)
            .union(W14Item.objects.using(db).filter(order__lte=5))
            .order_by("-name", "pk")
            .values_list("order", flat=True)
        ),
        lambda: list(
            W14Item.objects.using(db)
            .filter(order__gte=6)
            .union(W14Item.objects.using(db).filter(order__lte=5))
            .values_list("order", flat=True)
            .order_by("-name", "pk")
        ),
        lambda: list(
            W14Item.objects.using(db)
            .filter(order__gte=6)
            .union(W14Item.objects.using(db).filter(order__lte=5))
            .values("order")
            .order_by("-name", "pk")
        ),
        lambda: list(
            W14Item.objects.using(db)
            .filter(order__gte=6)
            .union(W14Item.objects.using(db).filter(order__lte=5))
            .values_list("order", flat=True)
            .order_by("-pk")
            .order_by()
            .order_by("order")
        ),
    ]
    for case in combinator_in_cases:
        _assert_parity_zero_fallback(case)

    def projected_orders():
        items = W14Item.objects.using(db)
        return (
            items.filter(order__gte=6).union(items.filter(order__lte=5))
            .values_list("order", flat=True).order_by("-pk")
        )

    expected_orders = list(projected_orders())
    assert len(expected_orders) > len(set(expected_orders))
    with stochelo.patch_django():
        stochelo.reset_telemetry()
        assert projected_orders().count() == len(expected_orders)
        assert projected_orders()[:10].count() == len(expected_orders[:10])
        snap = stochelo.get_telemetry()
        assert snap.fallback_executions == 0
        assert snap.native_executions == 2

    def _combined_filter_errors():
        items = W14Item.objects.using(db).defer("score")
        left = items.filter(name="alpha")
        right = items.filter(name="beta")
        errors = []
        for combined in (left.union(right), left.intersection(right), left.difference(right)):
            projected = combined.values("name")
            for operation in (
                lambda: combined.filter(name="gamma"),
                lambda: combined.exclude(name="alpha"),
                lambda: combined.in_bulk([1]),
                lambda: projected.only("name"),
                lambda: projected.defer("name"),
                lambda: projected.select_related("owner"),
            ):
                with pytest.raises(NotSupportedError) as exc:
                    operation()
                errors.append(str(exc.value))
        return errors

    _assert_parity_fallback_allowed(_combined_filter_errors)

    # Branch-level ORDER BY in compound subquery: valid on PG 18, raises DatabaseError on SQLite
    def _branch_ordered_union_in():
        q1 = W14Item.objects.using(db).filter(score__gte=20).order_by("score").values("id")
        q2 = W14Item.objects.using(db).filter(score=10).order_by("score").values("id")
        return list(
            W14Item.objects.using(db)
            .exclude(id__in=q1.union(q2))
            .order_by("id")
            .values_list("name", flat=True)
        )

    if is_pg or django.VERSION >= (6, 1):
        _assert_parity_zero_fallback(_branch_ordered_union_in)
    else:
        with pytest.raises(DatabaseError):
            _branch_ordered_union_in()
        with stochelo.patch_django():
            stochelo.reset_telemetry()
            with pytest.raises(DatabaseError):
                _branch_ordered_union_in()
            snap = stochelo.get_telemetry()
            assert snap.fallback_executions == 0


def test_proxy_bitwise_union_standard_sqlite():
    _run_all_proxy_bitwise_union_checks("default", is_pg=False)


def test_proxy_bitwise_union_unified_sqlite():
    with tempfile.NamedTemporaryFile(suffix=".sqlite3", delete=False) as tf:
        db_path = tf.name
    alias = "w14_sqlite_unified"
    _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_path})
    try:
        _run_all_proxy_bitwise_union_checks(alias, is_pg=False)
    finally:
        _unregister_alias(alias)
        try:
            os.unlink(db_path)
        except OSError:
            pass


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_proxy_bitwise_union_standard_postgres18():
    alias = "w14_pg_standard"
    _register_alias(
        alias,
        {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "USER": os.environ.get("PGUSER", "postgres"),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        },
    )
    try:
        _run_all_proxy_bitwise_union_checks(alias, is_pg=True)
    finally:
        try:
            _drop_models(alias)
        except Exception:
            pass
        _unregister_alias(alias)


@pytest.mark.skipif(not _pg_available(), reason="PostgreSQL 18 not reachable")
def test_proxy_bitwise_union_unified_postgres18():
    alias = "w14_pg_unified"
    _register_alias(
        alias,
        {
            "ENGINE": "stochelo.backends.postgresql",
            "NAME": POSTGRES_TEST_DATABASE,
            "HOST": os.environ.get("PGHOST", "localhost"),
            "PORT": os.environ.get("PGPORT", "5432"),
            "USER": os.environ.get("PGUSER", "postgres"),
            "PASSWORD": os.environ.get("PGPASSWORD", ""),
        },
    )
    try:
        _run_all_proxy_bitwise_union_checks(alias, is_pg=True)
    finally:
        try:
            _drop_models(alias)
        except Exception:
            pass
        _unregister_alias(alias)
