//! dbMeter BI load generator over zpm's PostgreSQL frontend (`pg_client`):
//! the 19 BI queries of `examples/bi` (sql-nocache), their parameter files
//! and expected results, as dbMeter binds them (prepared statements, the
//! `$rand(lo,hi)` slots as int8, parameter-file columns as int4). Every
//! answer is compared, row by row and in order, with its expected CSV.
//!
//! Closed loop: each client is one thread with one connection and one
//! request in flight, choosing a query uniformly at random. Nothing is
//! allocated; every table below is static. Linux only.
//!
//! Usage:
//!   dbmeter_load --bi DIR [--port 5433] [--host 127.0.0.1] [--clients 8]
//!                [--seconds 12] [--warmup 3] [--only q01,q02]
//!                [--serial N] [--user postgres] [--database ramsql]
//! `--serial N` runs each selected query N times on one connection and
//! prints its minimum and median latency instead of a mix.
const std = @import("std");
const linux = std.os.linux;
const pg = @import("pg_client");

const max_queries = 20;
const max_slots = 8;
const max_param_rows = 8192;
const max_sets = 1024;
const max_rows = 1 << 18;
const max_fields = 1 << 21;
const max_clients = 256;
const arena_bytes = 32 << 20;

const names = [_][]const u8{
    "q01_region_quarter",        "q02_category_pivot",     "q03_top_products",        "q04_segment_country_discount",
    "q05_above_avg_customers",   "q06_nested_in",          "q07_churn_exists",        "q08_cross_join_grid",
    "q09_store_month_stats",     "q10_best_store",         "q11_rank_in_category",    "q12_yoy_category",
    "q13_monthly_active",        "q14_brand_weekend",      "q15_union_rollup",        "q16_store_drilldown",
    "p01_region_quarter_month",  "p11_rank_month",         "p12_before_after",
};
const param_files = [_][2][]const u8{
    .{ "q16_store_drilldown", "stores.csv" },
    .{ "p01_region_quarter_month", "p01_months.csv" },
    .{ "p11_rank_month", "p11_months.csv" },
    .{ "p12_before_after", "p12_cuts.csv" },
};

const Slot = struct { rand: bool, lo: i64 = 0, hi: i64 = 0, column: u8 = 0 };
const Query = struct {
    name: []const u8 = "",
    sql: []const u8 = "",
    slots: [max_slots]Slot = undefined,
    oids: [max_slots]u32 = undefined,
    nslots: usize = 0,
    first_param: u32 = 0,
    nparams: u32 = 0,
    set: u32 = 0,
};
const ParamRow = struct { values: [max_slots]i64 = [_]i64{0} ** max_slots, set: u32 = 0 };
const Set = struct { path: []const u8 = "", first_row: u32 = 0, rows: u32 = 0 };
const Row = struct { first_field: u32, fields: u32 };
const Span = struct { off: u32, len: u32 };

var arena: [arena_bytes]u8 = undefined;
var arena_len: usize = 0;
var queries: [max_queries]Query = [_]Query{.{}} ** max_queries;
var nqueries: usize = 0;
var param_rows: [max_param_rows]ParamRow = undefined;
var nparam_rows: usize = 0;
var sets: [max_sets]Set = undefined;
var nsets: usize = 0;
var rows: [max_rows]Row = undefined;
var nrows: usize = 0;
var fields: [max_fields]Span = undefined;
var nfields: usize = 0;

const Options = struct {
    bi: []const u8 = "",
    host: [4]u8 = .{ 127, 0, 0, 1 },
    port: u16 = 5433,
    clients: usize = 8,
    seconds: f64 = 12,
    warmup: f64 = 3,
    only: []const u8 = "",
    serial: usize = 0,
    user: []const u8 = "postgres",
    database: []const u8 = "ramsql",
};
var options: Options = .{};

fn fail(comptime fmt: []const u8, args: anytype) noreturn {
    std.debug.print(fmt ++ "\n", args);
    linux.exit_group(2);
}

fn now() u64 {
    var ts: linux.timespec = undefined;
    _ = linux.clock_gettime(.MONOTONIC, &ts);
    return @as(u64, @intCast(ts.sec)) * 1_000_000_000 + @as(u64, @intCast(ts.nsec));
}

