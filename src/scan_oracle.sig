//! Oracle kernels for the analytics cases (docs/ANALYTICS_PROOF.md).
//!
//! Loads the reviewer's star schema (sales-agg-subset: 1,000,000 facts, or
//! sales-agg: 5,000,000) or the size-scaling 1M table with the reviewer's
//! generator formulas, then for every dbMeter query:
//! - runs the SQL through the executor on one thread (no lanes) and times it;
//! - runs a hand-written loop over the same committed narrow columns, with no
//!   SQL machinery, and times it;
//! - checks that both produce the same answer;
//! - reports ns/row and scan bytes/row of each, and the ratio.
//! Usage: ramsql-scan-oracle subset|full|filter|filter400k [repeat] [query]. Memory: OS
//! pages. `filter 20 vector` times the vector pipeline's shapes (expressions,
//! CASE, OR, MIN/MAX, AVG of a modulo) against hand loops, with the pipeline's
//! bytes/row and operations/block, and its fixed cost on 10-, 64- and 448-row
//! tables with the pipeline on and off, and GROUP BY shapes (expression keys
//! and arguments, dense group ids) against arrays filled by hand loops, and
//! ORDER BY ... LIMIT shapes against a hand-kept sorted array, and plain
//! SELECT shapes (vector WHERE) against a loop collecting the same ids.
const std = @import("std");
const sql = @import("sql");
const sig = @import("sig");
const pages = @import("page_region");
const pg = @import("postgres");
const p = @import("profile");

const DB = sql.Database(.{
    .external_storage = true, .external_workspace = true, .external_results = true,
    .split_external_versions = true, .integral_external_versions = p.integral_version_banks,
    .tables = 16, .columns = p.columns, .rows_per_table = 2, .text_bytes = p.text_bytes,
    .expr_nodes = p.expr_nodes, .result_rows = 4096, .work_rows = 65536, .tx_writes = 16384,
    .summary_groups = p.summary_groups, .compact_integral_scans = true, .block_presence_filters = true,
    .factorized_aggregates = true, .typed_grouped_aggregates = true, .dimension_group_ids = true,
    .dimension_distinct_groups = true, .relations = p.relations, .predicates = p.predicates,
    .projection_columns = p.projection_columns, .nulls_first_ascending = false, .integer_bits = 32, .name_bytes = 63,
});

var db: DB = .{};
var result: DB.Result = .{};
var line: [1024]u8 = undefined;

fn write(text: []const u8) void {
    sig.io.File.stdout().writeStreamingAll(.{}, text) catch {};
}
fn print(comptime format: []const u8, args: anytype) void {
    write(sig.fmt.bufPrint(&line, format, args) catch return);
}

fn exec(source: []const u8) !void {
    db.workspace.query.read_stats = .{};
    db.workspace.query.stream_stats = .{};
    db.execute(source, &result) catch |err| {
        print("execution {s}: {s}\n", .{ @errorName(err), source });
        return err;
    };
}

fn integerOf(cell: *const DB.Cell) i128 {
    return switch (cell.*) {
        .integer => |value| value,
        .numeric => |value| blk: {
            const magnitude: i128 = @intCast(value.coef());
            break :blk if (value.negative) -magnitude else magnitude;
        },
        else => -0x7fffffffffffffffffffffffffffffff,
    };
}
/// A NUMERIC with `scale` digits after the point, as an integer of 10^-scale units.
fn scaledOf(cell: *const DB.Cell, scale: u16) ?i128 {
    if (cell.* != .numeric or cell.numeric.dscale != scale) return null;
    return integerOf(cell);
}
fn textOf(cell: *const DB.Cell) ?[]const u8 {
    return switch (cell.*) {
        .text => |*value| value.slice(),
        else => null,
    };
}
fn same(ok: bool) !void {
    if (!ok) return error.OracleMismatch;
}

// ---- the reviewer's generator -----------------------------------------------

var fact_rows: usize = 0;
var customer_count: usize = 50000;

fn hash(i: u64, factor: u64) u64 {
    return i * factor % 2147483647;
}
const regions = [_][]const u8{ "North", "South", "East", "West", "Central" };
const segments = [_][]const u8{ "Consumer", "Corporate", "Home Office", "Small Business" };
const region_order = [_]usize{ 5, 3, 1, 2, 4 }; // Central, East, North, South, West

fn load(full: bool) !void {
    fact_rows = if (full) 5_000_000 else 1_000_000;
    try exec("CREATE TABLE sales(id BIGINT PRIMARY KEY,product_id INT NOT NULL,store_id INT NOT NULL,customer_id INT NOT NULL,sale_date DATE NOT NULL,quantity INT NOT NULL,discount_pct INT NOT NULL,amount_cents BIGINT NOT NULL)");
    try exec("CREATE TABLE regions(id INT PRIMARY KEY,name TEXT NOT NULL)");
    try exec("CREATE TABLE stores(id INT PRIMARY KEY,region_id INT NOT NULL,name TEXT NOT NULL)");
    try exec("CREATE TABLE categories(id INT PRIMARY KEY,name TEXT NOT NULL)");
    try exec("CREATE TABLE products(id INT PRIMARY KEY,category_id INT NOT NULL,unit_price_cents INT NOT NULL)");
    try exec("CREATE TABLE customers(id INT PRIMARY KEY,segment TEXT NOT NULL)");
    try exec("INSERT INTO regions VALUES (1,'North'),(2,'South'),(3,'East'),(4,'West'),(5,'Central')");
    try exec("INSERT INTO stores SELECT s, s % 5 + 1, 'Store ' || s FROM generate_series(1, 200) s");
    try exec("INSERT INTO categories SELECT c, 'Category ' || lpad(c::text, 2, '0') FROM generate_series(1, 20) c");
    try exec("INSERT INTO products SELECT p, p % 20 + 1, 100 + (p * 7919) % 10000 FROM generate_series(1, 1000) p");
    var text: [1024]u8 = undefined;
    var low: usize = 1;
    while (low <= customer_count) : (low += 10000) try exec(try sig.fmt.bufPrint(&text,
        "INSERT INTO customers SELECT c, CASE c % 4 WHEN 0 THEN 'Consumer' WHEN 1 THEN 'Corporate' WHEN 2 THEN 'Home Office' ELSE 'Small Business' END FROM generate_series({d}, {d}) c", .{ low, low + 9999 }));
    low = 1;
    while (low <= fact_rows) : (low += 10000) try exec(try sig.fmt.bufPrint(&text,
        "INSERT INTO sales SELECT i, (i * 1103515245) % 2147483647 % 1000 + 1, (i * 950706376) % 2147483647 % 200 + 1, " ++
        "(i * 742938285) % 2147483647 % 50000 + 1, DATE '2025-01-01' + ((i * 1583458089) % 2147483647 % 730)::int, " ++
        "(i * 1226874159) % 2147483647 % 7 + 1, (i * 630360016) % 2147483647 % 4 * 5, " ++
        "((i * 1226874159) % 2147483647 % 7 + 1) * (100 + (((i * 1103515245) % 2147483647 % 1000 + 1) * 7919) % 10000) * (100 - (i * 630360016) % 2147483647 % 4 * 5) / 100 " ++
        "FROM generate_series({d}::bigint, {d}) i", .{ low, @min(low + 9999, fact_rows) }));
}

/// Rows of the size-scaling table: 1,000,000, or 400,000 with `filter400k`.
var filter_rows: usize = 1_000_000;

fn loadFilter() !void {
    fact_rows = filter_rows;
    try exec("CREATE TABLE t_1000000 (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL, tag TEXT NOT NULL)");
    var text: [512]u8 = undefined;
    var low: usize = 1;
    while (low <= fact_rows) : (low += 10000) try exec(try sig.fmt.bufPrint(&text,
        "INSERT INTO t_1000000 SELECT i, i % 10, (i::bigint * 7919) % 1000003, 'row-' || i, 'tag-' || (i * 7 % 1000) FROM generate_series({d}, {d}) i", .{ low, @min(low + 9999, fact_rows) }));
}

// ---- narrow columns ----------------------------------------------------------

const Sales = struct {
    const product = 1;
    const store = 2;
    const customer = 3;
    const day = 4;
    const quantity = 5;
    const discount = 6;
    const amount = 7;
};
fn sales() *const @TypeOf(db.tables[0]) {
    return &db.tables[0];
}
fn column(index: usize) DB.ScanColumn {
    return DB.scanColumn(sales(), index);
}
fn width(index: usize) usize {
    return sales().scan_codec[index].width;
}

/// Width-typed view of a narrow column: the oracle reads the stored bytes
/// directly (offset + base), never through a decode buffer.
fn Typed(comptime T: type) type {
    return struct {
        items: [*]const T,
        base: i64,
        fn of(view: DB.ScanColumn) @This() {
            std.debug.assert(view.width == @sizeOf(T));
            return .{ .items = @ptrCast(@alignCast(view.bytes)), .base = view.base };
        }
        inline fn at(self: @This(), slot: usize) i64 {
            return self.base +% @as(i64, if (T == i64) self.items[slot] else @intCast(self.items[slot]));
        }
    };
}
fn TypeOf(comptime bytes: usize) type {
    return switch (bytes) {
        1 => u8,
        2 => u16,
        4 => u32,
        else => i64,
    };
}

/// Every fact slot is live in these freshly loaded tables.
fn dense() bool {
    return sales().summary.rows == @as(i64, @intCast(sales().scan_high));
}

// ---- dimension lookups from the dimensions' projections ----------------------

var region_of: [201]u8 = undefined;
var category_of: [1001]u8 = undefined;
var segment_of: [50001]u8 = undefined;

fn dimensions() void {
    for (0..db.tables[2].scan_high) |slot| region_of[@intCast(DB.scanValue(&db.tables[2], 0, slot))] = @intCast(DB.scanValue(&db.tables[2], 1, slot));
    for (0..db.tables[4].scan_high) |slot| category_of[@intCast(DB.scanValue(&db.tables[4], 0, slot))] = @intCast(DB.scanValue(&db.tables[4], 1, slot));
    const codes = DB.textCodes(&db.tables[5], 1).?;
    for (0..db.tables[5].scan_high) |slot| {
        const name = codes.text(codes.codes[slot]);
        const index: u8 = for (segments, 0..) |segment, i| {
            if (std.mem.eql(u8, segment, name)) break @intCast(i);
        } else unreachable;
        segment_of[@intCast(DB.scanValue(&db.tables[5], 0, slot))] = index;
    }
}

/// Calendar month (0 = 2025-01) of day offset `day` from 2025-01-01.
fn monthOf(day: usize) usize {
    const lengths = [_]u16{ 31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31 };
    var left = day;
    var month: usize = 0;
    while (left >= lengths[month % 12]) : (month += 1) left -= lengths[month % 12];
    return month;
}
var month_of_day: [730]u8 = undefined;

