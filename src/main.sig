//! RAMSQL CLI. All database and I/O storage has a fixed owner and bound.
const std = @import("std");
const ram = @import("ramsql");
const sig = @import("sig");
const server = @import("server.sig");
const monitor = @import("monitor.sig");
const lifecycle = @import("lifecycle.sig");
const threads = @import("worker_thread");
const io = sig.io;
const fmt = sig.fmt;
const process = sig.process;

/// A panic is a broken invariant: one structured `fatal` event (when the
/// server logs events), then the default report and abort.
pub const panic = std.debug.FullPanic(fatalPanic);

fn fatalPanic(message: []const u8, first_trace_address: ?usize) noreturn {
    monitor.event(.err, "fatal", .{ .reason = "invariant_breach", .message = message });
    std.debug.defaultPanic(message, first_trace_address);
}

/// ZPM worker_thread reads this: every reactor runs SQL on its own stack.
pub const worker_stack_bytes: usize = server.worker_stack_bytes;

/// Sig's std has no page size for aarch64-sb0 yet; SB0X pages are 4 KiB.
/// Hosted targets keep std's defaults (identical to declaring nothing).
pub const std_options: std.Options = if (@import("builtin").os.tag == .sb0)
    .{ .page_size_min = 4096, .page_size_max = 4096 }
else
    .{};

// All-zero backing (.bss in every build mode; `undefined` would be 0xaa
// bytes in Debug), given defaults once by initDatabase (ZPM
// mem_init.initFresh: only the non-zero parts): a `.{}` initializer would
// embed the database's default image.
var database_memory: [@sizeOf(ram.DefaultDatabase)]u8 align(@alignOf(ram.DefaultDatabase)) = @splat(0);
var result_memory: [@sizeOf(ram.DefaultDatabase.Result)]u8 align(@alignOf(ram.DefaultDatabase.Result)) = @splat(0);
const database: *ram.DefaultDatabase = @ptrCast(&database_memory);
const result: *ram.DefaultDatabase.Result = @ptrCast(&result_memory);

fn initDatabase() void {
    database.initFresh();
    result.initFresh();
}

fn write(bytes: []const u8) !void {
    try io.File.stdout().writeStreamingAll(.{}, bytes);
}

fn report(name: []const u8) void {
    io.File.stderr().writeStreamingAll(.{}, "error: ") catch {};
    io.File.stderr().writeStreamingAll(.{}, name) catch {};
    io.File.stderr().writeStreamingAll(.{}, "\n") catch {};
}

/// A byte count with an optional unit, as PostgreSQL's memory settings
/// read them: kB, MB, GB, TB (or KiB, MiB, GiB, TiB, K, M, G, T) are powers
/// of 1024, case-insensitive, with no space before the unit ("4GiB", "512MB").
fn byteSize(comptime T: type, value: []const u8) !T {
    var digits: usize = 0;
    while (digits < value.len and value[digits] >= '0' and value[digits] <= '9') digits += 1;
    if (digits == 0) return error.InvalidCharacter;
    const amount = try fmt.parseInt(T, value[0..digits], 10);
    const unit = value[digits..];
    const shift: u6 = if (unit.len == 0 or eqlUnit(unit, "b")) 0 else if (eqlUnit(unit, "k") or eqlUnit(unit, "kb") or eqlUnit(unit, "kib")) 10
        else if (eqlUnit(unit, "m") or eqlUnit(unit, "mb") or eqlUnit(unit, "mib")) 20
        else if (eqlUnit(unit, "g") or eqlUnit(unit, "gb") or eqlUnit(unit, "gib")) 30
        else if (eqlUnit(unit, "t") or eqlUnit(unit, "tb") or eqlUnit(unit, "tib")) 40
        else return error.InvalidCharacter;
    const scaled = @shlWithOverflow(@as(u64, amount), shift);
    if (scaled[1] != 0 or scaled[0] > std.math.maxInt(T)) return error.Overflow;
    return @intCast(scaled[0]);
}

fn eqlUnit(unit: []const u8, comptime lower: []const u8) bool {
    if (unit.len != lower.len) return false;
    for (unit, lower) |a, b| if (std.ascii.toLower(a) != b) return false;
    return true;
}

fn number(value: anytype) !void {
    var buf: [32]u8 = undefined;
    try write(try fmt.bufPrint(&buf, "{d}", .{value}));
}

fn text(bytes: []const u8) !void {
    var start: usize = 0;
    for (bytes, 0..) |c, i| {
        const escaped: ?[]const u8 = switch (c) {
            '\t' => "\\t",
            '\r' => "\\r",
            '\n' => "\\n",
            '\\' => "\\\\",
            else => null,
        };
        if (escaped) |replacement| {
            try write(bytes[start..i]);
            try write(replacement);
            start = i + 1;
        }
    }
    try write(bytes[start..]);
}

fn execute(statement: []const u8) !void {
    try database.execute(statement, result);
    if (result.column_count == 0) {
        try write("OK ");
        try number(result.affected_rows);
        try write("\n");
        return;
    }
    for (0..result.column_count) |i| {
        if (i != 0) try write("\t");
        try write(result.column_names[i].slice());
    }
    try write("\n");
    for (0..result.row_count) |row| {
        for (result.row(row)[0..result.column_count], 0..) |*cell, i| {
            if (i != 0) try write("\t");
            switch (cell.*) {
                .null_value => try write("NULL"),
                .integer => |value| try number(value),
                .boolean => |value| try write(if (value) "TRUE" else "FALSE"),
                .text => |*value| try text(value.slice()),
                // NUMERIC, REAL/DOUBLE, temporal and JSONB: the SQL output function.
                else => {
                    var buffer: [ram.DefaultDatabase.Io.format_bytes]u8 = undefined;
                    try text(try ram.DefaultDatabase.Io.format(cell, false, &database.session, &buffer));
                },
            }
        }
        try write("\n");
    }
}

