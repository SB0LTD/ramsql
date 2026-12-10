//! --listen-addresses: the addresses the PostgreSQL, MySQL and TDS listeners
//! bind, in PostgreSQL's listen_addresses form. A comma list of literal IPv4
//! or IPv6 addresses, `localhost` (127.0.0.1 and ::1) or `*` (every IPv4 and
//! IPv6 address: 0.0.0.0 and an IPv6-only ::). A lone `::` without any IPv4
//! entry is dual-stack. The default stays 127.0.0.1. The ::1 and :: halves of
//! `localhost` and `*` are skipped when the host has no IPv6; a literal
//! address that cannot be bound always fails startup. Fixed capacity, no
//! allocation; host names other than localhost are not resolved.
const std = @import("std");
const tcp = @import("tcp_server");

/// Listener addresses after `localhost` and `*` expand.
pub const max_addresses = 8;
/// One listener per address and protocol (PostgreSQL, MySQL, TDS).
pub const max_listeners = 3 * max_addresses;

pub const Entry = struct {
    address: tcp.Address,
    /// IPv6 entries are IPv6-only unless dual-stack (a lone `::`).
    ipv6_only: bool = true,
    /// The IPv6 half of `localhost` or `*`: skipped where IPv6 is unavailable.
    optional: bool = false,
};

pub const List = struct {
    entries: [max_addresses]Entry = undefined,
    len: usize = 0,

    pub const default: List = blk: {
        var list: List = .{};
        // A native SB0 image has no loopback interface: its one interface is
        // the device's (QEMU user networking forwards to it), so it binds
        // that by default and --insecure-local stays refused.
        list.entries[0] = .{ .address = if (@import("builtin").os.tag == .sb0) .any_ipv4 else .loopback_ipv4 };
        list.len = 1;
        break :blk list;
    };

    pub fn slice(self: *const List) []const Entry {
        return self.entries[0..self.len];
    }

    /// Every address is a loopback address (127.0.0.0/8 or ::1).
    pub fn loopbackOnly(self: *const List) bool {
        for (self.slice()) |entry| if (!entry.address.isLoopback()) return false;
        return true;
    }

    fn add(self: *List, entry: Entry) error{InvalidListenAddresses}!void {
        for (self.slice()) |existing| if (existing.address.eql(entry.address)) return error.InvalidListenAddresses;
        if (self.len == max_addresses) return error.InvalidListenAddresses;
        self.entries[self.len] = entry;
        self.len += 1;
    }
};

pub fn parse(text: []const u8) error{InvalidListenAddresses}!List {
    var list: List = .{};
    var items = std.mem.splitScalar(u8, text, ',');
    while (items.next()) |raw| {
        const item = std.mem.trim(u8, raw, " \t");
        if (item.len == 0) return error.InvalidListenAddresses;
        if (std.mem.eql(u8, item, "*")) {
            try list.add(.{ .address = .any_ipv4 });
            try list.add(.{ .address = .any_ipv6, .optional = true });
        } else if (std.ascii.eqlIgnoreCase(item, "localhost")) {
            try list.add(.{ .address = .loopback_ipv4 });
            try list.add(.{ .address = .loopback_ipv6, .optional = true });
        } else {
            try list.add(.{ .address = tcp.Address.parse(item) orelse return error.InvalidListenAddresses });
        }
    }
    if (list.len == 0) return error.InvalidListenAddresses;
    var has_ipv4 = false;
    for (list.slice()) |entry| has_ipv4 = has_ipv4 or entry.address.family == .ipv4;
    for (list.entries[0..list.len]) |*entry| {
        // A wildcard already holds every address of its family on the port:
        // another address of that family could never bind beside it.
        if (entry.address.isUnspecified()) for (list.slice()) |other| {
            if (other.address.family == entry.address.family and !other.address.isUnspecified())
                return error.InvalidListenAddresses;
        };
        // A lone :: serves IPv4 too (dual-stack), unless IPv4 is listed.
        if (entry.address.family == .ipv6 and entry.address.isUnspecified() and !has_ipv4) entry.ipv6_only = false;
    }
    // The first listener is the protocol's primary one: keep it required.
    if (list.entries[0].optional) return error.InvalidListenAddresses;
    return list;
}

/// JSON array of the configured addresses, e.g. ["0.0.0.0","::"].
pub fn writeJson(list: *const List, buffer: []u8) error{NoSpaceLeft}![]const u8 {
    var end: usize = 0;
    if (buffer.len < 2) return error.NoSpaceLeft;
    buffer[0] = '[';
    end = 1;
    for (list.slice(), 0..) |entry, index| {
        if (index != 0) {
            if (end == buffer.len) return error.NoSpaceLeft;
            buffer[end] = ',';
            end += 1;
        }
        if (end == buffer.len) return error.NoSpaceLeft;
        buffer[end] = '"';
        end += 1;
        end += (try entry.address.format(buffer[end..])).len;
        if (buffer.len - end < 2) return error.NoSpaceLeft;
        buffer[end] = '"';
        end += 1;
    }
    if (end == buffer.len) return error.NoSpaceLeft;
    buffer[end] = ']';
    return buffer[0 .. end + 1];
}