// ---- oracles -----------------------------------------------------------------

const Totals = struct {
    rows: [64]i64 = @splat(0),
    a: [64]i128 = @splat(0),
    b: [64]i128 = @splat(0),
};
var totals: Totals = .{};
var big_rows: [50001]i64 = undefined;
var big_totals: [50001]i128 = undefined;
var seen: [21][50001 / 64 + 1]u64 = undefined;

fn oracleRegion(comptime S: usize, comptime Q: usize, comptime A: usize) void {
    totals = .{};
    const store = Typed(TypeOf(S)).of(column(Sales.store));
    const quantity = Typed(TypeOf(Q)).of(column(Sales.quantity));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        const region = region_of[@intCast(store.at(slot))];
        totals.rows[region] += 1;
        totals.a[region] += quantity.at(slot);
        totals.b[region] += amount.at(slot);
    }
}

fn oracleRegionMonth(comptime S: usize, comptime D: usize, comptime Q: usize, comptime A: usize, day_base: i64) void {
    totals = .{};
    const store = Typed(TypeOf(S)).of(column(Sales.store));
    const day = Typed(TypeOf(D)).of(column(Sales.day));
    const quantity = Typed(TypeOf(Q)).of(column(Sales.quantity));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        const group = @as(usize, region_of[@intCast(store.at(slot))]) * 24 + month_of_day[@intCast(day.at(slot) - day_base)];
        grid_rows[group] += 1;
        grid_a[group] += quantity.at(slot);
        grid_b[group] += amount.at(slot);
    }
}
var grid_rows: [6 * 24]i64 = undefined;
var grid_a: [6 * 24]i128 = undefined;
var grid_b: [6 * 24]i128 = undefined;

fn oracleCategory(comptime P: usize, comptime C: usize, comptime A: usize) void {
    totals = .{};
    for (&seen) |*bits| @memset(bits, 0);
    const product = Typed(TypeOf(P)).of(column(Sales.product));
    const customer = Typed(TypeOf(C)).of(column(Sales.customer));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        const category = category_of[@intCast(product.at(slot))];
        const who: usize = @intCast(customer.at(slot));
        totals.rows[category] += 1;
        totals.b[category] += amount.at(slot);
        seen[category][who / 64] |= @as(u64, 1) << @intCast(who % 64);
    }
}

fn oracleProducts(comptime P: usize, comptime Q: usize, comptime A: usize) void {
    @memset(big_rows[0..1001], 0);
    @memset(big_totals[0..1001], 0);
    @memset(product_units[0..1001], 0);
    const product = Typed(TypeOf(P)).of(column(Sales.product));
    const quantity = Typed(TypeOf(Q)).of(column(Sales.quantity));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        const key: usize = @intCast(product.at(slot));
        product_units[key] += quantity.at(slot);
        big_totals[key] += amount.at(slot);
    }
}
var product_units: [1001]i128 = undefined;

fn oracleSegment(comptime C: usize, comptime D: usize, comptime A: usize) void {
    totals = .{};
    const customer = Typed(TypeOf(C)).of(column(Sales.customer));
    const discount = Typed(TypeOf(D)).of(column(Sales.discount));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        const group = @as(usize, segment_of[@intCast(customer.at(slot))]) * 4 + @as(usize, @intCast(@divTrunc(discount.at(slot), 5)));
        totals.rows[group] += 1;
        totals.b[group] += amount.at(slot);
    }
}

fn oracleCustomers(comptime C: usize, comptime A: usize) void {
    @memset(&big_rows, 0);
    @memset(&big_totals, 0);
    const customer = Typed(TypeOf(C)).of(column(Sales.customer));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        const key: usize = @intCast(customer.at(slot));
        big_rows[key] += 1;
        big_totals[key] += amount.at(slot);
    }
}

fn oracleStore(comptime S: usize, comptime D: usize, comptime P: usize, comptime Q: usize, comptime A: usize, store_id: i64, first: i64, last: i64) void {
    totals = .{};
    const store = Typed(TypeOf(S)).of(column(Sales.store));
    const day = Typed(TypeOf(D)).of(column(Sales.day));
    const product = Typed(TypeOf(P)).of(column(Sales.product));
    const quantity = Typed(TypeOf(Q)).of(column(Sales.quantity));
    const amount = Typed(TypeOf(A)).of(column(Sales.amount));
    for (0..fact_rows) |slot| {
        if (store.at(slot) != store_id) continue;
        const d = day.at(slot);
        if (d < first or d > last) continue;
        const category = category_of[@intCast(product.at(slot))];
        totals.rows[category] += 1;
        totals.a[category] += quantity.at(slot);
        totals.b[category] += amount.at(slot);
    }
}

var filter_hits: [4096]u32 = undefined;
var filter_count: usize = 0;
fn oracleFilter(comptime G: usize, comptime V: usize, group: i64, floor: i64) void {
    const t = &db.tables[0];
    const grp = Typed(TypeOf(G)).of(DB.scanColumn(t, 1));
    const val = Typed(TypeOf(V)).of(DB.scanColumn(t, 2));
    filter_count = 0;
    for (0..fact_rows) |slot| {
        if (val.at(slot) <= floor or grp.at(slot) != group) continue;
        filter_hits[filter_count] = @intCast(slot);
        filter_count += 1;
    }
}

/// ORDER BY val DESC LIMIT 10, ties by slot: a sorted array of the best ten
/// (value, slot), entered only by a value strictly above the tenth.
var top_values: [10]i64 = undefined;
var top_slots: [10]u32 = undefined;
var top_count: usize = 0;
fn oracleTopN(comptime V: usize) void {
    const t = &db.tables[0];
    const val = Typed(TypeOf(V)).of(DB.scanColumn(t, 2));
    top_count = 0;
    for (0..fact_rows) |slot| {
        const value = val.at(slot);
        if (top_count == 10 and value <= top_values[9]) continue;
        var at: usize = if (top_count < 10) top_count else 9;
        while (at > 0 and top_values[at - 1] < value) : (at -= 1) {
            top_values[at] = top_values[at - 1];
            top_slots[at] = top_slots[at - 1];
        }
        top_values[at] = value;
        top_slots[at] = @intCast(slot);
        if (top_count < 10) top_count += 1;
    }
}

// ---- vector pipeline shapes (probe FINDINGS section 1) -------------------------

/// Expression shapes over t_1000000 (grp u8, val u32): each oracle is the
/// plainest loop computing the same answer over the narrow columns.
const VectorShape = enum { sum_expr, sum_case, count_or, count_plus, min_max, filtered_expr, avg_mod };
var vector_answer: [2]i128 = .{ 0, 0 };

fn oracleVector(comptime shape: VectorShape) void {
    const t = &db.tables[0];
    const grp = Typed(u8).of(DB.scanColumn(t, 1));
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    var a: i128 = 0;
    var b: i128 = 0;
    switch (shape) {
        .sum_expr => for (0..fact_rows) |slot| {
            a += val.at(slot) * 2 + grp.at(slot);
        },
        .sum_case => for (0..fact_rows) |slot| {
            a += if (grp.at(slot) == 3) val.at(slot) else 0;
        },
        .count_or => for (0..fact_rows) |slot| {
            a += @intFromBool(grp.at(slot) == 3 or val.at(slot) > 990000);
        },
        .count_plus => for (0..fact_rows) |slot| {
            a += @intFromBool(val.at(slot) + 0 > 990000);
        },
        .min_max => {
            a = std.math.maxInt(i64);
            b = std.math.minInt(i64);
            for (0..fact_rows) |slot| {
                a = @min(a, val.at(slot));
                b = @max(b, val.at(slot));
            }
        },
        .filtered_expr => for (0..fact_rows) |slot| {
            if (grp.at(slot) == 3 and val.at(slot) > 500000) a += val.at(slot) * 2 + grp.at(slot);
        },
        .avg_mod => {
            for (0..fact_rows) |slot| a += @rem(val.at(slot), 7);
            b = @intCast(fact_rows);
        },
    }
    vector_answer = .{ a, b };
}

/// Statement time on a small table with the pipeline on and off: its fixed
/// cost (compile, registers) against the row path's per-row cost.
fn vectorFixedCost() !void {
    // 448 and 64 rows (the smallest admitted table) give each path's slope and
    // intercept; the 10-row table is below the admission floor.
    try exec("CREATE TABLE t_small (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL)");
    try exec("INSERT INTO t_small SELECT i, i % 10, (i * 7919) % 1000003 FROM generate_series(1, 448) i");
    try exec("CREATE TABLE t_tiny (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL)");
    try exec("INSERT INTO t_tiny SELECT i, i % 10, (i * 7919) % 1000003 FROM generate_series(1, 10) i");
    try exec("CREATE TABLE t_min (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL)");
    try exec("INSERT INTO t_min SELECT i, i % 10, (i * 7919) % 1000003 FROM generate_series(1, 64) i");
    const shapes = [_][2][]const u8{
        .{ "SELECT SUM(val * 2 + grp) FROM t_small", "SELECT SUM(val * 2 + grp) FROM t_min" },
        .{ "SELECT COUNT(*) FROM t_small WHERE grp = 3 OR val > 990000", "SELECT COUNT(*) FROM t_min WHERE grp = 3 OR val > 990000" },
    };
    for (shapes) |pair| {
        // [path][table]: best of three batches of 2000.
        var timings: [2][2]u64 = undefined;
        var plans: [2]usize = .{ 0, 0 };
        for ([_]bool{ true, false }, 0..) |on, path| {
            sql.vector_pipeline.enabled = on;
            for (pair, 0..) |source, index| {
                try exec(source);
                if (on) plans[index] = db.workspace.query.stream_stats.vector_plans;
                var best: u64 = std.math.maxInt(u64);
                for (0..3) |_| {
                    const began = sig.os.clockMonotonicNs();
                    for (0..2000) |_| try db.execute(source, &result);
                    best = @min(best, @as(u64, @intCast(@divTrunc(sig.os.clockMonotonicNs() - began, 2000))));
                }
                timings[path][index] = best;
            }
        }
        sql.vector_pipeline.enabled = true;
        // Intercept at 0 rows = T(64) - 64 * slope, slope from 448 vs 64 rows.
        var intercepts: [2]i64 = undefined;
        for (0..2) |path| {
            const big: i64 = @intCast(timings[path][0]);
            const small: i64 = @intCast(timings[path][1]);
            intercepts[path] = small - @divTrunc((big - small) * 64, 384);
        }
        print("{{\"fixed_cost\":\"{s}\",\"vector_plans\":[{d},{d}],\"vector_448_ns\":{d},\"vector_64_ns\":{d},\"row_448_ns\":{d},\"row_64_ns\":{d},\"vector_intercept_ns\":{d},\"row_intercept_ns\":{d},\"vector_minus_row_fixed_ns\":{d}}}\n", .{
            pair[0], plans[0], plans[1], timings[0][0], timings[0][1], timings[1][0], timings[1][1], intercepts[0], intercepts[1], intercepts[0] - intercepts[1],
        });
    }
    // Below the admission floor: the same statement, both settings.
    const tiny = "SELECT SUM(val * 2 + grp) FROM t_tiny";
    var tiny_ns: [2]u64 = undefined;
    for ([_]bool{ true, false }, 0..) |on, path| {
        sql.vector_pipeline.enabled = on;
        try exec(tiny);
        var best: u64 = std.math.maxInt(u64);
        for (0..3) |_| {
            const began = sig.os.clockMonotonicNs();
            for (0..2000) |_| try db.execute(tiny, &result);
            best = @min(best, @as(u64, @intCast(@divTrunc(sig.os.clockMonotonicNs() - began, 2000))));
        }
        tiny_ns[path] = best;
    }
    sql.vector_pipeline.enabled = true;
    print("{{\"fixed_cost\":\"{s}\",\"vector_ns\":{d},\"row_path_ns\":{d}}}\n", .{ tiny, tiny_ns[0], tiny_ns[1] });
}

