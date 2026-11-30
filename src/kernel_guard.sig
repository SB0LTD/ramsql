//! Kernel guard: the dbMeter cases' statements, run in process, so two
//! builds can be compared. Size scaling at 100,000 and 1,000,000 rows (the
//! PK lookup, the filter, top-N, the last row, fetch-all) and the sales
//! subset at 1,000,000 sales rows (the totals and s1-s6), with the dbMeter
//! data and statements (examples/size-scaling, examples/sales-agg-subset;
//! scenario parameters fixed). For each statement: the result's shape and
//! a hash of its cells, the best time of `repeat` runs, and every executor
//! counter (stream and read statistics; the vector pipeline's own counters
//! are listed apart, as they exist on one build only).
//!
//!   ramsql-kernel-guard [repeat]
const std = @import("std");
const sql = @import("sql");
const sig = @import("sig");
const pages = @import("page_region");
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
var line: [8192]u8 = undefined;
var repeat: usize = 10;

fn write(text: []const u8) void {
    sig.io.File.stdout().writeStreamingAll(.{}, text) catch {};
}

fn exec(source: []const u8) !void {
    db.execute(source, &result) catch |err| {
        var buffer: [256]u8 = undefined;
        write(sig.fmt.bufPrint(&buffer, "kernel guard: {s}: {s}\n", .{ @errorName(err), source[0..@min(source.len, 120)] }) catch return err);
        return err;
    };
}

fn load() !void {
    var text: [1024]u8 = undefined;
    for ([_]usize{ 100_000, 1_000_000 }) |rows| {
        try exec(try sig.fmt.bufPrint(&text, "CREATE TABLE t_{d} (id INT PRIMARY KEY, grp INT NOT NULL, val INT NOT NULL, name TEXT NOT NULL)", .{rows}));
        var low: usize = 1;
        while (low <= rows) : (low += 10000) try exec(try sig.fmt.bufPrint(&text,
            "INSERT INTO t_{d} SELECT i, i % 10, (i::bigint * 7919) % 1000003, 'row-' || i FROM generate_series({d}, {d}) i", .{ rows, low, @min(low + 9999, rows) }));
    }
    try exec("CREATE TABLE regions (id INT PRIMARY KEY, name TEXT NOT NULL)");
    try exec("INSERT INTO regions VALUES (1, 'North'), (2, 'South'), (3, 'East'), (4, 'West'), (5, 'Central')");
    try exec("CREATE TABLE stores (id INT PRIMARY KEY, region_id INT NOT NULL, name TEXT NOT NULL)");
    try exec("INSERT INTO stores SELECT s, s % 5 + 1, 'Store ' || s FROM generate_series(1, 200) s");
    try exec("CREATE TABLE categories (id INT PRIMARY KEY, name TEXT NOT NULL)");
    try exec("INSERT INTO categories SELECT c, 'Category ' || lpad(c::text, 2, '0') FROM generate_series(1, 20) c");
    try exec("CREATE TABLE products (id INT PRIMARY KEY, category_id INT NOT NULL, unit_price_cents INT NOT NULL)");
    try exec("INSERT INTO products SELECT p, p % 20 + 1, 100 + (p * 7919) % 10000 FROM generate_series(1, 1000) p");
    try exec("CREATE TABLE customers (id INT PRIMARY KEY, segment TEXT NOT NULL)");
    var low: usize = 1;
    while (low <= 50_000) : (low += 10000) try exec(try sig.fmt.bufPrint(&text,
        "INSERT INTO customers SELECT c, CASE c % 4 WHEN 0 THEN 'Consumer' WHEN 1 THEN 'Corporate' WHEN 2 THEN 'Home Office' ELSE 'Small Business' END FROM generate_series({d}, {d}) c", .{ low, low + 9999 }));
    try exec("CREATE TABLE sales (id BIGINT PRIMARY KEY, product_id INT NOT NULL, store_id INT NOT NULL, customer_id INT NOT NULL, sale_date DATE NOT NULL, quantity INT NOT NULL, discount_pct INT NOT NULL, amount_cents BIGINT NOT NULL)");
    low = 1;
    while (low <= 1_000_000) : (low += 10000) try exec(try sig.fmt.bufPrint(&text,
        "INSERT INTO sales SELECT i, (i * 1103515245) % 2147483647 % 1000 + 1, (i * 950706376) % 2147483647 % 200 + 1, " ++
        "(i * 742938285) % 2147483647 % 50000 + 1, DATE '2025-01-01' + ((i * 1583458089) % 2147483647 % 730)::int, " ++
        "(i * 1226874159) % 2147483647 % 7 + 1, (i * 630360016) % 2147483647 % 4 * 5, " ++
        "((i * 1226874159) % 2147483647 % 7 + 1) * (100 + (((i * 1103515245) % 2147483647 % 1000 + 1) * 7919) % 10000) * (100 - (i * 630360016) % 2147483647 % 4 * 5) / 100 " ++
        "FROM generate_series({d}::bigint, {d}) i", .{ low, @min(low + 9999, 1_000_000) }));
}

