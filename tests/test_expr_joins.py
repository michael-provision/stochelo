import datetime
from decimal import Decimal
import os
from unittest.mock import PropertyMock, patch
import uuid

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-expr-joins-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.auth"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.auth.models import Group, Permission, User
from django.contrib.contenttypes.models import ContentType
from django.db import NotSupportedError, connections, models
from django.db.models import (
    Case,
    CharField,
    Count,
    F,
    FloatField,
    IntegerField,
    JSONField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Cast, Coalesce, JSONObject, Lower, Substr
import pytest

import stochelo


class W10Parent(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4)
    root = models.ForeignKey("self", null=True, on_delete=models.SET_NULL, related_name="subparents")
    name = models.CharField(max_length=64)
    priority = models.CharField(max_length=16, default="LOW")
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    flag = models.BooleanField(default=True)
    opt = models.CharField(max_length=64, null=True)
    meta = models.JSONField(null=True, default=dict)
    day = models.DateField(null=True)
    tm = models.TimeField(null=True)
    created_at = models.DateTimeField()

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_parent"
        ordering = ["created_at", "id"]


class W10Tag(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_tag"


class W10Reviewer(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_reviewer"


class W10Article(models.Model):
    parent = models.ForeignKey(W10Parent, on_delete=models.CASCADE, related_name="children")
    seq = models.IntegerField(default=0)
    title = models.CharField(max_length=64)
    text = models.TextField(null=True)
    amount = models.DecimalField(max_digits=10, decimal_places=2, null=True)
    priority = models.CharField(max_length=16, default="LOW")
    created_at = models.DateTimeField()
    tags = models.ManyToManyField(W10Tag, related_name="articles")
    reviewers = models.ManyToManyField(W10Reviewer, related_name="articles")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_article"


class W10Review(models.Model):
    parent = models.ForeignKey(W10Parent, on_delete=models.CASCADE, related_name="reviews")
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_review"


class W10Member(models.Model):
    name = models.CharField(max_length=64)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_member"


class W10Team(models.Model):
    name = models.CharField(max_length=64)
    members = models.ManyToManyField(W10Member, through="W10Membership", related_name="teams")

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_team"


class W10Membership(models.Model):
    member = models.ForeignKey(W10Member, on_delete=models.CASCADE, related_name="memberships")
    team = models.ForeignKey(W10Team, on_delete=models.CASCADE, related_name="memberships")
    role = models.CharField(max_length=32)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w10_membership"


W10_MODELS = (
    W10Parent,
    W10Tag,
    W10Reviewer,
    W10Article,
    W10Review,
    W10Member,
    W10Team,
    W10Membership,
    ContentType,
    Permission,
    Group,
    User,
)
W10_DROP_TABLES = (
    "stochelo_w10_article_tags",
    "stochelo_w10_article_reviewers",
    "stochelo_w10_article",
    "stochelo_w10_review",
    "stochelo_w10_tag",
    "stochelo_w10_reviewer",
    "stochelo_w10_membership",
    "stochelo_w10_team",
    "stochelo_w10_member",
    "stochelo_w10_parent",
    "auth_user_groups",
    "auth_user_user_permissions",
    "auth_group_permissions",
    "auth_user",
    "auth_group",
    "auth_permission",
    "django_content_type",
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


def _pg_reachable() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(
            host=os.environ.get("PGHOST", "localhost"),
            port=os.environ.get("PGPORT", "5432"),
            dbname=POSTGRES_TEST_DATABASE,
            user=os.environ.get("PGUSER") or None,
            password=os.environ.get("PGPASSWORD") or None,
            connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _drop_tables(alias: str) -> None:
    conn = connections[alias]
    with conn.cursor() as cur:
        for table in W10_DROP_TABLES:
            cur.execute(f'DROP TABLE IF EXISTS "{table}"')


def _seed_db(alias: str) -> dict:
    _drop_tables(alias)
    conn = connections[alias]
    with conn.schema_editor() as ed:
        for model in W10_MODELS:
            ed.create_model(model)

    t0 = datetime.datetime(2025, 4, 1, 9, 0, tzinfo=datetime.timezone.utc)
    p1 = W10Parent.objects.using(alias).create(
        id=uuid.UUID("11111111-1111-4111-8111-111111111111"),
        name="Alpha",
        priority="HIGH",
        amount=Decimal("12.34"),
        flag=True,
        opt=None,
        meta={"kind": "root", "nums": [1, 2]},
        day=datetime.date(2025, 4, 1),
        tm=datetime.time(9, 15, 0),
        created_at=t0,
    )
    p2 = W10Parent.objects.using(alias).create(
        id=uuid.UUID("22222222-2222-4222-8222-222222222222"),
        root=p1,
        name="Beta",
        priority="LOW",
        amount=None,
        flag=False,
        opt="present",
        meta={"kind": "child"},
        day=None,
        tm=None,
        created_at=t0 + datetime.timedelta(hours=1),
    )
    p3 = W10Parent.objects.using(alias).create(
        id=uuid.UUID("33333333-3333-4333-8333-333333333333"),
        name="Gamma",
        priority="HIGH",
        amount=Decimal("0.50"),
        flag=True,
        opt="gamma-opt",
        meta=None,
        day=datetime.date(2025, 4, 3),
        tm=datetime.time(14, 0, 0),
        created_at=t0 + datetime.timedelta(hours=2),
    )

    a1 = W10Article.objects.using(alias).create(
        parent=p1,
        seq=1,
        title="Rust Core",
        text="hello_one",
        amount=Decimal("5.50"),
        priority="LOW",
        created_at=t0,
    )
    a2 = W10Article.objects.using(alias).create(
        parent=p1,
        seq=2,
        title="SQL Planner",
        text="hello_two",
        amount=Decimal("9.99"),
        priority="HIGH",
        created_at=t0 + datetime.timedelta(minutes=10),
    )
    a3 = W10Article.objects.using(alias).create(
        parent=p2,
        seq=1,
        title="Empty Body",
        text=None,
        amount=None,
        priority="HIGH",
        created_at=t0 + datetime.timedelta(minutes=20),
    )

    t_rust = W10Tag.objects.using(alias).create(name="rust")
    t_py = W10Tag.objects.using(alias).create(name="python")
    t_sql = W10Tag.objects.using(alias).create(name="sql")

    r_alice = W10Reviewer.objects.using(alias).create(name="alice")
    r_bob = W10Reviewer.objects.using(alias).create(name="bob")

    a1.tags.add(t_rust, t_py)
    a1.reviewers.add(r_alice)
    a2.tags.add(t_rust, t_sql)
    a2.reviewers.add(r_bob)
    a3.tags.add(t_py)

    W10Review.objects.using(alias).create(parent=p1, score=10)
    W10Review.objects.using(alias).create(parent=p2, score=3)

    alex = W10Member.objects.using(alias).create(name="Alex")
    jane = W10Member.objects.using(alias).create(name="Jane")
    team_a = W10Team.objects.using(alias).create(name="TeamA")
    team_b = W10Team.objects.using(alias).create(name="TeamB")
    team_c = W10Team.objects.using(alias).create(name="TeamC")
    W10Membership.objects.using(alias).create(member=alex, team=team_a, role="lead")
    W10Membership.objects.using(alias).create(member=alex, team=team_b, role="member")
    W10Membership.objects.using(alias).create(member=jane, team=team_b, role="lead")
    W10Membership.objects.using(alias).create(member=alex, team=team_c, role="member")

    ct_auth = ContentType.objects.using(alias).create(app_label="auth", model="user")
    ct_other = ContentType.objects.using(alias).create(app_label="blog", model="post")
    p_add = Permission.objects.using(alias).create(
        codename="add_user", name="Can add user", content_type=ct_auth
    )
    p_view = Permission.objects.using(alias).create(
        codename="view_post", name="Can view post", content_type=ct_other
    )
    g_editors = Group.objects.using(alias).create(name="editors")
    g_readers = Group.objects.using(alias).create(name="readers")
    g_editors.permissions.add(p_add)
    g_readers.permissions.add(p_view)
    u_alice = User.objects.using(alias).create(username="alice")
    u_bob = User.objects.using(alias).create(username="bob")
    u_alice.groups.add(g_editors, g_readers)
    u_bob.groups.add(g_readers)

    return {
        "p1": p1,
        "p2": p2,
        "p3": p3,
        "a1": a1,
        "a2": a2,
        "a3": a3,
        "alex": alex,
        "u_alice": u_alice,
        "u_bob": u_bob,
    }


def _run_parity(fn, *, expect_native: bool = True, stock_fn=None):
    stochelo.uninstall()
    stock_res = (stock_fn or fn)()
    stochelo.install()
    stochelo.reset_telemetry()
    try:
        native_res = fn()
        snap = stochelo.get_telemetry()
    finally:
        stochelo.uninstall()
    assert native_res == stock_res, f"Mismatch:\n  native={native_res!r}\n  stock ={stock_res!r}"
    if expect_native:
        assert snap.fallback_executions == 0, (
            f"Unexpected fallback: reasons={snap.fallback_reasons}"
        )
        assert snap.native_executions >= 1
    return native_res


@pytest.fixture(
    scope="module",
    params=["sqlite", "sqlite_unified", "pg", "pg_unified"],
)
def db_env(request):
    mode = request.param
    if mode in ("pg", "pg_unified") and not _pg_reachable():
        pytest.skip("PostgreSQL 18 not reachable")

    stochelo.uninstall()
    if mode == "sqlite":
        alias = "default"
        data = _seed_db(alias)
        data["stock_alias"] = alias
        yield mode, alias, data
        stochelo.uninstall()
        _drop_tables(alias)
        return

    if mode == "sqlite_unified":
        alias = "w10_sqlite_unified"
        _register_alias(alias, {"ENGINE": "stochelo.backends.sqlite3", "NAME": ":memory:"})
        data = _seed_db(alias)
        data["stock_alias"] = alias
        yield mode, alias, data
        stochelo.uninstall()
        _drop_tables(alias)
        _unregister_alias(alias)
        return

    if mode == "pg":
        alias = "w10_pg"
        _register_alias(alias, _pg_base_cfg("django.db.backends.postgresql"))
        data = _seed_db(alias)
        data["stock_alias"] = alias
        yield mode, alias, data
        stochelo.uninstall()
        _drop_tables(alias)
        _unregister_alias(alias)
        return

    alias = "w10_pg_unified"
    stock_alias = "w10_pg_unified_stock"
    _register_alias(alias, _pg_base_cfg("stochelo.backends.postgresql"))
    _register_alias(stock_alias, _pg_base_cfg("django.db.backends.postgresql"))
    data = _seed_db(alias)
    data["stock_alias"] = stock_alias
    yield mode, alias, data
    stochelo.uninstall()
    _drop_tables(alias)
    _unregister_alias(stock_alias)
    _unregister_alias(alias)


def test_json_object_empty_scalars_nested_and_wire_decoding(db_env):
    _mode, alias, _data = db_env

    def run_values():
        rows = list(
            W10Parent.objects.using(alias)
            .annotate(
                empty=JSONObject(),
                obj=JSONObject(
                    a="name",
                    b=Cast("amount", TextField()),
                    c="root__name",
                    d=Value(42),
                    e=Value(True),
                    f=Value(None),
                    g=Value(1.5),
                    h=Coalesce("opt", Value("none")),
                    i=Substr("name", 1, 3),
                    j=Lower("name"),
                    k=JSONObject(inner="name", empty_inner=JSONObject()),
                    lit_str=Value("constant"),
                    cond=Case(When(priority="HIGH", then=Value("H")), default=Value("L")),
                    meta="meta",
                    day="day",
                    tm="tm",
                ),
            )
            .values("name", "empty", "obj")
        )
        for row in rows:
            assert type(row["empty"]) is dict
            assert type(row["obj"]) is dict
            assert type(row["obj"]["k"]) is dict
            assert row["empty"] == {}
            assert row["obj"]["k"]["empty_inner"] == {}
        return rows

    _run_parity(run_values)

    def run_models():
        objs = list(
            W10Parent.objects.using(alias).annotate(
                empty=JSONObject(),
                payload=JSONObject(
                    a="name",
                    b=Cast("amount", TextField()),
                    c="root__name",
                    n=Value(9),
                ),
            )
        )
        for o in objs:
            assert type(o.empty) is dict
            assert type(o.payload) is dict
        return [(o.name, o.empty, o.payload) for o in objs]

    _run_parity(run_models)

    def run_values_list():
        rows = list(
            W10Parent.objects.using(alias)
            .annotate(
                payload=JSONObject(
                    a="name",
                    amt=Cast("amount", TextField()),
                    missing=Value(None),
                )
            )
            .values_list("name", "payload")
        )
        for _name, payload in rows:
            assert type(payload) is dict
        return rows

    _run_parity(run_values_list)

    def run_values_list_flat():
        rows = list(
            W10Parent.objects.using(alias)
            .annotate(payload=JSONObject(a="name", flag="flag"))
            .values_list("payload", flat=True)
        )
        for payload in rows:
            assert type(payload) is dict
        return rows

    _run_parity(run_values_list_flat)


def test_json_object_inside_correlated_subquery(db_env):
    _mode, alias, _data = db_env

    def run_subq_implicit():
        sub = Subquery(
            W10Article.objects.using(alias)
            .filter(parent_id=OuterRef("pk"))
            .order_by("seq")
            .annotate(
                obj=JSONObject(
                    seq="seq",
                    title="title",
                    text="text",
                    amt=Cast("amount", TextField()),
                    nested=JSONObject(p="priority"),
                )
            )
            .values("obj")[:1]
        )
        rows = list(W10Parent.objects.using(alias).annotate(first_art=sub).values("name", "first_art"))
        for r in rows:
            assert r["first_art"] is None or type(r["first_art"]) is dict
        return rows

    res = _run_parity(run_subq_implicit)
    by_name = {r["name"]: r["first_art"] for r in res}
    assert by_name["Alpha"]["seq"] == 1
    assert by_name["Alpha"]["nested"] == {"p": "LOW"}
    assert by_name["Beta"]["text"] is None
    assert by_name["Gamma"] is None

    def run_subq_explicit_jsonfield():
        sub = Subquery(
            W10Article.objects.using(alias)
            .filter(parent_id=OuterRef("pk"))
            .order_by("-seq")
            .annotate(obj=JSONObject(seq="seq", title="title"))
            .values("obj")[:1],
            output_field=JSONField(),
        )
        objs = list(W10Parent.objects.using(alias).annotate(last_art=sub))
        for o in objs:
            assert o.last_art is None or type(o.last_art) is dict
        return [(o.name, o.last_art) for o in objs]

    _run_parity(run_subq_explicit_jsonfield)

    def run_subq_coalesce_empty():
        sub = Subquery(
            W10Article.objects.using(alias)
            .filter(parent_id=OuterRef("pk"))
            .order_by("seq")
            .annotate(obj=JSONObject(title="title"))
            .values("obj")[:1]
        )
        rows = list(
            W10Parent.objects.using(alias)
            .annotate(art_or_empty=Coalesce(sub, JSONObject()))
            .values_list("name", "art_or_empty")
        )
        for _n, val in rows:
            assert type(val) is dict
        return rows

    _run_parity(run_subq_coalesce_empty)


def test_json_object_not_supported_feature_guard(db_env):
    _mode, alias, _data = db_env
    conn = connections[alias]
    stochelo.install()
    try:
        features_cls = type(conn.features)
        if hasattr(getattr(features_cls, "has_json_object_function", None), "__get__"):
            ctx = patch.object(
                features_cls,
                "has_json_object_function",
                new_callable=PropertyMock,
                return_value=False,
            )
        else:
            ctx = patch.object(conn.features, "has_json_object_function", False)
        with ctx:
            with pytest.raises(NotSupportedError, match="JSONObject"):
                list(W10Parent.objects.using(alias).annotate(o=JSONObject()))
    finally:
        stochelo.uninstall()


def test_multi_valued_order_by_reverse_fk_and_m2m(db_env):
    _mode, alias, _data = db_env

    _run_parity(
        lambda: list(
            W10Parent.objects.using(alias)
            .filter(priority__in=["HIGH", "LOW"])
            .order_by("id", "children__id")
            .values("id", "children__id", "children__title")
        )
    )
    _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .order_by("id", "-tags__name")
            .values_list("id", "tags__name")
        )
    )
    _run_parity(
        lambda: [o.id for o in W10Parent.objects.using(alias).order_by("id", "children__id")]
    )
    _run_parity(
        lambda: [
            o.id
            for o in W10Parent.objects.using(alias).order_by(
                "id", F("children__id").desc(nulls_last=True)
            )
        ]
    )
    _run_parity(
        lambda: [
            o.id for o in W10Parent.objects.using(alias).order_by("id", "children__id").distinct()
        ]
    )
    _run_parity(
        lambda: list(
            W10Parent.objects.using(alias)
            .order_by("id", "children__id")
            .values("id")
            .distinct()
        )
    )
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).order_by("id", "children__id").count(),
        stock_fn=lambda: len(W10Parent.objects.using(alias).order_by("id", "children__id")),
    ) == 4
    assert _run_parity(
        lambda: W10Article.objects.using(alias).order_by("-tags__name").count(),
        stock_fn=lambda: len(W10Article.objects.using(alias).order_by("-tags__name")),
    ) == 5
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).order_by("id", "children__id").distinct().count(),
        stock_fn=lambda: len(W10Parent.objects.using(alias).order_by("id", "children__id").distinct()),
    ) == 4
    assert _run_parity(
        lambda: W10Parent.objects.using(alias)
        .order_by("id", "children__id")
        .values("id", "children__id")
        .count()
    ) == 4
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).order_by("id", "children__id")[:2].count()
    ) == 2
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).order_by("id", "children__id").exists()
    ) is True
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).order_by("id", "children__id")[3:].exists(),
        stock_fn=lambda: bool(W10Parent.objects.using(alias).order_by("id", "children__id")[3:]),
    ) is True
    assert _run_parity(
        lambda: W10Parent.objects.using(alias)
        .order_by("id", "children__id")
        .values("id", "children__id")[3:]
        .exists()
    ) is True
    assert _run_parity(
        lambda: W10Parent.objects.using(alias)
        .order_by("id", "children__id")
        .values("id", "children__id")[4:]
        .exists()
    ) is False
    # Replacing order_by drops prior order-only multi-valued join.
    assert len(
        _run_parity(
            lambda: [
                o.id
                for o in W10Parent.objects.using(alias).order_by("id", "children__id").order_by("id")
            ]
        )
    ) == 3
    assert len(
        _run_parity(
            lambda: [o.id for o in W10Parent.objects.using(alias).order_by("id", "children__id").order_by()]
        )
    ) == 3
    # Chaining filter on the same relation after order_by reuses cleanly.
    _run_parity(
        lambda: [
            o.id
            for o in W10Parent.objects.using(alias)
            .order_by("id", "children__id")
            .filter(children__text="hello_one")
        ]
    )
    _run_parity(
        lambda: [
            o.id
            for o in W10Parent.objects.using(alias)
            .filter(children__text="hello_one")
            .order_by("id", "children__id")
        ]
    )
    # Multi-valued order_by with annotate(Count(...)) and iterator().
    _run_parity(
        lambda: [
            (o.name, o.cnt)
            for o in W10Parent.objects.using(alias)
            .annotate(cnt=Count("children"))
            .order_by("id", "children__id")
        ]
    )
    _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .order_by("id", "-tags__name")
            .values_list("id", "tags__name")
            .iterator(chunk_size=2)
        )
    )