fn keep(bytes: []const u8) []const u8 {
    if (arena_len + bytes.len > arena.len) fail("arena full", .{});
    const at = arena_len;
    @memcpy(arena[at..][0..bytes.len], bytes);
    arena_len += bytes.len;
    return arena[at..][0..bytes.len];
}

/// Read a whole file into the arena.
fn readFile(parts: []const []const u8) []const u8 {
    var path: [1024:0]u8 = undefined;
    var len: usize = 0;
    for (parts) |p| {
        if (len + p.len >= path.len) fail("path too long", .{});
        @memcpy(path[len..][0..p.len], p);
        len += p.len;
    }
    path[len] = 0;
    const rc = linux.openat(linux.AT.FDCWD, path[0..len :0], .{ .ACCMODE = .RDONLY, .CLOEXEC = true }, 0);
    if (linux.errno(rc) != .SUCCESS) fail("cannot open {s}", .{path[0..len]});
    const fd: i32 = @intCast(rc);
    defer _ = linux.close(fd);
    const at = arena_len;
    while (true) {
        if (arena_len == arena.len) fail("arena full reading {s}", .{path[0..len]});
        const n = linux.read(fd, arena[arena_len..].ptr, arena.len - arena_len);
        if (linux.errno(n) != .SUCCESS) fail("cannot read {s}", .{path[0..len]});
        if (n == 0) break;
        arena_len += n;
    }
    return arena[at..arena_len];
}

/// Lines of a CSV without its header; fields split on commas (dbMeter's BI
/// files have no quoting).
const Lines = struct {
    text: []const u8,
    pos: usize = 0,
    fn init(text: []const u8) Lines {
        var l: Lines = .{ .text = text };
        _ = l.next();
        return l;
    }
    fn next(self: *Lines) ?[]const u8 {
        while (self.pos < self.text.len) {
            const end = std.mem.indexOfScalarPos(u8, self.text, self.pos, '\n') orelse self.text.len;
            var line = self.text[self.pos..end];
            self.pos = end + 1;
            if (line.len > 0 and line[line.len - 1] == '\r') line = line[0 .. line.len - 1];
            if (line.len > 0) return line;
        }
        return null;
    }
};

fn header(text: []const u8) []const u8 {
    const end = std.mem.indexOfScalar(u8, text, '\n') orelse text.len;
    return std.mem.trimEnd(u8, text[0..end], "\r");
}

/// Load (once) the expected result set at `path` (relative to `--bi`).
fn expectedSet(dir: []const u8, path: []const u8) u32 {
    for (sets[0..nsets], 0..) |s, i| if (std.mem.eql(u8, s.path, path)) return @intCast(i);
    if (nsets == max_sets) fail("too many expected sets", .{});
    const text = readFile(&.{ options.bi, "/", dir, path });
    var set: Set = .{ .path = keep(path), .first_row = @intCast(nrows) };
    var lines = Lines.init(text);
    while (lines.next()) |line| {
        if (nrows == max_rows) fail("too many expected rows", .{});
        var row: Row = .{ .first_field = @intCast(nfields), .fields = 0 };
        var it = std.mem.splitScalar(u8, line, ',');
        while (it.next()) |f| {
            if (nfields == max_fields) fail("too many expected fields", .{});
            const off: usize = @intFromPtr(f.ptr) - @intFromPtr(&arena);
            fields[nfields] = .{ .off = @intCast(off), .len = @intCast(f.len) };
            nfields += 1;
            row.fields += 1;
        }
        rows[nrows] = row;
        nrows += 1;
        set.rows += 1;
    }
    sets[nsets] = set;
    nsets += 1;
    return @intCast(nsets - 1);
}

fn selected(name: []const u8) bool {
    if (options.only.len == 0) return true;
    var it = std.mem.splitScalar(u8, options.only, ',');
    while (it.next()) |o| if (o.len > 0 and std.mem.startsWith(u8, name, o)) return true;
    return false;
}

