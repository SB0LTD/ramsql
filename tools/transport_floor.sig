//! Transport floor: a PostgreSQL extended-protocol server with zero engine
//! work, for measuring what the socket path alone costs (Linux only).
//!
//! It speaks just enough of the v3 protocol for the stock PostgreSQL JDBC
//! driver (startup, Parse/Bind/Describe/Execute/Sync/Close, simple Query).
//! Rows are those of dbMeter's size-scaling table t_1000000: (id, id % 10,
//! id * 7919 % 1000003, 'row-' || id). Each Parse is classified by its text:
//!   ... WHERE id = $1                  one row for the bound key (PK cases)
//!   ... WHERE grp = $1 AND val > ...   the filter case: (id, val) of every
//!                                      row of that grp with val > 990000,
//!                                      about 1,003 rows, canned at startup
//!   ... ORDER BY val DESC LIMIT 10     the top-N case: 10 canned rows
//! Every column is encoded in the format the Bind asks for (pgjdbc requests
//! binary int4 after its prepare threshold). The I/O strategy is an option,
//! so strategies compare on the same machine without rebuilding RAMSQL:
//!
//!   block   poll(timeout) + recv + send per pass (RAMSQL before #139)
//!   spin    #139: after traffic, zero-timeout probes (receive when a worker
//!           owns one socket) with sched_yield and pause pacing, then block
//!   spec    speculative non-blocking recv on every owned socket before any
//!           readiness call; block in poll only when all are empty
//!   affine  block, and pin the worker to the CPU that processed its
//!           connection's last packet (SO_INCOMING_CPU), re-read rarely
//!   uring   io_uring: one enter per pass submits the replies (CQE skipped on
//!           success) and the next receives, and waits for a completion
//!   uspin   uring, but spin on the completion ring (no system call) with
//!           yield and pause pacing before waiting in the kernel
//!
//! Usage: transport_floor --port N [--strategy S] [--workers N]
//!          [--poll-timeout-ms N (default 10 as RAMSQL; -1 infinite)]
//!          [--spin-us N] [--affine-every N]
//! Connections are assigned round-robin by slot (slot % workers), as RAMSQL
//! assigns them to reactors. No heap: all storage is static.
const std = @import("std");
const linux = std.os.linux;

const max_conns = 64;
const max_workers = 16;
const buf_bytes = 16384;
/// Room for the largest response (1,003 text rows are ~28 KB).
const out_bytes = 131072;
const max_statements = 16;

const Kind = enum { pk, filter, topn, other };

fn classify(sql: []const u8) Kind {
    if (std.mem.indexOf(u8, sql, "grp =") != null and std.mem.indexOf(u8, sql, "990000") != null) return .filter;
    if (std.mem.indexOf(u8, sql, "ORDER BY val DESC LIMIT 10") != null) return .topn;
    if (std.mem.indexOf(u8, sql, "WHERE id =") != null) return .pk;
    return .other;
}

const Statement = struct {
    name: [64]u8 = undefined,
    name_len: usize = 0,
    kind: Kind = .other,
    used: bool = false,
};

fn tableVal(id: i64) i64 {
    return @mod(id * 7919, 1000003);
}

/// Canned results, computed once at startup (static storage, no heap).
const filter_cap = 1400;
var filter_ids: [10][filter_cap]i32 = undefined;
var filter_len: [10]usize = .{0} ** 10;
var topn_ids: [10]i32 = undefined;

fn cannedResults() void {
    var top_vals: [10]i64 = .{-1} ** 10;
    var id: i64 = 1;
    while (id <= 1_000_000) : (id += 1) {
        const v = tableVal(id);
        const g: usize = @intCast(@mod(id, 10));
        if (v > 990000 and filter_len[g] < filter_cap) {
            filter_ids[g][filter_len[g]] = @intCast(id);
            filter_len[g] += 1;
        }
        if (v > top_vals[9]) {
            var at: usize = 9;
            while (at > 0 and top_vals[at - 1] < v) : (at -= 1) {
                top_vals[at] = top_vals[at - 1];
                topn_ids[at] = topn_ids[at - 1];
            }
            top_vals[at] = v;
            topn_ids[at] = @intCast(id);
        }
    }
}

