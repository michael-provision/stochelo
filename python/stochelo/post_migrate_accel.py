from __future__ import annotations

import asyncio
from functools import wraps
import sys
from typing import Any
import weakref

from asgiref.sync import async_to_sync
from django.apps import apps as global_apps
from django.db import connections, models, router
from django.db.models.base import ModelState
from django.db.models.query import QuerySet
from django.db.models.signals import post_save, pre_save
from django.dispatch.dispatcher import NONE_ID

from stochelo._native import (
    compile_insert,
    compile_pg_unnest_insert,
    hydrate_models,
)
from stochelo.schema import (
    FieldSpec,
    ModelNativeSchema,
    can_hydrate_model_natively,
    get_native_schema,
)
from stochelo.upserts import _pg_cast_types
from stochelo.wire import (
    LazyCursor,
    is_debug_or_logged,
    is_supported_native_vendor,
    try_execute_wire_rows,
    try_execute_wire_write,
    try_execute_wire_write_returning,
)

_HOOKED_MODULES = (
    "django.core.management.sql",
    "django.core.management.commands.flush",
    "django.core.management.commands.migrate",
    "django.test.testcases",
)

_INSTALLED = False
_ORIG_EMIT_POST_MIGRATE_SIGNAL: Any = None
_PATCHED_EMIT_POST_MIGRATE_SIGNAL: Any = None
_FAST_PATH_CALLS = 0
_FALLBACK_CALLS = 0


def get_post_migrate_accel_stats() -> tuple[int, int]:
    return _FAST_PATH_CALLS, _FALLBACK_CALLS


def reset_post_migrate_accel_stats() -> None:
    global _FAST_PATH_CALLS, _FALLBACK_CALLS
    _FAST_PATH_CALLS = 0
    _FALLBACK_CALLS = 0


def _is_standard_ct_model_and_manager(ct_model: type[models.Model]) -> bool:
    from django.contrib.contenttypes.models import (
        ContentType as StockContentType,
        ContentTypeManager,
    )

    if ct_model is not StockContentType:
        return False
    opts = ct_model._meta
    if opts.proxy or opts.concrete_model is not ct_model or opts.swapped:
        return False
    field_names = tuple(f.name for f in opts.concrete_fields)
    if field_names != ("id", "app_label", "model"):
        return False
    if pre_save.has_listeners(ct_model) or post_save.has_listeners(ct_model):
        return False
    mgr = ct_model.objects
    if not isinstance(mgr, ContentTypeManager):
        return False
    mgr_cls = type(mgr)
    if (
        mgr_cls.create is not models.Manager.create
        or mgr_cls.bulk_create is not models.Manager.bulk_create
        or mgr_cls.get_queryset is not models.Manager.get_queryset
        or mgr_cls._add_to_cache is not ContentTypeManager._add_to_cache
        or mgr_cls.clear_cache is not ContentTypeManager.clear_cache
    ):
        return False
    qs_cls = getattr(mgr_cls, "_queryset_class", QuerySet)
    if qs_cls is not QuerySet and not (
        qs_cls.__name__ == "StocheloQuerySet" and qs_cls.__module__ == "stochelo.queryset"
    ):
        return False
    return True


def _is_standard_perm_model_and_manager(perm_model: type[models.Model]) -> bool:
    from django.contrib.auth.models import (
        Permission as StockPermission,
        PermissionManager,
    )

    if perm_model is not StockPermission:
        return False
    opts = perm_model._meta
    if opts.proxy or opts.concrete_model is not perm_model or opts.swapped:
        return False
    field_names = tuple(f.name for f in opts.concrete_fields)
    if field_names != ("id", "name", "content_type", "codename"):
        return False
    if pre_save.has_listeners(perm_model) or post_save.has_listeners(perm_model):
        return False
    mgr = perm_model.objects
    if not isinstance(mgr, PermissionManager):
        return False
    mgr_cls = type(mgr)
    if (
        mgr_cls.create is not models.Manager.create
        or mgr_cls.bulk_create is not models.Manager.bulk_create
        or mgr_cls.get_queryset is not models.Manager.get_queryset
    ):
        return False
    qs_cls = getattr(mgr_cls, "_queryset_class", QuerySet)
    if qs_cls is not QuerySet and not (
        qs_cls.__name__ == "StocheloQuerySet" and qs_cls.__module__ == "stochelo.queryset"
    ):
        return False
    return True