/// GROUP BY shapes over t_1000000 (grp 0..9, val 0..1000002). Each oracle
/// fills plain arrays by group; the SQL rows are checked against them.
const GroupShape = enum { two_keys, expr_sum, case_sum, mod_key, filtered_minmax, wide_having };
var group_counts: [10002]i64 = undefined;
var group_sums: [10002]i64 = undefined;
var group_mins: [10002]i64 = undefined;
var group_maxs: [10002]i64 = undefined;

fn oracleGroups(comptime shape: GroupShape) void {
    const t = &db.tables[0];
    const grp = Typed(u8).of(DB.scanColumn(t, 1));
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    const size: usize = switch (shape) {
        .two_keys => 70,
        .expr_sum, .case_sum, .filtered_minmax => 10,
        .mod_key => 100,
        .wide_having => 10001,
    };
    @memset(group_counts[0..size], 0);
    @memset(group_sums[0..size], 0);
    @memset(group_mins[0..size], std.math.maxInt(i64));
    @memset(group_maxs[0..size], std.math.minInt(i64));
    switch (shape) {
        .two_keys => for (0..fact_rows) |slot| {
            const v = val.at(slot);
            const g: usize = @intCast(grp.at(slot) * 7 + @rem(v, 7));
            group_counts[g] += 1;
            group_sums[g] += v;
        },
        .expr_sum => for (0..fact_rows) |slot| {
            const g: usize = @intCast(grp.at(slot));
            group_sums[g] += val.at(slot) * 2 + grp.at(slot);
        },
        .case_sum => for (0..fact_rows) |slot| {
            const v = val.at(slot);
            group_sums[@intCast(grp.at(slot))] += if (v > 500000) v else 0;
        },
        .mod_key => for (0..fact_rows) |slot| {
            group_counts[@intCast(@rem(val.at(slot), 100))] += 1;
        },
        .filtered_minmax => for (0..fact_rows) |slot| {
            const v = val.at(slot);
            if (@rem(v, 3) != 0) continue;
            const g: usize = @intCast(grp.at(slot));
            group_counts[g] += 1;
            group_mins[g] = @min(group_mins[g], v);
            group_maxs[g] = @max(group_maxs[g], v);
        },
        .wide_having => for (0..fact_rows) |slot| {
            group_counts[@intCast(@divTrunc(val.at(slot), 100))] += 1;
        },
    }
}

fn checkGroups(comptime shape: GroupShape) !void {
    var expected_rows: usize = 0;
    switch (shape) {
        .two_keys => {
            for (0..70) |g| expected_rows += @intFromBool(group_counts[g] != 0);
            for (result.rows[0..result.row_count]) |row| {
                const g: usize = @intCast(integerOf(&row.cells[0]) * 7 + integerOf(&row.cells[1]));
                try same(integerOf(&row.cells[2]) == group_sums[g]);
            }
        },
        .expr_sum, .case_sum => {
            expected_rows = 10;
            for (result.rows[0..result.row_count]) |row| try same(integerOf(&row.cells[1]) == group_sums[@intCast(integerOf(&row.cells[0]))]);
        },
        .mod_key => {
            expected_rows = 100;
            for (result.rows[0..result.row_count]) |row| try same(integerOf(&row.cells[1]) == group_counts[@intCast(integerOf(&row.cells[0]))]);
        },
        .filtered_minmax => {
            for (0..10) |g| expected_rows += @intFromBool(group_counts[g] != 0);
            for (result.rows[0..result.row_count]) |row| {
                const g: usize = @intCast(integerOf(&row.cells[0]));
                try same(integerOf(&row.cells[1]) == group_counts[g] and integerOf(&row.cells[2]) == group_mins[g] and integerOf(&row.cells[3]) == group_maxs[g]);
            }
        },
        .wide_having => {
            for (0..10001) |g| expected_rows += @intFromBool(group_counts[g] > 115);
            for (result.rows[0..result.row_count]) |row| try same(integerOf(&row.cells[1]) == group_counts[@intCast(integerOf(&row.cells[0]))]);
        },
    }
    try same(result.row_count == expected_rows);
}

fn groupShapes() !void {
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: GroupShape }{
        .{ .name = "g_two_keys", .sql = "SELECT grp, val % 7, SUM(val) FROM t_1000000 GROUP BY grp, val % 7", .shape = .two_keys },
        .{ .name = "g_expr_sum", .sql = "SELECT grp, SUM(val * 2 + grp) FROM t_1000000 GROUP BY grp", .shape = .expr_sum },
        .{ .name = "g_case_sum", .sql = "SELECT grp, SUM(CASE WHEN val > 500000 THEN val ELSE 0 END) FROM t_1000000 GROUP BY grp", .shape = .case_sum },
        .{ .name = "g_mod_key", .sql = "SELECT val % 100, COUNT(*) FROM t_1000000 GROUP BY val % 100", .shape = .mod_key },
        .{ .name = "g_filtered_minmax", .sql = "SELECT grp, COUNT(*), MIN(val), MAX(val) FROM t_1000000 WHERE val % 3 = 0 GROUP BY grp", .shape = .filtered_minmax },
        .{ .name = "g_wide_having", .sql = "SELECT val / 100, COUNT(*) FROM t_1000000 GROUP BY val / 100 HAVING COUNT(*) > 115", .shape = .wide_having },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const stats = db.workspace.query.stream_stats;
            const oracle = timeOracle(oracleGroups, .{case.shape});
            try checkGroups(case.shape);
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_groups\":{d},\"vector_bytes_per_row_x100\":{d},\"vector_ops_per_block\":{d},\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), stats.vector_plans, stats.vector_groups, stats.vector_column_bytes * 100 / fact_rows, stats.vector_ops / @max(stats.vector_blocks, 1),
            });
        }
    }
}

/// ORDER BY ... LIMIT shapes: an expression key (FINDINGS: 54000 past 65,537
/// rows), and k past the integer kernel's 256 (LIMIT 257, OFFSET 1000).
const TopShape = enum { expr_desc, offset_1000, limit_257 };
var top_keys: [1024]i64 = undefined;
var top_ids: [1024]i64 = undefined;
var top_n: usize = 0;

fn oracleTop(comptime shape: TopShape) void {
    const t = &db.tables[0];
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    const k: usize = switch (shape) {
        .expr_desc => 10,
        .offset_1000 => 1010,
        .limit_257 => 257,
    };
    top_n = 0;
    for (0..fact_rows) |slot| {
        const v = if (shape == .expr_desc) val.at(slot) * 2 else val.at(slot);
        // Descending; an equal key keeps the earlier slot first.
        if (top_n == k and v <= top_keys[k - 1]) continue;
        var i = if (top_n == k) k - 1 else top_n;
        while (i > 0 and top_keys[i - 1] < v) : (i -= 1) {
            top_keys[i] = top_keys[i - 1];
            top_ids[i] = top_ids[i - 1];
        }
        top_keys[i] = v;
        top_ids[i] = DB.scanValue(t, 0, slot);
        if (top_n < k) top_n += 1;
    }
}

fn topShapes() !void {
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: TopShape, offset: usize }{
        .{ .name = "t_expr_desc", .sql = "SELECT id, val * 2 FROM t_1000000 ORDER BY val * 2 DESC LIMIT 10", .shape = .expr_desc, .offset = 0 },
        .{ .name = "t_offset_1000", .sql = "SELECT id, val FROM t_1000000 ORDER BY val DESC LIMIT 10 OFFSET 1000", .shape = .offset_1000, .offset = 1000 },
        .{ .name = "t_limit_257", .sql = "SELECT id, val FROM t_1000000 ORDER BY val DESC LIMIT 257", .shape = .limit_257, .offset = 0 },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const stats = db.workspace.query.stream_stats;
            const oracle = timeOracle(oracleTop, .{case.shape});
            try same(result.row_count == top_n - case.offset);
            for (result.rows[0..result.row_count], 0..) |row, i| {
                try same(integerOf(&row.cells[0]) == top_ids[case.offset + i] and integerOf(&row.cells[1]) == top_keys[case.offset + i]);
            }
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_top_rows\":{d},\"vector_bytes_per_row_x100\":{d},\"vector_ops_per_block\":{d},\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), stats.vector_plans, stats.vector_top_rows, stats.vector_column_bytes * 100 / fact_rows, stats.vector_ops / @max(stats.vector_blocks, 1),
            });
        }
    }
}

/// Plain SELECT shapes whose WHERE the kernels decline (an expression, an OR):
/// the vector WHERE against a loop collecting the same ids in scan order.
const FilterShape = enum { plus, either };
var filter_ids: [4096]i64 = undefined;
var filter_n: usize = 0;

fn oracleFilters(comptime shape: FilterShape) void {
    const t = &db.tables[0];
    const grp = Typed(u8).of(DB.scanColumn(t, 1));
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    filter_n = 0;
    for (0..fact_rows) |slot| {
        const v = val.at(slot);
        const hit = switch (shape) {
            .plus => v + 0 > 999000,
            .either => (grp.at(slot) == 3 and v > 999500) or v < 500,
        };
        if (!hit) continue;
        filter_ids[filter_n] = DB.scanValue(t, 0, slot);
        filter_n += 1;
    }
}