def test_disjoint_and_overlapping_multi_valued_chained_filters(db_env):
    _mode, alias, data = db_env
    u_alice = data["u_alice"]
    u_bob = data["u_bob"]
    alex = data["alex"]

    # Disjoint sticky M2M via RelatedManager (user.groups -> permissions)
    assert _run_parity(
        lambda: u_alice.groups.db_manager(alias)
        .filter(
            permissions__content_type__app_label="auth",
            permissions__codename__in=["add_user", "change_user"],
        )
        .exists()
    ) is True
    assert _run_parity(
        lambda: u_bob.groups.db_manager(alias)
        .filter(
            permissions__content_type__app_label="auth",
            permissions__codename__in=["add_user", "change_user"],
        )
        .exists()
    ) is False
    _run_parity(
        lambda: list(
            u_alice.groups.db_manager(alias)
            .filter(permissions__content_type__app_label="auth")
            .values_list("name", flat=True)
        )
    )
    _run_parity(
        lambda: list(
            u_alice.groups.db_manager(alias)
            .exclude(permissions__codename="add_user")
            .order_by("name")
            .values_list("name", flat=True)
        )
    )

    # Disjoint chained M2M and reverse-FK filters (both non-sticky and sticky)
    _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .filter(tags__name="rust")
            .filter(reviewers__name="alice")
            .order_by("id")
            .values_list("title", flat=True)
        )
    )
    _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .all()
            ._next_is_sticky()
            .filter(tags__name="rust")
            .filter(reviewers__name="alice")
            .order_by("id")
            .values_list("title", flat=True)
        )
    )
    _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .all()
            ._next_is_sticky()
            .filter(tags__name="rust")
            .exclude(reviewers__name="alice")
            .order_by("id")
            .values_list("title", flat=True)
        )
    )
    _run_parity(
        lambda: list(
            W10Parent.objects.using(alias)
            .filter(children__seq=1)
            .filter(reviews__score__gt=5)
            .values_list("name", flat=True)
        )
    )

    # Overlapping same M2M across two filter() calls MUST preserve split/sticky Django semantics.
    res_split = _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .filter(tags__name="rust")
            .filter(tags__name="python")
            .order_by("id")
            .values_list("title", flat=True)
        ),
        expect_native=False,
    )
    assert res_split == ["Rust Core"]

    res_sticky_same = _run_parity(
        lambda: list(
            W10Article.objects.using(alias)
            .all()
            ._next_is_sticky()
            .filter(tags__name="rust")
            .filter(tags__name="python")
            .order_by("id")
            .values_list("title", flat=True)
        ),
        expect_native=False,
    )
    assert res_sticky_same == []

    # Overlapping M2M through vs reverse FK to the same through table MUST reuse sticky join.
    res_through_filter = _run_parity(
        lambda: list(
            alex.teams.db_manager(alias)
            .filter(memberships__role="lead")
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        ),
        expect_native=False,
    )
    assert res_through_filter == ["TeamA"]

    res_through_exclude = _run_parity(
        lambda: list(
            alex.teams.db_manager(alias)
            .exclude(memberships__role="lead")
            .distinct()
            .order_by("name")
            .values_list("name", flat=True)
        ),
        expect_native=False,
    )
    assert res_through_exclude == ["TeamB", "TeamC"]


