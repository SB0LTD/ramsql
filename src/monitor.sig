//! Operations monitoring (0.5.0 operations gate; PLAN B6.4, C7.2).
//!
//! Structured event lines on stderr, one line per event, written with a
//! single write from a fixed stack buffer (no allocation, no shared
//! buffer, no lock: lines of concurrent reactors never interleave inside
//! a line on Linux/macOS pipes and files, nor on Windows handles):
//!
//!   text: `2026-12-10T08:15:02.113Z INFO startup version=0.5.0 key=value ...`
//!   json: `{"ts":"2026-12-10T08:15:02.113Z","level":"info","event":"startup","version":"0.5.0",...}`
//!
//! `--log-level error|warning|info|debug` (default info) drops events
//! below the level; `--log-format text|json` (default text) picks the
//! shape. Values are never secrets: passwords, proofs, keys and query
//! text are not logged. Text values with spaces, quotes, `=` or control
//! bytes are double-quoted with `\"`, `\\`, `\n`, `\r`, `\t` and `\xHH`
//! escapes; bytes of invalid UTF-8 become `?` in both formats.
//!
//! The server's counters (ramsql_stat_server, `--stats-interval`) are
//! process-wide atomics here; what needs the store or the client table is
//! collected by server.sig. This file needs std only: persistence.sig and
//! the contract binaries that link it import it too.
const std = @import("std");

/// Installed by the serving process (server.run): a monotonic clock, the
/// wall clock (Unix microseconds) and the stderr writer. Without them
/// (contract binaries that link persistence.sig) nothing is written.
pub var monotonic_ns: *const fn () i64 = &noClock;
pub var unix_us: *const fn () ?i64 = &noWallClock;
pub var sink: *const fn ([]const u8) void = &noSink;

fn noClock() i64 {
    return 0;
}
fn noWallClock() ?i64 {
    return null;
}
fn noSink(_: []const u8) void {}

pub const Level = enum(u8) {
    err = 0,
    warning = 1,
    info = 2,
    debug = 3,

    fn text(self: Level) []const u8 {
        return switch (self) {
            .err => "ERROR",
            .warning => "WARNING",
            .info => "INFO",
            .debug => "DEBUG",
        };
    }

    fn json(self: Level) []const u8 {
        return switch (self) {
            .err => "error",
            .warning => "warning",
            .info => "info",
            .debug => "debug",
        };
    }
};

pub const Format = enum { text, json };

pub var level: Level = .info;
pub var format: Format = .text;
/// `--stats-interval SECONDS` in nanoseconds; 0: no periodic stats line.
pub var stats_interval_ns: i64 = 0;
/// Events are written only by a serving process (server.run sets it):
/// --capabilities, --help, backups and the CLI keep stderr as before.
pub var enabled: bool = false;

pub const max_stats_interval_s: u32 = 86400;

/// Parses one monitoring option and its value from `args`; false when
/// `arg` is not one of them.
pub fn parseOption(arg: []const u8, args: anytype) !bool {
    const which: enum { log_level, log_format, stats_interval } = if (same(arg, "--log-level")) .log_level else if (same(arg, "--log-format")) .log_format else if (same(arg, "--stats-interval")) .stats_interval else return false;
    const value = try args.next() orelse return error.InvalidServerOptions;
    switch (which) {
        .log_level => level = if (same(value, "error")) .err else if (same(value, "warning")) .warning else if (same(value, "info")) .info else if (same(value, "debug")) .debug else return error.InvalidServerOptions,
        .log_format => format = if (same(value, "text")) .text else if (same(value, "json")) .json else return error.InvalidServerOptions,
        .stats_interval => {
            const seconds = std.fmt.parseInt(u32, value, 10) catch return error.InvalidServerOptions;
            if (seconds > max_stats_interval_s) return error.InvalidServerOptions;
            stats_interval_ns = @as(i64, seconds) * std.time.ns_per_s;
        },
    }
    return true;
}

fn same(a: []const u8, b: []const u8) bool {
    return std.mem.eql(u8, a, b);
}

pub fn wants(lvl: Level) bool {
    return enabled and @intFromEnum(lvl) <= @intFromEnum(level);
}

/// One event: `fields` is a struct literal whose field names are the keys
/// (`.{ .role = name, .port = 5432 }`). Strings, integers, floats, bools,
/// enums (their tag) and optionals (omitted when null) are accepted.
pub fn event(lvl: Level, comptime name: []const u8, fields: anytype) void {
    if (!wants(lvl)) return;
    var line: Line = .{};
    line.begin(lvl, name);
    inline for (@typeInfo(@TypeOf(fields)).@"struct".field_names) |key| line.field(key, @field(fields, key));
    line.finish();
}

