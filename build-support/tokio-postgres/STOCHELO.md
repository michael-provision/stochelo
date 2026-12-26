# PostgreSQL result metadata

This directory contains the library sources of [tokio-postgres 0.7.19](https://crates.io/crates/tokio-postgres/0.7.19) from the locked crates.io archive. The SHA-256 of the archive is `fe2abe36f278f336bb3c4204c0e700afe15769872a68df39d4c1351e33a2cf69`. The import includes both licenses and the upstream README. The normalized Cargo manifest omits the test and benchmark targets and their development dependencies.

PostgreSQL distinguishes `NoData` from a `RowDescription` with no columns. The latter can still produce rows. The upstream driver maps both to an empty list of columns and keeps the unnamed statement private when a stream produces no rows.

The local patch preserves the optional description in `Statement` for both prepared and unnamed queries and exposes it on `RowStream`. Stochelo can then build DB-API metadata and decide whether to fetch rows directly from the server's response. This avoids replaying writes and works without named prepared statements.

Simple queries can produce several results. Preserve the type OID and modifier of each simple-query column and expose the optional row count from each command tag. This distinguishes a statement that affected zero rows from a statement with no reported row count.

Prepared statements with text-only results use `Client::query_text`. Bind the original parameters to the prepared statement and request text in the protocol's result format field. A simple query would parse SQL again, which can change the value of literals or the types of bound parameters.

Unnamed DB-API queries use `Client::query_typed_text` to get column metadata and text rows in one exchange. This preserves typed parameters without having to retry a statement if a result column lacks binary output. A retry can advance a sequence twice even if the first transaction rolls back.

Use `Client::describe_portal` to read an existing cursor's column metadata without fetching a row. PostgreSQL rejects `FETCH 0` on a forward-only cursor after it has advanced. On a scrollable cursor it can evaluate the current row again.

Expose the process ID from the startup message via `Client::backend_pid`. This allows Stochelo to report the session ID during an aborted transaction without issuing a query.

Expose a shared snapshot of the server-reported settings via `Connection::parameter_snapshot`. The async pool can compare settings before and after a borrower uses a connection without an extra query. A new map is needed only when the server reports a change while a snapshot is held.

When upgrading, compare `src/client.rs`, `src/connection.rs`, `src/prepare.rs`, `src/query.rs`, `src/statement.rs`, `src/simple_query.rs` and the affected unit tests in `src/row.rs` against upstream. Check for an upstream equivalent of both distinctions, including [rust-postgres#1386](https://github.com/rust-postgres/rust-postgres/pull/1386). Once the published driver exposes the simple-query metadata, exposes the backend process ID, supports parameter snapshots, supports describing existing portals and can request text from both prepared and unnamed statements, switch back to the registry dependency and remove the patch and its packaging entries. Run the empty-result and zero-column tests in `tests/test_pg_dbapi_typed_introspection.py` with preparation disabled and enabled, plus the multi-result batch and prepared text tests.
