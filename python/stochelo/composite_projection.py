from itertools import count

from django.db.models.expressions import ColPairs, F, OrderBy


def _component_ordering(query, ordering):
    for term in ordering:
        source = term.expression if isinstance(term, OrderBy) else term
        if isinstance(source, str):
            name = source.removeprefix("-")
        elif type(source) is F:
            name = source.name
        else:
            yield term
            continue
        field = query.annotations.get(name)
        if field is None and name == "pk":
            field = query.get_meta().pk.get_col(query.get_initial_alias())
        if not isinstance(field, ColPairs):
            yield term
            continue
        for col in field:
            if query.combinator:
                col = col.target.get_col(col.alias)
            if isinstance(term, OrderBy):
                part = term.copy()
                part.expression = col
                yield part
            else:
                yield OrderBy(col, descending=isinstance(term, str) and term.startswith("-"))


def compile_composite_projection(compiler, original, with_limits, with_col_aliases):
    """Give each part of a composite key a SQL position, then hydrate the original fields."""
    query = compiler.query
    projection = query.clone()
    compiler.query = projection
    try:
        selected, model, annotations = compiler.get_select(with_col_aliases=with_col_aliases)
        if any(isinstance(expr, ColPairs) for expr, _, _ in selected):
            used = set(projection.annotations) | {alias for _, _, alias in selected}
            labels = (f"__key{i}" for i in count() if f"__key{i}" not in used)
            fields = {}
            for i, (expr, _, alias) in enumerate(selected):
                if isinstance(expr, ColPairs):
                    for col in expr:
                        fields[next(labels)] = col
                else:
                    name = alias if alias and annotations.get(alias, i) == i else next(labels)
                    fields[name] = expr
            projection.select_related = False
            projection.default_cols = False
            projection.set_annotation_mask(())
            projection.set_extra_mask(())
            projection.select = tuple(fields.values())
            projection.selected = {name: i for i, name in enumerate(fields)}
        ordering = query.order_by
        if not ordering and query.default_ordering and query.group_by is None:
            ordering = query.get_meta().ordering
        if ordering:
            projection.order_by = tuple(_component_ordering(projection, ordering))
        result = original(compiler, with_limits, with_col_aliases)
    finally:
        compiler.query = query
    compiler.select, compiler.klass_info, compiler.annotation_col_map = selected, model, annotations
    return result
