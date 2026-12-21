package main

/*
#include <stdlib.h>
*/
import "C"

import (
	"encoding/json"
	"strconv"
	"strings"
	"unsafe"
)

type FilterSpec struct {
	Column   string `json:"column"`
	Op       string `json:"op"`
	Value    any    `json:"value"`
	Negated  bool   `json:"negated"`
	Nullable bool   `json:"nullable"`
}

type OrderSpec struct {
	Column     string `json:"column"`
	Descending bool   `json:"descending"`
}

type QuerySpec struct {
	Table       string       `json:"table"`
	Columns     []string     `json:"columns"`
	Filters     []FilterSpec `json:"filters"`
	OrderBy     []OrderSpec  `json:"order_by"`
	Limit       *int64       `json:"limit"`
	Offset      *int64       `json:"offset"`
	Placeholder string       `json:"placeholder"`
}

type CompiledResult struct {
	SQL    string `json:"sql"`
	Params []any  `json:"params"`
}

func quoteIdent(builder *strings.Builder, ident string) {
	builder.WriteByte('"')
	for i := 0; i < len(ident); i++ {
		if ident[i] == '"' {
			builder.WriteByte('"')
		}
		builder.WriteByte(ident[i])
	}
	builder.WriteByte('"')
}

func compileQuery(spec *QuerySpec) CompiledResult {
	var builder strings.Builder
	builder.Grow(256)
	params := make([]any, 0, len(spec.Filters))

	builder.WriteString("SELECT ")
	for i, col := range spec.Columns {
		if i > 0 {
			builder.WriteString(", ")
		}
		quoteIdent(&builder, spec.Table)
		builder.WriteByte('.')
		quoteIdent(&builder, col)
	}
	builder.WriteString(" FROM ")
	quoteIdent(&builder, spec.Table)

	if len(spec.Filters) > 0 {
		builder.WriteString(" WHERE ")
		for i, flt := range spec.Filters {
			if i > 0 {
				builder.WriteString(" AND ")
			}
			if flt.Negated {
				builder.WriteString("NOT (")
			}
			quoteIdent(&builder, spec.Table)
			builder.WriteByte('.')
			quoteIdent(&builder, flt.Column)
			switch flt.Op {
			case "exact":
				builder.WriteString(" = ")
			case "gte":
				builder.WriteString(" >= ")
			case "gt":
				builder.WriteString(" > ")
			case "lte":
				builder.WriteString(" <= ")
			case "lt":
				builder.WriteString(" < ")
			default:
				builder.WriteString(" = ")
			}
			builder.WriteString(spec.Placeholder)
			params = append(params, flt.Value)
			if flt.Negated {
				if flt.Nullable {
					builder.WriteString(" AND ")
					quoteIdent(&builder, spec.Table)
					builder.WriteByte('.')
					quoteIdent(&builder, flt.Column)
					builder.WriteString(" IS NOT NULL")
				}
				builder.WriteByte(')')
			}
		}
	}

	if len(spec.OrderBy) > 0 {
		builder.WriteString(" ORDER BY ")
		for i, ord := range spec.OrderBy {
			if i > 0 {
				builder.WriteString(", ")
			}
			quoteIdent(&builder, spec.Table)
			builder.WriteByte('.')
			quoteIdent(&builder, ord.Column)
			if ord.Descending {
				builder.WriteString(" DESC")
			} else {
				builder.WriteString(" ASC")
			}
		}
	}

	if spec.Limit != nil {
		builder.WriteString(" LIMIT ")
		builder.WriteString(strconv.FormatInt(*spec.Limit, 10))
	}
	if spec.Offset != nil && *spec.Offset > 0 {
		if spec.Limit == nil {
			builder.WriteString(" LIMIT -1")
		}
		builder.WriteString(" OFFSET ")
		builder.WriteString(strconv.FormatInt(*spec.Offset, 10))
	}

	return CompiledResult{SQL: builder.String(), Params: params}
}

//export CompileSelectJSON
func CompileSelectJSON(input *C.char) *C.char {
	raw := C.GoString(input)
	var spec QuerySpec
	if err := json.Unmarshal([]byte(raw), &spec); err != nil {
		return C.CString("")
	}
	res := compileQuery(&spec)
	encoded, err := json.Marshal(res)
	if err != nil {
		return C.CString("")
	}
	return C.CString(string(encoded))
}

//export CompileSelectFlat
func CompileSelectFlat(
	table *C.char,
	columnsCSV *C.char,
	filtersSpec *C.char,
	orderCSV *C.char,
	limit C.longlong,
	offset C.longlong,
	placeholder *C.char,
) *C.char {
	tbl := C.GoString(table)
	cols := strings.Split(C.GoString(columnsCSV), ",")
	ph := C.GoString(placeholder)

	var builder strings.Builder
	builder.Grow(256)
	builder.WriteString("SELECT ")
	for i, col := range cols {
		if i > 0 {
			builder.WriteString(", ")
		}
		quoteIdent(&builder, tbl)
		builder.WriteByte('.')
		quoteIdent(&builder, col)
	}
	builder.WriteString(" FROM ")
	quoteIdent(&builder, tbl)

	fSpec := C.GoString(filtersSpec)
	if len(fSpec) > 0 {
		parts := strings.Split(fSpec, ";")
		builder.WriteString(" WHERE ")
		for i, part := range parts {
			if i > 0 {
				builder.WriteString(" AND ")
			}
			fields := strings.Split(part, ":")
			col, op, neg, nul := fields[0], fields[1], fields[2] == "1", fields[3] == "1"
			if neg {
				builder.WriteString("NOT (")
			}
			quoteIdent(&builder, tbl)
			builder.WriteByte('.')
			quoteIdent(&builder, col)
			switch op {
			case "exact":
				builder.WriteString(" = ")
			case "gte":
				builder.WriteString(" >= ")
			case "gt":
				builder.WriteString(" > ")
			case "lte":
				builder.WriteString(" <= ")
			case "lt":
				builder.WriteString(" < ")
			default:
				builder.WriteString(" = ")
			}
			builder.WriteString(ph)
			if neg {
				if nul {
					builder.WriteString(" AND ")
					quoteIdent(&builder, tbl)
					builder.WriteByte('.')
					quoteIdent(&builder, col)
					builder.WriteString(" IS NOT NULL")
				}
				builder.WriteByte(')')
			}
		}
	}

	ordRaw := C.GoString(orderCSV)
	if len(ordRaw) > 0 {
		parts := strings.Split(ordRaw, ",")
		builder.WriteString(" ORDER BY ")
		for i, part := range parts {
			if i > 0 {
				builder.WriteString(", ")
			}
			desc := strings.HasPrefix(part, "-")
			col := part
			if desc {
				col = part[1:]
			}
			quoteIdent(&builder, tbl)
			builder.WriteByte('.')
			quoteIdent(&builder, col)
			if desc {
				builder.WriteString(" DESC")
			} else {
				builder.WriteString(" ASC")
			}
		}
	}

	if limit >= 0 {
		builder.WriteString(" LIMIT ")
		builder.WriteString(strconv.FormatInt(int64(limit), 10))
	}
	if offset > 0 {
		if limit < 0 {
			builder.WriteString(" LIMIT -1")
		}
		builder.WriteString(" OFFSET ")
		builder.WriteString(strconv.FormatInt(int64(offset), 10))
	}

	return C.CString(builder.String())
}

//export FreeCString
func FreeCString(ptr *C.char) {
	C.free(unsafe.Pointer(ptr))
}

//export Ping
func Ping() C.longlong {
	return 42
}

func main() {}
