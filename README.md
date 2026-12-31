# Stochelo

Stochelo speeds up the Django ORM on **PostgreSQL and SQLite**. You keep your models and write the same Django queries. Rust handles work such as turning a `QuerySet` into SQL and building Python objects from the rows your database returns.

It helps most when your application spends time in Python building queries or loading lots of objects. If a request spends most of its time waiting on the database, start with the query plan.

## Get started

You need **Python 3.12 or later** and **Django 6.0 or later**. Start with your existing database settings.

### 1. Install Stochelo

Use the base package for SQLite or if your project already has Psycopg 3 installed (`3.1.12` or later in the 3.x series).

```bash
python -m pip install stochelo
```

For a new PostgreSQL setup, install Stochelo and Psycopg together.

```bash
python -m pip install "stochelo[postgresql]"
```

Prebuilt wheels cover CPython 3.12 through 3.15 on macOS (Apple Silicon) and Linux (x86-64 and ARM64, including Alpine). If pip can't find `psycopg-binary`, see [installing with system libpq](https://github.com/michael-provision/stochelo/blob/main/docs/usage.md#installing-with-system-libpq).

### 2. Enable it in Django

In `settings.py`, add this line after your existing `INSTALLED_APPS` list.

```python
INSTALLED_APPS.append("stochelo")
```

Restart your Django processes. Stochelo needs no new tables or migrations.

### 3. Check a query

Run `python manage.py shell` in a project with Django's default `contenttypes` app and its migrations applied. This example reads the first five model names from your database.

```python
import stochelo
from django.contrib.contenttypes.models import ContentType

print(stochelo.is_installed())
stochelo.reset_telemetry()
names = ContentType.objects.order_by("pk").values_list("app_label", "model")
print(list(names[:5]))

stats = stochelo.get_telemetry()
print(stats.native_executions, stats.fallback_executions)
```

You should see `True`, a list of app and model names, then `1 0`. The first number counts queries handled by Rust. The second counts queries passed back to Django.

Try a query from your own app next. If it falls back to Django, check `stochelo.get_telemetry().fallback_reasons` to see why.

On SQLite, `connection_created_hook` means Django needs to open the connection and run its callbacks first. A configured connection factory can have the same effect (`sqlite_connection_factory`). Later queries can run in Rust if the connection returns plain tuples. An active row factory shows up as `sqlite_row_factory`.

For `bulk_update()`, `get_or_create()` and `update_or_create()`, `custom_queryset_method` means Stochelo found a queryset override that Django needs to preserve. For example, `bulk_update()` can call a custom `update()`.

## How much faster?

These are median times for a local benchmark that filtered, sorted and loaded 100 model instances. Both runs used Django's standard database backends.

| Database | Django | With Stochelo | Speedup |
| --- | ---: | ---: | ---: |
| PostgreSQL | 396 µs | 160 µs | 2.47× |
| SQLite | 322 µs | 115 µs | 2.82× |

Results depend on your queries and database latency. [See the setup, measurements and benchmark scripts](https://github.com/michael-provision/stochelo/tree/main/benchmarks).

## Using Stochelo in an application

When Stochelo can't run a query in Rust, it usually passes the query back to Django. Inside a native PostgreSQL transaction, Stochelo raises `NotSupportedError` if a fallback would use a different connection. This keeps reads and writes in the same transaction.

- [Try one model or compare reads with Django](https://github.com/michael-provision/stochelo/blob/main/docs/usage.md) before enabling acceleration across your project.
- [Configure database backends and connection pools](https://github.com/michael-provision/stochelo/blob/main/docs/usage.md#optional-database-backends) when you need more control over database connections.
- [Use async transactions](https://github.com/michael-provision/stochelo/blob/main/docs/async-transactions.md) for writes, savepoints and callbacks.
- [Explore supported queries and field types](https://github.com/michael-provision/stochelo/blob/main/docs/usage.md#supported-operations) or [run the test suite](https://github.com/michael-provision/stochelo/blob/main/docs/development.md).

To turn off the app integration, set `STOCHELO_DISABLED=1` in your environment and restart Django. If you also changed `DATABASES`, restore your original `ENGINE` and connection options to switch drivers back.

## About

Stochelo takes its name from guitarist Stochelo Rosenberg, who carries on the musical tradition of Django Reinhardt.

[MIT license](https://github.com/michael-provision/stochelo/blob/main/LICENSE) · [Report an issue](https://github.com/michael-provision/stochelo/issues)
