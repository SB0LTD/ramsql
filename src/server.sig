//! Product policy, bounded reactors and shared-store read scheduling.
//!
//! One shared READ COMMITTED store serves every client; there are no
//! per-client database copies. A statement that waits for a lock parks its
//! client (Reply.blocked: nothing consumed): the client is not re-dispatched
//! until the store's wake epoch changes, one of its timers (deadlock check,
//! lock_timeout, statement_timeout) is due, or a cancel request arrives.
//! Woken clients run in wait-start order. The idle timeout is suspended
//! while a client is parked, but its socket is still read, so a disconnect
//! aborts its transaction and releases its locks. A COPY FROM row parked on
//! a key wait is already owned by the store: the reply consumes the input
//! through that row, the rest stays buffered (read gating is the
//! backpressure) and the woken client is dispatched even with no new input
//! so the parked row is re-checked first. PostgreSQL cancel keys:
//! pid = slot index + 1 with a 32-bit secret from the entropy source,
//! compared in constant time; unknown keys are ignored silently.
const sig = @import("sig");
const std = @import("std");
const profile = @import("profile");
const scram = @import("scram");
const entropy = @import("entropy");
const Persistence = @import("persistence.sig").Persistence(Raw, Store);
const sql = @import("sql");
const tcp = @import("tcp_server");
/// --listen-addresses parsing (operations gate, network deployment).
pub const listening = @import("listen_addresses.sig");
const pg = @import("postgres");
const mysql = @import("mysql");
const tds = @import("tds");
const stores = @import("db_store");
const wall_clock = @import("wall_clock");
const timezones = @import("timezones.sig");
const pages = @import("page_region");
const threads = @import("worker_thread");
const lane_pool = @import("lane_pool");
const resource_budget = @import("resource_budget");
const owned_pages = @import("budgeted_region");
const machine_capacity = @import("capacity.sig");
const database_registry = @import("database_registry");
const database_catalog = @import("database_catalog.sig");
const disk = @import("db_file");
const postgres_tls = @import("postgres_tls.sig");
/// Per-OS calls outside ZPM (sleep, peer address, path spelling).
const host = @import("platform/host.sig");
const monitor = @import("monitor.sig");
const lifecycle = @import("lifecycle.sig");

pub const Protocol = enum { postgres, mysql, mssql };
pub const table_capacity = profile.tables;
/// Table banks (-Dtable-banks, ZPM Config.external_banks + external_schema):
/// each database binds a table-storage region (--table-memory) and a schema
/// region (--schema-memory) at startup; tables take their storage and
/// definitions from them when created and return them when dropped.
pub const table_banks = profile.table_banks;
/// Tables the default --table-memory holds at --rows rows each: the slot
/// count of the former default build, whose storage was reserved per slot.
pub const default_bank_tables: usize = 8;
/// Index runs of at least this many words (4 MiB: one index of a table of
/// about 120,000 rows) take memory of their own when an index needs them
/// and are not part of the planned table arena (BankPolicy.page_words).
pub const bank_page_words: usize = 4 * 1024 * 1024 / 8;
pub const default_initial_rows: usize = 16;
/// Columns per table slot the default --schema-memory holds on average.
pub const default_schema_columns: usize = 16;
pub const Options = struct {
    protocol: Protocol = .postgres,
    postgres_compat: stores.PostgresVersion = .pg18,
    port: ?u16 = null,
    mysql_port: ?u16 = null,
    mssql_port: ?u16 = null,
    max_clients: usize = profile.clients,
    /// Reactors and concurrent simple readers; mutations remain exclusive.
    /// Zero selects the native CPU and memory plan.
    workers: usize = 0,
    memory: bool = false,
    data: []const u8 = "ramsql.wal",
    checkpoint_stem: ?[]const u8 = null,
    checkpoint_id: ?[16]u8 = null,
    checkpoint_every: u64 = 0,
    /// Generations kept at or below the selected one (it included) when
    /// superseded ones are retired; 0 keeps every file.
    checkpoint_keep: usize = 2,
    /// Images of at most this many row slots are written in the rotation's
    /// own writer turn; larger ones on the checkpoint worker, between
    /// writers' turns (0: always on the worker).
    checkpoint_inline_rows: u64 = default_checkpoint_inline_rows,
    /// Durable startup creates a missing `data` file only when set; otherwise
    /// a missing file is DataFileMissing before any listener opens.
    create_data: bool = false,
    database_cluster: bool = false,
    insecure_local: bool = false,
    auth_user: ?[]const u8 = null,
    auth_verifier_file: ?[]const u8 = null,
    auth_credentials_file: ?[]const u8 = null,
    auth_catalog_role: bool = false,
    tls_certificate_file: ?[]const u8 = null,
    tls_key_file: ?[]const u8 = null,
    /// Listener addresses of every protocol (--listen-addresses); loopback
    /// by default. Non-loopback addresses need authentication.
    listen_addresses: listening.List = .default,
    /// A connection that has not completed its login (PostgreSQL startup
    /// and authentication, the MySQL handshake, TDS LOGIN7) this long after
    /// it was admitted is closed, even if it keeps sending bytes.
    authentication_timeout_ms: u32 = 10000,
    idle_ms: u32 = 30000,
    /// Upper bound of a reactor's spin-before-sleep window in microseconds
    /// (Reactor.wait); zero always blocks in the socket wait.
    reactor_spin_us: u32 = default_reactor_spin_us,
    /// Print each reactor's socket/request counters (one JSON line on
    /// stderr) whenever it becomes idle (diagnostics and contracts).
    reactor_stats: bool = false,
    /// Print the primary database's table storage and schema memory in
    /// use (one JSON line on stderr) whenever a reactor becomes idle.
    storage_stats: bool = false,
    /// Linux placement within an existing one-CPU-per-worker mask.
    reactor_cpu_locality: bool = false,
    /// Linux: reactor threads run SCHED_IDLE (ZPM worker_affinity
    /// idlePriorityCurrent). Their CPU then counts as idle when the kernel
    /// places a woken thread, so a local client a reactor answers is woken
    /// on that CPU rather than on another idle one (on a 4-vCPU cloud VM a
    /// 1-client pk round trip goes ~25 -> ~14 us). Any normal-priority work
    /// on the CPU runs first, and the reactors cannot return to normal
    /// priority without CAP_SYS_NICE: opt-in, for dedicated hosts.
    reactor_idle_priority: bool = false,
    /// Linux: back large fully charged regions (the store) with transparent
    /// huge pages (ZPM page_region, MADV_HUGEPAGE). False keeps 4 KiB pages.
    huge_pages: bool = true,
    /// Execution checkpoints per statement; zero disables the work limit.
    max_query_work: u64 = 0,
    /// Caller-selected budget for shared PostgreSQL read results.
    read_cache_bytes: usize = 0,
    table_map_fd: ?i32 = null,
    /// Table banks with a shared table map: bytes of the map's row section,
    /// where typed rows live so the kernel reader can see them (default:
    /// three times the banks: typed rows outweigh the row directory and
    /// version headers, and a growing table holds its old and new block).
    table_map_row_bytes: ?usize = null,
    flow_map_fd: ?i32 = null,
    /// Zero disables PostgreSQL prepared transactions. A positive limit
    /// reserves at least one ordinary transaction slot for other work.
    max_prepared_transactions: usize = 0,
    /// Runtime storage budget, independent of result/query workspace sizes.
    storage_rows: usize = profile.rows,
    large_object_pages: usize = 0,
    storage_versions: ?usize = null,
    /// One entry per table slot (table banks: at most one per slot; each
    /// sizes the first table created in that slot, which then grows).
    table_rows: ?[]const usize = null,
    table_versions: ?[]const usize = null,
    table_integral_words: ?[]const usize = null,
    /// Table banks: bytes of each database's table-storage region (row
    /// slots, versions, row and key indexes, index runs; typed rows are
    /// charged separately when a table is created). null: room for
    /// default_bank_tables tables of --rows rows with every index.
    table_memory: ?usize = null,
    /// Table banks: bytes of each database's schema region (catalog
    /// relations and table definitions). null: every table slot with
    /// default_schema_columns columns on average.
    schema_memory: ?usize = null,
    /// Table banks: row slots a new table starts with; it moves to a block
    /// twice as large when full, up to --rows. null: min(64, --rows).
    initial_rows: ?usize = null,
    /// Row storage of table slots: typed rows sized by each table's schema
    /// (default where the build has typed banks), or dense rows of the
    /// compiled width. Null picks the default.
    row_storage: ?RowStorage = null,
    mixed_version_banks: bool = false,
    typed_bank_memory_profile: bool = false,
    packed_hash_load_75: bool = false,
    query_refs: ?usize = null,
    /// Write-set entries of the largest transaction (capacity lane, B12
    /// wave 7); null follows the largest table's versions, so one
    /// transaction can rewrite that table. Every slot keeps min(this,
    /// -Dtx-writes) entries of its own; `bulk_write_sets` shared slices of
    /// this size serve the transactions that outgrow theirs. Carved from
    /// the storage region (Database.bindWriteSets).
    tx_writes: ?usize = null,
    /// Concurrent transactions that can exceed -Dtx-writes; null selects 2.
    bulk_write_sets: ?usize = null,
    /// Shared cursor pool of all sessions (DECLARE, PL/pgSQL FOR loops), in
    /// rows of cursor_row_cells cells (a narrower cursor holds more rows, a
    /// wider one fewer); null selects max(-Dcursor-rows, 2 x --result-rows).
    cursor_rows: ?usize = null,
    /// Change-record encode and recovery buffer bytes; null derives it from
    /// the write sets (storagePlan). Never lower it below a value that wrote
    /// the WAL: recovery needs the largest record.
    transaction_bytes: ?usize = null,
    /// Values longer than -Dtext-bytes (ZPM value heap, B12 wave 7;
    /// CAPACITY.md): the shared heap that stores them, the statement
    /// scratch that builds them and the longest one value. null selects
    /// valuePlan's defaults; a zero heap keeps every value within
    /// -Dtext-bytes (54000 beyond), as builds before the value heap did.
    value_heap_bytes: ?usize = null,
    value_scratch_bytes: ?usize = null,
    max_value_bytes: ?usize = null,
    /// Exact fact summaries readers may build (at most -Dfact-summaries);
    /// null selects the compiled count. Each pair is charged to the memory
    /// budget the first time it is built, not at startup.
    fact_summaries: ?usize = null,
    work_rows: usize = profile.work_rows,
    result_rows: usize = profile.result_rows,
    memory_budget: ?u64 = null,
    // Native SB0: the memory is the process heap Galaxy maps for this
    // process alone (the kernel takes only thread TLS from it), so keep 1 MiB
    // rather than a hosted OS's share.
    os_headroom: ?u64 = if (@import("builtin").os.tag == .sb0) 1024 * 1024 else null,
    /// zoneinfo directory for named time zones (null: UTC, offsets and
    /// POSIX TZ strings only).
    timezone_dir: ?[]const u8 = default_timezone_dir,
};
/// Spin window of a reactor after socket traffic (Reactor.wait).
pub const default_reactor_spin_us: u32 = 200;
pub const max_reactor_spin_us: u32 = 100000;
pub const default_timezone_dir: ?[]const u8 = if (@import("builtin").os.tag == .linux or @import("builtin").os.tag == .macos) "/usr/share/zoneinfo" else null;
// Integer 0/1 BOOLEAN assignment is per session: the ZPM MySQL/TDS sessions
// set Store.Connection.dialect themselves; PostgreSQL keeps the default.
// Every client plus two spare slots can hold a transaction at once.
const config: sql.Config = storageConfig(.{
    .product = "RamSQL " ++ @import("ramsql").version,
    .external_storage = true,
    // Table banks (-Dtable-banks): definitions and table storage come from
    // runtime regions bound per database (bindSchemaMemory,
    // bindBankMemory), sized by --schema-memory and --table-memory.
    .external_schema = profile.table_banks,
    .external_banks = profile.table_banks,
    .key_columns = profile.key_columns,
    .view_dependencies = profile.view_dependencies,
    // TEST BUILDS ONLY (-Dregress-helpers): PostgreSQL's regression-suite C
    // helpers as ZPM's pure-Sig code; false in every release build.
    .regress_helpers = profile.regress_helpers,
    .external_workspace = true,
    .external_results = true,
    // MySQL connections: ZPM's MySQL dialect layer (configureStore binds
    // its memory). PostgreSQL and TDS statements never enter it.
    .mysql_dialect = true,
    .tables = profile.tables,
    .columns = profile.columns,
    .result_rows = profile.result_rows,
    .row_locks = profile.row_locks,
    .predicates = profile.predicates,
    .expr_nodes = profile.expr_nodes,
    .relations = profile.relations,
    .projection_columns = profile.projection_columns,
    // Result storage is sized at 48 cells a row; wider rows take more of it
    // (ZPM sizes result rows by the statement's width).
    .result_width = @min(48, profile.projection_columns),
    .rows_per_table = profile.rows,
    .name_bytes = 63,
    .text_bytes = profile.text_bytes,
    .nulls_first_ascending = false,
    .integer_bits = 32,
    .versions_per_table = profile.versions,
    .tx_writes = profile.tx_writes,
    .transactions = profile.transactions,
    .work_rows = profile.work_rows,
    .summary_groups = profile.summary_groups,
    .fact_summaries = profile.fact_summaries,
    // Runtime region, charged per built slot (bindFactSummaries).
    .external_fact_summaries = true,
    .compact_integral_scans = profile.compact_integral_scans,
    .factorized_aggregates = true,
    .block_presence_filters = true,
    .typed_grouped_aggregates = true,
    .dimension_group_ids = true,
    .dimension_distinct_groups = true,
    // Secondary indexes bind one slot run per index per table in the
    // external storage region (ZPM #118): 4 x pow2(2 x versions) x 4 bytes
    // per table. The storage plan already counts and binds them.
    .external_indexes = profile.table_indexes,
    .table_indexes = profile.table_indexes,
    // ZPM's database-wide session and catalog pools default to test sizes
    // (4 cursors, 8 listening sessions, 8 routines, 32 catalog objects for
    // the whole database). The server serves up to 60 (128) clients at
    // once; the build options (build.sig sql_options, CAPACITY.md) carry
    // the production values (capacity lane, B12 wave 7).
    .cursors = profile.cursors,
    .cursor_rows = profile.cursor_rows,
    .external_cursors = true,
    .prepared_statements = 32,
    // Client messages: one error report or notice and DROP ... CASCADE's
    // `drop cascades to` lines. PostgreSQL lists up to 100 of those (its
    // regression suite: 82 in create_view, lines up to 78 bytes); ZPM's
    // 2048 cut the list after ~60. 8 KiB holds 100 lines of 80 bytes. The
    // cost is the database's four message buffers and each reader's report
    // storage; sessions' notice queues are sized by notice_bytes.
    .message_bytes = 8192,
    .listeners = profile.client_ceiling + 2,
    .notify_queue = profile.notify_queue,
    .notify_pending = profile.notify_pending,
    .advisory_locks = profile.advisory_locks,
    .routines = profile.routines,
    .triggers = profile.triggers,
    .rules = profile.rules,
    .catalog_objects = profile.catalog_objects,
    .external_write_sets = true,
    .subqueries = profile.subqueries,
    .ctes = profile.ctes,
    .expr_depth = profile.expr_depth,
    .schemas = profile.schemas,
    // Every existing schema of a search path is searched (no silent cut).
    .search_path_schemas = profile.schemas + 8,
    .schema_elements = 64,
    .view_qualifiers = 64,
    .table_constraints = profile.table_constraints,
    .constraint_modes = profile.constraint_modes,
    .savepoints = profile.savepoints,
    .sequences = profile.sequences,
    .expansion_bytes = profile.expansion_bytes,
    .copy_line_bytes = profile.copy_line_bytes,
    .casts = profile.casts,
    .routine_bytes = profile.routine_bytes,
    .routine_depth = profile.routine_depth,
    .routine_args = profile.routine_args,
    .routine_variables = profile.routine_variables,
    .nested_statements = profile.nested_statements,
    .object_text_bytes = profile.object_text_bytes,
    .policy_roles = profile.policy_roles,
    .listen_channels = profile.listen_channels,
    .notify_payload_bytes = profile.notify_payload_bytes,
    .share_holders = profile.share_holders,
    // A temporary-schema slot for every transaction slot (RB-14): idle
    // pooled sessions that once used a temporary table never block others.
    .temp_sessions = profile.transactions,
    .temp_relations = profile.temp_relations,
    .json_depth = profile.json_depth,
    .numeric_digits = profile.numeric_digits,
    .jsonpath_nodes = profile.jsonpath_nodes,
    .jsonpath_items = profile.jsonpath_items,
    .list_keys = profile.list_keys,
    .block_aggregates = profile.block_aggregates,
    .windows = profile.windows,
    .window_keys = profile.window_keys,
    .window_key_pool = profile.window_key_pool,
    .block_windows = profile.block_windows,
    .block_window_keys = profile.block_window_keys,
    .pool_reserve_divisor = profile.pool_reserve_divisor,
    .workspace_row_cells = profile.workspace_row_cells,
    .rollup_columns = profile.rollup_columns,
});
comptime {
    // ZPM write sets name a sequence in a byte: past 255 tables, SERIAL and
    // IDENTITY columns share the 255 sequence slots.
    if (profile.sequences < @min(profile.tables, 255)) @compileError("-Dsequences must be at least min(-Dtables, 255) (SERIAL / IDENTITY per table)");
}

fn storageConfig(defaults: sql.Config) sql.Config {
    if (comptime profile.integral_version_banks or profile.compact_version_stamps) {
        var experimental = defaults;
        experimental.split_external_versions = true;
        experimental.integral_external_versions = profile.integral_version_banks;
        experimental.compact_external_version_stamps = profile.compact_version_stamps;
        return experimental;
    }
    return defaults;
}

const Raw = sql.Database(config);
const Store = stores.Store(Raw);
const DB = Store.Connection;
const Zones = timezones.Timezones(Raw.Zone, profile.timezones);
// Caller-owned zone cache (profile.timezones x 16 KiB), filled on demand.
var zones: Zones = .{};

fn refersTo(settings: anytype, bytes: []const u8) bool {
    return settings.zone.kind == .tzif and settings.zone.bytes.ptr == bytes.ptr;
}

/// Zone-cache eviction guard: any open session's settings (current, session,
/// transaction-start, startup and savepoint copies) still referring to it.
fn zoneInUse(bytes: []const u8) bool {
    for (clients) |*client| {
        if (client.state.load(.acquire) != 2) continue;
        const c = &client.connection;
        if (refersTo(&c.settings, bytes) or refersTo(&c.base, bytes) or refersTo(&c.tx_start, bytes) or refersTo(&c.startup, bytes)) return true;
        for (c.saved[0..c.saved_len]) |*saved| if (refersTo(&saved.current, bytes) or refersTo(&saved.base, bytes)) return true;
    }
    return false;
}

/// Wall clock for now()/CURRENT_TIMESTAMP in PostgreSQL-epoch microseconds.
fn wallClock() ?i64 {
    const unix_us = wall_clock.nowUs() catch return null;
    return sql.temporal.fromUnixUs(unix_us);
}

/// Store.entropy (ZPM functions lane): the operating system's CSPRNG for
/// gen_random_uuid, uuidv7, pgcrypto's random functions and random()'s
/// first seed. Without it those functions raise XX000.
fn entropySource(out: []u8) bool {
    entropy.fill(out) catch return false;
    return true;
}

/// The execution control of the statement this thread runs (dispatch and
/// dispatchRead set it), for the sleep hook.
threadlocal var running_control: ?*Raw.ExecutionControl = null;

/// Per-reactor socket and request counters (--reactor-stats). Plain thread
/// locals: each reactor owns its connections, so no atomics are needed.
const ReactorStats = struct {
    /// Receives that returned bytes, would-block receives and sends.
    recv_data: u64 = 0,
    recv_empty: u64 = 0,
    sends: u64 = 0,
    /// Blocking readiness waits, zero-timeout spin probes and yields.
    waits: u64 = 0,
    probes: u64 = 0,
    yields: u64 = 0,
    /// Requests answered on the fused detached-read path.
    fast: u64 = 0,
    /// Requests that took the exclusive lane, and transaction control
    /// statements of lazy blocks answered under the shared gate.
    exclusive: u64 = 0,
    lazy: u64 = 0,
    /// Response path: bytes the kernel accepted, sends that left bytes for
    /// a later writable pass, responses fully handed to the kernel, serve
    /// turns, and (sums, ns) the wall time from a request's arrival to its
    /// last byte handed to the kernel against the time spent inside the
    /// protocol session (execution and encoding).
    send_bytes: u64 = 0,
    partial_sends: u64 = 0,
    responses: u64 = 0,
    turns: u64 = 0,
    response_ns: u64 = 0,
    session_ns: u64 = 0,
    /// Pages returned to the OS (PERF-16 idle release) and pages kept
    /// resident beyond an admission charge, charged as a surplus grant.
    pages_released: u64 = 0,
    surplus_charges: u64 = 0,
    locality_samples: u64 = 0,
    locality_handoffs: u64 = 0,
    /// Writers that met a read of over 100 ms (enterGate), and clients given
    /// to another reactor meanwhile (Reactor.lendClients).
    long_read_waits: u64 = 0,
    lent: u64 = 0,
    /// Statements parsed before the writer section, and how many of them
    /// the engine used (the rest were parsed again under the lock).
    preparsed: u64 = 0,
    preparse_used: u64 = 0,
};
/// Statements the reactor's read context parsed and bound, and requests it
/// served from a retained PK plan, since its last report.
const PlanCounts = struct { prepares: u64 = 0, plan_hits: u64 = 0 };
fn readerCounts(reader: *Reader) PlanCounts {
    if (comptime !@hasField(Raw.ReadContext, "prepare_count")) return .{};
    const context = reader.context orelse return .{};
    const reuses: u64 = if (comptime @hasField(Raw.ReadContext, "plan_reuses")) context.plan_reuses else 0;
    const counts: PlanCounts = .{ .prepares = context.prepare_count, .plan_hits = context.primary_key_cache_hits + reuses };
    context.prepare_count = 0;
    context.primary_key_cache_hits = 0;
    if (comptime @hasField(Raw.ReadContext, "plan_reuses")) context.plan_reuses = 0;
    return counts;
}
threadlocal var reactor_stats: ReactorStats = .{};
var reactor_stats_enabled = false;

fn reportReactorStats(index: usize, reader: *Reader) void {
    const s = reactor_stats;
    reactor_stats = .{};
    const plans = readerCounts(reader);
    if (s.exclusive != 0) reportStorageStats();
    if (!reactor_stats_enabled or (s.recv_data == 0 and s.sends == 0 and s.exclusive == 0)) return;
    var buffer: [1024]u8 = undefined;
    const line = sig.fmt.bufPrint(&buffer, "{{\"reactor_stats\":{{\"reactor\":{d},\"recv_data\":{d},\"recv_empty\":{d},\"sends\":{d},\"waits\":{d},\"probes\":{d},\"yields\":{d},\"fast\":{d},\"exclusive\":{d},\"lazy\":{d},\"prepares\":{d},\"plan_hits\":{d},\"send_bytes\":{d},\"partial_sends\":{d},\"responses\":{d},\"turns\":{d},\"response_ns\":{d},\"session_ns\":{d},\"pages_released\":{d},\"surplus_charges\":{d},\"locality_samples\":{d},\"locality_handoffs\":{d},\"preparsed\":{d},\"preparse_used\":{d},\"long_read_waits\":{d},\"lent\":{d}}}}}\n", .{
        index, s.recv_data, s.recv_empty, s.sends, s.waits, s.probes, s.yields, s.fast, s.exclusive, s.lazy, plans.prepares, plans.plan_hits,
        s.send_bytes, s.partial_sends, s.responses, s.turns, s.response_ns, s.session_ns, s.pages_released, s.surplus_charges, s.locality_samples, s.locality_handoffs, s.preparsed, s.preparse_used, s.long_read_waits, s.lent,
    }) catch return;
    sig.io.File.stderr().writeStreamingAll(.{}, line) catch {};
}
/// Store.sleep (pg_sleep): ZPM sleeps in steps of at most 10 ms with one
/// execution checkpoint per step. Without this hook it would spin on the
/// wall clock for the whole sleep.
fn sleepMicroseconds(microseconds: u64) void {
    host.sleepMicroseconds(microseconds);
    // A checkpoint polls for cancel requests and statement_timeout only
    // every poll_interval (256) checkpoints, which would be 2.56 s of
    // sleep: poll at the next one, so both take effect within one step.
    if (running_control) |control| control.until_poll = 0;
}

/// pg_stat_activity, pg_locks and the backend signal functions see every
/// established PostgreSQL client of every database (ZPM activity registry,
/// B12 wave 7). The engine calls these hooks while it executes a statement,
/// so under the store lock.
fn activityVisible(client: *const Client) bool {
    if (client.state.load(.acquire) != 2 or client.protocol != .postgres or client.connection.id == 0) return false;
    if (client.cancel_key.load(.acquire) == 0) return false;
    if (cluster_options.database_cluster and client.database_binding == null) return false;
    const session = &client.session.postgres;
    if (!session.startup) return false;
    if (session.authentication) |*auth| if (auth.state != .complete) return false;
    return true;
}

fn activitySessions(_: *anyopaque, visit: Raw.ActivityVisit) Raw.SqlError!void {
    for (clients, 0..) |*client, slot| {
        if (!activityVisible(client)) continue;
        var session: Raw.ActivitySession = .{};
        client.connection.activitySession(&session);
        // BackendKeyData pid = slot + 1 (also before the first statement).
        session.pid = @intCast(slot + 1);
        session.client_addr = client.peer_address[0..client.peer_address_len];
        session.client_port = client.peer_port;
        session.backend_start_us = client.backend_start_us;
        try visit.each(visit.context, &session);
    }
}

/// pg_cancel_backend / pg_terminate_backend (the engine checked the
/// caller's privileges). Delivery follows the CancelRequest path: a parked
/// or running statement observes the cancel at its next checkpoint (57014).
/// A terminate is applied by the target's own reactor before it serves the
/// connection again: its transaction is rolled back, a reply its
/// interrupted request produced is dropped and the session ends with FATAL
/// 57P01, as PostgreSQL's does.
fn activitySignal(_: *anyopaque, pid: i32, request: Raw.ActivitySignal) bool {
    if (pid <= 0 or pid > clients.len) return false;
    const slot: usize = @intCast(pid - 1);
    const target = &clients[slot];
    if (!activityVisible(target)) return false;
    const key = target.cancel_key.load(.acquire);
    switch (request) {
        .cancel => {
            const own = if (parallel) target.connection.store.interrupt_context == @as(?*anyopaque, @ptrCast(target)) else running_control == &target.connection.execution;
            if (parallel) target.cancel_request.store(key, .release);
            // This statement's own session (its thread holds the lane), or
            // any session of the single reactor: set the flag now. Its own
            // statement then fails at its next checkpoint (57014), as
            // PostgreSQL's does.
            if (own or !parallel) target.connection.requestCancel();
            if (own) if (running_control) |control| {
                control.until_poll = 0;
            };
        },
        .terminate => {
            target.terminate_request.store(key, .release);
            // Interrupts a running parallel read; a parked statement is
            // woken and then terminated before it runs again.
            if (parallel) target.cancel_request.store(key, .release);
        },
    }
    if (parallel) reactors[target.reactor_owner.load(.acquire)].signal.notify();
    return true;
}

/// KILL and COM_PROCESS_KILL of a MySQL connection (the ids are slot + 1).
/// Runs inside the asking statement, so under the store lock, like
/// activitySignal, and is delivered the same way: the target's statement
/// ends with error 1317 at its next checkpoint; without QUERY its own
/// reactor then rolls back and closes the connection.
fn mysqlKill(context: *anyopaque, id: u64, query_only: bool, user: []const u8) mysql.KillResult {
    if (id == 0 or id > clients.len) return .unknown;
    const target = &clients[@intCast(id - 1)];
    if (target.state.load(.acquire) != 2 or target.protocol != .mysql or !target.session.mysql.authenticated) return .unknown;
    const key = target.cancel_key.load(.acquire);
    if (key == 0) return .unknown;
    // Without passwords every user is the same trusted one.
    if (password_source != null) {
        const session = &target.session.mysql;
        if (!std.mem.eql(u8, session.user[0..session.user_len], user)) {
            const asking: *Client = @ptrCast(@alignCast(context));
            var no_password: [0]u8 = .{};
            const role = asking.connection.store.database.roleLogin(user, &no_password) orelse return .denied;
            if (!role.superuser) return .denied;
        }
    }
    if (!query_only) target.terminate_request.store(key, .release);
    if (parallel) {
        target.cancel_request.store(key, .release);
        reactors[target.reactor_owner.load(.acquire)].signal.notify();
    } else target.connection.requestCancel();
    return .killed;
}

/// COM_STATISTICS, with the counters this server keeps.
fn mysqlStatistics(context: *anyopaque, out: []u8) []const u8 {
    const asking: *Client = @ptrCast(@alignCast(context));
    const uptime: u64 = @intCast(@max(@divFloor(monotonicClock() - monitor.start_monotonic_ns, std.time.ns_per_s), 0));
    var connections: usize = 0;
    for (clients) |*client| connections += @intFromBool(client.state.load(.acquire) == 2);
    const statements: u64 = @intCast(@max(monitor.read(&monitor.counters.detached_statements) +| asking.connection.store.database.database_stats.statements, 0));
    const rate = @as(f64, @floatFromInt(statements)) / @as(f64, @floatFromInt(@max(uptime, 1)));
    return std.fmt.bufPrint(out, "Uptime: {d}  Threads: {d}  Questions: {d}  Queries per second avg: {d:.3}", .{ uptime, connections, statements, rate }) catch out[0..0];
}

/// A fresh caching_sha2_password nonce without zero bytes.
fn mysqlNonce(_: *anyopaque, nonce: *[mysql.nonce_bytes]u8) bool {
    entropy.fill(nonce) catch return false;
    for (nonce) |*byte| byte.* = 0x21 + byte.* % 94;
    return true;
}

fn activityRegistry() Raw.ActivityRegistry {
    return .{ .ptr = @ptrCast(&clients), .sessions = &activitySessions, .signal = &activitySignal,
        .server_stats = &serverStatsHook, .memory = &memoryRegionsHook };
}

// ---- Operations monitoring (0.5.0 operations gate; monitor.sig) ------------
// Structured events and the counters of ramsql_stat_server,
// ramsql_stat_memory and --stats-interval. The engine calls the two
// registry hooks while it executes a statement (under the store lock);
// monitorTick takes the lock itself.

fn monitorSink(bytes: []const u8) void {
    sig.io.File.stderr().writeStreamingAll(.{}, bytes) catch {};
}

fn monitorUnixUs() ?i64 {
    if (!wall_clock.available) return null;
    return wall_clock.nowUs() catch null;
}

/// server.run: events on, counters from zero.
fn monitorStart() void {
    monitor.monotonic_ns = &monotonicClock;
    monitor.unix_us = &monitorUnixUs;
    monitor.sink = &monitorSink;
    monitor.enabled = true;
    monitor.reset();
    monitor_serving = false;
    admission_logged_at = std.math.minInt(i64);
    admission_suppressed = 0;
}

/// Plan figures ramsql_stat_memory reports (set by run).
const MonitorPlan = struct {
    workspace_bytes: usize = 0,
    result_bytes: usize = 0,
    response_bytes: usize = 0,
    cursor_cells: usize = 0,
    transaction_bytes: usize = 0,
};
var monitor_plan: MonitorPlan = .{};

/// An open database: the standalone store, or a ready cluster database.
const OpenStore = struct { store: *const Store, oid: u32, name: []const u8 };

fn openStores(out: *[cluster_entries_capacity]OpenStore) []OpenStore {
    if (!cluster_options.database_cluster) {
        out[0] = .{ .store = store, .oid = store.database_oid, .name = primary_database };
        return out[0..1];
    }
    var count: usize = 0;
    for (0..cluster_entries_capacity) |index| {
        const current = cluster_registry.readyStoreAt(index) orelse continue;
        const metadata = cluster_registry.metadataAt(index) orelse continue;
        out[count] = .{ .store = current, .oid = metadata.oid, .name = metadata.name };
        count += 1;
    }
    return out[0..count];
}

fn bytesOf(value: anytype) i64 {
    return @intCast(@min(value, std.math.maxInt(i64)));
}

fn serverStatsHook(_: *anyopaque, out: *Raw.ServerStats) void {
    fillServerStats(out);
}

fn fillServerStats(out: *Raw.ServerStats) void {
    const counters = &monitor.counters;
    var connections: i64 = 0;
    for (clients) |*client| {
        if (client.state.load(.acquire) == 2) connections += 1;
    }
    var statements = monitor.read(&counters.detached_statements);
    var commits: i64 = 0;
    var rollbacks: i64 = 0;
    var opened: [cluster_entries_capacity]OpenStore = undefined;
    for (openStores(&opened)) |entry| {
        const stats = entry.store.database.database_stats;
        statements +|= stats.statements;
        commits +|= stats.xact_commit;
        rollbacks +|= stats.xact_rollback;
    }
    const fsyncs = monitor.read(&counters.wal_fsyncs);
    const last_checkpoint = monitor.read(&counters.checkpoint_last_ns);
    out.* = .{
        .start_us = if (monitor.start_unix_us) |us| sql.temporal.fromUnixUs(us) else null,
        .uptime_us = @divFloor(@max(monotonicClock() - monitor.start_monotonic_ns, 0), 1000),
        .connections = connections,
        .max_connections = bytesOf(clients.len),
        .connections_total = monitor.read(&counters.connections_total),
        .admission_rejections = monitor.read(&counters.admission_rejections),
        .auth_failures = monitor.read(&counters.auth_failures),
        .statements = statements,
        .xact_commit = commits,
        .xact_rollback = rollbacks,
        .wal_bytes = monitor.read(&counters.wal_bytes),
        .wal_fsyncs = fsyncs,
        .wal_fsync_avg_us = if (fsyncs != 0) @divFloor(monitor.read(&counters.wal_fsync_ns), fsyncs * 1000) else 0,
        .wal_fsync_max_us = @divFloor(monitor.read(&counters.wal_fsync_max_ns), 1000),
        .checkpoints = monitor.read(&counters.checkpoints),
        .checkpoints_abandoned = monitor.read(&counters.checkpoints_abandoned),
        .checkpoint_last_duration_us = if (last_checkpoint != 0) @divFloor(last_checkpoint, 1000) else null,
        .checkpoint_last_stall_us = if (last_checkpoint != 0) @divFloor(monitor.read(&counters.checkpoint_last_stall_ns), 1000) else null,
        .memory_refusals = memoryRefusals(),
        .files = serverFiles(),
    };
}

/// The WAL opened by --data ("": --memory, or a checkpoint stem, whose
/// layout names the log of the generation in use).
var data_file: []const u8 = "";
/// One statement runs on a thread at a time, so its path stays valid.
threadlocal var wal_path_buffer: [@import("persistence.sig").CheckpointLayout.path_capacity]u8 = undefined;

/// What pg_ls_waldir, pg_timezone_names, pg_control_system and
/// pg_log_backend_memory_contexts read. There is no byte position in the
/// log (commits are numbered), so checkpoint_lsn stays untold.
fn serverFiles() @TypeOf(@as(Raw.ServerStats, undefined).files) {
    var files: @TypeOf(@as(Raw.ServerStats, undefined).files) = .{
        .wal_path = data_file,
        .zone_directory = zones.directory orelse "",
        .log = serverLogLine,
    };
    if (persistence.checkpoint_layout) |layout| if (persistence.checkpoint_selection) |selection| {
        files.wal_path = layout.generationPath(&wal_path_buffer, selection.generation, .wal) catch "";
        files.control.system_identifier = @bitCast(std.mem.readInt(u64, selection.identity.database[0..8], .big));
    };
    const published = monitor.read(&monitor.counters.checkpoint_last_unix_us);
    if (published != 0) {
        files.control.checkpoint_us = sql.temporal.fromUnixUs(published);
        files.control.modified_us = files.control.checkpoint_us;
    }
    return files;
}

fn serverLogLine(line: []const u8) void {
    monitor.event(.info, "server_log", .{ .message = line });
}

/// Allocations refused since startup (53200 and region exhaustion): the
/// memory ledger's, and every database's table banks.
fn memoryRefusals() i64 {
    var total: u64 = memory_ledger.stats().refused;
    if (comptime table_banks) {
        var opened: [cluster_entries_capacity]OpenStore = undefined;
        for (openStores(&opened)) |entry| total +|= entry.store.database.bankUsage().refused;
    }
    return bytesOf(total);
}

fn memoryRow(visit: Raw.MemoryVisit, region: Raw.MemoryRegion) Raw.SqlError!void {
    try visit.each(visit.context, &region);
}

/// ramsql_stat_memory: the ledger (budget and granted), the per-client
/// result and response regions, the query workspace, and per database its
/// table banks, schema region, value heap, cursor pool and WAL buffer.
fn memoryRegionsHook(_: *anyopaque, visit: Raw.MemoryVisit) Raw.SqlError!void {
    const ledger = memory_ledger.stats();
    try memoryRow(visit, .{ .region = "ledger", .used_bytes = bytesOf(ledger.used), .capacity_bytes = bytesOf(ledger.limit) });
    var results: usize = 0;
    var responses: usize = 0;
    for (clients) |*client| {
        if (client.state.load(.acquire) == 0) continue;
        results += client.result_region.memory.bytes.len;
        responses += client.output_region.memory.bytes.len;
    }
    try memoryRow(visit, .{ .region = "client_results", .used_bytes = bytesOf(results), .capacity_bytes = bytesOf(monitor_plan.result_bytes *| clients.len) });
    try memoryRow(visit, .{ .region = "client_responses", .used_bytes = bytesOf(responses), .capacity_bytes = bytesOf(monitor_plan.response_bytes *| clients.len) });
    try memoryRow(visit, .{ .region = "query_workspace", .capacity_bytes = bytesOf(monitor_plan.workspace_bytes) });
    var opened: [cluster_entries_capacity]OpenStore = undefined;
    for (openStores(&opened)) |entry| {
        const database = &entry.store.database;
        if (comptime table_banks) {
            const bank = database.bankUsage();
            try memoryRow(visit, .{ .database_oid = entry.oid, .database = entry.name, .region = "table_banks", .used_bytes = bytesOf(bank.used_words *| 8), .capacity_bytes = bytesOf(bank.arena_words *| 8) });
            const schema = database.schemaUsage();
            try memoryRow(visit, .{ .database_oid = entry.oid, .database = entry.name, .region = "schema", .used_bytes = bytesOf(schema.used_words *| 8), .capacity_bytes = bytesOf(schema.arena_words *| 8) });
        }
        const heap = database.valueHeapStats();
        if (heap.capacity != 0) try memoryRow(visit, .{ .database_oid = entry.oid, .database = entry.name, .region = "value_heap", .used_bytes = bytesOf(heap.used_bytes), .capacity_bytes = bytesOf(heap.capacity) });
        const cursor_used = Raw.cursorBytes(database.cursors.used_cells) catch 0;
        const cursor_capacity = Raw.cursorBytes(monitor_plan.cursor_cells) catch 0;
        try memoryRow(visit, .{ .database_oid = entry.oid, .database = entry.name, .region = "cursor_pool", .used_bytes = bytesOf(cursor_used), .capacity_bytes = bytesOf(cursor_capacity) });
        if (entry.store.encode_buffer.len != 0) try memoryRow(visit, .{ .database_oid = entry.oid, .database = entry.name, .region = "wal_buffer", .capacity_bytes = bytesOf(entry.store.encode_buffer.len) });
    }
}

/// Periodic monitoring of the serving loops (one thread per mode calls
/// it): a summary when allocations were refused, and --stats-interval.
fn monitorTick(now: i64) void {
    const due = monitor.due(now);
    if (!due.refusals and !due.stats) return;
    var stats: Raw.ServerStats = .{};
    // The acceptor calls this: it must not wait. Waiting for the store
    // (lockStore also waits for every running read) stopped it from taking
    // connections, and with them the CancelRequest that would have ended
    // the read, for as long as the read ran. The counters read here change
    // under store_mutex or are atomic, so readers need not be kept out.
    const shared = parallel or store_locking;
    if (shared and !store_mutex.tryLock()) return monitor.postpone(due, now);
    fillServerStats(&stats);
    if (shared) store_mutex.unlock();
    if (due.refusals) monitor.summarizeRefusals(@intCast(stats.memory_refusals));
    if (!due.stats) return;
    const ledger = memory_ledger.stats();
    monitor.event(.info, "stats", .{
        .uptime_s = @divFloor(stats.uptime_us, 1000000), .connections = stats.connections, .max_connections = stats.max_connections,
        .connections_total = stats.connections_total, .admission_rejections = stats.admission_rejections, .auth_failures = stats.auth_failures,
        .statements = stats.statements, .xact_commit = stats.xact_commit, .xact_rollback = stats.xact_rollback,
        .wal_bytes = stats.wal_bytes, .wal_fsyncs = stats.wal_fsyncs, .wal_fsync_avg_us = stats.wal_fsync_avg_us, .wal_fsync_max_us = stats.wal_fsync_max_us,
        .checkpoints = stats.checkpoints, .checkpoints_abandoned = stats.checkpoints_abandoned,
        .checkpoint_last_duration_us = stats.checkpoint_last_duration_us, .checkpoint_last_stall_us = stats.checkpoint_last_stall_us,
        .memory_refusals = stats.memory_refusals, .memory_used_bytes = ledger.used, .memory_budget_bytes = ledger.limit,
    });
}

/// Connection admission refusals (53300 / 53200 at startup, or a closed
/// socket for a saturated TLS, MySQL or TDS listener). One line per
/// second at most; the rest are counted into the next line's `suppressed`.
var admission_logged_at: i64 = std.math.minInt(i64);
var admission_suppressed: u64 = 0;

fn admissionRejected(reason: []const u8, protocol: Protocol) void {
    monitor.count(&monitor.counters.admission_rejections);
    if (!monitor.wants(.warning)) return;
    const now = monotonicClock();
    if (now -| admission_logged_at < std.time.ns_per_s) {
        admission_suppressed += 1;
        return;
    }
    monitor.event(.warning, "connection_rejected", .{ .reason = reason, .protocol = protocol, .max_connections = clients.len, .suppressed = admission_suppressed });
    admission_logged_at = now;
    admission_suppressed = 0;
}

/// A connection closed because its login took too long: a line per second
/// at most, over every reactor; the rest are counted into the next line.
var login_timeout_logged_at: std.atomic.Value(i64) = .init(std.math.minInt(i64));
var login_timeout_suppressed: std.atomic.Value(u64) = .init(0);

fn loginTimedOut(protocol: Protocol, address: ?[]const u8, port: ?i32) void {
    if (!monitor.wants(.warning)) return;
    const now = monotonicClock();
    const last = login_timeout_logged_at.load(.monotonic);
    if (now -| last < std.time.ns_per_s or login_timeout_logged_at.cmpxchgStrong(last, now, .monotonic, .monotonic) != null) {
        _ = login_timeout_suppressed.fetchAdd(1, .monotonic);
        return;
    }
    monitor.event(.warning, "auth_timeout", .{ .client_addr = address, .client_port = port, .protocol = protocol, .suppressed = login_timeout_suppressed.swap(0, .monotonic) });
}

/// A login's outcome, once per connection: role, database, client address
/// and method; never a password, proof or key.
fn observeLogin(client: *Client) void {
    switch (client.session) {
        .postgres => |*session| {
            if (session.authentication) |*auth| {
                switch (auth.state) {
                    .complete => loginOutcome(client, true, "scram-sha-256", session.loginUser(), session.loginDatabase()),
                    .failed => loginOutcome(client, false, "scram-sha-256", session.loginUser(), session.loginDatabase()),
                    else => {},
                }
            } else if (session.startup) loginOutcome(client, true, "trust", session.loginUser(), session.loginDatabase());
        },
        .mysql => |*session| {
            const method = if (password_source != null) "caching_sha2_password" else "trust";
            if (session.authenticated and !session.changing) {
                loginOutcome(client, true, method, session.user[0..session.user_len], null);
            } else if (client.closing and session.user_len != 0) loginOutcome(client, false, method, session.user[0..session.user_len], null);
        },
        .mssql => |*session| {
            const method = if (password_source != null) "sql_login" else "trust";
            if (session.state == .ready) {
                loginOutcome(client, true, method, null, null);
            } else if (client.closing and session.state == .login) loginOutcome(client, false, method, null, null);
        },
    }
}

fn loginOutcome(client: *Client, success: bool, method: []const u8, role: ?[]const u8, database: ?[]const u8) void {
    client.login_logged = true;
    const address = client.peer_address[0..client.peer_address_len];
    const fields = .{ .role = role, .database = database, .client_addr = address, .client_port = client.peer_port, .method = method, .protocol = client.protocol };
    if (success) {
        monitor.count(&monitor.counters.auth_successes);
        // Trusted local logins (--insecure-local) are routine: debug only.
        monitor.event(if (std.mem.eql(u8, method, "trust")) .debug else .info, "auth_success", fields);
    } else {
        monitor.count(&monitor.counters.auth_failures);
        monitor.event(.warning, "auth_failure", fields);
    }
}

/// A connection closed because serving it failed. InvalidReply is a
/// broken protocol-session invariant (fatal for that connection only).
fn dispatchFailed(client: *Client, err: anyerror) void {
    if (!client.login_logged) {
        client.closing = true;
        observeLogin(client);
    }
    const address = client.peer_address[0..client.peer_address_len];
    if (err == error.InvalidReply) {
        monitor.event(.err, "invariant_breach", .{ .reason = @errorName(err), .protocol = client.protocol, .client_addr = address, .action = "connection_closed" });
    } else monitor.event(.debug, "connection_error", .{ .reason = @errorName(err), .protocol = client.protocol, .client_addr = address });
}

/// startup (version, listeners, memory plan) and ready: the listeners are
/// bound and accept connections.
fn logStartup(options: Options, listeners: []const tcp.Socket, protocols: []const Protocol) void {
    var text: [listening.max_listeners * (tcp.Endpoint.max_text + 10)]u8 = undefined;
    var used: usize = 0;
    for (listeners, protocols, 0..) |listener, protocol, index| {
        var endpoint_text: [tcp.Endpoint.max_text]u8 = undefined;
        const endpoint = if (tcp.localEndpoint(listener)) |bound| bound.format(&endpoint_text) catch "?" else |_| "?";
        const part = std.fmt.bufPrint(text[used..], "{s}{s}:{s}", .{ if (index != 0) "," else "", @tagName(protocol), endpoint }) catch break;
        used += part.len;
    }
    const ledger = memory_ledger.stats();
    const storage: []const u8 = if (options.database_cluster) "cluster" else if (options.memory) "memory" else if (options.checkpoint_stem != null) "checkpoint" else "wal";
    monitor.event(.info, "startup", .{
        .version = @import("ramsql").version, .listeners = text[0..used], .storage = storage, .workers = options.workers,
        .max_connections = options.max_clients, .tls = options.tls_certificate_file != null,
        .memory_budget_bytes = ledger.limit, .memory_granted_bytes = ledger.used,
        .log_level = monitor.level, .stats_interval_s = @divFloor(monitor.stats_interval_ns, std.time.ns_per_s),
    });
    monitor.event(.info, "ready", .{ .listeners = text[0..used] });
    monitor_serving = true;
}

/// Set by logStartup: the server was ready.
var monitor_serving = false;

/// run's end: shutdown after ready, else a refused startup.
fn logStopped(outcome: ?anyerror) void {
    const uptime_s = @divFloor(@max(monotonicClock() - monitor.start_monotonic_ns, 0), std.time.ns_per_s);
    if (monitor_serving) {
        // A graceful shutdown (lifecycle) names its request: SIGTERM, CTRL_BREAK_EVENT, ...
        const reason = if (outcome) |err| @errorName(err) else if (lifecycle.requested()) lifecycle.requestName() else "stopped";
        monitor.event(if (outcome != null) .err else .info, "shutdown", .{ .reason = reason, .uptime_s = uptime_s });
    } else if (outcome) |err| monitor.event(.err, "startup_failed", .{ .reason = @errorName(err) });
}

/// PostgreSQL's reply to pg_terminate_backend (ProcessInterrupts): FATAL
/// 57P01 "terminating connection due to administrator command".
fn adminTerminateError(output: []u8) error{BufferTooSmall}!usize {
    const fields = "SFATAL\x00VFATAL\x00C57P01\x00Mterminating connection due to administrator command\x00\x00";
    const total = 5 + fields.len;
    if (output.len < total) return error.BufferTooSmall;
    output[0] = 'E';
    std.mem.writeInt(u32, output[1..5], @intCast(4 + fields.len), .big);
    @memcpy(output[5..total], fields);
    return total;
}

/// The connected peer's address and port (pg_stat_activity client_addr /
/// client_port); IPv4-mapped peers of a dual-stack listener show as IPv4.
/// On failure both stay unknown (NULL).
fn notePeer(client: *Client) void {
    client.peer_address_len = 0;
    client.peer_port = null;
    const peer = tcp.peerEndpoint(client.socket) catch return;
    var address = peer.address;
    if (address.ipv4Mapped()) |octets| address = .ipv4(octets);
    const text = address.format(&client.peer_address) catch return;
    client.peer_address_len = @intCast(text.len);
    client.peer_port = peer.port;
}
const PG = pg.SessionWithAdmission(DB, true);
const LocalProjection = pg.local_key.CanonicalProjection(Raw.ReadContext.PackedPrimaryKeyLayout);
const FlowRegistry = tcp.LocalFlowRegistry;
var local_flows: if (FlowRegistry == void) void else ?FlowRegistry = if (FlowRegistry == void) {} else null;
var mapped_local_plans: []LocalProjection = &.{};
var mapped_store_bytes: []const u8 = &.{};
const MySQL = mysql.Session(DB);
const TDS = tds.Session(DB);
const standard_capacity = 60;
const capacity = profile.client_ceiling;
const input_capacity = 65536;
const output_capacity = @max(PG.responseCapacity(), @max(MySQL.responseCapacity(), TDS.responseCapacity())) + 32768;
const Session = union(Protocol) { postgres: PG, mysql: MySQL, mssql: TDS };
const Reply = struct { consumed: usize, written: usize, close: bool, blocked: bool, cancel: ?pg.Cancel = null, start_tls: bool = false };
// One execution context per reactor, reused only by its owning native thread.
// Results remain client-owned; the complete codec call ends before reuse.
const Reader=struct {
    /// Stable owner index, shared by every connection assigned to this reactor.
    slot:usize=0,
    metadata:owned_pages.Region=.{},
    scratch:owned_pages.Region=.{},
    context:?*Raw.ReadContext=null,
    retry_at:i64=0,
    /// Offset of the statement value scratch in `scratch` (0: none).
    value_offset:usize=0,
    /// Largest value scratch use since the last release, when it happened,
    /// and its charge beyond the reader's admission charge.
    values_high:usize=0,
    values_at:i64=0,
    surplus:Surplus=.{},
    /// Query workspace (cells and refs) at the start of `scratch`. Where the
    /// platform can measure resident pages (page_region.resident_tracking),
    /// a reader is charged only reader_work_charge of it at admission, like
    /// a client's result region (PERF-06): its pages past that are touched
    /// only by statements that need them, are charged as `work_surplus`
    /// while resident and return once the reader is idle (PERF-16). The
    /// full charge of every reader's workspace (1.3 GB with --work-rows
    /// 262144 at 16M rows) left no room for parallel readers beside a
    /// large table, so every read queued on one lane.
    work_bytes:usize=0,
    work_charge:usize=0,
    work_surplus:Surplus=.{},
    /// Workspace bytes resident at the last measurement (an upper bound
    /// since), and the fault counters and lane grants then: a page becomes
    /// resident only through a minor fault, so a read that faulted no more
    /// than the slack allows needs no measurement.
    work_resident:usize=0,
    work_faults:u64=0,
    work_process_faults:u64=0,
    work_lane_grants:u64=0,
    work_at:i64=0,
    /// mincore vector of the measurements, one byte per page of a 16 MiB chunk.
    resident_vector:[4096]u8=undefined,
    fn provision(self:*Reader) !void {
        if(self.context!=null) return;
        lockMemory();defer unlockMemory();
        try refreshMemoryBudget();
        try self.metadata.reserve(&memory_ledger,@sizeOf(Raw.ReadContext));
        errdefer self.metadata.close() catch @panic("lost failed reader metadata");
        const workspace=std.mem.alignForward(usize,try Raw.ReadContext.backingBytesFor(selected_work_rows,selected_read_refs),16);
        // The value scratch is charged like a client's result values: only
        // a statement that builds large values touches it, the machine
        // sampler sees those pages, and releaseValues returns them.
        const work_charge=if (comptime pages.resident_tracking) @min(workspace,reader_work_charge) else workspace;
        try self.scratch.reserveCharged(&memory_ledger,try readerScratchBytes(workspace,selected_reader_value_bytes),work_charge);
        errdefer self.scratch.close() catch @panic("lost failed reader scratch");
        const contexts=try self.metadata.memory.view(Raw.ReadContext,0,1);
        // Freshly mapped, so all zero: only the non-zero defaults are written.
        contexts[0].initFresh();
        try contexts[0].bindMemoryFor(self.scratch.memory.bytes[0..workspace],selected_work_rows,selected_read_refs);
        // Value heap lane: a parallel read builds its computed out-of-line
        // values in this worker's own statement scratch, sized as the
        // exclusive lane's (--value-scratch-bytes), not in the context's
        // small built-in area.
        if (selected_reader_value_bytes != 0)
            contexts[0].bindValueMemory(self.scratch.memory.bytes[workspace..][0..selected_reader_value_bytes], selected_max_value_bytes);
        contexts[0].workspace.query.lanes = if (lanes.count == 0) null else
            .{ .ptr = &lanes, .helpers = lanes.count, .run = &@TypeOf(lanes).runOpaque };
        self.value_offset=if (selected_reader_value_bytes != 0) workspace else 0;
        self.work_bytes=workspace;self.work_charge=work_charge;self.work_resident=0;
        self.markWork();
        self.context=&contexts[0];
    }
    /// Fault counters and lane grants of a measured (or empty) workspace.
    fn markWork(self:*Reader) void {
        if (comptime !pages.resident_tracking) return;
        self.work_faults=pages.minorFaults(.thread) orelse 0;
        self.work_process_faults=pages.minorFaults(.process) orelse 0;
        self.work_lane_grants=lanes.granted.load(.monotonic);
    }
    /// After each read: charge the workspace pages resident past the
    /// admission charge as a surplus, or return them at once when the
    /// ledger is full, so the ledger never undercounts.
    fn settleWork(self:*Reader) void {
        if (comptime !pages.resident_tracking) return;
        if (self.work_charge>=self.work_bytes) return;
        // Helper lanes fault on their own threads: when any statement ran
        // helpers since the last measurement, count the whole process's
        // faults (an overcount only measures sooner).
        const helpers=lanes.granted.load(.monotonic)!=self.work_lane_grants;
        const now_faults=(if (helpers) pages.minorFaults(.process) else pages.minorFaults(.thread)) orelse ~@as(u64,0);
        const base=if (helpers) self.work_process_faults else self.work_faults;
        const faults=now_faults-|base;
        const covered=self.work_charge+self.work_surplus.bytes;
        const room=covered-|self.work_resident;
        if (faults<=room/pages.huge_page_bytes) {
            if (self.work_surplus.bytes!=0) self.work_at=activityClock();
            return;
        }
        self.work_resident=pages.residentBytes(&self.scratch.memory,0,self.work_bytes,&self.resident_vector) orelse self.work_bytes;
        self.markWork();
        if (self.work_resident<=self.work_charge) return;
        self.work_at=activityClock();
        if (!self.work_surplus.cover(self.work_resident-self.work_charge)) self.discardWork();
    }
    /// Return the workspace pages past the admission charge (its scratch
    /// is per statement: nothing in it outlives the read).
    fn discardWork(self:*Reader) void {
        if (comptime !pages.resident_tracking) return;
        const keep=std.mem.alignForward(usize,self.work_charge,pages.pageSize());
        if (keep<self.work_bytes) self.scratch.memory.discard(keep,self.work_bytes-keep) catch {};
        noteReleased(self.work_resident-|self.work_charge);
        self.work_resident=pages.residentBytes(&self.scratch.memory,0,self.work_bytes,&self.resident_vector) orelse self.work_charge;
        self.markWork();
        self.work_surplus.drop();
    }
    /// After a read that built more than the response charge of large
    /// values, return those scratch pages (PERF-16).
    /// With the idle rule (round 3): the pages stay while reads keep
    /// building large values (charged as a surplus), and go once the
    /// reactor has built none for idle_release_ns (releaseIdleValues).
    fn releaseValues(self:*Reader) void {
        const context=self.context orelse return;
        if(self.value_offset==0) return;
        const used=context.workspace.query.values.used;
        if(used<=client_output_charge) return;
        self.values_high=@max(self.values_high,used);
        self.values_at=activityClock();
        if(!self.surplus.cover(self.values_high-client_output_charge)) self.releaseIdleValues(self.values_at+idle_release_ns);
    }
    /// Called every reactor pass: return the value pages once idle.
    fn releaseIdleValues(self:*Reader,now:i64) void {
        if(self.work_surplus.bytes!=0 and now-self.work_at>=idle_release_ns) self.discardWork();
        if(self.values_high==0 or now-self.values_at<idle_release_ns) return;
        const bytes=self.scratch.memory.bytes;
        if(self.value_offset!=0 and bytes.len>self.value_offset) {
            self.scratch.memory.discard(self.value_offset,bytes.len-self.value_offset) catch {};
            noteReleased(self.values_high);
        }
        self.values_high=0;
        self.surplus.drop();
    }
    fn close(self:*Reader) void {
        self.surplus.drop();
        self.work_surplus.drop();
        self.work_bytes=0;self.work_charge=0;self.work_resident=0;
        self.values_high=0;
        lockMemory();defer unlockMemory();
        self.context=null;
        self.value_offset=0;
        self.scratch.close() catch @panic("lost read workspace ownership");
        self.metadata.close() catch @panic("lost read context ownership");
        self.retry_at=0;
    }
};

const Client = struct {
    reactor_owner: std.atomic.Value(u32),
    locality_preference: usize,
    // Only the acceptor initializes state 1. Only the assigned reactor owns
    // state 2. Publish 0 only after disconnect and all page releases finish.
    state: std.atomic.Value(u32) = .init(0),
    cancel_key: std.atomic.Value(u64) = .init(0),
    cancel_request: std.atomic.Value(u64) = .init(0),
    /// pg_terminate_backend of this session: the cancel key it was aimed at
    /// (0: none), so a request never spills into a reused slot.
    terminate_request: std.atomic.Value(u64) = .init(0),
    socket: tcp.Socket = tcp.invalid_socket,
    // Client slots are zeroed page_region memory; acceptClient binds the
    // store (connection.initInPlace), so no default store is ever read.
    connection: DB = .{ .store = undefined, .id = 0 },
    /// The active member of `session`. Tag tests read this field: comparing
    /// the union by value (`session == .postgres`) copies the whole
    /// ~1.1 MiB session into the frame in Debug builds, which overflowed
    /// the 4 MiB reactor thread stack.
    protocol: Protocol = .postgres,
    session: Session = .{ .postgres = .{} },
    input: [input_capacity]u8 = undefined,
    input_len: usize = 0,
    input_start: usize = 0,
    output: []u8 = &.{},
    result_region: owned_pages.Region = .{},
    output_region: owned_pages.Region = .{},
    startup_region: owned_pages.Region = .{},
    transport: ?*postgres_tls.Transport = null,
    /// A MySQL/TDS switch to TLS waiting for plaintext output to drain.
    upgrade: ?postgres_tls.Framing = null,
    database_binding: ?ClusterRegistry.Binding = null,
    /// Cluster role login: the OID of the database whose catalog supplied
    /// the SCRAM verifier (0: none, the configured credentials only). The
    /// admission must route to that same database.
    credential_database: u32 = 0,
    reader:?*Reader=null,
    read_deadline:?i64=null,
    /// What ended the read request's statement, while read_deadline is
    /// read_ended (endRead). Not reset between requests: each request
    /// sets read_deadline anew, and that is what makes this valid.
    read_ending: Store.Connection.DetachedEnding = .cancel_request,
    /// Storage for the connection's retained prepared PK plans (round 3).
    pk_plans: if (@hasDecl(DB, "PrimaryKeyPlanStorage") and DB.PrimaryKeyPlanStorage != void) DB.PrimaryKeyPlanStorage else void =
        if (@hasDecl(DB, "PrimaryKeyPlanStorage") and DB.PrimaryKeyPlanStorage != void) .{} else {},
    /// Next execution checkpoint at which the running statement asks the
    /// socket whether its client has gone (peerGone).
    peer_check_at: i64 = 0,
    peer_polls: u32 = 0,
    peer_checks: u32 = 0,
    /// This read has been asked which tables it reads (stateReads).
    reads_stated: bool = false,
    /// --reactor-stats: when the bytes of the request being answered
    /// arrived (0: none pending).
    request_at: i64 = 0,
    /// Result and response pages kept resident beyond the admission charges
    /// while the connection is active (PERF-16).
    surplus: Surplus = .{},
    idle_transaction_deadline: ?i64 = null,
    idle_transaction_after_flush_ms: u32 = 0,
    output_len: usize = 0,
    output_sent: usize = 0,
    closing: bool = false,
    touched: i64 = 0,
    /// When this connection took its slot (the authentication deadline).
    admitted_at: i64 = 0,
    /// The next statement waits for the store mutex of a writer that waits
    /// for long reads (lockWriter). It has not begun.
    deferred: bool = false,
    /// Served by another reactor than its slot's (Reactor.lendClients), so
    /// counted in `lent_clients`.
    lent: bool = false,
    /// A statement of this client is parked on a lock.
    blocked: bool = false,
    /// The reactor counting this client among its lock waiters (setBlocked).
    waiter_reactor: ?*Reactor = null,
    /// Group commit with a flusher thread: this client's COMMIT is staged
    /// (appended, invisible, locks held) and waits for the WAL to be
    /// durable through this sequence. Its reply is kept unsent in
    /// `pending_reply` and no further frame of this client runs; the
    /// reactor serves its other clients meanwhile (resumeCommit).
    commit_wait: u64 = 0,
    /// The parked commit's record is durable, and a long read of a table it
    /// changed keeps it from being visible: the flusher publishes it.
    commit_left: bool = false,
    pending_reply: Reply = undefined,
    /// The reactor whose `parked` count this parked commit holds.
    commit_reactor: ?*Reactor = null,
    cancel_secret: u32 = 0,
    /// notification_sequence when this idle client last drained NOTIFY.
    notify_seen: u64 = 0,
    /// High-water marks since the last page release (PERF-16).
    result_rows_high: usize = 0,
    output_high: usize = 0,
    /// Result value bytes high-water mark (out-of-line values, PERF-16).
    result_values_high: usize = 0,
    /// pg_stat_activity: peer address text, port and connection start.
    peer_address: [tcp.Address.max_text]u8 = undefined,
    peer_address_len: u8 = 0,
    peer_port: ?i32 = null,
    /// The login's outcome was logged (monitor: authentication events).
    login_logged: bool = false,
    ordinary_bytes: u64 = 0,
    local_admission: u64 = 0,
    local_direct_seen: u64 = 0,
    backend_start_us: ?i64 = null,

    /// The published NOTIFY sequence of this client's database.
    fn notifications(self: *const Client) *std.atomic.Value(u64) {
        const binding = self.database_binding orelse return &notification_sequence;
        return &cluster_notifications[binding.database.index];
    }

    /// PostgreSQL sends NotificationResponse to an idle LISTEN session
    /// without waiting for its next query. A statement that commits NOTIFY
    /// moves notification_sequence; only then does an idle client take the
    /// store lock and drain its own queue (the codec writes nothing inside a
    /// transaction block, where delivery waits for ReadyForQuery).
    fn deliverNotifications(self: *Client) void {
        if (self.commit_wait != 0) return;
        if (self.protocol != .postgres or self.blocked or self.closing or self.output_len != 0 or self.input_len != 0) return;
        if (cluster_options.database_cluster and self.database_binding == null) return;
        if (self.notifications().load(.acquire) == self.notify_seen) return;
        lockStore();
        defer unlockStore();
        const sequence = self.connection.store.database.notificationSequence();
        if (sequence == self.notify_seen) return;
        self.notify_seen = sequence;
        const written = self.session.postgres.notifications(&self.connection, self.output[self.output_len..]) catch return;
        self.output_len += written;
    }

    /// Parks or resumes this client on a lock. A parked client is counted
    /// by its reactor (`Reactor.waiting`) from before its reactor next
    /// checks the lock, so a release that follows that check always sees
    /// the count and wakes the reactor (wakeLockWaiters).
    fn setBlocked(self: *Client, value: bool) void {
        if (self.blocked == value) return;
        self.blocked = value;
        if (value) {
            const here = current_reactor orelse return;
            self.waiter_reactor = here;
            _ = here.waiting.fetchAdd(1, .seq_cst);
            _ = lock_waiters.fetchAdd(1, .seq_cst);
        } else if (self.waiter_reactor) |reactor| {
            self.waiter_reactor = null;
            _ = reactor.waiting.fetchSub(1, .seq_cst);
            _ = lock_waiters.fetchSub(1, .seq_cst);
        }
    }

    fn close(self: *Client) void {
        self.settleParkedCommit();
        if (mapped_local_plans.len != 0) self.localPlan().clear();
        // A connection closed during COPY FROM returns its row buffers.
        if (self.protocol == .postgres) self.session.postgres.releaseCopyLines();
        self.surplus.drop();
        const active = self.state.load(.acquire) == 2;
        if (active) lockStore();
        self.cancel_key.store(0, .release);
        self.terminate_request.store(0, .release);
        if (active) self.connection.disconnect();
        if (self.database_binding) |binding| {
            cluster_registry.release(binding.lease) catch @panic("lost database lease");
            self.database_binding = null;
        }
        self.state.store(1, .release);
        if (active) unlockStore();
        if (self.transport) |transport| {
            transport.close();
            std.crypto.secureZero(u8, &self.input);
        }
        self.transport = null;
        if(self.socket!=tcp.invalid_socket) tcp.close(self.socket);
        lockMemory();
        self.result_region.close() catch @panic("lost client result ownership");
        self.output_region.close() catch @panic("lost client response ownership");
        self.startup_region.close() catch @panic("lost client startup ownership");
        self.reader=null;
        unlockMemory();
        self.output = &.{};
        self.socket = tcp.invalid_socket;
        self.setBlocked(false);
        // Disconnecting rolled back this session's locks.
        if (active) wakeLockWaiters();
        self.idle_transaction_deadline = null;
        self.idle_transaction_after_flush_ms = 0;
        // The owner publishes a closed slot as free after callers of close
        // have stopped inspecting the old connection.
        self.state.store(if (parallel and active) 3 else 0, .release);
    }

    fn activeAfterService(self: *Client) bool {
        const state = self.state.load(.acquire);
        if (state != 3) return state == 2;
        if (self.lent) {
            self.lent = false;
            _ = lent_clients.fetchSub(1, .acq_rel);
        }
        self.state.store(0, .release);
        // The acceptor may already be holding a replacement for this slot.
        // Keep every access to the retired Client before publishing state 0.
        if (tls_slots.len != 0) tls_retirement.notify();
        return false;
    }

    /// The current request's response is written in parts: more follows once
    /// the part before it is sent.
    fn continuingResponse(self: *const Client) bool {
        return switch (self.protocol) {
            .postgres => self.session.postgres.continuingResponse(),
            .mysql => self.session.mysql.continuingResponse(),
            .mssql => self.session.mssql.continuing(),
        };
    }

    fn sessionDeadline(self: *const Client) ?i64 {
        if (self.protocol != .postgres or self.connection.blocked() or self.closing) return null;
        // Like PostgreSQL, a COPY socket read defers ordinary transaction
        // timeout delivery until input or a parked COPY row resumes.
        const transaction = if (self.session.postgres.waitingForCopyInput()) null else self.connection.transactionDeadline();
        // A simple Query still running against socket backpressure is active.
        if (self.session.postgres.continuingResponse()) {
            const statement = self.connection.resultStreamDeadline() orelse return transaction;
            return if (transaction) |at| @min(at, statement) else statement;
        }
        const idle = self.idle_transaction_deadline orelse return transaction;
        return if (transaction) |at| @min(at, idle) else idle;
    }

    fn pollResultStream(self: *Client, now: i64) void {
        if (!self.connection.resultStreamActive() or !self.continuingResponse()) return;
        lockStore();
        defer unlockStore();
        self.connection.store.now_ns = now;
        if (parallel) self.connection.store.interrupt_context = self;
        self.connection.pollResultStream();
    }

    fn expireSessionTimeout(self: *Client, now: i64) void {
        if (self.commit_wait != 0) return;
        const deadline = self.sessionDeadline() orelse return;
        if (now < deadline) return;
        const transaction_expired = self.connection.transactionDeadline() == deadline;
        self.idle_transaction_deadline = null;
        self.idle_transaction_after_flush_ms = 0;
        self.closing = true;
        self.touched = now;
        self.cancel_key.store(0, .release);
        lockStore();
        // Release the transaction immediately, even if the peer has not yet
        // drained its earlier response or stops reading after the timeout.
        self.connection.terminateTimedOut();
        unlockStore();
        if (self.output_sent != 0) {
            const unsent = self.output[self.output_sent..self.output_len];
            std.mem.copyForwards(u8, self.output, unsent);
            self.output_len = unsent.len;
            self.output_sent = 0;
        }
        const response = self.output[self.output_len..];
        const written = (if (transaction_expired) pg.transactionTimeoutError(response) else pg.idleTransactionTimeoutError(response)) catch {
            self.close();
            return;
        };
        self.output_len += written;
    }

    /// The authentication deadline passed before the login completed. As
    /// for the idle timeout, time in which the reactor was held and could
    /// not read the client's answer is not charged to the client.
    fn loginExpired(self: *const Client, now: i64, available_since: i64) bool {
        if (idleNs(now, self.admitted_at, available_since) < authentication_timeout_ns) return false;
        return self.loginPending();
    }

    fn loginPending(self: *const Client) bool {
        return switch (self.protocol) {
            .postgres => blk: {
                const session = &self.session.postgres;
                if (!session.startup) break :blk true;
                if (session.authentication) |*auth| break :blk auth.state != .complete;
                break :blk false;
            },
            .mysql => !self.session.mysql.authenticated,
            .mssql => self.session.mssql.state != .ready and self.session.mssql.state != .closed,
        };
    }

    /// Ends a connection that ran out of time (an unfinished login, or an
    /// idle session) and tells the client why, in its own protocol. The
    /// message is sent as far as the socket takes it at once: a peer that
    /// does not read is closed without it, never waited for. It is left out
    /// as well where the client could not read it: behind an unsent or
    /// partly sent reply, during a TLS handshake (no keys yet), and on a TLS
    /// listener to a client that sent nothing yet or began TLS out of turn
    /// (canExplain). An idle MySQL or TDS session closes without words, as those
    /// servers do.
    fn expireConnection(self: *Client) void {
        const login = self.loginPending();
        const heard = if (self.transport) |transport| transport.phase != .ssl_request or transport.prefix_used != 0 else true;
        if (login and heard and !self.closing) loginTimedOut(self.protocol, self.peer_address[0..self.peer_address_len], self.peer_port);
        if (heard and self.canExplain() and (login or self.protocol == .postgres)) {
            const written: usize = switch (self.session) {
                .postgres => (if (login) pg.authenticationTimeoutError(self.output) else pg.idleSessionTimeoutError(self.output)) catch 0,
                .mysql => |*session| session.loginTimeout(self.output) catch 0,
                .mssql => |*session| session.loginTimeout(self.output) catch 0,
            };
            if (written != 0) {
                if (self.transport) |transport| if (!transport.established()) {
                    // Still plaintext: no SSLRequest was completed.
                    _ = tcp.send(self.socket, self.output[0..written]) catch null;
                    return self.close();
                };
                self.output_len = written;
                self.closing = true;
                // Over TLS the message and close_notify are separate sends.
                for (0..4) |_| {
                    self.flush() catch break;
                    if (self.socket == tcp.invalid_socket) return;
                }
            }
        }
        self.close();
    }

    /// Whether an error message of its own would reach this client now.
    fn canExplain(self: *const Client) bool {
        if (self.closing or self.commit_wait != 0 or self.output_len != 0 or self.upgrade != null) return false;
        const transport = self.transport orelse return true;
        // Before TLS: only to a client that began a startup packet or an
        // SSLRequest. The length they start with is below 16 MiB, so its
        // first byte is 0; anything else, such as a TLS record sent after a
        // refused GSSENCRequest, comes from a client that expects no plaintext.
        if (transport.phase == .ssl_request) return transport.prefix_used != 0 and transport.prefix[0] == 0;
        return transport.established() and !transport.needsWrite();
    }

    fn terminateRequested(self: *const Client) bool {
        const requested = self.terminate_request.load(.acquire);
        return requested != 0 and requested == self.cancel_key.load(.acquire);
    }

    /// pg_terminate_backend (activitySignal), applied by this client's
    /// reactor between requests: the session's transaction is rolled back
    /// and its locks released, output up to `keep` (whole replies of earlier
    /// requests) stays queued, anything the interrupted request wrote after
    /// it is dropped, and FATAL 57P01 ends the connection. A MySQL session
    /// (KILL, shutdown) ends the same way without a message.
    fn applyTerminate(self: *Client, keep: usize) void {
        self.terminate_request.store(0, .release);
        self.cancel_key.store(0, .release);
        self.idle_transaction_deadline = null;
        self.idle_transaction_after_flush_ms = 0;
        self.closing = true;
        self.setBlocked(false);
        self.touched = monotonicClock();
        lockStore();
        self.connection.terminateTimedOut();
        unlockStore();
        wakeLockWaiters();
        self.output_len = @max(@min(keep, self.output_len), self.output_sent);
        if (self.output_sent != 0) {
            const unsent = self.output[self.output_sent..self.output_len];
            std.mem.copyForwards(u8, self.output, unsent);
            self.output_len = unsent.len;
            self.output_sent = 0;
        }
        // MySQL's KILL says nothing: the connection closes once what is
        // queued has left.
        if (self.protocol != .postgres) return;
        self.output_len += adminTerminateError(self.output[self.output_len..]) catch {
            self.close();
            return;
        };
    }

    /// Parse the statements this turn's Binds will run before the writer
    /// lock (the reactor's own storage): the writer section then binds
    /// and runs them without parsing. The engine takes a preparsed
    /// statement only for the same text and options, once.
    fn preparse(self: *Client) usize {
        if (!parallel or self.protocol != .postgres) return 0;
        const session = &self.session.postgres;
        // Before the startup packet there is no session to render with.
        if (!session.startup) return 0;
        const index = claimPreparseSlot() orelse return 0;
        preparse_held = index;
        const slot = preparseSlot(index);
        var texts: [2][]const u8 = undefined;
        const count = session.renderBinds(self.input[self.input_start..][0..self.input_len], &slot.text, &texts);
        if (count == 0) {
            releasePreparseSlot();
            return 0;
        }
        // One statement per turn: the longest (an UPDATE rather than the
        // BEGIN pipelined before it).
        var text = texts[0];
        for (texts[1..count]) |other| {
            if (other.len > text.len) text = other;
        }
        var options = self.connection.store.database.parseOptions();
        options.dialect = .postgres;
        Raw.preparse(&slot.preparsed, text, options);
        if (!slot.preparsed.ready) {
            releasePreparseSlot();
            return 0;
        }
        reactor_stats.preparsed += 1;
        return 1;
    }

    /// Work that runs on without socket input: the rest of a simple Query,
    /// or of a TDS request (its later statements, its rows, a parked one).
    fn queuedSimpleQuery(self: *const Client) bool {
        if (self.protocol == .postgres) return self.session.postgres.queuedSimpleQuery();
        return self.protocol == .mssql and self.session.mssql.continuing();
    }

    fn dispatch(self: *Client) !void {
        // A deferred request is the one dispatched before, not a new one.
        var fresh = !self.deferred;
        self.deferred = false;
        if (self.commit_wait != 0) return;
        if (self.blocked or self.output_sent != 0 or self.closing or (self.input_len == 0 and !self.connection.copyBlocked() and !self.queuedSimpleQuery())) return;
        if (self.upgrade != null) return;
        if (self.protocol == .mssql and self.transport == null and tls_slots.len != 0 and
            self.session.mssql.awaitingPrelogin() and self.input[self.input_start] == 0x16)
        {
            // TDS 8 strict: a TLS ClientHello (ALPN tds/8.0) comes first.
            try self.session.mssql.enterStrict();
            self.upgrade = .direct;
            try self.attachUpgrade();
            return;
        }
        // Cancellation is control traffic and must not queue behind SQL held
        // by another reactor. An established session cannot send startup frames.
        if (parallel and self.transport == null and self.protocol == .postgres and !self.session.postgres.startup) {
            if (pg.parseCancel(self.input[self.input_start..][0..self.input_len])) |key| {
                cancelBackend(key); self.consume(16); self.closing = true; return;
            }
        }
        // While this serve turn holds the exclusive lane, its next frames
        // stay on it: the shared gate cannot be taken under the lane.
        if (!lane_held and !self.queuedSimpleQuery() and try self.dispatchLazyControl()) return;
        if (!lane_held and !self.queuedSimpleQuery() and try self.dispatchRead(false, &fresh)) {
            monitor.count(&monitor.counters.detached_statements);
            return;
        }
        const flushes = lazy_flushes;
        if (lane_held) lane_held = false else {
            // A cancel is for the request that runs or waits when it
            // arrives: one left from before this request is dropped here,
            // and one that arrives while this request waits for the lane is
            // kept for its first execution poll.
            if (parallel and fresh and !self.requestUnderway()) self.cancel_request.store(0, .release);
            const parsed = self.preparse();
            if (!lockWriter()) {
                releasePreparseSlot();
                self.deferred = true;
                return;
            }
            if (parsed != 0) installPreparsed(&self.connection.store.database, parsed);
        }
        reactor_stats.exclusive += 1;
        // A writer entering the lane gave other sessions' lazy blocks their
        // transaction slots (flushLazyBlocks), installing their sessions.
        if (lazy_flushes != flushes) self.connection.installSession();
        var locked = true;
        // The lane is kept for the turn's next frame (releaseLane): the
        // Bind, Describe, Execute and Sync of one pipelined statement drain
        // the readers once, not once per protocol message.
        defer if (locked) {
            lane_held = true;
        };
        if (parallel) {
            self.connection.store.interrupt_context = self;
            // Work that is parked or streaming takes a cancel now. For a
            // new statement nothing runs yet that could: its first poll does.
            if (self.connection.blocked() or self.connection.resultStreamActive()) pollWorkerInterrupts(self, self.connection.id);
        }
        running_control = &self.connection.execution;
        self.startPeerChecks();
        running_client = self;
        defer running_client = null;
        const required = switch (self.session) {
            .postgres => |*session| try session.requiredCapacity(),
            .mysql => |*session| try session.requiredCapacity(),
            .mssql => |*session| try session.requiredCapacity(),
        };
        const parked_copy = self.connection.copyBlocked();
        if (self.blocked or self.output_sent != 0 or self.closing or (self.input_len == 0 and !parked_copy and !self.queuedSimpleQuery()) or self.output.len - self.output_len < required) return;
        const input = self.input[self.input_start..][0..self.input_len];
        const output = self.output[self.output_len..];
        self.connection.store.now_ns = sig.os.clockMonotonicNs();
        const session_start = if (reactor_stats_enabled) monotonicClock() else 0;
        defer if (reactor_stats_enabled) {
            reactor_stats.session_ns += @intCast(@max(monotonicClock() - session_start, 0));
        };
        const reply: Reply = switch (self.session) {
            .postgres => |*session| blk: {
                const r = try session.handle(&self.connection, input, output);
                break :blk .{ .consumed = r.consumed, .written = r.written, .close = r.close, .blocked = r.blocked, .cancel = r.cancel };
            },
            .mysql => |*session| blk: {
                // COM_CHANGE_USER is another login, logged like the first.
                const relogin = session.authenticated and !session.changing and !session.drain.active and input.len > 4 and input[4] == 0x11;
                const r = try session.handle(&self.connection, input, output);
                if (relogin and r.consumed != 0) self.login_logged = false;
                break :blk .{ .consumed = r.consumed, .written = r.written, .close = r.close, .blocked = r.blocked, .start_tls = r.start_tls };
            },
            .mssql => |*session| blk: {
                const r = try session.handle(&self.connection, input, output);
                break :blk .{ .consumed = r.consumed, .written = r.written, .close = r.close, .blocked = r.blocked, .start_tls = r.start_tls };
            },
        };
        self.notifications().store(self.connection.store.database.notificationSequence(), .release);
        const target = self.connection.stagedSequence();
        if (target != 0) {
            // Group commit: the record is appended but not flushed, and the
            // transaction stays invisible with its locks held. Flush outside
            // the gate (joining any concurrent flush), then publish under it.
            // The reply stays unsent until then: no acknowledgement before
            // the record is durable and visible. `target` was read before
            // this: a checkpoint, or another thread once the store is
            // unlocked, may publish the commit, and the connection then has
            // no sequence left to wait for. The reply is still owed.
            maybeCheckpoint();
            unlockStore();
            locked = false;
            // Early publication released this commit's row locks already:
            // the clients parked on them run now, joining this flush.
            if (self.connection.store.early_publication) wakeLockWaiters();
            // Park this commit, not the reactor, when the request is
            // complete (nothing of it runs after the commit): the flusher
            // makes it durable with every commit staged meanwhile and wakes
            // this reactor, which serves its other clients until then.
            // A reactor serving this connection alone loses nothing by
            // waiting in place, and saves the two thread handoffs.
            if (current_reactor) |here| if (group_flusher.started and here.waker.opened() and here.set_len > 1 and reply.consumed != 0 and
                !self.queuedSimpleQuery() and !self.continuingResponse() and
                !persistence.flush_failed.load(.acquire))
            {
                self.commit_wait = target;
                self.pending_reply = reply;
                self.commit_reactor = here;
                _ = here.parked.fetchAdd(1, .seq_cst);
                // Durable already: it is published here, unless a long read
                // of its tables is in the way.
                if (persistence.durable.load(.seq_cst) < target) {
                    group_flusher.signal.notify();
                } else _ = try self.resumeCommit();
                return;
            };
            _ = try self.settleCommit(true);
        } else if (self.readsUndurable()) |seen| {
            // Early lock release: this reply ends outside a transaction
            // block and may show commits published before their records
            // were durable. Hold it until they are, as a commit's own reply
            // is held (parked when the reactor has other clients).
            if (current_reactor) |here| if (group_flusher.started and here.waker.opened() and here.set_len > 1 and reply.consumed != 0 and
                !self.queuedSimpleQuery() and !self.continuingResponse())
            {
                self.commit_wait = seen;
                self.pending_reply = reply;
                self.commit_reactor = here;
                _ = here.parked.fetchAdd(1, .seq_cst);
                group_flusher.signal.notify();
                return;
            };
            try group_commit.wait(seen);
        }
        try self.finishReply(reply);
    }

    /// The next dispatch goes on with a request that began in an earlier
    /// one: a statement resuming after a lock wait, a result still being
    /// sent, or the rest of a simple Query of several statements.
    fn requestUnderway(self: *const Client) bool {
        return self.connection.blocked() or self.connection.resultStreamActive() or self.queuedSimpleQuery() or
            (self.protocol == .postgres and self.session.postgres.continuingResponse());
    }

    /// The WAL sequence this reply must wait for under early lock release
    /// (store.early_publication): null inside a transaction block, whose
    /// outcome is only acknowledged by its own commit, or when everything
    /// published early is already durable.
    fn readsUndurable(self: *Client) ?u64 {
        const owner = self.connection.store;
        if (!owner.early_publication) return null;
        const seen = @atomicLoad(u64, &owner.visible_sequence, .acquire);
        if (seen == 0 or persistence.durable.load(.seq_cst) >= seen) return null;
        if (self.connection.transactionStatus() == 'T') return null;
        return seen;
    }

    /// A parked commit whose record is durable (or whose flush failed):
    /// publish it under the gate and release its kept reply. False while
    /// the flush is still pending.
    fn resumeCommit(self: *Client) !bool {
        if (self.commit_wait == 0) return true;
        const durable = persistence.durable.load(.seq_cst) >= self.commit_wait;
        if (!durable and !persistence.flush_failed.load(.acquire)) return false;
        const own = self.connection.stagedSequence() != 0;
        const published = published_through.load(.acquire) >= self.commit_wait;
        const failed = persistence.flush_failed.load(.acquire);
        if (own and self.commit_left and !failed) return false;
        releaseLane();
        // The flusher already published it (publishDurable): reply without
        // taking the writer gate again. A reply held for others' early
        // published commits (readsUndurable) fails with their flush.
        if (own and !published) {
            const done = self.settleCommit(failed or !group_flusher.started) catch |err| {
                self.unpark();
                return err;
            };
            // Still parked: the flusher publishes it when the reads of its
            // tables end, and wakes this reactor.
            if (!done) return false;
        }
        self.unpark();
        if ((!own and !durable) or self.connection.stagedCommitFailed()) return error.StorageUnavailable;
        try self.finishReply(self.pending_reply);
        return true;
    }

    /// Settle a parked commit before its connection goes away: the staged
    /// transaction must still publish (or fail) with its record.
    fn settleParkedCommit(self: *Client) void {
        if (self.commit_wait == 0) return;
        const own = self.connection.stagedSequence() != 0;
        self.unpark();
        releaseLane();
        if (own) _ = self.settleCommit(true) catch {};
    }

    fn unpark(self: *Client) void {
        self.commit_wait = 0;
        self.commit_left = false;
        if (self.commit_reactor) |reactor| _ = reactor.parked.fetchSub(1, .seq_cst);
        self.commit_reactor = null;
    }

    /// The protocol bookkeeping of one handled request, once its reply may
    /// be sent (after a staged commit is durable and published).
    fn finishReply(self: *Client, reply: Reply) !void {
        const output = self.output[self.output_len..];
        if (reply.consumed > self.input_len or reply.written > output.len) return error.InvalidReply;
        self.noteProtocolProgress(reply);
        if (reply.blocked) {
            // Only a parked COPY row consumes input (through that row).
            if (reply.written != 0 or !self.connection.blocked() or (reply.consumed != 0 and !self.connection.copyBlocked())) return error.InvalidReply;
            self.consume(reply.consumed);
            self.setBlocked(true);
            return;
        }
        // This request may have released row locks (commit, rollback,
        // savepoint release): reactors with lock waiters recheck them now
        // instead of at their next timed pass.
        wakeLockWaiters();
        if (reply.cancel) |key| cancelBackend(key);
        if (reply.consumed != 0) {
            self.consume(reply.consumed);
        } else if (reply.written == 0 and self.input_len == self.input.len and !self.queuedSimpleQuery()) return error.RequestTooLarge;
        self.output_len += reply.written;
        self.closing = reply.close;
        if (reply.start_tls and !reply.close) {
            if (tls_slots.len == 0 or self.transport != null) return error.InvalidReply;
            // MySQL SSLRequest: TLS records follow directly. TDS PRELOGIN:
            // the response leaves in plaintext, then the handshake is
            // carried in PRELOGIN packets.
            self.upgrade = if (self.protocol == .mssql) .tds_prelogin else .direct;
            if (self.output_len == 0) try self.attachUpgrade();
        }
    }

    /// Switch this MySQL/TDS connection to TLS once its plaintext output
    /// has drained. Input that already arrived is the client's handshake.
    fn attachUpgrade(self: *Client) !void {
        const framing = self.upgrade orelse return;
        self.upgrade = null;
        const slot = (@intFromPtr(self) - @intFromPtr(clients.ptr)) / @sizeOf(Client);
        const transport = try tls_slots[slot].openFramed(&tls_credentials, framing, self.protocol == .mssql);
        self.transport = transport;
        try transport.inject(self.input[self.input_start..][0..self.input_len]);
        std.crypto.secureZero(u8, self.input[self.input_start..][0..self.input_len]);
        self.input_start = 0;
        self.input_len = 0;
        try self.pullTls(transport);
    }

    /// Called without the gate after this client's commit was staged. A
    /// failed flush fails every staged commit (none is acknowledged; the
    /// clients are closed) and storage stays failed until restart. False,
    /// only without `wait`: a long read of a table the commit changed is
    /// running; the commit is left to the flusher.
    fn settleCommit(self: *Client, wait: bool) !bool {
        const target = self.connection.stagedSequence();
        const flushed = group_commit.wait(target);
        lockPublisher();
        defer unlockStore();
        const owner = self.connection.store;
        if (flushed) |_| {
            while (true) {
                const waiting = publishReady(owner, persistence.durable.load(.acquire));
                if (waiting == 0 or self.connection.stagedSequence() == 0) break;
                if (!wait) {
                    self.commit_left = true;
                    publication_left.store(true, .release);
                    group_flusher.signal.notify();
                    notification_sequence.store(owner.database.notificationSequence(), .release);
                    return false;
                }
                // Other writers run while this one waits; one of them may
                // publish the commit.
                excludeReaders(true, waiting);
            }
            notification_sequence.store(owner.database.notificationSequence(), .release);
            maybeCheckpoint();
        } else |err| {
            persistence.file.poison();
            owner.failStaged();
            monitor.event(.err, "wal_poisoned", .{ .reason = @errorName(err), .step = "group_commit_flush", .writes_disabled = true });
        }
        if (self.connection.stagedCommitFailed() or self.connection.stagedSequence() != 0) {
            // Settle synchronously if the flush raced a publication order
            // gap; any failure leaves the commit unacknowledged.
            if (self.connection.stagedSequence() != 0) owner.settleStaged() catch {};
            if (self.connection.stagedCommitFailed() or self.connection.stagedSequence() != 0) return error.StorageUnavailable;
        }
        return true;
    }

    /// The read lane's execution poll. Its statement timer, a cancel
    /// request and a gone peer each end the statement, and the client is
    /// told which (endRead): a passed timer before a cancel request that
    /// is pending as well, as PostgreSQL's ProcessInterrupts reports them
    /// and as ZPM's exclusive lane does. A poll that ends nothing does
    /// exactly what it did before the causes were told apart: one
    /// exchange of the cancel flag, the deadline test, the peer check.
    fn pollRead(raw:?*anyopaque) Raw.SqlError!void {
        const self:*Client=@ptrCast(@alignCast(raw.?));
        const requested=self.cancel_request.swap(0,.acq_rel);
        const canceled=requested!=0 and requested==self.cancel_key.load(.acquire);
        if(self.read_deadline) |deadline| if(monotonicClock()>=deadline) return self.endRead(.statement_timeout);
        if(canceled) return self.endRead(.cancel_request);
        if(self.peerGone()) return self.endRead(.peer_gone);
    }

    /// This request's statement ends here. ZPM words the cause in the
    /// worker's read context (never in the database's shared report); a
    /// gone peer gets no text. The first cause stands for the request: the
    /// deadline is left in the past, so every later poll of the request
    /// ends the statement again with the same words. A cancel request is
    /// consumed by the poll that sees it, and without this a caller that
    /// went on to another way of preparing the statement (the key-plan
    /// hint is tried before the ordinary prepare) would run it.
    fn endRead(self: *Client, cause: Store.Connection.DetachedEnding) Raw.SqlError {
        const first = if (self.read_deadline == read_ended) self.read_ending else cause;
        self.read_ending = first;
        self.read_deadline = read_ended;
        return Store.Connection.detachedEnding(self.reader.?.context.?, first);
    }

    /// A statement whose client closed the connection is canceled at an
    /// execution checkpoint exactly as a CancelRequest cancels it (57014):
    /// its work stops and its resources are released; the reactor then
    /// sees the close and ends the session (rolling back any block). The
    /// socket is asked without consuming pipelined input (ZPM
    /// tcp_server.peerClosed), first after peer_check_delay_ns of
    /// execution and then at most every peer_check_interval_ns.
    fn peerGone(self: *Client) bool {
        // A clock read on every execution poll cost more than the checks
        // it guards (a 1M-row scan polls thousands of times: ~10% of its
        // user time in vDSO clock reads): look at the clock every
        // peer_poll_stride polls only.
        self.peer_polls +%= 1;
        if (self.peer_polls % peer_poll_stride != 0) return false;
        const now = monotonicClock();
        if (now < self.peer_check_at) return false;
        self.peer_check_at = now + peer_check_interval_ns;
        // The second check: this statement has run for 60 ms.
        self.peer_checks +|= 1;
        self.stateReads();
        if (self.peer_checks > 1) if (current_reactor) |here| here.lendClients();
        if (self.protocol == .mssql) return self.attentionArrived();
        return tcp.peerClosed(self.socket) and !self.terminateQueued();
    }

    /// The client of a running TDS statement sent an Attention, or is gone:
    /// either ends the statement. An Attention comes on the connection
    /// itself, behind the request, so the input is read here (peerGone's
    /// timing). The session copied its request before it ran anything: the
    /// input can move.
    fn attentionArrived(self: *Client) bool {
        if (self.input_len == self.input.len) return tcp.peerClosed(self.socket) or self.noteAttention();
        if (self.transport) |transport| {
            _ = transport.receive(self.socket) catch return true;
            self.pullTls(transport) catch return true;
            if (transport.peer_closed) return true;
        } else {
            if (self.input_start != 0) {
                std.mem.copyForwards(u8, self.input[0..self.input_len], self.input[self.input_start..][0..self.input_len]);
                self.input_start = 0;
            }
            const received = tcp.recv(self.socket, self.input[self.input_len..]) catch return true;
            if (received) |count| {
                if (count == 0) return true;
                self.input_len += count;
            }
        }
        return self.noteAttention();
    }

    /// Whether a whole Attention packet (type 6) is in the input, behind
    /// the packets before it. The session is told: it ends the request
    /// quietly and answers the packet when it reaches it.
    fn noteAttention(self: *Client) bool {
        var rest = self.input[self.input_start..][0..self.input_len];
        while (rest.len >= 8) {
            const size = std.mem.readInt(u16, rest[2..4], .big);
            if (size < 8 or size > rest.len) return false;
            if (rest[0] == 6) {
                self.session.mssql.noteAttention();
                return true;
            }
            rest = rest[size..];
        }
        return false;
    }

    /// A client that sent Terminate before closing (a fire-and-forget
    /// statement) has not abandoned it: PostgreSQL finishes the statement
    /// and then reads the Terminate.
    fn terminateQueued(self: *const Client) bool {
        if (self.protocol != .postgres) return false;
        var rest = self.input[self.input_start..][0..self.input_len];
        while (rest.len >= 5) {
            if (rest[0] == 'X') return true;
            const size = std.mem.readInt(u32, rest[1..5], .big);
            if (size < 4 or size >= rest.len) return false;
            rest = rest[size + 1 ..];
        }
        return false;
    }

    /// A read still running at a peer check (10 ms and later) tells the
    /// gate which tables it reads, once: commits to other tables no longer
    /// wait for it. Shorter reads do nothing here and are waited for, which
    /// takes no longer than they do. Lazy blocks never state anything: a
    /// writer registers their snapshots when they are out.
    fn stateReads(self: *Client) void {
        if (self.reads_stated or !parallel or current_reactor == null or self.connection.transactionStatus() != 'I') return;
        const context = self.connection.read_context orelse return;
        const reader = self.reader orelse return;
        self.reads_stated = true;
        data_gate.declare(reader.slot, context.readScope() orelse return);
    }

    fn startPeerChecks(self: *Client) void {
        self.peer_check_at = activityClock() + peer_check_delay_ns;
        self.peer_polls = 0;
        self.peer_checks = 0;
        self.reads_stated = false;
    }
    /// BEGIN / START TRANSACTION, and the COMMIT or ROLLBACK of a lazy
    /// block, as one simple Query: answered under the shared gate without
    /// the exclusive lane (ZPM lazy transaction blocks). A block that needs
    /// a transaction slot gets it on its first serialized statement.
    fn dispatchLazyControl(self: *Client) !bool {
        if (!parallel or self.protocol != .postgres) return false;
        const reader = self.reader orelse return false;
        const session = &self.session.postgres;
        const input = self.input[self.input_start..][0..self.input_len];
        const control = session.detachedControl(input) orelse return false;
        if (self.output.len - self.output_len < try session.requiredCapacity()) return false;
        data_gate.lockRead(reader.slot);
        defer data_gate.unlockRead(reader.slot);
        const reply = (try session.handleDetachedControl(&self.connection, control, self.output[self.output_len..])) orelse return false;
        if (reply.consumed > self.input_len) return error.InvalidReply;
        self.consume(reply.consumed);
        self.output_len += reply.written;
        reactor_stats.lazy += 1;
        monitor.count(&monitor.counters.detached_statements);
        // The block's idle-in-transaction timer, as after any request.
        self.idle_transaction_deadline = null;
        self.idle_transaction_after_flush_ms = session.idleTransactionTimeout(&self.connection);
        return true;
    }

    /// `fresh`: a cancel request left from before this request is still to
    /// be dropped (cleared here once it is).
    fn dispatchRead(self:*Client, prepared_only: bool, fresh: *bool) !bool {
        if ((!parallel and !inline_postgres) or self.protocol != .postgres or
            !self.connection.detachedReadEligible()) return false;
        const session=&self.session.postgres;
        const input=self.input[self.input_start..][0..self.input_len];
        // Autocommit or a lazy block (its fused read takes the block's
        // snapshot and records the table for ACCESS SHARE).
        const key_exchange = if (self.connection.store.max_query_work == 0 and self.connection.settings.statement_timeout_ms == 0 and
            (self.connection.transactionStatus() == 'I' or self.connection.lazyReadable()))
            session.detachedKeyExchange(input)
        else
            null;
        // The inline reactor replaces the socket loop, while ordinary
        // statements still use its established serialized SQL semantics.
        if (inline_postgres and (key_exchange == null or self.connection.transactionStatus() != 'I')) return false;
        if (prepared_only) {
            const exchange = key_exchange orelse return false;
            // A single complete exchange can reply immediately. Leave batches
            // to serve(), which can combine their replies in one socket write.
            if (exchange.consumed != input.len) return false;
        }
        const candidate = if (key_exchange != null) PG.DetachedCandidate.metadata else
            session.detachedCandidate(input) orelse return false;
        const source:?[]const u8=switch(candidate){.metadata=>null,.describe,.execute=>|text|text};
        if(source) |text| {
            if(!Raw.queryCandidate(text)) return false;
        }
        const required=try session.requiredCapacity();
        if(self.output.len-self.output_len<required) return false;
        const reader=self.reader orelse return false;
        if (prepared_only) {
            // Readiness dispatch never provisions scratch or parks behind a
            // writer. The owning reactor will retry during normal service.
            if (reader.context == null or !data_gate.tryLockRead(reader.slot)) return false;
        } else {
            if(reader.context==null and monotonicClock()<reader.retry_at) return false;
            reader.provision() catch {reader.retry_at=monotonicClock()+1000000000;return false;};
            // Lazy transaction blocks (round 3) read here: their BEGIN and
            // COMMIT are answered under the shared gate (dispatchLazyControl).
            // A block that took a transaction slot keeps the serialized lane.
            // PERF-05 measured reads of slotted blocks on this lane while
            // BEGIN and COMMIT took the exclusive lane: each block switched
            // the gate writer -> reader -> writer, -9..14% at 16 clients.
            if (self.connection.transactionStatus() != 'I' and !self.connection.lazyReadable()) return false;
            // Before the gate, not after it: a cancel that arrives while
            // this read waits for a writer is for this read.
            if (fresh.*) {
                self.cancel_request.store(0,.release);
                fresh.* = false;
            }
            data_gate.lockRead(reader.slot);
        }
        defer data_gate.unlockRead(reader.slot);
        if (self.connection.store.database.detachedReadsBlocked()) return false;
        if (self.connection.transactionStatus() != 'I') {
            // Re-checked under the gate: a writer may have materialized the
            // block meanwhile. While a writer statement is in progress (it
            // yields the gate at checkpoints) a lazy block reads serialized,
            // so its snapshot and ACCESS SHARE are registered before the
            // writer can reclaim versions or take ACCESS EXCLUSIVE.
            if (!self.connection.lazyReadable() or writer_active.load(.acquire)) return false;
        }
        const context=reader.context.?;
        // --reactor-stats: preparation, execution and encoding of the read.
        const session_start = if (reactor_stats_enabled) monotonicClock() else 0;
        defer if (reactor_stats_enabled) {
            reactor_stats.session_ns += @intCast(@max(monotonicClock() - session_start, 0));
        };
        // The connection lends its retained PK plans for this request.
        if (comptime @hasField(Raw.ReadContext, "primary_key_cache")) context.primary_key_cache = self.connection.primaryKeyPlans();
        // Protocol Describe may lend stack-local interpolation text. No plan
        // or source reference survives the complete codec call or worker reuse.
        defer {context.prepared=null;context.preparation_error=null;context.database=null;context.source=&.{};reader.releaseValues();reader.settleWork();
            if (comptime @hasField(Raw.ReadContext, "primary_key_cache")) context.primary_key_cache = null;}
        self.connection.execution.reset(self.connection.store.max_query_work);
        self.connection.execution.context=self;self.connection.execution.poll=pollRead;
        running_control = &self.connection.execution;
        self.read_deadline=if(self.connection.settings.statement_timeout_ms==0) null else monotonicClock()+@as(i64,self.connection.settings.statement_timeout_ms)*1000000;
        self.startPeerChecks();
        // The retained key projection contains only direct columns. Even a
        // cache miss here hands off an ordinary Bind, which evaluates no SQL.
        const statement_us = if (key_exchange == null) wallClock() else null;
        context.session=self.connection.detachedReadSession(&self.connection.execution,statement_us);
        context.dialect=.postgres;
        // A lazy REPEATABLE READ block reads at its first statement's csn.
        const snapshot: Raw.Snapshot = .{.csn=self.connection.detachedReadCsn(self.connection.store.database.csn)};
        var prepared_primary_key = false;
        if (comptime @hasDecl(PG, "detachedPrimaryKey") and @hasDecl(Raw.ReadContext, "preparePrimaryKey")) {
            // A failed hint must not spend a second parse budget on queries
            // running under an explicit work limit. The normal lane owns them.
            if (self.connection.store.max_query_work == 0) if (session.detachedPrimaryKey(input)) |key| {
                const data_type: ?sql.DataType = switch (key.oid) {
                    20 => .integer,
                    21 => .smallint,
                    23 => .integer32,
                    else => null,
                };
                if (data_type) |ty| prepared_primary_key = context.preparePrimaryKey(&self.connection.store.database,key.source,snapshot,ty) catch false;
            };
        }
        var prepared=true;
        if (!prepared_primary_key) if(source) |text| self.connection.prepareDetachedRead(context, text, snapshot, session.result.boundRows()) catch |err| switch (err) {
            error.QueryCanceled,error.QueryWorkLimit=>{prepared=false;},
            else=>return false,
        };
        // Responses spanning socket drains need a transaction-owned snapshot.
        // Detached contexts are borrowed only for the current codec call.
        if (prepared and context.requiresResultStreaming(session.result.cells.len)) return false;
        // Dynamic named-zone resolution retains the existing serialized cache
        // ownership. Typed temporal values use the immutable session zone.
        if(source!=null and prepared and !prepared_primary_key and context.needsZoneResolver()) return false;
        self.connection.read_context=context;self.connection.running_statement=true;
        defer {self.connection.read_context=null;self.connection.running_statement=false;self.read_deadline=null;}
        const output=self.output[self.output_len..];
        var fused_reply = if (key_exchange) |exchange|
            try session.handleDetachedKeyExchange(&self.connection, exchange, output)
        else
            null;
        if (inline_postgres and !prepared_only and fused_reply == null) {
            const exchange = key_exchange orelse return false;
            // The serialized Bind path does not populate detached plans.
            // Train this cache only after the fused lookup reports a miss.
            // A failed bind of a PK plan leaves the whole exchange to SQL.
            const parameter: sql.DataType = switch (exchange.key.oid) {
                20 => .integer,
                21 => .smallint,
                23 => .integer32,
                else => return false,
            };
            if (!(context.preparePrimaryKey(&self.connection.store.database, exchange.key.source, snapshot, parameter) catch false))
                return false;
            fused_reply = try session.handleDetachedKeyExchange(&self.connection, exchange, output);
        }
        if ((prepared_only or inline_postgres) and fused_reply == null) return false;
        const reply = if (fused_reply) |completed| completed else if (prepared_primary_key)
            try session.handleDetachedExecuteSync(&self.connection, input, output)
        else if (candidate == .describe and comptime @hasDecl(PG, "handleDetachedDescribeExecuteSync"))
            // Describe, Execute and Sync of one portal share the plan bound
            // above: Describe copies its row description (round 3).
            try session.handleDetachedDescribeExecuteSync(&self.connection, input, output)
        else
            try session.handle(&self.connection, input, output);
        if(reply.consumed>self.input_len or reply.written>output.len or reply.blocked or reply.cancel!=null) return error.InvalidReply;
        self.noteProtocolProgress(reply);
        if(reply.consumed!=0) self.consume(reply.consumed) else if(self.input_len==self.input.len) return error.RequestTooLarge;
        if (mapped_local_plans.len != 0 and fused_reply != null and reply.consumed == input.len and
            self.output_len == 0 and self.transport == null and self.connection.transactionStatus() == 'I') {
            if (key_exchange) |exchange| self.publishLocalProjection(context, exchange, input, output[0..reply.written], snapshot);
        }
        self.output_len+=reply.written;self.closing=reply.close;
        // noteProtocolProgress already records the idle timer just as the
        // serialized lane does. flush arms it when ReadyForQuery drains.
        return true;
    }

    fn noteProtocolProgress(self: *Client, reply: anytype) void {
        if (self.protocol != .postgres or (reply.consumed == 0 and reply.written == 0 and !reply.blocked)) return;
        // Detached metadata/reads enter the same command cycle as the regular
        // path. Parse/Flush are active until Sync, even in a read-only block.
        self.idle_transaction_deadline = null;
        self.idle_transaction_after_flush_ms = if (reply.close) 0 else
            self.session.postgres.idleTransactionTimeout(&self.connection);
    }

    fn consume(self: *Client, count: usize) void {
        if (mapped_local_plans.len != 0) {
            self.ordinary_bytes +|= count;
            self.localPlan().clear();
        }
        self.input_len -= count;
        self.input_start += count;
        if (self.input_len == 0) self.input_start = 0;
    }

    fn localPlan(self: *Client) *LocalProjection {
        const slot = (@intFromPtr(self) - @intFromPtr(clients.ptr)) / @sizeOf(Client);
        return &mapped_local_plans[slot];
    }

    fn publishLocalProjection(self: *Client, context: *const Raw.ReadContext, exchange: PG.DetachedKeyExchange,
        input: []const u8, response: []const u8, snapshot: Raw.Snapshot) void {
        if (exchange.key.oid != 23) return;
        const value = exchange.localRequest(input) orelse return;
        const epoch = (mapped_table_epoch orelse return).observe() orelse return;
        const port = self.peer_port orelse return;
        const cookie = tcp.socketCookie(self.socket) orelse return;
        const view = context.cachedPackedPrimaryKeyView(&self.connection.store.database, exchange.key.source, snapshot, .integer32) orelse return;
        if (view.columns.len == 0 or view.columns.len > pg.local_key.columns_max) return;
        const key = view.bank.field(view.bank.primary_column) orelse return;
        if (key.encoding != .integer or key.encoding.integer != 4) return;
        var columns: [pg.local_key.columns_max]pg.local_key.Column = @splat(.{});
        for (view.columns, 0..) |column, index| {
            const projected = view.bank.field(column) orelse return;
            if (projected.encoding == .integer) {
                const format_index = if (exchange.formats.len == 2) 1 else index * 2 + 1;
                if (format_index >= exchange.formats.len or exchange.formats[format_index] != 1) return;
            }
            columns[index] = toWireColumn(projected);
        }
        if (!pg.local_key.canonicalResponse(response, columns[0..view.columns.len])) return;
        const layout = view.bank.mappedLayout(mapped_store_bytes) orelse return;
        self.localPlan().publish(.{
            .arena_epoch = epoch,
            .snapshot = snapshot.csn,
            .backend_cookie = cookie,
            .peer_port = @intCast(port),
            .consumed = self.ordinary_bytes,
            .column_count = @intCast(view.columns.len),
            .key = toWireColumn(key),
            .request = value,
            .layout = layout,
            .columns = columns,
        });
    }

    fn toWireColumn(field: anytype) pg.local_key.Column {
        var result: pg.local_key.Column = .{
            .offset = @intCast(field.offset),
            .bitmap_byte = @intCast(field.present_byte),
            .bitmap_mask = field.present_mask,
        };
        switch (field.encoding) {
            .integer => |width| result.width = width,
            .text => |format| {
                result.text_prefix = format.length_bytes;
                result.text_capacity = @intCast(format.inline_bytes);
            },
        }
        return result;
    }

    fn admitLocalProjection(self: *Client) void {
        if (comptime FlowRegistry == void) return;
        const registry = local_flows orelse return;
        if (self.input_len != 0 or self.blocked or self.ordinary_bytes <= self.local_admission) return;
        const slot = self.localPlan();
        const sequence = @atomicLoad(u64, &slot.sequence, .monotonic);
        if (sequence == 0 or sequence & 1 != 0 or slot.plan.consumed != self.ordinary_bytes) return;
        if (!(mapped_table_epoch orelse return).current(slot.plan.arena_epoch)) return;
        const offset = @intFromPtr(slot) - @intFromPtr(mapped_store_bytes.ptr);
        const flow = &registry.entries[slot.plan.peer_port];
        _ = flow.admit(slot.plan.backend_cookie, slot.plan.consumed, offset, &self.local_admission);
    }

    fn noteLocalActivity(self: *Client, now: i64) void {
        if (comptime FlowRegistry == void) return;
        const registry = local_flows orelse return;
        if (self.local_admission == 0) return;
        const port = self.peer_port orelse return;
        const flow = &registry.entries[@intCast(port)];
        const plan = self.localPlan();
        if (@atomicLoad(u64, &flow.backend, .acquire) != plan.plan.backend_cookie) return;
        const count = @atomicLoad(u64, &flow.direct, .monotonic);
        if (count == self.local_direct_seen) return;
        self.local_direct_seen = count;
        self.touched = now;
    }

    fn armIdleTimeoutAfterFlush(self: *Client) void {
        if (self.closing or self.idle_transaction_after_flush_ms == 0 or
            (self.protocol == .postgres and self.session.postgres.continuingResponse())) return;
        self.idle_transaction_deadline = monotonicClock() +|
            (@as(i64, self.idle_transaction_after_flush_ms) * 1000000);
        self.idle_transaction_after_flush_ms = 0;
    }

    fn flush(self: *Client) !void {
        // A parked commit's reply was encoded after the output queued
        // before it (earlier results of the same request): all of it stays
        // in place, unsent, until the commit is durable (resumeCommit).
        if (self.commit_wait != 0) return;
        if (self.transport) |transport| {
            const result = try transport.flush(self.socket, self.output[self.output_sent..self.output_len], self.closing);
            if (result.sent) self.touched = monotonicClock();
            self.output_sent += result.accepted;
            if (self.output_sent == self.output_len and !transport.needsWrite()) {
                self.output_len = 0;
                self.output_sent = 0;
                if (self.closing and transport.close_queued) {
                    self.close();
                } else self.armIdleTimeoutAfterFlush();
            }
            return;
        }
        if (self.output_len != 0) {
            reactor_stats.sends += 1;
            const sent = try tcp.send(self.socket, self.output[self.output_sent..self.output_len]) orelse {
                reactor_stats.partial_sends += 1;
                return;
            };
            if (sent == 0) return error.SendFailed;
            self.output_sent += sent;
            reactor_stats.send_bytes += sent;
            self.touched = activityClock();
            if (self.output_sent == self.output_len) {
                self.output_len = 0;
                self.output_sent = 0;
                if (reactor_stats_enabled) self.noteResponse();
            } else reactor_stats.partial_sends += 1;
        }
        if (self.output_len != 0) return;
        if (self.closing) {
            self.close();
            return;
        }
        if (self.upgrade != null) return self.attachUpgrade();
        // ReadyForQuery enters the idle read phase only once output drains.
        self.armIdleTimeoutAfterFlush();
        self.admitLocalProjection();
    }

    /// --reactor-stats: a response's last byte reached the kernel.
    fn noteResponse(self: *Client) void {
        reactor_stats.responses += 1;
        if (self.request_at != 0) {
            const now = monotonicClock();
            reactor_stats.response_ns += @intCast(@max(now - self.request_at, 0));
            // Pipelined requests still buffered start their clock now.
            self.request_at = if (self.input_len != 0) now else 0;
        }
    }

    fn pullTls(self: *Client, transport: *postgres_tls.Transport) !void {
        if (self.closing) return;
        if (self.input_start != 0) {
            std.mem.copyForwards(u8, self.input[0..self.input_len], self.input[self.input_start..][0..self.input_len]);
            self.input_start = 0;
        }
        const established = transport.established();
        self.input_len += try transport.pull(self.input[self.input_len..]);
        if (!established and transport.established() and self.protocol == .postgres) {
            // The same leaf was sent by this completed TLS exchange. The
            // PostgreSQL codec must see the binding before any startup bytes.
            try self.session.postgres.configureChannelBinding(tls_credentials.endpoint(), false);
        }
    }

    /// Nothing left for a full reactor pass: active, no buffered input or
    /// unsent output, no lock wait, not closing, plaintext. Its wait set
    /// entry (read interest only) is what a full pass would build.
    fn settled(self: *const Client) bool {
        if (self.continuingResponse()) return false;
        return self.socket != tcp.invalid_socket and self.state.load(.monotonic) == 2 and self.input_len == 0 and self.commit_wait == 0 and
            self.output_len == 0 and !self.blocked and !self.closing and (if (self.transport) |transport| transport.quiescent() else true);
    }

    /// Between two turns nothing of a client is tied to its reactor except
    /// the counts Reactor.handOver moves. Left where it is: a client whose
    /// result is still being produced, a TLS handshake, and a connection
    /// with kernel-side plans.
    fn movable(self: *const Client) bool {
        if (self.closing or self.upgrade != null or mapped_local_plans.len != 0) return false;
        if (self.continuingResponse() or self.queuedSimpleQuery()) return false;
        return if (self.transport) |transport| transport.established() else true;
    }

    fn wantsRead(self: *const Client) bool {
        if (self.output_len != 0 or self.input_len == self.input.len) return false;
        if (self.transport) |transport| return !self.closing and transport.canRead();
        return true;
    }

    fn wantsWrite(self: *const Client) bool {
        if (self.commit_wait != 0) return false;
        if (self.output_len != 0) return true;
        if (self.transport) |transport| return self.closing or transport.needsWrite();
        return false;
    }

    fn receive(self: *Client) !void {
        if (!self.wantsRead()) return;
        if (self.transport) |transport| {
            if (try transport.receive(self.socket)) self.touched = monotonicClock();
            return;
        }
        // Compact once per socket read, not once per pipelined packet.
        if (self.input_start != 0) {
            std.mem.copyForwards(u8, self.input[0..self.input_len], self.input[self.input_start..][0..self.input_len]);
            self.input_start = 0;
        }
        if (try tcp.recv(self.socket, self.input[self.input_len..])) |received| {
            if (received == 0) return error.EndOfStream;
            self.input_len += received;
            self.touched = activityClock();
            reactor_stats.recv_data += 1;
            if (reactor_stats_enabled and self.request_at == 0) self.request_at = monotonicClock();
        } else reactor_stats.recv_empty += 1;
    }

    /// Readability starts a bounded protocol turn for a single, already
    /// recognized read. The regular reactor retains fragmented and pipelined
    /// exchanges, TLS, and connections with pending session control work.
    fn receiveReady(self: *Client) !void {
        const empty = self.input_len == 0;
        try self.receive();
        try self.dispatchReceived(empty);
    }

    /// The bounded protocol turn after a receive into a buffer that was
    /// `empty` before it (receiveReady, or a reactor spin probe).
    fn dispatchReceived(self: *Client, empty: bool) !void {
        if (!empty or self.input_len == 0 or self.transport != null or self.output_len != 0 or self.commit_wait != 0 or
            self.closing or self.blocked or self.cancel_request.load(.acquire) != 0 or self.sessionDeadline() != null)
            return;
        const owner = self.reader;
        var fresh = true;
        if (owner) |reader| execution_activity.enter(reader.slot);
        const dispatched = self.dispatchRead(true, &fresh);
        if (owner) |reader| execution_activity.leave(reader.slot);
        if (try dispatched) {
            reactor_stats.fast += 1;
            monitor.count(&monitor.counters.detached_statements);
            if (!self.closing and self.terminateRequested()) self.applyTerminate(0);
            try self.flush();
        }
    }

    /// Dispatches at most 32 buffered packets, then flushes. Returns true
    /// when packets remain buffered (the reactor should poll without waiting).
    fn serve(self: *Client) bool {
        if (self.transport) |transport| {
            self.pullTls(transport) catch { self.close(); return false; };
            if (!transport.established()) {
                self.flush() catch self.close();
                return self.socket != tcp.invalid_socket and transport.more and !transport.needsWrite();
            }
        }
        if (self.commit_wait != 0) {
            const owner = self.reader;
            if (owner) |reader| execution_activity.enter(reader.slot);
            const resumed = self.resumeCommit();
            if (owner) |reader| execution_activity.leave(reader.slot);
            if (resumed) |done| {
                // Still flushing: the flusher wakes this reactor's wait.
                if (!done) return false;
            } else |err| {
                releaseLane();
                dispatchFailed(self, err);
                self.close();
                return false;
            }
        }
        if (!self.closing and self.terminateRequested()) self.applyTerminate(self.output_len);
        reactor_stats.turns += 1;
        var frames: usize = 0;
        while (frames < 32) : (frames += 1) {
            // Readers queued behind the lane get it back at least as often
            // as a statement's own execution checkpoints yield it (RB-12).
            if (lane_held and monotonicClock() >= next_reader_yield) releaseLane();
            if (self.sessionDeadline() != null) {
                releaseLane();
                self.expireSessionTimeout(monotonicClock());
            }
            if (self.socket == tcp.invalid_socket) return false;
            const before = self.input_len;
            const previous_output = self.output_len;
            // Dispatch may close/reset this client. Retain the reactor owner
            // so its activity is always cleared, including error/close paths.
            const owner = self.reader;
            if (owner) |reader| execution_activity.enter(reader.slot);
            const dispatched = self.dispatch();
            if (owner) |reader| execution_activity.leave(reader.slot);
            dispatched catch |err| {
                releaseLane();
                dispatchFailed(self, err);
                self.close();
                return false;
            };
            if (!self.login_logged) observeLogin(self);
            if (!self.closing and self.terminateRequested()) {
                releaseLane();
                self.applyTerminate(previous_output);
                break;
            }
            self.noteUsage();
            if (self.blocked or (before == self.input_len and previous_output == self.output_len) or self.closing) break;
        }
        // The lane a frame kept is released before anything else locks.
        releaseLane();
        if (self.transport) |transport| {
            if (transport.peer_closed) {
                if (self.blocked) { self.close(); return false; }
                if (self.input_len == 0 or
                    (frames < 32 and self.output_len == 0 and !transport.needsWrite()))
                    self.closing = true;
            }
        }
        self.deliverNotifications();
        self.flush() catch {
            self.close();
            return false;
        };
        if (self.socket == tcp.invalid_socket) return false;
        if (self.transport) |transport| {
            if (!self.closing and !transport.needsWrite()) {
                if (transport.peer_closed and self.input_len != 0 and self.output_len == 0) return true;
                if (transport.more and self.input_len < self.input.len) return true;
            }
        }
        if (self.deferred) {
            // Tried again on the reactor's next timed pass, at most 10 ms on.
            self.touched = pass_clock;
            return false;
        }
        const continuing_query = self.continuingResponse();
        const more_input = frames == 32 and self.input_len != 0;
        self.releaseIdlePages();
        return !self.blocked and self.output_len == 0 and (more_input or continuing_query or self.queuedSimpleQuery());
    }

    fn noteUsage(self: *Client) void {
        self.output_high = @max(self.output_high, self.output_len);
        // Rows are counted at the default result width: a wide row takes
        // its cells' worth of default-width rows (ZPM sizes rows by width).
        const cells = switch (self.session) {
            .postgres => |*session| session.result.row_count * session.result.row_width,
            .mysql => |*session| session.result.row_count * session.result.row_width,
            .mssql => |*session| session.result.row_count * session.result.row_width,
        };
        const rows = std.math.divCeil(usize, cells, Raw.Result.default_width) catch unreachable;
        self.result_rows_high = @max(self.result_rows_high, rows);
        const values = switch (self.session) {
            .postgres => |*session| session.result.values.used,
            .mysql => |*session| session.result.values.used,
            .mssql => |*session| session.result.values.used,
        };
        self.result_values_high = @max(self.result_values_high, values);
    }

    /// PERF-16: once a large result has been sent and nothing can read the
    /// result storage again before rewriting it, return the pages beyond the
    /// admission charge to the OS. Idle pooled connections then stay near
    /// their charge instead of ratcheting to their largest result.
    /// Only after the connection has been idle for idle_release_ns (round 3):
    /// releasing right after every response made each large query fault its
    /// result pages back in. A 1,000-row result of dbMeter's filter case is
    /// about 2 MB of result rows, and refaulting it cost ~1.3 ms of kernel
    /// time per query, more than the query itself.
    fn releaseIdlePages(self: *Client) void {
        if (self.socket == tcp.invalid_socket or self.output_len != 0 or self.closing or self.blocked) return;
        const output_over = self.output_high > client_output_charge and self.output_region.memory.bytes.len > client_output_charge;
        // Large out-of-line values of a result live after its rows (value
        // heap lane): a result that used more than the response charge of
        // them returns those pages too.
        const result_over = (self.result_rows_high > client_result_charge_rows or self.result_values_high > client_output_charge) and
            self.protocol == .postgres and self.session.postgres.resultStorageIdle();
        if (!output_over and !result_over) return;
        // Active: keep the pages, charged to the ledger as a surplus.
        if (activityClock() - self.touched < idle_release_ns and self.surplus.cover(self.residentSurplus())) return;
        if (output_over) {
            const keep = client_output_charge;
            const len = self.output_region.memory.bytes.len - keep;
            self.output_region.memory.discard(keep, len) catch {};
            noteReleased(@min(len, self.output_high - keep));
            self.output_high = 0;
        }
        if (result_over) {
            const keep = client_result_charge_rows * Raw.Result.default_row_bytes;
            if (self.result_region.memory.bytes.len > keep) {
                self.result_region.memory.discard(keep, self.result_region.memory.bytes.len - keep) catch {};
                noteReleased(self.result_rows_high * Raw.Result.default_row_bytes -| keep + self.result_values_high);
            }
            self.result_rows_high = 0;
            self.result_values_high = 0;
        }
        self.surplus.drop();
    }

    /// Bytes of result and response pages resident beyond their charges.
    fn residentSurplus(self: *const Client) u64 {
        const result_keep = client_result_charge_rows * Raw.Result.default_row_bytes;
        const rows = self.result_rows_high * Raw.Result.default_row_bytes + self.result_values_high;
        return (rows -| result_keep) + (self.output_high -| client_output_charge);
    }
};
// The store, its persistence and the pre-startup queue live in all-zero
// backing (.bss in every build mode; `undefined` would be 0xaa bytes in
// Debug) and get their defaults at startup (resetGlobals, ZPM mem_init):
// `.{}` would embed each type's default image in the executable
// (test_reviewer_runtime), and a zero fill would make all of the store
// resident at once.
//
// Native SB0 caps an image (code, data and .bss) at 124 MiB and the store
// alone is larger at the hosted profile, so there the three live in one
// page_region reservation (the kernel's memory objects, zero-filled like
// .bss) taken by the first resetGlobals; the pointers are set then.
const globals_in_region = @import("builtin").os.tag == .sb0;
const store_bytes = if (globals_in_region) 0 else @sizeOf(Store);
const persistence_bytes = if (globals_in_region) 0 else @sizeOf(Persistence);
const overflow_bytes = if (globals_in_region) 0 else @sizeOf([capacity + 4]OverflowCancel);
var store_memory: [store_bytes]u8 align(@alignOf(Store)) = @splat(0);
var persistence_memory: [persistence_bytes]u8 align(@alignOf(Persistence)) = @splat(0);
var overflow_memory: [overflow_bytes]u8 align(@alignOf(OverflowCancel)) = @splat(0);
var store: *Store = if (globals_in_region) undefined else @ptrCast(&store_memory);
var persistence: *Persistence = if (globals_in_region) undefined else @ptrCast(&persistence_memory);
var globals_fresh = true;
var globals_region: pages.Region = .{};

/// SB0: the store, persistence and overflow queue in one reservation.
fn reserveGlobals() !void {
    const persistence_at = std.mem.alignForward(usize, @sizeOf(Store), @alignOf(Persistence));
    const overflow_at = std.mem.alignForward(usize, persistence_at + @sizeOf(Persistence), @alignOf(OverflowCancel));
    globals_region = try pages.reserve(overflow_at + @sizeOf([capacity + 4]OverflowCancel));
    const base = globals_region.bytes.ptr;
    store = @ptrCast(@alignCast(base));
    persistence = @ptrCast(@alignCast(base + persistence_at));
    overflow_cancels = @ptrCast(@alignCast(base + overflow_at));
}

/// Defaults of the large globals, without a default image. The first call
/// of the process finds them still all zero (.bss) and writes only their
/// non-zero defaults (initFresh); a later one resets them in place.
fn resetGlobals() !void {
    if (globals_in_region and globals_fresh) try reserveGlobals();
    if (globals_fresh) {
        store.initFresh();
        Store.mem_init.initFresh(Persistence, persistence);
        for (overflow_cancels) |*pending| Store.mem_init.initFresh(OverflowCancel, pending);
    } else {
        store.initInPlace();
        Store.mem_init.initInPlace(Persistence, persistence);
        for (overflow_cancels) |*pending| Store.mem_init.initInPlace(OverflowCancel, pending);
    }
    globals_fresh = false;
}
var checkpoint_every: u64 = 0;
var checkpoint_keep: usize = 2;
pub const max_checkpoint_keep = @import("persistence.sig").max_keep;
pub const default_checkpoint_inline_rows: u64 = 4096;
var checkpoint_inline_rows: u64 = default_checkpoint_inline_rows;
var last_checkpoint_attempt: u64 = 0;

/// Group commit (PERF-03/04). Commits staged under the gate wait here,
/// without the gate. One waiter at a time flushes everything appended so
/// far (one fsync for every commit that arrived before it started); the
/// others wait for it and re-check. Checkpoint rotation, which replaces the
/// WAL handle, holds `mutex` and runs only while no flush is in flight.
const GroupCommit = struct {
    mutex: threads.Mutex = .{},
    signal: threads.Signal = .{},
    flushing: bool = false,

    fn wait(self: *GroupCommit, target: u64) !void {
        while (true) {
            if (persistence.durable.load(.acquire) >= target) return;
            if (persistence.flush_failed.load(.acquire)) return error.StorageUnavailable;
            const epoch = self.signal.epoch.load(.acquire);
            self.mutex.lock();
            if (self.flushing) {
                self.mutex.unlock();
                self.signal.wait(epoch, 50);
                continue;
            }
            if (persistence.durable.load(.acquire) >= target) {
                self.mutex.unlock();
                return;
            }
            self.flushing = true;
            self.mutex.unlock();
            const flushed = persistence.flushConcurrent();
            self.mutex.lock();
            self.flushing = false;
            self.mutex.unlock();
            self.signal.notify();
            wakeParkedCommits();
            _ = try flushed;
        }
    }
};
var group_commit: GroupCommit = .{};

/// After a flush (or a failed one): wake every reactor holding a parked
/// commit, so it publishes and replies without waiting out its poll.
fn wakeParkedCommits() void {
    for (reactors[0..reactor_count]) |*reactor| {
        if (reactor.parked.load(.seq_cst) != 0) reactor.waker.notify();
    }
}

/// Clients parked on a lock, over every reactor (setBlocked).
var lock_waiters: std.atomic.Value(u32) = .init(0);

/// After anything that may release row locks: wakes each reactor with a
/// client parked on a lock, so it rechecks the lock now rather than at the
/// end of its poll (a lock released by another reactor's commit used to
/// wait out up to 10 ms). One load when nobody waits.
/// A thread that still holds the store lock wakes them when it unlocks: a
/// reactor woken before that finds the lock busy, has used up its wakeup and
/// sleeps for its retry, which on Windows lasts a timer tick (15.6 ms).
fn wakeLockWaiters() void {
    if (lock_waiters.load(.seq_cst) == 0) return;
    if (statement_writer) {
        wake_after_unlock = true;
        return;
    }
    for (reactors[0..reactor_count]) |*reactor| {
        if (reactor.waiting.load(.seq_cst) != 0) reactor.waker.notify();
    }
}

/// wakeLockWaiters was called by this thread while it held the store lock.
threadlocal var wake_after_unlock: bool = false;

/// Right after this thread unlocked store_mutex.
fn wakeAfterUnlock() void {
    if (!wake_after_unlock) return;
    wake_after_unlock = false;
    wakeLockWaiters();
}

/// Group commit's flusher (with several reactors): flushes whatever is
/// appended and not yet durable, one fsync for every commit staged before
/// it starts, so reactors park commits instead of waiting in the flush.
const GroupFlusher = struct {
    thread: threads.Thread = .{},
    signal: threads.Signal = .{},
    started: bool = false,
    stop: std.atomic.Value(bool) = .init(false),
    stack: ?resource_budget.Token = null,
};
var group_flusher: GroupFlusher = .{};

fn startGroupFlusher() !void {
    if (!threads.available) return error.UnsupportedPlatform;
    const flusher = &group_flusher;
    flusher.stack = try memory_ledger.acquire(worker_budget_each);
    errdefer {
        memory_ledger.release(flusher.stack.?) catch @panic("lost group flusher grant");
        flusher.stack = null;
    }
    flusher.stop.store(false, .release);
    try flusher.thread.start(&groupFlusherEntry, null);
    flusher.started = true;
}

/// After every reactor is gone (no client can park a commit any more).
fn stopGroupFlusher() void {
    const flusher = &group_flusher;
    if (!flusher.started) return;
    flusher.stop.store(true, .release);
    flusher.signal.notify();
    flusher.thread.join() catch @panic("cannot release the group flusher");
    flusher.started = false;
    if (flusher.stack) |token| memory_ledger.release(token) catch @panic("lost group flusher grant");
    flusher.stack = null;
}

fn groupFlusherEntry(_: ?*anyopaque) void {
    const flusher = &group_flusher;
    while (!flusher.stop.load(.acquire)) {
        const epoch = flusher.signal.epoch.load(.acquire);
        const upto = persistence.appended.load(.acquire);
        if (upto > persistence.durable.load(.acquire) and !persistence.flush_failed.load(.acquire)) {
            // A failure is recorded in flush_failed: each parked commit
            // then settles as failed (settleCommit).
            group_commit.wait(upto) catch {};
            publishDurable();
            continue;
        }
        if (publication_left.load(.acquire) or stuck_publication.due()) {
            publishDurable();
            continue;
        }
        // A departing reader does not signal this thread: look every
        // millisecond while a commit waits for one.
        flusher.signal.wait(epoch, if (stuck_publication.scope != 0) 1 else 100);
    }
}

/// The flusher publishes every commit its flush made durable at once, as a
/// PostgreSQL backend releases its row locks right after its commit record
/// is flushed: the rows those commits locked are free, and the clients
/// parked on them are woken, without first waiting for each committer's
/// reactor to wake for its reply (that hop roughly halved how many commits
/// shared a flush with hot rows). The reactors still settle and reply
/// (settleCommit: nothing left to publish then). A failed flush is left to
/// settleCommit, which poisons the WAL and fails the staged commits.
/// Highest WAL sequence through which publishDurable published every
/// staged commit (sequences only grow, across checkpoint rotations too).
var published_through: std.atomic.Value(u64) = .init(0);

/// A reactor left a durable commit unpublished (settleCommit).
var publication_left: std.atomic.Value(bool) = .init(false);

/// store_mutex is held (lockPublisher): publishes the durable staged
/// commits of `owner` that no long read is in the way of. Returns the
/// tables whose readers the others wait for (0: none is left).
fn publishReady(owner: *Store, durable: u64) ReaderScope {
    const waiting = owner.publishStagedReady(durable);
    // With the gate shut, every reader still in has said what it reads: it
    // is a long one.
    if (waiting == 0 or held_scope != 0) return waiting;
    // Those that have not are short, or will say so soon (stateReads).
    const unstated = sql.reader_exclusion.unstated;
    if (!data_gate.lockWriteUntilFor(&monotonicClock, monotonicClock() + reader_patience_ns[0], unstated)) return waiting;
    readersOut(unstated);
    return owner.publishStagedReady(durable);
}

/// Commits that wait for long reads of the tables they changed. The others
/// publish past them, and the flusher goes on flushing. As in enterGate,
/// new readers are kept waiting for them for a while only, and where long
/// reads always overlap the commits take their turn in the end. Owned by
/// the flusher; `take` and `look` run with store_mutex held.
const StuckPublication = struct {
    const Holders = @TypeOf(data_gate).Holders;
    /// The tables whose readers are waited for (0: nothing is stuck).
    scope: ReaderScope = 0,
    /// Times new readers were kept waiting for these commits.
    rounds: usize = 0,
    /// The readers that outlasted the last time: the next turn comes when
    /// all of them have left.
    outlasted: Holders = @splat(0),
    /// The readers in the way at the last look: when one of them leaves, a
    /// commit may be free to publish.
    seen: Holders = @splat(0),

    fn due(self: *const StuckPublication) bool {
        if (self.scope == 0) return false;
        const now = data_gate.holdersOf(self.scope);
        var any = false;
        for (self.seen, now) |was, is| {
            if (was == 0) continue;
            any = true;
            if (is != was) return true;
        }
        return !any;
    }

    /// publishReady left `waiting`. Returns what is still left.
    fn look(self: *StuckPublication, waiting: ReaderScope, durable: u64) ReaderScope {
        const more = (waiting & ~self.scope) != 0;
        if (more) self.rounds = 0;
        if (more or data_gate.awaitHoldersOf(&self.outlasted, 0, waiting)) return self.take(waiting, durable);
        self.scope = waiting;
        const now = data_gate.holdersOf(waiting);
        // The gate is shut: only long reads are in.
        if (held_scope != 0) self.seen = now
        else for (&self.seen, self.outlasted, now) |*seen, was, is| {
            seen.* = if (is == was) was else 0;
        }
        return waiting;
    }

    /// New readers wait while the running ones finish.
    fn take(self: *StuckPublication, waiting: ReaderScope, durable: u64) ReaderScope {
        openGate();
        if (self.rounds < reader_patience_ns.len) {
            const deadline = monotonicClock() + reader_patience_ns[self.rounds];
            self.rounds += 1;
            if (!data_gate.lockWriteUntilFor(&monotonicClock, deadline, waiting)) {
                reactor_stats.long_read_waits += 1;
                self.scope = waiting;
                self.outlasted = data_gate.holdersOf(waiting);
                self.seen = self.outlasted;
                return waiting;
            }
        } else data_gate.lockWriteFor(waiting);
        readersOut(waiting);
        return store.publishStagedReady(durable);
    }
};
var stuck_publication: StuckPublication = .{};

fn publishDurable() void {
    const left = publication_left.swap(false, .acq_rel);
    const stuck = &stuck_publication;
    const waited = left or stuck.scope != 0;
    if (persistence.flush_failed.load(.acquire)) {
        stuck.* = .{};
        if (waited) wakeParkedCommits();
        return;
    }
    lockPublisher();
    const durable = persistence.durable.load(.acquire);
    var waiting = publishReady(store, durable);
    if (waiting != 0) waiting = stuck.look(waiting, durable);
    notification_sequence.store(store.database.notificationSequence(), .release);
    if (waiting == 0) {
        stuck.* = .{};
        if (!store.storage_failed) published_through.store(durable, .release);
    }
    unlockStore();
    wakeLockWaiters();
    // Their reactors were told of the flush, not of this.
    if (waited) wakeParkedCommits();
}

/// Only called with the writer gate held. A failed staging attempt leaves
/// the old WAL authoritative. An uncertain manifest switch closes writes.
/// `--checkpoint-every N` rotates as soon as N records were appended, also
/// while commits are staged for group commit: they are settled here.
/// A privileged CHECKPOINT statement publishes a generation at once when
/// anything was logged since the selected one. An image of more than
/// `--checkpoint-inline-rows` row slots is handed to the checkpoint worker
/// (backgroundRotation); while it runs, triggers wait for it and a
/// CHECKPOINT request stays pending until the next writer turn after it.
fn maybeCheckpoint() void {
    if (rotation_worker.busy.load(.acquire)) return;
    const requested = store.database.checkpoint_requested;
    store.database.checkpoint_requested = false;
    if ((checkpoint_every == 0 and !requested) or store.storage_failed) return;
    const base = persistence.checkpointBaseSequence() orelse return;
    const sequence = persistence.sequence;
    if (requested) {
        if (sequence <= base and store.stagedCount() == 0) return;
    } else if (sequence -| @max(base, last_checkpoint_attempt) < checkpoint_every) return;
    drainReaders();
    last_checkpoint_attempt = sequence;
    if (rotation_worker.started and imageRowSlots() > checkpoint_inline_rows) {
        rotation_worker.busy.store(true, .release);
        rotation_worker.wanted.store(true, .release);
        rotation_worker.signal.notify();
        return;
    }
    if (!quiesceFlushes()) return;
    defer group_commit.mutex.unlock();
    monitor.checkpointBegin(.inline_rotation, sequence, imageRowSlots());
    const rotation_started = monotonicClock();
    persistence.rotateCheckpoint(recovery_buffer, null) catch |err| {
        monitor.checkpointStall(monotonicClock() - rotation_started);
        rotationNotice(err);
        return;
    };
    // Inline: writers wait for the whole rotation.
    monitor.checkpointStall(monotonicClock() - rotation_started);
    if (persistence.checkpoint_selection) |selection| monitor.checkpointPublished(selection.generation);
    retireCheckpoints();
}

/// Writer gate held. The WAL handle must not change under a flusher: a
/// flush in flight needs no gate, so it finishes; holding
/// `group_commit.mutex` keeps new ones out. The image and the new WAL must
/// hold every logged commit: the staged ones are flushed and published now.
/// Their owners find them published (or failed, never acknowledged) when
/// they take the gate again in settleCommit. True with the mutex held (the
/// caller unlocks it); false, mutex released, when that flush failed.
fn quiesceFlushes() bool {
    while (true) {
        const epoch = group_commit.signal.epoch.load(.acquire);
        group_commit.mutex.lock();
        if (!group_commit.flushing) break;
        group_commit.mutex.unlock();
        group_commit.signal.wait(epoch, 50);
    }
    if (store.stagedCount() != 0) {
        store.settleStaged() catch |err| {
            persistence.file.poison();
            dataNotice(@errorName(err), " (group commit flush failed; writes disabled)\n");
            monitor.event(.err, "wal_poisoned", .{ .reason = @errorName(err), .step = "checkpoint_settle", .writes_disabled = true });
            group_commit.mutex.unlock();
            return false;
        };
        notification_sequence.store(store.database.notificationSequence(), .release);
    }
    return true;
}

fn rotationNotice(err: anyerror) void {
    const line = if (store.storage_failed) " (checkpoint selector uncertain; writes disabled)\n" else " (checkpoint deferred; prior WAL remains active)\n";
    dataNotice(@errorName(err), line);
    monitor.checkpointAbandoned(@errorName(err), store.storage_failed);
}

/// Row slots the next image reads (bounded: one sum per table slot).
fn imageRowSlots() u64 {
    var total: u64 = 0;
    for (store.database.tables[0..]) |*table| {
        if (table.live) total += table.row_high;
    }
    return total;
}

/// After a durable selection: remove superseded generations. A file that
/// stays (still open elsewhere, e.g. by an online backup) is retried at
/// the next rotation or startup; nothing here affects writes.
fn retireCheckpoints() void {
    const retired = persistence.retireCheckpoints(checkpoint_keep, null) catch |err| {
        dataNotice(@errorName(err), " (checkpoint retirement deferred)\n");
        return;
    };
    if (retired.failed != 0) dataNotice("FileRemoveFailed", " (some superseded checkpoint files stay until the next retirement)\n");
}

/// Bounded write stalls (0.5.0 backup_restore gate). One thread per
/// checkpoint database rotates large images while writers keep committing:
///   1. cut, writer gate: settle staged commits, pin the MVCC snapshot,
///      record the old WAL position (no row is read);
///   2. image, store mutex only (readers go on): rows at the pinned
///      snapshot, yielding to every waiting writer between rows
///      (yieldImage); DDL meanwhile ends it (checkpoint deferred);
///   3. publish the image and the new WAL's anchor, no lock;
///   4. copy the old WAL's records since the cut into the new WAL, no lock,
///      until at most `final_tail_records` remain;
///   5. writer gate: copy those, sync, select, hand off (bounded records
///      and three syncs, independent of the database size);
///   6. retire superseded generations, no lock.
/// Every phase before the selection leaves the old generation selected and
/// complete; crash recovery is the same as for an inline rotation.
const RotationWorker = struct {
    thread: threads.Thread = .{},
    signal: threads.Signal = .{},
    started: bool = false,
    /// A rotation was handed over and has not ended.
    busy: std.atomic.Value(bool) = .init(false),
    wanted: std.atomic.Value(bool) = .init(false),
    stop: std.atomic.Value(bool) = .init(false),
    stack: ?resource_budget.Token = null,
    scratch_region: owned_pages.Region = .{},
    /// The worker's image and record scratch: the store encodes commits
    /// into recovery_buffer meanwhile. Holds any record (transaction_bytes).
    scratch: []u8 = &.{},
    /// Image bytes waiting for their file write (image_staging_bytes).
    staging: []u8 = &.{},
};
var rotation_worker: RotationWorker = .{};
/// Writers take store_mutex in every mode while the worker exists (it reads
/// the store between their turns); `store_waiters` counts writers waiting.
var store_locking = false;
var store_waiters: std.atomic.Value(u32) = .init(0);
/// Records the final, gated phase copies at most (else another catch-up).
const final_tail_records: u64 = 256;
const max_catch_up_rounds = 64;
const max_finish_attempts = 8;

fn startRotationWorker(transaction_bytes: usize) !void {
    if (!threads.available) return error.UnsupportedPlatform;
    const worker = &rotation_worker;
    worker.stack = try memory_ledger.acquire(worker_budget_each);
    errdefer {
        memory_ledger.release(worker.stack.?) catch @panic("lost checkpoint worker grant");
        worker.stack = null;
    }
    try worker.scratch_region.reserve(&memory_ledger, transaction_bytes + image_staging_bytes);
    errdefer worker.scratch_region.close() catch @panic("lost checkpoint worker scratch");
    worker.scratch = worker.scratch_region.memory.bytes[0..transaction_bytes];
    worker.staging = worker.scratch_region.memory.bytes[transaction_bytes..][0..image_staging_bytes];
    worker.busy.store(false, .release);
    worker.wanted.store(false, .release);
    worker.stop.store(false, .release);
    store_locking = true;
    errdefer store_locking = false;
    try worker.thread.start(&rotationWorkerEntry, null);
    worker.started = true;
}

/// After every reactor and client is gone: end the worker, abandoning a
/// rotation it has not selected (the old generation stays complete).
fn stopRotationWorker() void {
    const worker = &rotation_worker;
    if (!worker.started) return;
    worker.stop.store(true, .release);
    worker.signal.notify();
    worker.thread.join() catch @panic("cannot release the checkpoint worker");
    worker.started = false;
    persistence.abandonRotation();
    store_locking = false;
    worker.scratch = &.{};
    worker.staging = &.{};
    worker.scratch_region.close() catch @panic("lost checkpoint worker scratch");
    if (worker.stack) |token| memory_ledger.release(token) catch @panic("lost checkpoint worker grant");
    worker.stack = null;
}

fn rotationWorkerEntry(_: ?*anyopaque) void {
    const worker = &rotation_worker;
    while (!worker.stop.load(.acquire)) {
        const epoch = worker.signal.epoch.load(.acquire);
        if (worker.wanted.swap(false, .acq_rel)) {
            monitor.checkpointBegin(.background, persistence.appended.load(.acquire), null);
            backgroundRotation(worker.scratch);
            // Paths that end without a notice (a failed group-commit flush
            // reported itself): still close the rotation's record.
            monitor.checkpointAbandoned("RotationEnded", false);
            worker.busy.store(false, .release);
            continue;
        }
        worker.signal.wait(epoch, 1000);
    }
}

/// The image's pause between rows (store mutex held): when a writer waits
/// for the store and the image has held it for image_quantum_ns, let the
/// writers in, then take the store back. The quantum keeps the image
/// moving under a saturating writer (a writer's stall grows by at most it).
fn yieldImage(_: ?*anyopaque) bool {
    if (rotation_worker.stop.load(.acquire)) {
        // Ends the image at once (SnapshotInterrupted) on shutdown.
        store.database.catalog_epoch +%= 1;
        return true;
    }
    const flush = persistence.rotationStaged() >= image_flush_bytes;
    const waiting = store_waiters.load(.acquire) != 0 and sig.os.clockMonotonicNs() - image_held_since >= image_quantum_ns;
    if (!flush and !waiting) return false;
    store_mutex.unlock();
    // The staged image bytes are copies: writing them needs no store.
    const flushed = if (flush) persistence.flushRotationImage() else {};
    var spins: usize = 0;
    while (waiting and store_waiters.load(.acquire) != 0 and spins < 1024) : (spins += 1) threads.yieldProcessor();
    store_mutex.lock();
    image_held_since = sig.os.clockMonotonicNs();
    flushed catch |err| {
        // Ends the image (SnapshotInterrupted); the rotation is abandoned.
        image_flush_error = err;
        store.database.catalog_epoch +%= 1;
    };
    return true;
}
/// Staged image bytes are written at the next pause once this many collect.
const image_flush_bytes: usize = 256 * 1024;
/// Image bytes staged before their file write (RotationWorker.staging).
const image_staging_bytes: usize = 1024 * 1024;
var image_flush_error: ?anyerror = null;
/// Store time the image takes before letting waiting writers in.
const image_quantum_ns: i64 = 500 * 1000;
var image_held_since: i64 = 0;

fn abandonBackground(err: anyerror) void {
    lockStore();
    persistence.abandonRotation();
    rotationNotice(err);
    unlockStore();
}

fn backgroundRotation(scratch: []u8) void {
    lockStore();
    const cut_started = monotonicClock();
    if (!quiesceFlushes()) {
        unlockStore();
        return;
    }
    const began = persistence.beginRotation(null);
    group_commit.mutex.unlock();
    began catch |err| {
        rotationNotice(err);
        unlockStore();
        return;
    };
    monitor.checkpointStall(monotonicClock() - cut_started);
    unlockStore();

    store_mutex.lock();
    image_held_since = sig.os.clockMonotonicNs();
    image_flush_error = null;
    const written = persistence.writeRotationImage(scratch, rotation_worker.staging, .{ .context = null, .run = &yieldImage });
    store_mutex.unlock();
    written catch |err| return abandonBackground(image_flush_error orelse err);
    persistence.publishRotationImage(null) catch |err| return abandonBackground(err);
    var round: usize = 0;
    while (round < max_catch_up_rounds) : (round += 1) {
        const behind = persistence.catchUpRotation(scratch) catch |err| return abandonBackground(err);
        if (behind <= final_tail_records) break;
    }
    var attempt: usize = 0;
    while (true) : (attempt += 1) {
        if (rotation_worker.stop.load(.acquire)) return abandonBackground(error.ServerStopping);
        lockStore();
        const finish_started = monotonicClock();
        if (!quiesceFlushes()) {
            persistence.abandonRotation();
            unlockStore();
            return;
        }
        // Writers outpacing the copy: after max_finish_attempts the rest is
        // copied here, a stall bounded by their rate, not the database size.
        const limit = if (attempt + 1 >= max_finish_attempts) std.math.maxInt(u64) else final_tail_records;
        const finished = persistence.finishRotation(scratch, limit, null);
        group_commit.mutex.unlock();
        finished catch |err| {
            if (err == error.CheckpointBehind) {
                unlockStore();
                _ = persistence.catchUpRotation(scratch) catch |copy_err| return abandonBackground(copy_err);
                continue;
            }
            persistence.abandonRotation();
            rotationNotice(err);
            unlockStore();
            return;
        };
        const selected = persistence.checkpoint_selection.?.generation;
        monitor.checkpointStall(monotonicClock() - finish_started);
        monitor.checkpointPublished(selected);
        unlockStore();
        const retired = persistence.retireSelected(selected, checkpoint_keep, null) catch |err| {
            dataNotice(@errorName(err), " (checkpoint retirement deferred)\n");
            return;
        };
        if (retired.failed != 0) dataNotice("FileRemoveFailed", " (some superseded checkpoint files stay until the next retirement)\n");
        return;
    }
}
const cluster_capacity = 4;
const cluster_entries_capacity = cluster_capacity + 1;
const primary_database = "postgres";
const cluster_owner: u32 = 10;
const default_tablespace: u32 = 1663;
// The pristine template has fixed engine catalogs and no mutable database or WAL.
const pristine_template: sql.DatabaseCatalogRow = .{
    .oid = 4, .owner = cluster_owner, .name = "template0",
    .is_template = true, .allow_connections = false,
};
const writable_template: sql.DatabaseCatalogRow = .{
    .oid = database_catalog.writable_template_oid, .owner = cluster_owner, .name = "template1",
    .is_template = true,
};
const ClusterRegistry = database_registry.Registry(Store, config.name_bytes);
const ClusterCatalog = database_catalog.Catalog(cluster_capacity, config.name_bytes);
const ClusterStore = struct { store: Store = .{}, persistence: Persistence = .{} };
const ClusterSlot = struct {
    metadata: owned_pages.Region = .{},
    backing: owned_pages.Region = .{},
    workspace: owned_pages.Region = .{},
    log_buffer: owned_pages.Region = .{},
    facts: ?pages.Region = null,
    fact_grant: Surplus = .{},
    database: ?*ClusterStore = null,

    fn close(self: *ClusterSlot) void {
        if (self.database) |database| {
            database.persistence.close();
            if (self.facts != null) database.store.database.unbindFactSummaries();
        }
        self.fact_grant.drop();
        if (self.facts) |*region| region.close();
        self.facts = null;
        self.database = null;
        self.log_buffer.close() catch @panic("lost cluster log memory");
        self.workspace.close() catch @panic("lost cluster workspace");
        self.backing.close() catch @panic("lost cluster storage");
        self.metadata.close() catch @panic("lost cluster metadata");
    }
};
var cluster_options: Options = .{};
var cluster_registry: ClusterRegistry = undefined;
var cluster_entries: [cluster_entries_capacity]ClusterRegistry.Entry = undefined;
var cluster_leases: [capacity]ClusterRegistry.LeaseEntry = undefined;
var cluster_catalog: ClusterCatalog = .{};
var cluster_slots: [cluster_entries_capacity]ClusterSlot = @splat(.{});
var writable_template_id: ?ClusterRegistry.Id = null;
/// template0 is listed, unless an older catalog has a database of that name.
var pristine_template_listed = false;
/// The databases share their roles, settings, tablespaces and attributes
/// (ZPM Store.Cluster). False only for a cluster written before they did
/// whose databases have different roles: each keeps its own.
var cluster_shared = false;
/// openCluster is done: a store opened later joins the others at once.
var cluster_ready = false;
// StoragePlan.transaction_bytes (--transaction-bytes) sizes this recovery
// buffer, which Persistence also hands to the store as the change-record
// encode buffer: any record written is recoverable. Reserved once by
// openStorage for the process lifetime, like the former static buffer.
var recovery_region: owned_pages.Region = .{};
var recovery_buffer: []u8 = &.{};
var verifier: ?scram.Verifier = null;
var catalog_verifiers: [config.catalog_objects]scram.Verifier = undefined;
var catalog_credentials: ?scram.Credentials = null;
var bind_catalog_role = false;
/// Role logins also use SQL-set role passwords (pg_authid.rolpassword):
/// on with role binding. In a database cluster a login uses the catalog of
/// the database it names.
var catalog_passwords = false;
/// Verifiers for MySQL and TDS password logins (the PostgreSQL credentials).
var password_source: ?scram.Source = null;
/// caching_sha2_password fast authentication: one entry per catalog role.
var fast_auth_entries: [config.catalog_objects]mysql.FastAuthEntry = undefined;
var fast_auth: mysql.FastAuthCache = .{ .entries = &.{} };
// Keep large caller-owned buffers out of the executable data image.
// run initializes free-slot metadata; accept initializes every live field.
var clients: []Client = &.{};
var selected_result_rows: usize = profile.result_rows;
var selected_postgres_compat: stores.PostgresVersion = .pg18;
/// Out-of-line value bytes of each client's result, of each read worker's
/// statement scratch, and the longest value (ValuePlan; 0: value heap off).
var selected_result_value_bytes: usize = 0;
var selected_reader_value_bytes: usize = 0;
var selected_max_value_bytes: usize = 0;
var selected_work_rows:usize=profile.work_rows;
var selected_read_refs:usize=0;
var parallel = false;
var inline_postgres = false;
/// Statements being dispatched now, on any reactor. Scan lanes are granted
/// only while these plus busy helpers leave CPUs of the worker budget idle.
var execution_activity: threads.WorkerActivity(max_reactors) = .{};
/// Helper threads for intra-query scan lanes: workers - 1 of them, with a
/// CPU budget of `--workers`. A lone large scan or aggregate uses the idle
/// workers' CPUs; a saturated server runs every scan on its own reactor.
const max_lane_helpers = 15;
var lanes: lane_pool.LanePool(max_lane_helpers) = .{};
fn laneHelpers(workers: usize) usize {
    return if (workers <= 1 or !threads.available) 0 else @min(workers - 1, max_lane_helpers);
}
/// Reactor stacks plus scan-lane helper stacks.
fn threadBytes(workers: usize) u64 {
    return if (workers > 1) (workers + laneHelpers(workers)) * worker_budget_each else 0;
}
/// Paused while its holder waits for long reads to end (enterGate): the
/// statements that wait for it are put off, so their reactors serve others.
var store_mutex: threads.PausableMutex = .{};
var data_gate:threads.ReaderSlotGate(max_reactors)=.{};
// Writers take store_mutex BEFORE the data gate, so a long statement that
// yields the gate to readers (RB-12) still keeps every other writer out.
var mapped_table_epoch: ?*owned_pages.ReadPublication = null;

fn lockStore() void {
    lockStoreMutex();
    if (mapped_table_epoch) |epoch| epoch.beginWrite();
    if (parallel) {
        statement_writer = true;
        excludeReaders(true, everything);
    }
}

/// The writer section that publishes staged commits: store_mutex, like
/// lockWriter, and no reader is waited for before a commit asks for it.
fn lockPublisher() void {
    lockStoreMutex();
    if (mapped_table_epoch) |epoch| epoch.beginWrite();
    if (parallel) statement_writer = true;
}

/// A statement's writer section (Client.dispatch): store_mutex only, so
/// every other writer is still kept out, while detached readers keep
/// reading beside it. Versions it creates and deletions it marks are
/// pending (invisible to them) and stored in an order they can follow.
/// Whatever else the statement does to shared storage (publication,
/// reclamation, undo, index deletes, bank moves, DDL, ...) first asks the
/// engine's reader-exclusion hooks (reader_exclusion_hooks) for the readers
/// it could disturb to be out: those of the tables it changes, or all of
/// them. They and every new reader stay out for the rest of the section.
///
/// False: another writer waits for long reads to end, which can take as
/// long as they do. The statement has not begun; dispatch tries it again.
fn lockWriter() bool {
    if (parallel) {
        if (!lockStoreMutexUnlessPaused()) return false;
    } else lockStoreMutex();
    if (mapped_table_epoch) |epoch| epoch.beginWrite();
    if (parallel) statement_writer = true;
    return true;
}

fn lockStoreMutex() void {
    if (parallel) {
        if (lockStoreMutexUnlessPaused()) return;
        // This thread has to wait here; the clients it serves do not.
        if (current_reactor) |here| here.lendClients();
    }
    if (store_locking) {
        _ = store_waiters.fetchAdd(1, .seq_cst);
        store_mutex.lock();
        _ = store_waiters.fetchSub(1, .seq_cst);
    } else if (parallel) store_mutex.lock();
}

fn lockStoreMutexUnlessPaused() bool {
    if (!store_locking) return store_mutex.lockUnlessPaused();
    _ = store_waiters.fetchAdd(1, .seq_cst);
    defer _ = store_waiters.fetchSub(1, .seq_cst);
    return store_mutex.lockUnlessPaused();
}

/// Every reader out, as lockStore has them, until unlockStore.
fn drainReaders() void {
    drainScope(everything, false);
}

const ReaderScope = sql.reader_exclusion.Scope;
const everything = sql.reader_exclusion.everything;
/// The engine's reader-exclusion hooks (sql.reader_exclusion): the readers
/// that may read a table of `scope` out until unlockStore. Those that have
/// said they read other tables (Client.stateReads) stay in; no new reader
/// enters. Lazy blocks never say so and are always waited for, and they are
/// materialized under it, so their snapshots and ACCESS SHARE locks are
/// registered before any horizon is computed or a stronger table lock is
/// taken. No-ops off the store_mutex holder's writer section, or when the
/// readers are already out.
const reader_exclusion_hooks: sql.reader_exclusion.Hooks = .{ .holds = &holdsScope, .drain = &drainScope, .try_drain = &tryDrainScope };

fn holdsScope(scope: ReaderScope) bool {
    return !statement_writer or sql.reader_exclusion.covers(held_scope, scope);
}

fn drainScope(scope: ReaderScope, editing: bool) void {
    if (!statement_writer) return;
    if (holdsScope(scope)) {
        needed_scope |= scope;
    } else if (editing and held_scope != 0) {
        // Half an edit is done: the gate stays shut while the rest leave.
        data_gate.awaitPassed(needed_scope | scope);
        readersOut(needed_scope | scope);
    } else excludeReaders(false, scope);
}

fn tryDrainScope(scope: ReaderScope) bool {
    if (!statement_writer) return true;
    const wanted = needed_scope | scope;
    if (holdsScope(scope)) {
        needed_scope = wanted;
        return true;
    }
    if (held_scope != 0) {
        if (!data_gate.passed(wanted)) return false;
    } else if (!data_gate.tryLockWriteFor(wanted)) return false;
    readersOut(wanted);
    return true;
}

/// How long a writer keeps new readers waiting while the running ones
/// finish. A read that goes on for longer is waited for with the gate open,
/// so other reads pass. Where long reads always overlap that could go on
/// for good: after two such waits the writer takes its turn.
const reader_patience_ns = [_]i64{ 100 * std.time.ns_per_ms, 400 * std.time.ns_per_ms };

/// Shut the data gate and wait for the readers of `scope`. `at_start`: the
/// writer section has nothing half done, so other writers may run while
/// this one waits. In the middle of a statement it keeps the store mutex,
/// paused.
fn enterGate(at_start: bool, scope: ReaderScope) void {
    for (reader_patience_ns) |patience| {
        if (data_gate.lockWriteUntilFor(&monotonicClock, monotonicClock() + patience, scope)) return;
        const long = data_gate.holdersOf(scope);
        reactor_stats.long_read_waits += 1;
        if (current_reactor) |here| here.lendClients();
        if (!readerCanRun()) break;
        if (at_start) {
            if (mapped_table_epoch) |epoch| epoch.publish();
            statement_writer = false;
            store_mutex.unlock();
            wakeAfterUnlock();
        } else store_mutex.pause();
        while (!data_gate.awaitHoldersOf(&long, 50, scope) and readerCanRun()) {
            if (current_reactor) |here| here.lendClients();
        }
        if (at_start) {
            lockStoreMutex();
            if (mapped_table_epoch) |epoch| epoch.beginWrite();
            statement_writer = true;
        } else store_mutex.proceed();
    }
    data_gate.lockWriteFor(scope);
}

/// Opening the gate helps only while a reactor is free to run a read. With
/// each of them in a long statement the writer just takes its turn.
fn readerCanRun() bool {
    return freeReactor(if (current_reactor) |here| here.index else reactor_count) != null;
}

/// The readers of `scope` out, in the middle of a statement as well as
/// those already out. The caller is between complete edits: readers may
/// come in before this returns.
fn excludeReaders(at_start: bool, scope: ReaderScope) void {
    const wanted = if (at_start) scope else needed_scope | scope;
    openGate();
    enterGate(at_start, wanted);
    readersOut(wanted);
}

/// The gate is shut and the readers of `scope` are out.
fn readersOut(scope: ReaderScope) void {
    needed_scope = scope;
    held_scope = nowHeld(scope);
    writer_active.store(true, .release);
    next_reader_yield = monotonicClock() + reader_yield_interval_ns;
    flushLazyBlocks();
}

/// Mostly nobody is in at all: then a section holds more than it asked
/// for, until it lets readers in.
fn nowHeld(scope: ReaderScope) ReaderScope {
    return if (data_gate.passed(everything)) everything else scope;
}

/// Let readers in again, if this section keeps any out.
fn openGate() void {
    if (held_scope == 0) return;
    held_scope = 0;
    needed_scope = 0;
    writer_active.store(false, .release);
    data_gate.unlockWrite();
}

/// Hand the statement this thread preparsed to the engine for this writer
/// section (unlockStore takes it back and frees its slot).
fn installPreparsed(database: *Raw, count: usize) void {
    const index = preparse_held orelse return;
    database.preparsed = .{ &preparseSlot(index).preparsed, null };
    preparsed_database = database;
    preparsed_installed = count;
}

/// A statement a reactor's client parsed before its writer section
/// (Client.preparse) and the rendered text it was parsed from. A node pool
/// is as large as the engine's own, so a few slots are shared by every
/// reactor (zero-fill memory, touched only as it is used): a reactor that
/// finds none free parses under the lock as before.
const PreparseSlot = struct {
    preparsed: Raw.Preparsed,
    text: [16384]u8 align(4),
};
const preparse_slot_count = 4;
var preparse_bytes: [preparse_slot_count * @sizeOf(PreparseSlot)]u8 align(@alignOf(PreparseSlot)) = @splat(0);
var preparse_busy: [preparse_slot_count]std.atomic.Value(bool) = @splat(.init(false));
/// The slot this thread holds from Client.preparse until unlockStore.
threadlocal var preparse_held: ?usize = null;

fn preparseSlot(index: usize) *PreparseSlot {
    const slots: *[preparse_slot_count]PreparseSlot = @ptrCast(&preparse_bytes);
    return &slots[index];
}

fn claimPreparseSlot() ?usize {
    for (&preparse_busy, 0..) |*busy, index| {
        if (!busy.load(.monotonic) and busy.cmpxchgStrong(false, true, .acquire, .monotonic) == null) return index;
    }
    return null;
}

fn releasePreparseSlot() void {
    const index = preparse_held orelse return;
    preparse_held = null;
    preparse_busy[index].store(false, .release);
}
/// The database whose preparsed slots this thread's writer section filled.
threadlocal var preparsed_database: ?*Raw = null;
threadlocal var preparsed_installed: usize = 0;

fn unlockStore() void {
    defer releasePreparseSlot();
    if (preparsed_database) |database| {
        // The engine empties a slot it takes.
        for (database.preparsed[0..preparsed_installed]) |entry| {
            if (entry == null) reactor_stats.preparse_used += 1;
        }
        database.preparsed = .{ null, null };
        preparsed_database = null;
    }
    if (mapped_table_epoch) |epoch| epoch.publish();
    if (parallel) {
        openGate();
        statement_writer = false;
    }
    if (parallel or store_locking) store_mutex.unlock();
    wakeAfterUnlock();
}
/// The store_mutex holder's writer section (lockStore, lockWriter or
/// lockPublisher) is open on this thread, and the tables whose readers it
/// holds out (0: the gate is open) and those of them it asked for.
threadlocal var statement_writer: bool = false;
threadlocal var held_scope: ReaderScope = 0;
threadlocal var needed_scope: ReaderScope = 0;
/// The exclusive lane a serve turn kept after a frame (Client.dispatch):
/// its next frame runs on it without another reader drain. Released by
/// releaseLane at the end of the turn, before anything else locks, and
/// once readers have waited reader_yield_interval_ns.
threadlocal var lane_held: bool = false;

fn releaseLane() void {
    if (!lane_held) return;
    lane_held = false;
    maybeCheckpoint();
    unlockStore();
}
/// The store_mutex holder holds readers out (lockStore, or a statement
/// writer after a reader-exclusion hook), including while it yields the
/// data gate to readers at a checkpoint. Lazy blocks read serialized
/// meanwhile.
var writer_active: std.atomic.Value(bool) = .init(false);
/// Incremented whenever a writer materialized lazy blocks (other sessions
/// were installed in the shared engine meanwhile).
var lazy_flushes: u64 = 0;

/// Every lazy transaction block that has read something gets its
/// transaction slot before a writer runs (ZPM Connection.materializeLazy):
/// its snapshot becomes a reclamation point and the tables it read hold
/// ACCESS SHARE, exactly as if it had begun on this lane. A block whose
/// slot cannot be reserved (transaction capacity) is aborted instead.
fn flushLazyBlocks() void {
    var pending = store.lazyPending();
    if (cluster_options.database_cluster) for (0..cluster_entries_capacity) |index| {
        const peer = cluster_registry.readyStoreAt(index) orelse continue;
        pending += peer.lazyPending();
    };
    if (pending == 0) return;
    lazy_flushes +%= 1;
    for (clients) |*client| {
        if (client.protocol != .postgres or !client.connection.lazyNeedsMaterializing()) continue;
        client.connection.materializeLazy() catch client.connection.abortLazy();
    }
}
/// A statement holding the exclusive lane lets queued autocommit readers
/// through at most this often, at execution checkpoints (RB-12).
const reader_yield_interval_ns: i64 = 1000000;
/// Owned by the store_mutex holder.
var next_reader_yield: i64 = 0;

/// Execution checkpoint hook of the exclusive lane (every 256 checkpoints):
/// cancel delivery, then a cooperative yield of the data gate to readers.
/// Checkpoints sit in expression evaluation, scans, sorts and routine loops,
/// never inside storage reorganization (compaction, vacuum, index rebuild),
/// so readers see committed MVCC state as they do between statements; the
/// running statement's own versions stay invisible to their snapshots.
fn pollWorkerExecution(context: ?*anyopaque, id: u64) void {
    pollWorkerInterrupts(context, id);
    const now = monotonicClock();
    if (held_scope == 0 or now < next_reader_yield) return;
    next_reader_yield = now + reader_yield_interval_ns;
    if (data_gate.openForReaders()) {
        enterGate(false, needed_scope);
        held_scope = nowHeld(needed_scope);
    }
}

var memory_mutex:threads.Mutex=.{};
var memory_ledger:resource_budget.Ledger=.{};
var memory_slots:[capacity*4+max_reactors*3+6+row_arena_capacity+capacity]resource_budget.Slot=undefined;
var memory_hard:?u64=null;
var memory_headroom:?u64=null;
var memory_refresh_at:i64=0;
/// Cells of one --cursor-rows row: the shared cursor pool holds
/// --cursor-rows x this many cells (48, the pre-1600-column result width).
pub const cursor_row_cells: usize = @min(48, config.columns);
/// Reactor stack (main.sig hands it to ZPM worker_thread), measured with
/// ZPM 0.5.0 at -Dcolumns=1600 and 128 text bytes (Linux ReleaseSafe, the
/// resident part of the reactor stack): a plain statement 2.7 MiB, a wide
/// trigger 4.3 MiB, one PL/pgSQL call 3.7 MiB, and recursion stopped by
/// routine_depth (16) at 10.7 MiB (PL/pgSQL), 12.8 MiB (triggers) and
/// 17.7 MiB (a trigger calling a function that fires it). ZPM keeps
/// statement, DDL and row-shape scratch off the stack; each nesting level
/// still holds a few stored rows (about 4 rows a trigger-plus-function
/// level). So: twice ZPM's default (8 MiB optimized, 32 MiB Debug; it also
/// covers the 3.9 MiB parallel-lane task) plus 5 stored rows per routine
/// level, 25.6 MiB at the defaults (was 136 MiB). Deeper than that, ZPM's
/// stack guard ends the statement with 54001. A reservation, committed as
/// touched, and charged to the memory budget per reactor.
pub const worker_stack_bytes: usize = threads.default_stack_bytes * 2 +
    config.routine_depth * 5 * config.columns * (config.text_bytes + 16);
// Each reactor: its native stack (ZPM worker_thread.stack_bytes, 16 MiB in
// Debug and 4 MiB optimized) plus the 1 MiB margin the former fixed 5 MiB
// grant carried above the 4 MiB stack.
const worker_budget_each:u64=threads.stack_bytes+1024*1024;
fn lockMemory() void {if(parallel) memory_mutex.lock();}
fn unlockMemory() void {if(parallel) memory_mutex.unlock();}
fn initializeMemory(options:Options) !machine_capacity.Sample {
    memory_hard=options.memory_budget;memory_headroom=options.os_headroom;
    const observed=try machine_capacity.sample(memory_hard,memory_headroom,0);
    try memory_ledger.bind(&memory_slots,observed.new_region_bytes);
    memory_refresh_at=monotonicClock()+1000000000;
    return observed;
}
// The memory mutex keeps our region ownership stable while sampling. Pressure
// reduces only future grants; existing mappings are never discarded/revoked.
fn refreshMemoryBudget() !void {
    const now=monotonicClock();if(now<memory_refresh_at) return;
    const used=memory_ledger.stats().used;
    const observed=machine_capacity.sample(memory_hard,memory_headroom,used) catch |err| {
        try memory_ledger.resize(used);return err;
    };
    const limit=@addWithOverflow(used,observed.new_region_bytes);
    if(limit[1]!=0) return error.ArithmeticOverflow;
    try memory_ledger.resize(limit[0]);memory_refresh_at=now+1000000000;
}
/// Admission charge per client (PERF-06, LIM-26): result and response
/// regions are reserved for the worst case (`--result-rows`) but charged
/// only for this bounded working set. Pages past it are touched only by a
/// large result, are visible to the machine sampler as resident memory while
/// in use (new admission then stops), and are returned after the response
/// is sent (PERF-16). So `--max-clients` is the limit on small hosts, not
/// free memory / worst-case result.
const client_result_charge_rows: usize = 64;
/// A connection keeps the pages of its large results while it is active;
/// they return to the OS once it has been idle this long (PERF-16).
const idle_release_ns: i64 = 250 * 1000000;

/// Resident pages an owner keeps beyond its region's admission charge
/// (PERF-16 with the idle rule): charged to the memory ledger as one grant,
/// resized upward as the resident high-water mark grows and released with
/// the pages. If the ledger cannot grant it, the owner returns the pages at
/// once instead, as before, so the ledger never undercounts.
const Surplus = struct {
    token: ?resource_budget.Token = null,
    bytes: u64 = 0,

    /// Cover `wanted` bytes (page-rounded); false when the ledger is full.
    fn cover(self: *Surplus, wanted: u64) bool {
        if (wanted <= self.bytes) return true;
        const page: u64 = pages.pageSize();
        const rounded = (wanted + page - 1) / page * page;
        lockMemory();
        defer unlockMemory();
        const token = memory_ledger.acquire(rounded) catch return false;
        if (self.token) |old| memory_ledger.release(old) catch @panic("lost surplus grant");
        self.token = token;
        self.bytes = rounded;
        reactor_stats.surplus_charges += 1;
        return true;
    }

    fn drop(self: *Surplus) void {
        const token = self.token orelse return;
        lockMemory();
        defer unlockMemory();
        memory_ledger.release(token) catch @panic("lost surplus grant");
        self.token = null;
        self.bytes = 0;
    }
};

fn noteReleased(bytes: usize) void {
    const page = pages.pageSize();
    if (page != 0) reactor_stats.pages_released += (bytes + page - 1) / page;
}
const client_output_charge: usize = 1024 * 1024;
/// Admission charge of a reader's query workspace where resident pages can
/// be measured (Reader.work_charge): the pages a typical read touches.
const reader_work_charge: usize = 64 * 1024 * 1024;


fn clientResultCharge(rows: usize) !usize {
    return @min(try Raw.Result.rowBytes(rows), try Raw.Result.rowBytes(@min(rows, client_result_charge_rows)));
}

fn clientOutputCharge(rows: usize) !usize {
    return @min(try responseBytes(rows), client_output_charge);
}

fn clientMemoryAvailable() bool {
    lockMemory();defer unlockMemory();
    refreshMemoryBudget() catch return false;
    const page=pages.pageSize();
    const result=clientResultCharge(selected_result_rows) catch return false;
    const output=clientOutputCharge(selected_result_rows) catch return false;
    const result_charge=machine_capacity.pageCharge(result,page) catch return false;
    const output_charge=machine_capacity.pageCharge(output,page) catch return false;
    const required=@addWithOverflow(result_charge,output_charge);
    return required[1]==0 and memory_ledger.stats().free>=required[0];
}

// Called only by the executing connection while it owns store_mutex. A cancel
// generation cannot spill into a newly accepted connection reusing this slot.
fn pollWorkerInterrupts(context: ?*anyopaque, _: u64) void {
    const client: *Client = @ptrCast(@alignCast(context.?));
    const requested = client.cancel_request.swap(0, .acq_rel);
    if (requested != 0 and requested == client.cancel_key.load(.acquire)) client.connection.requestCancel();
    // A shutdown ends PostgreSQL statements through cancel_request
    // (drainReactors); the other protocols have no cancel key.
    if (client.protocol != .postgres and lifecycle.requested()) client.connection.requestCancel();
    if (client.peerGone()) client.connection.requestCancel();
}

/// Abandoned statements: the first peer check after 10 ms of execution,
/// then at most every 50 ms (one nonblocking system call each).
const peer_check_delay_ns: i64 = 10 * 1000000;
const peer_check_interval_ns: i64 = 50 * 1000000;
/// Execution polls between two looks at the clock for the peer check (a
/// poll comes every 256 checkpoints, or every pg_sleep step of 10 ms).
const peer_poll_stride: u32 = 32;
/// Client.read_deadline once a poll has ended the read request's statement
/// (Client.endRead): a deadline every later poll of the request has passed.
const read_ended: i64 = std.math.minInt(i64);
/// The client whose statement this thread runs on the serialized lane of
/// the single-reactor server (pollInterrupts asks its socket).
threadlocal var running_client: ?*Client = null;
/// The reactor running on this thread (null elsewhere).
threadlocal var current_reactor: ?*Reactor = null;

fn responseBytes(rows: usize) !usize {
    const required = @max(try PG.responseCapacityFor(rows), @max(try MySQL.responseCapacityFor(rows), try TDS.responseCapacityFor(rows)));
    const amount = @addWithOverflow(required, 32768);
    if (amount[1] != 0) return error.InvalidServerOptions;
    return amount[0];
}

/// A client's result region: its rows, the built-in wide-value area and
/// `values` more bytes for the out-of-line values of one result (value
/// heap lane; ValuePlan.result_value_bytes).
fn clientResultBytes(rows: usize, values: usize) !usize {
    return std.math.add(usize, try Raw.Result.rowBytes(rows), values) catch error.InvalidServerOptions;
}

/// A client's response buffer. Text output of an out-of-line value can be
/// twice its stored bytes (bytea hex), so the buffer grows by twice the
/// result's out-of-line value bytes.
/// One read worker's scratch: its query workspace (16-byte aligned) and
/// its statement value scratch.
fn readerScratchBytes(workspace: usize, values: usize) !usize {
    return std.math.add(usize, std.mem.alignForward(usize, workspace, 16), values) catch error.InvalidServerOptions;
}

fn clientResponseBytes(rows: usize, values: usize) !usize {
    const doubled = std.math.mul(usize, values, 2) catch return error.InvalidServerOptions;
    return std.math.add(usize, try responseBytes(rows), doubled) catch error.InvalidServerOptions;
}

fn provisionClient(client: *Client) !void {
    lockMemory();defer unlockMemory();
    try refreshMemoryBudget();
    try client.result_region.reserveCharged(&memory_ledger,try clientResultBytes(selected_result_rows,selected_result_value_bytes),try clientResultCharge(selected_result_rows));
    errdefer client.result_region.close() catch @panic("lost failed client result ownership");
    try client.output_region.reserveCharged(&memory_ledger,try clientResponseBytes(selected_result_rows,selected_result_value_bytes),try clientOutputCharge(selected_result_rows));
    errdefer client.output_region.close() catch @panic("lost failed client response ownership");
    switch (client.session) {
        .postgres => |*session| try session.result.bindMemory(client.result_region.memory.bytes, selected_result_rows),
        .mysql => |*session| try session.result.bindMemory(client.result_region.memory.bytes, selected_result_rows),
        .mssql => |*session| try session.result.bindMemory(client.result_region.memory.bytes, selected_result_rows),
    }
    client.output = client.output_region.memory.bytes;
}
var next_id: u64 = 1;
var tls_credentials: postgres_tls.Credentials = .{};
var tls_slots: []postgres_tls.Slot = &.{};

fn sameSecret(a: u32, b: u32) bool {
    // Constant time in the secret's bits.
    return (a ^ b) == 0;
}

/// CancelRequest from another socket: pid = slot + 1. Unknown keys are ignored.
fn cancelBackend(key: pg.Cancel) void {
    if (key.pid == 0 or key.pid > clients.len) return;
    const target = &clients[key.pid - 1];
    if (parallel) {
        const wanted = (@as(u64, key.secret) << 1) | 1;
        if (target.cancel_key.load(.acquire) != wanted) return;
        target.cancel_request.store(wanted, .release);
        for (&reactors) |*reactor| reactor.signal.notify();
        return;
    }
    if (target.socket == tcp.invalid_socket or target.protocol != .postgres) return;
    if (!sameSecret(target.cancel_secret, key.secret)) return;
    target.connection.requestCancel();
}

fn monotonicClock() i64 {
    return sig.os.clockMonotonicNs();
}

/// The current reactor pass's clock (taken once after its socket wait),
/// for activity stamps that only need idle-timeout precision. Threads that
/// are not reactors read the clock.
threadlocal var pass_clock: i64 = 0;
fn activityClock() i64 {
    return if (pass_clock != 0) pass_clock else monotonicClock();
}

fn deadlinePollMs(now: i64, due: i64, ceiling: u32) u32 {
    if (due <= now) return 0;
    return @intCast(@min(@divFloor((due -| now) +| 999999, 1000000), ceiling));
}

/// The primary protocol's PostgreSQL listeners (one per listen address).
var interrupt_listeners: []const tcp.Socket = &.{};
var authentication_timeout_ns: i64 = 10 * 1000000000;
var interrupt_max_clients: usize = 0;
var next_interrupt_poll: i64 = 0;
var admission_timeout_ns: i64 = 1000000000;

// A bounded control/admission queue preserves cancellation when the SQL pool is
// full, negotiates SSL/GSS refusal, and returns a real 53300 startup error.
const OverflowCancel = struct {
    const Admission = enum { handled, connection_limit, memory_limit };

    socket: tcp.Socket = tcp.invalid_socket,
    bytes: [pg.max_packet]u8 = undefined,
    used: usize = 0,
    output: [256]u8 = undefined,
    output_len: usize = 0,
    output_sent: usize = 0,
    closing: bool = false,
    deadline: i64 = 0,
    /// Accept time, and whether the peer has sent anything yet (RB-22).
    accepted: i64 = 0,
    active: bool = false,

    fn close(self: *OverflowCancel) void {
        if (self.socket != tcp.invalid_socket) tcp.close(self.socket);
        self.socket = tcp.invalid_socket;
    }

    /// The startup packet did not arrive in time: one attempt to say so,
    /// never waiting for a peer that does not read.
    fn expire(self: *OverflowCancel) void {
        if (!self.closing and self.output_len == 0) {
            if (self.active) loginTimedOut(.postgres, null, null);
            const written = pg.authenticationTimeoutError(&self.output) catch 0;
            if (written != 0) _ = tcp.send(self.socket, self.output[0..written]) catch null;
        }
        self.close();
    }

    fn handOff(self: *OverflowCancel) Admission {
        for (clients,0..) |*client,slot| if (client.state.load(.acquire) == 0) {
            if (!clientMemoryAvailable()) return .memory_limit;
            const socket = self.socket;
            configureClient(socket,.postgres,slot,self.bytes[0..self.used],false) catch |err| {
                switch(err) {
                    error.BudgetExceeded,error.TokenCapacity,error.MemoryReservationFailed=>return .memory_limit,
                    else=>self.close(),
                }
                return .handled;
            };
            self.socket = tcp.invalid_socket;
            return .handled;
        };
        return .connection_limit;
    }

    fn poll(self: *OverflowCancel, now: i64) void {
        // Negotiation replies are sent in the same pass that produced them,
        // and the next frame is read right after (PERF-07): an SSLRequest
        // no longer costs an acceptor tick per round trip.
        for (0..4) |_| {
            if (self.socket == tcp.invalid_socket) return;
            if (now >= self.deadline) { self.expire(); return; }
            if (self.output_sent < self.output_len) {
                const sent = (tcp.send(self.socket, self.output[self.output_sent..self.output_len]) catch { self.close(); return; }) orelse return;
                if (sent == 0) { self.close(); return; }
                self.output_sent += sent;
                if (self.output_sent != self.output_len) return;
                self.output_len = 0; self.output_sent = 0;
                if (self.closing) { self.close(); return; }
            }
            self.advance();
            if (self.output_len == 0) return;
        }
    }

    fn advance(self: *OverflowCancel) void {
        if (self.socket == tcp.invalid_socket) return;
        var reads: usize = 0;
        while (true) {
            const frame = pg.classifyStartup(self.bytes[0..self.used]);
            switch (frame) {
                .incomplete => |target| {
                    // Transfer a short declared frame after its length, as before.
                    if (self.used >= 4 and target < 8) {
                        if (self.handOff() != .handled) self.close();
                        return;
                    }
                    if (reads == 4) return;
                    reads += 1;
                    const got = (tcp.recv(self.socket, self.bytes[self.used..target]) catch { self.close(); return; }) orelse return;
                    if (got == 0) { self.close(); return; }
                    self.used += got;
                    self.active = true;
                },
                .ssl_request, .gss_request => {
                    self.output[0] = 'N';
                    self.output_len = 1;
                    self.used = 0;
                    return;
                },
                .cancel => |key| {
                    cancelBackend(key);
                    self.close();
                    return;
                },
                .startup => {
                    // A free SQL slot validates the StartupMessage parameters.
                    const admission = self.handOff();
                    if (admission != .handled) admissionRejected(@tagName(admission), .postgres);
                    const response = switch (admission) {
                        .handled => return,
                        .connection_limit => pg.connectionLimitError(&self.output),
                        .memory_limit => pg.memoryLimitError(&self.output),
                    };
                    self.output_len = response catch {
                        self.close();
                        return;
                    };
                    self.output_sent = 0;
                    self.closing = true;
                    return;
                },
                .invalid_length, .protocol_violation, .unsupported_protocol => {
                    if (self.handOff() != .handled) self.close();
                    return;
                },
            }
        }
    }
};
// In overflow_memory; resetGlobals sets the defaults (no 4 MiB image).
var overflow_cancels: *[capacity + 4]OverflowCancel = if (globals_in_region) undefined else @ptrCast(&overflow_memory);
/// A pre-startup socket that has sent nothing for this long may be replaced
/// by a new connection when the queue is full (RB-22). Clients send their
/// SSLRequest or StartupMessage immediately, so silent sockets cannot crowd
/// them out; while nothing is replaceable, new connections wait in the
/// kernel backlog instead of being accepted and reset.
const silent_admission_grace_ns: i64 = 50 * 1000000;

/// The queue slot a new pre-startup socket would take, evicting the oldest
/// silent socket past its grace when the queue is full.
fn overflowSlot(now: i64, evict: bool) ?*OverflowCancel {
    var oldest: ?*OverflowCancel = null;
    for (overflow_cancels) |*pending| {
        if (pending.socket == tcp.invalid_socket) return pending;
        if (pending.active or pending.output_len != 0 or now - pending.accepted < silent_admission_grace_ns) continue;
        if (oldest == null or pending.accepted < oldest.?.accepted) oldest = pending;
    }
    const victim = oldest orelse return null;
    if (evict) victim.close();
    return victim;
}

fn overflowRoom(now: i64) bool {
    return overflowSlot(now, false) != null;
}

fn queueOverflowCancel(socket: tcp.Socket) bool {
    const now = monotonicClock();
    const pending = overflowSlot(now, true) orelse return false;
    pending.* = .{ .socket = socket, .deadline = now + admission_timeout_ns, .accepted = now };
    // Most clients send their first frame with the connection: answer it now.
    pending.poll(now);
    return true;
}

/// Pending pre-startup sockets join the acceptor's wait set (PERF-07), so a
/// negotiation round trip is served when its bytes arrive, not on the next tick.
fn overflowWaitSet(sockets: []tcp.Socket, readable: []bool, writable: []bool) usize {
    var count: usize = 0;
    for (overflow_cancels) |*pending| {
        if (pending.socket == tcp.invalid_socket or count == sockets.len) continue;
        sockets[count] = pending.socket;
        writable[count] = pending.output_sent < pending.output_len;
        readable[count] = !writable[count];
        count += 1;
    }
    return count;
}

/// Wait time bounded by the nearest pre-startup deadline or eviction grace.
fn overflowTimeout(now: i64, ceiling: u32) u32 {
    var timeout = ceiling;
    for (overflow_cancels) |*pending| {
        if (pending.socket == tcp.invalid_socket) continue;
        timeout = deadlinePollMs(now, pending.deadline, timeout);
        if (!pending.active) timeout = deadlinePollMs(now, pending.accepted + silent_admission_grace_ns, timeout);
    }
    return timeout;
}

fn pollOverflowCancels(now: i64) void {
    for (overflow_cancels) |*pending| pending.poll(now);
}

/// Execution hook: bounded nonblocking control I/O, at most once per millisecond.
/// Preserve ordinary startup bytes for the reactor; never dispatch another SQL
/// statement or touch the executing client's shared database/session here.
fn pollInterrupts(_: ?*anyopaque, _: u64) void {
    const now = monotonicClock();
    if (now < next_interrupt_poll) return;
    next_interrupt_poll = now + 1000000;
    if (running_client) |client| {
        // Shutting down: end the running statement and then the session
        // with FATAL 57P01 only (its 57014 reply is dropped), as a
        // PostgreSQL backend does on SIGTERM.
        if (lifecycle.requested()) {
            const key = client.cancel_key.load(.acquire);
            if (client.protocol == .postgres and key != 0) client.terminate_request.store(key, .release);
            client.connection.requestCancel();
        } else if (client.peerGone()) client.connection.requestCancel();
    }
    if (!lifecycle.requested()) for (interrupt_listeners) |listener|
        acceptConnections(listener, .postgres, interrupt_max_clients, 4, null) catch {};
    pollOverflowCancels(now);
    for (clients[0..interrupt_max_clients]) |*client| {
        if (client.socket == tcp.invalid_socket or client.protocol != .postgres or client.session.postgres.startup or client.closing or client.input_start != 0) continue;
        if (client.transport) |transport| {
            // During a query, drive only TLS and control traffic. Leave an
            // ordinary decrypted startup packet for the reactor to dispatch.
            if (client.input_len < 16) {
                if (transport.receive(client.socket) catch { client.close(); continue; }) client.touched = now;
                client.pullTls(transport) catch { client.close(); continue; };
                client.flush() catch { client.close(); continue; };
            }
            if (!transport.established()) continue;
        } else if (client.input_len < 16) {
            // Startup connections have not consumed any input yet.
            const n = (tcp.recv(client.socket, client.input[client.input_len..16]) catch continue) orelse continue;
            client.input_len += n;
        }
        if (pg.parseCancel(client.input[0..client.input_len])) |key| {
            cancelBackend(key);
            // Over TLS, end with close_notify as PostgreSQL does: libpq fails
            // a cancel whose TLS stream just stops ("unexpected eof").
            if (client.transport != null) {
                client.input_len = 0;
                client.closing = true;
                client.flush() catch client.close();
            } else client.close();
        }
    }
}

// Bounded connection setup shared by the reactor and interrupt polling. No SQL
// is dispatched here; a fresh connection owns no transaction or shared session.
// Only the acceptor writes this list. Worker retirement also passes through
// state 1, so that state alone cannot identify an acceptor-owned client.
const TlsAdmissions = [capacity]?i64;
var tls_retirement: threads.Signal = .{};

fn freeTlsSlot(pending: *const TlsAdmissions, max_clients: usize) ?usize {
    const epoch = tls_retirement.epoch.load(.acquire);
    var retiring = false;
    for (clients[0..max_clients], pending[0..max_clients], 0..) |*candidate, deadline, slot| {
        const state = candidate.state.load(.acquire);
        if (state == 0) return slot;
        retiring = retiring or state == 3 or (state == 1 and deadline == null);
    }
    if (!retiring) return null;
    // A worker already owns the close. Give it one normal acceptor poll
    // interval to hand off the slot, instead of resetting this connection.
    tls_retirement.wait(epoch, 10);
    for (clients[0..max_clients], 0..) |*candidate, slot| {
        if (candidate.state.load(.acquire) == 0) return slot;
    }
    return null;
}

fn waitAcceptor(listener: tcp.Socket, sockets: []const tcp.Socket, read: []bool, write: []bool, timeout_ms: u32) !bool {
    if (sockets.len <= tcp.max_clients) return tcp.waitMasked(listener, sockets, read, write, timeout_ms);
    var scratch: [overflow_cancels.len + capacity + listening.max_listeners + 2]tcp.WaitDescriptor = undefined;
    return tcp.waitMaskedWithScratch(listener, sockets, read, write, timeout_ms, &scratch);
}

fn acceptConnections(listener: tcp.Socket, protocol: Protocol, max_clients: usize, limit: usize, admissions: ?*TlsAdmissions) !void {
    for (0..limit) |_| {
        // Backpressure (RB-22): with no pre-startup slot free, new plaintext
        // PostgreSQL connections stay in the kernel backlog.
        if (protocol == .postgres and tls_slots.len == 0 and !overflowRoom(monotonicClock())) break;
        const socket = (tcp.accept(listener) catch break) orelse break;
        if (protocol == .postgres and tls_slots.len == 0) {
            if (!queueOverflowCancel(socket)) tcp.close(socket);
            continue;
        }
        const free: ?usize = if (admissions) |pending| freeTlsSlot(pending, max_clients) else blk: {
            for (clients[0..max_clients], 0..) |*candidate, index| {
                if (candidate.state.load(.acquire) == 0) break :blk index;
            }
            break :blk null;
        };
        const slot = free orelse {
            // A saturated TLS listener closes without plaintext PG or TLS
            // negotiation. The plaintext overflow queue must never see it.
            if (tls_slots.len != 0 or protocol != .postgres or !queueOverflowCancel(socket)) {
                tcp.close(socket);
                admissionRejected("connection_limit", protocol);
            }
            continue;
        };
        configureClient(socket, protocol, slot, &.{}, admissions != null) catch |err| {
            tcp.close(socket);
            admissionRejected(@errorName(err), protocol);
            continue;
        };
        if (admissions) |pending| pending[slot] = monotonicClock() + admission_timeout_ns;
    }
}

fn startPostgresSession(client: *Client) void {
    client.session = .{ .postgres = undefined };
    client.session.postgres.initInPlace();
    client.session.postgres.copy_lines = copy_lines;
}

fn startMysqlSession(client: *Client) void {
    client.session = .{ .mysql = undefined };
    client.session.mysql.initInPlace();
}

fn startMssqlSession(client: *Client) void {
    client.session = .{ .mssql = undefined };
    client.session.mssql.initInPlace();
}

fn configureClient(socket: tcp.Socket, protocol: Protocol, slot: usize, initial: []const u8, defer_ready: bool) !void {
    const client = &clients[slot];
    client.state.store(1, .release);
    client.cancel_key.store(0, .release);
    client.cancel_request.store(0, .release);
    client.terminate_request.store(0, .release);
    client.socket = socket;
    client.login_logged = false;
    notePeer(client);
    client.backend_start_us = wallClock();
    client.result_region = .{};
    client.output_region = .{};
    client.startup_region = .{};
    client.transport = null;
    client.upgrade = null;
    client.database_binding = null;
    client.credential_database = 0;
    client.notify_seen = 0;
    client.result_rows_high = 0;
    client.output_high = 0;
    client.result_values_high = 0;
    const home = if (parallel) slot % reactor_count else 0;
    // A reactor held by a long statement could not greet it.
    const owner = if (parallel and reactors[home].held.load(.acquire)) freeReactor(home) orelse home else home;
    client.lent = owner != home and !reactors[home].locality_enabled;
    if (client.lent) _ = lent_clients.fetchAdd(1, .acq_rel);
    client.deferred = false;
    client.reactor_owner.store(@intCast(owner), .monotonic);
    client.locality_preference = max_reactors;
    client.reader = if (parallel or inline_postgres) &reactors[owner].reader else null;
    client.read_deadline = null;
    client.idle_transaction_deadline = null;
    client.idle_transaction_after_flush_ms = 0;
    client.output = &.{};
    client.blocked = false;
    client.waiter_reactor = null;
    client.connection.initInPlace(store, next_id);
    client.connection.postgres_version = selected_postgres_compat;
    if (comptime @hasDecl(DB, "PrimaryKeyPlanStorage") and DB.PrimaryKeyPlanStorage != void) client.connection.bindPrimaryKeyPlans(&client.pk_plans);
    next_id +%= 1;
    if (next_id == 0) next_id = 1;
    // Each protocol selects its union member and initializes it in place in
    // its own never-inlined function: Debug builds give every assignment of
    // the session union a full-size stack temporary, and three of them in
    // one frame outgrew the 16 MiB Debug stack.
    switch (protocol) {
        .postgres => @call(.never_inline, startPostgresSession, .{client}),
        .mysql => @call(.never_inline, startMysqlSession, .{client}),
        .mssql => @call(.never_inline, startMssqlSession, .{client}),
    }
    client.protocol = protocol;
    // The accept/admission queue retains the socket on setup failure so it can
    // emit a PostgreSQL resource error instead of silently resetting TCP.
    errdefer {client.socket=tcp.invalid_socket;client.close();}
    try provisionClient(client);
    if (tls_slots.len != 0 and protocol == .postgres) client.transport = try tls_slots[slot].open(&tls_credentials);
    if (protocol == .mysql) {
        try configureMysqlLogin(&client.session.mysql);
        try configureMysqlConnection(client, slot);
    }
    if (protocol == .mssql) {
        if (password_source) |source| try client.session.mssql.configureAuthentication(.{ .source = source, .bind_role = bind_catalog_role, .catalog = catalog_passwords });
        if (tls_slots.len != 0) try client.session.mssql.offerEncryption();
    }
    if (protocol == .postgres) {
        if (cluster_options.database_cluster) {
            try client.startup_region.reserve(&memory_ledger, pg.routed_startup_capacity);
            try client.session.postgres.configureStartupAdmission(.{
                .context = @ptrCast(client), .scratch = client.startup_region.memory.bytes,
                .admit = &clusterAdmit, .utility = &clusterCommand, .lookup = &clusterCredentials,
            });
        }
        // BackendKeyData: pid = slot + 1, fresh 32-bit secret.
        var secret: [4]u8 = undefined;
        try entropy.fill(&secret);
        client.cancel_secret = std.mem.readInt(u32, &secret, .little);
        client.session.postgres.configureBackendKey(@intCast(slot + 1), client.cancel_secret);
        // Frames up to the input buffer (tag byte included); larger Query,
        // Parse, Bind and FunctionCall frames are drained and answered 54000.
        if (comptime @hasDecl(PG, "configureMaxMessage")) client.session.postgres.configureMaxMessage(input_capacity - 1);
        if (catalog_credentials != null or verifier != null) {
            var random: [24]u8 = undefined;
            try entropy.fill(&random);
            var nonce: [32]u8 = undefined;
            _ = std.base64.standard.Encoder.encode(&nonce, &random);
            if (catalog_credentials) |*credentials| {
                try client.session.postgres.configureRoleCredentials(credentials, &nonce);
            } else if (verifier) |*credential| {
                if (bind_catalog_role) {
                    try client.session.postgres.configureRoleAuthentication(credential, &nonce);
                } else {
                    try client.session.postgres.configureAuthentication(credential, &nonce);
                }
            }
            if (catalog_passwords) try client.session.postgres.configureCatalogPasswords();
        }
    }
    @memcpy(client.input[0..initial.len], initial);
    client.input_len = initial.len;
    client.ordinary_bytes = 0;
    client.local_admission = 0;
    client.local_direct_seen = 0;
    client.input_start = 0;
    client.output_len = 0;
    client.output_sent = 0;
    client.closing = false;
    client.touched = sig.os.clockMonotonicNs();
    client.admitted_at = client.touched;
    client.output_len = switch (client.session) {
        .postgres => 0,
        .mysql => |*session| try session.begin(client.output),
        .mssql => |*session| try session.begin(client.output),
    };
    if (!defer_ready) publishClient(client);
}

/// caching_sha2_password with a fresh 20-byte nonce (no zero bytes) and
/// CLIENT_SSL when TLS is configured.
fn configureMysqlLogin(session: *MySQL) !void {
    if (password_source) |source| {
        var nonce: [mysql.nonce_bytes]u8 = undefined;
        if (!mysqlNonce(session, &nonce)) return error.EntropyUnavailable;
        try session.configureAuthentication(.{ .source = source, .cache = &fast_auth, .bind_role = bind_catalog_role, .catalog = catalog_passwords }, &nonce);
    }
    if (tls_slots.len != 0) try session.offerTls();
}

/// The connection id (slot + 1, as a PostgreSQL backend's pid) and what
/// KILL, COM_STATISTICS and COM_CHANGE_USER need of the server. The cancel
/// key is KILL's: no client learns the secret.
fn configureMysqlConnection(client: *Client, slot: usize) !void {
    var secret: [4]u8 = undefined;
    try entropy.fill(&secret);
    client.cancel_secret = std.mem.readInt(u32, &secret, .little);
    try client.session.mysql.configureConnection(@intCast(slot + 1), .{
        .context = client, .kill = &mysqlKill, .statistics = &mysqlStatistics, .nonce = &mysqlNonce,
    });
}

fn publishClient(client: *Client) void {
    if (client.protocol != .mssql) client.cancel_key.store((@as(u64, client.cancel_secret) << 1) | 1, .release);
    client.state.store(2, .release);
    monitor.count(&monitor.counters.connections_total);
    if (parallel or inline_postgres) reactors[client.reactor_owner.load(.acquire)].signal.notify();
}

// Perform only transport negotiation and inspect the first untyped PG frame.
// SQL and authentication run on the assigned reactor. An executing reactor
// cannot delay a separate encrypted cancel connection owned by the acceptor.
fn driveTlsAdmission(client: *Client, deadline: *?i64) !void {
    const transport = client.transport.?;
    if (!client.closing) {
        try client.pullTls(transport);
        if (transport.established()) {
            switch (pg.classifyStartup(client.input[0..client.input_len])) {
                .incomplete => if (transport.peer_closed) return error.EndOfStream,
                .startup => {
                    deadline.* = null;
                    publishClient(client);
                    return;
                },
                .cancel => |key| {
                    if (client.input_len != 16) return error.InvalidStartup;
                    cancelBackend(key);
                    client.closing = true;
                },
                else => return error.InvalidStartup,
            }
        }
    }
    try client.flush();
    if (client.socket == tcp.invalid_socket) deadline.* = null;
}

const max_reactors = capacity;
var reactor_count: usize = 0;
var reactor_stop: std.atomic.Value(bool) = .init(false);
/// Committed NOTIFY count as last read under the store lock (any reactor).
var notification_sequence: std.atomic.Value(u64) = .init(0);
/// The same for each database of a cluster, by registry index.
var cluster_notifications: [cluster_entries_capacity]std.atomic.Value(u64) = @splat(.init(0));
var reactor_failed: std.atomic.Value(bool) = .init(false);
var reactors: [max_reactors]Reactor = @splat(.{});

/// Graceful shutdown (OPERATIONS.md "Service lifecycle"). After SIGTERM,
/// SIGINT, a Windows console event or a service stop, every loop stops
/// accepting; each PostgreSQL session ends like pg_terminate_backend (its
/// transaction rolls back, FATAL 57P01) and other sessions close; a running
/// statement is canceled at its next checkpoint. Connections still open
/// after the grace period are closed. Then the reactors and the checkpoint
/// worker join (an unselected background rotation is abandoned: the old
/// generation stays complete) and the WAL closes. Commits are durable before
/// they are acknowledged, so nothing is left to flush.
const shutdown_grace_ns: i64 = 5 * std.time.ns_per_s;
/// 0 while serving, then when remaining connections are closed.
var shutdown_deadline: std.atomic.Value(i64) = .init(0);

/// True once a shutdown was requested; the first caller starts it.
fn shuttingDown(now: i64) bool {
    if (!lifecycle.requested()) return false;
    if (shutdown_deadline.load(.acquire) == 0 and
        shutdown_deadline.cmpxchgStrong(0, now + shutdown_grace_ns, .acq_rel, .acquire) == null)
    {
        const sessions = liveClients();
        monitor.event(.info, "shutdown_requested", .{ .source = lifecycle.requestName(), .sessions = sessions });
        lifecycle.stopping(sessions);
    }
    return true;
}

fn liveClients() usize {
    var live: usize = 0;
    for (clients) |*client| {
        const state = client.state.load(.acquire);
        if (state == 1 or state == 2) live += 1;
    }
    return live;
}

/// The connection's owner loop, while shutting down.
fn shutdownClient(client: *Client, now: i64) void {
    if (client.socket == tcp.invalid_socket) return;
    if (now >= shutdown_deadline.load(.acquire)) return client.close();
    if (client.closing or client.terminateRequested()) return;
    const key = client.cancel_key.load(.acquire);
    if (client.protocol == .postgres and key != 0) {
        client.terminate_request.store(key, .release);
    } else client.close();
}

/// Parallel acceptor: interrupt statements running on reactors (the
/// pg_terminate_backend path), until every connection has ended.
fn drainReactors() void {
    while (!reactor_stop.load(.acquire)) {
        const now = monotonicClock();
        _ = shuttingDown(now);
        for (clients) |*client| {
            if (client.state.load(.acquire) != 2) continue;
            // TDS sessions have no key; their reactors close them.
            const key = client.cancel_key.load(.acquire);
            if (key == 0 or client.terminate_request.load(.acquire) == key) continue;
            client.terminate_request.store(key, .release);
            client.cancel_request.store(key, .release);
        }
        for (reactors[0..reactor_count]) |*reactor| reactor.signal.notify();
        if (liveClients() == 0 or now >= shutdown_deadline.load(.acquire) + std.time.ns_per_s) return;
        sleepMicroseconds(10000);
    }
}

fn validateWorkers(options: Options) !void {
    if (options.workers == 0 or options.workers > max_reactors or options.workers > options.max_clients) return error.InvalidServerOptions;
    if (options.read_cache_bytes != 0 and options.workers < 2) return error.InvalidServerOptions;
    if (options.workers > 1 and !threads.available) return error.WorkersUnsupportedOnPlatform;
    if (options.reactor_cpu_locality and (!locality_available or options.workers < 2))
        return error.ReactorLocalityUnsupported;
    if (options.reactor_idle_priority and (!locality_available or options.workers < 2))
        return error.ReactorIdlePriorityUnsupported;
    if (options.table_map_fd) |fd| {
        if (!owned_pages.bpf_mapping_supported or fd <= 2 or options.database_cluster) return error.InvalidServerOptions;
    }
    if (options.flow_map_fd) |fd| {
        if (FlowRegistry == void or fd <= 2 or options.table_map_fd == null or options.protocol != .postgres or
            options.tls_certificate_file != null or options.mysql_port != null or options.mssql_port != null)
            return error.InvalidServerOptions;
    }
}

fn inlinePostgres(options: Options) bool {
    return options.workers == 1 and options.protocol == .postgres and options.mysql_port == null and
        options.mssql_port == null and options.tls_certificate_file == null and !options.database_cluster and
        options.listen_addresses.len == 1;
}

fn validateClientLimit(options: Options) !void {
    if (options.max_clients == 0 or options.max_clients > capacity) return error.InvalidServerOptions;
    if (options.max_clients <= standard_capacity) return;
    const os = @import("builtin").os.tag;
    if (os != .linux and os != .windows and os != .macos) return error.InvalidServerOptions;
    if (options.protocol != .postgres or options.mysql_port != null or options.mssql_port != null or
        options.database_cluster or options.max_prepared_transactions != 0) return error.InvalidServerOptions;
}

fn waitServer(listener: tcp.Socket, sockets: []const tcp.Socket, read: []bool, write: []bool, timeout_ms: u32) !bool {
    if (comptime capacity <= standard_capacity) return tcp.waitMasked(listener, sockets, read, write, timeout_ms);
    if (sockets.len <= tcp.max_clients) return tcp.waitMasked(listener, sockets, read, write, timeout_ms);
    var scratch: [capacity + 3]tcp.WaitDescriptor = undefined;
    return tcp.waitMaskedWithScratch(listener, sockets, read, write, timeout_ms, &scratch);
}

const locality_available = @import("builtin").os.tag == .linux and @hasDecl(threads, "affinity") and @hasDecl(tcp, "incomingCpu");
const Placement = if (locality_available) struct {
    const Self = @This();
    cpus: [max_reactors]usize = undefined,

    fn init(self: *Self, worker_count: usize) !void {
        const cpus = threads.affinity.current(&self.cpus) orelse return error.ReactorLocalityUnsupported;
        if (cpus.len != worker_count) return error.ReactorLocalityNeedsOneCpuPerWorker;
    }

    fn migrate(self: *const Self, reactor: *Reactor, client: *Client, now: i64) bool {
        if (client.protocol != .postgres or !client.session.postgres.startup or !client.settled() or
            client.connection.transactionStatus() != 'I' or client.sessionDeadline() != null or
            client.cancel_request.load(.acquire) != 0 or client.terminateRequested() or
            now - client.touched > 64000000) return false;
        const cpu = tcp.incomingCpu(client.socket) orelse return false;
        reactor_stats.locality_samples += 1;
        const target = std.mem.indexOfScalar(usize, self.cpus[0..reactor_count], cpu) orelse return false;
        const previous = client.locality_preference;
        client.locality_preference = target;
        if (previous != target or target == reactor.index) return false;
        // No buffered protocol turn or outstanding I/O survives a handoff.
        // Keep the socket, cancellation key, transaction and prepared state.
        // The destination owns every subsequent access after publication.
        reactor_stats.locality_handoffs += 1;
        client.reader = &reactors[target].reader;
        client.reactor_owner.store(@intCast(target), .release);
        reactors[target].signal.notify();
        return true;
    }
} else void;
var placement: Placement = if (locality_available) .{} else {};

/// A reactor pass that begins this long after the previous one was held
/// (by a long statement it ran, or behind the store lock), not waiting on
/// its sockets: every socket wait is bounded far below this.
const reactor_held_ns: i64 = 2 * std.time.ns_per_s;

/// The time a client has been idle as its reactor could observe it. While
/// the reactor was held it read no socket, so a request that arrived then
/// is still unread: that time is the reactor's, not the client's, and the
/// idle timeout restarts when the reactor resumes (`available_since`).
fn idleNs(now: i64, touched: i64, available_since: i64) i64 {
    return now - @max(touched, available_since);
}

/// Updates `available_since` at the start of a reactor pass.
fn notePass(now: i64, last_pass: *i64, available_since: *i64) void {
    if (last_pass.* != 0 and now - last_pass.* > reactor_held_ns) available_since.* = now;
    last_pass.* = now;
}

/// Clients served by another reactor than their slot's. While there are
/// none each reactor looks at its own slots only (every reactor_count-th).
var lent_clients: std.atomic.Value(u32) = .init(0);
var lend_turn: std.atomic.Value(u32) = .init(0);

/// A reactor that is not held by a long statement or a long wait, an idle
/// one if there is one.
fn freeReactor(except: usize) ?usize {
    const start = lend_turn.fetchAdd(1, .monotonic);
    var running: ?usize = null;
    for (0..reactor_count) |step| {
        const index = (start +% step) % reactor_count;
        if (index == except or reactors[index].held.load(.acquire)) continue;
        if (execution_activity.slots[index].value.load(.acquire) == 0) return index;
        if (running == null) running = index;
    }
    return running;
}

const Reactor = struct {
    thread: threads.Thread = .{},
    signal: threads.Signal = .{},
    reader:Reader=.{},
    index: usize = 0,
    idle_ms: u32 = 30000,
    /// This reactor's thread is in a long statement, or waits for one to
    /// end. Its other clients were lent and it gets none until it is back.
    held: std.atomic.Value(bool) = .init(false),
    /// The client whose turn it is; clients were lent during this pass.
    serving: ?*Client = null,
    lent_any: bool = false,
    /// Start of the previous pass, and when the reactor last resumed after
    /// being held (idleNs).
    last_pass: i64 = 0,
    available_since: i64 = 0,
    locality_enabled: bool = false,
    idle_priority: bool = false,
    locality_sample_at: i64 = 0,
    /// Spin-before-sleep: the configured bound, the adaptive window and
    /// the last socket progress. `received` reports a receive the spin
    /// already performed for the single-socket probe.
    spin_limit_ns: i64 = 0,
    spin_window_ns: i64 = 0,
    last_io: i64 = 0,
    received: bool = false,
    received_into_empty: bool = false,
    /// Steady-state passes reuse the last full pass's wait set while every
    /// connection stays settled (see run). The set, its timeout, the signal
    /// epoch it was built under and when.
    set_sockets: [capacity]tcp.Socket = undefined,
    set_readable: [capacity]bool = undefined,
    set_writable: [capacity]bool = undefined,
    set_owners: [capacity]usize = undefined,
    set_len: usize = 0,
    set_timeout_ms: u32 = 10,
    set_epoch: u32 = 0,
    set_built: i64 = 0,
    settled: bool = false,
    inline_listener: tcp.Socket = tcp.invalid_socket,
    inline_clients: usize = 0,
    /// Group commit: commits of this reactor's clients waiting for their
    /// flush, and the wakeup the flusher sends when one lands (the wait
    /// polls it beside the sockets while `parked` is nonzero).
    waker: tcp.Waker = .{},
    parked: std.atomic.Value(u32) = .init(0),
    /// Clients of this reactor parked on a lock (setBlocked): the wait
    /// polls the waker too, and lock releases notify it.
    waiting: std.atomic.Value(u32) = .init(0),

    const min_spin_window_ns: i64 = 8000;
    /// Upper bound between full passes (timers, cancels, notifications,
    /// idle timeouts and new connections are checked at least this often).
    const full_pass_interval_ns: i64 = 1000000;

    /// Socket readiness for one reactor pass. After socket progress the
    /// reactor keeps probing its sockets without sleeping for the adaptive
    /// spin window. A synchronous request/response peer then finds it
    /// awake: delivering the next request needs no scheduler wakeup, timer
    /// re-arm or cross-processor interrupt on either side. Between empty
    /// probes the reactor offers its time slice to other runnable threads,
    /// so on a fully loaded machine spinning costs scheduling rounds, not
    /// starved peers. The window halves when traffic returns only after
    /// the reactor gave up and slept beyond the bound, so idle or sparse
    /// connections stop spinning; it doubles (up to the bound) when a
    /// sleep ended within the bound. A spin never outlasts `timeout_ms`,
    /// which bounds admission, cancellation and timer latency as before.
    /// Requests, ordering and results are unchanged: a probe is the same
    /// readiness test with a zero timeout, or the receive itself.
    fn wait(self: *Reactor, comptime local_admission: bool, owners: []const usize, sockets: []const tcp.Socket, readable: []bool, writable: []bool, timeout_ms: u32) !void {
        self.received = false;
        const start = sig.os.clockMonotonicNs();
        if (local_admission) {
            const listener = if (overflowRoom(start) and !lifecycle.requested()) self.inline_listener else tcp.invalid_socket;
            if (try waitServer(listener, sockets, readable, writable, timeout_ms))
                self.set_built = start - full_pass_interval_ns;
            return;
        }
        if (self.parked.load(.seq_cst) != 0 or (self.waiting.load(.seq_cst) != 0 and self.waker.opened())) {
            // A commit waits for its flush, or a client for a lock: sleep on
            // the sockets and the waker together (no spinning), however long
            // the flush or the lock holder takes.
            if (try waitServer(self.waker.receiver, sockets, readable, writable, timeout_ms)) self.waker.drain();
            return;
        }
        if (timeout_ms != 0 and self.spin_window_ns != 0 and start - self.last_io < self.spin_window_ns) {
            const until = @min(self.last_io + self.spin_window_ns, start + @as(i64, timeout_ms) * 1000000);
            // One plaintext socket that only reads: its receive attempt is
            // the probe (no separate readiness call before the data).
            const single: ?*Client = if (sockets.len == 1 and readable[0] and !writable[0] and clients[owners[0]].transport == null) &clients[owners[0]] else null;
            var want_read: [capacity]bool = undefined;
            var want_write: [capacity]bool = undefined;
            @memcpy(want_read[0..sockets.len], readable);
            @memcpy(want_write[0..sockets.len], writable);
            var first = true;
            while (true) {
                if (!first) {
                    const before = sig.os.clockMonotonicNs();
                    if (before >= until) break;
                    reactor_stats.yields += 1;
                    threads.yieldProcessor();
                    // Nothing else wanted this processor: pace the next
                    // probe with pause hints instead of back-to-back system
                    // calls, leaving a sibling hardware thread its units.
                    if (sig.os.clockMonotonicNs() - before < 2000) {
                        for (0..32) |_| std.atomic.spinLoopHint();
                    }
                }
                first = false;
                reactor_stats.probes += 1;
                if (single) |client| {
                    const before = client.input_len;
                    // A failed receive leaves the error to the reader pass.
                    client.receive() catch return;
                    if (client.input_len != before) {
                        self.received = true;
                        self.received_into_empty = before == 0;
                        return;
                    }
                    continue;
                }
                @memcpy(readable, want_read[0..sockets.len]);
                @memcpy(writable, want_write[0..sockets.len]);
                _ = try waitServer(tcp.invalid_socket, sockets, readable, writable, 0);
                for (readable, writable) |r, w| if (r or w) return;
            }
            @memcpy(readable, want_read[0..sockets.len]);
            @memcpy(writable, want_write[0..sockets.len]);
        }
        const idle_since = self.last_io;
        if (timeout_ms != 0) reactor_stats.waits += 1;
        _ = try waitServer(tcp.invalid_socket, sockets, readable, writable, timeout_ms);
        if (self.spin_limit_ns == 0 or idle_since == 0) return;
        for (readable, writable) |r, w| if (r or w) {
            const gap = sig.os.clockMonotonicNs() - idle_since;
            self.spin_window_ns = if (gap <= self.spin_limit_ns)
                @min(self.spin_limit_ns, @max(self.spin_window_ns * 2, min_spin_window_ns))
            else if (@divTrunc(self.spin_window_ns, 2) < min_spin_window_ns) 0 else @divTrunc(self.spin_window_ns, 2);
            return;
        };
    }

    fn entry(context: ?*anyopaque) void {
        const self: *Reactor = @ptrCast(@alignCast(context.?));
        self.run(false) catch {
            reactor_failed.store(true, .release);
            reactor_stop.store(true, .release);
            for (&reactors) |*reactor| reactor.signal.notify();
        };
    }

    fn run(self: *Reactor, comptime local_admission: bool) !void {
        current_reactor = self;
        defer current_reactor = null;
        defer self.reader.close();
        if (comptime locality_available) if (self.locality_enabled) try threads.affinity.pinCurrent(placement.cpus[self.index]);
        if (comptime locality_available) if (self.idle_priority) try threads.affinity.idlePriorityCurrent();
        while (!reactor_stop.load(.acquire)) {
            const epoch = self.signal.epoch.load(.acquire);
            if (self.held.load(.monotonic)) self.held.store(false, .release);
            self.lent_any = false;
            const every_slot = self.locality_enabled or lent_clients.load(.acquire) != 0;
            const first_slot = if (every_slot) 0 else self.index;
            const stride = if (every_slot) 1 else reactor_count;
            var sockets: [capacity]tcp.Socket = undefined;
            var readable: [capacity]bool = undefined;
            var writable: [capacity]bool = undefined;
            var owners: [capacity]usize = undefined;
            var active: usize = 0;
            var buffered = false;
            var poll_timeout_ms: u32 = 10;
            const now = sig.os.clockMonotonicNs();
            pass_clock = now;
            notePass(now, &self.last_pass, &self.available_since);
            if (local_admission) monitorTick(now);
            // Steady state: the last pass answered every request on the
            // fused read path and left each connection settled (no input,
            // output, lock wait, close or TLS state), nothing was admitted,
            // and a full pass ran within the last millisecond. The full
            // pass would rebuild the same wait set, so wait on it directly;
            // timers, cancels, notifications and idle timeouts keep their
            // millisecond checks.
            if (self.settled and epoch == self.set_epoch and now - self.set_built < full_pass_interval_ns) {
                active = self.set_len;
                @memcpy(sockets[0..active], self.set_sockets[0..active]);
                @memcpy(readable[0..active], self.set_readable[0..active]);
                @memcpy(writable[0..active], self.set_writable[0..active]);
                @memcpy(owners[0..active], self.set_owners[0..active]);
                poll_timeout_ms = self.set_timeout_ms;
            } else {
                const stopping = shuttingDown(now);
                if (local_admission and !stopping) {
                    try acceptConnections(self.inline_listener, .postgres, self.inline_clients, capacity, null);
                    pollOverflowCancels(now);
                }
                // Shared store state, timers and cancellation are read only while
                // holding the same mutex used for execution and disconnection.
                var woken: [capacity]usize = undefined;
                var woken_count: usize = 0;
                var check_waiters = false;
                var slot = first_slot;
                while (slot < clients.len) : (slot += stride) {
                    const client = &clients[slot];
                    if (!self.owns(client, every_slot)) continue;
                    if (!client.activeAfterService()) continue;
                    check_waiters = check_waiters or client.blocked or client.cancel_request.load(.acquire) != 0;
                }
                // Runnable connections handle interrupts during dispatch. Only a
                // blocked connection or an already published cancel needs a pass
                // under the shared store lock before processing socket traffic.
                // A busy store lock skips the waiter check for this pass; a
                // lock waiter then rechecks after a 1 ms wait, not the full
                // poll (its wakeup may already have been consumed).
                const checked = check_waiters and store_mutex.tryLock();
                if (check_waiters and !checked) poll_timeout_ms = 1;
                if (checked) {
                    if (mapped_table_epoch) |epoch_state| epoch_state.beginWrite();
                    store.now_ns = now;
                    slot = first_slot;
                    while (slot < clients.len) : (slot += stride) {
                        const client = &clients[slot];
                        if (!self.owns(client, every_slot)) continue;
                        if (client.state.load(.acquire) != 2) continue;
                        // A deferred statement still waits for its turn: the
                        // cancel stays for its first execution poll.
                        if (!client.deferred and client.cancel_request.load(.acquire) != 0)
                            pollWorkerInterrupts(client, client.connection.id);
                        if (!client.blocked) continue;
                        if (cluster_options.database_cluster) client.connection.store.now_ns = now;
                        // A TDS client cancels on its own connection.
                        if (client.protocol == .mssql and client.noteAttention()) client.connection.requestCancel();
                        if (!client.connection.wakeReady()) continue;
                        var position = woken_count;
                        while (position != 0 and clients[woken[position - 1]].connection.waitStart() > client.connection.waitStart()) : (position -= 1)
                            woken[position] = woken[position - 1];
                        woken[position] = slot;
                        woken_count += 1;
                    }
                    if (mapped_table_epoch) |epoch_state| epoch_state.publish();
                    store_mutex.unlock();
                }
                for (woken[0..woken_count]) |index| {
                    const client = &clients[index];
                    if (!self.owns(client, every_slot)) continue;
                    self.serving = client;
                    client.setBlocked(false);
                    if (client.serve()) buffered = true;
                }
                const observe_locality = self.locality_enabled and now >= self.locality_sample_at;
                if (observe_locality) self.locality_sample_at = now + 16000000;
                slot = first_slot;
                while (slot < clients.len) : (slot += stride) {
                    const client = &clients[slot];
                    if (!self.owns(client, every_slot)) continue;
                    self.serving = client;
                    if (!client.activeAfterService()) continue;
                    if (stopping) {
                        shutdownClient(client, now);
                        if (!client.activeAfterService()) continue;
                    }
                    client.pollResultStream(now);
                    client.expireSessionTimeout(now);
                    if (!client.activeAfterService()) continue;
                    client.noteLocalActivity(now);
                    if (client.blocked) client.touched = now;
                    if (!client.deferred and (idleNs(now, client.touched, self.available_since) >= @as(i64,self.idle_ms)*1000000 or client.loginExpired(now, self.available_since))) {
                        client.expireConnection();
                        _ = client.activeAfterService();
                        continue;
                    }
                    if (client.serve()) buffered = true;
                    if (!client.activeAfterService()) continue;
                    if (comptime locality_available) if (observe_locality and client.commit_wait == 0 and !client.blocked and placement.migrate(self, client, now)) continue;
                    if (client.lent and client.settled() and self.returnClient(client, slot % reactor_count)) continue;
                    if (client.sessionDeadline()) |due| poll_timeout_ms = deadlinePollMs(monotonicClock(), due, poll_timeout_ms);
                    sockets[active] = client.socket;
                    readable[active] = client.wantsRead();
                    writable[active] = client.wantsWrite();
                    owners[active] = slot;
                    active += 1;
                }
                // Clients gathered above may be another reactor's by now.
                if (self.lent_any) {
                    self.settled = false;
                    continue;
                }
                // Inline admission owns the listener: done once every
                // connection has ended (parallel: the acceptor decides).
                if (stopping and local_admission and active == 0) return;
                if (active == 0) {
                    self.settled = false;
                    reportReactorStats(self.index, &self.reader);
                    self.reader.close();
                    if (local_admission) {
                        const listener = if (overflowRoom(now)) self.inline_listener else tcp.invalid_socket;
                        _ = try waitServer(listener, &.{}, &.{}, &.{}, overflowTimeout(now, 100));
                    } else self.signal.wait(epoch, 100);
                    continue;
                }
                self.reader.releaseIdleValues(activityClock());
                @memcpy(self.set_sockets[0..active], sockets[0..active]);
                @memcpy(self.set_readable[0..active], readable[0..active]);
                @memcpy(self.set_writable[0..active], writable[0..active]);
                @memcpy(self.set_owners[0..active], owners[0..active]);
                self.set_len = active;
                self.set_timeout_ms = poll_timeout_ms;
                self.set_epoch = epoch;
                self.set_built = now;
            }
            // Finite poll bounds new admission, cancellation and shutdown
            // latency without introducing a second socket wakeup protocol.
            try self.wait(local_admission, owners[0..active], sockets[0..active], readable[0..active], writable[0..active], if (buffered) 0 else poll_timeout_ms);
            // A reactor owns these slots through the wait. Newly admitted
            // clients have no readiness result until the next iteration.
            pass_clock = sig.os.clockMonotonicNs();
            var progress = false;
            var settled = !buffered;
            for (owners[0..active], readable[0..active], writable[0..active]) |owner, can_read, can_write| {
                const client = &clients[owner];
                if (self.lent_any and !self.owns(client, true)) { settled = false; continue; }
                self.serving = client;
                const touched = client.touched;
                if (can_write) {
                    settled = false;
                    client.flush() catch client.close();
                }
                if (!client.activeAfterService()) { progress = true; settled = false; continue; }
                if (can_read) (if (self.received) client.dispatchReceived(self.received_into_empty) else client.receiveReady()) catch {
                    client.close();
                    _ = client.activeAfterService();
                };
                if (self.received or client.socket == tcp.invalid_socket or client.touched != touched) progress = true;
                if (!client.settled()) settled = false;
            }
            // The wait set still lists clients lent during this loop.
            self.settled = settled and !self.lent_any;
            if (progress) self.last_io = pass_clock;
        }
    }
    /// Give this reactor's clients, but the one being served, to reactors
    /// that are free: its thread is about to be busy or asleep for long.
    /// Called by that thread only, between any two steps of a statement.
    fn lendClients(self: *Reactor) void {
        if (!parallel) return;
        self.held.store(true, .release);
        for (clients, 0..) |*client, slot| {
            if (client == self.serving or !self.owns(client, true) or client.state.load(.acquire) != 2 or !client.movable()) continue;
            const target = freeReactor(self.index) orelse return;
            self.handOver(client, slot, target);
            self.lent_any = true;
        }
    }

    /// A lent client goes back once its slot's reactor is free again.
    fn returnClient(self: *Reactor, client: *Client, home: usize) bool {
        if (reactors[home].held.load(.acquire)) return false;
        self.handOver(client, home, home);
        return true;
    }

    /// The new reactor owns every access to the client once it is published.
    fn handOver(self: *Reactor, client: *Client, slot: usize, target: usize) void {
        const other = &reactors[target];
        if (client.waiter_reactor != null) {
            _ = other.waiting.fetchAdd(1, .seq_cst);
            client.waiter_reactor = other;
            _ = self.waiting.fetchSub(1, .seq_cst);
        }
        if (client.commit_reactor != null) {
            _ = other.parked.fetchAdd(1, .seq_cst);
            client.commit_reactor = other;
            _ = self.parked.fetchSub(1, .seq_cst);
        }
        client.reader = &other.reader;
        const was = client.lent;
        const lent = !self.locality_enabled and target != slot % reactor_count;
        client.lent = lent;
        if (lent and !was) _ = lent_clients.fetchAdd(1, .acq_rel);
        client.reactor_owner.store(@intCast(target), .release);
        if (was and !lent) _ = lent_clients.fetchSub(1, .acq_rel);
        reactor_stats.lent += 1;
        other.signal.notify();
    }

    /// `every_slot`: clients of other reactors are among those looked at.
    fn owns(self: *const Reactor, client: *const Client, every_slot: bool) bool {
        if (!every_slot and !self.lent_any) return true;
        // Acquire the state publication before reading this generation's
        // owner. Only that reactor can close or move an active slot.
        const state = client.state.load(.acquire);
        return (state == 2 or state == 3) and client.reactor_owner.load(.acquire) == self.index;
    }
};

fn runInline(options: Options, listener: tcp.Socket) !void {
    reactor_count = 1;
    reactor_stats_enabled = options.reactor_stats;
    storage_stats_enabled = options.storage_stats;
    reactor_stop.store(false, .release);
    data_gate = .init(1);
    execution_activity = .init(1);
    const reactor = &reactors[0];
    reactor.* = .{ .inline_listener = listener, .inline_clients = options.max_clients, .idle_ms = options.idle_ms };
    try reactor.run(true);
}

fn runParallel(options: Options, listeners: []const tcp.Socket, protocols: []const Protocol) !void {
    // Statement writers run beside detached readers (lockWriter); the
    // engine drains them before anything they could observe half done.
    sql.reader_exclusion.hooks = &reader_exclusion_hooks;
    reactor_count = options.workers;
    reactor_stats_enabled = options.reactor_stats;
    storage_stats_enabled = options.storage_stats;
    reactor_stop.store(false, .release); reactor_failed.store(false, .release);
    data_gate = .init(reactor_count);
    execution_activity = .init(reactor_count);
    // Helpers start before any reactor provisions a reader context; this
    // defer runs after every reactor (and so every scan) has been joined.
    // Without helpers every scan simply stays on its reactor.
    lanes.startObserved(laneHelpers(reactor_count), reactor_count,
        .{ .ptr = &execution_activity, .count = &@TypeOf(execution_activity).countOpaque }) catch {};
    defer lanes.stop();
    var started: usize = 0;
    defer {
        reactor_stop.store(true, .release);
        for (reactors[0..started]) |*reactor| reactor.signal.notify();
        for (reactors[0..started]) |*reactor| reactor.thread.join() catch @panic("cannot release live reactor ownership");
        for (reactors[0..reactor_count]) |*reactor| reactor.waker.close();
    }
    for (reactors[0..reactor_count], 0..) |*reactor, index| {
        reactor.* = .{
            .index = index, .reader = .{ .slot = index }, .idle_ms = options.idle_ms,
            .locality_enabled = options.reactor_cpu_locality,
            .idle_priority = options.reactor_idle_priority,
            .spin_limit_ns = @as(i64, options.reactor_spin_us) * 1000,
            .spin_window_ns = @as(i64, options.reactor_spin_us) * 1000,
        };
        // The waker carries flushed commits (with the flusher) and released
        // locks. Without one this reactor's commits wait for their flush in
        // place (settleCommit) and its lock waiters recheck on their poll.
        reactor.waker.open() catch |err|
            dataNotice(@errorName(err), " (no reactor waker; commits wait for their flush, lock waiters poll)\n");
    }
    for (reactors[0..reactor_count]) |*reactor| {
        try reactor.thread.start(&Reactor.entry, reactor);
        started += 1;
    }
    if (tls_slots.len != 0) return runTlsAcceptor(listeners, protocols, options.max_clients);
    while (!reactor_stop.load(.acquire)) {
        if (shuttingDown(sig.os.clockMonotonicNs())) {
            drainReactors();
            break;
        }
        for (listeners,protocols) |listener,protocol| try acceptConnections(listener,protocol,options.max_clients,capacity,null);
        const now = sig.os.clockMonotonicNs();
        pollOverflowCancels(now);
        monitorTick(now);
        var sockets: [listening.max_listeners + overflow_cancels.len]tcp.Socket = @splat(tcp.invalid_socket);
        var readable: [sockets.len]bool = @splat(false);
        var writable: [sockets.len]bool = @splat(false);
        var count: usize = 0;
        for (1..listeners.len) |index| {
            if (!listenerOpen(protocols[index], now)) continue;
            sockets[count]=listeners[index]; readable[count]=true; count += 1;
        }
        count += overflowWaitSet(sockets[count..], readable[count..], writable[count..]);
        // A full pre-startup queue holds new connections in the backlog:
        // leave the primary listener out of the wait until a slot frees.
        const primary = if (protocols[0] != .postgres or tls_slots.len != 0 or overflowRoom(now)) listeners[0] else tcp.invalid_socket;
        _ = try waitAcceptor(primary, sockets[0..count], readable[0..count], writable[0..count], overflowTimeout(now, 10));
    }
    if (reactor_failed.load(.acquire)) return error.ReactorFailed;
}

fn runTlsAcceptor(listeners: []const tcp.Socket, protocols: []const Protocol, max_clients: usize) !void {
    var pending: TlsAdmissions = @splat(null);
    // PostgreSQL negotiates TLS here before a reactor sees it; MySQL and TDS
    // connections go to their reactor at once and switch to TLS in-band.
    var primary = tcp.invalid_socket;
    var others: [listening.max_listeners]tcp.Socket = @splat(tcp.invalid_socket);
    var other_protocols: [listening.max_listeners]Protocol = @splat(.postgres);
    var other_count: usize = 0;
    for (listeners, protocols) |listener, protocol| {
        if (listener == tcp.invalid_socket) continue;
        if (protocol == .postgres and primary == tcp.invalid_socket) {
            primary = listener;
        } else {
            others[other_count] = listener;
            other_protocols[other_count] = protocol;
            other_count += 1;
        }
    }
    if (primary == tcp.invalid_socket) {
        primary = others[other_count - 1];
        other_count -= 1;
    }
    const primary_protocol = for (listeners, protocols) |listener, protocol| {
        if (listener == primary) break protocol;
    } else .postgres;
    while (!reactor_stop.load(.acquire)) {
        if (shuttingDown(monotonicClock())) {
            // TLS handshakes in progress here have no session yet.
            for (pending[0..max_clients], 0..) |*deadline, slot| if (deadline.* != null) {
                clients[slot].close();
                deadline.* = null;
            };
            drainReactors();
            break;
        }
        try acceptConnections(primary, primary_protocol, max_clients, capacity, if (primary_protocol == .postgres) &pending else null);
        for (others[0..other_count], other_protocols[0..other_count]) |listener, protocol|
            try acceptConnections(listener, protocol, max_clients, capacity, if (protocol == .postgres) &pending else null);
        var sockets: [capacity + listening.max_listeners]tcp.Socket = @splat(tcp.invalid_socket);
        var readable: [sockets.len]bool = @splat(false);
        var writable: [sockets.len]bool = @splat(false);
        const now = monotonicClock();
        monitorTick(now);
        var buffered = false;
        for (pending[0..max_clients], 0..) |*deadline, slot| {
            const due = deadline.* orelse continue;
            const client = &clients[slot];
            if (now >= due) {
                client.expireConnection();
                deadline.* = null;
                continue;
            }
            driveTlsAdmission(client, deadline) catch {
                client.close();
                deadline.* = null;
                continue;
            };
            if (deadline.* == null) continue;
            sockets[slot] = client.socket;
            readable[slot] = client.wantsRead();
            writable[slot] = client.wantsWrite();
            const transport = client.transport.?;
            if (transport.more and !transport.needsWrite()) buffered = true;
        }
        for (others[0..other_count], 0..) |listener, index| {
            sockets[max_clients + index] = listener;
            readable[max_clients + index] = true;
        }
        const waited = max_clients + other_count;
        _ = if (other_count <= 3)
            try waitServer(primary, sockets[0..waited], readable[0..waited], writable[0..waited], if (buffered) 0 else 10)
        else
            try waitAcceptor(primary, sockets[0..waited], readable[0..waited], writable[0..waited], if (buffered) 0 else 10);
        for (pending[0..max_clients], 0..) |*deadline, slot| {
            if (deadline.* == null) continue;
            const client = &clients[slot];
            if (writable[slot]) client.flush() catch client.close();
            if (client.socket != tcp.invalid_socket and readable[slot]) client.receive() catch client.close();
            if (client.socket == tcp.invalid_socket) deadline.* = null;
        }
    }
    if (reactor_failed.load(.acquire)) return error.ReactorFailed;
}

const ReadCachePlan = struct {
    bytes: usize = 0,
    region_bytes: u64 = 0,
    entries: usize = 0,
    rows: usize = 0,
    small_offset: usize = 0,
    small_bytes: usize = 0,
    projected_bytes: usize = 0,
    projected_entries: usize = 0,
    projected_rows: usize = 0,
};
const read_cache_key_bytes = 1024;
const projected_cache_min_scan_rows = 65536;

fn planReadCache(options: Options, has_large_projection: bool) !ReadCachePlan {
    if (options.read_cache_bytes == 0) return .{};
    if (options.protocol != .postgres or options.database_cluster or options.workers == 1) return error.InvalidServerOptions;
    const rows = @min(@as(usize, 128), options.result_rows);
    const projected_rows = if (has_large_projection) @min(@as(usize, 2048), options.result_rows) else 0;
    const layout = Raw.ReadResultCache.tieredLayoutForBytes(options.read_cache_bytes, read_cache_key_bytes, rows, projected_rows) catch return error.InvalidServerOptions;
    const charges = machine_capacity.startupCharges(&.{layout.bytes}, 0) catch return error.InvalidServerOptions;
    const projected_bytes = if (layout.projected) |medium| medium.bytes else 0;
    const projected_entries = if (layout.projected) |medium| medium.entries else 0;
    return .{
        .bytes=layout.bytes, .region_bytes=charges.rounded, .entries=layout.small.entries, .rows=rows,
        .small_offset=layout.small_offset, .small_bytes=layout.small.bytes,
        .projected_bytes=projected_bytes, .projected_entries=projected_entries,
        .projected_rows=if (projected_entries == 0) 0 else projected_rows,
    };
}

pub const RowStorage = enum { typed, dense };

/// Typed rows unless the options ask for dense rows, fixed integral banks
/// (--table-integral-words) or a shared table map (dense layout).
pub fn typedRowStorage(options: Options) !bool {
    // Table banks keep every table typed: a dense row takes the compiled
    // column width per version.
    if (comptime table_banks) {
        // A shared table map (--experimental-table-map-fd) holds the banks
        // themselves: typed rows are what the kernel reader understands.
        if (options.row_storage == .dense or options.table_integral_words != null) return error.InvalidServerOptions;
        return true;
    }
    const available = profile.integral_version_banks and options.table_integral_words == null and options.table_map_fd == null;
    if (options.row_storage) |choice| {
        if (choice == .typed and !available) return error.InvalidServerOptions;
        return choice == .typed;
    }
    return available;
}

/// Row bytes per version that --capacity auto sets aside for every table
/// slot under typed storage, whose rows are charged at CREATE TABLE. A
/// schema of about a dozen numeric and short text columns packs into it.
pub const auto_typed_row_bytes: u64 = 256;

const BankPolicy = if (table_banks) Raw.BankPolicy else void;
const SchemaBudget = if (table_banks) Raw.SchemaBudget else void;

const StoragePlan = struct {
    typed_rows: bool = false,
    max_rows: usize,
    versions: usize,
    /// Per-slot storage (no table banks): every slot's rows and versions.
    budgets: if (table_banks) void else [profile.tables]Raw.TableBudget,
    /// Table banks: the storage a new table takes and may grow to, the
    /// region bindBankMemory binds at the front (query references, then
    /// table_arena_words of table storage), the schema region after it, and
    /// the replay overlay's column pool (a base image restores its whole
    /// schema through it) after the replay overlay.
    bank_policy: BankPolicy,
    table_arena_words: usize = 0,
    schema_budget: SchemaBudget,
    schema_start: usize = 0,
    schema_bytes: usize = 0,
    replay_columns_start: usize = 0,
    replay_columns: usize = 0,
    /// Table banks: --table-rows / --table-versions size the first table
    /// created in each listed slot.
    first_rows: ?[]const usize = null,
    first_versions: ?[]const usize = null,
    refs: usize,
    bytes: usize,
    table_bytes: usize,
    large_object_layout: ?sql.large_object_pages.Layout,
    large_object_start: usize,
    /// Runtime write sets (Options.tx_writes) at the end of the storage
    /// region, and the change-record buffer size (Options.transaction_bytes):
    /// the one place both are decided.
    write_set_start: usize,
    /// WAL replay overlay for the largest record (a transaction's write
    /// set, or a rewritten table) after the write sets, then the shared
    /// cursor pool.
    replay_start: usize,
    cursor_start: usize,
    cursor_rows: usize,
    cursor_cells: usize,
    replay_entries: usize,
    write_entries: usize,
    write_base: usize,
    write_bulk_count: usize,
    transaction_bytes: usize,
    /// The value heap and statement scratch after the cursor pool (value
    /// heap lane); both empty when values stay inline.
    values: ValuePlan,
    cursor_end: usize,
    value_heap_start: usize,
    value_scratch_start: usize,
    workspace_bytes: usize,
    result_bytes: usize,
    response_bytes: usize,
    read_cache: ReadCachePlan,
};

/// Runtime defaults that follow the table size stop here (capacity lane):
/// larger tables set --work-rows / --tx-writes explicitly.
pub const default_ceiling: usize = 1 << 20;

/// Out-of-line value defaults (ZPM value heap, B12 wave 7; CAPACITY.md
/// explains the choice): one value up to 1 MiB, a 64 MiB heap of stored
/// values per database, and 16 MiB of statement scratch.
pub const default_max_value_bytes: usize = 1024 * 1024;
pub const default_value_heap_bytes: usize = 64 * 1024 * 1024;
/// Statement scratch per maximum value: every step that builds a value
/// (`||`, a cast, an input function) keeps its result until the statement
/// ends, so composing one value takes several times its size (a 1 MB jsonb
/// document from text: about 9 MB).
pub const default_scratch_values: usize = 16;
/// Change-record room beside a value: its row and the record framing.
const value_record_slack: usize = 64 * 1024;

const ValuePlan = struct {
    /// Shared heap of stored out-of-line values (per database).
    heap: usize = 0,
    /// Statement scratch for computed out-of-line values (per database and
    /// per read worker).
    scratch: usize = 0,
    /// The longest value; 0 when the value heap is off.
    max_value: usize = 0,
    /// Extra bytes of every client's result for its out-of-line values.
    result: usize = 0,
};

/// Value heap sizes from the options. A zero heap turns values longer than
/// -Dtext-bytes off (54000), as before the value heap. Default sizes adapt
/// to an explicit --transaction-bytes (a change record must hold the
/// values a transaction writes); explicit sizes that cannot work are
/// startup errors.
fn valuePlan(options: Options) !ValuePlan {
    // An out-of-line handle needs 8 inline bytes.
    const usable = config.text_bytes >= @sizeOf(usize);
    const heap = options.value_heap_bytes orelse if (usable) default_value_heap_bytes else 0;
    if (heap == 0) {
        if ((options.value_scratch_bytes orelse 0) != 0 or (options.max_value_bytes orelse 0) != 0) return error.InvalidServerOptions;
        return .{};
    }
    if (!usable or heap > 1 << 40) return error.InvalidServerOptions;
    const max_value = options.max_value_bytes orelse blk: {
        var limit = @min(default_max_value_bytes, heap);
        if (options.transaction_bytes) |bytes| limit = @min(limit, (bytes -| value_record_slack) / 2);
        if (limit <= config.text_bytes) {
            // The defaults cannot fit this record buffer: stay inline.
            if (options.value_heap_bytes == null and options.value_scratch_bytes == null) return .{};
            return error.InvalidServerOptions;
        }
        break :blk limit;
    };
    if (max_value <= config.text_bytes or max_value > heap or max_value > config.max_value_bytes) return error.InvalidServerOptions;
    if (options.transaction_bytes) |bytes| if (max_value > bytes -| value_record_slack) return error.InvalidServerOptions;
    const scratch = options.value_scratch_bytes orelse (max_value * default_scratch_values);
    if (scratch < max_value or scratch > 1 << 40) return error.InvalidServerOptions;
    return .{ .heap = heap, .scratch = scratch, .max_value = max_value, .result = max_value };
}

const BankSizing = struct { policy: BankPolicy, max_versions: usize, arena_words: usize, schema: SchemaBudget, schema_bytes: usize };

/// Table banks: the storage policy, table-storage arena and schema region
/// every database binds (CAPACITY.md, Table banks).
///   - --rows is the most rows one table holds (BankPolicy.max_rows) and
///     still sizes what follows the largest table (query references, write
///     sets, the replay overlay); --versions its versions.
///   - A new table starts with --initial-rows row slots (versions in the
///     same proportion) and moves to a block twice as large when full.
///   - --table-memory is the arena all tables share; by default it holds
///     default_bank_tables tables of --rows rows with every index, the
///     storage the former default build reserved. --table-rows lists
///     instead size it as the sum of the listed slots and size the first
///     table created in each.
///   - --schema-memory holds the catalog relations and the definitions of
///     every table; by default every slot with default_schema_columns
///     columns on average. An explicit size is split by the largest column
///     budget that fits.
fn bankPlan(options: Options) !BankSizing {
    if (comptime !table_banks) unreachable;
    if (options.table_versions != null and (options.table_rows == null or options.table_rows.?.len != options.table_versions.?.len)) return error.InvalidServerOptions;
    var max_rows = options.storage_rows;
    var max_versions = options.storage_versions orelse if (max_rows == profile.rows) profile.versions else max_rows *| 2;
    if (options.table_rows) |list| for (list, 0..) |rows, index| {
        const versions = if (options.table_versions) |values| values[index] else rows *| 2;
        if (rows == 0 or rows > 0x3fffffff or versions <= rows or versions > 0x7fffffff) return error.InvalidServerOptions;
        max_rows = @max(max_rows, rows);
        max_versions = @max(max_versions, versions);
    };
    if (max_rows == 0 or max_rows > 0x3fffffff or max_versions <= max_rows or max_versions > 0x7fffffff) return error.InvalidServerOptions;
    const initial = options.initial_rows orelse @min(default_initial_rows, max_rows);
    if (initial == 0 or initial > max_rows) return error.InvalidServerOptions;
    const proportional: u128 = (@as(u128, initial) * max_versions + max_rows - 1) / max_rows;
    var policy: Raw.BankPolicy = .{ .rows = initial, .versions = @intCast(@max(@as(u128, initial) + 1, proportional)), .max_rows = max_rows, .typed_rows = true };
    // A planned arena holds no room for the large index runs tables might
    // get: those take pages of their own as the indexes are created. An
    // explicit --table-memory stays one arena for everything.
    if (options.table_memory == null) policy.page_words = bank_page_words;
    if (!policy.valid()) return error.InvalidServerOptions;
    const indexes = config.external_indexes;
    const smallest = Raw.tableBankWords(policy, initial, 0, 0) catch return error.InvalidServerOptions;
    const arena_words = if (options.table_memory) |bytes| bytes / 8 else planned: {
        var words: usize = 0;
        if (options.table_rows) |list| {
            for (list, 0..) |rows, index| {
                const versions = if (options.table_versions) |values| values[index] else rows * 2;
                words = try std.math.add(usize, words, Raw.tableBankWords(policy, rows, versions, indexes) catch return error.InvalidServerOptions);
            }
        } else {
            // Room for default_bank_tables tables at --rows, plus every
            // table slot at its first block.
            words = try std.math.mul(usize, default_bank_tables, Raw.tableBankWords(policy, max_rows, max_versions, indexes) catch return error.InvalidServerOptions);
            words = try std.math.add(usize, words, try std.math.mul(usize, config.tables, smallest));
        }
        break :planned words;
    };
    if (arena_words < smallest or arena_words > (1 << 40) / 8) return error.InvalidServerOptions;
    var schema: Raw.SchemaBudget = .{ .tables = config.tables, .columns = config.tables * default_schema_columns };
    schema.view_bytes = schema.columns * 8;
    var schema_bytes = Raw.schemaBytes(schema) catch return error.InvalidServerOptions;
    if (options.schema_memory) |bytes| {
        // The largest column budget whose relations and definition arena fit.
        const Fit = struct {
            fn bytesFor(columns: usize) ?usize {
                return Raw.schemaBytes(.{ .tables = config.tables, .columns = columns, .view_bytes = columns * 8 }) catch null;
            }
        };
        var low: usize = config.columns;
        var high: usize = 1 << 30;
        if ((Fit.bytesFor(low) orelse return error.InvalidServerOptions) > bytes or bytes > 1 << 40) return error.InvalidServerOptions;
        while (low < high) {
            const middle = low + (high - low + 1) / 2;
            if ((Fit.bytesFor(middle) orelse std.math.maxInt(usize)) <= bytes) low = middle else high = middle - 1;
        }
        schema = .{ .tables = config.tables, .columns = low, .view_bytes = low * 8 };
        schema_bytes = bytes;
    }
    return .{ .policy = policy, .max_versions = max_versions, .arena_words = arena_words, .schema = schema, .schema_bytes = schema_bytes };
}

/// Bytes of index runs the planned tables could take beyond the table
/// arena: every table with every index, in pages of their own
/// (BankPolicy.page_words). 0 with an explicit --table-memory.
fn pagedRunBytes(options: Options, plan: *const StoragePlan) usize {
    if (comptime !table_banks) return 0;
    if (plan.bank_policy.page_words == 0) return 0;
    var whole = plan.bank_policy;
    whole.page_words = 0;
    var words: usize = 0;
    if (options.table_rows) |list| {
        for (list, 0..) |rows, index| {
            const versions = if (options.table_versions) |values| values[index] else rows * 2;
            words +|= pagedRunWords(plan.bank_policy, whole, rows, versions);
        }
    } else words = default_bank_tables *| pagedRunWords(plan.bank_policy, whole, plan.max_rows, plan.versions);
    return words *| 8;
}

fn pagedRunWords(policy: BankPolicy, whole: BankPolicy, rows: usize, versions: usize) usize {
    const all = Raw.tableBankWords(whole, rows, versions, config.external_indexes) catch return 0;
    const planned = Raw.tableBankWords(policy, rows, versions, config.external_indexes) catch return 0;
    return all - planned;
}

fn storagePlan(options: Options) !StoragePlan {
    if ((options.checkpoint_stem == null) != (options.checkpoint_id == null) or
        (options.checkpoint_every != 0 and options.checkpoint_stem == null)) return error.InvalidServerOptions;
    if (options.checkpoint_stem != null and (options.memory or options.create_data or options.database_cluster or
        options.protocol != .postgres or options.mysql_port != null or options.mssql_port != null or
        options.max_prepared_transactions != 0)) return error.InvalidServerOptions;
    if ((options.tls_certificate_file == null) != (options.tls_key_file == null)) return error.InvalidServerOptions;
    if (options.tls_certificate_file != null and (options.insecure_local or
        (options.auth_verifier_file == null and options.auth_credentials_file == null))) return error.InvalidServerOptions;
    if (options.database_cluster and (options.memory or options.protocol != .postgres or
        options.mysql_port != null or options.mssql_port != null)) return error.InvalidServerOptions;
    if (options.max_prepared_transactions >= Store.prepared_capacity or (options.memory and options.max_prepared_transactions != 0)) return error.InvalidServerOptions;
    if (!profile.integral_version_banks and options.table_integral_words != null) return error.InvalidServerOptions;
    if ((options.mixed_version_banks or options.typed_bank_memory_profile or options.packed_hash_load_75) and options.table_integral_words == null)
        return error.InvalidServerOptions;
    if (options.query_refs) |refs| {
        if (!options.typed_bank_memory_profile or refs == 0 or refs > 0x7fffffff) return error.InvalidServerOptions;
    }
    if (options.storage_rows == 0 or options.storage_rows > 0x3fffffff) return error.InvalidServerOptions;
    if ((options.fact_summaries orelse 0) > profile.fact_summaries) return error.InvalidServerOptions;
    const typed_rows = try typedRowStorage(options);
    var max_rows: usize = 0; var max_versions: usize = 0;
    var has_large_projection = false;
    var budgets: if (table_banks) void else [profile.tables]Raw.TableBudget = undefined;
    var bank_policy: BankPolicy = undefined;
    var schema_budget: SchemaBudget = undefined;
    var table_arena_words: usize = 0;
    var ref_count: usize = 0;
    var table_bytes: usize = 0;
    var schema_start: usize = 0;
    var schema_bytes: usize = 0;
    _ = .{ &budgets, &bank_policy, &schema_budget };
    if (comptime table_banks) {
        const banked = try bankPlan(options);
        max_rows = banked.policy.max_rows;
        max_versions = banked.max_versions;
        bank_policy = banked.policy;
        schema_budget = banked.schema;
        table_arena_words = banked.arena_words;
        schema_bytes = banked.schema_bytes;
        has_large_projection = max_rows >= projected_cache_min_scan_rows;
        const workspace_refs = Raw.queryReferenceCount(options.work_rows) catch return error.InvalidServerOptions;
        ref_count = @max(max_rows * 4, workspace_refs);
        table_bytes = Raw.bankBytes(ref_count, table_arena_words) catch return error.InvalidServerOptions;
        schema_start = std.mem.alignForward(usize, table_bytes, 64);
    } else {
        var typed_banks = false;
        for (&budgets,0..) |*budget,index| {
            const rows = if (options.table_rows) |values| values[index] else options.storage_rows;
            if (rows == 0 or rows > 0x3fffffff) return error.InvalidServerOptions;
            const versions = if (options.table_versions) |values| values[index] else options.storage_versions orelse if (rows == profile.rows) profile.versions else rows * 2;
            if (versions <= rows or versions > 0x7fffffff) return error.InvalidServerOptions;
            budget.* = .{ .rows=rows, .versions=versions };
            if (comptime profile.integral_version_banks) {
                if (options.table_integral_words) |words| budget.integral_row_words = words[index];
                budget.typed_rows = typed_rows;
            }
            if (budget.integral_row_words != 0) {
                typed_banks = true;
                budget.mixed_version_rows = options.mixed_version_banks;
                budget.hash_load = if (options.packed_hash_load_75) .three_quarters else .half;
                if (options.typed_bank_memory_profile) {
                    budget.omit_compact_scan = true;
                    budget.secondary_hashes = 0;
                }
            }
            if (!budget.omit_compact_scan and rows >= projected_cache_min_scan_rows) has_large_projection = true;
            max_rows=@max(max_rows,rows); max_versions=@max(max_versions,versions);
        }
        if ((options.mixed_version_banks or options.typed_bank_memory_profile or options.packed_hash_load_75) and !typed_banks)
            return error.InvalidServerOptions;
        const workspace_refs = Raw.queryReferenceCount(options.work_rows) catch return error.InvalidServerOptions;
        ref_count = if (options.typed_bank_memory_profile) options.query_refs orelse workspace_refs else @max(max_rows * 4, workspace_refs);
        table_bytes = try Raw.backingBytesFor(budgets, ref_count);
        schema_start = table_bytes;
    }
    // The schema region (table banks) follows the table storage.
    const tables_end = try std.math.add(usize, schema_start, schema_bytes);
    const PageLayout = sql.large_object_pages.Layout;
    const large_object_layout = if (options.large_object_pages == 0) null else try PageLayout.plan(options.large_object_pages);
    const padding = if (large_object_layout != null) (0 -% tables_end) & (PageLayout.alignment - 1) else 0;
    const large_object_start = try std.math.add(usize, tables_end, padding);
    const large_object_end = try std.math.add(usize, large_object_start, if (large_object_layout) |layout| layout.bytes else 0);
    // Write sets follow the largest table's version arena, up to 1,048,576
    // entries: one transaction can rewrite that table (UPDATE / DELETE /
    // COPY of every row). Larger transactions set --tx-writes.
    const write_entries = options.tx_writes orelse @max(profile.tx_writes, @min(max_versions, default_ceiling));
    if (write_entries == 0 or write_entries > 0x7fffffff) return error.InvalidServerOptions;
    const write_base = @min(profile.tx_writes, write_entries);
    const write_bulk_count = if (write_entries > write_base) options.bulk_write_sets orelse 2 else 0;
    if (write_bulk_count > Raw.transaction_capacity) return error.InvalidServerOptions;
    const write_set_start = std.mem.alignForward(usize, large_object_end, @alignOf(u32));
    const write_budget: Raw.WriteSetBudget = .{ .entries = write_base, .bulk_entries = if (write_bulk_count != 0) write_entries else 0, .bulk_count = write_bulk_count };
    const write_set_end = try std.math.add(usize, write_set_start, Raw.writeSetBytes(write_budget) catch return error.InvalidServerOptions);
    // About 512 encoded bytes per changed row, between the build minimum
    // and 64 MiB; a larger record is 53200 with nothing changed.
    // With the value heap, the default also holds two maximum-size values
    // and their rows: a change record carries every value it writes.
    const values = try valuePlan(options);
    const transaction_bytes = options.transaction_bytes orelse
        @max(@max(profile.transaction_bytes, @min(write_entries *| 512, 64 * 1024 * 1024)),
            if (values.max_value != 0) values.max_value *| 2 +| value_record_slack else 0);
    if (transaction_bytes < 65540 or transaction_bytes > 1 << 32) return error.InvalidServerOptions;
    // Replay validates the largest record: a transaction's write set, or a
    // table rewrite (ALTER) listing every row. A record fits the change
    // buffer and spends at least 8 bytes (its rowid) per row.
    // --memory replays nothing, so its overlay is the smallest one.
    const replay_entries = if (options.memory) 1 else @max(write_entries, @min(max_rows, transaction_bytes / 8));
    // Both bindings align inside their own slack: no padding that would
    // depend on the table layout.
    const replay_start = write_set_end;
    const replay_scratch_end = try std.math.add(usize, replay_start, Raw.replayScratchBytes(replay_entries) catch return error.InvalidServerOptions);
    // Table banks: the replay overlay's column pool holds the definitions a
    // record (or a base image, the whole schema) creates or alters: nothing
    // with --memory, which reads neither.
    const replay_columns: usize = if (comptime table_banks) (if (options.memory) 0 else schema_budget.columns) else 0;
    const replay_columns_start = if (comptime table_banks) std.mem.alignForward(usize, replay_scratch_end, @alignOf(Raw.Column)) else replay_scratch_end;
    const replay_end = try std.math.add(usize, replay_columns_start, try std.math.mul(usize, replay_columns, if (comptime table_banks) @sizeOf(Raw.Column) else 0));
    // One cursor or loop query holds at most --result-rows rows; twice that
    // lets one fill a whole result within its fair share of the pool. ZPM's
    // pool is a cell budget (each cursor's rows take its own width), sized
    // as --cursor-rows rows of cursor_row_cells cells.
    const cursor_rows = options.cursor_rows orelse @max(profile.cursor_rows, options.result_rows *| 2);
    const cursor_cells = std.math.mul(usize, cursor_rows, cursor_row_cells) catch return error.InvalidServerOptions;
    const cursor_start = replay_end;
    const cursor_end = try std.math.add(usize, cursor_start, Raw.cursorBytes(cursor_cells) catch return error.InvalidServerOptions);
    // Value heap blocks are 16-byte units: both regions start aligned.
    const value_heap_start = std.mem.alignForward(usize, cursor_end, 16);
    const value_scratch_start = std.mem.alignForward(usize, try std.math.add(usize, value_heap_start, values.heap), 16);
    const bytes = if (values.heap == 0) cursor_end else try std.math.add(usize, value_scratch_start, values.scratch);
    return .{ .typed_rows = typed_rows, .max_rows=max_rows, .versions = max_versions, .budgets=budgets, .refs = ref_count, .bytes = bytes,
        .bank_policy = bank_policy, .table_arena_words = table_arena_words, .schema_budget = schema_budget,
        .schema_start = schema_start, .schema_bytes = schema_bytes,
        .replay_columns_start = replay_columns_start, .replay_columns = replay_columns,
        .first_rows = if (table_banks) options.table_rows else null, .first_versions = if (table_banks) options.table_versions else null,
        .values = values, .cursor_end = cursor_end, .value_heap_start = value_heap_start, .value_scratch_start = value_scratch_start,
        .table_bytes = table_bytes, .large_object_layout = large_object_layout, .large_object_start = large_object_start,
        .write_set_start = write_set_start, .replay_start = replay_start, .replay_entries = replay_entries,
        .cursor_start = cursor_start, .cursor_rows = cursor_rows, .cursor_cells = cursor_cells,
        .write_entries = write_entries, .write_base = write_base,
        .write_bulk_count = write_bulk_count, .transaction_bytes = transaction_bytes,
        .workspace_bytes = Raw.queryWorkspaceBytes(options.work_rows) catch return error.InvalidServerOptions,
        .result_bytes = clientResultBytes(options.result_rows, values.result) catch return error.InvalidServerOptions,
        .response_bytes = clientResponseBytes(options.result_rows, values.result) catch return error.InvalidServerOptions,
        .read_cache = try planReadCache(options, has_large_projection),
    };
}

/// The SQL Config capacities of this binary and the runtime write-set
/// budget (capacity lane, B12 wave 7; CAPACITY.md).
fn writeSqlCapacity(out: sig.io.File, plan: *const StoragePlan) !void {
    var buffer: [2048]u8 = undefined;
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"runtime_tx_writes\":{d},\"bulk_write_sets\":{d},\"write_set_bytes\":{d},\"replay_overlay_bytes\":{d},\"runtime_transaction_bytes\":{d},\"schemas\":{d},\"table_indexes\":{d},\"table_constraints\":{d},\"expansion_bytes\":{d},\"routines\":{d},\"triggers\":{d},\"rules\":{d},\"casts\":{d},\"routine_bytes\":{d},\"routine_depth\":{d},\"routine_args\":{d},\"routine_variables\":{d},\"catalog_objects\":{d},\"object_text_bytes\":{d},\"policy_roles\":{d},\"cursors\":{d},\"cursor_rows\":{d},\"cursor_cells\":{d},\"listen_channels\":{d},\"notify_queue\":{d},\"notify_payload_bytes\":{d},\"advisory_locks\":{d},\"share_holders\":{d},\"temp_sessions\":{d},\"temp_relations\":{d},\"pool_reserve_divisor\":{d}",
        .{ plan.write_entries, plan.write_bulk_count, plan.replay_start - plan.write_set_start, plan.cursor_start - plan.replay_start, plan.transaction_bytes, config.schemas, config.table_indexes, config.table_constraints,
            config.expansion_bytes, config.routines, config.triggers, config.rules, config.casts, config.routine_bytes, config.routine_depth,
            config.routine_args, config.routine_variables, config.catalog_objects, config.object_text_bytes, config.policy_roles, config.cursors,
            plan.cursor_rows, plan.cursor_cells, config.listen_channels, config.notify_queue, config.notify_payload_bytes, config.advisory_locks,
            config.share_holders, config.temp_sessions, config.temp_relations, config.pool_reserve_divisor }));
    // Out-of-line values (value heap lane): 0 bytes means values stay
    // within text_bytes.
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"value_heap_bytes\":{d},\"value_scratch_bytes\":{d},\"max_value_bytes\":{d},\"result_value_bytes_per_client\":{d}",
        .{ plan.values.heap, plan.values.scratch, plan.values.max_value, plan.values.result }));
}

fn readContextPayload(options: Options, plan: *const StoragePlan) !usize {
    const read_payload=@addWithOverflow(try readerScratchBytes(try Raw.ReadContext.backingBytesFor(options.work_rows,plan.refs),plan.values.scratch),@sizeOf(Raw.ReadContext));
    if(read_payload[1]!=0) return error.InvalidServerOptions;
    return read_payload[0];
}

/// Table banks in --capabilities: the regions every database binds and the
/// storage a new and a full table take. `database_bytes` is the inline
/// state of one database (both modes).
fn writeBankDetails(out: sig.io.File, plan: *const StoragePlan) !void {
    var buffer: [1024]u8 = undefined;
    if (comptime !table_banks) {
        try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer, ",\"table_banks\":false,\"database_bytes\":{d}", .{@sizeOf(Raw)}));
        return;
    }
    const policy = plan.bank_policy;
    const new_table = (Raw.tableBankWords(policy, policy.rows, 0, 0) catch 0) * 8;
    const full_table = (Raw.tableBankWords(policy, policy.max_rows, plan.versions, config.external_indexes) catch 0) * 8;
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"table_banks\":true,\"database_bytes\":{d},\"table_memory_bytes\":{d},\"table_region_bytes\":{d},\"initial_rows\":{d},\"initial_versions\":{d},\"max_rows_per_table\":{d}," ++
        "\"new_table_bank_bytes\":{d},\"full_table_bank_bytes\":{d},\"schema_memory_bytes\":{d},\"schema_tables\":{d},\"schema_columns\":{d},\"schema_view_bytes\":{d}," ++
        "\"replay_column_pool_bytes\":{d},\"key_columns\":{d},\"view_dependencies\":{d}",
        .{ @sizeOf(Raw), plan.table_arena_words * 8, plan.table_bytes, policy.rows, policy.versions, policy.max_rows,
            new_table, full_table, plan.schema_bytes, plan.schema_budget.tables, plan.schema_budget.columns, plan.schema_budget.view_bytes,
            plan.replay_columns * @sizeOf(Raw.Column), profile.key_columns, profile.view_dependencies }));
}

var storage_stats_enabled = false;

/// --storage-stats: the primary database's table storage and schema
/// memory in use, typed-row blocks and the memory ledger, read under the
/// store lock.
fn reportStorageStats() void {
    if (!storage_stats_enabled) return;
    var buffer: [1024]u8 = undefined;
    lockStore();
    const database = &store.database;
    var tables: usize = 0;
    for (database.tables[0..]) |*table| {
        if (table.live) tables += 1;
    }
    const line = if (comptime table_banks) blk: {
        const bank = database.bankUsage();
        const schema = database.schemaUsage();
        break :blk std.fmt.bufPrint(&buffer,
            "{{\"storage_stats\":{{\"tables\":{d},\"table_region_bytes\":{d},\"table_arena_bytes\":{d},\"table_used_bytes\":{d},\"table_peak_bytes\":{d},\"table_blocks\":{d},\"table_free_pieces\":{d},\"table_largest_free_bytes\":{d},\"tables_moved\":{d},\"table_refusals\":{d}," ++
            "\"schema_catalog_bytes\":{d},\"schema_arena_bytes\":{d},\"schema_used_bytes\":{d},\"schema_peak_bytes\":{d},\"schema_blocks\":{d},\"schema_free_pieces\":{d},\"typed_row_blocks\":{d},\"typed_row_bytes\":{d},\"ledger_used_bytes\":{d},\"ledger_limit_bytes\":{d}}}}}\n",
            .{ tables, bank.region_bytes, bank.arena_words * 8, bank.used_words * 8, bank.peak_words * 8, bank.blocks, bank.free_pieces, bank.largest_free_words * 8, bank.grown, bank.refused,
                schema.catalog_bytes, schema.arena_words * 8, schema.used_words * 8, schema.peak_words * 8, schema.blocks, schema.free_pieces,
                typedRowBlocks().count, typedRowBlocks().bytes, memory_ledger.stats().used, memory_ledger.stats().limit }) catch null;
    } else std.fmt.bufPrint(&buffer, "{{\"storage_stats\":{{\"tables\":{d},\"typed_row_blocks\":{d},\"typed_row_bytes\":{d},\"ledger_used_bytes\":{d},\"ledger_limit_bytes\":{d}}}}}\n",
        .{ tables, typedRowBlocks().count, typedRowBlocks().bytes, memory_ledger.stats().used, memory_ledger.stats().limit }) catch null;
    unlockStore();
    if (line) |text| sig.io.File.stderr().writeStreamingAll(.{}, text) catch {};
}

fn typedRowBlocks() struct { count: usize, bytes: usize } {
    lockMemory();
    defer unlockMemory();
    var count: usize = 0;
    var bytes: usize = 0;
    for (&row_arena_slots) |*slot| if (slot.region) |region| {
        count += 1;
        bytes += region.bytes.len;
    };
    return .{ .count = count, .bytes = bytes };
}

fn writeStorageDetails(out: sig.io.File, options: Options, plan: *const StoragePlan, read_payload: usize) !void {
    var buffer: [512]u8 = undefined;
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"postgres_compat_major\":{d}", .{options.postgres_compat.major()}));
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"large_object_pages\":{d},\"large_object_version_slots\":{d},\"large_object_backing_bytes\":{d}",
        .{ options.large_object_pages, if (plan.large_object_layout) |layout| layout.versions else 0, if (plan.large_object_layout) |layout| layout.bytes else 0 }));
    try out.writeStreamingAll(.{}, if (plan.typed_rows)
        ",\"row_storage\":\"typed\""
    else
        ",\"row_storage\":\"dense\"");
    try out.writeStreamingAll(.{}, if (options.mixed_version_banks)
        ",\"mixed_version_banks\":true"
    else
        ",\"mixed_version_banks\":false");
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"typed_bank_memory_profile\":{s},\"query_refs\":{d},\"query_reference_bytes\":{d},\"read_context_payload_bytes_per_worker\":{d},\"max_prepared_transactions\":{d},\"prepared_transactions_ceiling\":{d},\"database_cluster\":{s},\"cluster_database_ceiling\":{d},\"compact_version_stamps\":{s},\"storage_version_bytes\":{d},\"packed_hash_load_percent\":{d},\"table_storage\":[",
        .{ if (options.typed_bank_memory_profile) "true" else "false", plan.refs, plan.refs * @sizeOf(u32), read_payload, options.max_prepared_transactions, Store.prepared_capacity - 1, if (options.database_cluster) "true" else "false", cluster_capacity, if (profile.compact_version_stamps) "true" else "false", @sizeOf(Raw.StorageVersion), @as(u8, if (options.packed_hash_load_75) 75 else 50) }));
    if (comptime !table_banks) for (plan.budgets, 0..) |budget, index| {
        if (index != 0) try out.writeStreamingAll(.{}, ",");
        const scan = config.compact_integral_scans and !budget.omit_compact_scan;
        try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
            "{{\"rows\":{d},\"versions\":{d},\"integral_row_words\":{d},\"committed_scan_projection\":{s},\"secondary_hashes\":{d}}}",
            .{ budget.rows, budget.versions, budget.integral_row_words, if (scan) "true" else "false", budget.secondary_hashes orelse config.external_indexes }));
    };
    try out.writeStreamingAll(.{}, "]");
    try writeBankDetails(out, plan);
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&buffer,
        ",\"read_cache_bytes\":{d},\"read_cache_region_bytes\":{d},\"read_cache_entries\":{d},\"read_cache_rows_per_entry\":{d}," ++
        "\"read_cache_projected_bytes\":{d},\"read_cache_projected_entries\":{d},\"read_cache_projected_rows_per_entry\":{d}}}\n",
        .{ plan.read_cache.bytes, plan.read_cache.region_bytes, plan.read_cache.entries, plan.read_cache.rows,
            plan.read_cache.projected_bytes, plan.read_cache.projected_entries, plan.read_cache.projected_rows }));
}

fn storageCharges(options: Options, plan: *const StoragePlan, worker_bytes: u64) !machine_capacity.StartupCharges {
    var regions = [_]usize{ plan.bytes, plan.workspace_bytes, options.max_clients * @sizeOf(Client), 0, 0 };
    var count: usize = 3;
    if (plan.read_cache.bytes != 0) {
        regions[count] = plan.read_cache.bytes;
        count += 1;
    }
    if (options.tls_certificate_file != null) {
        regions[count] = options.max_clients * @sizeOf(postgres_tls.Slot);
        count += 1;
    }
    return machine_capacity.startupCharges(regions[0..count], worker_bytes);
}

/// Bound the existing lazily mapped arenas and fixed hosted state for expanded
/// admission. The conservative static allowance can include resident pages.
fn expandedClientCharge(options: Options, plan: *const StoragePlan, startup: machine_capacity.StartupCharges) !u64 {
    const client = try machine_capacity.startupCharges(&.{ try clientResultCharge(options.result_rows), try clientOutputCharge(options.result_rows) }, 0);
    const client_total = try std.math.mul(u64, client.rounded, options.max_clients);
    const worker_total = if (options.workers <= 1) 0 else blk: {
        // The value scratch is reserved but not charged, and the workspace
        // only up to reader_work_charge where resident pages are measured
        // (Reader.provision).
        const workspace = try Raw.ReadContext.backingBytesFor(options.work_rows, plan.refs);
        const scratch = if (comptime pages.resident_tracking) @min(workspace, reader_work_charge) else workspace;
        const worker = try machine_capacity.startupCharges(&.{ @sizeOf(Raw.ReadContext), scratch }, 0);
        break :blk try std.math.mul(u64, worker.rounded, options.workers);
    };
    const fixed = try machine_capacity.startupCharges(&.{
        @sizeOf(Store), @sizeOf(Persistence), plan.transaction_bytes, @sizeOf(@TypeOf(overflow_cancels.*)),
        @sizeOf(@TypeOf(reactors)), @sizeOf(@TypeOf(memory_slots)),
        @sizeOf(@TypeOf(data_gate)), @sizeOf(@TypeOf(execution_activity)),
    }, 0);
    const live_regions = try std.math.add(u64, client_total, worker_total);
    return std.math.add(u64, try std.math.add(u64, startup.rounded, fixed.rounded), live_regions);
}

fn chooseWorkers(options: Options, plan: *const StoragePlan, observed: machine_capacity.Sample) !usize {
    if (options.workers != 0) return options.workers;
    if (!threads.available or options.protocol != .postgres) return 1;
    const max_cpu = @min(options.max_clients, max_reactors, @as(usize, observed.plan.cpu_workers));
    if (max_cpu <= 1) return 1;
    const fixed = try storageCharges(options, plan, 0);
    const read_bytes = try Raw.ReadContext.backingBytesFor(options.work_rows, plan.refs);
    const per_worker = try machine_capacity.startupCharges(
        &.{ @sizeOf(Raw.ReadContext), read_bytes, try clientResultCharge(options.result_rows), try clientOutputCharge(options.result_rows) }, worker_budget_each);
    const available = observed.new_region_bytes -| fixed.rounded;
    return @intCast(@max(1, @min(@as(u64, max_cpu), available / per_worker.rounded)));
}

pub fn describe(requested: Options) !void {
    var options = requested;
    try validateClientLimit(options);
    if (options.idle_ms == 0) return error.InvalidServerOptions;
    try validateListen(options);
    var bind_buffer: [tcp.Address.max_text]u8 = undefined;
    const bind_text = try options.listen_addresses.entries[0].address.format(&bind_buffer);
    var listen_buffer: [listening.max_addresses * (tcp.Address.max_text + 3) + 2]u8 = undefined;
    const listen_json = try listening.writeJson(&options.listen_addresses, &listen_buffer);
    const plan = try storagePlan(options);
    if (options.workers == 0) options.workers = if (!threads.available or options.protocol != .postgres or options.max_clients == 1) 1
        else try chooseWorkers(options, &plan, try machine_capacity.sample(options.memory_budget, options.os_headroom, 0));
    try validateWorkers(options);
    const read_payload = try readContextPayload(options, &plan);
    const admission_charge = (try machine_capacity.startupCharges(&.{ try clientResultCharge(options.result_rows), try clientOutputCharge(options.result_rows) }, 0)).rounded;
    var buffer: [4608]u8 = undefined;
    const message = try sig.fmt.bufPrint(&buffer,
        "{{\"schema\":1,\"version\":\"{s}\",\"release_stage\":\"release\",\"production_ready\":false,\"default_protocol\":\"postgres\",\"bind\":\"{s}\",\"listen_addresses\":{s},\"authentication_timeout_ms\":{d},\"tls\":{s},\"roles\":false,\"isolation\":\"read_committed\",\"workers\":{d},\"sql_execution_workers\":{d},\"exclusive_sql_workers\":1,\"parallel_simple_reads\":{s},\"native_workers_available\":{s},\"libc_linked\":{s},\"cpu_model\":\"{s}\",\"build_mode\":\"{s}\",\"rows_per_table\":{d},\"versions_per_table\":{d},\"tables\":{d},\"columns\":{d},\"projection_columns\":{d},\"result_rows\":{d},\"work_rows\":{d},\"text_bytes\":{d},\"name_bytes\":{d},\"clients\":{d},\"compiled_clients\":{d},\"transaction_bytes\":{d},\"tx_writes\":{d},\"row_locks\":{d},\"predicates\":{d},\"expr_nodes\":{d},\"expr_depth\":{d},\"relations\":{d},\"subqueries\":{d},\"ctes\":{d},\"savepoints\":{d},\"sequences\":{d},\"numeric_digits\":{d},\"json_depth\":{d},\"copy_line_bytes\":{d},\"pg_packet_bytes\":{d},\"pg_prepared_sql_bytes\":{d},\"pg_statements\":{d},\"pg_portals\":{d},\"pg_parameters\":{d},\"input_bytes\":{d},\"output_bytes_per_client\":{d},\"backing_bytes\":{d},\"query_workspace_bytes\":{d},\"result_bytes_per_client\":{d},\"client_metadata_bytes\":{d},\"summary_groups\":{d},\"compact_integral_scans\":{s},\"wal_checkpointing\":false,\"mysql_tds_authentication\":{s},\"group_commit\":{s},\"admission_bytes_per_client\":{d}}}\n",
        .{ @import("ramsql").version, bind_text, listen_json, options.authentication_timeout_ms, if (options.tls_certificate_file == null) "false" else "true", options.workers, options.workers, if(options.workers>1) "true" else "false", if (threads.available) "true" else "false", if (@import("builtin").link_libc) "true" else "false", @import("builtin").cpu.model.name, @tagName(@import("builtin").mode), plan.max_rows, plan.versions, config.tables, config.columns, config.projection_columns, options.result_rows, options.work_rows, config.text_bytes, config.name_bytes, options.max_clients, capacity, plan.transaction_bytes, plan.write_entries, config.row_locks, config.predicates, config.expr_nodes, config.expr_depth, config.relations, config.subqueries, config.ctes, config.savepoints, config.sequences, config.numeric_digits, config.json_depth, config.copy_line_bytes, pg.max_packet, pg.sql_capacity, pg.statement_capacity, pg.portal_capacity, pg.parameter_capacity, input_capacity, plan.response_bytes, plan.bytes, plan.workspace_bytes, plan.result_bytes, options.max_clients * @sizeOf(Client), config.summary_groups, if(config.compact_integral_scans) "true" else "false",
            if (passwordProtocols(options) and options.tls_certificate_file != null and (options.auth_verifier_file != null or options.auth_credentials_file != null)) "true" else "false",
            if (options.workers > 1 and !options.memory and !options.database_cluster) "true" else "false", admission_charge });
    const out = sig.io.File.stdout();
    try out.writeStreamingAll(.{}, message[0..message.len-2]);
    var number: [32]u8 = undefined;
    try out.writeStreamingAll(.{}, ",\"table_backing_bytes\":");
    try out.writeStreamingAll(.{}, try sig.fmt.bufPrint(&number, "{d}", .{plan.table_bytes}));
    if (owned_pages.bpf_mapping_supported) {
        const mapped_bytes = try mappedTableBytes(options, &plan);
        try out.writeStreamingAll(.{}, ",\"experimental_table_map_bytes\":");
        try out.writeStreamingAll(.{}, try sig.fmt.bufPrint(&number, "{d}", .{mapped_bytes}));
    }
    try out.writeStreamingAll(.{}, ",\"postgres_tls_bytes_per_client\":");
    try out.writeStreamingAll(.{}, try sig.fmt.bufPrint(&number, "{d}", .{if (options.tls_certificate_file == null) @as(usize, 0) else @sizeOf(postgres_tls.Slot)}));
    try out.writeStreamingAll(.{}, ",\"postgres_scram_catalog_roles\":true,\"postgres_scram_credential_limit\":");
    try out.writeStreamingAll(.{}, try sig.fmt.bufPrint(&number, "{d}", .{config.catalog_objects}));
    try writeSqlCapacity(out, &plan);
    // Per-slot budgets; with table banks the --table-rows / --table-versions
    // sizes of the first table in each listed slot (none by default).
    try out.writeStreamingAll(.{}, ",\"table_rows\":[");
    if (comptime table_banks) {
        if (plan.first_rows) |list| for (list, 0..) |rows, index| {
            if (index!=0) try out.writeStreamingAll(.{},",");
            try out.writeStreamingAll(.{},try sig.fmt.bufPrint(&number,"{d}",.{rows}));
        };
    } else for (plan.budgets,0..) |budget,index| {
        if (index!=0) try out.writeStreamingAll(.{},",");
        try out.writeStreamingAll(.{},try sig.fmt.bufPrint(&number,"{d}",.{budget.rows}));
    }
    try out.writeStreamingAll(.{},"],\"table_versions\":[");
    if (comptime table_banks) {
        if (plan.first_versions) |list| for (list, 0..) |versions, index| {
            if (index!=0) try out.writeStreamingAll(.{},",");
            try out.writeStreamingAll(.{},try sig.fmt.bufPrint(&number,"{d}",.{versions}));
        };
    } else for (plan.budgets,0..) |budget,index| {
        if (index!=0) try out.writeStreamingAll(.{},",");
        try out.writeStreamingAll(.{},try sig.fmt.bufPrint(&number,"{d}",.{budget.versions}));
    }
    try out.writeStreamingAll(.{},"],\"table_integral_words\":[");
    if (comptime !table_banks) for (0..profile.tables) |index| {
        if (index!=0) try out.writeStreamingAll(.{},",");
        const words = if (options.table_integral_words) |values| values[index] else 0;
        try out.writeStreamingAll(.{},try sig.fmt.bufPrint(&number,"{d}",.{words}));
    };
    var policy_buffer:[384]u8=undefined;
    try out.writeStreamingAll(.{},try std.fmt.bufPrint(&policy_buffer,
        "],\"integral_version_banks\":{s},\"server_region_budgeting\":true,\"memory_budget_bytes\":{?d},\"os_headroom_bytes\":{?d},\"parallel_extended_reads\":{s}",
        .{if (profile.integral_version_banks) "true" else "false",options.memory_budget,options.os_headroom,if(options.workers>1) "true" else "false"}));
    // Operations: monitoring (--log-level/--log-format/--stats-interval) and
    // the service lifecycle (graceful shutdown, --pid-file, --health, --service).
    var operations_buffer: [512]u8 = undefined;
    const os_tag = @import("builtin").os.tag;
    try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&operations_buffer,
        ",\"log_level\":\"{s}\",\"log_format\":\"{s}\",\"stats_interval_s\":{d},\"monitor_views\":[\"ramsql_stat_server\",\"ramsql_stat_memory\"]" ++
            ",\"graceful_shutdown\":true,\"pid_file\":true,\"health_probe\":true,\"windows_service\":{s},\"systemd_notify\":{s}",
        .{ if (monitor.level == .err) "error" else @tagName(monitor.level), @tagName(monitor.format), @divFloor(monitor.stats_interval_ns, std.time.ns_per_s),
            if (os_tag == .windows) "true" else "false", if (os_tag == .linux) "true" else "false" }));
    try writeStorageDetails(out, options, &plan, read_payload);
}

/// The default OS headroom (a sixteenth of memory, at most a quarter) is a
/// policy, not a measurement. When only that default keeps a configuration
/// from starting, the server keeps the minimum headroom instead and says so;
/// an explicit --os-headroom is never lowered. When the plan still does not
/// fit, startup fails before any region is mapped, naming the bytes it needs
/// and the bytes this machine grants.
const minimum_headroom: u64 = 256 * 1024 * 1024;
/// Fact summaries live in one uncharged, lazily touched mapping sized for
/// the configured pairs; each pair is charged to the memory ledger the first
/// time a reader builds it (ZPM Config.external_fact_summaries). A refused
/// charge leaves the query on its ordinary scan.
fn bindFactSummaries(options: Options, target: *Store, admit: *const fn (u64) bool) !?pages.Region {
    const count = options.fact_summaries orelse profile.fact_summaries;
    const bytes = Raw.factSummaryBytes(count);
    if (bytes == 0) return null;
    var region = try pages.reserve(bytes);
    errdefer region.close();
    _ = target.database.bindFactSummaryMemory(region.bytes, admit);
    return region;
}
var fact_summary_grant: Surplus = .{};

/// Typed table rows (ZPM TableBudget.typed_rows): CREATE TABLE and the ALTER
/// rewrite take versions x packed row words of the definition as their own
/// pages, charged to the memory ledger; DROP returns them once no snapshot
/// reads the table. A refused charge fails the statement with 53200.
/// Each database slot can hold a table and an ALTER copy at once.
const row_arena_capacity = profile.tables * 2 * 4;
const RowArena = struct { region: ?pages.Region = null, token: resource_budget.Token = undefined };
var row_arena_slots: [row_arena_capacity]RowArena = @splat(.{});
/// Typed rows inside a shared table map's row section (table banks with
/// --experimental-table-map-fd): the kernel reader sees every row value.
/// The map's pages are charged once, when it is mapped.
var mapped_rows: sql.WordArena = .{};
var row_arenas: Raw.RowArenas = .{ .context = @ptrCast(&row_arena_slots), .acquire = acquireRowArena, .release = releaseRowArena };

/// COPY FROM rows longer than the session's inline line buffers
/// (-Dcopy-line-bytes): the session borrows pages for the row and its
/// decoded fields, charged to the memory ledger, and returns them when
/// the COPY ends. A refused charge fails the COPY with 53200. At most one
/// block per client.
const CopyLineBlock = struct { region: ?pages.Region = null, token: resource_budget.Token = undefined };
var copy_line_slots: [capacity]CopyLineBlock = @splat(.{});
const copy_lines: pg.CopyLines = .{ .context = @ptrCast(&copy_line_slots), .acquire = acquireCopyLines, .release = releaseCopyLines };
pub var copy_line_refusals: u64 = 0;

fn acquireCopyLines(_: *anyopaque, bytes: usize) ?[]u8 {
    lockMemory();
    defer unlockMemory();
    const entry = for (&copy_line_slots) |*slot| {
        if (slot.region == null) break slot;
    } else {
        copy_line_refusals += 1;
        return null;
    };
    const token = memory_ledger.acquire(bytes) catch {
        copy_line_refusals += 1;
        return null;
    };
    var region = pages.reserve(bytes) catch {
        memory_ledger.release(token) catch @panic("lost COPY line grant");
        copy_line_refusals += 1;
        return null;
    };
    const view = region.view(u8, 0, bytes) catch {
        region.close();
        memory_ledger.release(token) catch @panic("lost COPY line grant");
        return null;
    };
    entry.* = .{ .region = region, .token = token };
    return view;
}

fn releaseCopyLines(_: *anyopaque, bytes: []u8) void {
    lockMemory();
    defer unlockMemory();
    for (&copy_line_slots) |*slot| {
        const region = &(slot.region orelse continue);
        if (@intFromPtr(region.bytes.ptr) != @intFromPtr(bytes.ptr)) continue;
        region.close();
        memory_ledger.release(slot.token) catch @panic("lost COPY line grant");
        slot.* = .{};
        return;
    }
    @panic("released COPY line memory the server never mapped");
}
/// Streamed ORDER BY results (ZPM ResultOrderMemory): a statement whose
/// ordered rows exceed --work-rows collects its matching row slots (4 bytes
/// each) in pages charged to the memory ledger, sorts them and streams the
/// rows in result batches; the pages return when the scan ends. A refused
/// charge leaves the statement on its bounded path (work_rows). One scan
/// per connection, so one block per client.
const ResultOrderBlock = struct { region: ?pages.Region = null, token: resource_budget.Token = undefined };
var result_order_slots: [capacity]ResultOrderBlock = @splat(.{});
const result_order_memory: Raw.ResultOrderMemory = .{ .context = @ptrCast(&result_order_slots), .acquire = acquireResultOrder, .release = releaseResultOrder };
pub var result_order_refusals: u64 = 0;

fn acquireResultOrder(_: ?*anyopaque, count: usize) ?[]u32 {
    const bytes = std.math.mul(usize, count, @sizeOf(u32)) catch return null;
    lockMemory();
    defer unlockMemory();
    const entry = for (&result_order_slots) |*slot| {
        if (slot.region == null) break slot;
    } else {
        result_order_refusals += 1;
        return null;
    };
    const token = memory_ledger.acquire(bytes) catch {
        result_order_refusals += 1;
        return null;
    };
    var region = pages.reserve(bytes) catch {
        memory_ledger.release(token) catch @panic("lost result order grant");
        result_order_refusals += 1;
        return null;
    };
    const view = region.view(u32, 0, count) catch {
        region.close();
        memory_ledger.release(token) catch @panic("lost result order grant");
        return null;
    };
    entry.* = .{ .region = region, .token = token };
    return view;
}

fn releaseResultOrder(_: ?*anyopaque, entries: []u32) void {
    lockMemory();
    defer unlockMemory();
    for (&result_order_slots) |*slot| {
        const region = &(slot.region orelse continue);
        if (@intFromPtr(region.bytes.ptr) != @intFromPtr(entries.ptr)) continue;
        region.close();
        memory_ledger.release(slot.token) catch @panic("lost result order grant");
        slot.* = .{};
        return;
    }
    @panic("released result order memory the server never mapped");
}
pub var row_arena_refusals: u64 = 0;

fn acquireRowArena(_: *anyopaque, words: usize) ?[]u64 {
    const bytes = std.math.mul(usize, words, @sizeOf(u64)) catch return null;
    lockMemory();
    defer unlockMemory();
    if (mapped_rows.capacity() != 0) return mapped_rows.acquire(words) orelse {
        row_arena_refusals += 1;
        return null;
    };
    const entry = for (&row_arena_slots) |*slot| {
        if (slot.region == null) break slot;
    } else {
        row_arena_refusals += 1;
        return null;
    };
    const token = memory_ledger.acquire(bytes) catch {
        row_arena_refusals += 1;
        return null;
    };
    var region = pages.reserve(bytes) catch {
        memory_ledger.release(token) catch @panic("lost row arena grant");
        row_arena_refusals += 1;
        return null;
    };
    const view = region.view(u64, 0, words) catch {
        region.close();
        memory_ledger.release(token) catch @panic("lost row arena grant");
        return null;
    };
    entry.* = .{ .region = region, .token = token };
    return view;
}

fn releaseRowArena(_: *anyopaque, words: []u64) void {
    lockMemory();
    defer unlockMemory();
    if (mapped_rows.capacity() != 0) return mapped_rows.release(words);
    for (&row_arena_slots) |*slot| {
        const region = &(slot.region orelse continue);
        if (@intFromPtr(region.bytes.ptr) != @intFromPtr(words.ptr)) continue;
        region.close();
        memory_ledger.release(slot.token) catch @panic("lost row arena grant");
        slot.* = .{};
        return;
    }
    @panic("released row memory the server never mapped");
}
fn admitFactSummaries(total_bytes: u64) bool {
    return fact_summary_grant.cover(total_bytes);
}
/// The same hook for the store of each cluster slot, with its own grant.
const cluster_fact_admission = blk: {
    var hooks: [cluster_entries_capacity]*const fn (u64) bool = undefined;
    for (&hooks, 0..) |*hook, index| hook.* = &(struct {
        fn admit(total_bytes: u64) bool {
            return cluster_slots[index].fact_grant.cover(total_bytes);
        }
    }).admit;
    const done = hooks;
    break :blk done;
};

fn ensureStartupFits(options: Options, plan: *const StoragePlan, observed: machine_capacity.Sample) !void {
    const startup = (try storageCharges(options, plan, threadBytes(options.workers))).rounded;
    var sample = observed;
    if (startup > sample.new_region_bytes and options.os_headroom == null) {
        const floor = @max(minimum_headroom, observed.observation.machine.physical_total / 64);
        if (floor < observed.plan.headroom_bytes) {
            const relaxed = try machine_capacity.sample(options.memory_budget, floor, 0);
            if (startup <= relaxed.new_region_bytes) {
                lockMemory();
                defer unlockMemory();
                memory_headroom = floor;
                try memory_ledger.resize(relaxed.new_region_bytes);
                var buffer: [512]u8 = undefined;
                const line = sig.fmt.bufPrint(&buffer,
                    "ramsql: warning: startup needs {d}.{d:0>2} GiB; with the default OS headroom of {d}.{d:0>2} GiB this machine grants {d}.{d:0>2} GiB " ++
                    "({d}.{d:0>2} GiB available). Keeping the minimum headroom of {d}.{d:0>2} GiB instead; set --os-headroom to choose it.\n",
                    .{ gib(startup) / 100, gib(startup) % 100, gib(observed.plan.headroom_bytes) / 100, gib(observed.plan.headroom_bytes) % 100, gib(observed.new_region_bytes) / 100, gib(observed.new_region_bytes) % 100,
                        gib(observed.observation.machine.available_physical) / 100, gib(observed.observation.machine.available_physical) % 100, gib(floor) / 100, gib(floor) % 100 }) catch return;
                sig.io.File.stderr().writeStreamingAll(.{}, line) catch {};
                return;
            }
            sample = relaxed;
        }
    }
    if (startup <= sample.new_region_bytes) return;
    var buffer: [768]u8 = undefined;
    const line = sig.fmt.bufPrint(&buffer,
        "ramsql: startup needs {d}.{d:0>2} GiB ({d} bytes) of memory, but this machine grants {d}.{d:0>2} GiB: {d}.{d:0>2} GiB available, " ++
        "{d}.{d:0>2} GiB kept for the OS{s}.\n  Lower --table-rows, --work-rows, --result-rows or --max-clients, start with --capacity auto " ++
        "to size every budget from this machine, or free memory. --machine-capacity prints the plan.\n",
        .{ gib(startup) / 100, gib(startup) % 100, startup, gib(sample.new_region_bytes) / 100, gib(sample.new_region_bytes) % 100, gib(sample.observation.machine.available_physical) / 100, gib(sample.observation.machine.available_physical) % 100,
            gib(sample.plan.headroom_bytes) / 100, gib(sample.plan.headroom_bytes) % 100, if (options.memory_budget != null) ", within --memory-budget" else "" }) catch return error.BudgetExceeded;
    sig.io.File.stderr().writeStreamingAll(.{}, line) catch {};
    return error.BudgetExceeded;
}
/// Hundredths of a GiB, for "{d}.{d:0>2} GiB" (no float formatting).
pub fn gib(bytes: u64) u64 {
    return @intCast(@as(u128, bytes) * 100 / (1024 * 1024 * 1024));
}

/// Budgets the operator set explicitly; --capacity auto sizes the rest.
pub const AutoExplicit = struct { rows: bool = false, work_rows: bool = false, max_clients: bool = false };
/// The smallest workspace --capacity auto aims to give each reader.
const useful_work_rows: usize = 32768;
pub const AutoReport = struct { grant: u64, clients: usize, workers: usize, work_rows: usize, rows: usize, value_heap: usize = 0, charge: u64 };

/// --capacity auto: size every budget the operator did not set from this
/// machine's memory plan (memory, cgroup v2 / job limits, CPU affinity). The
/// grant is the plan's new-region bytes; nine tenths of it may be charged at
/// the expanded peak (every client admitted, every worker provisioned), the
/// rest stays for large results, value scratch and surplus grants.
///   1. Clients: up to the client ceiling, at most 15% of the grant.
///   2. Execution: the largest --work-rows whose shared and per-worker query
///      workspaces fit a quarter of the grant with one reader per usable CPU
///      (fewer readers when even 4,096 work rows do not fit).
///   3. Values: an eighth of the grant (at least the 64 MiB default) for
///      the heap of stored values longer than -Dtext-bytes.
///   4. Storage: the largest uniform --rows (versions 2x) that keeps the
///      whole charge within nine tenths of the grant.
/// Every slot gets the same rows, since the schema is not known at startup;
/// pass --table-rows to weight slots and auto sizes everything else.
pub fn applyAutoCapacity(options: *Options, explicit: AutoExplicit) !AutoReport {
    if (options.table_rows != null and !explicit.rows) return error.InvalidServerOptions;
    const observed = try machine_capacity.sample(options.memory_budget, options.os_headroom, 0);
    const grant = observed.new_region_bytes;
    const target = grant / 10 * 9;
    if (!explicit.max_clients) {
        const per_client = (try machine_capacity.startupCharges(&.{ try clientResultCharge(options.result_rows), try clientOutputCharge(options.result_rows) }, 0)).rounded + @sizeOf(Client);
        const fit: usize = @intCast(@min(@as(u64, autoClientCeiling(options.*)), grant * 15 / 100 / per_client));
        options.max_clients = @max(@min(4, autoClientCeiling(options.*)), fit);
    }
    const workers_explicit = options.workers != 0;
    var workers: usize = if (workers_explicit) options.workers else blk: {
        if (!threads.available or options.protocol != .postgres) break :blk 1;
        break :blk @max(1, @min(@as(usize, observed.plan.cpu_workers), @min(options.max_clients, max_reactors)));
    };
    const small_rows = if (explicit.rows) options.storage_rows else profile.rows;
    if (!explicit.work_rows) {
        // Readers each hold a workspace copy: halve them (unless set) until
        // a quarter of the grant above the smallest plan gives every one at
        // least useful_work_rows; on a very small grant keep the best found.
        var chosen_workers = workers;
        var chosen_rows: usize = 0;
        var trial = workers;
        while (true) {
            const base = autoPeakFor(options.*, small_rows, profile.work_rows, trial) orelse 0;
            const best = if (base == 0 or base > target) 0 else
                largestFitting(options.*, small_rows, trial, explicit, .work_rows, profile.work_rows, default_ceiling, @min(base + target / 4, target));
            if (best > chosen_rows) {
                chosen_rows = best;
                chosen_workers = trial;
            }
            if (best >= useful_work_rows or workers_explicit or trial == 1) break;
            trial = @max(1, trial / 2);
        }
        workers = chosen_workers;
        options.work_rows = if (chosen_rows == 0) profile.work_rows else chosen_rows;
    }
    if (options.value_heap_bytes == null and config.text_bytes >= @sizeOf(usize)) {
        const share: usize = @intCast(@min(target / 8, 1 << 40));
        options.value_heap_bytes = @max(default_value_heap_bytes, std.mem.alignBackward(usize, share, 1 << 20));
    }
    if (!explicit.rows) {
        const best = largestFitting(options.*, 0, workers, explicit, .rows, 4096, 0x3fffffff, target);
        options.storage_rows = if (best == 0) profile.rows else best;
        options.storage_versions = null;
        if (!explicit.work_rows) options.work_rows = @min(options.work_rows, @max(options.storage_rows, profile.work_rows));
    }
    if (!workers_explicit) options.workers = workers;
    const plan = try storagePlan(options.*);
    const startup = try storageCharges(options.*, &plan, threadBytes(options.workers));
    return .{ .grant = grant, .clients = options.max_clients, .workers = options.workers, .work_rows = options.work_rows,
        .rows = plan.max_rows, .value_heap = plan.values.heap, .charge = try autoPeak(options.*, &plan, startup) };
}

fn autoClientCeiling(options: Options) usize {
    const os = @import("builtin").os.tag;
    const expanded = (os == .linux or os == .windows or os == .macos) and options.protocol == .postgres and
        options.mysql_port == null and options.mssql_port == null and !options.database_cluster and options.max_prepared_transactions == 0;
    return if (expanded) capacity else @min(capacity, standard_capacity);
}

/// The expanded peak (expandedClientCharge) for any client count.
fn autoPeak(options: Options, plan: *const StoragePlan, startup: machine_capacity.StartupCharges) !u64 {
    var peak = try expandedClientCharge(options, plan, startup);
    // Every database of a cluster has storage of its own of this size.
    const databases: u64 = if (options.database_cluster) cluster_entries_capacity else 1;
    peak = try std.math.add(u64, peak, try std.math.mul(u64, databases - 1, @as(u64, plan.bytes) + plan.workspace_bytes + plan.transaction_bytes));
    if (!plan.typed_rows) return peak;
    // Typed rows are charged at CREATE TABLE: keep room for every slot
    // (table banks: for the tables the default --table-memory holds).
    var rows_bytes: u64 = 0;
    if (comptime table_banks) {
        rows_bytes = try std.math.mul(u64, try std.math.mul(u64, default_bank_tables, plan.versions), auto_typed_row_bytes);
        rows_bytes = try std.math.add(u64, rows_bytes, pagedRunBytes(options, plan));
    } else for (plan.budgets) |budget| rows_bytes = try std.math.add(u64, rows_bytes, try std.math.mul(u64, budget.versions, auto_typed_row_bytes));
    return std.math.add(u64, peak, try std.math.mul(u64, databases, rows_bytes));
}

fn autoPeakFor(base: Options, rows: usize, work_rows: usize, workers: usize) ?u64 {
    var candidate = base;
    candidate.workers = workers;
    candidate.storage_rows = rows;
    candidate.storage_versions = null;
    candidate.work_rows = work_rows;
    const plan = storagePlan(candidate) catch return null;
    const startup = storageCharges(candidate, &plan, threadBytes(workers)) catch return null;
    return autoPeak(candidate, &plan, startup) catch null;
}

/// Largest value in [low, high], rounded down to 1,024, whose expanded peak
/// fits `limit`; 0 when even `low` does not. The peak grows with rows and
/// work rows, so a binary search finds it.
fn largestFitting(base: Options, rows: usize, workers: usize, explicit: AutoExplicit, which: enum { rows, work_rows }, low: usize, high: usize, limit: u64) usize {
    const Probe = struct {
        fn fits(o: Options, value: usize, r: usize, w: usize, e: AutoExplicit, k: @TypeOf(which), l: u64) bool {
            var candidate = o;
            candidate.workers = w;
            switch (k) {
                .work_rows => {
                    candidate.work_rows = value;
                    candidate.storage_rows = r;
                    candidate.storage_versions = null;
                },
                .rows => {
                    candidate.storage_rows = value;
                    candidate.storage_versions = null;
                    if (!e.work_rows) candidate.work_rows = @min(candidate.work_rows, @max(value, profile.work_rows));
                },
            }
            const plan = storagePlan(candidate) catch return false;
            const startup = storageCharges(candidate, &plan, threadBytes(w)) catch return false;
            const peak = autoPeak(candidate, &plan, startup) catch return false;
            return peak <= l;
        }
    };
    if (!Probe.fits(base, low, rows, workers, explicit, which, limit)) return 0;
    var lo = low;
    var hi = high;
    while (lo < hi) {
        const mid = lo + (hi - lo + 1) / 2;
        if (Probe.fits(base, mid, rows, workers, explicit, which, limit)) lo = mid else hi = mid - 1;
    }
    return if (lo >= 1024) lo / 1024 * 1024 else lo;
}

pub fn describeMachine(requested:Options) !void {
    var options = requested;
    try validateClientLimit(options);
    const plan=try storagePlan(options);
    const observed = try machine_capacity.sample(options.memory_budget, options.os_headroom, 0);
    options.workers = try chooseWorkers(options, &plan, observed);
    try validateWorkers(options);
    const read_payload = try readContextPayload(options, &plan);
    const worker_bytes=threadBytes(options.workers);
    const startup=try storageCharges(options, &plan, worker_bytes);
    var buffer: [4096]u8 = undefined;
    const machine = try machine_capacity.describe(&buffer, observed, startup, options.workers);
    var layout: [192]u8 = undefined;
    const memory = try std.fmt.bufPrint(&layout, ",\"backing_bytes\":{d},\"query_workspace_bytes\":{d},\"client_metadata_bytes\":{d}",
        .{ plan.bytes, plan.workspace_bytes, options.max_clients * @sizeOf(Client) });
    const out = sig.io.File.stdout();
    try out.writeStreamingAll(.{}, machine[0..machine.len - 2]);
    try out.writeStreamingAll(.{}, memory);
    if (options.max_clients > standard_capacity) {
        const charge = try expandedClientCharge(options, &plan, startup);
        var expanded: [192]u8 = undefined;
        try out.writeStreamingAll(.{}, try std.fmt.bufPrint(&expanded,
            ",\"expanded_client_peak_bytes\":{d},\"expanded_client_peak_fits\":{s},\"transaction_slots\":{d}",
            .{ charge, if (charge <= observed.new_region_bytes) "true" else "false", profile.transactions }));
    }
    try writeStorageDetails(out, options, &plan, read_payload);
}
const absolutePath = host.absolutePath;

fn dataNotice(path: []const u8, state: []const u8) void {
    const stderr = sig.io.File.stderr();
    stderr.writeStreamingAll(.{}, "ramsql: data file ") catch {};
    stderr.writeStreamingAll(.{}, path) catch {};
    stderr.writeStreamingAll(.{}, state) catch {};
}

/// Recovers the durable data file before any listener exists and reports its
/// absolute path. A wrong working directory or a mistyped path never becomes a
/// new, empty authoritative database: the existing-file open runs first, and
/// only its FileNotFound plus `create_data` creates. Without `create_data` that
/// is DataFileMissing and nothing is created; other open failures propagate.
fn checkpointIdentity(options: Options) @import("persistence.sig").CheckpointIdentity {
    return .{ .database = options.checkpoint_id.?, .namespace = "ramsql-checkpt-1".*, .oid = store.database_oid };
}

fn openData(options: Options) !void {
    if (options.checkpoint_stem) |stem| {
        _ = try persistence.initCheckpoint(stem, checkpointIdentity(options), store, recovery_buffer);
        checkpoint_every = options.checkpoint_every;
        checkpoint_keep = options.checkpoint_keep;
        checkpoint_inline_rows = options.checkpoint_inline_rows;
        last_checkpoint_attempt = persistence.sequence;
        dataNotice(stem, " (checkpoint generation opened)\n");
        retireCheckpoints();
        return;
    }
    data_file = options.data;
    var path_buffer: [4096]u8 = undefined;
    const data_path = absolutePath(options.data, &path_buffer);
    if (persistence.initExisting(options.data, store, recovery_buffer)) |recovery| {
        // RB-17: a damaged final record (never flushed intact) was dropped.
        if (recovery.corrupt_tail) dataNotice(data_path, " (discarded a damaged final WAL record)\n");
        dataNotice(data_path, " (opened)\n");
    } else |err| {
        if (err != error.FileNotFound) return err;
        if (!options.create_data) {
            dataNotice(data_path, " does not exist; pass --create-data to create a new database\n");
            return error.DataFileMissing;
        }
        _ = try persistence.init(options.data, store, recovery_buffer);
        dataNotice(data_path, " (created)\n");
    }
}

fn openStorage(options: Options,backing:*owned_pages.Region) !void {
    return openStorageWithTables(options, backing, null);
}

/// Bytes after the header and the banks: the typed-row section (table banks).
fn mappedRowBytes(options: Options, plan: *const StoragePlan) usize {
    if (comptime !table_banks) return 0;
    const page = owned_pages.bpf_page_bytes;
    const default = std.math.mul(usize, plan.table_bytes +| pagedRunBytes(options, plan), 3) catch (std.math.maxInt(usize) - page);
    return std.mem.alignForward(usize, options.table_map_row_bytes orelse default, page);
}

/// Header, banks (to a page) and row section of a shared table map.
fn mappedTableBytes(options: Options, plan: *const StoragePlan) !usize {
    const banks = std.mem.alignForward(usize, plan.table_bytes, owned_pages.bpf_page_bytes);
    return std.math.add(usize, try std.math.add(usize, banks, mappedTableHeader(options)), mappedRowBytes(options, plan));
}

fn mappedTableHeader(options: Options) usize {
    const page = owned_pages.bpf_page_bytes;
    return std.mem.alignForward(usize, page + options.max_clients * @sizeOf(LocalProjection), page);
}

fn openStorageWithTables(options: Options, backing: *owned_pages.Region, shared_tables: ?*owned_pages.Region) !void {
    const plan = try storagePlan(options);
    var table_bytes: ?[]u8 = null;
    var claimed: ?*owned_pages.ReadPublication = null;
    errdefer if (shared_tables) |tables| tables.close() catch @panic("lost failed table mapping");
    errdefer if (claimed) |epoch| epoch.close();
    if (options.table_map_fd) |fd| {
        const tables = shared_tables orelse return error.InvalidServerOptions;
        const header_bytes = mappedTableHeader(options);
        const mapped_bytes = try mappedTableBytes(options, &plan);
        try tables.mapBpf(&memory_ledger, fd, mapped_bytes);
        const header = try tables.memory.view(owned_pages.ReadPublication, 0, 1);
        if (!header[0].claim()) return error.TableMapAlreadyClaimed;
        claimed = &header[0];
        table_bytes = tables.memory.bytes[header_bytes..][0..plan.table_bytes];
        if (comptime table_banks) {
            const row_bytes = mappedRowBytes(options, &plan);
            const rows = tables.memory.bytes[mapped_bytes - row_bytes ..];
            const words: [*]u64 = @ptrCast(@alignCast(rows.ptr));
            mapped_rows = sql.WordArena.init(words[0 .. row_bytes / 8]);
        }
    }
    const scratch_skip = if (table_bytes != null) std.mem.alignBackward(usize, plan.table_bytes, owned_pages.bpf_page_bytes) else 0;
    try backing.reserve(&memory_ledger, plan.bytes - scratch_skip);
    errdefer backing.close() catch @panic("lost failed storage ownership");
    try bindStoragePlan(&store.database, &persistence.replay_scratch, &plan, backing.memory.bytes, table_bytes);
    if (recovery_buffer.len == 0) {
        try recovery_region.reserve(&memory_ledger, plan.transaction_bytes);
        recovery_buffer = recovery_region.memory.bytes[0..plan.transaction_bytes];
    }
}

fn bindStoragePlan(database: *Raw, replay: *Raw.ReplayScratch, plan: *const StoragePlan, bytes: []u8, shared_tables: ?[]u8) !void {
    // Start the private part on the original page boundary so every
    // existing subregion keeps the alignment used by the storage planner.
    const skip = if (shared_tables != null) std.mem.alignBackward(usize, plan.table_bytes, owned_pages.bpf_page_bytes) else 0;
    if (comptime table_banks) {
        // No table holds storage or a definition until it is created.
        // A shared table map holds every bank, so the kernel reader sees a
        // table wherever the bank pool places or moves it. Moves happen under
        // lockStore, whose map epoch retires every published plan.
        try database.bindBankMemory(shared_tables orelse bytes[0..plan.table_bytes], plan.bank_policy, plan.refs);
        try database.bindSchemaMemory(bytes[plan.schema_start - skip..][0..plan.schema_bytes], plan.schema_budget);
        // --table-rows: the first table created in each listed slot starts
        // at its size (bindBankMemory cleared every slot's plan).
        if (plan.first_rows) |list| for (list, 0..) |rows, slot| {
            database.tables[slot].bank_plan = .{ .rows = rows, .versions = if (plan.first_versions) |versions| versions[slot] else 0 };
        };
    } else try database.bindMemoryFor(shared_tables orelse bytes[0..plan.table_bytes], plan.budgets, plan.refs);
    if (plan.typed_rows) database.bindRowArenas(&row_arenas);
    if (comptime @hasDecl(Raw, "bindResultOrderMemory")) database.bindResultOrderMemory(&result_order_memory);
    if (plan.large_object_layout) |layout| {
        try database.bindLargeObjectPages(try layout.backing(bytes[plan.large_object_start - skip..][0..layout.bytes]));
    }
    try database.bindWriteSets(bytes[plan.write_set_start - skip..plan.replay_start - skip], .{ .entries = plan.write_base,
        .bulk_entries = if (plan.write_bulk_count != 0) plan.write_entries else 0, .bulk_count = plan.write_bulk_count });
    try Raw.bindReplayScratch(replay, bytes[plan.replay_start - skip..plan.replay_columns_start - skip], plan.replay_entries);
    if (comptime table_banks) {
        const pool: [*]Raw.Column = @ptrCast(@alignCast(bytes.ptr + plan.replay_columns_start - skip));
        replay.bindColumns(pool[0..plan.replay_columns]);
    }
    try database.bindCursorMemory(bytes[plan.cursor_start - skip..plan.cursor_end - skip], plan.cursor_cells);
    // Before recovery: replay stores the WAL's out-of-line values (tag 51)
    // in this heap.
    if (plan.values.heap != 0) try database.bindValueMemory(bytes[plan.value_heap_start - skip..][0..plan.values.heap],
        bytes[plan.value_scratch_start - skip..][0..plan.values.scratch], plan.values.max_value);
}

fn clusterWalPath(oid: u32, buffer: []u8) ![]const u8 {
    return sig.fmt.bufPrint(buffer, "{s}.db-{d}.wal", .{ cluster_options.data, oid });
}

/// The provider and peers of an open store: every database lists the same
/// rows, and finds its own by OID.
fn joinCluster(target: *Store) void {
    target.database.setDatabaseCatalog(.{ .capacity = cluster_entries_capacity + 1, .row = &databaseCatalogRow,
        .oid = target.database_oid, .peer = if (cluster_shared) &clusterEngine else null });
    target.cluster = if (cluster_shared) .{ .capacity = cluster_entries_capacity, .at = &clusterStore, .changed = &describeDatabases } else null;
}

fn clusterStore(_: ?*const anyopaque, index: usize) ?*Store {
    return cluster_registry.readyStoreAt(index);
}

fn clusterEngine(_: ?*const anyopaque, index: usize) ?*anyopaque {
    return &(cluster_registry.readyStoreAt(index) orelse return null).database;
}

/// The names and owners the databases' shared objects give them.
fn describeDatabases(_: ?*const anyopaque) void {
    for (0..cluster_entries_capacity) |index| {
        const entry = cluster_registry.metadataAt(index) orelse continue;
        const given = if (cluster_shared) store.database.databaseAttributes(entry.oid) else null;
        const created: ?*const ClusterCatalog.Entry = for (&cluster_catalog.entries) |*known| {
            if (known.oid == entry.oid) break known;
        } else null;
        const name = if (given != null and given.?.name.len != 0) given.?.name else if (created) |known| known.slice() else writable_template.name;
        cluster_registry.describe(entry.id, name, if (given) |attributes| attributes.owner else cluster_owner) catch @panic("database lost its name");
    }
}

/// Whether the cluster has database `oid` (ZPM Store.forgetDatabases).
fn databaseListed(_: ?*const anyopaque, oid: u32) bool {
    if (oid == pristine_template.oid or oid == writable_template.oid) return true;
    for (&cluster_catalog.entries) |*entry| if (entry.oid == oid) return true;
    return false;
}

fn clusterStoreOpen(id: ClusterRegistry.Id, oid: u32, primary: bool, create: bool, template: ?*Persistence) !*Store {
    var path_buffer: [4096]u8 = undefined;
    const path = try clusterWalPath(oid, &path_buffer);
    const identity: @import("persistence.sig").DatabaseIdentity = .{ .cluster = cluster_catalog.identity orelse return error.InvalidDatabaseCatalog, .oid = oid };
    if (primary) {
        store.database_oid = oid;
        _ = try persistence.initDatabase(path, store, recovery_buffer, identity, create);
        joinCluster(store);
        return store;
    }
    const slot = &cluster_slots[id.index];
    const plan = try storagePlan(cluster_options);
    try refreshMemoryBudget();
    errdefer slot.close();
    try slot.metadata.reserve(&memory_ledger, @sizeOf(ClusterStore));
    const objects = try slot.metadata.memory.view(ClusterStore, 0, 1);
    const database = &objects[0];
    // A freshly mapped (all zero) region: write only the non-zero defaults;
    // `.{}` would embed ClusterStore's whole default image.
    Store.mem_init.initFresh(ClusterStore, database);
    slot.database = database;
    try slot.backing.reserve(&memory_ledger, plan.bytes);
    try bindStoragePlan(&database.store.database, &database.persistence.replay_scratch, &plan, slot.backing.memory.bytes, null);
    try slot.workspace.reserve(&memory_ledger, plan.workspace_bytes);
    try database.store.database.bindWorkspaceMemory(slot.workspace.memory.bytes, cluster_options.work_rows);
    slot.facts = try bindFactSummaries(cluster_options, &database.store, cluster_fact_admission[id.index]);
    try slot.log_buffer.reserve(&memory_ledger, plan.transaction_bytes);
    configureStore(&database.store, cluster_options);
    database.store.database_oid = oid;
    const log_buffer = slot.log_buffer.memory.bytes[0..plan.transaction_bytes];
    if (template) |source| try source.forkDatabase(path, identity, log_buffer);
    _ = try database.persistence.initDatabase(path, &database.store, log_buffer, identity, create and template == null);
    joinCluster(&database.store);
    return &database.store;
}

fn removeDatabaseLog(oid: u32) void {
    var path_buffer: [4096]u8 = undefined;
    if (clusterWalPath(oid, &path_buffer)) |path| disk.remove(path) catch {} else |_| {}
}

/// CREATE DATABASE, in crash-safe order: the OID is reserved, the shared
/// objects learn the attributes (a row nobody sees while the database is not
/// listed, and that the next start removes), the store is written with the
/// cluster's shared objects, and the journal lists it.
fn createClusterDatabase(name: []const u8, template: ?*Persistence, attributes: ?*const Raw.DatabaseAttributes) !void {
    if (!cluster_catalog.canCreate()) return error.DatabaseCapacity;
    const primary = attributes == null;
    const plain = primary or (attributes.?.owner == cluster_owner and !attributes.?.is_template and attributes.?.allow_connections and
        attributes.?.connection_limit == -1 and attributes.?.tablespace == default_tablespace);
    // Roles of one database own nothing outside it.
    if (!plain and !cluster_shared) return error.UnsupportedStatement;
    const oid = std.math.add(u32, @max(pristine_template.oid, cluster_catalog.high_water), 1) catch return error.DatabaseCapacity;
    const id = try cluster_registry.reserve(name, oid, if (attributes) |given| given.owner else cluster_owner);
    errdefer _ = cluster_registry.abortReservation(id) catch @panic("lost database reservation");
    try cluster_catalog.reserve(oid);
    // Not when the journal's own write is in doubt: the next start knows
    // whether it lists the database.
    errdefer if (!plain and !cluster_catalog.failed) store.forgetDatabases(null, &databaseListed) catch {};
    if (!plain) try store.storeDatabaseAttributes(oid, attributes.?);
    // A database that was not created leaves no file (nothing reads it: its
    // OID is never used again).
    errdefer if (!primary and !cluster_catalog.failed) removeDatabaseLog(oid);
    const opened = try clusterStoreOpen(id, oid, primary, true, template);
    errdefer {
        if (opened == store) persistence.close() else cluster_slots[id.index].close();
    }
    if (!primary and cluster_shared) try opened.adoptShared(store);
    try cluster_registry.stageStore(id, opened);
    try cluster_catalog.publish(oid, cluster_owner, name);
    cluster_registry.publish(id) catch @panic("durable database publication lost");
}

fn openCluster() !void {
    var path_buffer: [4096]u8 = undefined;
    const path = try sig.fmt.bufPrint(&path_buffer, "{s}.cluster", .{cluster_options.data});
    cluster_registry = ClusterRegistry.init(&cluster_entries, &cluster_leases);
    try cluster_catalog.open(path, cluster_options.create_data);
    if (cluster_catalog.identity == null) {
        if (!cluster_options.create_data) return error.InvalidDatabaseCatalog;
        var identity: [16]u8 = undefined;
        try entropy.fill(&identity);
        try cluster_catalog.initializeIdentity(identity);
    }
    cluster_shared = true;
    cluster_ready = false;
    pristine_template_listed = for (&cluster_catalog.entries) |*entry| {
        if (entry.oid != 0 and std.mem.eql(u8, entry.slice(), pristine_template.name)) break false;
    } else true;
    writable_template_id = for (&cluster_catalog.entries) |*entry| {
        if (entry.oid != 0 and std.mem.eql(u8, entry.slice(), writable_template.name)) break null;
    } else try cluster_registry.reserve(writable_template.name, writable_template.oid, writable_template.owner);
    if (cluster_catalog.writable_template) try ensureWritableTemplate();
    var previous: u32 = 0;
    var primary_open = false;
    while (true) {
        var next: ?*const ClusterCatalog.Entry = null;
        for (&cluster_catalog.entries) |*entry| {
            if (entry.oid > previous and (next == null or entry.oid < next.?.oid)) next = entry;
        }
        const entry = next orelse break;
        if (entry.owner != cluster_owner) return error.InvalidDatabaseCatalog;
        // A renamed database's old name may be another's now: each has a
        // name of its own until all are open and describeDatabases knows.
        var opening: [16]u8 = undefined;
        const id = try cluster_registry.reserve(try sig.fmt.bufPrint(&opening, "\x01{d}", .{entry.oid}), entry.oid, entry.owner);
        // The first database created is the server's own store.
        const primary = !primary_open and std.mem.eql(u8, entry.slice(), primary_database);
        try cluster_registry.stageStore(id, try clusterStoreOpen(id, entry.oid, primary, false, null));
        try cluster_registry.publish(id);
        primary_open = primary_open or primary;
        previous = entry.oid;
    }
    cluster_registry.raiseOidHighWater(cluster_catalog.high_water);
    if (!primary_open) {
        if (!cluster_options.create_data or previous != 0) return error.InvalidDatabaseCatalog;
        try createClusterDatabase(primary_database, null, null);
    }
    // Before any session: a crash may have left a store behind the others,
    // or attributes of a database that was not created or is gone.
    cluster_shared = try store.syncCluster();
    for (0..cluster_entries_capacity) |index| joinCluster(cluster_registry.readyStoreAt(index) orelse continue);
    if (cluster_shared) try store.forgetDatabases(null, &databaseListed) else
        dataNotice(cluster_options.data, " (databases with different roles: roles stay separate in each database)\n");
    describeDatabases(null);
    if (!cluster_registry.unique()) return error.InvalidDatabaseCatalog;
    cluster_ready = true;
    try validateClusterPrepared();
}

fn ensureWritableTemplate() !void {
    const id = writable_template_id orelse return error.InvalidDatabaseCatalog;
    if (cluster_registry.metadataAt(id.index) != null) return;
    drainReaders();
    if (!cluster_catalog.writable_template) {
        var path_buffer: [4096]u8 = undefined;
        const path = try clusterWalPath(writable_template.oid, &path_buffer);
        var nonce: [8]u8 = undefined;
        try entropy.fill(&nonce);
        var pending_buffer: [4096]u8 = undefined;
        const pending = try sig.fmt.bufPrint(&pending_buffer, "{s}.{x}.pending", .{ path, std.mem.readInt(u64, &nonce, .little) });
        try @import("persistence.sig").publishEmptyDatabase(path, pending, .{
            .cluster = cluster_catalog.identity orelse return error.InvalidDatabaseCatalog,
            .oid = writable_template.oid,
        });
    }
    const opened = try clusterStoreOpen(id, writable_template.oid, false, false, null);
    errdefer cluster_slots[id.index].close();
    if (!cluster_catalog.writable_template) {
        const staged = &cluster_slots[id.index].database.?.persistence;
        if (staged.sequence != 1) return error.InvalidDatabaseIdentity;
        try cluster_catalog.markWritableTemplate();
    }
    if (cluster_ready and cluster_shared) try opened.adoptShared(store);
    cluster_registry.stageStore(id, opened) catch @panic("lost writable template store");
    cluster_registry.publish(id) catch @panic("lost writable template");
    if (cluster_ready) describeDatabases(null);
}

fn validateClusterPrepared() !void {
    var count: usize = 0;
    for (0..cluster_entries_capacity) |index| {
        const current = cluster_registry.readyStoreAt(index) orelse continue;
        count += current.preparedCount();
        for (&current.prepared) |*entry| {
            if (!entry.used) continue;
            for (0..index) |earlier| {
                const peer = cluster_registry.readyStoreAt(earlier) orelse continue;
                if (peer.hasPreparedGid(&entry.metadata.gid)) return error.ChangeRecordConflict;
            }
        }
    }
    if (count > cluster_options.max_prepared_transactions) return error.TransactionCapacity;
}

fn checkClusterPrepared(current: *const Store, gid: *const Raw.PreparedWal.Gid, operation: Store.PreparedOperation) anyerror!void {
    if (cluster_catalog.failed) return error.WriterPoisoned;
    var count: usize = 0;
    for (0..cluster_entries_capacity) |index| {
        const peer = cluster_registry.readyStoreAt(index) orelse continue;
        // An uncertain prepare sync can still be present in a peer's WAL.
        if (peer.storage_failed) return error.WriterPoisoned;
        if (peer != current and peer.hasPreparedGid(gid)) {
            return if (operation == .prepare) error.DuplicateObject else error.UnsupportedStatement;
        }
        count += peer.preparedCount();
    }
    if (operation == .prepare and count >= current.prepared_limit) return error.TransactionCapacity;
}

/// The database's own CONNECT privilege and limits decide, once the store is
/// known (Connection.bindAuthenticatedRole).
fn clusterAcl(_: ?*anyopaque, _: u32, _: ClusterRegistry.Metadata) bool {
    return true;
}

fn databaseCatalogRow(_: ?*const anyopaque, index: usize) ?sql.DatabaseCatalogRow {
    if (index == cluster_entries_capacity) return if (pristineTemplateAvailable()) pristine_template else null;
    if (writable_template_id) |id| if (index == id.index) return writable_template;
    const entry = cluster_registry.metadataAt(index) orelse return null;
    return .{ .oid = entry.oid, .owner = entry.owner, .name = entry.name, .clients = @intCast(entry.clients) };
}

fn pristineTemplateAvailable() bool {
    // Preserve catalogs created before the template name was reserved.
    return pristine_template_listed;
}

/// pg_database of the standalone store: the store's own database (listed
/// under the session's database name) and PostgreSQL's three cluster
/// databases. `postgres` is hidden when the session connects as postgres.
const standalone_database_rows = 4;
fn standaloneDatabaseCatalogRow(_: ?*const anyopaque, index: usize) ?sql.DatabaseCatalogRow {
    return switch (index) {
        0 => .{ .oid = store.database_oid, .owner = cluster_owner, .name = primary_database, .session = true },
        1 => .{ .oid = 5, .owner = cluster_owner, .name = primary_database },
        2 => writable_template,
        3 => pristine_template,
        else => null,
    };
}

/// The store a cluster database name routes to, with its OID; null for an
/// unknown name and for a database that is not open (template1 before its
/// first use: its catalog is the engine's bootstrap catalog, whose only
/// login role is the bootstrap superuser without a SQL-set password).
fn clusterDatabaseStore(name: []const u8) ?struct { store: *Store, oid: u32 } {
    const entry = cluster_registry.lookup(name) orelse return null;
    return .{ .store = cluster_registry.readyStoreAt(entry.id.index) orelse return null, .oid = entry.oid };
}

/// Cluster role logins (pg.AdmissionHook.lookup): every database's store has
/// the cluster's pg_authid (or its own, see cluster_shared), so the startup
/// user's verifier comes from the database the client names. A role with a
/// SQL-set SCRAM password uses it; a role without one uses the configured
/// credentials. A user that is not a role of that database gets the
/// configured stand-in with `found` false: the proof fails as 28P01 after
/// the same work as a wrong password. The admission later requires the
/// same database (OID), so a database dropped and recreated in between
/// cannot admit a login checked against another catalog.
fn clusterCredentials(context: *anyopaque, _: *DB, request: pg.StartupAdmission, fallback: scram.Source, out: *scram.Lookup) void {
    const client: *Client = @ptrCast(@alignCast(context));
    client.credential_database = 0;
    const target = clusterDatabaseStore(request.database) orelse {
        // A database that does not exist reports 3D000 only to a client
        // holding configured credentials, after authentication (as
        // PostgreSQL authenticates before it checks the database).
        fallback.lookup(request.user, out);
        if (isWritableTemplate(request.database)) client.credential_database = writable_template.oid;
        return;
    };
    client.credential_database = target.oid;
    if (!target.store.roleExists(request.user)) {
        fallback.lookup(request.user, out);
        out.found = false;
        return;
    }
    scram.lookupCatalog(target.store, fallback, request.user, out);
}

fn clusterAdmit(context: *anyopaque, connection: *DB, request: pg.StartupAdmission) anyerror!void {
    const client: *Client = @ptrCast(@alignCast(context));
    if (cluster_catalog.failed) return error.WriterPoisoned;
    if (request.bind_role != bind_catalog_role) return error.AdmissionDenied;
    if (!request.bind_role and !std.mem.eql(u8, request.user, cluster_options.auth_user orelse "postgres")) return error.AdmissionDenied;
    if (request.method == .trusted and !cluster_options.insecure_local) return error.AdmissionDenied;
    if (isPristineTemplate(request.database)) return error.DatabaseConnectionsDisabled;
    if (isWritableTemplate(request.database)) try ensureWritableTemplate();
    const binding = try cluster_registry.attach(request.database, .{ .principal = cluster_owner, .allowed = &clusterAcl });
    errdefer cluster_registry.release(binding.lease) catch @panic("lost provisional database lease");
    const former = connection.store;
    connection.store = binding.store;
    errdefer connection.store = former;
    if (!request.bind_role) {
        if (binding.store.database.databaseAttributes(binding.store.database_oid)) |attributes| {
            if (!attributes.allow_connections) return error.DatabaseConnectionsDisabled;
        }
    } else {
        // The verifier came from this database's catalog: the login runs
        // as that role here (NOLOGIN, CONNECTION LIMIT and CONNECT checked
        // by the store) before any startup option applies.
        const routed = cluster_registry.metadataAt(binding.database.index) orelse return error.AuthenticationFailed;
        if (client.credential_database == 0 or routed.oid != client.credential_database) return error.AuthenticationFailed;
        try connection.bindAuthenticatedRole(request.user);
    }
    var parameters = request.parameters();
    while (try parameters.next()) |param| {
        if (!std.mem.eql(u8, param.key, "database")) try connection.startupParameter(param.key, param.value);
    }
    try connection.startupParameter("database", request.database);
    client.database_binding = binding;
}

fn resolveDatabaseTemplate(name: []const u8, caller: ClusterRegistry.Id) !?*Persistence {
    if (isPristineTemplate(name)) return null;
    if (!pristineTemplateAvailable() and std.mem.eql(u8, name, pristine_template.name)) return error.UnsupportedStatement;
    if (isWritableTemplate(name) and !cluster_catalog.writable_template) return null;
    const source = cluster_registry.lookup(name) orelse return error.DatabaseNotFound;
    const own_client: usize = @intFromBool(source.id.index == caller.index);
    if (source.clients > own_client) return error.DatabaseBusy;
    const selected = if (cluster_registry.readyStoreAt(source.id.index) == store) persistence else
        &cluster_slots[source.id.index].database.?.persistence;
    if (selected.store.?.preparedCount() != 0) return error.DatabaseBusy;
    return selected;
}

/// The name ALTER DATABASE gave a template, which the registry lists only
/// once it is open.
fn templateName(template: *const sql.DatabaseCatalogRow) []const u8 {
    const given = store.database.databaseAttributes(template.oid) orelse return template.name;
    return if (given.name.len != 0) given.name else template.name;
}

fn isWritableTemplate(name: []const u8) bool {
    return writable_template_id != null and std.mem.eql(u8, name, templateName(&writable_template));
}

fn isPristineTemplate(name: []const u8) bool {
    return pristineTemplateAvailable() and std.mem.eql(u8, name, templateName(&pristine_template));
}

/// The plans the reactors' read contexts keep between requests name their
/// database by address and commit number, and the next database in this slot
/// has the same address. Readers are out (drainReaders).
fn forgetReaderPlans(database: *const Raw) void {
    for (&reactors) |*reactor| {
        const context = reactor.reader.context orelse continue;
        if (context.retained) |*plan| if (plan.database == database) {
            context.retained = null;
        };
        context.own_primary_keys = .{};
    }
}

/// CREATE DATABASE and DROP DATABASE. The engine makes PostgreSQL's checks
/// (dbcommands.c) in the session's role; everything else about databases,
/// ALTER DATABASE included, is an ordinary statement of the engine.
fn clusterCommand(context: *anyopaque, connection: *DB, source: []const u8) anyerror!?[]const u8 {
    const command = (try Raw.parseDatabaseCommand(source, .{})) orelse return null;
    const client: *Client = @ptrCast(@alignCast(context));
    const binding = client.database_binding orelse return error.AdmissionDenied;
    if (connection.transactionStatus() != 'I') return error.ActiveSqlTransaction;
    if (cluster_catalog.failed) return error.WriterPoisoned;
    // The registry, and stores readers use, change below.
    drainReaders();
    connection.installSession();
    const engine = &connection.store.database;
    switch (command) {
        .create => |*create| {
            const attributes = try engine.checkCreateDatabase(create);
            const template_name = if (create.template) |*selected| selected.slice() else templateName(&writable_template);
            const template = if (create.template != null or writable_template_id != null) try resolveDatabaseTemplate(template_name, binding.database) else null;
            createClusterDatabase(create.name.slice(), template, &attributes) catch |err| switch (err) {
                error.BudgetExceeded, error.MemoryReservationFailed => return engine.raiseWith(error.CatalogCapacity).message("out of memory", .{}).state("53200")
                    .detail("Every database reserves its full configured capacity when it is created, and this one does not fit in the memory left.", .{})
                    .hint("Start the server with smaller capacities (--rows, --tables) or a larger --memory-budget.", .{}).raise(),
                else => return err,
            };
            return "CREATE DATABASE";
        },
        .drop => |*drop| {
            const oid = (try engine.checkDropDatabase(drop.name.slice(), drop.if_exists)) orelse return null;
            const target = cluster_registry.lookup(drop.name.slice()) orelse return error.DropTemplateDatabase;
            if (target.oid != oid or target.oid == writable_template.oid) return error.DropTemplateDatabase;
            const dropped = cluster_registry.readyStoreAt(target.id.index) orelse return error.DatabaseBusy;
            if (dropped == store or dropped == connection.store) return error.DatabaseBusy;
            if (dropped.storage_failed or dropped.preparedCount() != 0) return error.DatabaseBusy;
            try cluster_registry.beginDrop(target.id);
            // On an uncertain sync outcome, keep the database fenced until
            // restart resolves the durable tombstone.
            try cluster_catalog.drop(target.oid);
            _ = cluster_registry.finishDrop(target.id) catch @panic("durable database tombstone lost");
            cluster_notifications[target.id.index].store(0, .release);
            forgetReaderPlans(&dropped.database);
            cluster_slots[target.id.index].close();
            removeDatabaseLog(target.oid);
            // The database is gone: its attributes, grants and settings go
            // now, or at the next start.
            if (cluster_shared) connection.store.forgetDatabases(null, &databaseListed) catch |err|
                dataNotice(@errorName(err), " (a dropped database's attributes go at the next start)\n");
            return "DROP DATABASE";
        },
    }
}

/// The MySQL layer's memory: one statement at a time under lockStore,
/// whichever database it is for, and a session per MySQL connection (a
/// server with a MySQL listener has at most standard_capacity clients).
/// All-zero .bss like the store's: a server without the listener never
/// touches it.
var mysql_workspace_memory: [@sizeOf(Store.MysqlWorkspace)]u8 align(@alignOf(Store.MysqlWorkspace)) = @splat(0);
var mysql_session_memory: [@sizeOf([standard_capacity]Store.MysqlSessionSlot)]u8 align(@alignOf(Store.MysqlSessionSlot)) = @splat(0);
const mysql_workspace: *Store.MysqlWorkspace = @ptrCast(&mysql_workspace_memory);
const mysql_sessions: *[standard_capacity]Store.MysqlSessionSlot = @ptrCast(&mysql_session_memory);

fn configureStore(target: *Store, options: Options) void {
    if (options.protocol == .mysql or options.mysql_port != null) {
        // (a cluster's later databases join the first one's)
        if (target == store) mysql_workspace.init(mysql_sessions);
        target.bindMysqlWorkspace(mysql_workspace);
    }
    if (wall_clock.available) target.wall_clock = &wallClock;
    target.monotonic_clock = &monotonicClock;
    target.max_query_work = options.max_query_work;
    // Lazy transaction blocks: lockStore gives every lazy block with a
    // pending read its slot before a writer runs, whichever database either
    // uses (flushLazyBlocks).
    if (comptime @hasField(Store, "lazy_blocks_enabled")) target.lazy_blocks_enabled = true;
    target.prepared_limit = options.max_prepared_transactions;
    target.interrupt_poll = if (parallel) &pollWorkerExecution else &pollInterrupts;
    target.zone_provider = .{ .context = @ptrCast(&zones), .lookup = &Zones.lookup };
    target.entropy = &entropySource;
    target.sleep = &sleepMicroseconds;
    target.role_sessions = &roleSessions;
    target.database_sessions = &databaseSessions;
    target.database.setLargeObjectFiles(sql.LargeObjectFiles.native(disk.StreamFile));
    if (options.database_cluster) {
        target.prepared_check = &checkClusterPrepared;
        target.database.setDatabaseCatalog(.{ .capacity = cluster_entries_capacity + 1, .row = &databaseCatalogRow });
    } else {
        target.database.setDatabaseCatalog(.{
            .capacity = standalone_database_rows,
            .row = &standaloneDatabaseCatalogRow,
            .use_session_database_name = true,
            .session_rows = true,
        });
    }
    // pg_stat_activity and the backend signal functions see every client.
    target.database.activity_registry = activityRegistry();
}

fn readCredentialFile(path: []const u8, buffer: []u8) ![]u8 {
    const used = try host.readSmallFile(path, buffer);
    if (used == 0 or used == buffer.len) return error.InvalidVerifier;
    return buffer[0..used];
}

/// Store.role_sessions: published clients authenticated as `role`
/// (PostgreSQL's CountUserBackends), for CONNECTION LIMIT. Runs under the
/// store lock, which every role binding also holds.
fn roleSessions(target: *const Store, role: u32) usize {
    var count: usize = 0;
    for (clients) |*client| {
        if (client.state.load(.acquire) != 2) continue;
        // Shared roles: every database's sessions count.
        if (!cluster_shared and client.connection.store != target) continue;
        if (client.connection.engine_session.session_role == role) count += 1;
    }
    return count;
}

/// Store.database_sessions: published role logins in `target`'s database.
fn databaseSessions(target: *const Store) usize {
    var count: usize = 0;
    for (clients) |*client| {
        if (client.state.load(.acquire) != 2 or client.connection.store != target) continue;
        // The one being bound has no role yet.
        if (client.connection.engine_session.session_role != 0) count += 1;
    }
    return count;
}

fn clearAuthentication() void {
    catalog_passwords = false;
    fast_auth.clear();
    fast_auth = .{ .entries = &.{} };
    password_source = null;
    std.crypto.secureZero(u8, std.mem.asBytes(&catalog_verifiers));
    std.crypto.secureZero(u8, std.mem.asBytes(&catalog_credentials));
    std.crypto.secureZero(u8, std.mem.asBytes(&verifier));
    catalog_credentials = null;
    verifier = null;
}

fn loadCatalogCredentials(path: []const u8) !void {
    const prefix = "RAMSQL-SCRAM-V1\t";
    const file_limit = prefix.len + 64 + 2 + config.catalog_objects * (64 + 1 + 512 + 2);
    var region: owned_pages.Region = .{};
    try region.reserve(&memory_ledger, file_limit + 1);
    defer region.close() catch @panic("lost authentication file memory ownership");
    const buffer = region.memory.bytes[0 .. file_limit + 1];
    defer std.crypto.secureZero(u8, buffer);
    const source = try readCredentialFile(path, buffer);
    const line_end = std.mem.indexOfScalar(u8, source, '\n') orelse return error.InvalidVerifier;
    const header_end = if (line_end != 0 and source[line_end - 1] == '\r') line_end - 1 else line_end;
    const header = source[0..header_end];
    if (header.len != prefix.len + 64 or !std.mem.startsWith(u8, header, prefix)) return error.InvalidVerifier;
    var mock_key: [32]u8 = undefined;
    defer std.crypto.secureZero(u8, &mock_key);
    _ = std.fmt.hexToBytes(&mock_key, header[prefix.len..]) catch return error.InvalidVerifier;
    const entries = try scram.parseVerifierList(source[line_end + 1 ..], &catalog_verifiers);
    catalog_credentials = try scram.Credentials.init(entries, mock_key);
}

fn loadAuthentication(options: Options) !void {
    if (options.insecure_local) {
        if (options.auth_verifier_file != null) return error.InvalidServerOptions;
        return;
    }
    if (options.auth_credentials_file == null and options.auth_verifier_file == null) return error.AuthenticationRequired;
    // MySQL and TDS passwords arrive in cleartext (MySQL full
    // authentication, TDS LOGIN7): they are accepted only over TLS.
    if (passwordProtocols(options) and options.tls_certificate_file == null) return error.AuthenticationRequiresTls;
    if (options.auth_credentials_file) |path| {
        try loadCatalogCredentials(path);
        password_source = scram.Source.fromCredentials(&catalog_credentials.?);
    } else {
        var source_buffer: [513]u8 = undefined;
        defer std.crypto.secureZero(u8, &source_buffer);
        const source = try readCredentialFile(options.auth_verifier_file.?, &source_buffer);
        verifier = try scram.Verifier.parse(options.auth_user orelse "postgres", std.mem.trimEnd(u8, source, "\r\n"));
        password_source = scram.Source.fromVerifier(&verifier.?);
    }
    fast_auth = mysql.FastAuthCache.init(&fast_auth_entries);
}

fn passwordProtocols(options: Options) bool {
    return options.protocol != .postgres or options.mysql_port != null or options.mssql_port != null;
}

/// Non-loopback listeners admit remote clients: --insecure-local (trust
/// without a password) stays loopback only, and authentication (checked by
/// loadAuthentication) is required.
fn validateListen(options: Options) !void {
    if (options.authentication_timeout_ms == 0 or options.listen_addresses.len == 0) return error.InvalidServerOptions;
    if (options.insecure_local and !options.listen_addresses.loopbackOnly()) return error.InsecureListenAddresses;
}

/// Whether a listener of this protocol may accept now: a full PostgreSQL
/// pre-startup queue leaves plaintext PostgreSQL connections in the backlog.
fn listenerOpen(protocol: Protocol, now: i64) bool {
    return protocol != .postgres or tls_slots.len != 0 or overflowRoom(now);
}

/// One listener per --listen-addresses entry and protocol, the primary
/// protocol first (listeners[0] is its first address). With port 0 the
/// first address picks an ephemeral port that the protocol's other
/// addresses share. `count` covers every opened socket, also on failure.
fn openListeners(options: Options, listeners: *[listening.max_listeners]tcp.Socket, protocols: *[listening.max_listeners]Protocol, count: *usize) !void {
    const default_port: u16 = switch (options.protocol) {
        .postgres => 5432,
        .mysql => 3306,
        .mssql => 1433,
    };
    const ports = [3]?u16{ options.port orelse default_port, options.mysql_port, options.mssql_port };
    const kinds = [3]Protocol{ options.protocol, .mysql, .mssql };
    for (ports, kinds) |requested, protocol| {
        var port = requested orelse continue;
        for (options.listen_addresses.slice()) |entry| {
            const socket = tcp.listenOn(entry.address, port, .{ .ipv6_only = entry.ipv6_only }) catch |err| {
                // The IPv6 half of localhost or * on a host without IPv6.
                if (err == error.AddressUnavailable and entry.optional) {
                    listenNotice(entry.address, " is not available on this host; not listening there\n");
                    continue;
                }
                return err;
            };
            listeners[count.*] = socket;
            protocols[count.*] = protocol;
            count.* += 1;
            if (port == 0) port = try tcp.localPort(socket);
        }
    }
}

/// One stdout line per listener with its actual bound address, and a
/// warning when remote clients would send SQL without TLS.
fn announceListeners(options: Options, listeners: []const tcp.Socket, protocols: []const Protocol) !void {
    for (listeners, protocols) |listener, protocol| {
        var text: [tcp.Endpoint.max_text]u8 = undefined;
        const endpoint = try (try tcp.localEndpoint(listener)).format(&text);
        var buffer: [128]u8 = undefined;
        const line = try sig.fmt.bufPrint(&buffer, "RAMSQL {s} {s}\n", .{ @tagName(protocol), endpoint });
        try sig.io.File.stdout().writeStreamingAll(.{}, line);
    }
    if (!options.listen_addresses.loopbackOnly() and options.tls_certificate_file == null)
        sig.io.File.stderr().writeStreamingAll(.{}, "ramsql: warning: listening on non-loopback addresses without TLS " ++
            "(--tls-cert-der/--tls-key-raw); SCRAM protects passwords, but queries and results cross the network in cleartext\n") catch {};
}

fn listenNotice(address: tcp.Address, state: []const u8) void {
    var text: [tcp.Address.max_text]u8 = undefined;
    const stderr = sig.io.File.stderr();
    stderr.writeStreamingAll(.{}, "ramsql: listen address ") catch {};
    stderr.writeStreamingAll(.{}, address.format(&text) catch "?") catch {};
    stderr.writeStreamingAll(.{}, state) catch {};
}

pub fn run(requested: Options) !void {
    monitorStart();
    runServer(requested) catch |err| {
        logStopped(err);
        return err;
    };
    logStopped(null);
}

fn runServer(requested: Options) !void {
    pages.transparent_huge_pages = requested.huge_pages;
    try resetGlobals();
    selected_postgres_compat = requested.postgres_compat;
    var options = requested;
    if (options.auth_credentials_file != null and (options.auth_user != null or options.auth_verifier_file != null)) return error.InvalidServerOptions;
    bind_catalog_role = options.auth_catalog_role or options.auth_credentials_file != null;
    catalog_passwords = bind_catalog_role;
    if (bind_catalog_role and (options.insecure_local or options.memory or options.create_data or
        (options.auth_verifier_file == null and options.auth_credentials_file == null))) return error.InvalidServerOptions;
    try validateClientLimit(options);
    if (options.idle_ms == 0) return error.InvalidServerOptions;
    try validateListen(options);
    if (options.workers != 0) try validateWorkers(options);
    const plan = try storagePlan(options);
    monitor_plan = .{ .workspace_bytes = plan.workspace_bytes, .result_bytes = plan.result_bytes, .response_bytes = plan.response_bytes,
        .cursor_cells = plan.cursor_cells, .transaction_bytes = plan.transaction_bytes };
    const observed = try initializeMemory(options);
    options.workers = try chooseWorkers(options, &plan, observed);
    try validateWorkers(options);
    try ensureStartupFits(options, &plan, observed);
    if (options.max_clients > standard_capacity) {
        const worker_bytes = threadBytes(options.workers);
        const startup = try storageCharges(options, &plan, worker_bytes);
        if (try expandedClientCharge(options, &plan, startup) > observed.new_region_bytes) return error.BudgetExceeded;
    }
    if (comptime locality_available) if (options.reactor_cpu_locality) try placement.init(options.workers);
    inline_postgres = inlinePostgres(options);
    parallel = options.workers > 1;
    cluster_options = options;
    defer clearAuthentication();
    selected_work_rows=options.work_rows;selected_read_refs=plan.refs;
    var worker_grant:?resource_budget.Token=null;
    if(options.workers > 1) worker_grant=try memory_ledger.acquire(threadBytes(options.workers));
    defer if(worker_grant) |grant| memory_ledger.release(grant) catch @panic("lost worker stack grant");
    var client_memory:owned_pages.Region=.{};
    try client_memory.reserve(&memory_ledger,options.max_clients * @sizeOf(Client));
    defer client_memory.close() catch @panic("lost client metadata ownership");
    clients = try client_memory.memory.view(Client, 0, options.max_clients);
    for (clients) |*client| {
        client.socket = tcp.invalid_socket;
        client.state = .init(0); client.cancel_key = .init(0); client.cancel_request = .init(0);
        client.reactor_owner = .init(0);
    }
    admission_timeout_ns = @as(i64,@min(options.idle_ms,1000)) * 1000000;
    authentication_timeout_ns = @as(i64, options.authentication_timeout_ms) * 1000000;
    var backing:owned_pages.Region=.{};
    var shared_tables: owned_pages.Region = .{};
    try openStorageWithTables(options, &backing, &shared_tables);
    defer backing.close() catch @panic("lost database storage ownership");
    defer shared_tables.close() catch @panic("lost database table mapping");
    const publication: ?*owned_pages.ReadPublication = if (options.table_map_fd != null)
        &(try shared_tables.memory.view(owned_pages.ReadPublication, 0, 1))[0]
    else
        null;
    defer {
        mapped_table_epoch = null;
        mapped_local_plans = &.{};
        mapped_store_bytes = &.{};
        if (publication) |epoch| epoch.close();
    }
    var workspace:owned_pages.Region=.{};
    try workspace.reserve(&memory_ledger,plan.workspace_bytes);
    defer workspace.close() catch @panic("lost query workspace ownership");
    try store.database.bindWorkspaceMemory(workspace.memory.bytes, options.work_rows);
    var fact_memory: ?pages.Region = try bindFactSummaries(options, store, &admitFactSummaries);
    defer if (fact_memory) |*region| {
        store.database.unbindFactSummaries();
        fact_summary_grant.drop();
        region.close();
    };
    _ = try Raw.Result.rowBytes(options.result_rows);
    _ = try responseBytes(options.result_rows);
    selected_result_rows = options.result_rows;
    selected_result_value_bytes = plan.values.result;
    selected_reader_value_bytes = plan.values.scratch;
    selected_max_value_bytes = plan.values.max_value;
    interrupt_max_clients = options.max_clients;
    zones.directory = options.timezone_dir;
    zones.in_use = &zoneInUse;
    configureStore(store, options);
    try loadAuthentication(options);
    var tls_memory: owned_pages.Region = .{};
    defer {
        tls_slots = &.{};
        tls_credentials.close();
        tls_memory.close() catch @panic("lost TLS transport ownership");
    }
    if (options.tls_certificate_file) |certificate| {
        try tls_credentials.load(certificate, options.tls_key_file.?);
        try tls_memory.reserve(&memory_ledger, options.max_clients * @sizeOf(postgres_tls.Slot));
        tls_slots = try tls_memory.memory.view(postgres_tls.Slot, 0, options.max_clients);
    }

    var cache_region: owned_pages.Region = .{};
    defer cache_region.close() catch @panic("lost result cache memory ownership");
    if (plan.read_cache.entries != 0) try cache_region.reserve(&memory_ledger, plan.read_cache.bytes);
    defer persistence.close();
    defer if (options.database_cluster) {
        for (&cluster_slots) |*slot| slot.close();
        cluster_catalog.close();
    };
    if (options.database_cluster) try openCluster() else if (!options.memory) try openData(options);
    // Large checkpoint images are written beside the writers (bounded
    // write stalls); without a worker every rotation runs inline.
    if (options.checkpoint_stem != null and !options.database_cluster) startRotationWorker(plan.transaction_bytes) catch |err| {
        dataNotice(@errorName(err), " (no checkpoint worker; rotations stall writers for the whole image)\n");
    };
    defer stopRotationWorker();
    // Writers share one gate only with several reactors: there, durable
    // commits flush outside it in batches (group commit).
    if (options.workers > 1 and !options.database_cluster and !options.memory) {
        persistence.enableGroupCommit();
        startGroupFlusher() catch |err| dataNotice(@errorName(err), " (no group flusher; commits wait for their flush on the reactor)\n");
    }
    defer stopGroupFlusher();
    // A single database checks every configured login role at startup. In a
    // cluster each database has its own roles: a credential whose role a
    // database lacks fails there at login, like an unknown user.
    if (options.database_cluster) {} else if (catalog_credentials) |*credentials| {
        for (credentials.verifiers) |*entry| {
            if (store.database.authenticatedRole(entry.identity()) == null) return error.AuthenticationFailed;
        }
    } else if (bind_catalog_role and store.database.authenticatedRole(verifier.?.identity()) == null) return error.AuthenticationFailed;
    var read_cache: Raw.ReadResultCache = undefined;
    if (plan.read_cache.entries != 0) {
        const cache_bytes = cache_region.memory.bytes;
        try read_cache.bindMemory(&store.database, cache_bytes[plan.read_cache.small_offset..][0..plan.read_cache.small_bytes],
            plan.read_cache.entries, read_cache_key_bytes, plan.read_cache.rows);
        if (plan.read_cache.projected_entries != 0) {
            try read_cache.bindProjectedMemory(cache_bytes[0..plan.read_cache.projected_bytes],
                plan.read_cache.projected_rows, projected_cache_min_scan_rows);
        }
        store.read_result_cache = &read_cache;
    }
    defer store.read_result_cache = null;
    if (publication) |epoch| {
        mapped_local_plans = try shared_tables.memory.view(LocalProjection, owned_pages.bpf_page_bytes, options.max_clients);
        @memset(mapped_local_plans, .{});
        mapped_store_bytes = shared_tables.memory.bytes;
        epoch.publish();
        mapped_table_epoch = epoch;
    }
    if (comptime FlowRegistry != void) if (options.flow_map_fd) |fd| {
        local_flows = try FlowRegistry.open(fd);
    };
    defer if (comptime FlowRegistry != void) {
        if (local_flows) |flows| flows.close();
        local_flows = null;
    };
    try tcp.init();
    defer tcp.deinit();
    var listeners: [listening.max_listeners]tcp.Socket = @splat(tcp.invalid_socket);
    var protocols: [listening.max_listeners]Protocol = @splat(options.protocol);
    var count: usize = 0;
    defer for (listeners[0..count]) |listener| tcp.close(listener);
    try openListeners(options, &listeners, &protocols, &count);
    var primary_count: usize = 0;
    while (primary_count < count and protocols[primary_count] == options.protocol) primary_count += 1;
    interrupt_listeners = if (options.protocol == .postgres) listeners[0..primary_count] else &.{};
    defer interrupt_listeners = &.{};
    defer for (overflow_cancels) |*pending| pending.close();
    try announceListeners(options, listeners[0..count], protocols[0..count]);
    logStartup(options, listeners[0..count], protocols[0..count]);
    lifecycle.ready();
    defer for (clients) |*client| if (client.socket != tcp.invalid_socket) {
        client.close();
    };
    if (inline_postgres) return runInline(options, listeners[0]);
    if (parallel) return runParallel(options, listeners[0..count], protocols[0..count]);
    // Probe once at startup, then accept only after readiness. Queues that
    // exceed the bounded accept batch stay readable on the next poll. The
    // separate execution hook still accepts CancelRequests during long SQL.
    var listener_ready: [listening.max_listeners]bool = @splat(true);
    var last_pass: i64 = 0;
    var available_since: i64 = 0;
    while (true) {
        notePass(sig.os.clockMonotonicNs(), &last_pass, &available_since);
        const stopping = shuttingDown(sig.os.clockMonotonicNs());
        // Bound accept work so connection churn cannot monopolize the reactor.
        for (listeners[0..count], protocols[0..count], listener_ready[0..count]) |listener, protocol, ready| {
            if (ready and !stopping) try acceptConnections(listener, protocol, options.max_clients, capacity, null);
        }
        pollOverflowCancels(sig.os.clockMonotonicNs());
        monitorTick(sig.os.clockMonotonicNs());
        var sockets: [capacity + listening.max_listeners + overflow_cancels.len]tcp.Socket = @splat(tcp.invalid_socket);
        var readable: [sockets.len]bool = @splat(false);
        var writable: [sockets.len]bool = @splat(false);
        const now = sig.os.clockMonotonicNs();
        store.now_ns = now;
        var buffered = false;
        // Wake parked clients whose lock may have been released, whose timer
        // is due or that were canceled, in wait-start (FIFO) order.
        var woken: [capacity]usize = undefined;
        var woken_count: usize = 0;
        for (clients[0..options.max_clients], 0..) |*client, index| {
            if (client.socket == tcp.invalid_socket or !client.blocked) continue;
            if (options.database_cluster) client.connection.store.now_ns = now;
            if (client.protocol == .mssql and client.noteAttention()) client.connection.requestCancel();
            if (!client.connection.wakeReady()) continue;
            var position = woken_count;
            while (position != 0 and clients[woken[position - 1]].connection.waitStart() > client.connection.waitStart()) : (position -= 1) woken[position] = woken[position - 1];
            woken[position] = index;
            woken_count += 1;
        }
        for (woken[0..woken_count]) |index| {
            const client = &clients[index];
            if (client.socket == tcp.invalid_socket) continue;
            client.setBlocked(false);
            if (client.serve()) buffered = true;
        }
        for (clients[0..options.max_clients], 0..) |*client, index| {
            if (client.socket == tcp.invalid_socket) continue;
            if (stopping) {
                shutdownClient(client, now);
                if (client.socket == tcp.invalid_socket) continue;
            }
            client.pollResultStream(now);
            client.expireSessionTimeout(now);
            if (client.socket == tcp.invalid_socket) continue;
            client.noteLocalActivity(now);
            // The idle timeout does not apply while a statement waits.
            if (client.blocked) client.touched = now;
            if (idleNs(now, client.touched, available_since) >= @as(i64, options.idle_ms) * 1000000 or client.loginExpired(now, available_since)) {
                client.expireConnection();
                continue;
            }
            if (client.serve()) buffered = true;
            if (client.socket == tcp.invalid_socket) continue;
            sockets[index] = client.socket;
            readable[index] = client.wantsRead();
            writable[index] = client.wantsWrite();
        }
        // Shutting down: done once no connection is left to wait on (a
        // wait without listeners and sockets is invalid).
        if (stopping) {
            const waiting = for (sockets[0..options.max_clients]) |socket| {
                if (socket != tcp.invalid_socket) break true;
            } else false;
            if (!waiting) break;
        }
        const listener_offset = if (comptime capacity <= standard_capacity) capacity else options.max_clients;
        for (1..count) |index| {
            if (stopping) continue;
            // A full PostgreSQL pre-startup queue keeps every PostgreSQL
            // listener out of the wait (backlog backpressure, RB-22).
            if (!listenerOpen(protocols[index], now)) continue;
            sockets[listener_offset + index - 1] = listeners[index];
            readable[listener_offset + index - 1] = true;
        }
        // Poll timeout: the nearest session or parked statement deadline.
        var timeout: u32 = @min(options.idle_ms, 1000);
        const poll_now = monotonicClock();
        timeout = overflowTimeout(poll_now, timeout);
        for (clients[0..options.max_clients]) |*client| {
            if (client.socket == tcp.invalid_socket) continue;
            // pg_terminate_backend of a client this loop already passed.
            if (!client.closing and client.terminateRequested()) timeout = 0;
            if (client.sessionDeadline()) |due| timeout = deadlinePollMs(poll_now, due, timeout);
            if (!client.blocked) continue;
            if (client.connection.wakeReady()) {
                timeout = 0;
                continue;
            }
            const due = client.connection.nextDeadline() orelse continue;
            timeout = deadlinePollMs(poll_now, due, timeout);
        }
        const base_count = listener_offset + @max(count - 1, if (comptime capacity <= standard_capacity) 2 else 0);
        // Pre-startup sockets join the wait (PERF-07); a full queue keeps
        // the PostgreSQL listener out of it (backlog backpressure, RB-22).
        const poll_count = base_count + overflowWaitSet(sockets[base_count..], readable[base_count..], writable[base_count..]);
        const primary = if (stopping) tcp.invalid_socket else if (options.protocol != .postgres or tls_slots.len != 0 or overflowRoom(poll_now)) listeners[0] else tcp.invalid_socket;
        listener_ready[0] = if (poll_count == base_count and count <= 3)
            try waitServer(primary, sockets[0..poll_count], readable[0..poll_count], writable[0..poll_count], if (buffered) 0 else timeout)
        else
            try waitAcceptor(primary, sockets[0..poll_count], readable[0..poll_count], writable[0..poll_count], if (buffered) 0 else timeout);
        for (1..count) |index| listener_ready[index] = !stopping and readable[listener_offset + index - 1];
        for (clients[0..options.max_clients], 0..) |*client, index| {
            if (client.socket == tcp.invalid_socket) continue;
            if (writable[index]) {
                client.flush() catch {
                    client.close();
                    continue;
                };
            }
            if (client.socket == tcp.invalid_socket) continue;
            if (readable[index]) client.receive() catch client.close();
        }
    }
}

/// Offline backup validates/replays the existing source before publishing a copy.
pub fn bootstrapCheckpoint(options: Options) !void {
    try resetGlobals();
    if (options.checkpoint_stem == null or options.checkpoint_id == null or options.checkpoint_every != 0 or
        options.tls_certificate_file != null or options.tls_key_file != null) return error.InvalidServerOptions;
    const plan = try storagePlan(options);
    _ = try initializeMemory(options);
    var backing: owned_pages.Region = .{};
    try openStorage(options, &backing);
    defer backing.close() catch @panic("lost checkpoint storage ownership");
    var workspace: owned_pages.Region = .{};
    try workspace.reserve(&memory_ledger, plan.workspace_bytes);
    defer workspace.close() catch @panic("lost checkpoint workspace ownership");
    try store.database.bindWorkspaceMemory(workspace.memory.bytes, options.work_rows);
    _ = try persistence.initExisting(options.data, store, recovery_buffer);
    defer persistence.close();
    try persistence.bootstrapCheckpoint(options.checkpoint_stem.?, checkpointIdentity(options), recovery_buffer);
}

/// Online backup of a checkpoint database (persistence.copyCheckpoint): the
/// server may keep running. Needs only the transaction buffer, never the
/// table storage, so the host does not hold a second copy of the database.
pub fn backupCheckpoint(options: Options, target: []const u8) !@import("persistence.sig").BackupPoint {
    try resetGlobals();
    const stem = options.checkpoint_stem orelse return error.InvalidServerOptions;
    if (options.checkpoint_id == null or options.checkpoint_every != 0 or options.memory or options.create_data or
        options.database_cluster or options.tls_certificate_file != null or options.tls_key_file != null) return error.InvalidServerOptions;
    const plan = try storagePlan(options);
    _ = try initializeMemory(options);
    try recovery_region.reserve(&memory_ledger, plan.transaction_bytes);
    defer recovery_region.close() catch @panic("lost backup workspace ownership");
    return @import("persistence.sig").copyCheckpoint(stem, target, checkpointIdentity(options), recovery_region.memory.bytes[0..plan.transaction_bytes]);
}

pub fn backup(options: Options, target: []const u8) !void {
    try resetGlobals();
    if (options.checkpoint_stem != null) return error.InvalidServerOptions;
    if (options.memory or options.database_cluster or options.tls_certificate_file != null or options.tls_key_file != null) return error.InvalidServerOptions;
    _ = try initializeMemory(options);
    var backing:owned_pages.Region=.{};
    try openStorage(options,&backing);
    defer backing.close() catch @panic("lost backup storage ownership");
    var workspace:owned_pages.Region=.{};
    try workspace.reserve(&memory_ledger,(try storagePlan(options)).workspace_bytes);
    defer workspace.close() catch @panic("lost backup workspace ownership");
    try store.database.bindWorkspaceMemory(workspace.memory.bytes, options.work_rows);
    store.prepared_limit = options.max_prepared_transactions;
    _ = try persistence.initExisting(options.data, store, recovery_buffer);
    defer persistence.close();
    try @import("backup.sig").create(&persistence.file, target, recovery_buffer);
}
