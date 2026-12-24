import datetime
import os

from postgres_test_database import POSTGRES_TEST_DATABASE
import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY="stochelo-django-official-parity-test",
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
        INSTALLED_APPS=["django.contrib.contenttypes", "django.contrib.postgres"],
        USE_TZ=True,
        TIME_ZONE="UTC",
        DEFAULT_AUTO_FIELD="django.db.models.BigAutoField",
    )
    django.setup()

from django.contrib.postgres.aggregates import ArrayAgg
from django.contrib.postgres.fields import ArrayField, DateRangeField, DateTimeRangeField
from django.db import connections, models
from django.db.models import F, Func, Q, Value
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.test.utils import override_settings
from django.utils import timezone
import pytest

import stochelo


class W23QuotedTableModel(models.Model):
    label = models.CharField(max_length=64, default="init")
    score = models.IntegerField(default=0)

    class Meta:
        app_label = "contenttypes"
        db_table = '"stochelo_w23_quoted_table"'
        ordering = ["id"]


class W23QuotedColumnModel(models.Model):
    id = models.AutoField(primary_key=True, db_column='"quoted_id"')
    label = models.CharField(max_length=64, default="init", db_column='"quoted_label"')
    score = models.IntegerField(default=0, db_column='"quoted_score"')

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_quoted_col_table"
        ordering = ["id"]