fn filterShapes() !void {
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: FilterShape }{
        .{ .name = "f_plus", .sql = "SELECT id, val FROM t_1000000 WHERE val + 0 > 999000", .shape = .plus },
        .{ .name = "f_either", .sql = "SELECT id FROM t_1000000 WHERE grp = 3 AND val > 999500 OR val < 500", .shape = .either },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const stats = db.workspace.query.stream_stats;
            const oracle = timeOracle(oracleFilters, .{case.shape});
            try same(result.row_count == filter_n);
            for (result.rows[0..result.row_count], 0..) |row, i| try same(integerOf(&row.cells[0]) == filter_ids[i]);
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_filter_rows\":{d},\"vector_bytes_per_row_x100\":{d},\"vector_ops_per_block\":{d},\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), stats.vector_plans, stats.vector_filter_rows, stats.vector_column_bytes * 100 / fact_rows, stats.vector_ops / @max(stats.vector_blocks, 1),
            });
        }
    }
}

/// Joins of t_1000000 to d_dim on d_dim.id = grp (ids 0..9 without 7, so
/// grp 7 has no row): x = id % 3, w = id. The oracle reads the dimension
/// through a 10-entry array, as the pipeline does through its key map.
const JoinShape = enum { left_group, expr_group, filtered };
var join_sums: [5]i64 = undefined;
var join_counts: [5]i64 = undefined;

fn oracleJoin(comptime shape: JoinShape) void {
    const t = &db.tables[0];
    const grp = Typed(u8).of(DB.scanColumn(t, 1));
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    // Group 3 is NULL (no dimension row), groups 0..2 are x.
    const dim_x = [10]i64{ 0, 1, 2, 0, 1, 2, 0, 3, 2, 0 };
    const dim_w = [10]i64{ 0, 1, 2, 3, 4, 5, 6, -1, 8, 9 };
    @memset(&join_sums, 0);
    @memset(&join_counts, 0);
    for (0..fact_rows) |slot| {
        const g: usize = @intCast(grp.at(slot));
        const v = val.at(slot);
        switch (shape) {
            .left_group => {
                join_counts[@intCast(dim_x[g])] += 1;
                join_sums[@intCast(dim_x[g])] += v;
            },
            .expr_group => if (g != 7) {
                join_sums[@intCast(dim_x[g])] += v * 2 + dim_w[g];
            },
            .filtered => if (g != 7 and dim_w[g] > 5) {
                join_counts[0] += 1;
                join_sums[0] += v;
            },
        }
    }
}

const Floor = enum { presence, states, range };

/// Per key (index 0..9, index 10 the absent entry): presence, the
/// j_filtered predicate's state, the j_left_group group (0 = NULL).
const floor_present = [11]u8{ 1, 1, 1, 1, 1, 1, 1, 0, 1, 1, 0 };
const floor_truth = [11]u8{ 0, 0, 0, 0, 0, 0, 1, 0, 1, 1, 0 };
const floor_group = [11]u8{ 1, 2, 3, 1, 2, 3, 1, 0, 3, 1, 0 };

fn oracleJoinFloor(comptime shape: JoinShape, comptime floor: Floor, low: i64, span: u64) void {
    const t = &db.tables[0];
    const grp = Typed(u8).of(DB.scanColumn(t, 1));
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    @memset(&join_sums, 0);
    @memset(&join_counts, 0);
    for (0..fact_rows) |slot| {
        const g = grp.at(slot);
        const index: usize = switch (floor) {
            .range => blk: {
                const offset: u64 = @bitCast(g -% low);
                break :blk @intCast(if (offset < span) offset else span);
            },
            else => @intCast(g),
        };
        const v = val.at(slot);
        switch (shape) {
            .filtered => {
                const hit: i64 = switch (floor) {
                    .presence => floor_present[index] & @intFromBool(index > 5),
                    else => floor_truth[index],
                };
                join_counts[0] += hit;
                join_sums[0] += hit * v;
            },
            .left_group => {
                const group: usize = switch (floor) {
                    .presence => if (floor_present[index] == 0) 0 else @as(usize, @intCast(index % 3)) + 1,
                    else => floor_group[index],
                };
                join_counts[group] += 1;
                join_sums[group] += v;
            },
            .expr_group => unreachable,
        }
    }
}

fn joinFloors(comptime shape: JoinShape, name: []const u8) void {
    const presence = timeOracle(oracleJoinFloor, .{ shape, Floor.presence, 0, 10 });
    const states = timeOracle(oracleJoinFloor, .{ shape, Floor.states, 0, 10 });
    const range = timeOracle(oracleJoinFloor, .{ shape, Floor.range, 0, 10 });
    const per = struct {
        fn row(ns: i64) u64 {
            return @intCast(@divTrunc(@divTrunc(ns, @as(i64, @intCast(repeat))) * 1000, @as(i64, @intCast(fact_rows))));
        }
    };
    print("{{\"floors\":\"{s}\",\"presence_ps_per_row\":{d},\"states_ps_per_row\":{d},\"range_ps_per_row\":{d}}}\n", .{ name, per.row(presence), per.row(states), per.row(range) });
}

fn joinShapes() !void {
    try exec("CREATE TABLE d_dim (id INT PRIMARY KEY, x INT NOT NULL, w INT NOT NULL)");
    try exec("INSERT INTO d_dim SELECT i, i % 3, i FROM generate_series(0, 9) i WHERE i <> 7");
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: JoinShape }{
        .{ .name = "j_left_group", .sql = "SELECT d.x, COUNT(*), SUM(t.val) FROM t_1000000 t LEFT JOIN d_dim d ON d.id = t.grp GROUP BY d.x", .shape = .left_group },
        .{ .name = "j_expr_group", .sql = "SELECT d.x, SUM(t.val * 2 + d.w) FROM t_1000000 t JOIN d_dim d ON d.id = t.grp GROUP BY d.x", .shape = .expr_group },
        .{ .name = "j_filtered", .sql = "SELECT COUNT(*), SUM(t.val) FROM t_1000000 t JOIN d_dim d ON d.id = t.grp WHERE d.w > 5", .shape = .filtered },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const stats = db.workspace.query.stream_stats;
            const oracle = timeOracle(oracleJoin, .{case.shape});
            switch (case.shape) {
                .left_group => {
                    // NULL first, then x = 0, 1, 2.
                    try same(result.row_count == 4);
                    try same(result.rows[0].cells[0] == .null_value and integerOf(&result.rows[0].cells[1]) == join_counts[3] and integerOf(&result.rows[0].cells[2]) == join_sums[3]);
                    for (result.rows[1..4], 0..) |row, x| try same(integerOf(&row.cells[0]) == @as(i64, @intCast(x)) and integerOf(&row.cells[1]) == join_counts[x] and integerOf(&row.cells[2]) == join_sums[x]);
                },
                .expr_group => {
                    try same(result.row_count == 3);
                    for (result.rows[0..3], 0..) |row, x| try same(integerOf(&row.cells[1]) == join_sums[x]);
                },
                .filtered => try same(integerOf(&result.rows[0].cells[0]) == join_counts[0] and integerOf(&result.rows[0].cells[1]) == join_sums[0]),
            }
            if (case.shape != .expr_group) joinFloors(case.shape, case.name);
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_joins\":{d},\"vector_bytes_per_row_x100\":{d},\"vector_ops_per_block\":{d},\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), stats.vector_plans, stats.vector_joins, stats.vector_column_bytes * 100 / fact_rows, stats.vector_ops / @max(stats.vector_blocks, 1),
            });
        }
    }
}

/// Stage 2.4: IN (subquery) and item E. `i_keys` holds 1,000 values of
/// `val`, one fact row each; `d_dim` (joinShapes) gives three dense ids.
const SetShape = enum { dense, bits, keys, key_join };
var set_answer: [2]i64 = .{ 0, 0 };
var set_map: [(1_000_003 + 64) / 64]u64 = undefined;

fn oracleSet(comptime shape: SetShape) void {
    const t = &db.tables[0];
    const grp = Typed(u8).of(DB.scanColumn(t, 1));
    const val = Typed(u32).of(DB.scanColumn(t, 2));
    var count: i64 = 0;
    var sum: i64 = 0;
    switch (shape) {
        .dense => {
            const mask: u64 = (1 << 6) | (1 << 8) | (1 << 9);
            for (0..fact_rows) |slot| {
                const g: u6 = @intCast(grp.at(slot));
                const hit: i64 = @intCast((mask >> g) & 1);
                count += hit;
                sum += hit * val.at(slot);
            }
        },
        .bits, .keys => {
            // The set as a bitmap over val's range, built per statement.
            @memset(&set_map, 0);
            for (1..1001) |i| {
                const v: u64 = (i * 7919) % 1_000_003;
                const key = if (shape == .bits) v else v * 997;
                if (key < 1_000_003) set_map[key / 64] |= @as(u64, 1) << @intCast(key % 64);
            }
            for (0..fact_rows) |slot| {
                const v: u64 = @intCast(val.at(slot));
                const hit: i64 = @intCast((set_map[v / 64] >> @intCast(v % 64)) & 1);
                count += hit;
                sum += hit * grp.at(slot);
            }
        },
        .key_join => {
            const key: i64 = (77 * 7919) % 1_000_003;
            for (0..fact_rows) |slot| {
                if (val.at(slot) == key) {
                    count += 1;
                    sum += grp.at(slot);
                }
            }
        },
    }
    set_answer = .{ count, sum };
}