def _analyze_post_migrate_receivers(
    stock_create_ct: Any,
    stock_create_perm: Any,
    stock_rename_perm: Any = None,
) -> tuple[bool, bool, bool, bool]:
    if stock_create_ct is None and stock_create_perm is None:
        return False, False, False, False

    signal = models.signals.post_migrate
    raw_receivers = getattr(signal, "receivers", None)
    if not isinstance(raw_receivers, list) or not raw_receivers:
        return False, False, False, False

    with signal.lock:
        snapshot = list(signal.receivers)

    has_ct = False
    has_perm = False
    has_other = False

    for entry in snapshot:
        if not isinstance(entry, tuple) or len(entry) != 4:
            return False, False, False, False
        lookup_key, receiver_obj, sender_ref, is_async = entry
        if not isinstance(lookup_key, tuple) or len(lookup_key) != 2:
            return False, False, False, False
        _, r_senderkey = lookup_key

        if isinstance(receiver_obj, weakref.ReferenceType):
            resolved = receiver_obj()
            if resolved is None:
                continue
        else:
            resolved = receiver_obj

        if sender_ref is not None and sender_ref() is None:
            continue

        if stock_create_ct is not None and resolved is stock_create_ct:
            if r_senderkey != NONE_ID or is_async or has_ct:
                return False, False, False, False
            has_ct = True
        elif stock_create_perm is not None and resolved is stock_create_perm:
            if r_senderkey != NONE_ID or is_async or has_perm:
                return False, False, False, False
            has_perm = True
        elif stock_rename_perm is not None and resolved is stock_rename_perm:
            if r_senderkey != NONE_ID or is_async:
                return False, False, False, False
        else:
            has_other = True

    if not has_ct and not has_perm:
        return False, False, False, False

    return True, has_ct, has_perm, has_other


def _exec_select_rows(
    conn: Any,
    schema: ModelNativeSchema,
    specs: tuple[FieldSpec, ...],
    sql_str: str,
) -> list[tuple[Any, ...]]:
    wire_ok, wire_rows = try_execute_wire_rows(conn, schema, specs, sql_str, ())
    if wire_ok and wire_rows is not None:
        return wire_rows
    with LazyCursor(conn) as lazy_cur:
        cur = lazy_cur.get()
        cur.execute(sql_str)
        return cur.fetchall()