/// An event line in a fixed buffer. A line longer than the buffer is cut
/// at a value boundary and marked `truncated=true`.
const Line = struct {
    const capacity = 2048;
    /// Room kept for the truncation mark and the line end.
    const reserve = 32;
    bytes: [capacity]u8 = undefined,
    len: usize = 0,
    truncated: bool = false,

    fn room(self: *const Line) usize {
        return capacity - reserve - self.len;
    }

    fn put(self: *Line, text: []const u8) void {
        if (self.truncated) return;
        if (text.len > self.room()) {
            self.truncated = true;
            return;
        }
        @memcpy(self.bytes[self.len..][0..text.len], text);
        self.len += text.len;
    }

    fn begin(self: *Line, lvl: Level, name: []const u8) void {
        var stamp: [32]u8 = undefined;
        const ts = timestamp(&stamp);
        switch (format) {
            .text => {
                self.put(ts);
                self.put(" ");
                self.put(lvl.text());
                self.put(" ");
                self.put(name);
            },
            .json => {
                self.put("{\"ts\":\"");
                self.put(ts);
                self.put("\",\"level\":\"");
                self.put(lvl.json());
                self.put("\",\"event\":\"");
                self.put(name);
                self.put("\"");
            },
        }
    }

    fn field(self: *Line, comptime key: []const u8, value: anytype) void {
        const T = @TypeOf(value);
        switch (@typeInfo(T)) {
            .optional => {
                if (value) |inner| self.field(key, inner);
                return;
            },
            else => {},
        }
        const mark = self.len;
        switch (format) {
            .text => self.put(" " ++ key ++ "="),
            .json => self.put(",\"" ++ key ++ "\":"),
        }
        self.putValue(value);
        // A value cut off is dropped whole, not left half written.
        if (self.truncated) self.len = mark;
    }

    fn putValue(self: *Line, item: anytype) void {
        const T = @TypeOf(item);
        var number: [48]u8 = undefined;
        switch (@typeInfo(T)) {
            .int, .comptime_int => self.put(std.fmt.bufPrint(&number, "{d}", .{item}) catch "0"),
            .float, .comptime_float => {
                const text = std.fmt.bufPrint(&number, "{d:.3}", .{item}) catch "0";
                self.put(text);
            },
            .bool => self.put(if (item) "true" else "false"),
            .@"enum" => self.string(@tagName(item)),
            .pointer => |info| {
                if (info.size == .slice and info.child == u8) return self.string(item);
                if (info.size == .one) switch (@typeInfo(info.child)) {
                    .array => |array| if (array.child == u8) return self.string(item),
                    else => {},
                };
                @compileError("monitor: unsupported field type " ++ @typeName(T));
            },
            else => @compileError("monitor: unsupported field type " ++ @typeName(T)),
        }
    }

    fn string(self: *Line, raw: []const u8) void {
        const valid = std.unicode.utf8ValidateSlice(raw);
        switch (format) {
            .text => {
                var quote = raw.len == 0;
                for (raw) |c| {
                    if (c <= ' ' or c == '"' or c == '=' or c == '\\' or c == 0x7f) quote = true;
                }
                if (quote) self.put("\"");
                for (raw) |c| self.textByte(c, valid);
                if (quote) self.put("\"");
            },
            .json => {
                self.put("\"");
                for (raw) |c| self.jsonByte(c, valid);
                self.put("\"");
            },
        }
    }

    fn textByte(self: *Line, c: u8, valid: bool) void {
        switch (c) {
            '"' => self.put("\\\""),
            '\\' => self.put("\\\\"),
            '\n' => self.put("\\n"),
            '\r' => self.put("\\r"),
            '\t' => self.put("\\t"),
            else => if (c < 0x20 or c == 0x7f) {
                var hex: [4]u8 = undefined;
                self.put(std.fmt.bufPrint(&hex, "\\x{x:0>2}", .{c}) catch "?");
            } else if (c >= 0x80 and !valid) self.put("?") else self.put(&.{c}),
        }
    }

    fn jsonByte(self: *Line, c: u8, valid: bool) void {
        switch (c) {
            '"' => self.put("\\\""),
            '\\' => self.put("\\\\"),
            '\n' => self.put("\\n"),
            '\r' => self.put("\\r"),
            '\t' => self.put("\\t"),
            else => if (c < 0x20 or c == 0x7f) {
                var hex: [8]u8 = undefined;
                self.put(std.fmt.bufPrint(&hex, "\\u{x:0>4}", .{c}) catch "?");
            } else if (c >= 0x80 and !valid) self.put("?") else self.put(&.{c}),
        }
    }

    fn finish(self: *Line) void {
        const tail = switch (format) {
            .text => if (self.truncated) " truncated=true\n" else "\n",
            .json => if (self.truncated) ",\"truncated\":true}\n" else "}\n",
        };
        @memcpy(self.bytes[self.len..][0..tail.len], tail);
        self.len += tail.len;
        sink(self.bytes[0..self.len]);
    }
};