/// Statements the pipeline declines, timed with it on (`fallback`).
fn fallbackShapes() !void {
    if (!want("fallback")) return;
    const cases = [_]struct { name: []const u8, sql: []const u8 }{
        .{ .name = "r_group_text", .sql = "SELECT name, COUNT(*) FROM t_1000000 GROUP BY name LIMIT 10" },
        .{ .name = "r_order_text", .sql = "SELECT id FROM t_1000000 ORDER BY name LIMIT 10" },
        .{ .name = "r_ilike", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE name ILIKE 'ROW-1%'" },
        .{ .name = "r_like_underscore", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE name LIKE 'row-_1%'" },
        .{ .name = "r_text_function", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE length(name) = 9" },
        .{ .name = "r_numeric_sum", .sql = "SELECT SUM(val * 1.5) FROM t_1000000" },
        .{ .name = "r_function_sum", .sql = "SELECT SUM(abs(val - 500000)) FROM t_1000000" },
        .{ .name = "r_count_distinct_text", .sql = "SELECT COUNT(DISTINCT name) FROM t_1000000 WHERE id <= 50000" },
        .{ .name = "r_in_set_raising", .sql = "SELECT SUM(val / (id - id + 1)) FROM t_1000000 WHERE val IN (SELECT v FROM i_keys)" },
        .{ .name = "r_in_correlated", .sql = "SELECT COUNT(*) FROM t_1000000 t WHERE t.val IN (SELECT k.v FROM i_keys k WHERE k.id = t.grp)" },
        .{ .name = "r_join_not_pk", .sql = "SELECT COUNT(*) FROM t_1000000 t JOIN d_dim d ON d.x = t.grp" },
        .{ .name = "r_key_join_expr", .sql = "SELECT COUNT(*) FROM i_keys k JOIN t_1000000 t ON t.val = k.v + 1 WHERE k.id = 77" },
        .{ .name = "r_window", .sql = "SELECT COUNT(*) FROM (SELECT val, ROW_NUMBER() OVER (PARTITION BY grp ORDER BY val) AS n FROM t_1000000 WHERE id <= 50000) q WHERE n < 10" },
    };
    const saved = repeat;
    repeat = @min(repeat, 3);
    defer repeat = saved;
    var bytes: usize = 0;
    for (cases) |case| {
        const ns = timeSql(case.sql, &bytes) catch |err| {
            print("{{\"query\":\"{s}\",\"error\":\"{s}\"}}\n", .{ case.name, @errorName(err) });
            continue;
        };
        const stats = db.workspace.query.stream_stats;
        const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
        print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"vector_plans\":{d},\"fallback\":true}}\n", .{
            case.name, fact_rows, per_query, per_query * 1000 / fact_rows, stats.vector_plans,
        });
    }
}

fn setShapes() !void {
    try exec("CREATE TABLE i_keys (id INT PRIMARY KEY, v INT NOT NULL)");
    try exec("INSERT INTO i_keys SELECT i, (i * 7919) % 1000003 FROM generate_series(1, 1000) i");
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: SetShape }{
        .{ .name = "i_in_dense", .sql = "SELECT COUNT(*), SUM(val) FROM t_1000000 WHERE grp IN (SELECT id FROM d_dim WHERE w > 5)", .shape = .dense },
        .{ .name = "i_in_bits", .sql = "SELECT COUNT(*), SUM(grp) FROM t_1000000 WHERE val IN (SELECT v FROM i_keys)", .shape = .bits },
        .{ .name = "i_in_keys", .sql = "SELECT COUNT(*), SUM(grp) FROM t_1000000 WHERE val IN (SELECT v * 997 FROM i_keys)", .shape = .keys },
        .{ .name = "e_key_join", .sql = "SELECT COUNT(*), SUM(t.grp) FROM i_keys k JOIN t_1000000 t ON t.val = k.v WHERE k.id = 77", .shape = .key_join },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const stats = db.workspace.query.stream_stats;
            const oracle = timeOracle(oracleSet, .{case.shape});
            try same(integerOf(&result.rows[0].cells[0]) == set_answer[0] and
                (if (result.rows[0].cells[1] == .null_value) set_answer[0] == 0 else integerOf(&result.rows[0].cells[1]) == set_answer[1]));
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            // The row path on the same statement (pipeline off), or its error.
            sql.vector_pipeline.enabled = false;
            var row_ps: u64 = 0;
            var row_error: []const u8 = "";
            if (timeSql(case.sql, &bytes)) |row_ns| {
                row_ps = @intCast(@divTrunc(@divTrunc(row_ns, @as(i64, @intCast(repeat))) * 1000, @as(i64, @intCast(fact_rows))));
            } else |err| row_error = @errorName(err);
            sql.vector_pipeline.enabled = true;
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_in_sets\":{d},\"vector_key_joins\":{d},\"matches\":{d},\"vector_bytes_per_row_x100\":{d},\"row_path_ps_per_row\":{d},\"row_path_error\":\"{s}\",\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), stats.vector_plans, stats.vector_in_sets, stats.vector_key_joins, set_answer[0], stats.vector_column_bytes * 100 / fact_rows,
                row_ps, row_error,
            });
        }
    }
}

/// The probe's text shapes. `name` ('row-' || id) is unique, past the
/// dictionary's limit: the prefix form (8 bytes per row). `tag` has 1,000
/// values: dictionary codes. The tag oracles read the codes (counts by code,
/// a match per entry); the name oracles read the prefixes.
const TextShape = enum { eq, like, group, range, between };
var text_count: i64 = 0;
var text_groups: [1000]i64 = undefined;
/// The ten smallest name prefixes (a lower bound for any prefix method of
/// GROUP BY name LIMIT 10: it still has to group the candidates).
var name_smallest: [10]u64 = undefined;

fn prefixOf(bytes: []const u8) u64 {
    var padded: [8]u8 = @splat(0);
    const n = @min(bytes.len, 8);
    @memcpy(padded[0..n], bytes[0..n]);
    return std.mem.readInt(u64, &padded, .big);
}

fn oracleName(comptime shape: TextShape) void {
    const prefixes = DB.textPrefixes(&db.tables[0], 3).?;
    text_count = 0;
    switch (shape) {
        .eq => {
            const value = prefixOf("row-777");
            for (prefixes[0..fact_rows]) |prefix| text_count += @intFromBool(prefix == value);
        },
        .like => {
            const value = prefixOf("row-1");
            const mask: u64 = ~(~@as(u64, 0) >> 40);
            for (prefixes[0..fact_rows]) |prefix| text_count += @intFromBool(prefix & mask == value);
        },
        .range => {
            const low = prefixOf("row-2");
            const high = prefixOf("row-3");
            for (prefixes[0..fact_rows]) |prefix| text_count += @intFromBool(prefix >= low and prefix < high);
        },
        .between => {
            const low = prefixOf("row-5");
            const high = prefixOf("row-6");
            for (prefixes[0..fact_rows]) |prefix| text_count += @intFromBool(prefix >= low and prefix <= high);
        },
        .group => {
            // Sorted ascending; a prefix enters only below the largest kept.
            var kept: usize = 0;
            for (prefixes[0..fact_rows]) |prefix| {
                if (kept == 10 and prefix >= name_smallest[9]) continue;
                var at = if (kept == 10) 9 else kept;
                if (kept < 10) kept += 1;
                while (at > 0 and name_smallest[at - 1] > prefix) : (at -= 1) name_smallest[at] = name_smallest[at - 1];
                name_smallest[at] = prefix;
            }
        },
    }
}

/// The ids in [1, rows] whose decimal digits start with `digit`.
fn leadingDigit(rows: usize, digit: usize) i64 {
    var total: i64 = 0;
    var span: usize = 1;
    while (digit * span <= rows) : (span *= 10) {
        const first = digit * span;
        const last = @min((digit + 1) * span - 1, rows);
        total += @intCast(last - first + 1);
    }
    return total;
}

fn oracleText(comptime shape: TextShape) void {
    if (shape == .range or shape == .between) return;
    const t = &db.tables[0];
    const view = DB.textCodes(t, 4).?;
    var matches: [1024]bool = undefined;
    for (0..view.count) |code| {
        const bytes = view.text(code);
        matches[code] = switch (shape) {
            .eq => std.mem.eql(u8, bytes, "tag-777"),
            .like => std.mem.startsWith(u8, bytes, "tag-1"),
            .group => true,
            .range, .between => false,
        };
    }
    text_count = 0;
    @memset(text_groups[0..view.count], 0);
    for (view.codes[0..fact_rows]) |code| {
        if (shape == .group) text_groups[code] += 1 else text_count += @intFromBool(matches[code]);
    }
}