fn load() void {
    for (names) |name| {
        if (!selected(name)) continue;
        var q: Query = .{ .name = name };
        const text = readFile(&.{ options.bi, "/sql-nocache/", name, ".sql" });
        // Parameter file, if any: its header names the columns.
        var param_text: []const u8 = "";
        for (param_files) |pf| if (std.mem.eql(u8, pf[0], name)) {
            param_text = readFile(&.{ options.bi, "/data/", pf[1] });
        };
        // Rewrite :{slot} as $n.
        var sql: [8192]u8 = undefined;
        var len: usize = 0;
        var i: usize = 0;
        while (i < text.len) {
            if (i + 1 < text.len and text[i] == ':' and text[i + 1] == '{') {
                const close = std.mem.indexOfScalarPos(u8, text, i, '}') orelse fail("unclosed slot in {s}", .{name});
                const spec = text[i + 2 .. close];
                if (q.nslots == max_slots) fail("too many slots in {s}", .{name});
                if (std.mem.startsWith(u8, spec, "$rand(")) {
                    const inner = spec[6 .. spec.len - 1];
                    const comma = std.mem.indexOfScalar(u8, inner, ',') orelse fail("bad slot {s}", .{spec});
                    q.slots[q.nslots] = .{
                        .rand = true,
                        .lo = std.fmt.parseInt(i64, inner[0..comma], 10) catch fail("bad slot {s}", .{spec}),
                        .hi = std.fmt.parseInt(i64, inner[comma + 1 ..], 10) catch fail("bad slot {s}", .{spec}),
                    };
                    q.oids[q.nslots] = pg.oid_int8;
                } else {
                    const column = spec[0 .. std.mem.indexOfScalar(u8, spec, ':') orelse spec.len];
                    var it = std.mem.splitScalar(u8, header(param_text), ',');
                    var index: u8 = 0;
                    var found = false;
                    while (it.next()) |h| : (index += 1) if (std.mem.eql(u8, h, column)) {
                        found = true;
                        break;
                    };
                    if (!found) fail("{s}: no parameter column {s}", .{ name, column });
                    q.slots[q.nslots] = .{ .rand = false, .column = index };
                    q.oids[q.nslots] = pg.oid_int4;
                }
                q.nslots += 1;
                const written = std.fmt.bufPrint(sql[len..], "${d}", .{q.nslots}) catch fail("sql too long", .{});
                len += written.len;
                i = close + 1;
            } else {
                if (len == sql.len) fail("sql too long", .{});
                sql[len] = text[i];
                len += 1;
                i += 1;
            }
        }
        q.sql = keep(sql[0..len]);
        if (param_text.len > 0) {
            // The last column names the expected file, relative to data/.
            q.first_param = @intCast(nparam_rows);
            var lines = Lines.init(param_text);
            while (lines.next()) |line| {
                if (nparam_rows == max_param_rows) fail("too many parameter rows", .{});
                var row: ParamRow = .{};
                var it = std.mem.splitScalar(u8, line, ',');
                var column: usize = 0;
                var last: []const u8 = "";
                while (it.next()) |f| : (column += 1) {
                    last = f;
                    if (column < max_slots) row.values[column] = std.fmt.parseInt(i64, f, 10) catch 0;
                }
                row.set = expectedSet("data/", last);
                param_rows[nparam_rows] = row;
                nparam_rows += 1;
                q.nparams += 1;
            }
        } else {
            var path: [256]u8 = undefined;
            const p = std.fmt.bufPrint(&path, "{s}.csv", .{name}) catch unreachable;
            q.set = expectedSet("expected/", p);
        }
        queries[nqueries] = q;
        nqueries += 1;
    }
    if (nqueries == 0) fail("no query selected", .{});
}

fn isNumber(s: []const u8) bool {
    if (s.len == 0) return false;
    var i: usize = if (s[0] == '-') 1 else 0;
    if (i == s.len) return false;
    var dot = false;
    while (i < s.len) : (i += 1) {
        if (s[i] == '.' and !dot) {
            dot = true;
        } else if (s[i] < '0' or s[i] > '9') return false;
    }
    return true;
}
/// A decimal without trailing fraction zeros (and without a bare point).
fn trimNumber(s: []const u8) []const u8 {
    if (std.mem.indexOfScalar(u8, s, '.') == null) return s;
    var t = std.mem.trimEnd(u8, s, "0");
    if (t.len > 0 and t[t.len - 1] == '.') t = t[0 .. t.len - 1];
    return t;
}
fn sameValue(got: []const u8, want: []const u8) bool {
    if (std.mem.eql(u8, got, want)) return true;
    if (isNumber(got) and isNumber(want)) return std.mem.eql(u8, trimNumber(got), trimNumber(want));
    return false;
}

