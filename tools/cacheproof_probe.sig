//! Execution-path probe for the dbMeter BI schema (diagnosis tool).
//!
//! Loads the BI CSV files written by dbMeter's examples/bi/gen.py into an
//! in-process database configured like the server's analytics paths, then
//! runs each statement of a probe file several times on one thread and
//! prints its best time, its result shape and every execution-path counter
//! the statement moved (StreamStats and ReadStats). No sockets, no lanes.
//!
//! Usage: ramsql-cacheproof-probe DATA_DIR DDL_FILE PROBE_FILE [repeat]
//! PROBE_FILE: one statement per line, `name<TAB>sql`, literals in place.
//! Memory: OS pages.
const std = @import("std");
const linux = std.os.linux;
const sql = @import("sql");
const sig = @import("sig");
const pages = @import("page_region");
const p = @import("profile");

const DB = sql.Database(.{
    .external_storage = true, .external_workspace = true, .external_results = true,
    .tables = 16, .columns = p.columns, .rows_per_table = 2, .text_bytes = p.text_bytes,
    .expr_nodes = p.expr_nodes, .result_rows = 8192, .work_rows = 262144, .tx_writes = 1 << 20,
    .summary_groups = p.summary_groups, .compact_integral_scans = p.compact_integral_scans,
    .factorized_aggregates = true, .block_presence_filters = true, .typed_grouped_aggregates = true,
    .dimension_group_ids = true, .dimension_distinct_groups = true, .relations = p.relations,
    .predicates = p.predicates, .projection_columns = p.projection_columns,
    .nulls_first_ascending = false, .integer_bits = 32, .name_bytes = 63,
});

var db: DB = .{};
var result: DB.Result = .{};
var line: [4096]u8 = undefined;

fn write(text: []const u8) void {
    sig.io.File.stdout().writeStreamingAll(.{}, text) catch {};
}
fn print(comptime format: []const u8, args: anytype) void {
    write(sig.fmt.bufPrint(&line, format, args) catch return);
}
fn fail(comptime format: []const u8, args: anytype) noreturn {
    print(format ++ "\n", args);
    linux.exit_group(1);
}

var arena: []u8 = &.{};
var arena_len: usize = 0;

fn readFile(parts: []const []const u8) []const u8 {
    var path: [4096]u8 = undefined;
    var len: usize = 0;
    for (parts) |part| {
        @memcpy(path[len..][0..part.len], part);
        len += part.len;
    }
    path[len] = 0;
    const rc = linux.openat(linux.AT.FDCWD, path[0..len :0], .{ .ACCMODE = .RDONLY, .CLOEXEC = true }, 0);
    if (linux.errno(rc) != .SUCCESS) fail("cannot open {s}", .{path[0..len]});
    const fd: i32 = @intCast(rc);
    defer _ = linux.close(fd);
    const start = arena_len;
    while (true) {
        if (arena_len == arena.len) fail("arena full reading {s}", .{path[0..len]});
        const n = linux.read(fd, arena[arena_len..].ptr, arena.len - arena_len);
        if (linux.errno(n) != .SUCCESS) fail("cannot read {s}", .{path[0..len]});
        if (n == 0) break;
        arena_len += n;
    }
    return arena[start..arena_len];
}

fn exec(source: []const u8) void {
    db.execute(source, &result) catch |err| fail("{s}: {s}", .{ @errorName(err), source[0..@min(source.len, 300)] });
}

fn numeric(field: []const u8) bool {
    if (field.len == 0) return false;
    for (field, 0..) |c, i| switch (c) {
        '0'...'9', '.' => {},
        '-' => if (i != 0) return false,
        else => return false,
    };
    return true;
}

var statement: [1 << 20]u8 = undefined;

/// Multi-row INSERTs of 512 rows; numeric fields stay bare, others are quoted.
fn loadCsv(table: []const u8, text: []const u8) usize {
    var rows: usize = 0;
    var len: usize = 0;
    var batch: usize = 0;
    var lines = std.mem.splitScalar(u8, text, '\n');
    while (lines.next()) |raw| {
        const row = std.mem.trimEnd(u8, raw, "\r");
        if (row.len == 0) continue;
        if (batch == 0) len = (sig.fmt.bufPrint(&statement, "INSERT INTO {s} VALUES ", .{table}) catch unreachable).len else {
            statement[len] = ',';
            len += 1;
        }
        statement[len] = '(';
        len += 1;
        var fields = std.mem.splitScalar(u8, row, ',');
        var first = true;
        while (fields.next()) |field| {
            if (!first) {
                statement[len] = ',';
                len += 1;
            }
            first = false;
            if (numeric(field)) {
                @memcpy(statement[len..][0..field.len], field);
                len += field.len;
            } else {
                statement[len] = '\'';
                len += 1;
                for (field) |c| {
                    if (c == '"') continue;
                    statement[len] = c;
                    len += 1;
                    if (c == '\'') {
                        statement[len] = c;
                        len += 1;
                    }
                }
                statement[len] = '\'';
                len += 1;
            }
        }
        statement[len] = ')';
        len += 1;
        batch += 1;
        rows += 1;
        if (batch == 512) {
            exec(statement[0..len]);
            batch = 0;
        }
    }
    if (batch != 0) exec(statement[0..len]);
    return rows;
}