fn textShapes() !void {
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: TextShape, unique: bool }{
        .{ .name = "x_eq_name", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE name = 'row-777'", .shape = .eq, .unique = true },
        .{ .name = "x_like_name", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE name LIKE 'row-1%'", .shape = .like, .unique = true },
        .{ .name = "x_group_name", .sql = "SELECT name, COUNT(*) FROM t_1000000 GROUP BY name LIMIT 10", .shape = .group, .unique = true },
        .{ .name = "x_range_name", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE name >= 'row-2' AND name < 'row-3'", .shape = .range, .unique = true },
        .{ .name = "x_between_name", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE name BETWEEN 'row-5' AND 'row-6'", .shape = .between, .unique = true },
        .{ .name = "x_eq_tag", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE tag = 'tag-777'", .shape = .eq, .unique = false },
        .{ .name = "x_like_tag", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE tag LIKE 'tag-1%'", .shape = .like, .unique = false },
        .{ .name = "x_group_tag", .sql = "SELECT tag, COUNT(*) FROM t_1000000 GROUP BY tag LIMIT 10", .shape = .group, .unique = false },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const stats = db.workspace.query.stream_stats;
            const oracle = if (case.unique) timeOracle(oracleName, .{case.shape}) else timeOracle(oracleText, .{case.shape});
            if (case.unique) switch (case.shape) {
                // The ten smallest names, one row each.
                .group => {
                    try same(result.row_count == 10);
                    for (result.rows[0..10], 0..) |row, k| {
                        try same(prefixOf(row.cells[0].text.slice()) == name_smallest[k] and integerOf(&row.cells[1]) == 1);
                    }
                },
                .eq => try same(integerOf(&result.rows[0].cells[0]) == text_count and text_count == @intFromBool(fact_rows >= 777)),
                .like => try same(integerOf(&result.rows[0].cells[0]) == text_count and text_count == leadingDigit(fact_rows, 1)),
                .range => try same(integerOf(&result.rows[0].cells[0]) == text_count and text_count == leadingDigit(fact_rows, 2)),
                // 'row-6' itself is the one name past the 5s.
                .between => try same(integerOf(&result.rows[0].cells[0]) == text_count and text_count == leadingDigit(fact_rows, 5) + 1),
            };
            if (!case.unique) switch (case.shape) {
                .group => {
                    // The first ten tags in text order: all have counts.
                    try same(result.row_count == 10);
                    const view = DB.textCodes(&db.tables[0], 4).?;
                    for (result.rows[0..10]) |row| {
                        const text = row.cells[0].text.slice();
                        const code = for (0..view.count) |k| {
                            if (std.mem.eql(u8, view.text(k), text)) break k;
                        } else return error.OracleMismatch;
                        try same(integerOf(&row.cells[1]) == text_groups[code]);
                    }
                },
                .range, .between => unreachable,
                else => try same(integerOf(&result.rows[0].cells[0]) == text_count),
            };
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_code_predicates\":{d},\"vector_text_groups\":{d},\"vector_bytes_per_row_x100\":{d},\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), stats.vector_plans, stats.vector_code_predicates, stats.vector_text_groups, stats.vector_column_bytes * 100 / fact_rows,
            });
        }
    }
}

fn vectorShapes() !void {
    if (want("vector")) try vectorFixedCost();
    const cases = [_]struct { name: []const u8, sql: []const u8, shape: VectorShape }{
        .{ .name = "v_sum_expr", .sql = "SELECT SUM(val * 2 + grp) FROM t_1000000", .shape = .sum_expr },
        .{ .name = "v_sum_case", .sql = "SELECT SUM(CASE WHEN grp = 3 THEN val ELSE 0 END) FROM t_1000000", .shape = .sum_case },
        .{ .name = "v_count_or", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE grp = 3 OR val > 990000", .shape = .count_or },
        .{ .name = "v_count_plus", .sql = "SELECT COUNT(*) FROM t_1000000 WHERE val + 0 > 990000", .shape = .count_plus },
        .{ .name = "v_min_max", .sql = "SELECT MIN(val), MAX(val) FROM t_1000000", .shape = .min_max },
        .{ .name = "v_filtered_expr", .sql = "SELECT SUM(val * 2 + grp) FROM t_1000000 WHERE grp = 3 AND val > 500000", .shape = .filtered_expr },
        .{ .name = "v_avg_mod", .sql = "SELECT AVG(val % 7) FROM t_1000000", .shape = .avg_mod },
    };
    var bytes: usize = 0;
    inline for (cases) |case| {
        if (want(case.name) or want("vector")) {
            const ns = try timeSql(case.sql, &bytes);
            const vector_plans = db.workspace.query.stream_stats.vector_plans;
            const vector_bytes = db.workspace.query.stream_stats.vector_column_bytes;
            const vector_ops = db.workspace.query.stream_stats.vector_ops;
            const vector_blocks = db.workspace.query.stream_stats.vector_blocks;
            const vector_gathered = db.workspace.query.stream_stats.vector_gathered;
            const oracle = timeOracle(oracleVector, .{case.shape});
            // The answer: first column (and the second for MIN/MAX).
            const cells = result.rows[0].cells;
            switch (case.shape) {
                .min_max => try same(integerOf(&cells[0]) == vector_answer[0] and integerOf(&cells[1]) == vector_answer[1]),
                .avg_mod => {},
                else => try same(integerOf(&cells[0]) == vector_answer[0]),
            }
            const per_query: u64 = @intCast(@divTrunc(ns, @as(i64, @intCast(repeat))));
            const oracle_query: u64 = @intCast(@divTrunc(oracle, @as(i64, @intCast(repeat))));
            print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"executor_over_oracle_x100\":{d},\"vector_plans\":{d},\"vector_bytes_per_row_x100\":{d},\"vector_ops_per_block\":{d},\"vector_blocks\":{d},\"vector_gathered_batches\":{d},\"checked\":true}}\n", .{
                case.name, fact_rows, per_query, per_query * 1000 / fact_rows, oracle_query, oracle_query * 1000 / fact_rows,
                per_query * 100 / @max(oracle_query, 1), vector_plans, vector_bytes * 100 / fact_rows, vector_ops / @max(vector_blocks, 1), vector_blocks, vector_gathered,
            });
        }
    }
}

// ---- checks of the SQL answers -------------------------------------------------

fn checkRegion() !void {
    try same(result.row_count == 5);
    for (region_order, 0..) |region, row| {
        const cells = result.rows[row].cells;
        try same(std.mem.eql(u8, textOf(&cells[0]).?, regions[region - 1]));
        try same(integerOf(&cells[1]) == totals.rows[region] and integerOf(&cells[2]) == totals.a[region] and integerOf(&cells[3]) == totals.b[region]);
    }
}

fn checkRegionMonth() !void {
    var row: usize = 0;
    for (region_order) |region| for (0..24) |month| {
        const group = region * 24 + month;
        if (grid_rows[group] == 0) continue;
        const cells = result.rows[row].cells;
        var name: [7]u8 = "2025-01".*;
        name[3] = @intCast('5' + month / 12);
        name[5] = @intCast('0' + (month % 12 + 1) / 10);
        name[6] = @intCast('0' + (month % 12 + 1) % 10);
        const expected: []const u8 = &name;
        try same(std.mem.eql(u8, textOf(&cells[0]).?, regions[region - 1]) and std.mem.eql(u8, textOf(&cells[1]).?, expected));
        try same(integerOf(&cells[2]) == grid_rows[group] and integerOf(&cells[3]) == grid_a[group] and integerOf(&cells[4]) == grid_b[group]);
        row += 1;
    };
    try same(result.row_count == row);
}

fn checkCategory(rank: bool) !void {
    try same(result.row_count == 20);
    for (0..20) |row| {
        const category = row + 1;
        var distinct: i64 = 0;
        for (seen[category]) |word| distinct += @popCount(word);
        const cells = result.rows[row].cells;
        try same(integerOf(&cells[1]) == totals.rows[category] and integerOf(&cells[2]) == distinct and integerOf(&cells[3]) == totals.b[category]);
        if (rank) {
            var position: i64 = 1;
            for (1..21) |other| position += @intFromBool(totals.b[other] > totals.b[category]);
            try same(integerOf(&cells[4]) == position);
        }
    }
}

fn checkProducts(share: bool) !void {
    try same(result.row_count == 10);
    var grand: i128 = 0;
    for (big_totals[1..1001]) |value| grand += value;
    var previous: i128 = std.math.maxInt(i128);
    var previous_key: usize = 0;
    for (result.rows[0..10]) |row| {
        const key: usize = @intCast(integerOf(&row.cells[0]));
        try same(integerOf(&row.cells[1]) == product_units[key] and integerOf(&row.cells[2]) == big_totals[key]);
        try same(big_totals[key] < previous or (big_totals[key] == previous and key > previous_key));
        if (share) {
            // ROUND(100.0 * revenue / total, 4), half away from zero.
            const expected = @divFloor(big_totals[key] * 2_000_000 + grand, 2 * grand);
            try same(scaledOf(&row.cells[3], 4) == expected);
        }
        previous = big_totals[key];
        previous_key = key;
    }
    var better: usize = 0;
    for (1..1001) |key| better += @intFromBool(big_totals[key] > previous or (big_totals[key] == previous and key <= previous_key));
    try same(better == 10);
}

fn checkSegment(rollup: bool) !void {
    var row: usize = 0;
    var grand_rows: i64 = 0;
    var grand_total: i128 = 0;
    for (0..4) |segment| {
        var segment_rows: i64 = 0;
        var segment_total: i128 = 0;
        for (0..4) |band| {
            const group = segment * 4 + band;
            const cells = result.rows[row].cells;
            try same(std.mem.eql(u8, textOf(&cells[0]).?, segments[segment]) and integerOf(&cells[1]) == @as(i128, @intCast(band * 5)));
            try same(integerOf(&cells[2]) == totals.rows[group] and integerOf(&cells[3]) == totals.b[group]);
            if (rollup) try same(scaledOf(&cells[4], 2) == @divFloor(totals.b[group] * 200 + totals.rows[group], 2 * totals.rows[group]));
            segment_rows += totals.rows[group];
            segment_total += totals.b[group];
            row += 1;
        }
        if (rollup) {
            const cells = result.rows[row].cells;
            try same(cells[1] == .null_value and integerOf(&cells[2]) == segment_rows and integerOf(&cells[3]) == segment_total);
            row += 1;
        }
        grand_rows += segment_rows;
        grand_total += segment_total;
    }
    if (rollup) {
        const cells = result.rows[row].cells;
        try same(cells[0] == .null_value and cells[1] == .null_value and integerOf(&cells[2]) == grand_rows and integerOf(&cells[3]) == grand_total);
        row += 1;
    }
    try same(result.row_count == row);
}

fn checkHighValue(threshold: i128, average: bool) !void {
    var customers: [4]i64 = @splat(0);
    var sales_count: [4]i64 = @splat(0);
    var best: [4]i128 = @splat(0);
    var sum: [4]i128 = @splat(0);
    for (1..customer_count + 1) |key| {
        if (big_rows[key] == 0 or big_totals[key] <= threshold) continue;
        const segment = segment_of[key];
        customers[segment] += 1;
        sales_count[segment] += big_rows[key];
        best[segment] = @max(best[segment], big_totals[key]);
        sum[segment] += big_totals[key];
    }
    var row: usize = 0;
    for (0..4) |segment| {
        if (customers[segment] == 0) continue;
        const cells = result.rows[row].cells;
        try same(std.mem.eql(u8, textOf(&cells[0]).?, segments[segment]));
        try same(integerOf(&cells[1]) == customers[segment] and integerOf(&cells[2]) == sales_count[segment] and integerOf(&cells[3]) == best[segment]);
        if (average) try same(scaledOf(&cells[4], 2) == @divFloor(sum[segment] * 200 + customers[segment], 2 * customers[segment]));
        row += 1;
    }
    try same(result.row_count == row);
}

fn checkStore() !void {
    var row: usize = 0;
    for (1..21) |category| {
        if (totals.rows[category] == 0) continue;
        const cells = result.rows[row].cells;
        try same(integerOf(&cells[1]) == totals.rows[category] and integerOf(&cells[2]) == totals.a[category] and integerOf(&cells[3]) == totals.b[category]);
        row += 1;
    }
    try same(result.row_count == row);
}

fn checkTopN() !void {
    const t = &db.tables[0];
    try same(result.row_count == top_count);
    for (result.rows[0..result.row_count], 0..) |row, rank| {
        try same(integerOf(&row.cells[0]) == DB.scanValue(t, 0, top_slots[rank]) and integerOf(&row.cells[1]) == top_values[rank]);
    }
}

fn checkFilter() !void {
    const t = &db.tables[0];
    try same(result.row_count == filter_count);
    // The SQL result keeps physical order; compare as sets of (id, val).
    for (result.rows[0..result.row_count]) |row| {
        const id = integerOf(&row.cells[0]);
        const found = for (filter_hits[0..filter_count]) |slot| {
            if (DB.scanValue(t, 0, slot) == id) break DB.scanValue(t, 2, slot) == integerOf(&row.cells[1]);
        } else false;
        try same(found);
    }
}

// ---- timing --------------------------------------------------------------------

var repeat: usize = 5;
/// Optional third argument: run only the query of this name (profiles).
var only_buffer: [64]u8 = undefined;
var only: []const u8 = "";
fn want(name: []const u8) bool {
    return only.len == 0 or std.mem.eql(u8, only, name);
}

/// Integers only (the runtime's formatter prints no floats): per-query
/// nanoseconds, picoseconds per row, scan bytes per row in hundredths and the
/// executor/oracle ratio in hundredths.
fn report(name: []const u8, rows: usize, executor_ns: i64, executor_bytes: usize, oracle_ns: i64, oracle_bytes: usize) void {
    const per_query: u64 = @intCast(@divTrunc(executor_ns, @as(i64, @intCast(repeat))));
    const oracle_query: u64 = @intCast(@divTrunc(oracle_ns, @as(i64, @intCast(repeat))));
    print("{{\"query\":\"{s}\",\"rows\":{d},\"executor_ns\":{d},\"executor_ps_per_row\":{d},\"executor_scan_bytes_per_row_x100\":{d},\"oracle_ns\":{d},\"oracle_ps_per_row\":{d},\"oracle_bytes_per_row_x100\":{d},\"executor_over_oracle_x100\":{d},\"projected_maps\":{d},\"narrow_folds\":{d},\"top_rows\":{d},\"compact_folds\":{d},\"checked\":true}}\n", .{
        name, rows, per_query, per_query * 1000 / rows, executor_bytes * 100 / rows, oracle_query, oracle_query * 1000 / rows,
        oracle_bytes * 100, per_query * 100 / @max(oracle_query, 1),
        db.workspace.query.stream_stats.projected_maps, db.workspace.query.stream_stats.narrow_folds, db.workspace.query.stream_stats.top_rows, db.workspace.query.stream_stats.compact_folds,
    });
}

/// Times `repeat` executions of `source` after one warm run; returns the
/// warm run's scan bytes through `bytes`.
fn timeSql(source: []const u8, bytes: *usize) !i64 {
    try exec(source);
    bytes.* = db.workspace.query.stream_stats.scan_bytes + db.workspace.query.read_stats.scan_bytes;
    const began = sig.os.clockMonotonicNs();
    for (0..repeat) |_| db.execute(source, &result) catch |err| return err;
    const elapsed = sig.os.clockMonotonicNs() - began;
    if (profiling) try profileSql(source);
    try exec(source);
    return @intCast(elapsed);
}

/// `profile` (fourth argument): the vector pipeline's cycles per row by
/// operation for the statement just timed (time-stamp counter, x86-64),
/// and the whole scan's, over `repeat` more runs.
var profiling = false;

fn profileSql(source: []const u8) !void {
    // A ZPM without the hook: nothing to profile.
    if (comptime @hasDecl(sql.vector_pipeline, "profile_cycles")) {
        const vp = sql.vector_pipeline;
        vp.profile_cycles = @splat(0);
        vp.profile_block_cycles = 0;
        vp.profile_blocks = 0;
        vp.profile = true;
        defer vp.profile = false;
        for (0..repeat) |_| try exec(source);
        const runs_rows: u64 = @as(u64, repeat) * fact_rows;
        var out: [2048]u8 = undefined;
        var at: usize = 0;
        const head = sig.fmt.bufPrint(out[at..], "{{\"profile\":\"{s}\",\"scan_cycles_per_row_x100\":{d},\"ops\":{{", .{ source[0..@min(source.len, 60)], vp.profile_block_cycles * 100 / @max(runs_rows, 1) }) catch return;
        at += head.len;
        var first = true;
        inline for (@typeInfo(vp.OpCode).@"enum".field_names, 0..) |name, index| {
            const total = vp.profile_cycles[index];
            if (total != 0) {
                const piece = sig.fmt.bufPrint(out[at..], "{s}\"{s}\":{d}", .{ if (first) "" else ",", name, total * 100 / @max(runs_rows, 1) }) catch return;
                at += piece.len;
                first = false;
            }
        }
        const tail = sig.fmt.bufPrint(out[at..], "}}}}\n", .{}) catch return;
        at += tail.len;
        write(out[0..at]);
    }
}

fn timeOracle(comptime f: anytype, args: anytype) i64 {
    @call(.auto, f, args);
    const began = sig.os.clockMonotonicNs();
    for (0..repeat) |_| @call(.auto, f, args);
    return @intCast(sig.os.clockMonotonicNs() - began);
}

fn star(full: bool) !void {
    try load(full);
    if (!dense()) return error.OracleNeedsDenseFacts;
    dimensions();
    for (&month_of_day, 0..) |*month, day| month.* = @intCast(monthOf(day));
    var day_base: i64 = 0;
    {
        // Day offset 0 is the smallest published DATE.
        day_base = sales().scan_codec[Sales.day].low;
    }
    print("{{\"suite\":\"{s}\",\"rows\":{d},\"widths\":[{d},{d},{d},{d},{d},{d},{d}]}}\n", .{ if (full) "sales-full" else "sales-subset", fact_rows,
        width(Sales.product), width(Sales.store), width(Sales.customer), width(Sales.day), width(Sales.quantity), width(Sales.discount), width(Sales.amount) });
    const S = 1;
    const P = 2;
    const C = 2;
    const D = 2;
    const Q = 1;
    const X = 1;
    const A = 4;
    if (width(Sales.store) != S or width(Sales.product) != P or width(Sales.customer) != C or width(Sales.day) != D or
        width(Sales.quantity) != Q or width(Sales.discount) != X or width(Sales.amount) != A) return error.UnexpectedWidths;
    var bytes: usize = 0;
    var ns: i64 = 0;
    var oracle: i64 = 0;

    if (want("s1_region")) {
        ns = try timeSql("SELECT r.name AS region, COUNT(*) AS sales, SUM(s.quantity) AS units, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN stores st ON st.id = s.store_id JOIN regions r ON r.id = st.region_id GROUP BY r.name ORDER BY region", &bytes);
        oracle = timeOracle(oracleRegion, .{ S, Q, A });
        try checkRegion();
        report("s1_region", fact_rows, ns, bytes, oracle, S + Q + A);
    }

    if (want("s2_category")) {
        ns = try timeSql("SELECT c.name AS category, COUNT(*) AS sales, COUNT(DISTINCT s.customer_id) AS customers, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN products p ON p.id = s.product_id JOIN categories c ON c.id = p.category_id GROUP BY c.name ORDER BY c.name", &bytes);
        oracle = timeOracle(oracleCategory, .{ P, C, A });
        try checkCategory(false);
        report("s2_category", fact_rows, ns, bytes, oracle, P + C + A);
    }

    if (want("s3_top_products")) {
        ns = try timeSql("WITH product_revenue AS (SELECT product_id, SUM(quantity) AS units, SUM(amount_cents) AS revenue_cents FROM sales GROUP BY product_id) SELECT product_id, units, revenue_cents FROM product_revenue ORDER BY revenue_cents DESC, product_id LIMIT 10", &bytes);
        oracle = timeOracle(oracleProducts, .{ P, Q, A });
        try checkProducts(false);
        report("s3_top_products", fact_rows, ns, bytes, oracle, P + Q + A);
    }

    if (want("s4_segment_discount")) {
        ns = try timeSql("SELECT cu.segment, s.discount_pct, COUNT(*) AS sales, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN customers cu ON cu.id = s.customer_id GROUP BY cu.segment, s.discount_pct ORDER BY cu.segment, s.discount_pct", &bytes);
        oracle = timeOracle(oracleSegment, .{ C, X, A });
        try checkSegment(false);
        report("s4_segment_discount", fact_rows, ns, bytes, oracle, C + X + A);
    }

    const threshold: i128 = if (full) 1900000 else 380000;
    var text: [1024]u8 = undefined;
    if (want("s5_high_value_customers")) {
        ns = try timeSql(try sig.fmt.bufPrint(&text, "WITH customer_totals AS (SELECT customer_id, COUNT(*) AS sales, SUM(amount_cents) AS total_cents FROM sales GROUP BY customer_id) SELECT cu.segment, COUNT(*) AS customers, SUM(ct.sales) AS sales, MAX(ct.total_cents) AS max_total_cents FROM customer_totals ct JOIN customers cu ON cu.id = ct.customer_id WHERE ct.total_cents > {d} GROUP BY cu.segment ORDER BY cu.segment", .{threshold}), &bytes);
        oracle = timeOracle(oracleCustomers, .{ C, A });
        try checkHighValue(threshold, false);
        report("s5_high_value_customers", fact_rows, ns, bytes, oracle, C + A);
    }

    if (want("s6_store_category_mix")) {
        ns = try timeSql("SELECT c.name AS category, COUNT(*) AS sales, SUM(s.quantity) AS units, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN products p ON p.id = s.product_id JOIN categories c ON c.id = p.category_id WHERE s.store_id = 17 AND s.sale_date BETWEEN DATE '2025-03-01' AND DATE '2025-08-31' GROUP BY c.name ORDER BY c.name", &bytes);
        oracle = timeOracle(oracleStore, .{ S, D, P, Q, A, 17, day_base + 59, day_base + 242 });
        try checkStore();
        report("s6_store_category_mix", fact_rows, ns, bytes, oracle, S + D + P + Q + A);
    }

    // The full suite's six queries over the same facts.
    if (want("q1_region_month")) {
        ns = try timeSql("SELECT r.name AS region, to_char(s.sale_date, 'YYYY-MM') AS sale_month, COUNT(*) AS sales, SUM(s.quantity) AS units, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN stores st ON st.id = s.store_id JOIN regions r ON r.id = st.region_id GROUP BY r.name, to_char(s.sale_date, 'YYYY-MM') ORDER BY region, sale_month", &bytes);
        oracle = timeOracle(oracleRegionMonthOnce, .{ S, D, Q, A, day_base });
        try checkRegionMonth();
        report("q1_region_month", fact_rows, ns, bytes, oracle, S + D + Q + A);
    }

    if (want("q2_category_rank")) {
        ns = try timeSql("SELECT c.name AS category, COUNT(*) AS sales, COUNT(DISTINCT s.customer_id) AS customers, SUM(s.amount_cents) AS revenue_cents, RANK() OVER (ORDER BY SUM(s.amount_cents) DESC) AS revenue_rank FROM sales s JOIN products p ON p.id = s.product_id JOIN categories c ON c.id = p.category_id GROUP BY c.name ORDER BY c.name", &bytes);
        oracle = timeOracle(oracleCategory, .{ P, C, A });
        try checkCategory(true);
        report("q2_category_rank", fact_rows, ns, bytes, oracle, P + C + A);
    }

    if (want("q3_top_products")) {
        ns = try timeSql("WITH product_revenue AS (SELECT product_id, SUM(quantity) AS units, SUM(amount_cents) AS revenue_cents FROM sales GROUP BY product_id) SELECT product_id, units, revenue_cents, ROUND(100.0 * revenue_cents / SUM(revenue_cents) OVER (), 4) AS pct_of_total FROM product_revenue ORDER BY revenue_cents DESC, product_id LIMIT 10", &bytes);
        oracle = timeOracle(oracleProducts, .{ P, Q, A });
        try checkProducts(true);
        report("q3_top_products", fact_rows, ns, bytes, oracle, P + Q + A);
    }

    if (want("q4_segment_discount_rollup")) {
        ns = try timeSql("SELECT cu.segment, s.discount_pct, COUNT(*) AS sales, SUM(s.amount_cents) AS revenue_cents, ROUND(AVG(s.amount_cents), 2) AS avg_sale_cents FROM sales s JOIN customers cu ON cu.id = s.customer_id GROUP BY ROLLUP (cu.segment, s.discount_pct) ORDER BY cu.segment NULLS LAST, s.discount_pct NULLS LAST", &bytes);
        oracle = timeOracle(oracleSegment, .{ C, X, A });
        try checkSegment(true);
        report("q4_segment_discount_rollup", fact_rows, ns, bytes, oracle, C + X + A);
    }

    if (want("q5_high_value_customers")) {
        ns = try timeSql(try sig.fmt.bufPrint(&text, "WITH customer_totals AS (SELECT customer_id, COUNT(*) AS sales, SUM(amount_cents) AS total_cents FROM sales GROUP BY customer_id) SELECT cu.segment, COUNT(*) AS customers, SUM(ct.sales) AS sales, MAX(ct.total_cents) AS max_total_cents, ROUND(AVG(ct.total_cents), 2) AS avg_total_cents FROM customer_totals ct JOIN customers cu ON cu.id = ct.customer_id WHERE ct.total_cents > {d} GROUP BY cu.segment ORDER BY cu.segment", .{threshold}), &bytes);
        oracle = timeOracle(oracleCustomers, .{ C, A });
        try checkHighValue(threshold, true);
        report("q5_high_value_customers", fact_rows, ns, bytes, oracle, C + A);
    }
}

fn oracleRegionMonthOnce(comptime S: usize, comptime D: usize, comptime Q: usize, comptime A: usize, day_base: i64) void {
    @memset(&grid_rows, 0);
    @memset(&grid_a, 0);
    @memset(&grid_b, 0);
    oracleRegionMonth(S, D, Q, A, day_base);
}

fn filter() !void {
    try loadFilter();
    const t = &db.tables[0];
    const G = 1;
    const V = 4;
    print("{{\"suite\":\"size-scaling\",\"rows\":{d},\"widths\":[{d},{d},{d}]}}\n", .{ fact_rows, t.scan_codec[0].width, t.scan_codec[1].width, t.scan_codec[2].width });
    if (t.scan_codec[1].width != G or t.scan_codec[2].width != V) return error.UnexpectedWidths;
    var bytes: usize = 0;
    if (want("s1000000_filter")) {
        const ns = try timeSql("SELECT id, val FROM t_1000000 WHERE grp = 3 AND val > 990000", &bytes);
        const oracle = timeOracle(oracleFilter, .{ G, V, 3, 990000 });
        try checkFilter();
        // Information floor: val (4 bytes) everywhere, grp only where val passed.
        report("s1000000_filter", fact_rows, ns, bytes, oracle, V + G);
    }
    try vectorShapes();
    try groupShapes();
    try topShapes();
    try filterShapes();
    try joinShapes();
    try setShapes();
    try fallbackShapes();
    try textShapes();
    if (want("s1000000_topn")) {
        const topn_ns = try timeSql("SELECT id, val FROM t_1000000 ORDER BY val DESC LIMIT 10", &bytes);
        const topn_oracle = timeOracle(oracleTopN, .{V});
        try checkTopN();
        report("s1000000_topn", fact_rows, topn_ns, bytes, topn_oracle, V);
    }
    try resultPath();
}

/// The PostgreSQL wire session over this database, without sockets: the
/// server-side cost of a query and of its returned rows (executor result
/// rows plus DataRow encoding into the send buffer).
const WireDb = struct {
    pub const Result = DB.Result;
    status: u8 = 'I',
    pub fn execute(self: *WireDb, source: []const u8, out: *Result) !void {
        _ = self;
        try db.execute(source, out);
    }
    pub fn beginTransaction(self: *WireDb) !void {
        self.status = 'T';
    }
    pub fn commitTransaction(self: *WireDb) !void {
        self.status = 'I';
    }
    pub fn rollbackTransaction(self: *WireDb) !void {
        self.status = 'I';
    }
    pub fn failTransaction(self: *WireDb) void {
        if (self.status == 'T') self.status = 'E';
    }
    pub fn transactionStatus(self: *WireDb) u8 {
        return self.status;
    }
};
const Wire = pg.Session(WireDb);
var wire_db: WireDb = .{};
var wire: Wire = .{};

fn packet(out: []u8, tag: u8, body: []const u8) []const u8 {
    out[0] = tag;
    std.mem.writeInt(u32, out[1..5], @intCast(body.len + 4), .big);
    @memcpy(out[5..][0..body.len], body);
    return out[0 .. 5 + body.len];
}

/// Server time of one simple Query, best of `repeat` (after one warm run).
fn wireQuery(source: []const u8, output: []u8, rows: *usize, bytes: *usize) !u64 {
    var message: [512]u8 = undefined;
    var body: [480]u8 = undefined;
    @memcpy(body[0..source.len], source);
    body[source.len] = 0;
    const frame = packet(&message, 'Q', body[0 .. source.len + 1]);
    var best: u64 = ~@as(u64, 0);
    for (0..repeat + 1) |round| {
        const began = sig.os.clockMonotonicNs();
        const reply = try wire.handle(&wire_db, frame, output);
        const elapsed: u64 = @intCast(sig.os.clockMonotonicNs() - began);
        if (reply.consumed != frame.len or reply.close) return error.WireFailed;
        var count: usize = 0;
        var at: usize = 0;
        while (at + 5 <= reply.written) {
            if (output[at] == 'D') count += 1;
            if (output[at] == 'E') return error.WireFailed;
            at += 1 + std.mem.readInt(u32, output[at + 1 ..][0..4], .big);
        }
        rows.* = count;
        bytes.* = reply.written;
        if (round != 0) best = @min(best, elapsed);
    }
    return best;
}

fn resultPath() !void {
    var output_region = try pages.reserve(try Wire.responseCapacityFor(4096));
    defer output_region.close();
    var result_region = try pages.reserve(try DB.Result.rowBytes(4096));
    defer result_region.close();
    try wire.result.bindMemory(result_region.bytes, 4096);
    var startup: [64]u8 = undefined;
    const fields = "user\x00bench\x00\x00";
    std.mem.writeInt(u32, startup[0..4], @intCast(8 + fields.len), .big);
    std.mem.writeInt(u32, startup[4..8], 196608, .big);
    @memcpy(startup[8..][0..fields.len], fields);
    const ready = try wire.handle(&wire_db, startup[0 .. 8 + fields.len], output_region.bytes);
    if (ready.close) return error.WireFailed;
    // The per-cell DataRow encoder, then batches (ZPM pg.batch_rows).
    for ([_]bool{ false, true }) |batch| {
        pg.batch_rows = batch;
        try resultPathOnce(output_region.bytes, batch);
    }
    pg.batch_rows = true;
}

fn resultPathOnce(output: []u8, batch: bool) !void {
    var rows: usize = 0;
    var bytes: usize = 0;
    // The same scan returning ~1,000 rows, one row, and 2,000 rows.
    const listed = try wireQuery("SELECT id, val FROM t_1000000 WHERE grp = 3 AND val > 990000", output, &rows, &bytes);
    const listed_rows = rows;
    const listed_bytes = bytes;
    const counted = try wireQuery("SELECT COUNT(*) FROM t_1000000 WHERE grp = 3 AND val > 990000", output, &rows, &bytes);
    const executor_listed = try timeSqlBest("SELECT id, val FROM t_1000000 WHERE grp = 3 AND val > 990000");
    const executor_counted = try timeSqlBest("SELECT COUNT(*) FROM t_1000000 WHERE grp = 3 AND val > 990000");
    const per_row = (listed -| counted) / @max(listed_rows - 1, 1);
    const encode_per_row = ((listed -| executor_listed) -| (counted -| executor_counted)) / @max(listed_rows - 1, 1);
    print("{{\"result_path\":\"s1000000_filter\",\"batch_rows\":{},\"rows\":{d},\"wire_bytes\":{d},\"server_ns\":{d},\"count_server_ns\":{d},\"executor_ns\":{d},\"count_executor_ns\":{d},\"server_ns_per_returned_row\":{d},\"encode_ns_per_returned_row\":{d}}}\n", .{
        batch, listed_rows, listed_bytes, listed, counted, executor_listed, executor_counted, per_row, encode_per_row });
}

/// Best single execution of `repeat` (after one warm run).
fn timeSqlBest(source: []const u8) !u64 {
    try exec(source);
    var best: u64 = ~@as(u64, 0);
    for (0..repeat) |_| {
        const began = sig.os.clockMonotonicNs();
        try db.execute(source, &result);
        best = @min(best, @as(u64, @intCast(sig.os.clockMonotonicNs() - began)));
    }
    return best;
}

pub fn main(init: std.process.Init.Minimal) !void {
    var args_buffer: [4096]u8 = undefined;
    var args = sig.process.Argv_Iterator.init(init.args.vector, &args_buffer);
    _ = try args.next();
    // The iterator reuses its buffer: decide the mode before the next argument.
    const mode = (try args.next()) orelse "subset";
    const full = std.mem.eql(u8, mode, "full");
    const filtering = std.mem.eql(u8, mode, "filter") or std.mem.eql(u8, mode, "filter400k");
    if (std.mem.eql(u8, mode, "filter400k")) filter_rows = 400_000;
    if (try args.next()) |text| repeat = try sig.fmt.parseInt(usize, text, 10);
    if (try args.next()) |text| {
        const n = @min(text.len, only_buffer.len);
        @memcpy(only_buffer[0..n], text[0..n]);
        only = only_buffer[0..n];
    }
    if (try args.next()) |text| profiling = std.mem.eql(u8, text, "profile");
    const facts: usize = if (full) 5_000_000 else 1_000_000;
    var budgets: [16]DB.TableBudget = @splat(.{ .rows = 1, .versions = 2 });
    budgets[0] = .{ .rows = facts + 64, .versions = facts + 65536, .integral_row_words = if (filtering) 0 else 6 };
    if (filtering) {
        // Small tables for the vector pipeline's fixed cost.
        budgets[1] = .{ .rows = 512, .versions = 1024 };
        // i_keys (1,000 rows) is table 2 or 5, after the fixed-cost tables.
        budgets[2] = .{ .rows = 1024, .versions = 2048 };
        budgets[3] = .{ .rows = 128, .versions = 256 };
        budgets[4] = .{ .rows = 64, .versions = 128 };
        budgets[5] = .{ .rows = 1024, .versions = 2048 };
    }
    if (!filtering) {
        budgets[1] = .{ .rows = 64, .versions = 128 };
        budgets[2] = .{ .rows = 256, .versions = 512 };
        budgets[3] = .{ .rows = 64, .versions = 128 };
        budgets[4] = .{ .rows = 1024, .versions = 2048 };
        budgets[5] = .{ .rows = 50000, .versions = 100000 };
    }
    const refs = try DB.queryReferenceCount(65536);
    var storage = try pages.reserve(try DB.backingBytesFor(budgets, refs));
    defer storage.close();
    try db.bindMemoryFor(storage.bytes, budgets, refs);
    var workspace = try pages.reserve(try DB.queryWorkspaceBytes(65536));
    defer workspace.close();
    try db.bindWorkspaceMemory(workspace.bytes, 65536);
    var output = try pages.reserve(try DB.Result.rowBytes(4096));
    defer output.close();
    try result.bindMemory(output.bytes, 4096);
    if (filtering) try filter() else try star(full);
}