def test_coalesce_case_order_by_list_and_iterator_combinations(db_env):
    _mode, alias, data = db_env
    stock_alias = data["stock_alias"]

    def make_qs(db_alias: str):
        return (
            W10Article.objects.using(db_alias)
            .filter(Q(priority="HIGH") | Q(seq=1))
            .annotate(vid=Coalesce("parent__root_id", "parent_id"))
            .order_by(
                Case(
                    When(priority="HIGH", then=Value(0)),
                    default=Value(1),
                    output_field=IntegerField(),
                ),
                "created_at",
                "id",
            )
        )

    def _run_pair(builder):
        return _run_parity(lambda: builder(alias), stock_fn=lambda: builder(stock_alias))

    _run_pair(lambda a: [(o.title, o.vid) for o in make_qs(a)])
    _run_pair(lambda a: [(o.title, o.vid) for o in make_qs(a).iterator(chunk_size=2)])
    _run_pair(
        lambda a: [
            (o.title, o.vid, o.parent.name)
            for o in make_qs(a).select_related("parent", "parent__root")
        ]
    )
    _run_pair(
        lambda a: [
            (o.title, o.vid, o.parent.name)
            for o in make_qs(a).select_related("parent", "parent__root").iterator(chunk_size=2)
        ]
    )
    _run_pair(
        lambda a: [
            (o.title, o.vid)
            for o in make_qs(a)
            .select_related("parent")
            .only("id", "title", "priority", "created_at", "parent_id", "parent__id", "parent__root_id")
            .iterator(chunk_size=2)
        ]
    )
    _run_pair(lambda a: [(o.title, o.vid) for o in make_qs(a).defer("text").iterator(chunk_size=2)])
    _run_pair(lambda a: list(make_qs(a).values("title", "vid")))
    _run_pair(lambda a: list(make_qs(a).values("title", "vid").iterator(chunk_size=2)))
    _run_pair(lambda a: list(make_qs(a).values_list("title", "vid").distinct().iterator(chunk_size=2)))
    _run_pair(lambda a: [(o.title, o.vid) for o in make_qs(a)[:2]])
    _run_pair(lambda a: [(o.title, o.vid) for o in make_qs(a)[:2].iterator(chunk_size=1)])