/// UTC wall time `YYYY-MM-DDTHH:MM:SS.mmmZ`; "-" without a wall clock.
fn timestamp(out: *[32]u8) []const u8 {
    const now_us = unix_us() orelse return "-";
    const millis = @divFloor(now_us, 1000);
    const seconds = @divFloor(millis, 1000);
    const days = @divFloor(seconds, 86400);
    const of_day: u64 = @intCast(seconds - days * 86400);
    const date = civil(days);
    return std.fmt.bufPrint(out, "{d:0>4}-{d:0>2}-{d:0>2}T{d:0>2}:{d:0>2}:{d:0>2}.{d:0>3}Z", .{
        @as(u64, @intCast(@max(date.year, 0))), date.month, date.day, of_day / 3600, (of_day / 60) % 60, of_day % 60, @as(u64, @intCast(millis - seconds * 1000)),
    }) catch "-";
}

/// Days since 1970-01-01 to a proleptic Gregorian date (H. Hinnant's
/// civil_from_days).
fn civil(days_since_epoch: i64) struct { year: i64, month: u32, day: u32 } {
    const z = days_since_epoch + 719468;
    const era = @divFloor(z, 146097);
    const doe: i64 = z - era * 146097;
    const yoe = @divFloor(doe - @divFloor(doe, 1460) + @divFloor(doe, 36524) - @divFloor(doe, 146096), 365);
    const doy = doe - (365 * yoe + @divFloor(yoe, 4) - @divFloor(yoe, 100));
    const mp = @divFloor(5 * doy + 2, 153);
    const day: u32 = @intCast(doy - @divFloor(153 * mp + 2, 5) + 1);
    const month: u32 = @intCast(if (mp < 10) mp + 3 else mp - 9);
    return .{ .year = yoe + era * 400 + @as(i64, if (month <= 2) 1 else 0), .month = month, .day = day };
}

// ---- counters ----------------------------------------------------------

const Counter = std.atomic.Value(u64);

/// Process-wide cumulative counters (ramsql_stat_server, --stats-interval).
pub const Counters = struct {
    connections_total: Counter = .init(0),
    admission_rejections: Counter = .init(0),
    auth_successes: Counter = .init(0),
    auth_failures: Counter = .init(0),
    /// Statements answered without the engine's statement path: fused
    /// detached reads and lazy transaction control (the engine counts the
    /// rest, Database.database_stats.statements).
    detached_statements: Counter = .init(0),
    wal_bytes: Counter = .init(0),
    wal_fsyncs: Counter = .init(0),
    wal_fsync_ns: Counter = .init(0),
    wal_fsync_max_ns: Counter = .init(0),
    checkpoints: Counter = .init(0),
    checkpoints_abandoned: Counter = .init(0),
    /// Last finished checkpoint (0: none yet).
    checkpoint_last_ns: Counter = .init(0),
    checkpoint_last_stall_ns: Counter = .init(0),
    checkpoint_last_unix_us: Counter = .init(0),
};

pub var counters: Counters = .{};
pub var start_monotonic_ns: i64 = 0;
/// Unix microseconds of the start; null without a wall clock.
pub var start_unix_us: ?i64 = null;

pub fn count(counter: *Counter) void {
    _ = counter.fetchAdd(1, .monotonic);
}

pub fn read(counter: *const Counter) i64 {
    return @intCast(@min(counter.load(.monotonic), std.math.maxInt(i64)));
}

/// server.run: counters start at zero with every server start.
pub fn reset() void {
    counters = .{};
    start_monotonic_ns = monotonic_ns();
    start_unix_us = unix_us();
    checkpoint = .{};
    last_refusals = 0;
    next_refusal_check = 0;
    next_stats = if (stats_interval_ns != 0) start_monotonic_ns + stats_interval_ns else std.math.maxInt(i64);
}

