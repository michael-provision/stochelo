# Measuring query performance

## Stochelo 1.0

These benchmarks measure the time to run one Django ORM operation on 500 local records. Both runs use Django's standard database backends. The script checks the returned values, confirms that the optimized query ran in Rust, warms up each workload and reports the median of seven rounds. Each round repeats the operation many times.

The measurements below used Apple Silicon, CPython 3.13.10, Django 6.0.11, SQLite 3.50.4 and PostgreSQL 18.7 with Psycopg 3.3.11. All times are in microseconds (µs). Lower times are better.

### PostgreSQL

| Operation | Django | With Stochelo | Speedup |
| --- | ---: | ---: | ---: |
| Filter, sort and load 100 models | 396.11 µs | 160.28 µs | 2.47× |
| Return 100 names with `values_list()` | 247.76 µs | 137.12 µs | 1.81× |
| Get one object by primary key | 117.44 µs | 58.26 µs | 2.02× |
| Count matching rows | 205.97 µs | 93.99 µs | 2.19× |
| Check whether any rows match | 137.36 µs | 55.72 µs | 2.47× |
| Filter with an empty `__in` list | 44.99 µs | 6.32 µs | 7.12× |

[Raw PostgreSQL measurements](results_core_queries_postgres.json)

### SQLite

| Operation | Django | With Stochelo | Speedup |
| --- | ---: | ---: | ---: |
| Filter, sort and load 100 models | 322.44 µs | 114.53 µs | 2.82× |
| Return 100 names with `values_list()` | 147.10 µs | 46.08 µs | 3.19× |
| Get one object by primary key | 63.90 µs | 13.81 µs | 4.63× |
| Count matching rows | 129.40 µs | 27.66 µs | 4.68× |
| Check whether any rows match | 72.10 µs | 12.49 µs | 5.77× |
| Filter with an empty `__in` list | 42.40 µs | 5.56 µs | 7.63× |

[Raw SQLite measurements](results_core_queries_sqlite.json)

An empty list in an `__in` filter lets the ORM skip the database entirely. Its timing mostly reflects the cost of building the query. A remote database, a different query plan or a larger result can change the speedup. Measure your application's request times as well as individual queries.

## Run the benchmarks

[Build the extension](../docs/development.md) and point `PGHOST` and `PGPORT` at a disposable PostgreSQL instance. The test helper can create a database even when you select SQLite. The PostgreSQL benchmark drops and recreates its table. Use a dedicated `PGDATABASE` with a name that starts with `stochelo`.

```bash
.venv/bin/python benchmarks/bench_core_queries.py sqlite
.venv/bin/python benchmarks/bench_core_queries.py postgres
```

[The script](bench_core_queries.py) replaces the corresponding `results_core_queries_*.json` file. Compare `django_stock` with `strangler_native`, the historical name for the run with Stochelo enabled.

## Earlier measurements

The following results from the pre-1.0 README cover additional workloads, including the optional direct driver. They used Apple Silicon, CPython 3.14.5, Django 6.0.11, SQLite 3.53.1 and PostgreSQL 18.7. The setup differs from the 1.0 measurements above, so these numbers cannot establish a performance change between releases.

| Workload | SQLite Django | SQLite Stochelo | SQLite Speedup | Postgres Django | Postgres Stochelo | Postgres Speedup |
|---|---:|---:|---:|---:|---:|---:|
| Select 100 `Model` rows | `354.0 µs` | `64.0 µs` | **5.53x** | `419.1 µs` | `172.7 µs` | **2.43x** |
| Select 500 `Model` rows | `1,347.6 µs` | `255.1 µs` | **5.28x** | `1,819.7 µs` | `744.5 µs` | **2.44x** |
| `select_related` 100 rows (300 models) | `842.3 µs` | `191.0 µs` | **4.41x** | `977.0 µs` | `377.8 µs` | **2.59x** |
| `Model.objects.get(pk=...)` | `99.2 µs` | `23.1 µs` | **4.30x** | `183.2 µs` | `74.1 µs` | **2.47x** |
| `filter().count()` / `exists()` | `141.0 µs` | `32.6 µs` | **4.33x** | `219.5 µs` | `101.4 µs` | **2.16x** |
| `prefetch_related` (100 parents x 5 children) | `4,575.6 µs` | `633.8 µs` | **7.22x** | `5,558.1 µs` | `1,212.2 µs` | **4.59x** |
| Inside `atomic()` (5-query batch) | `1,064.7 µs` | `212.6 µs` | **5.01x** | `1,477.2 µs` | `581.0 µs` | **2.54x** |
| Active Sentry-style APM instrumentation | `47.0 ms` | `11.1 ms` | **4.23x** | `39.2 ms` | `18.5 ms` | **2.12x** |
| `DEBUG = True` mixed ORM workload (direct wire) | `220.2 ms` | `103.4 ms` | **2.13x** | `130.5 ms` | `43.0 ms` | **3.04x** |
| `Model.refresh_from_db()` | `85.1 µs` | `10.2 µs` | **8.31x** | `137.2 µs` | `66.1 µs` | **2.08x** |
| `bulk_create()` (500 models) | `3,526.0 µs` | `1,449.0 µs` | **2.43x** | `4,659.5 µs` | `2,277.4 µs` | **2.05x** |
| `bulk_update()` (200 rows, 2 fields) | `16,200.4 µs` | `332.6 µs` | **48.71x** | `22,325.3 µs` | `3,973.0 µs` | **5.62x** |
| 200 sequential `CONN_MAX_AGE=0` PG requests (`OPTIONS["pool"]`) | N/A | N/A | N/A | `473.7 ms` | `20.0 ms` | **23.66x** |
| 20 concurrent async `alist(select_related[:25])` | N/A | N/A | N/A | `16.1 ms` | `3.1 ms` | **5.27x** |
| 20 concurrent async transactions (`stochelo.aatomic` + `select_for_update`) | N/A | N/A | N/A | `14.5 ms` | `4.0 ms` | **3.63x** |
| 16 concurrent async tasks under `DEBUG = True` | N/A | N/A | N/A | `20.0 ms` | `8.4 ms` | **2.39x** |