class W23JsonAggRow(models.Model):
    grp = models.CharField(max_length=32)
    raw_text = models.CharField(max_length=128, default="")
    payload = models.JSONField(null=True)
    json_list = ArrayField(models.JSONField(), null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_json_agg_row"
        ordering = ["id"]


class W23RangeRow(models.Model):
    label = models.CharField(max_length=64)
    dates = DateRangeField(null=True)
    dates_inner = DateRangeField(null=True)
    timestamps = DateTimeRangeField(null=True)
    timestamps_inner = DateTimeRangeField(null=True)

    class Meta:
        app_label = "contenttypes"
        db_table = "stochelo_w23_range_row"
        ordering = ["id"]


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
    connections.settings[alias] = full_cfg


def _pg_connect_kwargs() -> dict:
    kwargs: dict = {
        "host": os.environ.get("PGHOST", "localhost"),
        "port": os.environ.get("PGPORT", "5432"),
        "dbname": POSTGRES_TEST_DATABASE,
        "connect_timeout": 2,
    }
    user = os.environ.get("PGUSER", "")
    password = os.environ.get("PGPASSWORD", "")
    if user:
        kwargs["user"] = user
    if password:
        kwargs["password"] = password
    return kwargs


def _pg_cfg(engine: str) -> dict:
    return {
        "ENGINE": engine,
        "NAME": POSTGRES_TEST_DATABASE,
        "USER": os.environ.get("PGUSER", ""),
        "PASSWORD": os.environ.get("PGPASSWORD", ""),
        "HOST": os.environ.get("PGHOST", "localhost"),
        "PORT": os.environ.get("PGPORT", "5432"),
    }


def _check_pg_available() -> bool:
    try:
        import psycopg

        conn = psycopg.connect(**_pg_connect_kwargs())
        conn.close()
        return True
    except Exception:
        return False


PG_AVAILABLE = _check_pg_available()


def _install_clean(*, direct_driver: bool = False) -> None:
    if stochelo.is_installed():
        stochelo.uninstall()
    stochelo.install()
    if direct_driver:
        stochelo.enable_direct_driver()
    else:
        stochelo.disable_direct_driver()
    stochelo.reset_telemetry()


def _uninstall_clean() -> None:
    stochelo.disable_direct_driver()
    if stochelo.is_installed():
        stochelo.uninstall()


@pytest.fixture(scope="module")
def sqlite_quoted_aliases(tmp_path_factory):
    db_file = str(tmp_path_factory.mktemp("w23_sqlite") / "w23.sqlite3")
    _register_alias("w23_sq_stock", {"ENGINE": "django.db.backends.sqlite3", "NAME": db_file})
    _register_alias("w23_sq_uni", {"ENGINE": "stochelo.backends.sqlite3", "NAME": db_file})
    conn = connections["w23_sq_stock"]
    with conn.schema_editor() as editor:
        for model in (W23QuotedTableModel, W23QuotedColumnModel):
            editor.create_model(model)
    yield ("w23_sq_stock", "w23_sq_uni")
    _uninstall_clean()
    for alias in ("w23_sq_stock", "w23_sq_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


@pytest.fixture(scope="module")
def pg_aliases():
    if not PG_AVAILABLE:
        pytest.skip("PostgreSQL is not reachable")
    _register_alias("w23_pg_stock", _pg_cfg("django.db.backends.postgresql"))
    _register_alias("w23_pg_uni", _pg_cfg("stochelo.backends.postgresql"))
    conn = connections["w23_pg_stock"]
    tables = [
        '"stochelo_w23_quoted_table"',
        '"stochelo_w23_quoted_col_table"',
        '"stochelo_w23_json_agg_row"',
        '"stochelo_w23_range_row"',
    ]
    with conn.cursor() as cur:
        for tbl in tables:
            cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
    with conn.schema_editor() as editor:
        for model in (W23QuotedTableModel, W23QuotedColumnModel, W23JsonAggRow, W23RangeRow):
            editor.create_model(model)
    yield ("w23_pg_stock", "w23_pg_uni")
    _uninstall_clean()
    with conn.cursor() as cur:
        for tbl in tables:
            cur.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
    for alias in ("w23_pg_stock", "w23_pg_uni"):
        try:
            connections[alias].close()
        except Exception:
            pass


def _exercise_quoted_crud(alias: str, model: type[models.Model]) -> dict:
    model.objects.using(alias).all().delete()
    default_obj = model.objects.using(alias).create()
    labeled_obj = model.objects.using(alias).create(label="alpha", score=10)
    extra_obj = model.objects.using(alias).create(label="beta", score=20)

    filtered = list(
        model.objects.using(alias)
        .filter(score__gte=10)
        .order_by("id")
        .values_list("label", "score")
    )
    values_rows = list(
        model.objects.using(alias)
        .filter(pk=labeled_obj.pk)
        .values("id", "label", "score")
    )
    updated_count = (
        model.objects.using(alias)
        .filter(label="alpha")
        .update(label="alpha_updated", score=15)
    )
    extra_obj.score = 25
    extra_obj.save(using=alias, update_fields=["score"])

    model.objects.using(alias).bulk_create(
        [model(label="gamma", score=30), model(label="delta", score=40)]
    )
    gamma = model.objects.using(alias).get(label="gamma")
    gamma.score = 35
    model.objects.using(alias).bulk_update([gamma], ["score"])

    after_updates = list(
        model.objects.using(alias).order_by("score").values_list("label", "score")
    )
    deleted_count, _ = model.objects.using(alias).filter(score__gte=35).delete()
    default_obj.delete(using=alias)
    remaining = list(
        model.objects.using(alias).order_by("score").values_list("label", "score")
    )
    return {
        "default_label": default_obj.label,
        "filtered": filtered,
        "values_match_pk": values_rows[0]["id"] == labeled_obj.pk,
        "values_label": values_rows[0]["label"],
        "updated_count": updated_count,
        "after_updates": after_updates,
        "deleted_count": deleted_count,
        "remaining": remaining,
    }


@pytest.mark.parametrize("model", [W23QuotedTableModel, W23QuotedColumnModel])
@pytest.mark.parametrize("alias_idx,direct_driver", [(0, False), (1, True)])
def test_prequoted_identifiers_crud_sqlite(sqlite_quoted_aliases, model, alias_idx, direct_driver):
    alias = sqlite_quoted_aliases[alias_idx]
    _uninstall_clean()
    expected = _exercise_quoted_crud(sqlite_quoted_aliases[0], model)

    _install_clean(direct_driver=direct_driver)
    try:
        actual = _exercise_quoted_crud(alias, model)
        snap = stochelo.get_telemetry()
    finally:
        _uninstall_clean()

    assert actual == expected
    assert snap.native_executions > 0


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL is not reachable")
@pytest.mark.parametrize("model", [W23QuotedTableModel, W23QuotedColumnModel])
@pytest.mark.parametrize("alias_idx,direct_driver", [(0, False), (1, False), (1, True)])
def test_prequoted_identifiers_crud_postgres(pg_aliases, model, alias_idx, direct_driver):
    alias = pg_aliases[alias_idx]
    _uninstall_clean()
    expected = _exercise_quoted_crud(pg_aliases[0], model)

    _install_clean(direct_driver=direct_driver)
    try:
        actual = _exercise_quoted_crud(alias, model)
        snap = stochelo.get_telemetry()
    finally:
        _uninstall_clean()

    assert actual == expected
    assert snap.native_executions > 0


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL is not reachable")
@pytest.mark.parametrize("alias_idx,direct_driver", [(0, False), (1, False), (1, True)])
def test_array_agg_jsonfield_postgres(pg_aliases, alias_idx, direct_driver):
    stock_alias = pg_aliases[0]
    target_alias = pg_aliases[alias_idx]

    _uninstall_clean()
    W23JsonAggRow.objects.using(stock_alias).all().delete()
    W23JsonAggRow.objects.using(stock_alias).bulk_create(
        [
            W23JsonAggRow(
                grp="langs",
                raw_text='"pl"',
                payload={"lang": "pl", "n": 1},
                json_list=[{"k": "v"}, "pl", 1, None],
            ),
            W23JsonAggRow(
                grp="langs",
                raw_text='{"a": 1}',
                payload={"lang": "en", "n": 2},
                json_list=["en", [1, 2]],
            ),
            W23JsonAggRow(
                grp="langs",
                raw_text="123",
                payload={"other": True},
                json_list=[],
            ),
            W23JsonAggRow(grp="mixed", raw_text="s", payload="123"),
            W23JsonAggRow(grp="mixed", raw_text="d", payload={"nested": [1, True, None]}),
            W23JsonAggRow(grp="mixed", raw_text="l", payload=["x", 2]),
            W23JsonAggRow(grp="mixed", raw_text="i", payload=42),
            W23JsonAggRow(grp="mixed", raw_text="jnull", payload=Value(None, models.JSONField())),
            W23JsonAggRow(grp="mixed", raw_text="sqlnull", payload=None),
        ]
    )

    def _run_queries(alias: str) -> dict:
        qs = W23JsonAggRow.objects.using(alias)
        key_agg = qs.filter(grp="langs").aggregate(
            arrayagg=ArrayAgg(
                KeyTransform("lang", "payload"),
                filter=Q(payload__lang__isnull=False),
            )
        )
        key_agg_ordered = qs.filter(grp="langs").aggregate(
            arrayagg=ArrayAgg(
                KeyTransform("lang", "payload"),
                filter=Q(payload__lang__isnull=False),
                order_by=KeyTransform("lang", "payload"),
            )
        )
        key_text_agg = qs.filter(grp="langs").aggregate(
            arrayagg=ArrayAgg(
                KeyTextTransform("lang", "payload"),
                filter=Q(payload__lang__isnull=False),
                order_by=KeyTextTransform("lang", "payload"),
            )
        )
        mixed_agg = qs.filter(grp="mixed").aggregate(
            all_vals=ArrayAgg("payload", order_by="id"),
        )
        raw_text_agg = qs.filter(grp="langs").aggregate(
            texts=ArrayAgg("raw_text", order_by="id"),
        )
        annotated_values = list(
            qs.values("grp")
            .annotate(
                arr=ArrayAgg("payload", order_by="id"),
                langs=ArrayAgg(
                    KeyTransform("lang", "payload"),
                    filter=Q(payload__lang__isnull=False),
                    order_by=KeyTransform("lang", "payload"),
                ),
            )
            .order_by("grp")
        )
        array_field_rows = list(
            qs.filter(grp="langs").order_by("id").values_list("json_list", flat=True)
        )
        return {
            "key_agg": key_agg,
            "key_agg_ordered": key_agg_ordered,
            "key_text_agg": key_text_agg,
            "mixed_agg": mixed_agg,
            "raw_text_agg": raw_text_agg,
            "annotated_values": annotated_values,
            "array_field_rows": array_field_rows,
        }

    expected = _run_queries(stock_alias)
    assert expected["key_agg"] == {"arrayagg": ["pl", "en"]}
    assert expected["key_agg_ordered"] == {"arrayagg": ["en", "pl"]}
    assert expected["key_text_agg"] == {"arrayagg": ["en", "pl"]}
    assert expected["mixed_agg"] == {
        "all_vals": ["123", {"nested": [1, True, None]}, ["x", 2], 42, None, None]
    }
    assert expected["raw_text_agg"] == {"texts": ['"pl"', '{"a": 1}', "123"]}

    _install_clean(direct_driver=direct_driver)
    try:
        actual = _run_queries(target_alias)
        snap = stochelo.get_telemetry()
    finally:
        _uninstall_clean()

    assert actual == expected
    assert snap.native_executions > 0


@pytest.mark.skipif(not PG_AVAILABLE, reason="PostgreSQL is not reachable")
@pytest.mark.parametrize("use_tz", [False, True])
@pytest.mark.parametrize("alias_idx,direct_driver", [(0, False), (1, False), (1, True)])
def test_datetime_range_contains_postgres(pg_aliases, use_tz, alias_idx, direct_driver):
    stock_alias = pg_aliases[0]
    target_alias = pg_aliases[alias_idx]

    dates = [
        datetime.date(2016, 1, 1),
        datetime.date(2016, 1, 2),
        datetime.date(2016, 1, 3),
        datetime.date(2016, 1, 4),
        datetime.date(2016, 2, 2),
    ]
    naive_ts = [
        datetime.datetime(2016, 1, 1, 0, 0),
        datetime.datetime(2016, 1, 2, 1, 0),
        datetime.datetime(2016, 1, 2, 12, 0),
        datetime.datetime(2016, 1, 3, 0, 0),
        datetime.datetime(2016, 1, 3, 1, 0),
    ]
    aware_ts = [timezone.make_aware(dt, datetime.timezone.utc) for dt in naive_ts]

    with override_settings(USE_TZ=use_tz, TIME_ZONE="UTC"):
        _uninstall_clean()
        W23RangeRow.objects.using(stock_alias).all().delete()
        ts_src = aware_ts if use_tz else naive_ts
        W23RangeRow.objects.using(stock_alias).bulk_create(
            [
                W23RangeRow(
                    label="match_a",
                    dates=(dates[0], dates[3]),
                    dates_inner=(dates[1], dates[2]),
                    timestamps=(ts_src[0], ts_src[3]),
                    timestamps_inner=(ts_src[1], ts_src[2]),
                ),
                W23RangeRow(
                    label="match_b",
                    dates=(dates[0], dates[3]),
                    dates_inner=(dates[1], dates[2]),
                    timestamps=(aware_ts[0], aware_ts[3]),
                    timestamps_inner=(ts_src[1], ts_src[2]),
                ),
                W23RangeRow(
                    label="miss",
                    dates=(dates[3], dates[4]),
                    timestamps=(ts_src[3], ts_src[4]),
                ),
            ]
        )

        filter_args = [
            ("scalar", ts_src[1]),
            ("tuple", (ts_src[1], ts_src[2])),
            ("value_date", Value(dates[0])),
            (
                "func_lower",
                Func(F("dates"), function="lower", output_field=models.DateTimeField()),
            ),
            ("f_inner", F("timestamps_inner")),
        ]
        if not use_tz:
            filter_args.append(("aware_scalar", aware_ts[1]))
            filter_args.append(("aware_tuple", (aware_ts[1], aware_ts[2])))

        def _run_range_queries(alias: str) -> dict[str, list[str]]:
            out: dict[str, list[str]] = {}
            for name, arg in filter_args:
                out[name] = list(
                    W23RangeRow.objects.using(alias)
                    .filter(timestamps__contains=arg)
                    .order_by("label")
                    .values_list("label", flat=True)
                )
            return out

        expected = _run_range_queries(stock_alias)
        for name, labels in expected.items():
            assert labels == ["match_a", "match_b"], f"stock mismatch on {name}"

        _install_clean(direct_driver=direct_driver)
        try:
            actual = _run_range_queries(target_alias)
            snap = stochelo.get_telemetry()
        finally:
            _uninstall_clean()

        assert actual == expected
        assert snap.native_executions > 0