const Strategy = enum { block, spin, spec, affine, uring, uspin };

const Options = struct {
    port: u16 = 55640,
    strategy: Strategy = .block,
    workers: usize = 4,
    poll_timeout_ms: i32 = 10,
    spin_ns: i64 = 200_000,
    affine_every: u32 = 4096,
};
var options: Options = .{};

const Conn = struct {
    state: std.atomic.Value(u32) = .init(0), // 0 free, 1 assigned
    fd: i32 = -1,
    started: bool = false,
    in_buf: [buf_bytes]u8 = undefined,
    in_len: usize = 0,
    out_buf: [out_bytes]u8 = undefined,
    out_len: usize = 0,
    statements: [max_statements]Statement = [_]Statement{.{}} ** max_statements,
    // Unnamed portal: its statement's kind, bound key and result formats.
    kind: Kind = .pk,
    key: i64 = 0,
    formats: [4]u8 = .{ 0, 0, 0, 0 },
    failed: bool = false,
    recv_armed: bool = false,
};
var conns: [max_conns]Conn = [_]Conn{.{}} ** max_conns;

const Stats = struct {
    requests: u64 = 0,
    recv_calls: u64 = 0,
    recv_empty: u64 = 0,
    send_calls: u64 = 0,
    waits: u64 = 0,
    probes: u64 = 0,
    yields: u64 = 0,
    enters: u64 = 0,
    pins: u64 = 0,
};

const Worker = struct {
    index: usize = 0,
    efd: i32 = -1,
    stats: Stats = .{},
    owned: [max_conns]usize = undefined,
    owned_len: usize = 0,
    last_io: i64 = 0,
    pinned_cpu: i64 = -1,
    since_pin: u32 = 0,
    ring: linux.IoUring = undefined,
    efd_value: u64 = 0,
};
var workers: [max_workers]Worker = [_]Worker{.{}} ** max_workers;

fn now() i64 {
    var ts: linux.timespec = undefined;
    _ = linux.clock_gettime(.MONOTONIC, &ts);
    return @as(i64, ts.sec) * 1_000_000_000 + ts.nsec;
}

fn put16(b: []u8, v: u16) void {
    b[0] = @intCast(v >> 8);
    b[1] = @intCast(v & 0xff);
}
fn put32(b: []u8, v: u32) void {
    b[0] = @intCast(v >> 24);
    b[1] = @intCast((v >> 16) & 0xff);
    b[2] = @intCast((v >> 8) & 0xff);
    b[3] = @intCast(v & 0xff);
}
fn get16(b: []const u8) u16 {
    return (@as(u16, b[0]) << 8) | b[1];
}
fn get32(b: []const u8) u32 {
    return (@as(u32, b[0]) << 24) | (@as(u32, b[1]) << 16) | (@as(u32, b[2]) << 8) | b[3];
}

const Out = struct {
    c: *Conn,
    start: usize = 0,
    fn begin(self: *Out, tag: u8) void {
        self.c.out_buf[self.c.out_len] = tag;
        self.start = self.c.out_len + 1;
        self.c.out_len += 5;
    }
    fn bytes(self: *Out, b: []const u8) void {
        @memcpy(self.c.out_buf[self.c.out_len..][0..b.len], b);
        self.c.out_len += b.len;
    }
    fn u16v(self: *Out, v: u16) void {
        put16(self.c.out_buf[self.c.out_len..], v);
        self.c.out_len += 2;
    }
    fn u32v(self: *Out, v: u32) void {
        put32(self.c.out_buf[self.c.out_len..], v);
        self.c.out_len += 4;
    }
    fn end(self: *Out) void {
        put32(self.c.out_buf[self.start..], @intCast(self.c.out_len - self.start));
    }
    fn msg(self: *Out, tag: u8, body: []const u8) void {
        self.begin(tag);
        self.bytes(body);
        self.end();
    }
    fn param(self: *Out, name: []const u8, value: []const u8) void {
        self.begin('S');
        self.bytes(name);
        self.bytes(&.{0});
        self.bytes(value);
        self.bytes(&.{0});
        self.end();
    }
};