const Case = struct { name: []const u8, sql: []const u8 };

const cases = [_]Case{
    .{ .name = "s100000_pk", .sql = "SELECT id, grp, val, name FROM t_100000 WHERE id = 77777" },
    .{ .name = "s100000_filter", .sql = "SELECT id, val FROM t_100000 WHERE grp = 3 AND val > 990000" },
    .{ .name = "s100000_filter_ordered", .sql = "SELECT id, val FROM t_100000 WHERE grp = 3 AND val > 990000 ORDER BY id" },
    .{ .name = "s100000_topn", .sql = "SELECT id, val FROM t_100000 ORDER BY val DESC LIMIT 10" },
    .{ .name = "s100000_last", .sql = "SELECT id FROM t_100000 ORDER BY id DESC LIMIT 1" },
    .{ .name = "s100000_fetch_all", .sql = "SELECT id, grp, val, name FROM t_100000 WHERE id <= 4000" },
    .{ .name = "s1000000_pk", .sql = "SELECT id, grp, val, name FROM t_1000000 WHERE id = 777777" },
    .{ .name = "s1000000_filter", .sql = "SELECT id, val FROM t_1000000 WHERE grp = 3 AND val > 990000" },
    .{ .name = "s1000000_filter_ordered", .sql = "SELECT id, val FROM t_1000000 WHERE grp = 3 AND val > 990000 ORDER BY id" },
    .{ .name = "s1000000_topn", .sql = "SELECT id, val FROM t_1000000 ORDER BY val DESC LIMIT 10" },
    .{ .name = "s1000000_last", .sql = "SELECT id FROM t_1000000 ORDER BY id DESC LIMIT 1" },
    .{ .name = "sales_totals", .sql = "SELECT COUNT(*) AS row_count, SUM(amount_cents) AS revenue_cents FROM sales" },
    .{ .name = "s1_region", .sql = "SELECT r.name AS region, COUNT(*) AS sales, SUM(s.quantity) AS units, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN stores st ON st.id = s.store_id JOIN regions r ON r.id = st.region_id GROUP BY r.name ORDER BY region" },
    .{ .name = "s2_category", .sql = "SELECT c.name AS category, COUNT(*) AS sales, COUNT(DISTINCT s.customer_id) AS customers, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN products p ON p.id = s.product_id JOIN categories c ON c.id = p.category_id GROUP BY c.name ORDER BY c.name" },
    .{ .name = "s3_top_products", .sql = "WITH product_revenue AS ( SELECT product_id, SUM(quantity) AS units, SUM(amount_cents) AS revenue_cents FROM sales GROUP BY product_id ) SELECT product_id, units, revenue_cents FROM product_revenue ORDER BY revenue_cents DESC, product_id LIMIT 10" },
    .{ .name = "s4_segment_discount", .sql = "SELECT cu.segment, s.discount_pct, COUNT(*) AS sales, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN customers cu ON cu.id = s.customer_id GROUP BY cu.segment, s.discount_pct ORDER BY cu.segment, s.discount_pct" },
    .{ .name = "s5_high_value_customers", .sql = "WITH customer_totals AS ( SELECT customer_id, COUNT(*) AS sales, SUM(amount_cents) AS total_cents FROM sales GROUP BY customer_id ) SELECT cu.segment, COUNT(*) AS customers, SUM(ct.sales) AS sales, MAX(ct.total_cents) AS max_total_cents FROM customer_totals ct JOIN customers cu ON cu.id = ct.customer_id WHERE ct.total_cents > 380000 GROUP BY cu.segment ORDER BY cu.segment" },
    .{ .name = "s6_store_category_mix", .sql = "SELECT c.name AS category, COUNT(*) AS sales, SUM(s.quantity) AS units, SUM(s.amount_cents) AS revenue_cents FROM sales s JOIN products p ON p.id = s.product_id JOIN categories c ON c.id = p.category_id WHERE s.store_id = 42 AND s.sale_date BETWEEN DATE '2025-03-01' AND DATE '2025-08-31' GROUP BY c.name ORDER BY c.name" },
};

fn mix(hash: *u64, bytes: []const u8) void {
    for (bytes) |b| hash.* = (hash.* ^ b) *% 0x100000001b3;
}

