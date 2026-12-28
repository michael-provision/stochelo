from typing import Any, Literal

from django.db import models
from django.db.models import Avg, Count, Max, Min, Sum
from django.db.models.expressions import (
    OrderBy,
    RowRange,
    Value,
    ValueRange,
    Window,
    WindowFrameExclusion,
)
from django.db.models.functions import (
    Abs,
    Cast,
    DenseRank,
    FirstValue,
    Greatest,
    LTrim,
    Lag,
    LastValue,
    Lead,
    Least,
    Left,
    RTrim,
    Rank,
    Replace,
    Right,
    RowNumber,
    Substr,
    Trim,
)

from stochelo._native import NativeExpr

_CAST_TYPE_MAP: dict[type[models.Field], tuple[str, str, str, str]] = {
    models.AutoField: ("integer", "integer", "int", "int"),
    models.BigAutoField: ("integer", "bigint", "int", "int"),
    models.SmallAutoField: ("integer", "smallint", "int", "int"),
    models.IntegerField: ("integer", "integer", "int", "int"),
    models.BigIntegerField: ("bigint", "bigint", "int", "int"),
    models.SmallIntegerField: ("smallint", "smallint", "int", "int"),
    models.PositiveIntegerField: ("integer unsigned", "integer", "int", "int"),
    models.PositiveSmallIntegerField: ("smallint unsigned", "smallint", "int", "int"),
    models.PositiveBigIntegerField: ("bigint unsigned", "bigint", "int", "int"),
    models.FloatField: ("real", "double precision", "float", "float"),
    models.BooleanField: ("bool", "boolean", "bool", "bool_cast"),
    models.TextField: ("text", "text", "str", "str"),
    models.UUIDField: ("char(32)", "uuid", "uuid", "uuid"),
    models.DateField: ("date", "date", "date", "date"),
    models.DateTimeField: ("datetime", "timestamp with time zone", "datetime", "datetime"),
    models.TimeField: ("time", "time", "time", "time"),
    models.DurationField: ("bigint", "interval", "duration", "duration"),
}

_WINDOW_AGG_TYPES = (Count, Sum, Avg, Min, Max)
SCALAR_FUNCTION_TYPES = (
    Cast,
    Greatest,
    Least,
    Abs,
    Trim,
    LTrim,
    RTrim,
    Left,
    Right,
    Substr,
    Replace,
)
_EXT_FUNC_TYPES = (Window, *SCALAR_FUNCTION_TYPES)


def is_window_or_func_expr(expr: Any) -> bool:
    return type(expr) in _EXT_FUNC_TYPES


def _merge_win_flags(*metas: Any) -> tuple[bool, bool, bool]:
    has_win = False
    has_excl = False
    has_bounded = False
    for m in metas:
        if m is None:
            continue
        if m.contains_window:
            has_win = True
        if m.has_frame_exclusion:
            has_excl = True
        if m.has_bounded_value_range:
            has_bounded = True
    return has_win, has_excl, has_bounded


def _resolve_cast_target(out_field: Any) -> tuple[str, str, str, str] | None:
    ft = type(out_field)
    entry = _CAST_TYPE_MAP.get(ft)
    if entry is not None:
        return entry
    if ft in (models.CharField, models.SlugField, models.EmailField, models.URLField):
        max_len = getattr(out_field, "max_length", None)
        if max_len is None:
            return ("text", "varchar", "str", "str")
        if type(max_len) is int and max_len > 0:
            vtype = f"varchar({max_len})"
            return (vtype, vtype, "str", "str")
    if ft is models.DecimalField:
        max_digits = getattr(out_field, "max_digits", None)
        decimal_places = getattr(out_field, "decimal_places", None)
        if (
            type(max_digits) is int
            and max_digits > 0
            and type(decimal_places) is int
            and decimal_places >= 0
        ):
            return ("decimal", f"numeric({max_digits}, {decimal_places})", "decimal", "decimal")
    return None