const columns = [_]struct { name: []const u8, oid: u32, len: i16 }{
    .{ .name = "id", .oid = 23, .len = 4 },
    .{ .name = "grp", .oid = 23, .len = 4 },
    .{ .name = "val", .oid = 23, .len = 4 },
    .{ .name = "name", .oid = 25, .len = -1 },
};

fn rowDescription(o: *Out, kind: Kind, formats: [4]u8) void {
    // The filter and top-N cases select (id, val).
    const pair = [_]@TypeOf(columns[0]){ columns[0], columns[2] };
    const cols: []const @TypeOf(columns[0]) = if (kind == .filter or kind == .topn) &pair else &columns;
    o.begin('T');
    o.u16v(@intCast(cols.len));
    for (cols, 0..) |col, i| {
        o.bytes(col.name);
        o.bytes(&.{0});
        o.u32v(0);
        o.u16v(0);
        o.u32v(col.oid);
        o.u16v(@bitCast(col.len));
        o.u32v(0xffffffff);
        o.u16v(formats[i]);
    }
    o.end();
}

fn dataRow(o: *Out, key: i64, formats: [4]u8) void {
    const values = [3]i64{ key, @mod(key, 10), @mod(key * 7919, 1000003) };
    o.begin('D');
    o.u16v(4);
    var text: [32]u8 = undefined;
    for (values, 0..) |v, i| {
        if (formats[i] == 1) {
            o.u32v(4);
            o.u32v(@bitCast(@as(i32, @truncate(v))));
        } else {
            const s = std.fmt.bufPrint(&text, "{d}", .{v}) catch unreachable;
            o.u32v(@intCast(s.len));
            o.bytes(s);
        }
    }
    const s = std.fmt.bufPrint(&text, "row-{d}", .{key}) catch unreachable;
    o.u32v(@intCast(s.len));
    o.bytes(s);
    o.end();
}

/// One (id, val) row in the requested formats.
fn pairRow(o: *Out, id: i64, formats: [4]u8) void {
    const values = [2]i64{ id, tableVal(id) };
    o.begin('D');
    o.u16v(2);
    var text: [32]u8 = undefined;
    for (values, 0..) |v, i| {
        if (formats[i] == 1) {
            o.u32v(4);
            o.u32v(@bitCast(@as(i32, @truncate(v))));
        } else {
            const s = std.fmt.bufPrint(&text, "{d}", .{v}) catch unreachable;
            o.u32v(@intCast(s.len));
            o.bytes(s);
        }
    }
    o.end();
}

fn complete(o: *Out, rows: usize) void {
    var text: [32]u8 = undefined;
    const s = std.fmt.bufPrint(&text, "SELECT {d}\x00", .{rows}) catch unreachable;
    o.msg('C', s);
}

fn findStatement(c: *Conn, name: []const u8) ?*Statement {
    for (&c.statements) |*s| if (s.used and std.mem.eql(u8, s.name[0..s.name_len], name)) return s;
    return null;
}

fn cstring(b: []const u8, at: *usize) []const u8 {
    const start = at.*;
    while (at.* < b.len and b[at.*] != 0) at.* += 1;
    const s = b[start..at.*];
    if (at.* < b.len) at.* += 1;
    return s;
}

fn parseKey(bytes: []const u8, format: u16) i64 {
    if (format == 1) {
        if (bytes.len == 4) return @as(i32, @bitCast(get32(bytes)));
        if (bytes.len == 8) return @bitCast((@as(u64, get32(bytes[0..4])) << 32) | get32(bytes[4..8]));
        return 0;
    }
    return std.fmt.parseInt(i64, bytes, 10) catch 0;
}