/// FNV-1a over the result's cells by value: the kind, then integers, text,
/// numerics (coefficient, scale, sign) and dates; other kinds by kind alone.
fn resultHash() u64 {
    var hash: u64 = 0xcbf29ce484222325;
    for (result.rows[0..result.row_count]) |row| {
        for (row.cells[0..result.column_count]) |*cell| {
            const tag: u8 = @intFromEnum(std.meta.activeTag(cell.*));
            mix(&hash, &.{tag});
            switch (cell.*) {
                .integer => |v| mix(&hash, std.mem.asBytes(&v)),
                .date => |v| mix(&hash, std.mem.asBytes(&v)),
                .boolean => |v| mix(&hash, &.{@intFromBool(v)}),
                .text => |*t| mix(&hash, t.slice()),
                .numeric => |*n| {
                    mix(&hash, std.mem.asBytes(&n.limbs));
                    mix(&hash, std.mem.asBytes(&n.dscale));
                    mix(&hash, &.{ @intFromBool(n.negative), @intFromEnum(n.special) });
                },
                else => {},
            }
        }
    }
    return hash;
}

/// Every integer field of a statistics struct, as `"name":value` pairs; the
/// vector pipeline's own (`vector_*`) into `vector`.
fn counters(stats: anytype, out: []u8, at: *usize, vector: []u8, vector_at: *usize) void {
    const T = @TypeOf(stats);
    inline for (@typeInfo(T).@"struct".field_names) |name| {
        const value = @field(stats, name);
        if (@typeInfo(@TypeOf(value)) == .int) {
            const is_vector = comptime std.mem.startsWith(u8, name, "vector_");
            const into = if (is_vector) vector else out;
            const index = if (is_vector) vector_at else at;
            const piece = sig.fmt.bufPrint(into[index.*..], "{s}\"{s}\":{d}", .{ if (index.* == 0) "" else ",", name, value }) catch return;
            index.* += piece.len;
        }
    }
}

/// A case name prefix (second argument): only those cases.
var only: []const u8 = "";
var only_buffer: [64]u8 = undefined;

fn guard() !void {
    for (cases) |case| {
        if (!std.mem.startsWith(u8, case.name, only)) continue;
        try exec(case.sql);
        const hash = resultHash();
        const rows = result.row_count;
        // Counters of one run (a run's statistics start from zero).
        db.workspace.query.stream_stats = .{};
        db.workspace.query.read_stats = .{};
        try exec(case.sql);
        var named: [6144]u8 = undefined;
        var named_at: usize = 0;
        var vector: [1024]u8 = undefined;
        var vector_at: usize = 0;
        counters(db.workspace.query.stream_stats, &named, &named_at, &vector, &vector_at);
        counters(db.workspace.query.read_stats, &named, &named_at, &vector, &vector_at);
        var best: u64 = std.math.maxInt(u64);
        for (0..repeat) |_| {
            const began = sig.os.clockMonotonicNs();
            try exec(case.sql);
            best = @min(best, @as(u64, @intCast(sig.os.clockMonotonicNs() - began)));
        }
        const text = try sig.fmt.bufPrint(&line, "{{\"case\":\"{s}\",\"rows\":{d},\"hash\":\"{x}\",\"best_ns\":{d},\"counters\":{{{s}}},\"vector\":{{{s}}}}}\n", .{
            case.name, rows, hash, best, named[0..named_at], vector[0..vector_at],
        });
        write(text);
    }
}

pub fn main(init: std.process.Init.Minimal) !void {
    var args_buffer: [4096]u8 = undefined;
    var args = sig.process.Argv_Iterator.init(init.args.vector, &args_buffer);
    _ = try args.next();
    if (try args.next()) |text| repeat = try sig.fmt.parseInt(usize, text, 10);
    if (try args.next()) |text| {
        const n = @min(text.len, only_buffer.len);
        @memcpy(only_buffer[0..n], text[0..n]);
        only = only_buffer[0..n];
    }
    var budgets: [16]DB.TableBudget = @splat(.{ .rows = 1, .versions = 2 });
    budgets[0] = .{ .rows = 100_064, .versions = 100_064 + 4096 };
    budgets[1] = .{ .rows = 1_000_064, .versions = 1_000_064 + 65536 };
    budgets[2] = .{ .rows = 64, .versions = 128 };
    budgets[3] = .{ .rows = 256, .versions = 512 };
    budgets[4] = .{ .rows = 64, .versions = 128 };
    budgets[5] = .{ .rows = 1024, .versions = 2048 };
    budgets[6] = .{ .rows = 50_064, .versions = 50_064 + 4096 };
    budgets[7] = .{ .rows = 1_000_064, .versions = 1_000_064 + 65536 };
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
    try load();
    try guard();
}