def _build_window_expr(
    bridge: Any,
    schema: Any,
    expr: Window,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    outer_ctx: Any,
    subquery_dbs: set[str] | None = None,
) -> tuple[Any, str | None]:
    if expr.template != Window.template or getattr(expr, "extra", None):
        return None, "has_annotations_or_expressions"

    src = expr.source_expression
    src_type = type(src)
    explicit_out = bridge._get_explicit_output_field(expr)
    if explicit_out is None and src_type not in _WINDOW_AGG_TYPES:
        explicit_out = bridge._get_explicit_output_field(src)
    explicit_kind: str | None = None
    if explicit_out is not None:
        explicit_kind = bridge._output_field_value_kind(explicit_out)
        if explicit_kind is None:
            return None, "has_annotations_or_expressions"

    func_kind: str
    output_type = None
    arg_expr: NativeExpr | None = None
    offset_val = 1
    def_expr: NativeExpr | None = None
    agg_native = None
    res_kind: str
    coerce_kind: str | None = None
    nullable: bool

    if src_type in (RowNumber, Rank, DenseRank):
        if (
            getattr(src, "extra", None)
            or src.template != src_type.template
            or src.function != src_type.function
            or getattr(src, "source_expressions", None)
        ):
            return None, "has_annotations_or_expressions"
        func_kind = (
            "row_number"
            if src_type is RowNumber
            else ("rank" if src_type is Rank else "dense_rank")
        )
        res_kind = "int"
        coerce_kind = "int"
        nullable = False
    elif src_type in (Lag, Lead):
        if (
            getattr(src, "extra", None)
            or src.template != src_type.template
            or src.function != src_type.function
        ):
            return None, "has_annotations_or_expressions"
        s_exprs = getattr(src, "source_expressions", None)
        if not s_exprs or len(s_exprs) not in (2, 3):
            return None, "has_annotations_or_expressions"
        if type(s_exprs[1]) is not Value or type(s_exprs[1].value) is not int or s_exprs[1].value <= 0:
            return None, "has_annotations_or_expressions"
        offset_val = s_exprs[1].value
        val_meta, reason = bridge.build_native_scalar_expr(
            schema,
            s_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if (
            reason is not None
            or val_meta is None
            or val_meta.contains_window
            or val_meta.value_kind in ("other", "null")
        ):
            return None, reason or "has_annotations_or_expressions"
        arg_expr = val_meta.native_expr
        res_kind = val_meta.value_kind
        output_type = val_meta.output_type
        if len(s_exprs) == 3:
            def_meta, def_reason = bridge.build_native_scalar_expr(
                schema,
                s_exprs[2],
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if def_reason is not None or def_meta is None or def_meta.contains_window:
                return None, def_reason or "has_annotations_or_expressions"
            if def_meta.value_kind != "null" and not bridge._kinds_comparable(
                res_kind, def_meta.value_kind
            ):
                return None, "has_annotations_or_expressions"
            def_expr = def_meta.native_expr
        func_kind = "lag" if src_type is Lag else "lead"
        coerce_kind = (
            "json_key"
            if res_kind == "json"
            else (
                res_kind
                if res_kind in bridge.RICH_VALUE_KINDS
                else ("bool" if res_kind == "bool" else ("float" if res_kind == "float" else None))
            )
        )
        nullable = True
    elif src_type in (FirstValue, LastValue):
        if (
            getattr(src, "extra", None)
            or src.template != src_type.template
            or src.function != src_type.function
        ):
            return None, "has_annotations_or_expressions"
        s_exprs = getattr(src, "source_expressions", None)
        if not s_exprs or len(s_exprs) != 1:
            return None, "has_annotations_or_expressions"
        val_meta, reason = bridge.build_native_scalar_expr(
            schema,
            s_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if (
            reason is not None
            or val_meta is None
            or val_meta.contains_window
            or val_meta.value_kind in ("other", "null")
        ):
            return None, reason or "has_annotations_or_expressions"
        arg_expr = val_meta.native_expr
        res_kind = val_meta.value_kind
        output_type = val_meta.output_type
        func_kind = "first_value" if src_type is FirstValue else "last_value"
        coerce_kind = (
            "json_key"
            if res_kind == "json"
            else (
                res_kind
                if res_kind in bridge.RICH_VALUE_KINDS
                else ("bool" if res_kind == "bool" else ("float" if res_kind == "float" else None))
            )
        )
        nullable = True
    elif src_type in _WINDOW_AGG_TYPES:
        if (
            getattr(src, "distinct", False)
            or getattr(src, "default", None) is not None
            or getattr(src, "order_by", None) is not None
        ):
            return None, "has_annotations_or_expressions"
        agg_meta, reason = bridge.build_native_agg(
            schema,
            "_win",
            src,
            annotations,
            required_joins,
            allow_multi_valued=False,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
        )
        if reason is not None or agg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        func_kind = "agg"
        agg_native = agg_meta.native_agg
        res_kind = agg_meta.value_kind
        output_type = agg_meta.output_type
        if agg_meta.coerce_kind == "count":
            coerce_kind = "int"
        elif agg_meta.coerce_kind == "avg_float":
            coerce_kind = "float"
        elif agg_meta.coerce_kind == "sum_int":
            coerce_kind = "int"
        elif agg_meta.coerce_kind == "sum_float":
            coerce_kind = "float"
        elif agg_meta.coerce_kind == "bool_sqlite":
            coerce_kind = "bool"
        elif res_kind == "json":
            coerce_kind = "json_key"
        elif res_kind in bridge.RICH_VALUE_KINDS:
            coerce_kind = res_kind
        else:
            coerce_kind = None
        nullable = src_type is not Count
    else:
        return None, "has_annotations_or_expressions"

    part_native: list[NativeExpr] = []
    if expr.partition_by is not None:
        part_sources = getattr(expr.partition_by, "source_expressions", None)
        if part_sources is None:
            return None, "has_annotations_or_expressions"
        for p_item in part_sources:
            p_meta, p_reason = bridge.build_native_scalar_expr(
                schema,
                p_item,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if p_reason is not None or p_meta is None or p_meta.contains_window:
                return None, p_reason or "has_annotations_or_expressions"
            part_native.append(p_meta.native_expr)

    order_native: list[tuple[NativeExpr, bool, bool | None]] = []
    if expr.order_by is not None:
        order_sources = getattr(expr.order_by, "source_expressions", None)
        if order_sources is None:
            return None, "has_annotations_or_expressions"
        for o_item in order_sources:
            if type(o_item) is OrderBy:
                o_desc = bool(o_item.descending)
                if o_item.nulls_first:
                    o_nf: bool | None = True
                elif o_item.nulls_last:
                    o_nf = False
                else:
                    o_nf = None
                o_inner = o_item.expression
            else:
                o_desc = False
                o_nf = None
                o_inner = o_item
            o_meta, o_reason = bridge.build_native_scalar_expr(
                schema,
                o_inner,
                annotations,
                required_joins,
                allow_other_col=True,
                allow_multi_valued=False,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
            )
            if o_reason is not None or o_meta is None or o_meta.contains_window:
                return None, o_reason or "has_annotations_or_expressions"
            order_native.append((o_meta.native_expr, o_desc, o_nf))

    frame_kind: str | None = None
    frame_start: int | None = None
    frame_end: int | None = None
    frame_excl: str | None = None
    has_excl = False
    has_bounded_range = False

    if expr.frame is not None:
        frame = expr.frame
        frame_type = type(frame)
        if frame_type not in (RowRange, ValueRange):
            return None, "has_annotations_or_expressions"
        if type(frame.start) is not Value or type(frame.end) is not Value:
            return None, "has_annotations_or_expressions"
        f_start = frame.start.value
        f_end = frame.end.value
        if f_start is not None and type(f_start) is not int:
            return None, "has_annotations_or_expressions"
        if f_end is not None and type(f_end) is not int:
            return None, "has_annotations_or_expressions"
        if frame_type is RowRange:
            if f_start is not None and f_end is not None and f_start > f_end:
                return None, "has_annotations_or_expressions"
            frame_kind = "rows"
        else:
            if (f_start is not None and f_start > 0) or (f_end is not None and f_end < 0):
                return None, "has_annotations_or_expressions"
            frame_kind = "range"
            if (f_start is not None and f_start < 0) or (f_end is not None and f_end > 0):
                has_bounded_range = True
        if frame.exclusion is not None:
            if not isinstance(frame.exclusion, WindowFrameExclusion):
                return None, "has_annotations_or_expressions"
            frame_excl = frame.exclusion.value
            has_excl = True
        frame_start = f_start
        frame_end = f_end

    if explicit_kind is not None:
        if explicit_kind != res_kind and not (
            explicit_kind in bridge.NUMERIC_KINDS and res_kind in bridge.NUMERIC_KINDS
        ):
            return None, "has_annotations_or_expressions"
        res_kind = explicit_kind
        coerce_kind = explicit_kind

    native_expr = NativeExpr.window(
        func_kind,
        arg_expr,
        offset_val,
        def_expr,
        agg_native,
        part_native,
        order_native,
        frame_kind,
        frame_start,
        frame_end,
        frame_excl,
    )
    return (
        bridge.ScalarExprMeta(
            native_expr=native_expr,
            output_type=type(explicit_out) if explicit_out is not None else output_type,
            value_kind=res_kind,
            is_col=False,
            nullable=nullable,
            coerce_kind=coerce_kind,
            contains_window=True,
            has_frame_exclusion=has_excl,
            has_bounded_value_range=has_bounded_range,
        ),
        None,
    )


def build_window_or_func_scalar_expr(
    bridge: Any,
    schema: Any,
    expr: Any,
    annotations: dict[str, Any],
    required_joins: dict[str, Any],
    allow_multi_valued: bool = False,
    outer_ctx: Any = None,
    subquery_dbs: set[str] | None = None,
    allow_aggregates: bool | Literal["annotation"] = False,
) -> tuple[Any, str | None]:
    expr_type = type(expr)

    if expr_type is Window:
        return _build_window_expr(
            bridge, schema, expr, annotations, required_joins, outer_ctx, subquery_dbs=subquery_dbs
        )

    if expr_type is Cast:
        if (
            getattr(expr, "extra", None)
            or expr.template != Cast.template
            or expr.function != Cast.function
        ):
            return None, "has_annotations_or_expressions"
        out_field = bridge._get_explicit_output_field(expr)
        if out_field is None:
            return None, "has_annotations_or_expressions"
        target = _resolve_cast_target(out_field)
        if target is None:
            return None, "has_annotations_or_expressions"
        sqlite_type, pg_type, vk, ck = target
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        inner_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or inner_meta is None:
            return None, reason or "has_annotations_or_expressions"
        hw, he, hb = _merge_win_flags(inner_meta)
        if hw and inner_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=NativeExpr.cast(inner_meta.native_expr, sqlite_type, pg_type),
                output_type=type(out_field),
                value_kind=vk,
                is_col=False,
                nullable=inner_meta.nullable or (sqlite_type in ("date", "datetime", "time")),
                coerce_kind=ck,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=inner_meta.contains_agg,
                ungrouped_col_refs=inner_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (Greatest, Least):
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        explicit_kind: str | None = None
        if explicit_out is not None:
            explicit_kind = bridge._output_field_value_kind(explicit_out)
            if explicit_kind is None:
                return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) < 2:
            return None, "has_annotations_or_expressions"
        parsed = []
        for sub in src_exprs:
            sub_meta, reason = bridge.build_native_scalar_expr(
                schema,
                sub,
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if reason is not None or sub_meta is None:
                return None, reason or "has_annotations_or_expressions"
            parsed.append(sub_meta)
        non_null_kinds = {p.value_kind for p in parsed if p.value_kind != "null"}
        if "other" in non_null_kinds:
            return None, "has_annotations_or_expressions"
        if explicit_kind is not None:
            if non_null_kinds:
                if explicit_kind in bridge.NUMERIC_KINDS:
                    if not non_null_kinds.issubset(bridge.NUMERIC_KINDS):
                        return None, "has_annotations_or_expressions"
                elif non_null_kinds != {explicit_kind}:
                    return None, "has_annotations_or_expressions"
            res_kind = explicit_kind
        else:
            if len(non_null_kinds) != 1:
                return None, "has_annotations_or_expressions"
            res_kind = next(iter(non_null_kinds))
        if res_kind == "decimal":
            return None, "has_annotations_or_expressions"
        has_agg = any(p.contains_agg for p in parsed)
        hw, he, hb = _merge_win_flags(*parsed)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        res_nullable = any(p.nullable for p in parsed)
        ctor = NativeExpr.greatest if expr_type is Greatest else NativeExpr.least
        out_coerce = explicit_kind or (
            "json_key"
            if res_kind == "json"
            else (
                res_kind
                if res_kind in bridge.RICH_VALUE_KINDS
                else (res_kind if (has_agg and res_kind in bridge.NUMERIC_KINDS) else None)
            )
        )
        output_type, compatible = bridge._infer_output_type(parsed, explicit_out)
        if not compatible:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                native_expr=ctor([p.native_expr for p in parsed]),
                output_type=output_type,
                value_kind=res_kind,
                is_col=False,
                nullable=res_nullable,
                coerce_kind=out_coerce,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=tuple(r for p in parsed for r in p.ungrouped_col_refs),
            ),
            None,
        )

    if expr_type is Abs:
        if (
            getattr(expr, "extra", None)
            or expr.template != Abs.template
            or expr.function != Abs.function
        ):
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None:
            return None, reason or "has_annotations_or_expressions"
        if arg_meta.value_kind not in bridge.NUMERIC_KINDS and arg_meta.value_kind != "decimal":
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        res_kind = arg_meta.value_kind
        coerce_kind: str | None = (
            "decimal"
            if res_kind == "decimal"
            else (res_kind if arg_meta.contains_agg else None)
        )
        if explicit_out is not None:
            ek = bridge._output_field_value_kind(explicit_out)
            if res_kind == "decimal":
                if ek != "decimal":
                    return None, "has_annotations_or_expressions"
            elif ek not in bridge.NUMERIC_KINDS:
                return None, "has_annotations_or_expressions"
            res_kind = ek
            coerce_kind = ek
        hw, he, hb = _merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        abs_expr = NativeExpr.ext_unary("abs", arg_meta.native_expr)
        if res_kind == "decimal":
            abs_expr = NativeExpr.cast_numeric(abs_expr)
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else arg_meta.output_type,
                native_expr=abs_expr,
                value_kind=res_kind,
                is_col=False,
                nullable=arg_meta.nullable,
                coerce_kind=coerce_kind,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (Trim, LTrim, RTrim):
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 1:
            return None, "has_annotations_or_expressions"
        arg_meta, reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if reason is not None or arg_meta is None or arg_meta.value_kind != "str":
            return None, reason or "has_annotations_or_expressions"
        fn_name = "trim" if expr_type is Trim else ("ltrim" if expr_type is LTrim else "rtrim")
        hw, he, hb = _merge_win_flags(arg_meta)
        if hw and arg_meta.contains_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else arg_meta.output_type,
                native_expr=NativeExpr.ext_unary(fn_name, arg_meta.native_expr),
                value_kind="str",
                is_col=False,
                nullable=arg_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=arg_meta.contains_agg,
                ungrouped_col_refs=arg_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type in (Left, Right):
        if (
            getattr(expr, "extra", None)
            or expr.template != expr_type.template
            or expr.function != expr_type.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 2:
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind != "str":
            return None, s_reason or "has_annotations_or_expressions"
        l_meta, l_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if l_reason is not None or l_meta is None or l_meta.value_kind != "int":
            return None, l_reason or "has_annotations_or_expressions"
        has_agg = s_meta.contains_agg or l_meta.contains_agg
        hw, he, hb = _merge_win_flags(s_meta, l_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.CharField,
                native_expr=NativeExpr.left_right(
                    expr_type is Right, s_meta.native_expr, l_meta.native_expr
                ),
                value_kind="str",
                is_col=False,
                nullable=s_meta.nullable or l_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=s_meta.ungrouped_col_refs + l_meta.ungrouped_col_refs,
            ),
            None,
        )

    if expr_type is Substr:
        if (
            getattr(expr, "extra", None)
            or expr.template != Substr.template
            or expr.function != Substr.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) not in (2, 3):
            return None, "has_annotations_or_expressions"
        s_meta, s_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if s_reason is not None or s_meta is None or s_meta.value_kind != "str":
            return None, s_reason or "has_annotations_or_expressions"
        p_meta, p_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if p_reason is not None or p_meta is None or p_meta.value_kind != "int":
            return None, p_reason or "has_annotations_or_expressions"
        l_meta = None
        if len(src_exprs) == 3:
            l_meta, l_reason = bridge.build_native_scalar_expr(
                schema,
                src_exprs[2],
                annotations,
                required_joins,
                allow_other_col=False,
                allow_multi_valued=allow_multi_valued,
                outer_ctx=outer_ctx,
                subquery_dbs=subquery_dbs,
                allow_aggregates=allow_aggregates,
            )
            if l_reason is not None or l_meta is None or l_meta.value_kind != "int":
                return None, l_reason or "has_annotations_or_expressions"
        has_agg = (
            s_meta.contains_agg
            or p_meta.contains_agg
            or (l_meta is not None and l_meta.contains_agg)
        )
        hw, he, hb = _merge_win_flags(s_meta, p_meta, l_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=type(explicit_out) if explicit_out is not None else models.CharField,
                native_expr=NativeExpr.substr(
                    s_meta.native_expr,
                    p_meta.native_expr,
                    l_meta.native_expr if l_meta is not None else None,
                ),
                value_kind="str",
                is_col=False,
                nullable=s_meta.nullable or p_meta.nullable or (l_meta is not None and l_meta.nullable),
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=(
                    s_meta.ungrouped_col_refs
                    + p_meta.ungrouped_col_refs
                    + (l_meta.ungrouped_col_refs if l_meta is not None else ())
                ),
            ),
            None,
        )

    if expr_type is Replace:
        if (
            getattr(expr, "extra", None)
            or expr.template != Replace.template
            or expr.function != Replace.function
        ):
            return None, "has_annotations_or_expressions"
        explicit_out = bridge._get_explicit_output_field(expr)
        if explicit_out is not None and bridge._output_field_value_kind(explicit_out) != "str":
            return None, "has_annotations_or_expressions"
        src_exprs = getattr(expr, "source_expressions", None)
        if not src_exprs or len(src_exprs) != 3:
            return None, "has_annotations_or_expressions"
        e_meta, e_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[0],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if e_reason is not None or e_meta is None or e_meta.value_kind not in ("str", "null"):
            return None, e_reason or "has_annotations_or_expressions"
        t_meta, t_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[1],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if t_reason is not None or t_meta is None or t_meta.value_kind not in ("str", "null"):
            return None, t_reason or "has_annotations_or_expressions"
        r_meta, r_reason = bridge.build_native_scalar_expr(
            schema,
            src_exprs[2],
            annotations,
            required_joins,
            allow_other_col=False,
            allow_multi_valued=allow_multi_valued,
            outer_ctx=outer_ctx,
            subquery_dbs=subquery_dbs,
            allow_aggregates=allow_aggregates,
        )
        if r_reason is not None or r_meta is None or r_meta.value_kind not in ("str", "null"):
            return None, r_reason or "has_annotations_or_expressions"
        if (
            explicit_out is None
            and e_meta.value_kind == "null"
            and t_meta.value_kind == "null"
            and r_meta.value_kind == "null"
        ):
            return None, "has_annotations_or_expressions"
        output_type, compatible = bridge._infer_output_type(
            (e_meta, t_meta, r_meta), explicit_out
        )
        has_agg = e_meta.contains_agg or t_meta.contains_agg or r_meta.contains_agg
        hw, he, hb = _merge_win_flags(e_meta, t_meta, r_meta)
        if hw and has_agg:
            return None, "has_annotations_or_expressions"
        return (
            bridge.ScalarExprMeta(
                output_type=output_type,
                needs_output_field=not compatible,
                native_expr=NativeExpr.replace(
                    e_meta.native_expr, t_meta.native_expr, r_meta.native_expr
                ),
                value_kind="str",
                is_col=False,
                nullable=e_meta.nullable or t_meta.nullable or r_meta.nullable,
                contains_window=hw,
                has_frame_exclusion=he,
                has_bounded_value_range=hb,
                contains_agg=has_agg,
                ungrouped_col_refs=(
                    e_meta.ungrouped_col_refs
                    + t_meta.ungrouped_col_refs
                    + r_meta.ungrouped_col_refs
                ),
            ),
            None,
        )

    return None, "has_annotations_or_expressions"