/// Consume complete frames from the input buffer and append replies.
/// Returns the number of Executes answered (requests).
fn handle(c: *Conn) u64 {
    var o: Out = .{ .c = c };
    var at: usize = 0;
    var executes: u64 = 0;
    const in = c.in_buf[0..c.in_len];
    while (!c.started) {
        if (in.len - at < 8) break;
        const len = get32(in[at..][0..4]);
        if (in.len - at < len) break;
        const code = get32(in[at + 4 ..][0..4]);
        if (code == 80877103 or code == 80877104) { // SSLRequest / GSSENCRequest
            c.out_buf[c.out_len] = 'N';
            c.out_len += 1;
        } else {
            o.msg('R', &.{ 0, 0, 0, 0 });
            o.param("server_version", "16.0");
            o.param("server_encoding", "UTF8");
            o.param("client_encoding", "UTF8");
            o.param("DateStyle", "ISO, MDY");
            o.param("integer_datetimes", "on");
            o.param("standard_conforming_strings", "on");
            o.param("TimeZone", "UTC");
            o.param("IntervalStyle", "postgres");
            o.param("is_superuser", "on");
            o.param("session_authorization", "postgres");
            o.msg('K', &.{ 0, 0, 0, 1, 0, 0, 0, 2 });
            o.msg('Z', "I");
            c.started = true;
        }
        at += len;
    }
    while (in.len - at >= 5) {
        // Leave further requests unread while the output holds a large reply.
        if (c.out_len + 40000 > out_bytes) break;
        const tag = in[at];
        const len = get32(in[at + 1 ..][0..4]);
        if (in.len - at < len + 1) break;
        const body = in[at + 5 .. at + 1 + len];
        at += len + 1;
        if (c.failed and tag != 'S') continue;
        switch (tag) {
            'P' => {
                var p: usize = 0;
                const name = cstring(body, &p);
                const sql = cstring(body, &p);
                const slot = findStatement(c, name) orelse for (&c.statements) |*s| {
                    if (!s.used) break s;
                } else &c.statements[0];
                slot.used = name.len <= slot.name.len;
                slot.name_len = @min(name.len, slot.name.len);
                @memcpy(slot.name[0..slot.name_len], name[0..slot.name_len]);
                slot.kind = classify(sql);
                o.msg('1', "");
            },
            'B' => {
                var p: usize = 0;
                _ = cstring(body, &p); // portal
                const statement_name = cstring(body, &p);
                c.kind = if (findStatement(c, statement_name)) |s| s.kind else .other;
                const nfmt = get16(body[p..]);
                p += 2;
                var pfmt: u16 = 0;
                for (0..nfmt) |i| {
                    if (i == 0) pfmt = get16(body[p..]);
                    p += 2;
                }
                const nparam = get16(body[p..]);
                p += 2;
                c.key = 0;
                for (0..nparam) |i| {
                    const plen = get32(body[p..]);
                    p += 4;
                    if (plen != 0xffffffff) {
                        if (i == 0) c.key = parseKey(body[p..][0..plen], pfmt);
                        p += plen;
                    }
                }
                const nres = get16(body[p..]);
                p += 2;
                c.formats = .{ 0, 0, 0, 0 };
                for (0..nres) |i| {
                    const f: u8 = @intCast(get16(body[p..]) & 1);
                    p += 2;
                    if (nres == 1) {
                        c.formats = .{ f, f, f, f };
                    } else if (i < 4) c.formats[i] = f;
                }
                // A text column's binary format is its text bytes.
                o.msg('2', "");
            },
            'D' => {
                if (body.len > 0 and body[0] == 'S') {
                    var at_name: usize = 1;
                    const kind = if (findStatement(c, cstring(body, &at_name))) |s| s.kind else .other;
                    o.begin('t');
                    if (kind == .topn) {
                        o.u16v(0);
                    } else {
                        o.u16v(1);
                        o.u32v(23);
                    }
                    o.end();
                    rowDescription(&o, kind, .{ 0, 0, 0, 0 });
                } else rowDescription(&o, c.kind, c.formats);
            },
            'E' => {
                switch (c.kind) {
                    .filter => {
                        const g: usize = if (c.key >= 0 and c.key < 10) @intCast(c.key) else 0;
                        const n = if (c.key >= 0 and c.key < 10) filter_len[g] else 0;
                        for (filter_ids[g][0..n]) |id| pairRow(&o, id, c.formats);
                        complete(&o, n);
                    },
                    .topn => {
                        for (topn_ids) |id| pairRow(&o, id, c.formats);
                        complete(&o, topn_ids.len);
                    },
                    else => {
                        dataRow(&o, c.key, c.formats);
                        o.msg('C', "SELECT 1\x00");
                    },
                }
                executes += 1;
            },
            'S' => {
                c.failed = false;
                o.msg('Z', "I");
            },
            'C' => o.msg('3', ""),
            'H' => {},
            'Q' => {
                o.msg('C', "SET\x00");
                o.msg('Z', "I");
            },
            'X' => {
                c.in_len = 0;
                return executes;
            },
            else => {},
        }
    }
    const rest = c.in_len - at;
    if (rest != 0 and at != 0) std.mem.copyForwards(u8, c.in_buf[0..rest], c.in_buf[at..c.in_len]);
    c.in_len = rest;
    return executes;
}

