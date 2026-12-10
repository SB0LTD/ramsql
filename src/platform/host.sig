//! Operating-system calls the server makes outside ZPM's platform modules,
//! gathered here so server.sig itself has no per-OS code. Hosted builds
//! (Linux, Windows, macOS) behave exactly as before this file existed. Native
//! SB0 has none of these services in ZPM yet: every function degrades to its
//! documented "unknown" answer there instead of naming a hosted syscall.
//! Each one belongs in a ZPM platform module once ZPM has an SB0 backend for
//! it (sleep: worker_thread, peer address: tcp_server); then this file shrinks
//! to forwarding calls.
const std = @import("std");
const sig = @import("sig");
const builtin = @import("builtin");
const threads = @import("worker_thread");
const tcp = @import("tcp_server");

const DarwinSleep = struct {
    extern "c" fn usleep(microseconds: c_uint) c_int;
};

/// Nothing ever wakes this word: waits on it are plain bounded sleeps.
var sleep_word: std.atomic.Value(u32) = .init(0);

/// Sleep for `microseconds`, clamped to 1 µs .. 1 s. Spurious early returns
/// are allowed (callers loop on the wall clock).
pub fn sleepMicroseconds(microseconds: u64) void {
    const bounded: u64 = @max(@min(microseconds, 1000000), 1);
    if (@hasDecl(threads, "sleepMicroseconds")) {
        threads.sleepMicroseconds(bounded);
    } else if (builtin.os.tag == .linux) {
        const request: std.os.linux.timespec = .{ .sec = @intCast(bounded / 1000000), .nsec = @intCast((bounded % 1000000) * 1000) };
        _ = std.os.linux.nanosleep(&request, null);
    } else if (builtin.os.tag == .macos) {
        _ = DarwinSleep.usleep(@intCast(bounded));
    } else {
        // A bounded wait of at least 1 ms (a spin on targets without one).
        threads.waitForChange(&sleep_word, 0, @intCast(@max(bounded / 1000, 1)));
    }
}

const WinPeer = struct {
    extern "ws2_32" fn getpeername(socket: tcp.Socket, name: *anyopaque, length: *c_int) callconv(.winapi) c_int;
};

pub const Peer = struct { octets: [4]u8, port: u16 };

/// The connected IPv4 peer of `socket`, or null when it is unknown (not
/// IPv4, the call failed, or the target cannot tell).
pub fn peerIpv4(socket: tcp.Socket) ?Peer {
    if (@hasDecl(tcp, "peerIpv4")) return tcp.peerIpv4(socket);
    var octets: [4]u8 = undefined;
    var port_be: u16 = 0;
    if (builtin.os.tag == .windows) {
        var address: std.os.windows.ws2_32.sockaddr.in = .{ .port = 0, .addr = 0 };
        var length: c_int = @sizeOf(@TypeOf(address));
        if (WinPeer.getpeername(socket, @ptrCast(&address), &length) != 0 or address.family != std.os.windows.ws2_32.AF.INET) return null;
        octets = @bitCast(address.addr);
        port_be = address.port;
    } else if (builtin.os.tag == .linux) {
        var address: std.os.linux.sockaddr.in = .{ .port = 0, .addr = 0 };
        var length: std.os.linux.socklen_t = @sizeOf(@TypeOf(address));
        if (std.os.linux.errno(std.os.linux.getpeername(socket, @ptrCast(&address), &length)) != .SUCCESS or address.family != std.os.linux.AF.INET) return null;
        octets = @bitCast(address.addr);
        port_be = address.port;
    } else if (builtin.os.tag == .macos) {
        var address: std.c.sockaddr.in = .{ .port = 0, .addr = 0 };
        var length: std.c.socklen_t = @sizeOf(@TypeOf(address));
        if (std.c.getpeername(socket, @ptrCast(&address), &length) != 0 or address.family != std.c.AF.INET) return null;
        octets = @bitCast(address.addr);
        port_be = address.port;
    } else return null;
    return .{ .octets = octets, .port = std.mem.bigToNative(u16, port_be) };
}

/// Absolute spelling of a data path for operator messages; the file need not
/// exist. Falls back to `path` itself when it cannot be resolved into `out`.
/// Native SB0 has no working directory: paths name storage extents as given.
pub fn absolutePath(path: []const u8, out: *[4096]u8) []const u8 {
    if (builtin.os.tag == .windows) {
        var wide: [4096]u16 = undefined;
        var full: [4096]u16 = undefined;
        if (path.len >= wide.len) return path;
        const len = std.unicode.utf8ToUtf16Le(&wide, path) catch return path;
        wide[len] = 0;
        const bytes = std.os.windows.ntdll.RtlGetFullPathName_U(wide[0..len :0].ptr, full.len * 2, &full, null);
        if (bytes == 0 or bytes >= full.len * 2) return path;
        return out[0 .. sig.os.wideToUtf8(full[0 .. bytes / 2], out) orelse return path];
    }
    if (builtin.os.tag == .sb0) return path;
    if (path.len != 0 and path[0] == '/') return path;
    var cwd: [4096]u8 = undefined;
    const cwd_len = if (builtin.os.tag == .linux and !builtin.link_libc) blk: {
        if (std.os.linux.errno(std.os.linux.getcwd(&cwd, cwd.len)) != .SUCCESS) return path;
        break :blk std.mem.indexOfScalar(u8, &cwd, 0) orelse return path;
    } else (sig.process.getCwd(&cwd) catch return path).len;
    return sig.fs.joinPath(out, &.{ cwd[0..cwd_len], path }) catch path;
}

/// Read a small configuration file (SCRAM verifiers, TLS certificate and key)
/// into `buffer`; returns the bytes read, short only at end of file. On SB0
/// there is no file system: the name addresses a configuration extent that
/// ZPM db_file's SB0 backend serves (`readNamed`), once it exists.
pub fn readSmallFile(path: []const u8, buffer: []u8) !usize {
    if (builtin.os.tag == .sb0) {
        const disk = @import("db_file");
        if (@hasDecl(disk, "readNamed")) return disk.readNamed(path, buffer);
        return error.FileNotFound;
    }
    const file = try sig.io.Dir.cwd().openFile(.{}, path, .{});
    defer file.close(.{});
    var reader = file.reader(.{}, &.{});
    return reader.interface.readSliceShort(buffer);
}