fn blank(line: []const u8) bool {
    for (line) |c| if (c != ' ' and c != '\r' and c != '\t') return false;
    return true;
}

fn stdin() !bool {
    initDatabase();
    var reader = io.File.stdin().reader(.{}, &.{});
    var input: [512]u8 = undefined;
    var line: [4096]u8 = undefined;
    var len: usize = 0;
    var overflow = false;
    var failed = false;
    while (true) {
        const count = try reader.interface.readSliceShort(&input);
        if (count == 0) break;
        for (input[0..count]) |c| {
            if (c == '\n') {
                if (overflow) {
                    report("StatementTooLong");
                    failed = true;
                } else if (!blank(line[0..len])) {
                    execute(line[0..len]) catch |err| {
                        report(@errorName(err));
                        failed = true;
                    };
                }
                len = 0;
                overflow = false;
            } else if (!overflow) {
                if (len == line.len) overflow = true else {
                    line[len] = c;
                    len += 1;
                }
            }
        }
    }
    if (overflow) {
        report("StatementTooLong");
        failed = true;
    } else if (!blank(line[0..len])) {
        execute(line[0..len]) catch |err| {
            report(@errorName(err));
            failed = true;
        };
    }
    return failed;
}

fn demo() !void {
    initDatabase();
    try execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name TEXT NOT NULL, active BOOLEAN)");
    try execute("INSERT INTO projects VALUES (1, 'ramsql', TRUE)");
    try execute("INSERT INTO projects VALUES (2, 'sig', TRUE)");
    try execute("SELECT id, name FROM projects WHERE active = TRUE ORDER BY id");
}

fn same(a: []const u8, b: []const u8) bool {
    if (a.len != b.len) return false;
    for (a, b) |x, y| if (x != y) return false;
    return true;
}

/// Per-slot lists (--table-rows, --table-versions, --table-integral-words)
/// live here for the process; Options holds slices of them.
var budget_lists: [3][server.table_capacity]usize = undefined;

/// Decoded arguments (Windows decodes the command line into it). A Windows
/// command line holds up to 32,767 UTF-16 units, three UTF-8 bytes each at
/// most; per-slot lists for 4,096 tables need more than 8 KiB.
var args_buf: [3 * 32768]u8 = undefined;

/// One value per table slot. Per-slot storage needs every slot; with table
/// banks a shorter list sizes the first tables only.
fn budgets(source: []const u8, which: usize) ![]const usize {
    const values = &budget_lists[which];
    var start: usize = 0; var used: usize = 0;
    for (0..source.len+1) |position| {
        if (position != source.len and source[position] != ',') continue;
        if (used == values.len) return error.InvalidServerOptions;
        values[used] = try fmt.parseInt(usize,std.mem.trim(u8,source[start..position]," "),10);
        used+=1; start=position+1;
    }
    if (used != values.len and (!server.table_banks or used == 0)) return error.InvalidServerOptions;
    return values[0..used];
}

/// Service lifecycle options of serve mode (OPERATIONS.md "Service lifecycle").
const Lifecycle = struct { pid_file: ?[]const u8 = null, service: bool = false, service_log: ?[]const u8 = null };
var pid_file_buffer: [4096]u8 = undefined;
var service_log_buffer: [4096]u8 = undefined;
var health_user_buffer: [64]u8 = undefined;

/// Serve until a shutdown request (SIGTERM/SIGINT, a console event or a
/// service stop) has ended every session, then exit 0.
fn serve(options: server.Options, life: Lifecycle) !void {
    try lifecycle.install(life.service);
    if (life.pid_file) |path| try lifecycle.createPidFile(path);
    defer lifecycle.removePidFile();
    try server.run(options);
    lifecycle.stopped();
}

/// `ramsql --service ...` under the Windows Service Control Manager: the
/// body runs on the service thread (on a sized worker when rows need it).
const ServiceRun = struct {
    options: server.Options = .{},
    life: Lifecycle = .{},
    failed: bool = false,

    fn entry(raw: ?*anyopaque) void {
        const self: *ServiceRun = @ptrCast(@alignCast(raw.?));
        serve(self.options, self.life) catch |err| {
            report(@errorName(err));
            self.failed = true;
        };
    }
};
var service_run: ServiceRun = .{};

fn serviceBody() u8 {
    // A service has no console: standard output and error go to the
    // --service-log file (appended), or nowhere.
    lifecycle.redirectStandardStreams(service_run.life.service_log) catch {};
    if (worker_stack_bytes > main_stack_bytes and threads.available) {
        var thread: threads.Thread = .{};
        thread.start(&ServiceRun.entry, &service_run) catch return 1;
        thread.join() catch return 1;
    } else ServiceRun.entry(&service_run);
    return if (service_run.failed) 1 else 0;
}

