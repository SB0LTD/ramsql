//! Service lifecycle (OPERATIONS.md "Service lifecycle"): shutdown requests,
//! the readiness and stopping lines, systemd notification, the Windows
//! service status, the pid file and the `--health` probe. Signals, console
//! events and the Service Control Manager are ZPM's (process_lifecycle);
//! the server's shutdown itself is in server.sig (shuttingDown).
const std = @import("std");
const sig = @import("sig");
const control = @import("process_lifecycle");
const tcp = @import("tcp_server");
const tcp_client = @import("tcp_client");
const disk = @import("db_file");

pub const requested = control.requested;

/// The shutdown request that arrived first (SIGTERM, CTRL_BREAK_EVENT,
/// SERVICE_CONTROL_STOP, ...), for the monitor events.
pub fn requestName() []const u8 {
    return control.eventName(control.event());
}

fn stderr(bytes: []const u8) void {
    sig.io.File.stderr().writeStreamingAll(.{}, bytes) catch {};
}

/// Console and service handlers; a second console signal exits at once.
pub fn install(service: bool) !void {
    try control.install(.{
        .console_session_events = !service,
        .immediate_status = 1,
        .immediate_notice = "ramsql: second shutdown request: exiting immediately (the next start recovers from the WAL)\n",
    });
}

/// NOTIFY_SOCKET (systemd Type=notify), copied at startup.
var notify_socket_buffer: [108]u8 = undefined;
var notify_socket: ?[]const u8 = null;

pub fn setNotifySocket(path: []const u8) void {
    if (path.len == 0 or path.len > notify_socket_buffer.len) return;
    @memcpy(notify_socket_buffer[0..path.len], path);
    notify_socket = notify_socket_buffer[0..path.len];
}

fn systemd(state: []const u8) void {
    const path = notify_socket orelse return;
    control.systemdNotify(path, state) catch stderr("ramsql: NOTIFY_SOCKET notification failed\n");
}

/// Every listener is bound: say so once (stderr, systemd READY=1, service
/// RUNNING). A supervisor or script waits for this line.
pub fn ready() void {
    stderr("ramsql: ready to accept connections\n");
    systemd("READY=1");
    control.serviceReady();
}

/// The first loop to see a shutdown request: before sessions are ended.
pub fn stopping(sessions: usize) void {
    var line: [160]u8 = undefined;
    stderr(std.fmt.bufPrint(&line, "ramsql: shutdown requested ({s}): no new connections, ending {d} session(s)\n", .{ control.eventName(control.event()), sessions }) catch "ramsql: shutdown requested\n");
    systemd("STOPPING=1");
    control.serviceStopping(30000);
}

/// After the server returned: listeners closed, reactors and the checkpoint
/// worker joined, the WAL closed.
pub fn stopped() void {
    if (control.requested()) stderr("ramsql: shutdown complete\n");
}

// ── pid file ────────────────────────────────────────────────────────────────

var pid_path_buffer: [4096]u8 = undefined;
var pid_path: ?[]const u8 = null;

/// Created exclusively (an existing file, e.g. from a crashed or second
/// instance, fails startup) with the process id and a newline.
pub fn createPidFile(path: []const u8) !void {
    if (path.len == 0 or path.len > pid_path_buffer.len) return error.InvalidServerOptions;
    var file = disk.File.createExclusive(path) catch |err| {
        stderr("ramsql: cannot create the pid file (exclusive create): ");
        stderr(path);
        stderr("\n       an existing file belongs to a running server or one that did not shut down cleanly; check, then remove it\n");
        return err;
    };
    defer file.close();
    var text: [32]u8 = undefined;
    try file.appendAll(try std.fmt.bufPrint(&text, "{d}\n", .{control.processId()}));
    try file.sync();
    @memcpy(pid_path_buffer[0..path.len], path);
    pid_path = pid_path_buffer[0..path.len];
}

pub fn removePidFile() void {
    const path = pid_path orelse return;
    pid_path = null;
    disk.remove(path) catch stderr("ramsql: pid file could not be removed\n");
}

// ── Windows service ─────────────────────────────────────────────────────────

pub const serviceRun = control.serviceRun;
pub const redirectStandardStreams = control.redirectStandardStreams;

// ── health probe ────────────────────────────────────────────────────────────

pub const HealthOptions = struct {
    address: [4]u8 = .{ 127, 0, 0, 1 },
    port: u16 = 5432,
    timeout_ms: u32 = 3000,
    user: []const u8 = "ramsql",
};

pub const Health = enum { accepting, rejecting, no_response };