/// One appended WAL frame of `bytes` bytes (header, payload and trailer).
pub fn walWritten(bytes: usize) void {
    _ = counters.wal_bytes.fetchAdd(bytes, .monotonic);
}

/// One stable flush of the WAL that took `ns`.
pub fn walSynced(ns: i64) void {
    const elapsed: u64 = @intCast(@max(ns, 0));
    _ = counters.wal_fsyncs.fetchAdd(1, .monotonic);
    _ = counters.wal_fsync_ns.fetchAdd(elapsed, .monotonic);
    _ = counters.wal_fsync_max_ns.fetchMax(elapsed, .monotonic);
}

// ---- checkpoints -----------------------------------------------------

/// The rotation in progress: one at a time (inline under the writer gate,
/// or the checkpoint worker while it is busy).
const Checkpoint = struct {
    started_ns: i64 = 0,
    stall_ns: i64 = 0,
    active: bool = false,
};
var checkpoint: Checkpoint = .{};

pub const CheckpointMode = enum { inline_rotation, background };

pub fn checkpointBegin(mode: CheckpointMode, sequence: u64, image_rows: ?u64) void {
    checkpoint = .{ .started_ns = monotonic_ns(), .active = true };
    event(.info, "checkpoint_begin", .{ .mode = mode, .wal_sequence = sequence, .image_rows = image_rows });
}

/// Writers waited `ns` for the rotation (the gated phases).
pub fn checkpointStall(ns: i64) void {
    if (checkpoint.active) checkpoint.stall_ns += @max(ns, 0);
}

pub fn checkpointPublished(generation: u64) void {
    if (!checkpoint.active) return;
    checkpoint.active = false;
    const duration = @max(monotonic_ns() - checkpoint.started_ns, 0);
    count(&counters.checkpoints);
    counters.checkpoint_last_ns.store(@intCast(@max(duration, 1)), .monotonic);
    counters.checkpoint_last_stall_ns.store(@intCast(checkpoint.stall_ns), .monotonic);
    if (start_unix_us) |start| counters.checkpoint_last_unix_us.store(@intCast(start + @divFloor(monotonic_ns() - start_monotonic_ns, 1000)), .monotonic);
    event(.info, "checkpoint_publish", .{ .generation = generation, .duration_ms = ms(duration), .stall_ms = ms(checkpoint.stall_ns) });
}

pub fn checkpointAbandoned(reason: []const u8, writes_disabled: bool) void {
    if (!checkpoint.active) return;
    checkpoint.active = false;
    const duration = @max(monotonic_ns() - checkpoint.started_ns, 0);
    count(&counters.checkpoints_abandoned);
    event(if (writes_disabled) .err else .warning, "checkpoint_abandon", .{ .reason = reason, .duration_ms = ms(duration), .stall_ms = ms(checkpoint.stall_ns), .writes_disabled = writes_disabled });
}

pub fn ms(ns: i64) f64 {
    return @as(f64, @floatFromInt(ns)) / 1000000.0;
}

// ---- periodic work -----------------------------------------------------

var last_refusals: u64 = 0;
var next_refusal_check: i64 = 0;
var next_stats: i64 = std.math.maxInt(i64);
/// Memory refusals are summarized at most this often (53200 summaries).
const refusal_summary_ns: i64 = 10 * std.time.ns_per_s;

/// What a tick should do now (the server collects and logs it).
pub const Due = struct { refusals: bool = false, stats: bool = false };

/// Called by the serving loops with their clock; cheap when nothing is due.
pub fn due(now: i64) Due {
    if (!enabled) return .{};
    var out: Due = .{};
    if (now >= next_refusal_check) {
        next_refusal_check = now + refusal_summary_ns;
        out.refusals = true;
    }
    if (now >= next_stats) {
        next_stats = now + stats_interval_ns;
        out.stats = true;
    }
    return out;
}

/// The store was busy: what was due stays due and is asked for again soon.
pub fn postpone(work: Due, now: i64) void {
    const again = now + 10 * std.time.ns_per_ms;
    if (work.refusals) next_refusal_check = again;
    if (work.stats) next_stats = again;
}

/// A summary line when allocations were refused since the last one
/// (SQLSTATE 53200 / region exhaustion: memory ledger and table banks).
pub fn summarizeRefusals(total: u64) void {
    if (total <= last_refusals) return;
    const new = total - last_refusals;
    last_refusals = total;
    event(.warning, "memory_exhausted", .{ .refusals = new, .refusals_total = total, .window_s = @as(u64, @intCast(@divFloor(refusal_summary_ns, std.time.ns_per_s))) });
}