def test_substr_with_count_aggregates_subquery_and_coalesce(db_env):
    _mode, alias, _data = db_env

    # Multi-valued Substr("children__text", 1, 5) + Count("children") merges equal 5-char prefixes!
    rows_mv = _run_parity(
        lambda: sorted(
            [
                (o.name, o.cnt, o.txt)
                for o in W10Parent.objects.using(alias).annotate(
                    cnt=Count("children"), txt=Substr("children__text", 1, 5)
                )
            ]
        )
    )
    assert rows_mv == [("Alpha", 2, "hello"), ("Beta", 1, None), ("Gamma", 0, None)]
    assert _run_parity(
        lambda: W10Parent.objects.using(alias)
        .annotate(cnt=Count("children"), txt=Substr("children__text", 1, 5))
        .count()
    ) == 3

    # Distinct prefixes (length 9 -> "hello_one" vs "hello_two" split into 2 groups for Alpha!)
    rows_mv_9 = _run_parity(
        lambda: sorted(
            [
                (o.name, o.cnt, o.txt)
                for o in W10Parent.objects.using(alias).annotate(
                    cnt=Count("children"), txt=Substr("children__text", 1, 9)
                )
            ]
        )
    )
    assert rows_mv_9 == [
        ("Alpha", 1, "hello_one"),
        ("Alpha", 1, "hello_two"),
        ("Beta", 1, None),
        ("Gamma", 0, None),
    ]
    assert _run_parity(
        lambda: W10Parent.objects.using(alias)
        .annotate(cnt=Count("children"), txt=Substr("children__text", 1, 9))
        .count()
    ) == 4

    # Substr(Min/Max/Subquery/Coalesce) + Count
    _run_parity(
        lambda: sorted(
            [
                (o.name, o.cnt, o.txt)
                for o in W10Parent.objects.using(alias).annotate(
                    cnt=Count("children"), txt=Substr(Min("children__text"), 1, 8)
                )
            ]
        )
    )
    _run_parity(
        lambda: W10Parent.objects.using(alias)
        .annotate(cnt=Count("children"), txt=Substr(Min("children__text"), 1, 8))
        .count()
    )
    _run_parity(
        lambda: sorted(
            [
                (o.name, o.cnt, o.txt)
                for o in W10Parent.objects.using(alias).annotate(
                    cnt=Count("children"), txt=Substr(Max("children__text"), 1, 8)
                )
            ]
        )
    )
    _run_parity(
        lambda: sorted(
            [
                (o.name, o.cnt, o.txt)
                for o in W10Parent.objects.using(alias).annotate(
                    cnt=Count("children"),
                    txt=Substr(
                        Subquery(
                            W10Article.objects.using(alias)
                            .filter(parent_id=OuterRef("pk"))
                            .order_by("seq")
                            .values("text")[:1]
                        ),
                        1,
                        5,
                    ),
                )
            ]
        )
    )
    _run_parity(
        lambda: W10Parent.objects.using(alias)
        .annotate(
            cnt=Count("children"),
            txt=Substr(
                Subquery(
                    W10Article.objects.using(alias)
                    .filter(parent_id=OuterRef("pk"))
                    .order_by("seq")
                    .values("text")[:1]
                ),
                1,
                5,
            ),
        )
        .count()
    )
    _run_parity(
        lambda: sorted(
            [
                (o.name, o.cnt, o.txt)
                for o in W10Parent.objects.using(alias).annotate(
                    cnt=Count("children"), txt=Substr(Coalesce("opt", Value("fallback")), 1, 5)
                )
            ]
        )
    )