fn closeConn(w: *Worker, c: *Conn) void {
    _ = w;
    if (c.fd >= 0) _ = linux.close(c.fd);
    c.fd = -1;
    c.started = false;
    c.in_len = 0;
    c.out_len = 0;
    c.recv_armed = false;
    c.state.store(0, .release);
}

/// Non-blocking receive into the connection buffer. Returns bytes received,
/// 0 for would-block, or null when the connection ended.
fn recvSome(w: *Worker, c: *Conn) ?usize {
    w.stats.recv_calls += 1;
    const rc = linux.recvfrom(c.fd, c.in_buf[c.in_len..].ptr, buf_bytes - c.in_len, 0, null, null);
    switch (linux.errno(rc)) {
        .SUCCESS => {
            if (rc == 0) return null;
            c.in_len += rc;
            return rc;
        },
        .AGAIN, .INTR => {
            w.stats.recv_empty += 1;
            return 0;
        },
        else => return null,
    }
}

fn flushOut(w: *Worker, c: *Conn) bool {
    var sent: usize = 0;
    while (sent < c.out_len) {
        w.stats.send_calls += 1;
        const rc = linux.sendto(c.fd, c.out_buf[sent..c.out_len].ptr, c.out_len - sent, linux.MSG.NOSIGNAL, null, 0);
        switch (linux.errno(rc)) {
            .SUCCESS => sent += rc,
            .AGAIN, .INTR => {
                var p = [1]linux.pollfd{.{ .fd = c.fd, .events = linux.POLL.OUT }};
                _ = linux.poll(&p, 1, 100);
            },
            else => return false,
        }
    }
    c.out_len = 0;
    return true;
}

/// Receive, answer and send for one readable connection. False: closed.
fn serviceReadable(w: *Worker, c: *Conn) bool {
    const got = recvSome(w, c) orelse return false;
    if (got == 0) return true;
    w.stats.requests += handle(c);
    w.last_io = now();
    if (c.out_len != 0 and !flushOut(w, c)) return false;
    return true;
}

fn refreshOwned(w: *Worker) void {
    w.owned_len = 0;
    var slot = w.index;
    while (slot < max_conns) : (slot += options.workers) {
        if (conns[slot].state.load(.acquire) == 1) {
            w.owned[w.owned_len] = slot;
            w.owned_len += 1;
        }
    }
}

fn drainEventfd(w: *Worker) void {
    var v: u64 = 0;
    _ = linux.read(w.efd, @ptrCast(&v), 8);
}

fn yieldPaced(w: *Worker) void {
    const before = now();
    w.stats.yields += 1;
    _ = linux.sched_yield();
    if (now() - before < 2000) {
        for (0..32) |_| std.atomic.spinLoopHint();
    }
}

fn pinToIncoming(w: *Worker) void {
    if (w.owned_len == 0) return;
    if (w.pinned_cpu >= 0 and w.since_pin < options.affine_every) {
        w.since_pin += 1;
        return;
    }
    w.since_pin = 0;
    var cpu: i32 = -1;
    var len: linux.socklen_t = @sizeOf(i32);
    const fd = conns[w.owned[0]].fd;
    if (linux.errno(linux.getsockopt(fd, linux.SOL.SOCKET, linux.SO.INCOMING_CPU, @ptrCast(&cpu), &len)) != .SUCCESS or cpu < 0) return;
    if (cpu == w.pinned_cpu) return;
    var set: linux.cpu_set_t = @splat(0);
    const bits = @bitSizeOf(usize);
    const index: usize = @intCast(cpu);
    if (index >= set.len * bits) return;
    set[index / bits] |= @as(usize, 1) << @intCast(index % bits);
    linux.sched_setaffinity(0, &set) catch return;
    w.pinned_cpu = cpu;
    w.stats.pins += 1;
}