fn printStats(stats: anytype) void {
    const info = @typeInfo(@TypeOf(stats)).@"struct";
    inline for (info.field_names, info.field_types) |name, T| {
        if (@typeInfo(T) == .int) {
            const value = @field(stats, name);
            if (value != 0) print(" {s}={d}", .{ name, value });
        }
    }
}

pub fn main(init: std.process.Init.Minimal) !void {
    var args_buf: [8192]u8 = undefined;
    var args = sig.process.Argv_Iterator.init(init.args.vector, &args_buf);
    _ = try args.next();
    var keep: [3][1024]u8 = undefined;
    var kept: [3][]const u8 = undefined;
    for (0..3) |i| {
        const text = (try args.next()) orelse fail("usage: ramsql-cacheproof-probe DATA_DIR DDL_FILE PROBE_FILE [repeat]", .{});
        @memcpy(keep[i][0..text.len], text);
        kept[i] = keep[i][0..text.len];
    }
    var repeat: usize = 5;
    if (try args.next()) |text| repeat = try sig.fmt.parseInt(usize, text, 10);

    var arena_region = try pages.reserve(512 << 20);
    defer arena_region.close();
    arena = arena_region.bytes;

    const sizes = [_]usize{ 16, 512, 64, 4096, 131072, 1024, 1_000_000, 256 };
    var budgets: [16]DB.TableBudget = @splat(.{ .rows = 1, .versions = 2 });
    for (sizes, 0..) |rows, i| budgets[i] = .{ .rows = rows + 64, .versions = rows + 65536 };
    const refs = try DB.queryReferenceCount(262144);
    var storage = try pages.reserve(try DB.backingBytesFor(budgets, refs));
    defer storage.close();
    try db.bindMemoryFor(storage.bytes, budgets, refs);
    var workspace = try pages.reserve(try DB.queryWorkspaceBytes(262144));
    defer workspace.close();
    try db.bindWorkspaceMemory(workspace.bytes, 262144);
    var output = try pages.reserve(try DB.Result.rowBytes(8192));
    defer output.close();
    try result.bindMemory(output.bytes, 8192);

    var ddl = std.mem.splitScalar(u8, readFile(&.{kept[1]}), ';');
    while (ddl.next()) |part| {
        const text = std.mem.trim(u8, part, " \r\n\t");
        if (text.len != 0) exec(text);
    }
    const tables = [_][]const u8{ "regions", "stores", "categories", "products", "customers", "days", "accounts" };
    const mark = arena_len;
    for (tables) |table| {
        print("{s} {d}\n", .{ table, loadCsv(table, readFile(&.{ kept[0], "/", table, ".csv" })) });
        arena_len = mark;
    }
    var part: usize = 0;
    var sales: usize = 0;
    while (part < 16) : (part += 1) {
        var name: [32]u8 = undefined;
        const file = sig.fmt.bufPrint(&name, "/sales_{d}.csv", .{part}) catch unreachable;
        var path: [4096]u8 = undefined;
        const full = sig.fmt.bufPrint(&path, "{s}{s}\x00", .{ kept[0], file }) catch unreachable;
        if (linux.errno(linux.access(full[0 .. full.len - 1 :0], linux.F_OK)) != .SUCCESS) break;
        sales += loadCsv("sales", readFile(&.{ kept[0], file }));
        arena_len = mark;
    }
    print("sales {d}\n", .{sales});

    var probes = std.mem.splitScalar(u8, readFile(&.{kept[2]}), '\n');
    while (probes.next()) |raw| {
        const entry = std.mem.trimEnd(u8, raw, "\r");
        const tab = std.mem.indexOfScalar(u8, entry, '\t') orelse continue;
        const name = entry[0..tab];
        const source = entry[tab + 1 ..];
        var best: i64 = std.math.maxInt(i64);
        for (0..repeat) |_| {
            db.workspace.query.read_stats = .{};
            db.workspace.query.stream_stats = .{};
            const began = sig.os.clockMonotonicNs();
            db.execute(source, &result) catch |err| {
                print("{s} ERROR {s}\n", .{ name, @errorName(err) });
                break;
            };
            best = @min(best, sig.os.clockMonotonicNs() - began);
        }
        print("{s} {d}.{d:0>2} ms rows={d}", .{ name, @divTrunc(best, 1_000_000), @divTrunc(@mod(best, 1_000_000), 10_000), result.row_count });
        printStats(db.workspace.query.stream_stats);
        printStats(db.workspace.query.read_stats);
        write("\n");
    }
}