def test_value_annotation_order_by_distinct_groupby_and_union(db_env):
    _mode, alias, _data = db_env

    _run_parity(
        lambda: list(
            W10Parent.objects.using(alias)
            .annotate(similarity=Value(1.0, output_field=FloatField()))
            .values("name", "similarity")
        )
    )
    _run_parity(
        lambda: [
            (o.name, o.similarity)
            for o in W10Parent.objects.using(alias)
            .annotate(similarity=Value(1.0, output_field=FloatField()))
            .order_by("-similarity", "id")
        ]
    )
    _run_parity(
        lambda: [
            (o.name, o.similarity)
            for o in W10Parent.objects.using(alias)
            .annotate(similarity=Value(1.0, output_field=FloatField()))
            .order_by(F("similarity").desc(), "id")
        ]
    )
    _run_parity(
        lambda: [
            o.name
            for o in W10Parent.objects.using(alias).order_by(
                Value("1", output_field=CharField()), "-name"
            )
        ]
    )
    _run_parity(
        lambda: [
            (o.name, o.similarity)
            for o in W10Parent.objects.using(alias)
            .annotate(similarity=Value(1.0, output_field=FloatField()))
            .filter(similarity__gte=0.5)
            .distinct()
            .order_by("-similarity", "id")
        ]
    )
    _run_parity(
        lambda: sorted(
            [
                (r["priority"], r["similarity"], r["cnt"])
                for r in W10Parent.objects.using(alias)
                .values("priority")
                .annotate(similarity=Value(1.0, output_field=FloatField()), cnt=Count("id"))
                .order_by("-similarity", "priority")
            ]
        )
    )
    _run_parity(
        lambda: [
            (o.name, o.similarity)
            for o in W10Parent.objects.using(alias)
            .order_by()
            .filter(priority="LOW")
            .annotate(similarity=Value(0.5, output_field=FloatField()))
            .union(
                W10Parent.objects.using(alias)
                .order_by()
                .filter(priority="HIGH")
                .annotate(similarity=Value(1.0, output_field=FloatField()))
            )
            .order_by("-similarity", "name")
        ]
    )
    _run_parity(
        lambda: list(
            W10Parent.objects.using(alias)
            .order_by()
            .filter(priority="LOW")
            .annotate(similarity=Value(0.5, output_field=FloatField()))
            .values("name", "similarity")
            .union(
                W10Parent.objects.using(alias)
                .order_by()
                .filter(priority="HIGH")
                .annotate(similarity=Value(1.0, output_field=FloatField()))
                .values("name", "similarity")
            )
            .order_by("-similarity", "name")
        )
    )


def test_reverse_fk_isnull_distinct_count_exists_values(db_env):
    _mode, alias, _data = db_env

    assert _run_parity(
        lambda: [
            o.name for o in W10Parent.objects.using(alias).filter(children__isnull=False).distinct()
        ]
    ) == ["Alpha", "Beta"]
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).filter(children__isnull=False).distinct().count()
    ) == 2
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).filter(children__isnull=False).distinct().exists()
    ) is True
    assert _run_parity(
        lambda: list(
            W10Parent.objects.using(alias)
            .filter(children__isnull=False)
            .distinct()
            .values("name")
        )
    ) == [{"name": "Alpha"}, {"name": "Beta"}]
    assert _run_parity(
        lambda: [o.name for o in W10Parent.objects.using(alias).filter(children__isnull=True)]
    ) == ["Gamma"]
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).filter(children__isnull=True).count()
    ) == 1
    assert _run_parity(
        lambda: W10Parent.objects.using(alias).filter(children__isnull=True).exists()
    ) is True
    assert _run_parity(
        lambda: [o.name for o in W10Parent.objects.using(alias).exclude(children__isnull=True)]
    ) == ["Alpha", "Beta"]