fn pollLoop(w: *Worker) void {
    var fds: [max_conns + 1]linux.pollfd = undefined;
    while (true) {
        refreshOwned(w);
        if (options.strategy == .affine) pinToIncoming(w);
        // Speculative receives (spec) before any readiness call.
        if (options.strategy == .spec and w.owned_len != 0) {
            var any = false;
            for (w.owned[0..w.owned_len]) |slot| {
                const c = &conns[slot];
                w.stats.probes += 1;
                const before = w.stats.recv_empty;
                if (!serviceReadable(w, c)) {
                    closeConn(w, c);
                    any = true;
                } else if (w.stats.recv_empty == before) any = true;
            }
            if (any) continue;
        }
        if (options.strategy == .spin and w.owned_len != 0 and now() - w.last_io < options.spin_ns) {
            const until = w.last_io + options.spin_ns;
            var found = false;
            var first = true;
            while (!found) {
                if (!first) {
                    if (now() >= until) break;
                    yieldPaced(w);
                }
                first = false;
                w.stats.probes += 1;
                if (w.owned_len == 1) {
                    const c = &conns[w.owned[0]];
                    const before_requests = w.stats.requests;
                    if (!serviceReadable(w, c)) {
                        closeConn(w, c);
                        found = true;
                        break;
                    }
                    if (w.stats.requests != before_requests or c.in_len != 0) found = true;
                    continue;
                }
                for (w.owned[0..w.owned_len], 0..) |slot, i| fds[i] = .{ .fd = conns[slot].fd, .events = linux.POLL.IN, .revents = 0 };
                const rc = linux.poll(&fds, w.owned_len, 0);
                if (rc == 0 or linux.errno(rc) != .SUCCESS) continue;
                for (w.owned[0..w.owned_len], 0..) |slot, i| {
                    if (fds[i].revents == 0) continue;
                    if (!serviceReadable(w, &conns[slot])) closeConn(w, &conns[slot]);
                }
                found = true;
            }
            if (found) continue;
        }
        fds[0] = .{ .fd = w.efd, .events = linux.POLL.IN, .revents = 0 };
        for (w.owned[0..w.owned_len], 0..) |slot, i| fds[i + 1] = .{ .fd = conns[slot].fd, .events = linux.POLL.IN, .revents = 0 };
        w.stats.waits += 1;
        const rc = linux.poll(&fds, w.owned_len + 1, options.poll_timeout_ms);
        if (linux.errno(rc) != .SUCCESS) continue;
        if (fds[0].revents != 0) drainEventfd(w);
        for (w.owned[0..w.owned_len], 0..) |slot, i| {
            if (fds[i + 1].revents == 0) continue;
            if (!serviceReadable(w, &conns[slot])) closeConn(w, &conns[slot]);
        }
    }
}

const efd_tag: u64 = 1 << 32;

fn armRecv(w: *Worker, slot: usize) void {
    const c = &conns[slot];
    const sqe = w.ring.get_sqe() catch return;
    sqe.prep_recv(c.fd, c.in_buf[c.in_len..], 0);
    sqe.user_data = slot;
    c.recv_armed = true;
}

fn armEventfd(w: *Worker) void {
    const sqe = w.ring.get_sqe() catch return;
    sqe.prep_read(w.efd, std.mem.asBytes(&w.efd_value), 0);
    sqe.user_data = efd_tag;
}

