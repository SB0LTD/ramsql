No hidden capacity limits (B12 wave 7, capacity lane).

- Transactions are no longer limited to 4,096 changed rows. `--tx-writes` (default: the largest table's versions, up to 1,048,576) and `--bulk-write-sets` (default 2) size the write sets at run time. `--transaction-bytes` (default 512 bytes per write entry, 1 MiB to 64 MiB) sizes the change-record and recovery buffer. UPDATE, DELETE and COPY over a whole table work when `--rows` allows it.
- `--work-rows` follows the largest table by default (up to 1,048,576 rows), so GROUP BY, DISTINCT, windows, CTEs and OFFSET cover whole tables. The new `--cursor-rows` sizes the shared cursor pool (default: twice `--result-rows`).
- WAL replay validates records of any size the write sets allow.
- A long REPEATABLE READ snapshot such as pg_dump's no longer makes hot tables or the catalog-object pool unwritable. Versions that no live snapshot can see are reclaimed.
- Row locks, advisory locks and cursors keep a quarter of each pool for other sessions (`-Dpool-reserve-divisor`). Every transaction slot can hold a temporary schema.
- 37 SQL capacities are now build options with production defaults, among them query blocks, CTEs, FROM items, schemas, indexes, constraints, sequences, savepoints, routines and view text. `--capabilities` reports every one.
- CAPACITY.md lists every limit with its default, how to change it and its error.
