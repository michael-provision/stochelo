from itertools import count

from django.db.models.expressions import ColPairs, Ref
from django.db.models.fields.tuple_lookups import Tuple
from django.db.models.lookups import Lookup


def ranked_projection(compiler, original):
    """Keep every visible position when several columns have the same expression or name."""
    selected = compiler.select
    aliases = compiler.annotation_col_map or {}
    needs_aliases = compiler.query.subquery and compiler.has_extra_select and any(
        name is None for _, _, name in selected
    )
    composite = any(
        isinstance(getattr(predicate, "lhs", None), ColPairs) for predicate in compiler.qualify.leaves()
    )
    repeated = len({expr for expr, _, _ in selected}) != len(selected)
    if not (composite or repeated or needs_aliases) and not any(
        name.startswith(prefix) and name[len(prefix):].isdecimal()
        for name in aliases for prefix in ("qual", "col")
    ):
        return original(compiler)

    inner = compiler.query.clone()
    inner.subquery = True
    inner.where = inner.where.__class__([part for part in (compiler.where, compiler.having) if part])
    used = set(inner.annotations) | set(inner.extra) | set(aliases)
    generated = (f"__rank{i}" for i in count() if f"__rank{i}" not in used)
    named = [
        name if name and aliases.get(name, i) == i else next(generated)
        for i, (_, _, name) in enumerate(selected)
    ]
    columns = {name: item[0] for name, item in zip(named, selected)}
    refs = {expr: Ref(name, expr) for name, expr in columns.items()}

    def expose(expr):
        if expr in refs:
            return
        if isinstance(expr, Lookup):
            for child in expr.get_source_expressions():
                expose(child)
        elif isinstance(expr, ColPairs):
            for col in expr:
                expose(col)
            refs[expr] = Tuple(*(refs[col] for col in expr))
        elif isinstance(expr, Ref):
            if expr.refs not in columns:
                expose(expr.source)
        else:
            name = next(generated)
            columns[name] = expr
            refs[expr] = Ref(name, expr)

    for predicate in compiler.qualify.leaves():
        expose(predicate)
    order = []
    for term, _ in compiler.get_order_by():
        expose(term.expression)
        order.append(term.replace_expressions(refs))

    inner.select_related = False
    inner.default_cols = False
    inner.select = tuple(columns.values())
    inner.selected = {name: i for i, name in enumerate(columns)}
    inner.set_annotation_mask(())
    inner.set_extra_mask(())
    source = inner.get_compiler(connection=compiler.connection, elide_empty=compiler.elide_empty)
    sql, params = source.as_sql(with_limits=False, with_col_aliases=True)
    condition, values = compiler.compile(compiler.qualify.replace_expressions(refs))
    quote = compiler.connection.ops.quote_name
    names = ", ".join(map(quote, named))
    parts = [f"SELECT {names} FROM ({sql}) ranked_rows WHERE {condition}"]
    params = [*params, *values]
    if order:
        terms = []
        for expr in order:
            text, values = compiler.compile(expr)
            terms.append(text)
            params.extend(values)
        parts.extend(["ORDER BY", ", ".join(terms)])
    if compiler.query.subquery:
        compiler.select = [(expr, sql, name) for (expr, sql, _), name in zip(selected, named)]
    return parts, params