/// `ramsql --health [--host H] [--port N] [--timeout-ms N] [--user U]`:
/// exits 0 when a PostgreSQL listener answers a startup message, 1 when it
/// is unreachable, does not answer in time, or is shutting down.
fn health(args: anytype) !u8 {
    var options: lifecycle.HealthOptions = .{};
    while (try args.next()) |arg| {
        // Decide by the name before reading the value: the iterator may
        // decode the value over the name's bytes.
        const option: enum { host, port, timeout_ms, user } = if (same(arg, "--host")) .host else if (same(arg, "--port")) .port
            else if (same(arg, "--timeout-ms")) .timeout_ms else if (same(arg, "--user")) .user else return error.UnknownArgument;
        const value = try args.next() orelse return error.UnknownArgument;
        switch (option) {
            .host => options.address = lifecycle.parseAddress(value) orelse return error.InvalidServerOptions,
            .port => options.port = try fmt.parseInt(u16, value, 10),
            .timeout_ms => {
                options.timeout_ms = try fmt.parseInt(u32, value, 10);
                if (options.timeout_ms == 0) return error.InvalidServerOptions;
            },
            .user => {
                if (value.len == 0 or value.len > health_user_buffer.len) return error.InvalidServerOptions;
                @memcpy(health_user_buffer[0..value.len], value);
                options.user = health_user_buffer[0..value.len];
            },
        }
    }
    var detail: [64]u8 = undefined;
    const outcome = lifecycle.probe(options, &detail);
    const reason = detail[0 .. std.mem.indexOfScalar(u8, &detail, 0) orelse detail.len];
    var line: [192]u8 = undefined;
    const a = options.address;
    try write(try fmt.bufPrint(&line, "{d}.{d}.{d}.{d}:{d} - {s}{s}{s}{s}\n", .{
        a[0], a[1], a[2], a[3], options.port,
        switch (outcome) { .accepting => "accepting connections", .rejecting => "rejecting connections", .no_response => "no response" },
        if (reason.len != 0) " (" else "", reason, if (reason.len != 0) ")" else "",
    }));
    return if (outcome == .accepting) 0 else 1;
}

fn run(init: std.process.Init.Minimal) !u8 {
    var args = process.Argv_Iterator.init(init.args.vector, &args_buf);
    _ = try args.next();
    if (@import("builtin").os.tag == .linux) {
        if (std.process.Environ.getPosix(init.environ, "NOTIFY_SOCKET")) |path| lifecycle.setNotifySocket(path);
    }
    return runArguments(&args);
}