/// Compare one DataRow with expected row `index` of `set`.
fn rowMatches(body: []const u8, set: Set, index: usize) bool {
    if (index >= set.rows) return false;
    const want = rows[set.first_row + index];
    var f = pg.Fields.init(body) catch return false;
    if (f.count() != want.fields) return false;
    var k: usize = 0;
    while (true) : (k += 1) {
        const field = f.next() catch return false;
        const span = switch (field) {
            .end => break,
            else => fields[want.first_field + k],
        };
        const w = arena[span.off..][0..span.len];
        switch (field) {
            .null => if (w.len != 0 and !std.mem.eql(u8, w, "NULL")) return false,
            .value => |v| if (!sameValue(v, w)) return false,
            .end => unreachable,
        }
    }
    return true;
}

const Client = pg.Conn(1 << 20, 16384);
var conns: [max_clients]Client = undefined;
var hist: [max_clients][max_queries]pg.Histogram = undefined;
var wrong: [max_clients]u64 = [_]u64{0} ** max_clients;
var start_ns: u64 = 0;
var stop_ns: u64 = 0;

/// One request: bind, execute, compare. Returns the latency and whether the
/// answer was right.
fn request(c: *Client, prepared: *[max_queries]bool, qi: usize, rng: std.Random) struct { ns: u64, ok: bool } {
    const q = &queries[qi];
    var params: [max_slots]pg.Param = undefined;
    var set = sets[q.set];
    const row: ?*const ParamRow = if (q.nparams > 0) &param_rows[q.first_param + rng.uintLessThan(u32, q.nparams)] else null;
    if (row) |r| set = sets[r.set];
    for (q.slots[0..q.nslots], 0..) |s, i| {
        params[i] = if (s.rand) .{ .int8 = rng.intRangeAtMost(i64, s.lo, s.hi) } else .{ .int4 = @intCast(row.?.values[s.column]) };
    }
    const t0 = now();
    if (!prepared[qi]) {
        c.parse(q.name, q.sql, q.oids[0..q.nslots]) catch fail("send buffer", .{});
        prepared[qi] = true;
    }
    c.bind(q.name, params[0..q.nslots], false) catch fail("send buffer", .{});
    c.execute() catch fail("send buffer", .{});
    c.sync() catch fail("send buffer", .{});
    c.flush() catch fail("connection closed", .{});
    var ok = true;
    var got: usize = 0;
    while (true) {
        const m = c.message() catch |err| fail("{s}: {s}", .{ q.name, @errorName(err) });
        switch (m.kind) {
            'D' => {
                if (ok and !rowMatches(m.body, set, got)) ok = false;
                got += 1;
            },
            'E' => {
                ok = false;
                const e = pg.ServerNotice.parse(m.body);
                std.debug.print("{s}: {s} {s}\n", .{ q.name, e.code, e.text });
            },
            'Z' => break,
            else => {},
        }
    }
    if (got != set.rows) ok = false;
    return .{ .ns = now() - t0, .ok = ok };
}

fn connectClient(c: *Client) void {
    c.* = .{};
    c.connect(options.host, options.port, options.user, options.database, "") catch |err|
        fail("connect {d}.{d}.{d}.{d}:{d}: {s}", .{ options.host[0], options.host[1], options.host[2], options.host[3], options.port, @errorName(err) });
}

fn worker(index: usize) void {
    const c = &conns[index];
    connectClient(c);
    var prepared = [_]bool{false} ** max_queries;
    var prng = std.Random.DefaultPrng.init(0x5eed_0000 + index);
    const rng = prng.random();
    for (&hist[index]) |*h| h.* = .{};
    while (true) {
        const qi = rng.uintLessThan(usize, nqueries);
        const r = request(c, &prepared, qi, rng);
        const t = now();
        if (t > stop_ns) break;
        if (t - r.ns >= start_ns) {
            hist[index][qi].record(r.ns);
            if (!r.ok) wrong[index] += 1;
        }
    }
    c.terminate();
}

fn ms(ns: u64) f64 {
    return @as(f64, @floatFromInt(ns)) / 1e6;
}