fn uringLoop(w: *Worker) void {
    w.ring = linux.IoUring.init(256, 0) catch {
        std.debug.print("io_uring unavailable\n", .{});
        linux.exit_group(3);
    };
    armEventfd(w);
    var cqes: [64]linux.io_uring_cqe = undefined;
    while (true) {
        refreshOwned(w);
        for (w.owned[0..w.owned_len]) |slot| if (!conns[slot].recv_armed) armRecv(w, slot);
        // Spin on the completion ring (memory only) before waiting.
        if (options.strategy == .uspin and w.ring.cq_ready() == 0 and now() - w.last_io < options.spin_ns) {
            if (w.ring.sq_ready() != 0) {
                w.stats.enters += 1;
                _ = w.ring.submit() catch 0;
            }
            const until = w.last_io + options.spin_ns;
            var n: u32 = 0;
            while (w.ring.cq_ready() == 0 and now() < until) : (n += 1) {
                std.atomic.spinLoopHint();
                if (n % 64 == 63) yieldPaced(w);
            }
        }
        if (w.ring.cq_ready() == 0) {
            w.stats.enters += 1;
            _ = w.ring.submit_and_wait(1) catch 0;
        }
        const count = w.ring.copy_cqes(&cqes, 0) catch 0;
        for (cqes[0..count]) |cqe| {
            if (cqe.user_data == efd_tag) {
                armEventfd(w);
                continue;
            }
            const slot: usize = @intCast(cqe.user_data & 0xffffffff);
            const c = &conns[slot];
            if (cqe.user_data >> 33 != 0) {
                // A failed send (successful ones post no completion).
                closeConn(w, c);
                continue;
            }
            c.recv_armed = false;
            if (cqe.res <= 0) {
                closeConn(w, c);
                continue;
            }
            w.stats.recv_calls += 1;
            c.in_len += @intCast(cqe.res);
            w.stats.requests += handle(c);
            w.last_io = now();
            if (c.out_len != 0) {
                const sqe = w.ring.get_sqe() catch continue;
                sqe.prep_send(c.fd, c.out_buf[0..c.out_len], linux.MSG.NOSIGNAL);
                sqe.flags |= linux.IOSQE_CQE_SKIP_SUCCESS;
                sqe.user_data = slot | (1 << 33);
                w.stats.send_calls += 1;
                // The reply buffer must stay intact until the send runs: the
                // next request cannot arrive before the client reads it.
                c.out_len = 0;
            }
            armRecv(w, slot);
        }
    }
}

fn workerMain(w: *Worker) void {
    switch (options.strategy) {
        .uring, .uspin => uringLoop(w),
        else => pollLoop(w),
    }
}

fn statsThread() void {
    // Print per-worker counters every 5 s to stderr (diagnostic only).
    var last: [max_workers]Stats = [_]Stats{.{}} ** max_workers;
    while (true) {
        var ts: linux.timespec = .{ .sec = 5, .nsec = 0 };
        _ = linux.nanosleep(&ts, null);
        var total: Stats = .{};
        for (workers[0..options.workers], 0..) |*w, i| {
            const s = w.stats;
            inline for (@typeInfo(Stats).@"struct".field_names) |name| { @field(total, name) += @field(s, name) - @field(last[i], name); }
            last[i] = s;
        }
        if (total.requests == 0) continue;
        const r: f64 = @floatFromInt(total.requests);
        std.debug.print("requests {d} per request: recv {d:.2} recv_empty {d:.2} send {d:.2} waits {d:.2} probes {d:.2} yields {d:.2} enters {d:.2} pins {d}\n", .{
            total.requests,                                   @as(f64, @floatFromInt(total.recv_calls)) / r,
            @as(f64, @floatFromInt(total.recv_empty)) / r,    @as(f64, @floatFromInt(total.send_calls)) / r,
            @as(f64, @floatFromInt(total.waits)) / r,         @as(f64, @floatFromInt(total.probes)) / r,
            @as(f64, @floatFromInt(total.yields)) / r,        @as(f64, @floatFromInt(total.enters)) / r,
            total.pins,
        });
    }
}

fn arg(it: *usize, argv: []const [*:0]const u8) []const u8 {
    it.* += 1;
    if (it.* >= argv.len) {
        std.debug.print("missing value\n", .{});
        linux.exit_group(2);
    }
    return std.mem.span(argv[it.*]);
}