/// The command line after the program name. `args.next()` yields
/// `?[:0]const u8` (hosted argv, or the SB0 argument block of
/// platform/sb0_entry.sig).
pub fn runArguments(args: anytype) !u8 {
    var pending_arg = try args.next();
    if (pending_arg) |arg| if (same(arg, "--health")) return health(args);
    var life: Lifecycle = .{};
    var options: server.Options = .{};
    var data_buffer: [4096]u8 = undefined;
    var checkpoint_buffer: [4096]u8 = undefined;
    var checkpoint_bootstrap = false;
    var checkpoint_keep_set = false;
    var checkpoint_inline_set = false;
    var verifier_buffer: [4096]u8 = undefined;
    var credentials_buffer: [4096]u8 = undefined;
    var tls_certificate_buffer: [4096]u8 = undefined;
    var tls_key_buffer: [4096]u8 = undefined;
    var user_buffer: [64]u8 = undefined;
    var backup_buffer: [4096]u8 = undefined;
    var timezone_buffer: [4096]u8 = undefined;
    var backup_target: ?[]const u8 = null;
    var data_set = false;
    var mode: enum { serve, demo, input, help, version, capabilities, machine_capacity } = .serve;
    var explicit_mode = false;
    var has_server_options = false;
    var work_rows_set = false;
    var auto_capacity = false;
    var explicit: server.AutoExplicit = .{};
    while (true) {
        const arg = (if (pending_arg) |first| first else try args.next()) orelse break;
        pending_arg = null;
        // --log-level, --log-format, --stats-interval (monitor.sig).
        if (try monitor.parseOption(arg, args)) {
            has_server_options = true;
            continue;
        }
        if (same(arg, "--serve") or same(arg, "--demo") or same(arg, "--stdin") or same(arg, "--help") or same(arg, "--version") or same(arg, "--capabilities") or same(arg,"--machine-capacity")) {
            if (explicit_mode) return error.UnknownArgument;
            explicit_mode = true;
            mode = if (same(arg, "--serve")) .serve else if (same(arg, "--demo")) .demo else if (same(arg, "--stdin")) .input else if (same(arg, "--help")) .help else if (same(arg, "--capabilities")) .capabilities else if(same(arg,"--machine-capacity")) .machine_capacity else .version;
        } else if (same(arg, "--memory")) {
            if (data_set or options.create_data) return error.InvalidServerOptions;
            options.memory = true;
            has_server_options = true;
        } else if (same(arg, "--create-data")) {
            if (options.memory) return error.InvalidServerOptions;
            options.create_data = true;
            has_server_options = true;
        } else if (same(arg, "--bootstrap-checkpoint")) {
            if (checkpoint_bootstrap) return error.InvalidServerOptions;
            checkpoint_bootstrap = true;
            has_server_options = true;
        } else if (same(arg, "--database-cluster")) {
            options.database_cluster = true;
            has_server_options = true;
        } else if (same(arg, "--auth-catalog-role")) {
            options.auth_catalog_role = true;
            has_server_options = true;
        } else if (same(arg, "--no-huge-pages")) {
            options.huge_pages = false;
            has_server_options = true;
        } else if (same(arg, "--reactor-stats")) {
            options.reactor_stats = true;
            has_server_options = true;
        } else if (same(arg, "--storage-stats")) {
            options.storage_stats = true;
            has_server_options = true;
        } else if (same(arg, "--reactor-cpu-locality")) {
            options.reactor_cpu_locality = true;
            has_server_options = true;
        } else if (same(arg, "--reactor-idle-priority")) {
            options.reactor_idle_priority = true;
            has_server_options = true;
        } else if (same(arg, "--experimental-table-map-fd")) {
            if (options.table_map_fd != null) return error.InvalidServerOptions;
            const value = try args.next() orelse return error.InvalidServerOptions;
            options.table_map_fd = try fmt.parseInt(i32, value, 10);
            has_server_options = true;
        } else if (same(arg, "--experimental-table-map-row-bytes")) {
            if (options.table_map_row_bytes != null) return error.InvalidServerOptions;
            const value = try args.next() orelse return error.InvalidServerOptions;
            options.table_map_row_bytes = try fmt.parseInt(usize, value, 10);
            has_server_options = true;
        } else if (same(arg, "--experimental-flow-map-fd")) {
            if (options.flow_map_fd != null) return error.InvalidServerOptions;
            const value = try args.next() orelse return error.InvalidServerOptions;
            options.flow_map_fd = try fmt.parseInt(i32, value, 10);
            has_server_options = true;
        } else if (same(arg, "--insecure-local")) {
            options.insecure_local = true;
            has_server_options = true;
        } else if (same(arg, "--typed-bank-memory-profile")) {
            options.typed_bank_memory_profile = true;
            has_server_options = true;
        } else if (same(arg, "--mixed-version-banks")) {
            options.mixed_version_banks = true;
            has_server_options = true;
        } else if (same(arg, "--packed-hash-load-75")) {
            options.packed_hash_load_75 = true;
            has_server_options = true;
        } else if (same(arg, "--service")) {
            if (life.service) return error.InvalidServerOptions;
            life.service = true;
            has_server_options = true;
        } else if (same(arg, "--pid-file") or same(arg, "--service-log")) {
            const pid = same(arg, "--pid-file");
            const value = try args.next() orelse return error.UnknownArgument;
            const slot = if (pid) &life.pid_file else &life.service_log;
            const buffer = if (pid) &pid_file_buffer else &service_log_buffer;
            if (slot.* != null or value.len == 0 or value.len > buffer.len) return error.InvalidServerOptions;
            @memcpy(buffer[0..value.len], value);
            slot.* = buffer[0..value.len];
            has_server_options = true;
        } else {
            const option: enum { listen_addresses, authentication_timeout_ms, row_storage, fact_summaries, capacity, postgres_compat, reactor_spin_us, protocol, port, mysql_port, mssql_port, max_clients, workers, idle_ms, max_query_work, max_prepared_transactions, storage_rows, storage_versions, large_object_pages, work_rows, result_rows, tx_writes, transaction_bytes, bulk_write_sets, cursor_rows, read_cache_bytes, table_rows, table_versions, table_integral_words, table_memory, schema_memory, initial_rows, query_refs, data, verifier_file, credentials_file, tls_certificate, tls_key, auth_user, backup_to, timezone_dir, memory_budget, os_headroom, checkpoint_stem, checkpoint_id, checkpoint_every, checkpoint_keep, checkpoint_inline_rows, value_heap_bytes, value_scratch_bytes, max_value_bytes } =
                if (same(arg, "--listen-addresses")) .listen_addresses else if (same(arg, "--authentication-timeout-ms")) .authentication_timeout_ms else if (same(arg, "--row-storage")) .row_storage else if (same(arg, "--fact-summaries")) .fact_summaries else if (same(arg, "--capacity")) .capacity else if (same(arg, "--postgres-compat")) .postgres_compat else if (same(arg, "--reactor-spin-us")) .reactor_spin_us else if (same(arg, "--value-heap-bytes")) .value_heap_bytes else if (same(arg, "--value-scratch-bytes")) .value_scratch_bytes else if (same(arg, "--max-value-bytes")) .max_value_bytes else if (same(arg, "--checkpoint-stem")) .checkpoint_stem else if (same(arg, "--checkpoint-id")) .checkpoint_id else if (same(arg, "--checkpoint-every")) .checkpoint_every else if (same(arg, "--checkpoint-keep")) .checkpoint_keep else if (same(arg, "--checkpoint-inline-rows")) .checkpoint_inline_rows else if(same(arg,"--memory-budget")) .memory_budget else if(same(arg,"--os-headroom")) .os_headroom else if (same(arg, "--workers")) .workers else if (same(arg, "--table-rows")) .table_rows else if (same(arg, "--table-versions")) .table_versions else if (same(arg, "--table-integral-words")) .table_integral_words else if (same(arg, "--table-memory")) .table_memory else if (same(arg, "--schema-memory")) .schema_memory else if (same(arg, "--initial-rows")) .initial_rows else if (same(arg, "--query-refs")) .query_refs else if (same(arg, "--work-rows")) .work_rows else if (same(arg, "--tx-writes")) .tx_writes else if (same(arg, "--transaction-bytes")) .transaction_bytes else if (same(arg, "--bulk-write-sets")) .bulk_write_sets else if (same(arg, "--cursor-rows")) .cursor_rows else if (same(arg, "--result-rows")) .result_rows else if (same(arg, "--read-cache-bytes")) .read_cache_bytes else if (same(arg, "--rows")) .storage_rows else if (same(arg, "--versions")) .storage_versions else if (same(arg, "--large-object-pages")) .large_object_pages else if (same(arg, "--protocol")) .protocol else if (same(arg, "--port")) .port else if (same(arg, "--mysql-port")) .mysql_port else if (same(arg, "--mssql-port")) .mssql_port else if (same(arg, "--max-clients")) .max_clients else if (same(arg, "--max-query-work")) .max_query_work else if (same(arg, "--max-prepared-transactions")) .max_prepared_transactions else if (same(arg, "--idle-ms")) .idle_ms else if (same(arg, "--data")) .data else if (same(arg, "--auth-verifier-file")) .verifier_file else if (same(arg, "--auth-credentials-file")) .credentials_file else if (same(arg, "--tls-cert-der")) .tls_certificate else if (same(arg, "--tls-key-raw")) .tls_key else if (same(arg, "--auth-user")) .auth_user else if (same(arg, "--backup-to")) .backup_to else if (same(arg, "--timezone-dir")) .timezone_dir else return error.UnknownArgument;
            const value = try args.next() orelse return error.UnknownArgument;
            has_server_options = true;
            switch (option) {
                .row_storage => options.row_storage = if (same(value, "typed")) .typed else if (same(value, "dense")) .dense else return error.InvalidServerOptions,
                .fact_summaries => options.fact_summaries = try fmt.parseInt(usize, value, 10),
                .capacity => auto_capacity = if (same(value, "auto")) true else if (same(value, "manual")) false else return error.InvalidServerOptions,
                .postgres_compat => options.postgres_compat = if (same(value, "16")) .pg16 else if (same(value, "18")) .pg18 else return error.InvalidServerOptions,
                .checkpoint_stem => {
                    if (options.checkpoint_stem != null or value.len == 0 or value.len > checkpoint_buffer.len)
                        return error.InvalidServerOptions;
                    @memcpy(checkpoint_buffer[0..value.len], value);
                    options.checkpoint_stem = checkpoint_buffer[0..value.len];
                },
                .checkpoint_id => {
                    if (options.checkpoint_id != null or value.len != 32) return error.InvalidServerOptions;
                    var identity: [16]u8 = undefined;
                    _ = std.fmt.hexToBytes(&identity, value) catch return error.InvalidServerOptions;
                    options.checkpoint_id = identity;
                },
                .checkpoint_every => {
                    if (options.checkpoint_every != 0) return error.InvalidServerOptions;
                    options.checkpoint_every = try fmt.parseInt(u64, value, 10);
                    if (options.checkpoint_every == 0) return error.InvalidServerOptions;
                },
                .checkpoint_inline_rows => {
                    if (checkpoint_inline_set) return error.InvalidServerOptions;
                    checkpoint_inline_set = true;
                    options.checkpoint_inline_rows = try fmt.parseInt(u64, value, 10);
                },
                .checkpoint_keep => {
                    if (checkpoint_keep_set) return error.InvalidServerOptions;
                    checkpoint_keep_set = true;
                    options.checkpoint_keep = try fmt.parseInt(usize, value, 10);
                    if (options.checkpoint_keep > server.max_checkpoint_keep) return error.InvalidServerOptions;
                },
                .backup_to => {
                    if (value.len == 0 or value.len > backup_buffer.len or backup_target != null) return error.InvalidServerOptions;
                    @memcpy(backup_buffer[0..value.len], value);
                    backup_target = backup_buffer[0..value.len];
                },
                .data => {
                    if (options.memory or value.len == 0 or value.len > data_buffer.len) return error.InvalidServerOptions;
                    @memcpy(data_buffer[0..value.len], value);
                    options.data = data_buffer[0..value.len];
                    data_set = true;
                },
                .verifier_file => {
                    if (value.len == 0 or value.len > verifier_buffer.len) return error.InvalidServerOptions;
                    @memcpy(verifier_buffer[0..value.len], value);
                    options.auth_verifier_file = verifier_buffer[0..value.len];
                },
                .credentials_file => {
                    if (value.len == 0 or value.len > credentials_buffer.len) return error.InvalidServerOptions;
                    @memcpy(credentials_buffer[0..value.len], value);
                    options.auth_credentials_file = credentials_buffer[0..value.len];
                },
                .tls_certificate, .tls_key => {
                    const path = if (option == .tls_certificate) &options.tls_certificate_file else &options.tls_key_file;
                    const buffer = if (option == .tls_certificate) &tls_certificate_buffer else &tls_key_buffer;
                    if (path.* != null or value.len == 0 or value.len > buffer.len) return error.InvalidServerOptions;
                    @memcpy(buffer[0..value.len], value);
                    path.* = buffer[0..value.len];
                },
                .timezone_dir => {
                    if (value.len == 0 or value.len > timezone_buffer.len) return error.InvalidServerOptions;
                    @memcpy(timezone_buffer[0..value.len], value);
                    options.timezone_dir = timezone_buffer[0..value.len];
                },
                .auth_user => {
                    if (value.len == 0 or value.len > user_buffer.len) return error.InvalidServerOptions;
                    @memcpy(user_buffer[0..value.len], value);
                    options.auth_user = user_buffer[0..value.len];
                },
                .protocol => options.protocol = if (same(value, "postgres")) .postgres else if (same(value, "mysql")) .mysql else if (same(value, "mssql")) .mssql else return error.UnknownArgument,
                .port => options.port = try fmt.parseInt(u16, value, 10),
                .mysql_port => options.mysql_port = try fmt.parseInt(u16, value, 10),
                .mssql_port => options.mssql_port = try fmt.parseInt(u16, value, 10),
                .max_clients => {
                    options.max_clients = try fmt.parseInt(usize, value, 10);
                    explicit.max_clients = true;
                },
                .workers => {
                    if (same(value, "auto")) {
                        options.workers = 0;
                    } else {
                        options.workers = try fmt.parseInt(usize, value, 10);
                        if (options.workers == 0) return error.InvalidServerOptions;
                    }
                },
                .memory_budget => {const amount=try byteSize(u64,value);if(amount==0) return error.InvalidServerOptions;options.memory_budget=amount;},
                .os_headroom => options.os_headroom = try byteSize(u64,value),
                .storage_rows => {
                    options.storage_rows = try fmt.parseInt(usize, value, 10);
                    explicit.rows = true;
                },
                .large_object_pages => options.large_object_pages = try fmt.parseInt(usize, value, 10),
                .storage_versions => options.storage_versions = try fmt.parseInt(usize, value, 10),
                .table_rows => {
                    options.table_rows = try budgets(value, 0);
                    explicit.rows = true;
                },
                .table_versions => options.table_versions = try budgets(value, 1),
                .table_integral_words => options.table_integral_words = try budgets(value, 2),
                .table_memory => options.table_memory = try byteSize(usize, value),
                .schema_memory => options.schema_memory = try byteSize(usize, value),
                .initial_rows => {
                    options.initial_rows = try fmt.parseInt(usize, value, 10);
                    if (options.initial_rows.? == 0) return error.InvalidServerOptions;
                },
                .query_refs => options.query_refs = try fmt.parseInt(usize, value, 10),
                .work_rows => {
                    options.work_rows = try fmt.parseInt(usize, value, 10);
                    work_rows_set = true;
                    explicit.work_rows = true;
                },
                .tx_writes => options.tx_writes = try fmt.parseInt(usize, value, 10),
                .transaction_bytes => options.transaction_bytes = try byteSize(usize, value),
                .value_heap_bytes => options.value_heap_bytes = try byteSize(usize, value),
                .value_scratch_bytes => options.value_scratch_bytes = try byteSize(usize, value),
                .max_value_bytes => options.max_value_bytes = try byteSize(usize, value),
                .bulk_write_sets => options.bulk_write_sets = try fmt.parseInt(usize, value, 10),
                .cursor_rows => options.cursor_rows = try fmt.parseInt(usize, value, 10),
                .result_rows => options.result_rows = try fmt.parseInt(usize, value, 10),
                .read_cache_bytes => options.read_cache_bytes = try byteSize(usize, value),
                .max_query_work => options.max_query_work = try fmt.parseInt(u64, value, 10),
                .max_prepared_transactions => options.max_prepared_transactions = try fmt.parseInt(usize, value, 10),
                .idle_ms => options.idle_ms = try fmt.parseInt(u32, value, 10),
                .listen_addresses => options.listen_addresses = server.listening.parse(value) catch return error.InvalidServerOptions,
                .authentication_timeout_ms => {
                    options.authentication_timeout_ms = try fmt.parseInt(u32, value, 10);
                    if (options.authentication_timeout_ms == 0) return error.InvalidServerOptions;
                },
                .reactor_spin_us => {
                    options.reactor_spin_us = try fmt.parseInt(u32, value, 10);
                    if (options.reactor_spin_us > server.max_reactor_spin_us) return error.InvalidServerOptions;
                },
            }
        }
    }
    if (has_server_options and mode != .serve and mode != .capabilities and mode != .machine_capacity) return error.UnknownArgument;
    // The query workspace follows the largest table (capacity lane, LIM-13):
    // a table it cannot hold cannot be fully sorted, grouped, deduplicated,
    // windowed or materialized. --work-rows still sets it explicitly.
    if (auto_capacity) {
        if (mode != .serve and mode != .capabilities and mode != .machine_capacity) return error.UnknownArgument;
        const chosen = try server.applyAutoCapacity(&options, explicit);
        if (mode == .serve) {
            var line: [384]u8 = undefined;
            io.File.stderr().writeStreamingAll(.{}, try fmt.bufPrint(&line, "ramsql: capacity auto: {d} rows per table, {d} work rows, {d} clients, {d} workers, {d} MiB value heap; peak {d}.{d:0>2} of {d}.{d:0>2} GiB granted\n", .{ chosen.rows, chosen.work_rows, chosen.clients, chosen.workers, chosen.value_heap >> 20,server.gib(chosen.charge) / 100, server.gib(chosen.charge) % 100, server.gib(chosen.grant) / 100, server.gib(chosen.grant) % 100 })) catch {};
        }
    } else if (!work_rows_set) {
        var largest = options.storage_rows;
        if (options.table_rows) |values| {
            largest = 0;
            for (values) |rows| largest = @max(largest, rows);
        }
        options.work_rows = @max(options.work_rows, @min(largest, server.default_ceiling));
    }
    if (options.database_cluster and mode != .serve) return error.InvalidServerOptions;
    if (options.table_map_fd != null and (mode != .serve or checkpoint_bootstrap or backup_target != null))
        return error.InvalidServerOptions;
    if (options.flow_map_fd != null and options.table_map_fd == null) return error.InvalidServerOptions;
    if (options.table_map_row_bytes != null and options.table_map_fd == null and mode == .serve) return error.InvalidServerOptions;
    if (checkpoint_bootstrap) {
        if (mode != .serve or !data_set or backup_target != null) return error.InvalidServerOptions;
        try server.bootstrapCheckpoint(options);
        try write("RAMSQL checkpoint bootstrap complete\n");
        return 0;
    }
    if (data_set and options.checkpoint_stem != null) return error.InvalidServerOptions;
    // Lifecycle options belong to a server that runs until it is stopped.
    if ((life.service or life.pid_file != null or life.service_log != null) and (mode != .serve or backup_target != null))
        return error.InvalidServerOptions;
    if (life.service_log != null and !life.service) return error.InvalidServerOptions;
    if ((checkpoint_keep_set or checkpoint_inline_set) and options.checkpoint_stem == null) return error.InvalidServerOptions;
    if (backup_target) |target| {
        if (mode != .serve or options.memory or options.create_data or options.database_cluster or options.read_cache_bytes != 0) return error.InvalidServerOptions;
        if (options.checkpoint_stem != null) {
            if (checkpoint_keep_set or checkpoint_inline_set) return error.InvalidServerOptions;
            const point = try server.backupCheckpoint(options, target);
            var line: [160]u8 = undefined;
            try write(try std.fmt.bufPrint(&line, "RAMSQL online backup complete (generation {d}, sequence {d})\n", .{ point.generation, point.sequence }));
            return 0;
        }
        try server.backup(options, target);
        try write("RAMSQL backup complete\n");
        return 0;
    }
    switch (mode) {
        .help => try write("RamSQL (PostgreSQL 18.7 protocol)\nUsage: ramsql [--serve|--health|--demo|--stdin|--version|--capabilities|--machine-capacity|--help]\nServer: --protocol postgres|mysql|mssql --port N --mysql-port N --mssql-port N\n        --postgres-compat 16|18 (tooling profile; default 18)\n        --max-clients N --workers auto|N (automatic PostgreSQL read workers by default) --idle-ms N --max-query-work N (0: unlimited); default PostgreSQL:5432 on 127.0.0.1\n        --listen-addresses LIST (PostgreSQL, MySQL and TDS listeners: comma list of IPv4/IPv6 addresses, localhost, or * for every IPv4 and IPv6 address;\n         default 127.0.0.1; non-loopback addresses require authentication and warn without TLS)\n        --authentication-timeout-ms N (close a connection that has not logged in N ms after it was admitted; default 10000)\n        --reactor-spin-us N (spin-before-sleep bound after socket traffic, default 200, 0: always sleep)\n        --reactor-idle-priority (Linux, --workers 2 or more: reactor threads run SCHED_IDLE so a local client they\n         answer is woken on the same CPU; any normal-priority work on that CPU runs first; for dedicated hosts)\n        --reactor-stats (one JSON line of socket/request counters per reactor when it becomes idle)\n        --storage-stats (one JSON line of table and schema memory in use whenever a reactor becomes idle)\n        --log-level error|warning|info|debug (default info) --log-format text|json (structured events on stderr)\n        --stats-interval SECONDS (a stats event with the ramsql_stat_server counters every SECONDS; 0: off, the default)\n        --no-huge-pages (Linux: keep the store on 4 KiB pages instead of transparent huge pages)\nMachine: --machine-capacity (JSON native resources and byte plan; opens no database/listeners)\n         --capacity auto (size rows, work rows, clients, workers and the value heap from this machine; explicit options win)\n         --memory-budget SIZE --os-headroom SIZE (bytes, or with kB/MB/GB/TB = 1024-based units, e.g. 4GiB; also apply to server region admission)\nRead cache: --read-cache-bytes BYTES (opt-in for parallel PostgreSQL autocommit read results)\nInspect: --capabilities (JSON; accepts runtime capacity options; opens no files/listeners)\nCapacity: --rows N --versions N --work-rows N --result-rows N (--work-rows defaults to the largest table's rows)\n          --tx-writes N --bulk-write-sets N --transaction-bytes BYTES (largest transaction; defaults follow --versions)\n          --cursor-rows N (shared cursor pool, in rows of 48 cells: narrower cursors hold more rows, wider ones fewer; default 2 x --result-rows)\n          --fact-summaries N (exact fact-table summaries built on first use; default and ceiling = -Dfact-summaries)\n          --value-heap-bytes BYTES --value-scratch-bytes BYTES --max-value-bytes BYTES (values longer than -Dtext-bytes; a 0 heap keeps them at -Dtext-bytes)\n          --large-object-pages N (opt-in sparse PostgreSQL page capacity)\n          --table-memory SIZE --schema-memory SIZE (table banks: each database region for table storage and for definitions)\n          --initial-rows N (table banks: rows a new table starts with; it doubles as it grows, up to --rows)\n          --table-rows n,n,... --table-versions n,n,... (one budget per table slot; table banks: the planned tables, sizing --table-memory and the largest --rows)\n          --row-storage typed|dense (typed: rows sized by each table's schema, charged at CREATE TABLE; default where available)\n          --table-integral-words n,n,... (experimental build, 0 selects dense storage)\n          --mixed-version-banks (typed rows with mixed scalars, text and binary values)\n          --typed-bank-memory-profile [--query-refs N] (typed slots omit optional scan/hash regions)\n          --packed-hash-load-75 (opt-in for typed-bank row and key hashes)\nPrepared transactions: --max-prepared-transactions N (PostgreSQL durable mode; default 0)\nStorage: --data WAL_PATH (default ramsql.wal; must exist) | --memory\n         --create-data (first start: create a missing WAL; without it a missing WAL fails startup)\n         --database-cluster (durable PostgreSQL, four databases with shared roles)\nBackup: --data EXISTING_WAL --backup-to NEW_PATH (offline)\n        --checkpoint-stem STEM --checkpoint-id HEX32 --backup-to NEW_STEM (online: the server may keep running)\nCheckpoint: --data EXISTING_WAL --bootstrap-checkpoint --checkpoint-stem STEM --checkpoint-id HEX32\n            --checkpoint-stem STEM --checkpoint-id HEX32 [--checkpoint-every COMMITS] [--checkpoint-keep N] [--checkpoint-inline-rows N]\n            (CHECKPOINT publishes a generation; superseded ones are removed, keeping N, default 2, 0: all;\n             images above N row slots, default 4096, 0: all, are written beside the writers)\nAuth: --auth-user USER --auth-verifier-file PATH (PostgreSQL SCRAM verifier)\n      --auth-catalog-role binds USER to an eligible role in an existing durable database\n      --auth-credentials-file PATH authenticates multiple catalog roles in an existing durable database\nTLS: --tls-cert-der PATH --tls-key-raw PATH (authenticated PostgreSQL, MySQL and TDS logins; PostgreSQL SSLRequest or direct TLS)\nTime zones: --timezone-dir ZONEINFO_DIR (default /usr/share/zoneinfo on Linux/macOS)\n      --insecure-local explicitly enables unauthenticated loopback testing (refused with non-loopback --listen-addresses)\nLifecycle: --pid-file PATH (created exclusively, removed at shutdown); SIGTERM/SIGINT/Ctrl-C/Ctrl-Break end sessions (57P01) and exit 0, a second one exits at once\n           --service [--service-log PATH] (Windows: run under the Service Control Manager)\nHealth: ramsql --health [--host IPV4] [--port N] [--timeout-ms N] [--user U] (exit 0: accepting connections, 1: not)\n--stdin: one SQL statement per line. --demo: run the example and exit.\n"),
        .version => try write("ramsql " ++ ram.version ++ "\n"),
        .capabilities => try server.describe(options),
        .machine_capacity => try server.describeMachine(options),
        .input => return if (try stdin()) 1 else 0,
        .demo => try demo(),
        .serve => if (life.service) {
            if (@import("builtin").os.tag != .windows) return error.ServiceUnsupportedOnPlatform;
            service_run = .{ .options = options, .life = life };
            return lifecycle.serviceRun("RamSQL", &serviceBody) catch |err| {
                if (err == error.NotUnderServiceControlManager)
                    io.File.stderr().writeStreamingAll(.{}, "ramsql: --service runs under the Windows Service Control Manager (sc.exe create ... binPath= \"ramsql.exe --service ...\"); run without --service in a console\n") catch {};
                return err;
            };
        } else try serve(options, life),
    }
    return 0;
}

