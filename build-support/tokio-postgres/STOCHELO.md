# PostgreSQL result metadata

This directory contains the library sources of [tokio-postgres 0.7.19](https://crates.io/crates/tokio-postgres/0.7.19) from the locked crates.io archive. The SHA-256 of the archive is `fe2abe36f278f336bb3c4204c0e700afe15769872a68df39d4c1351e33a2cf69`. The import includes both licenses and the upstream README. The normalized Cargo manifest omits the test and benchmark targets and their development dependencies.

PostgreSQL distinguishes `NoData` from a `RowDescription` with no columns. The latter can still produce rows. The upstream driver maps both to an empty list of columns and keeps the unnamed statement private when a stream produces no rows.

The local patch preserves the optional description in `Statement` for both prepared and unnamed queries and exposes it on `RowStream`. Stochelo can then build DB-API metadata and decide whether to fetch rows directly from the server's response. This avoids replaying writes and works without named prepared statements.

When upgrading, compare `src/prepare.rs`, `src/query.rs`, `src/statement.rs` and the affected unit tests in `src/row.rs` against upstream. Check for an upstream equivalent of both distinctions, including [rust-postgres#1386](https://github.com/rust-postgres/rust-postgres/pull/1386). Once the published driver exposes both, switch back to the registry dependency and remove the patch and its packaging entries. Run the empty-result and zero-column tests in `tests/test_pg_dbapi_typed_introspection.py` with preparation disabled and enabled.