def _insert_content_types_batched(
    conn: Any,
    ct_schema: ModelNativeSchema,
    ct_pk_spec: FieldSpec,
    ct_app_spec: FieldSpec,
    ct_model_spec: FieldSpec,
    app_labels: list[str],
    model_names: list[str],
) -> list[tuple[Any, ...]]:
    n_rows = len(app_labels)
    if n_rows == 0:
        return []
    cols = [ct_app_spec.column, ct_model_spec.column]
    ret_specs = (ct_pk_spec,)

    if conn.vendor == "postgresql" and n_rows > 1:
        exec_sql = compile_pg_unnest_insert(
            ct_schema.table,
            cols,
            _pg_cast_types((ct_app_spec, ct_model_spec), conn),
            ct_pk_spec.column,
            False,
        )
        params: tuple[Any, ...] = (app_labels, model_names)
        wire_ok, wire_rows = try_execute_wire_write_returning(
            conn, ct_schema, ret_specs, exec_sql, params
        )
        if wire_ok and wire_rows is not None:
            return wire_rows
        with LazyCursor(conn) as lazy_cur:
            cur = lazy_cur.get()
            cur.execute(exec_sql, params)
            return cur.fetchall()

    max_params = conn.features.max_query_params or 999
    step = max(1, min(400, max_params // 2))
    returned_rows: list[tuple[Any, ...]] = []
    with LazyCursor(conn) as lazy_cur:
        for start in range(0, n_rows, step):
            end = min(start + step, n_rows)
            chunk_len = end - start
            exec_sql = compile_insert(
                ct_schema.table, cols, chunk_len, ct_pk_spec.column, False
            )
            flat_params: list[Any] = []
            for idx in range(start, end):
                flat_params.append(app_labels[idx])
                flat_params.append(model_names[idx])
            chunk_params = tuple(flat_params)
            wire_ok, wire_rows = try_execute_wire_write_returning(
                conn, ct_schema, ret_specs, exec_sql, chunk_params
            )
            if wire_ok and wire_rows is not None:
                returned_rows.extend(wire_rows)
                continue
            cur = lazy_cur.get()
            cur.execute(exec_sql, chunk_params)
            returned_rows.extend(cur.fetchall())
    return returned_rows


def _insert_permissions_batched(
    conn: Any,
    perm_schema: ModelNativeSchema,
    perm_name_spec: FieldSpec,
    perm_ct_spec: FieldSpec,
    perm_code_spec: FieldSpec,
    names: list[str],
    ct_ids: list[Any],
    codenames: list[str],
) -> None:
    n_rows = len(names)
    if n_rows == 0:
        return
    cols = [perm_name_spec.column, perm_ct_spec.column, perm_code_spec.column]

    if conn.vendor == "postgresql" and n_rows > 1:
        exec_sql = compile_pg_unnest_insert(
            perm_schema.table,
            cols,
            _pg_cast_types((perm_name_spec, perm_ct_spec, perm_code_spec), conn),
            None,
            False,
        )
        params: tuple[Any, ...] = (names, ct_ids, codenames)
        wire_ok, _ = try_execute_wire_write(conn, exec_sql, params)
        if not wire_ok:
            with LazyCursor(conn) as lazy_cur:
                cur = lazy_cur.get()
                cur.execute(exec_sql, params)
        return

    max_params = conn.features.max_query_params or 999
    step = max(1, min(300, max_params // 3))
    with LazyCursor(conn) as lazy_cur:
        for start in range(0, n_rows, step):
            end = min(start + step, n_rows)
            chunk_len = end - start
            exec_sql = compile_insert(perm_schema.table, cols, chunk_len, None, False)
            flat_params: list[Any] = []
            for idx in range(start, end):
                flat_params.append(names[idx])
                flat_params.append(ct_ids[idx])
                flat_params.append(codenames[idx])
            chunk_params = tuple(flat_params)
            wire_ok, _ = try_execute_wire_write(conn, exec_sql, chunk_params)
            if not wire_ok:
                cur = lazy_cur.get()
                cur.execute(exec_sql, chunk_params)


def _emit_post_migrate_batched(
    verbosity: Any,
    interactive: Any,
    db: str,
    **kwargs: Any,
) -> Any:
    global _FAST_PATH_CALLS, _FALLBACK_CALLS
    orig = _ORIG_EMIT_POST_MIGRATE_SIGNAL
    assert orig is not None

    def _fallback() -> Any:
        global _FALLBACK_CALLS
        _FALLBACK_CALLS += 1
        return orig(verbosity, interactive, db, **kwargs)

    if not isinstance(verbosity, (int, float)) or verbosity >= 2:
        return _fallback()
    if kwargs.get("apps", global_apps) is not global_apps:
        return _fallback()
    if kwargs.get("plan"):
        return _fallback()

    conn = connections[db]
    if (
        not is_supported_native_vendor(conn)
        or is_debug_or_logged(conn)
        or conn.execute_wrappers
        or not conn.features.can_return_rows_from_bulk_insert
    ):
        return _fallback()

    ct_mgmt = sys.modules.get("django.contrib.contenttypes.management")
    stock_create_ct = (
        getattr(ct_mgmt, "create_contenttypes", None) if ct_mgmt is not None else None
    )
    auth_mgmt = sys.modules.get("django.contrib.auth.management")
    stock_create_perm = (
        getattr(auth_mgmt, "create_permissions", None) if auth_mgmt is not None else None
    )
    stock_rename_perm = (
        getattr(auth_mgmt, "rename_permissions_after_model_rename", None)
        if auth_mgmt is not None
        else None
    )

    ok_recv, has_ct_recv, has_perm_recv, has_other_recvs = _analyze_post_migrate_receivers(
        stock_create_ct, stock_create_perm, stock_rename_perm
    )
    if not ok_recv:
        return _fallback()

    try:
        ct_model = global_apps.get_model("contenttypes", "ContentType")
    except LookupError:
        ct_model = None
    try:
        perm_model = global_apps.get_model("auth", "Permission")
    except LookupError:
        perm_model = None

    ct_allowed = bool(ct_model is not None and router.allow_migrate_model(db, ct_model))
    perm_allowed = bool(perm_model is not None and router.allow_migrate_model(db, perm_model))

    if has_perm_recv and perm_allowed and ct_model is not None and not ct_allowed:
        return _fallback()

    need_ct = ct_allowed and (has_ct_recv or (has_perm_recv and perm_allowed))
    need_perm = perm_allowed and ct_allowed and has_perm_recv

    if not need_ct and not need_perm:
        return _fallback()

    ct_schema: ModelNativeSchema | None = None
    if need_ct:
        assert ct_model is not None
        if not _is_standard_ct_model_and_manager(ct_model):
            return _fallback()
        ct_schema = get_native_schema(ct_model)
        if ct_schema is None or ct_schema.is_mti:
            return _fallback()

    perm_schema: ModelNativeSchema | None = None
    if need_perm:
        assert perm_model is not None
        if not _is_standard_perm_model_and_manager(perm_model):
            return _fallback()
        perm_schema = get_native_schema(perm_model)
        if perm_schema is None or perm_schema.is_mti:
            return _fallback()

    eligible_apps = [
        app_config
        for app_config in global_apps.get_app_configs()
        if app_config.models_module is not None
    ]
    app_models_list: list[tuple[Any, list[type[models.Model]]]] = []
    any_models = False
    for app_config in eligible_apps:
        models_in_app = list(app_config.get_models())
        if models_in_app:
            any_models = True
            for model in models_in_app:
                if model._meta.app_label != app_config.label:
                    return _fallback()
        app_models_list.append((app_config, models_in_app))

    _FAST_PATH_CALLS += 1
    qn = conn.ops.quote_name
    ct_id_by_key: dict[tuple[str, str], Any] = {}

    if need_ct and any_models:
        assert ct_model is not None and ct_schema is not None
        ct_mgr = ct_model.objects
        ct_mgr.clear_cache()

        ct_pk_spec = ct_schema.pk_spec
        ct_app_spec = ct_schema.fields_by_lookup_name["app_label"]
        ct_model_spec = ct_schema.fields_by_lookup_name["model"]
        ct_select_sql = (
            f"SELECT {qn(ct_pk_spec.column)}, {qn(ct_app_spec.column)}, {qn(ct_model_spec.column)} "
            f"FROM {qn(ct_schema.table)}"
        )
        existing_ct_rows = _exec_select_rows(
            conn, ct_schema, (ct_pk_spec, ct_app_spec, ct_model_spec), ct_select_sql
        )
        existing_by_app: dict[str, set[str]] = {}
        for _, app_label, model_name in existing_ct_rows:
            existing_by_app.setdefault(app_label, set()).add(model_name)

        missing_app_labels: list[str] = []
        missing_model_names: list[str] = []
        for app_config, models_in_app in app_models_list:
            if not models_in_app:
                continue
            label = app_config.label
            all_names = {m._meta.model_name for m in models_in_app}
            already = existing_by_app.get(label)
            missing_names = sorted(all_names - already) if already else sorted(all_names)
            for m_name in missing_names:
                missing_app_labels.append(label)
                missing_model_names.append(m_name)

        all_ct_rows: list[tuple[Any, ...]] = list(existing_ct_rows)
        if missing_app_labels:
            inserted_id_rows = _insert_content_types_batched(
                conn,
                ct_schema,
                ct_pk_spec,
                ct_app_spec,
                ct_model_spec,
                missing_app_labels,
                missing_model_names,
            )
            for id_row, app_label, model_name in zip(
                inserted_id_rows, missing_app_labels, missing_model_names
            ):
                all_ct_rows.append((id_row[0], app_label, model_name))

        if all_ct_rows:
            ct_attnames = (ct_pk_spec.attname, ct_app_spec.attname, ct_model_spec.attname)
            if can_hydrate_model_natively(ct_schema):
                ct_objs = hydrate_models(
                    ct_model,
                    ModelState,
                    db,
                    ct_attnames,
                    [False, False, False],
                    all_ct_rows,
                )
            else:
                ct_objs = [ct_model.from_db(db, ct_attnames, row) for row in all_ct_rows]
            db_cache = ct_mgr._cache.setdefault(db, {})
            for ct in ct_objs:
                key = (ct.app_label, ct.model)
                db_cache[key] = ct
                db_cache[ct.id] = ct
                ct_id_by_key[key] = ct.id

    if need_perm and any_models:
        assert perm_schema is not None
        from django.contrib.auth.management import _get_all_permissions

        perm_name_spec = perm_schema.fields_by_lookup_name["name"]
        perm_ct_spec = perm_schema.fields_by_lookup_name["content_type"]
        perm_code_spec = perm_schema.fields_by_lookup_name["codename"]
        perm_select_sql = (
            f"SELECT {qn(perm_ct_spec.column)}, {qn(perm_code_spec.column)} "
            f"FROM {qn(perm_schema.table)}"
        )
        existing_perm_rows = _exec_select_rows(
            conn, perm_schema, (perm_ct_spec, perm_code_spec), perm_select_sql
        )
        existing_perms = set(existing_perm_rows)

        missing_perm_names: list[str] = []
        missing_perm_ct_ids: list[Any] = []
        missing_perm_codenames: list[str] = []
        for _, models_in_app in app_models_list:
            for model in models_in_app:
                opts = model._meta
                ct_id = ct_id_by_key.get((opts.app_label, opts.model_name))
                if ct_id is None:
                    continue
                for codename, name in _get_all_permissions(opts):
                    code_str = codename if type(codename) is str else str(codename)
                    if (ct_id, code_str) not in existing_perms:
                        name_str = name if type(name) is str else str(name)
                        missing_perm_names.append(name_str)
                        missing_perm_ct_ids.append(ct_id)
                        missing_perm_codenames.append(code_str)

        if missing_perm_names:
            _insert_permissions_batched(
                conn,
                perm_schema,
                perm_name_spec,
                perm_ct_spec,
                perm_code_spec,
                missing_perm_names,
                missing_perm_ct_ids,
                missing_perm_codenames,
            )

    if has_other_recvs:
        skip_ct = stock_create_ct if has_ct_recv else None
        skip_perm = stock_create_perm if has_perm_recv else None
        signal = models.signals.post_migrate
        for app_config in eligible_apps:
            sync_receivers, async_receivers = signal._live_receivers(app_config)
            for receiver in sync_receivers:
                if receiver is skip_ct or receiver is skip_perm:
                    continue
                receiver(
                    signal=signal,
                    sender=app_config,
                    app_config=app_config,
                    verbosity=verbosity,
                    interactive=interactive,
                    using=db,
                    **kwargs,
                )
            pending_async = [
                r for r in async_receivers if r is not skip_ct and r is not skip_perm
            ]
            if pending_async:

                async def _asend(
                    _receivers: list[Any] = pending_async,
                    _app_config: Any = app_config,
                ) -> None:
                    await asyncio.gather(
                        *(
                            r(
                                signal=signal,
                                sender=_app_config,
                                app_config=_app_config,
                                verbosity=verbosity,
                                interactive=interactive,
                                using=db,
                                **kwargs,
                            )
                            for r in _receivers
                        )
                    )

                async_to_sync(_asend)()

    return None


def install_post_migrate_accel() -> None:
    global _INSTALLED, _ORIG_EMIT_POST_MIGRATE_SIGNAL, _PATCHED_EMIT_POST_MIGRATE_SIGNAL
    if _INSTALLED:
        return

    from django.core.management import sql as mgmt_sql
    from django.core.management.commands import flush as flush_cmd

    orig = mgmt_sql.emit_post_migrate_signal
    _ORIG_EMIT_POST_MIGRATE_SIGNAL = orig

    @wraps(orig)
    def _patched_emit_post_migrate_signal(
        verbosity: Any,
        interactive: Any,
        db: str,
        **kwargs: Any,
    ) -> Any:
        return _emit_post_migrate_batched(verbosity, interactive, db, **kwargs)

    _PATCHED_EMIT_POST_MIGRATE_SIGNAL = _patched_emit_post_migrate_signal

    mgmt_sql.emit_post_migrate_signal = _patched_emit_post_migrate_signal
    if getattr(flush_cmd, "emit_post_migrate_signal", None) is orig:
        flush_cmd.emit_post_migrate_signal = _patched_emit_post_migrate_signal

    for mod_name in _HOOKED_MODULES[2:]:
        mod = sys.modules.get(mod_name)
        if mod is not None and getattr(mod, "emit_post_migrate_signal", None) is orig:
            setattr(mod, "emit_post_migrate_signal", _patched_emit_post_migrate_signal)

    _INSTALLED = True


def uninstall_post_migrate_accel() -> None:
    global _INSTALLED, _ORIG_EMIT_POST_MIGRATE_SIGNAL, _PATCHED_EMIT_POST_MIGRATE_SIGNAL
    if not _INSTALLED:
        return

    orig = _ORIG_EMIT_POST_MIGRATE_SIGNAL
    patched = _PATCHED_EMIT_POST_MIGRATE_SIGNAL
    for mod_name in _HOOKED_MODULES:
        mod = sys.modules.get(mod_name)
        if mod is not None and getattr(mod, "emit_post_migrate_signal", None) is patched:
            setattr(mod, "emit_post_migrate_signal", orig)

    _ORIG_EMIT_POST_MIGRATE_SIGNAL = None
    _PATCHED_EMIT_POST_MIGRATE_SIGNAL = None
    _INSTALLED = False


def is_post_migrate_accel_installed() -> bool:
    return _INSTALLED