/// The executable's own stack (Sig's 16 MiB default). The CLI and
/// single-reactor paths run SQL on it, so a build whose rows need a larger
/// reactor stack runs `run` on a worker thread of that size instead.
const main_stack_bytes: usize = 16 * 1024 * 1024;

const MainRun = struct {
    init: std.process.Init.Minimal,
    status: u8 = 0,
    err: ?anyerror = null,

    fn entry(raw: ?*anyopaque) void {
        const self: *MainRun = @ptrCast(@alignCast(raw.?));
        self.status = run(self.init) catch |err| {
            self.err = err;
            return;
        };
    }
};

/// Native SB0 has no argv or C runtime start: the SB0X entry (`_start`)
/// takes the Boot Handoff Block and runs the same option parser and server
/// over its argument block. See platform/sb0_entry.sig.
pub const sb0_entry = if (@import("builtin").os.tag == .sb0) @import("platform/sb0_entry.sig") else struct {};
comptime {
    if (@import("builtin").os.tag == .sb0) @export(&sb0_entry.start, .{ .name = "_start" });
}

pub fn main(init: std.process.Init.Minimal) void {
    var outcome: MainRun = .{ .init = init };
    if (worker_stack_bytes > main_stack_bytes and threads.available) {
        var thread: threads.Thread = .{};
        if (thread.start(&MainRun.entry, &outcome)) {
            thread.join() catch |err| {
                outcome.err = err;
            };
        } else |err| {
            outcome.err = err;
        }
    } else MainRun.entry(&outcome);
    if (outcome.err) |err| {
        report(@errorName(err));
        process.exit(if (err == error.UnknownArgument or err == error.InvalidCharacter or err == error.Overflow or err == error.InvalidServerOptions or err == error.InsecureListenAddresses) 2 else 1);
    }
    process.exit(outcome.status);
}