/// Like pg_isready: a PostgreSQL StartupMessage needs no credentials. Any
/// authentication request, or an error other than "cannot connect now" or
/// "shutting down", proves the server is accepting sessions. Nothing
/// authenticates; the probe sends Terminate and closes.
pub fn probe(options: HealthOptions, detail: *[64]u8) Health {
    detail.* = @splat(0);
    tcp.init() catch return .no_response;
    defer tcp.deinit();
    const started = monotonicMs();
    const socket = tcp_client.connect(options.address, options.port, options.timeout_ms) catch |err| {
        copyDetail(detail, @errorName(err));
        return .no_response;
    };
    defer tcp.close(socket);
    var startup: [256]u8 = undefined;
    var len: usize = 8;
    inline for (.{ "user", "", "application_name", "ramsql-health" }, 0..) |part, index| {
        const value = if (index == 1) options.user else part;
        if (len + value.len + 2 > startup.len) return .no_response;
        @memcpy(startup[len..][0..value.len], value);
        len += value.len;
        startup[len] = 0;
        len += 1;
    }
    startup[len] = 0;
    len += 1;
    std.mem.writeInt(u32, startup[0..4], @intCast(len), .big);
    std.mem.writeInt(u32, startup[4..8], 196608, .big);
    if (!exchange(socket, startup[0..len], started, options.timeout_ms)) {
        copyDetail(detail, "SendFailed");
        return .no_response;
    }
    var reply: [1024]u8 = undefined;
    var have: usize = 0;
    while (true) {
        if (have >= 5) {
            const length = std.mem.readInt(u32, reply[1..5], .big);
            if (reply[0] == 'R') {
                _ = exchange(socket, &.{ 'X', 0, 0, 0, 4 }, monotonicMs(), 100);
                return .accepting;
            }
            if (reply[0] != 'E' or length < 4) {
                copyDetail(detail, "unexpected reply");
                return .no_response;
            }
            if (have >= length + 1 or have == reply.len) {
                const code = errorCode(reply[5..@min(have, length + 1)]);
                copyDetail(detail, code);
                return if (std.mem.eql(u8, code, "57P03") or std.mem.eql(u8, code, "57P01")) .rejecting else .accepting;
            }
        }
        const spent = monotonicMs() -| started;
        if (spent >= options.timeout_ms) {
            copyDetail(detail, "timed out");
            return .no_response;
        }
        const got = tcp.recv(socket, reply[have..]) catch {
            copyDetail(detail, "ReceiveFailed");
            return .no_response;
        };
        if (got) |count| {
            if (count == 0) {
                copyDetail(detail, "connection closed");
                return .no_response;
            }
            have += count;
            continue;
        }
        var readable = [1]bool{true};
        var writable = [1]bool{false};
        _ = tcp.waitMasked(tcp.invalid_socket, &.{socket}, &readable, &writable, @intCast(@min(options.timeout_ms - spent, 100))) catch return .no_response;
    }
}

fn errorCode(fields: []const u8) []const u8 {
    var index: usize = 0;
    while (index < fields.len and fields[index] != 0) {
        const kind = fields[index];
        const end = std.mem.indexOfScalarPos(u8, fields, index + 1, 0) orelse return "";
        if (kind == 'C') return fields[index + 1 .. end];
        index = end + 1;
    }
    return "";
}

fn copyDetail(detail: *[64]u8, text: []const u8) void {
    const n = @min(text.len, detail.len);
    @memcpy(detail[0..n], text[0..n]);
}

fn exchange(socket: tcp.Socket, bytes: []const u8, started: u64, timeout_ms: u32) bool {
    var sent: usize = 0;
    while (sent < bytes.len) {
        const spent = monotonicMs() -| started;
        if (spent >= timeout_ms) return false;
        const count = tcp.send(socket, bytes[sent..]) catch return false;
        if (count) |n| {
            sent += n;
            continue;
        }
        var readable = [1]bool{false};
        var writable = [1]bool{true};
        _ = tcp.waitMasked(tcp.invalid_socket, &.{socket}, &readable, &writable, @intCast(@min(timeout_ms - spent, 100))) catch return false;
    }
    return true;
}

fn monotonicMs() u64 {
    return @intCast(@divTrunc(sig.os.clockMonotonicNs(), std.time.ns_per_ms));
}

/// IPv4 dotted quad, or "localhost".
pub fn parseAddress(text: []const u8) ?[4]u8 {
    if (std.mem.eql(u8, text, "localhost")) return .{ 127, 0, 0, 1 };
    var out: [4]u8 = undefined;
    var parts = std.mem.splitScalar(u8, text, '.');
    var count: usize = 0;
    while (parts.next()) |part| {
        if (count == 4 or part.len == 0 or part.len > 3) return null;
        out[count] = std.fmt.parseInt(u8, part, 10) catch return null;
        count += 1;
    }
    return if (count == 4) out else null;
}
