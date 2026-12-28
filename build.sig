// Native build graph, extended from `zpm init --template package`.
const sig_build = @import("sig_build");
const builtin = @import("builtin");
const std = @import("std");

fn noop(_: *sig_build.Step_Context) sig_build.SigError!void {}

fn importEntry(name: []const u8, path: []const u8) sig_build.Import_Entry {
    var entry: sig_build.Import_Entry = .{};
    @memcpy(entry.name[0..name.len], name);
    entry.name_len = name.len;
    @memcpy(entry.path[0..path.len], path);
    entry.path_len = path.len;
    return entry;
}

fn runBinary(ctx: *sig_build.Step_Context) sig_build.SigError!void {
    const entry = &ctx.build_ctx.steps.entries[ctx.step_handle];
    const name = entry.desc[0..entry.desc_len];
    const prefix = ctx.build_ctx.install_prefix[0..ctx.build_ctx.install_prefix_len];
    const suffix = if (builtin.os.tag == .windows) ".exe" else "";
    var path: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const len = prefix.len + 5 + name.len + suffix.len;
    if (len > path.len) return error.BufferTooSmall;
    @memcpy(path[0..prefix.len], prefix);
    @memcpy(path[prefix.len..][0..5], "/bin/");
    @memcpy(path[prefix.len + 5 ..][0..name.len], name);
    @memcpy(path[prefix.len + 5 + name.len ..][0..suffix.len], suffix);
    var cmd: sig_build.Command_Buffer = .{};
    try cmd.appendArg(path[0..len]);
    if (std.mem.eql(u8, name, "ramsql")) try cmd.appendArg("--demo");
    try cmd.setCwd(ctx.build_ctx.build_root[0..ctx.build_ctx.build_root_len]);
    var errors: [sig_build.STDERR_CAPTURE_SIZE]u8 = undefined;
    var errors_len: usize = 0;
    const status = try sig_build.runCommand(&cmd, &errors, &errors_len, ctx.io);
    if (errors_len != 0) sig_build.printMsg(ctx.io, "{s}", .{errors[0..errors_len]});
    if (status != 0) return error.BufferTooSmall;
}