fn serial() void {
    const c = &conns[0];
    connectClient(c);
    var prepared = [_]bool{false} ** max_queries;
    var prng = std.Random.DefaultPrng.init(1);
    const rng = prng.random();
    for (queries[0..nqueries], 0..) |q, qi| {
        var h: pg.Histogram = .{};
        var bad: usize = 0;
        for (0..options.serial) |_| {
            const r = request(c, &prepared, qi, rng);
            h.record(r.ns);
            if (!r.ok) bad += 1;
        }
        std.debug.print("{s:<32} min {d:>8.2} med {d:>8.2} ms  wrong {d}\n", .{ q.name, ms(h.min_ns), ms(h.quantile(0.5)), bad });
    }
    c.terminate();
}

fn arg(it: *usize, argv: []const [*:0]const u8) []const u8 {
    it.* += 1;
    if (it.* >= argv.len) fail("missing value", .{});
    return std.mem.span(argv[it.*]);
}

pub fn main(init: std.process.Init.Minimal) void {
    const argv = init.args.vector;
    var i: usize = 1;
    while (i < argv.len) : (i += 1) {
        const a = std.mem.span(argv[i]);
        if (std.mem.eql(u8, a, "--bi")) {
            options.bi = arg(&i, argv);
        } else if (std.mem.eql(u8, a, "--port")) {
            options.port = std.fmt.parseInt(u16, arg(&i, argv), 10) catch fail("bad port", .{});
        } else if (std.mem.eql(u8, a, "--host")) {
            var it = std.mem.splitScalar(u8, arg(&i, argv), '.');
            for (&options.host) |*o| o.* = std.fmt.parseInt(u8, it.next() orelse fail("bad host", .{}), 10) catch fail("bad host", .{});
        } else if (std.mem.eql(u8, a, "--clients")) {
            options.clients = std.math.clamp(std.fmt.parseInt(usize, arg(&i, argv), 10) catch fail("bad clients", .{}), 1, max_clients);
        } else if (std.mem.eql(u8, a, "--seconds")) {
            options.seconds = std.fmt.parseFloat(f64, arg(&i, argv)) catch fail("bad seconds", .{});
        } else if (std.mem.eql(u8, a, "--warmup")) {
            options.warmup = std.fmt.parseFloat(f64, arg(&i, argv)) catch fail("bad warmup", .{});
        } else if (std.mem.eql(u8, a, "--only")) {
            options.only = arg(&i, argv);
        } else if (std.mem.eql(u8, a, "--serial")) {
            options.serial = std.fmt.parseInt(usize, arg(&i, argv), 10) catch fail("bad serial", .{});
        } else if (std.mem.eql(u8, a, "--user")) {
            options.user = arg(&i, argv);
        } else if (std.mem.eql(u8, a, "--database")) {
            options.database = arg(&i, argv);
        } else fail("unknown argument {s}", .{a});
    }
    if (options.bi.len == 0) fail("--bi DIR is required (dbMeter examples/bi)", .{});
    load();
    if (options.serial > 0) return serial();

    const t = now();
    start_ns = t + @as(u64, @intFromFloat(options.warmup * 1e9));
    stop_ns = start_ns + @as(u64, @intFromFloat(options.seconds * 1e9));
    var threads: [max_clients]std.Thread = undefined;
    for (0..options.clients) |w| threads[w] = std.Thread.spawn(.{ .stack_size = 1 << 20 }, worker, .{w}) catch fail("cannot start client {d}", .{w});
    for (threads[0..options.clients]) |th| th.join();

    var all: pg.Histogram = .{};
    var bad: u64 = 0;
    for (queries[0..nqueries], 0..) |q, qi| {
        var h: pg.Histogram = .{};
        for (0..options.clients) |w| h.merge(&hist[w][qi]);
        all.merge(&h);
        if (h.n > 0) std.debug.print("{s:<32} n {d:>7} avg {d:>8.2} p50 {d:>8.2} p99 {d:>8.2}\n", .{ q.name, h.n, ms(h.mean()), ms(h.quantile(0.5)), ms(h.quantile(0.99)) });
    }
    for (wrong[0..options.clients]) |w| bad += w;
    std.debug.print("ALL p50 {d:.3} p99 {d:.3} p99.9 {d:.3} ms\n", .{ ms(all.quantile(0.5)), ms(all.quantile(0.99)), ms(all.quantile(0.999)) });
    std.debug.print("TOTAL {d} in {d}s = {d:.1} qps, wrong {d}\n", .{ all.n, options.seconds, @as(f64, @floatFromInt(all.n)) / options.seconds, bad });
}
