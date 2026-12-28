# Developing Stochelo

Use a checkout of the repository with Rust, Python 3.12 or newer, uv and the Lean toolchain. Run commands from the repository root.

## Build the extension

```bash
uv venv --python 3.13 .venv
uv pip install --python .venv/bin/python "django>=6.0" pytest hypothesis maturin "psycopg[binary,pool]"
VIRTUAL_ENV="$PWD/.venv" .venv/bin/maturin develop --release --locked
```

## Run tests

**Use a disposable PostgreSQL instance for tests and benchmarks.** The test setup can create a database and drop tables, including Django's built-in tables. Even a SQLite test can import this setup. Point `PGHOST` and `PGPORT` at the disposable server before starting. The defaults are `localhost` and `5432`. Use a dedicated database whose name starts with `stochelo`. The default is `stochelo_test`.

```bash
cargo test --locked --no-default-features
cargo clippy --locked --no-default-features -- -D warnings
(cd formal && lake build)
.venv/bin/python -m pytest -q tests/test_core_equivalence.py
```

Each Python test module configures Django. Run the files in separate processes for a full local pass.

```bash
for suite in tests/test_*.py; do
    .venv/bin/python -m pytest -q "$suite" || break
done
```

## How the checks work

- [CI](../.github/workflows/ci.yml) runs Rust tests, Clippy, Lean proofs, Python tests and Django's own suites on SQLite and PostgreSQL.
- The [Django comparison runner](../tests/run_full_django_suite.py) compares the same tests with and without Stochelo. It reports failures unique to Stochelo separately from shared failures. One PostgreSQL test expects Django's SQL to fail under server-side binding. PostgreSQL accepts Stochelo's SQL for that query.
- [Lean proofs](../formal/Stochelo) cover properties of the query and write models. Hypothesis tests compare results from the compiled reference implementation, Rust and Django.
- [Design notes](.) explain how the engine works. [Upstream Django examples](upstream-django-bugs/README.md) show cases where SQL null handling changes results.

For performance measurements, see [running benchmarks](../benchmarks/README.md).