/// SQL Config capacities exposed as build options (capacity lane, B12 wave
/// 7): `-D<name>=N`. A default of 0 here is derived in build() from other
/// options. Defaults are the production profile hosted packages ship;
/// CAPACITY.md lists every one with its error and how to change it.
const SqlOption = struct { name: []const u8, field: []const u8, help: []const u8, default: usize, min: usize, max: usize };
const sql_options = [_]SqlOption{
    .{ .name = "subqueries", .field = "subqueries", .help = "Query blocks per statement (the statement, each WITH query, derived table, set-operation branch and subquery; written in at most twice as many)", .default = 256, .min = 1, .max = 1024 },
    .{ .name = "ctes", .field = "ctes", .help = "Common table expressions per statement", .default = 64, .min = 1, .max = 1024 },
    .{ .name = "expr-depth", .field = "expr_depth", .help = "Parser nesting depth", .default = 64, .min = 8, .max = 1024 },
    .{ .name = "schemas", .field = "schemas", .help = "User schemas (CREATE SCHEMA)", .default = 64, .min = 1, .max = 255 },
    .{ .name = "table-indexes", .field = "table_indexes", .help = "Secondary indexes per table (each binds index storage per table slot)", .default = 8, .min = 1, .max = 64 },
    .{ .name = "table-constraints", .field = "table_constraints", .help = "CHECK, UNIQUE and composite PRIMARY KEY constraints per table", .default = 32, .min = 1, .max = 255 },
    .{ .name = "constraint-modes", .field = "constraint_modes", .help = "SET CONSTRAINTS names per transaction", .default = 32, .min = 1, .max = 1024 },
    .{ .name = "savepoints", .field = "savepoints", .help = "Savepoints per transaction", .default = 64, .min = 1, .max = 4096 },
    .{ .name = "sequences", .field = "sequences", .help = "Sequences, including SERIAL and IDENTITY columns (default 2 x tables, 64..255; ZPM write sets name a sequence in a byte)", .default = 0, .min = 1, .max = 255 },
    .{ .name = "expansion-bytes", .field = "expansion_bytes", .help = "View, inheritance and partition expansion text per statement (and one view definition)", .default = 65534, .min = 4096, .max = 65534 },
    .{ .name = "copy-line-bytes", .field = "copy_line_bytes", .help = "COPY FROM data row bytes each connection holds inline (default fits a full-width row escaped, at most 64 KiB; longer rows borrow pages)", .default = 0, .min = 1024, .max = 16777216 },
    .{ .name = "routines", .field = "routines", .help = "Function and procedure versions", .default = 255, .min = 1, .max = 255 },
    .{ .name = "triggers", .field = "triggers", .help = "Trigger versions", .default = 255, .min = 1, .max = 255 },
    .{ .name = "rules", .field = "rules", .help = "Rewrite-rule versions", .default = 128, .min = 1, .max = 255 },
    .{ .name = "casts", .field = "casts", .help = "User cast versions", .default = 64, .min = 1, .max = 255 },
    .{ .name = "routine-bytes", .field = "routine_bytes", .help = "Routine body, trigger WHEN or rule qualification bytes (stack use scales with it)", .default = 4096, .min = 256, .max = 65535 },
    .{ .name = "routine-depth", .field = "routine_depth", .help = "Nested routine calls and trigger firings", .default = 16, .min = 1, .max = 256 },
    .{ .name = "routine-args", .field = "routine_args", .help = "Arguments per routine and CALL", .default = 16, .min = 1, .max = 255 },
    .{ .name = "routine-variables", .field = "routine_variables", .help = "PL/pgSQL variables per routine frame", .default = 32, .min = 4, .max = 1024 },
    .{ .name = "nested-statements", .field = "nested_statements", .help = "Statements running inside a statement (trigger and function SQL)", .default = 8, .min = 1, .max = 64 },
    .{ .name = "catalog-objects", .field = "catalog_objects", .help = "Roles, grants, policies, comments and other catalog object versions (each one adds about 4 KiB per client result and 12 KiB per client response buffer)", .default = 512, .min = 32, .max = 65535 },
    .{ .name = "object-text-bytes", .field = "object_text_bytes", .help = "Text of one catalog object (comment, policy expressions, enum labels)", .default = 1024, .min = 256, .max = 65535 },
    .{ .name = "policy-roles", .field = "policy_roles", .help = "Roles one row-security policy names", .default = 16, .min = 1, .max = 255 },
    .{ .name = "cursors", .field = "cursors", .help = "Open cursors, all sessions", .default = 128, .min = 1, .max = 65534 },
    .{ .name = "cursor-rows", .field = "cursor_rows", .help = "Smallest default --cursor-rows (shared cursor pool of all sessions, in rows of 48 cells)", .default = 4096, .min = 1, .max = 16777216 },
    .{ .name = "listen-channels", .field = "listen_channels", .help = "LISTEN channels per session", .default = 64, .min = 1, .max = 4096 },
    .{ .name = "notify-queue", .field = "notify_queue", .help = "Committed notifications not yet read by every listener", .default = 1024, .min = 1, .max = 1048576 },
    .{ .name = "notify-pending", .field = "notify_pending", .help = "Uncommitted NOTIFY entries, all transactions", .default = 256, .min = 1, .max = 1048576 },
    .{ .name = "notify-payload-bytes", .field = "notify_payload_bytes", .help = "NOTIFY payload bytes (also bounded by -Dtext-bytes)", .default = 0, .min = 16, .max = 8000 },
    .{ .name = "advisory-locks", .field = "advisory_locks", .help = "Advisory-lock keys held or awaited, all sessions", .default = 4096, .min = 1, .max = 65535 },
    .{ .name = "share-holders", .field = "share_holders", .help = "Holders of one locked row or advisory key", .default = 32, .min = 1, .max = 255 },
    .{ .name = "temp-relations", .field = "temp_relations", .help = "Temporary relations per session", .default = 255, .min = 1, .max = 255 },
    .{ .name = "json-depth", .field = "json_depth", .help = "JSON nesting depth (PostgreSQL has no fixed limit; its regression suite parses 100 levels)", .default = 128, .min = 1, .max = 1024 },
    .{ .name = "numeric-digits", .field = "numeric_digits", .help = "NUMERIC significant digits (1..76)", .default = 64, .min = 1, .max = 76 },
    .{ .name = "jsonpath-nodes", .field = "jsonpath_nodes", .help = "Nodes of one parsed jsonpath", .default = 512, .min = 16, .max = 65534 },
    .{ .name = "list-keys", .field = "list_keys", .help = "GROUP BY, ORDER BY, DISTINCT ON and WITH TIES keys of one query block", .default = 64, .min = 1, .max = 1024 },
    .{ .name = "block-aggregates", .field = "block_aggregates", .help = "Distinct aggregate calls of one query block", .default = 64, .min = 1, .max = 1024 },
    .{ .name = "windows", .field = "windows", .help = "Window definitions of one statement (OVER clauses and WINDOW entries)", .default = 64, .min = 1, .max = 65534 },
    .{ .name = "window-keys", .field = "window_keys", .help = "PARTITION BY plus ORDER BY keys of one window", .default = 32, .min = 1, .max = 1024 },
    .{ .name = "window-key-pool", .field = "window_key_pool", .help = "PARTITION BY and ORDER BY keys of every window of a statement", .default = 1024, .min = 1, .max = 65534 },
    .{ .name = "block-windows", .field = "block_windows", .help = "Window functions of one query block", .default = 32, .min = 1, .max = 1024 },
    .{ .name = "block-window-keys", .field = "block_window_keys", .help = "Keys of the window functions of one query block", .default = 256, .min = 1, .max = 65534 },
    .{ .name = "jsonpath-items", .field = "jsonpath_items", .help = "Items one jsonpath evaluation holds at once", .default = 512, .min = 16, .max = 65535 },
    .{ .name = "workspace-row-cells", .field = "workspace_row_cells", .help = "Cells per row that --work-rows counts (0: -Dcolumns); rows take their own width, wider ones take proportionally more", .default = 32, .min = 0, .max = 255 },
    .{ .name = "rollup-columns", .field = "rollup_columns", .help = "GROUP BY synopses per table: its first N key columns (fewer past 128 columns; table banks: memory grows with the groups, up to N x summary-groups x its columns)", .default = 16, .min = 1, .max = 255 },
    .{ .name = "pool-reserve-divisor", .field = "pool_reserve_divisor", .help = "Fair share of row locks, advisory locks and cursors: 1/N kept for other sessions (0 disables)", .default = 4, .min = 0, .max = 64 },
};