pub fn main(init: std.process.Init.Minimal) void {
    const argv = init.args.vector;
    var i: usize = 1;
    while (i < argv.len) : (i += 1) {
        const a = std.mem.span(argv[i]);
        if (std.mem.eql(u8, a, "--port")) {
            options.port = std.fmt.parseInt(u16, arg(&i, argv), 10) catch 0;
        } else if (std.mem.eql(u8, a, "--strategy")) {
            options.strategy = std.meta.stringToEnum(Strategy, arg(&i, argv)) orelse {
                std.debug.print("unknown strategy\n", .{});
                linux.exit_group(2);
            };
        } else if (std.mem.eql(u8, a, "--workers")) {
            options.workers = std.math.clamp(std.fmt.parseInt(usize, arg(&i, argv), 10) catch 1, 1, max_workers);
        } else if (std.mem.eql(u8, a, "--poll-timeout-ms")) {
            options.poll_timeout_ms = std.fmt.parseInt(i32, arg(&i, argv), 10) catch 10;
        } else if (std.mem.eql(u8, a, "--spin-us")) {
            options.spin_ns = (std.fmt.parseInt(i64, arg(&i, argv), 10) catch 200) * 1000;
        } else if (std.mem.eql(u8, a, "--affine-every")) {
            options.affine_every = std.fmt.parseInt(u32, arg(&i, argv), 10) catch 4096;
        } else {
            std.debug.print("unknown argument {s}\n", .{a});
            linux.exit_group(2);
        }
    }
    const lfd: i32 = @intCast(linux.socket(linux.AF.INET, linux.SOCK.STREAM | linux.SOCK.CLOEXEC, linux.IPPROTO.TCP));
    const one: c_int = 1;
    _ = linux.setsockopt(lfd, linux.SOL.SOCKET, linux.SO.REUSEADDR, @ptrCast(&one), @sizeOf(c_int));
    const addr: linux.sockaddr.in = .{ .port = std.mem.nativeToBig(u16, options.port), .addr = std.mem.nativeToBig(u32, 0x7f000001) };
    if (linux.errno(linux.bind(lfd, @ptrCast(&addr), @sizeOf(linux.sockaddr.in))) != .SUCCESS or
        linux.errno(linux.listen(lfd, 128)) != .SUCCESS)
    {
        std.debug.print("cannot listen on {d}\n", .{options.port});
        linux.exit_group(1);
    }
    cannedResults();
    std.debug.print("canned filter rows per grp: {any}\n", .{filter_len});
    for (workers[0..options.workers], 0..) |*w, index| {
        w.index = index;
        const uring = options.strategy == .uring or options.strategy == .uspin;
        w.efd = @intCast(linux.eventfd(0, linux.EFD.CLOEXEC | @as(u32, if (uring) 0 else linux.EFD.NONBLOCK)));
        _ = std.Thread.spawn(.{ .stack_size = 1 << 20 }, workerMain, .{w}) catch linux.exit_group(1);
    }
    _ = std.Thread.spawn(.{ .stack_size = 1 << 20 }, statsThread, .{}) catch {};
    std.debug.print("transport_floor listening on {d} strategy {s} workers {d}\n", .{ options.port, @tagName(options.strategy), options.workers });
    while (true) {
        // io_uring arms its own readiness; its sockets stay blocking.
        const nonblock: u32 = if (options.strategy == .uring or options.strategy == .uspin) 0 else linux.SOCK.NONBLOCK;
        const rc = linux.accept4(lfd, null, null, linux.SOCK.CLOEXEC | nonblock);
        if (linux.errno(rc) != .SUCCESS) continue;
        const fd: i32 = @intCast(rc);
        _ = linux.setsockopt(fd, linux.IPPROTO.TCP, linux.TCP.NODELAY, @ptrCast(&one), @sizeOf(c_int));
        var slot: ?usize = null;
        for (&conns, 0..) |*c, s| if (c.state.load(.acquire) == 0) {
            slot = s;
            break;
        };
        const s = slot orelse {
            _ = linux.close(fd);
            continue;
        };
        const c = &conns[s];
        c.fd = fd;
        c.started = false;
        c.in_len = 0;
        c.out_len = 0;
        c.failed = false;
        c.recv_armed = false;
        c.state.store(1, .release);
        const w = &workers[s % options.workers];
        const v: u64 = 1;
        _ = linux.write(w.efd, @ptrCast(&v), 8);
    }
}