fn libPath(base: []const u8, suffix: []const u8, buf: []u8) ![]const u8 {
    if (base.len + suffix.len > buf.len) return error.BufferTooSmall;
    @memcpy(buf[0..base.len], base);
    @memcpy(buf[base.len..][0..suffix.len], suffix);
    return buf[0 .. base.len + suffix.len];
}

pub fn build(ctx: *sig_build.Build_Context) !void {
    const target_os = if (ctx.target.os_len != 0) ctx.target.os[0..ctx.target.os_len] else @tagName(builtin.os.tag);
    if ((std.mem.eql(u8,target_os,"linux") or std.mem.eql(u8,target_os,"windows")) and ctx.options.getValue("link-libc") == null)
        try ctx.options.put("link-libc","false");
    const zpm = ctx.getDependency("zpm") orelse return error.BufferTooSmall;
    var runtime_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const runtime_path = try libPath(ctx.sig_lib_dir[0..ctx.sig_lib_dir_len], "/sig/sig.sig", &runtime_buf);
    var sql_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const sql_path = try zpm.modulePath("src/core/sql.sig", &sql_buf);
    // zpm's sql reads its normalization tables through zpm's unicode module
    // (one module owns them), so the sql module must be given that import.
    var unicode_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const unicode_path = try zpm.modulePath("src/core/unicode/unicode.sig", &unicode_buf);
    _ = try ctx.addModule("unicode", unicode_path);
    const sql_module = try ctx.addModule("sql", sql_path);
    try ctx.addImport(sql_module, "unicode", unicode_path);
    var pg_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    var mysql_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    var tds_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    var tcp_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    var store_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const pg_path = try zpm.modulePath("src/db/postgres.sig", &pg_buf);
    const mysql_path = try zpm.modulePath("src/db/mysql.sig", &mysql_buf);
    const tds_path = try zpm.modulePath("src/db/tds.sig", &tds_buf);
    const tcp_path = try zpm.modulePath("src/platform/tcp_server.sig", &tcp_buf);
    const store_path = try zpm.modulePath("src/db/store.sig", &store_buf);
    var registry_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const registry_path = try zpm.modulePath("src/db/database_registry.sig", &registry_buf);
    var scram_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const scram_path = try zpm.modulePath("src/db/scram.sig", &scram_buf);
    _ = try ctx.addModule("scram", scram_path);
    var durable_log_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const durable_log_path = try zpm.modulePath("src/db/durable_log.sig", &durable_log_buf);
    _ = try ctx.addModule("durable_log", durable_log_path);
    var snapshot_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const snapshot_path = try zpm.modulePath("src/db/snapshot_envelope.sig", &snapshot_buf);
    var manifest_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const manifest_path = try zpm.modulePath("src/db/checkpoint_manifest.sig", &manifest_buf);
    var db_file_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const db_file_path = try zpm.modulePath("src/platform/db_file.sig", &db_file_buf);
    _ = try ctx.addModule("db_file", db_file_path);
    var entropy_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const entropy_path = try zpm.modulePath("src/platform/entropy.sig", &entropy_buf);
    _ = try ctx.addModule("entropy", entropy_path);
    var stream_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const stream_path = try zpm.modulePath("src/db/stream_server.sig", &stream_buf);
    _ = try ctx.addModule("stream_server", stream_path);
    var wall_clock_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const wall_clock_path = try zpm.modulePath("src/platform/wall_clock.sig", &wall_clock_buf);
    _ = try ctx.addModule("wall_clock", wall_clock_path);
    // Service lifecycle: signals, Windows service control, systemd
    // readiness, and the TCP client of `ramsql --health`.
    var lifecycle_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const lifecycle_path = try zpm.modulePath("src/platform/process_lifecycle.sig", &lifecycle_buf);
    _ = try ctx.addModule("process_lifecycle", lifecycle_path);
    var tcp_client_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const tcp_client_path = try zpm.modulePath("src/platform/tcp_client.sig", &tcp_client_buf);
    var pg_types_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const pg_types_path = try zpm.modulePath("src/db/pg_types.sig", &pg_types_buf);
    var pages_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const pages_path = try zpm.modulePath("src/platform/page_region.sig", &pages_buf);
    _ = try ctx.addModule("page_region", pages_path);
    var workers_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const workers_path = try zpm.modulePath("src/platform/worker_thread.sig", &workers_buf);
    _ = try ctx.addModule("worker_thread", workers_path);
    var lanes_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const lanes_path = try zpm.modulePath("src/platform/lane_pool.sig", &lanes_buf);
    const lanes_module = try ctx.addModule("lane_pool", lanes_path);
    try ctx.addImport(lanes_module, "worker_thread", workers_path);
    var resource_facts_buf:[sig_build.PATH_BUF_SIZE]u8=undefined;
    var resource_budget_buf:[sig_build.PATH_BUF_SIZE]u8=undefined;
    var machine_resources_buf:[sig_build.PATH_BUF_SIZE]u8=undefined;
    var budgeted_region_buf:[sig_build.PATH_BUF_SIZE]u8=undefined;
    const resource_facts_path=try zpm.modulePath("src/core/resource_observation.sig",&resource_facts_buf);
    const resource_budget_path=try zpm.modulePath("src/core/resource_budget.sig",&resource_budget_buf);
    const machine_resources_path=try zpm.modulePath("src/platform/machine_resources.sig",&machine_resources_buf);
    const budgeted_region_path=try zpm.modulePath("src/platform/budgeted_region.sig",&budgeted_region_buf);
    _=try ctx.addModule("resource_observation",resource_facts_path);
    _=try ctx.addModule("resource_budget",resource_budget_path);
    const machine_module=try ctx.addModule("machine_resources",machine_resources_path);
    try ctx.addImport(machine_module,"resource_observation",resource_facts_path);
    try ctx.addImport(machine_module,"resource_budget",resource_budget_path);
    const region_module=try ctx.addModule("budgeted_region",budgeted_region_path);
    try ctx.addImport(region_module,"page_region",pages_path);
    try ctx.addImport(region_module,"resource_budget",resource_budget_path);
    const tcp_client_module = try ctx.addModule("tcp_client", tcp_client_path);
    try ctx.addImport(tcp_client_module, "tcp_server", tcp_path);
    const pg_module = try ctx.addModule("postgres", pg_path);
    try ctx.addImport(pg_module, "scram", scram_path);
    try ctx.addImport(pg_module, "sql", sql_path);
    // MySQL and TDS password logins verify against SCRAM verifiers.
    const mysql_module = try ctx.addModule("mysql", mysql_path);
    try ctx.addImport(mysql_module, "scram", scram_path);
    const tds_module = try ctx.addModule("tds", tds_path);
    try ctx.addImport(tds_module, "scram", scram_path);
    const client_ceiling = ctx.option(usize, "hosted-client-ceiling", "Experimental hosted PostgreSQL client ceiling (60 or 128)") orelse 60;
    const clients = ctx.option(usize, "clients", "Default runtime connection budget (bounded by the compiled ceiling)") orelse 16;
    const rows = ctx.option(usize, "rows", "Rows per table") orelse 4096;
    // Table banks (ZPM Config.external_banks + external_schema): a table's
    // definition and storage are taken from runtime regions when it is
    // created, so the slot count and the column limit cost about 1 KB of
    // inline state per slot instead of a reservation per slot.
    const table_banks = ctx.option(bool, "table-banks", "Table storage and definitions from runtime regions sized at startup (--table-memory, --schema-memory); false keeps the former per-slot storage") orelse true;
    const tables = ctx.option(usize, "tables", "Table slots: tables, views, partitions and temporary relations together (table banks: 1..65536, otherwise 1..255)") orelse if (table_banks) @as(usize, 4096) else 8;
    const columns = ctx.option(usize, "columns", "Stored columns per table (table banks: 1..1600, otherwise 1..255)") orelse if (table_banks) @as(usize, 1600) else 8;
    const projection_columns = ctx.option(usize, "projection-columns", "Maximum SELECT result columns (up to 1664)") orelse 1664;
    const result_rows = ctx.option(usize, "result-rows", "Rows per result batch; materialized queries remain bounded") orelse 8192;
    const row_locks = ctx.option(usize, "row-locks", "Shared row-lock entries (explicit FOR UPDATE/SHARE and foreign-key checks)") orelse 16384;
    const predicates = ctx.option(usize, "predicates", "Leaf predicates one compact-scan filter holds (WHERE takes any number; longer conditions use general evaluation)") orelse 8;
    const expr_nodes = ctx.option(usize, "expr-nodes", "Expression nodes per statement (multi-row VALUES, IN lists, the expressions of every query block)") orelse 65534;
    const relations = ctx.option(usize, "relations", "FROM items per query block") orelse 16;
    const text_bytes = ctx.option(usize, "text-bytes", "Bytes per text value") orelse 128;
    const transaction_bytes = ctx.option(usize, "transaction-bytes", "Minimum change-record encode and recovery buffer bytes (runtime --transaction-bytes)") orelse 1048576;
    const tx_writes = ctx.option(usize, "tx-writes", "Default write-set entries per transaction (runtime --tx-writes; large-object replay overlay)") orelse 4096;
    const versions = ctx.option(usize, "versions", "Row-version slots per table (must exceed rows)") orelse (rows * 2);
    const timezones = ctx.option(usize, "timezones", "Cached named time zones (16 KiB each)") orelse 8;
    const work_rows = ctx.option(usize, "work-rows", "Query workspace rows for sorts, groups, joins and CTEs (2 x 8 cells each)") orelse rows;
    const summary_groups = ctx.option(usize, "summary-groups", "Optional exact committed groups per supported column (0 disables group synopses; SQL falls back beyond budget)") orelse 256;
    const fact_summaries = ctx.option(usize, "fact-summaries", "Most exact fact-table summaries (runtime --fact-summaries, 0 compiles the feature out); each is a 44 MiB pair in a runtime region, charged to the memory budget when first built") orelse 32;
    const compact_integral_scans = ctx.option(bool, "compact-integral-scans", "Maintain caller-backed committed integer columns for analytical scans") orelse true;
    // Typed rows (sized by each table's schema) need integral version banks;
    // table banks keep every table typed, since dense rows would take the
    // compiled column width per row version.
    const integral_version_banks = ctx.option(bool, "integral-version-banks", "Per-table integral version storage (typed rows; required by -Dtable-banks)") orelse table_banks;
    const key_columns = ctx.option(usize, "key-columns", "Key and INCLUDE columns of one index or constraint (PostgreSQL's INDEX_MAX_KEYS is 32)") orelse if (table_banks) @min(columns, 32) else columns;
    const view_dependencies = ctx.option(usize, "view-dependencies", "Relations one view or materialized view reads") orelse if (table_banks) @min(tables, 256) else tables;
    if (table_banks and !integral_version_banks) return error.BufferTooSmall;
    if (key_columns == 0 or key_columns > columns or view_dependencies == 0 or view_dependencies > tables) return error.BufferTooSmall;
    const compact_version_stamps = ctx.option(bool, "compact-version-stamps", "Use opt-in 32-byte external MVCC version headers") orelse false;
    // TEST BUILDS ONLY: PostgreSQL's regression library functions (LANGUAGE
    // C AS '.../regress.so') as ZPM's pure-Sig helpers, for the
    // postgres_compatibility gate (tools/regress/run_regress.py). Never in a
    // release build: without it LANGUAGE C is refused (58P01) as always.
    const regress_helpers = ctx.option(bool, "regress-helpers", "TEST BUILDS ONLY: run PostgreSQL's regression-suite C helpers (regress.so) as pure-Sig code") orelse false;
    if ((client_ceiling != 60 and client_ceiling != 128) or clients == 0 or clients > client_ceiling or rows == 0 or tables == 0 or text_bytes == 0 or text_bytes > 65535 or transaction_bytes < 65540 or tx_writes == 0 or versions <= rows or timezones == 0 or timezones > 256 or work_rows == 0) return error.BufferTooSmall;
    if (tables > (if (table_banks) @as(usize, 65536) else 255) or columns > (if (table_banks) @as(usize, 1600) else 255)) return error.BufferTooSmall;
    if (columns == 0 or projection_columns < columns or projection_columns > 1664 or result_rows == 0 or row_locks == 0 or predicates == 0 or expr_nodes == 0 or expr_nodes > 65535 or relations == 0 or row_locks > 65535) return error.BufferTooSmall;
    var capacity_buf: [8192]u8 = undefined;
    var capacity_len: usize = 0;
    inline for (sql_options) |item| {
        const derived: usize = if (comptime std.mem.eql(u8, item.field, "sequences")) @min(255, @max(64, 2 * tables))
            else if (comptime std.mem.eql(u8, item.field, "copy_line_bytes")) @max(8192, @min(65536, columns * (2 * text_bytes + 8) + 64))
            else if (comptime std.mem.eql(u8, item.field, "notify_payload_bytes")) @min(8000, @max(256, text_bytes))
            else item.default;
        const value = ctx.option(usize, item.name, item.help) orelse derived;
        if (value < item.min or value > item.max) return error.BufferTooSmall;
        const line = try std.fmt.bufPrint(capacity_buf[capacity_len..], "pub const {s}={d};", .{ item.field, value });
        capacity_len += line.len;
    }
    var profile_buf: [16384]u8 = undefined;
    const profile = try std.fmt.bufPrint(&profile_buf, "pub const clients={d}; pub const client_ceiling={d}; pub const rows={d}; pub const tables={d}; pub const text_bytes={d}; pub const transaction_bytes={d}; pub const tx_writes={d}; pub const versions={d}; pub const transactions={d}; pub const timezones={d}; pub const work_rows={d}; pub const summary_groups={d}; pub const compact_integral_scans={s};\n", .{ clients, client_ceiling, rows, tables, text_bytes, transaction_bytes, tx_writes, versions, client_ceiling + 2, timezones, work_rows, summary_groups, if(compact_integral_scans) "true" else "false" });
    var extra_buf: [768]u8 = undefined;
    const extra = try std.fmt.bufPrint(&extra_buf, "pub const columns={d}; pub const projection_columns={d}; pub const result_rows={d}; pub const row_locks={d}; pub const predicates={d}; pub const expr_nodes={d}; pub const relations={d}; pub const integral_version_banks={s}; pub const compact_version_stamps={s}; pub const fact_summaries={d}; pub const table_banks={s}; pub const key_columns={d}; pub const view_dependencies={d}; pub const regress_helpers={s};\n", .{ columns, projection_columns, result_rows, row_locks, predicates, expr_nodes, relations, if (integral_version_banks) "true" else "false", if (compact_version_stamps) "true" else "false", fact_summaries, if (table_banks) "true" else "false", key_columns, view_dependencies, if (regress_helpers) "true" else "false" });
    @memcpy(profile_buf[profile.len..][0..extra.len], extra);
    @memcpy(profile_buf[profile.len + extra.len ..][0..capacity_len], capacity_buf[0..capacity_len]);
    const full_profile = profile_buf[0 .. profile.len + extra.len + capacity_len];
    var profile_path_buf: [256]u8 = undefined;
    const profile_path = try std.fmt.bufPrint(&profile_path_buf, ".sig-cache/profile-{x}.sig", .{std.hash.Wyhash.hash(0, full_profile)});
    try sig_build.sig_io.Dir.cwd().createDirPath(.{}, ".sig-cache");
    const profile_file = try sig_build.sig_io.Dir.cwd().createFile(.{}, profile_path, .{});
    try profile_file.writeStreamingAll(.{}, full_profile);
    profile_file.close(.{});
    _ = try ctx.addModule("profile", profile_path);
    const lib = try ctx.addModule("ramsql", "src/root.sig");
    try ctx.addImport(lib, "sql", sql_path);
    var tls_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const tls_path = try zpm.modulePath("src/core/crypto/tls/stream.sig", &tls_buf);
    const tls_module = try ctx.addModule("postgres_tls_stream", tls_path);
    try ctx.addImport(tls_module, "entropy", entropy_path);
    const tls_modules = .{
        .{ "sha256", "src/core/sha256.sig" }, .{ "sig_mem", "src/core/sig_mem.sig" },
        .{ "sig_testing", "src/core/sig_testing.sig" }, .{ "hmac", "src/core/crypto/hmac.sig" },
        .{ "hkdf", "src/core/crypto/hkdf.sig" }, .{ "aes", "src/core/crypto/aes.sig" },
        .{ "gcm", "src/core/crypto/gcm.sig" }, .{ "chacha20poly1305", "src/core/crypto/chacha20poly1305.sig" },
        .{ "x25519", "src/core/crypto/x25519.sig" }, .{ "tls13_keys", "src/core/crypto/tls13_keys.sig" },
    };
    var tls_handles: [tls_modules.len]@TypeOf(tls_module) = undefined;
    var tls_paths: [tls_modules.len][sig_build.PATH_BUF_SIZE]u8 = undefined;
    inline for (tls_modules, 0..) |module, index| {
        const path = try zpm.modulePath(module[1], &tls_paths[index]);
        tls_handles[index] = try ctx.addModule(module[0], path);
        try ctx.addImport(tls_module, module[0], path);
    }
    // Named imports used by individual crypto modules in the TLS root.
    const tls_edges = .{
        .{0, "sig_mem", 1}, .{0, "sig_testing", 2}, .{3, "sha256", 0},
        .{4, "hmac", 3}, .{6, "aes", 5}, .{9, "sha256", 0}, .{9, "hkdf", 4}, .{9, "hmac", 3},
    };
    inline for (tls_edges) |edge| {
        try ctx.addImport(tls_handles[edge[0]], edge[1], try zpm.modulePath(tls_modules[edge[2]][1], &tls_paths[edge[2]]));
    }
    const app = try ctx.addCompileStep(.{
        .source_path = "src/main.sig",
        .output_name = "ramsql",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        // Icon and version block in ramsql.exe (src/windows/ramsql.rc).
        .win32_resource = if (std.mem.eql(u8, target_os, "windows")) "src/windows/ramsql.rc" else "",
        .optimize = ctx.optimize,
        .target = if (ctx.target.arch_len > 0) &ctx.target else null,
        .imports = &.{
            importEntry("ramsql", "src/root.sig"),
            importEntry("sig", runtime_path),
            importEntry("sql", sql_path),
            importEntry("postgres", pg_path),
            importEntry("postgres_tls_stream", tls_path),
            importEntry("mysql", mysql_path),
            importEntry("tds", tds_path),
            importEntry("tcp_server", tcp_path),
            importEntry("tcp_client", tcp_client_path),
            importEntry("process_lifecycle", lifecycle_path),
            importEntry("db_store", store_path),
            importEntry("database_registry", registry_path),
            importEntry("scram", scram_path),
            importEntry("durable_log", durable_log_path),
            importEntry("db_file", db_file_path),
            importEntry("snapshot_envelope", snapshot_path),
            importEntry("checkpoint_manifest", manifest_path),
            importEntry("entropy", entropy_path),
            importEntry("wall_clock", wall_clock_path),
            importEntry("profile", profile_path),
            importEntry("page_region", pages_path),
            importEntry("worker_thread", workers_path),
            importEntry("lane_pool", lanes_path),
            importEntry("machine_resources",machine_resources_path),
            importEntry("resource_budget",resource_budget_path),
            importEntry("budgeted_region",budgeted_region_path),
        },
        .compiler_path = "",
    });
    const install = try ctx.addStep("install", "Build RAMSQL CLI", &noop);
    try ctx.addDependency(install, app);
    const run = try ctx.addStep("run", "ramsql", &runBinary);
    try ctx.addDependency(run, app);

    // Compile executable contracts so success requires assertions to execute.
    var contract_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const engine = try ctx.addCompileStep(.{
        .source_path = try zpm.modulePath("tests/test_sql.sig", &contract_buf),
        .output_name = "contract-sql",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = null,
        .imports = &.{importEntry("sql", sql_path)},
        .compiler_path = "",
    });
    const test_step = try ctx.addStep("test", "Run engine and public API contracts", &noop);
    // Eight groups balanced by compile memory (it tracks compile time): a macOS
    // runner compiles them one at a time and has 45 minutes for a group.
    // The runtime job runs the checkpoint fixture alongside its crash tests.
    var test_shards: [8]sig_build.Step_Handle = undefined;
    inline for (.{"test-contracts-1", "test-contracts-2", "test-contracts-3", "test-contracts-4", "test-contracts-5", "test-contracts-6", "test-contracts-7", "test-contracts-8"}, 0..) |name, index| {
        test_shards[index] = try ctx.addStep(name, "Run one native contract shard", &noop);
        try ctx.addDependency(test_step, test_shards[index]);
    }
    const test_engine = try ctx.addStep("test-engine", "contract-sql", &runBinary);
    try ctx.addDependency(test_engine, engine);
    try ctx.addDependency(test_shards[2], test_engine);
    const persistence_module = try ctx.addModule("persistence", "src/persistence.sig");
    try ctx.addImport(persistence_module, "db_file", db_file_path);
    try ctx.addImport(persistence_module, "durable_log", durable_log_path);
    try ctx.addImport(persistence_module, "db_store", store_path);
    try ctx.addImport(persistence_module, "snapshot_envelope", snapshot_path);
    try ctx.addImport(persistence_module, "checkpoint_manifest", manifest_path);
    const checkpoint_test = try ctx.addCompileStep(.{
        .source_path = "tests/checkpoint_startup.sig",
        .output_name = "contract-checkpoint-startup",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = if (ctx.target.arch_len > 0) &ctx.target else null,
        .imports = &.{
            importEntry("sql", sql_path), importEntry("db_store", store_path), importEntry("sig", runtime_path),
            importEntry("db_file", db_file_path), importEntry("durable_log", durable_log_path),
            importEntry("snapshot_envelope", snapshot_path), importEntry("checkpoint_manifest", manifest_path),
            importEntry("persistence", "src/persistence.sig"),
        },
        .compiler_path = "",
    });
    const test_checkpoint = try ctx.addStep("test-checkpoint-startup", "contract-checkpoint-startup", &runBinary);
    try ctx.addDependency(test_checkpoint, checkpoint_test);
    try ctx.addDependency(test_step, test_checkpoint);
    const backup_module = try ctx.addModule("backup", "src/backup.sig");
    try ctx.addImport(backup_module, "db_file", db_file_path);
    const backup_test = try ctx.addCompileStep(.{
        .source_path = "tests/backup.sig",
        .output_name = "contract-backup",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = null,
        .imports = &.{ importEntry("sql", sql_path), importEntry("db_store", store_path), importEntry("db_file", db_file_path), importEntry("durable_log", durable_log_path), importEntry("persistence", "src/persistence.sig"), importEntry("backup", "src/backup.sig") },
        .compiler_path = "",
    });
    const test_backup = try ctx.addStep("test-backup", "contract-backup", &runBinary);
    try ctx.addDependency(test_backup, backup_test);
    try ctx.addDependency(test_shards[1], test_backup);
    const catalog_module = try ctx.addModule("database_catalog", "src/database_catalog.sig");
    try ctx.addImport(catalog_module, "db_file", db_file_path);
    try ctx.addImport(catalog_module, "durable_log", durable_log_path);
    const catalog_test = try ctx.addCompileStep(.{
        .source_path = "tests/database_catalog.sig",
        .output_name = "contract-database-catalog",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = null,
        .imports = &.{ importEntry("db_file", db_file_path), importEntry("durable_log", durable_log_path), importEntry("database_catalog", "src/database_catalog.sig") },
        .compiler_path = "",
    });
    const test_catalog = try ctx.addStep("test-database-catalog", "contract-database-catalog", &runBinary);
    try ctx.addDependency(test_catalog, catalog_test);
    try ctx.addDependency(test_shards[1], test_catalog);
    const persistence_test = try ctx.addCompileStep(.{
        .source_path = "tests/persistence.sig",
        .output_name = "contract-persistence",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = null,
        .imports = &.{ importEntry("sql", sql_path), importEntry("db_store", store_path), importEntry("db_file", db_file_path), importEntry("durable_log", durable_log_path), importEntry("persistence", "src/persistence.sig") },
        .compiler_path = "",
    });
    const test_persistence = try ctx.addStep("test-persistence", "contract-persistence", &runBinary);
    try ctx.addDependency(test_persistence, persistence_test);
    try ctx.addDependency(test_shards[1], test_persistence);
    const api = try ctx.addCompileStep(.{
        .source_path = "tests/api.sig",
        .output_name = "contract-ramsql",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = null,
        .imports = &.{importEntry("ramsql", "src/root.sig")},
        .compiler_path = "",
    });
    const test_api = try ctx.addStep("test-api", "contract-ramsql", &runBinary);
    try ctx.addDependency(test_api, api);
    try ctx.addDependency(test_shards[1], test_api);
    const bench = try ctx.addCompileStep(.{
        .source_path = "src/benchmark.sig",
        .output_name = "ramsql-bench",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
        .optimize = ctx.optimize,
        .target = null,
        .imports = &.{ importEntry("sql", sql_path), importEntry("sig", runtime_path) },
        .compiler_path = "",
    });
    const review_bench = try ctx.addCompileStep(.{
        .source_path = "src/review_benchmark.sig", .output_name = "ramsql-review-bench",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len], .optimize = ctx.optimize,
        .target = null, .imports = &.{ importEntry("sql", sql_path), importEntry("sig", runtime_path), importEntry("page_region", pages_path), importEntry("profile", profile_path) }, .compiler_path = "",
    });
    const review_step = try ctx.addStep("benchmark-review", "ramsql-review-bench", &runBinary);
    try ctx.addDependency(review_step, review_bench);
    _ = try ctx.addCompileStep(.{
        .source_path = "src/production_benchmark.sig", .output_name = "ramsql-production-bench",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len], .optimize = ctx.optimize,
        .target = null, .imports = &.{ importEntry("sql", sql_path), importEntry("sig", runtime_path), importEntry("page_region", pages_path), importEntry("db_file", db_file_path), importEntry("profile", profile_path) }, .compiler_path = "",
    });
    const benchmark = try ctx.addStep("benchmark", "ramsql-bench", &runBinary);
    try ctx.addDependency(benchmark, bench);
    const read_profile=try ctx.addCompileStep(.{
        .source_path="src/read_profile.sig",.output_name="ramsql-read-profile",
        .cache_dir=ctx.cache_dir[0..ctx.cache_dir_len],.optimize=ctx.optimize,.target=null,
        .imports=&.{importEntry("sql",sql_path),importEntry("sig",runtime_path),importEntry("page_region",pages_path),importEntry("profile",profile_path)},.compiler_path="",
    });
    const profile_reads=try ctx.addStep("profile-reads","ramsql-read-profile",&runBinary);
    try ctx.addDependency(profile_reads,read_profile);
    // Analytics proof tools (docs/ANALYTICS_PROOF.md): oracle kernels over
    // the narrow committed columns, and the machine's streaming read bound.
    _ = try ctx.addCompileStep(.{
        .source_path = "src/scan_oracle.sig", .output_name = "ramsql-scan-oracle",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len], .optimize = ctx.optimize, .target = null,
        .imports = &.{ importEntry("sql", sql_path), importEntry("sig", runtime_path), importEntry("page_region", pages_path), importEntry("profile", profile_path), importEntry("postgres", pg_path) }, .compiler_path = "",
    });
    _ = try ctx.addCompileStep(.{
        .source_path = "tools/cacheproof_probe.sig", .output_name = "ramsql-cacheproof-probe",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len], .optimize = ctx.optimize, .target = null,
        .imports = &.{ importEntry("sql", sql_path), importEntry("sig", runtime_path), importEntry("page_region", pages_path), importEntry("profile", profile_path) }, .compiler_path = "",
    });
    _ = try ctx.addCompileStep(.{
        .source_path = "src/scan_bandwidth.sig", .output_name = "ramsql-scan-bandwidth",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len], .optimize = ctx.optimize, .target = null,
        .imports = &.{ importEntry("sig", runtime_path), importEntry("page_region", pages_path), importEntry("worker_thread", workers_path) }, .compiler_path = "",
    });
    // dbMeter BI load generator over zpm's PostgreSQL frontend (no Python
    // client in the measuring loop): `ramsql-dbmeter-load --bi DIR ...`.
    var pg_client_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    const pg_client_path = try zpm.modulePath("src/db/pg_client.sig", &pg_client_buf);
    _ = try ctx.addCompileStep(.{
        .source_path = "tools/dbmeter_load.sig", .output_name = "ramsql-dbmeter-load",
        .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len], .optimize = ctx.optimize, .target = null,
        .imports = &.{importEntry("pg_client", pg_client_path)}, .compiler_path = "",
    });
    var test_buf: [sig_build.PATH_BUF_SIZE]u8 = undefined;
    inline for (.{
        .{ "sql_stream_group", "sql_dml", "sql_types", "sql_runtime_workspace", "sql_numeric_functions", "scram", "tcp_server", "durable_log", "db_file", "entropy", "db_stream", "wall_clock" },
        .{ "sql_conditional_ddl", "sql_compact_scan", "sql_rollup" },
        .{ "sql_expr", "postgres", "sql_summary" },
        .{ "pg_stream", "sql_window_offsets", "mysql", "tds" },
        .{ "sql_stream_join", "pg_copy", "sql_window_ranking", "sql_ordered_probes" },
        .{ "sql_storage", "sql_change_log", "sql_integer_topk", "sql_index", "sql_mvcc" },
        .{ "sql_named_windows", "sql_catalog", "sql_layout_order", "sql_aggregate_demand", "sql_dense_group", "sql_window_values" },
        .{ "sql_query", "sql_square_root", "sql_json_operators", "db_store", "sql_planner_demand" },
    }, 0..) |contracts, shard_index| {
        inline for (contracts) |name| {
            const path = try zpm.modulePath("tests/test_" ++ name ++ ".sig", &test_buf);
            const compiled = try ctx.addCompileStep(.{
                .source_path = path,
                .output_name = "contract-" ++ name,
                .cache_dir = ctx.cache_dir[0..ctx.cache_dir_len],
                .optimize = ctx.optimize,
                .target = null,
                .imports = &.{ importEntry("sql", sql_path), importEntry("postgres", pg_path), importEntry("mysql", mysql_path), importEntry("tds", tds_path), importEntry("db_store", store_path), importEntry("scram", scram_path), importEntry("durable_log", durable_log_path), importEntry("db_file", db_file_path), importEntry("entropy", entropy_path), importEntry("stream_server", stream_path), importEntry("profile", profile_path), importEntry("tcp_server", tcp_path), importEntry("wall_clock", wall_clock_path), importEntry("pg_types", pg_types_path) },
                .compiler_path = "",
            });
            const contract = try ctx.addStep("test-" ++ name, "contract-" ++ name, &runBinary);
            try ctx.addDependency(contract, compiled);
            try ctx.addDependency(test_shards[shard_index], contract);
        }
    }
}
