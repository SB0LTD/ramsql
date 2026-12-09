//! Owns one caller-backed TLS transport per client slot: PostgreSQL after
//! SSLRequest, MySQL after its SSLRequest packet, and TDS either inside
//! PRELOGIN packets (TDS 7.x: the handshake records travel as PRELOGIN
//! payloads, then TLS records go directly on the socket) or from the first
//! byte (TDS 8 strict, ALPN "tds/8.0"). PostgreSQL 17+ clients may also
//! start TLS directly (sslnegotiation=direct); that path requires ALPN
//! "postgresql", as PostgreSQL does.
const std = @import("std");
const sig = @import("sig");
const pg = @import("postgres");
const tcp = @import("tcp_server");
const tls = @import("postgres_tls_stream");

const record_plaintext_bytes = 16384;
const max_leaf_bytes = 16384;
const flight_bytes = max_leaf_bytes + 512;
const cipher_output_bytes = @max(tls.record_capacity, flight_bytes + 512);
const Identity = @typeInfo(@typeInfo(@TypeOf(tls.Stream.init)).@"fn".param_types[0].?).pointer.child;

pub const Credentials = struct {
    certificate: [max_leaf_bytes + 1]u8 = undefined,
    chain: [1][]const u8 = undefined,
    identity: Identity = undefined,
    endpoint_bytes: [64]u8 = undefined,
    endpoint_len: usize = 0,

    pub fn load(self: *Credentials, certificate_path: []const u8, key_path: []const u8) !void {
        const length = try readFile(certificate_path, &self.certificate);
        if (length == 0 or length > max_leaf_bytes) return error.InvalidTlsCertificate;
        var key: [33]u8 = undefined;
        defer std.crypto.secureZero(u8, &key);
        if (try readFile(key_path, &key) != 32) return error.InvalidTlsPrivateKey;
        self.chain[0] = self.certificate[0..length];
        self.identity = try Identity.init(&self.chain, key[0..32]);
        self.endpoint_len = (try tls.serverEndpointDigest(self.chain[0], &self.endpoint_bytes)).len;
    }

    pub fn endpoint(self: *const Credentials) []const u8 {
        return self.endpoint_bytes[0..self.endpoint_len];
    }

    pub fn close(self: *Credentials) void {
        std.crypto.secureZero(u8, std.mem.asBytes(&self.identity));
    }
};

fn readFile(path: []const u8, buffer: []u8) !usize {
    const file = try sig.io.Dir.cwd().openFile(.{}, path, .{});
    defer file.close(.{});
    var reader = file.reader(.{}, &.{});
    return reader.interface.readSliceShort(buffer);
}

/// How a connection reaches its TLS handshake.
pub const Framing = enum {
    /// PostgreSQL: SSLRequest prefix, "S", then TLS.
    postgres,
    /// MySQL after SSLRequest; TDS 8 strict: TLS records from the start.
    direct,
    /// TDS 7.x: handshake records wrapped in PRELOGIN packets.
    tds_prelogin,
};

const tds_alpn = "tds/8.0";
const postgres_alpn = "postgresql";
/// A TLS record header's content type (handshake); no PostgreSQL startup
/// packet can begin with it (the length would exceed 350 MB).
const tls_handshake_record: u8 = 0x16;
const tds_header_bytes = 8;
const tds_prelogin_packet = 4096;

pub const Slot = struct {
    transport: Transport,
    receive: [tls.record_capacity]u8,
    send: [cipher_output_bytes]u8,
    hello: [32768]u8,
    flight: [flight_bytes]u8,
    plain: [record_plaintext_bytes]u8,
    wrap: [tds_prelogin_packet]u8,

    pub fn open(self: *Slot, credentials: *const Credentials) !*Transport {
        return self.openFramed(credentials, .postgres, false);
    }

    /// `tds_alpn`: offer (not require) ALPN "tds/8.0" (TDS 8 strict).
    pub fn openFramed(self: *Slot, credentials: *const Credentials, framing: Framing, alpn: bool) !*Transport {
        const buffers: tls.Buffers = .{ .receive = &self.receive, .send = &self.send, .hello = &self.hello, .flight = &self.flight };
        self.transport = .{
            // PostgreSQL: an offered ALPN must be "postgresql" (PostgreSQL 17+
            // refuses others); direct TLS later makes it required.
            .stream = if (alpn)
                try tls.Stream.initWithAlpn(&credentials.identity, buffers, .{ .protocol = tds_alpn })
            else if (framing == .postgres)
                try tls.Stream.initWithAlpn(&credentials.identity, buffers, .{ .protocol = postgres_alpn })
            else
                try tls.Stream.init(&credentials.identity, buffers),
            .plain = &self.plain,
            .wrap = &self.wrap,
            .framing = framing,
            .phase = if (framing == .postgres) .ssl_request else .handshake,
        };
        return &self.transport;
    }
};

const Phase = enum { ssl_request, gss_decline, ssl_response, handshake, open };

pub const Transport = struct {
    stream: tls.Stream,
    plain: []u8,
    wrap: []u8 = &.{},
    framing: Framing = .postgres,
    phase: Phase = .ssl_request,
    /// TDS PRELOGIN unwrapping: header bytes collected, payload bytes left
    /// in the current packet, and whether the client went to raw records.
    tds_header: [tds_header_bytes]u8 = undefined,
    tds_header_used: usize = 0,
    tds_payload_left: usize = 0,
    tds_raw: bool = false,
    wrap_start: usize = 0,
    wrap_end: usize = 0,
    wrap_packet_id: u8 = 1,
    prefix: [8]u8 = undefined,
    prefix_used: usize = 0,
    gss_declined: bool = false,
    plain_start: usize = 0,
    plain_end: usize = 0,
    peer_closed: bool = false,
    close_queued: bool = false,
    more: bool = false,

    pub fn established(self: *const Transport) bool {
        return self.phase == .open;
    }

    /// Established with nothing buffered in either direction: the session
    /// may move to another reactor (the slot itself does not move).
    pub fn quiescent(self: *const Transport) bool {
        return self.phase == .open and !self.peer_closed and !self.close_queued and !self.more and !self.stream.failed and
            self.plain_start == self.plain_end and self.stream.output().len == 0 and self.wrap_start == self.wrap_end and
            self.stream.receive_start == self.stream.receive_end;
    }

    pub fn canRead(self: *const Transport) bool {
        return self.phase != .ssl_response and self.phase != .gss_decline and !self.peer_closed and !self.stream.failed and
            self.plain_start == self.plain_end and self.stream.output().len == 0;
    }

    pub fn needsWrite(self: *const Transport) bool {
        return self.phase == .ssl_response or self.phase == .gss_decline or self.stream.output().len != 0 or
            self.wrap_start != self.wrap_end;
    }

    /// Bytes that arrived in plaintext before the switch (the start of the
    /// client's handshake) enter the TLS input as if just received.
    pub fn inject(self: *Transport, bytes: []const u8) !void {
        if (bytes.len == 0) return;
        const space = self.stream.input();
        if (bytes.len > space.len) return error.TlsInputFull;
        @memcpy(space[0..bytes.len], bytes);
        try self.stream.received(self.unwrap(space[0..bytes.len]));
    }

    /// Strip TDS PRELOGIN headers in place while the handshake is wrapped.
    /// A packet boundary that does not start with 0x12 means the client
    /// sends TLS records directly from here on (pytds sends its TLS 1.3
    /// Finished that way); from then on bytes pass through unchanged.
    fn unwrap(self: *Transport, bytes: []u8) usize {
        if (self.framing != .tds_prelogin or self.tds_raw) return bytes.len;
        var kept: usize = 0;
        var index: usize = 0;
        while (index < bytes.len) {
            if (self.tds_payload_left != 0) {
                const count = @min(self.tds_payload_left, bytes.len - index);
                std.mem.copyForwards(u8, bytes[kept..][0..count], bytes[index..][0..count]);
                kept += count;
                index += count;
                self.tds_payload_left -= count;
                continue;
            }
            if (self.tds_header_used == 0 and bytes[index] != 0x12) {
                self.tds_raw = true;
                const count = bytes.len - index;
                std.mem.copyForwards(u8, bytes[kept..][0..count], bytes[index..][0..count]);
                return kept + count;
            }
            self.tds_header[self.tds_header_used] = bytes[index];
            self.tds_header_used += 1;
            index += 1;
            if (self.tds_header_used == tds_header_bytes) {
                self.tds_header_used = 0;
                const length = @as(usize, self.tds_header[2]) * 256 + self.tds_header[3];
                // A malformed length ends the handshake as a TLS error.
                self.tds_payload_left = length -| tds_header_bytes;
            }
        }
        return kept;
    }

    pub fn receive(self: *Transport, socket: tcp.Socket) !bool {
        if (!self.canRead()) return false;
        const space = if (self.phase == .ssl_request) self.prefix[self.prefix_used..] else self.stream.input();
        if (space.len == 0) return error.TlsInputFull;
        const count = try tcp.recv(socket, space) orelse return false;
        if (count == 0) return error.EndOfStream;
        if (self.framing == .tds_prelogin) {
            const kept = self.unwrap(space[0..count]);
            if (kept != 0) try self.stream.received(kept);
            return true;
        }
        if (self.phase == .ssl_request) {
            if (self.framing == .postgres and self.prefix_used == 0 and !self.gss_declined and space[0] == tls_handshake_record) {
                // Direct TLS (PostgreSQL 17+): the ClientHello must offer
                // ALPN "postgresql" (missing_extension alert otherwise).
                self.stream.handshake.alpn.?.required = true;
                self.phase = .handshake;
                try self.inject(space[0..count]);
                return true;
            }
            self.prefix_used += count;
            if (self.prefix_used == self.prefix.len) {
                switch (pg.classifyStartup(&self.prefix)) {
                    .ssl_request => self.phase = .ssl_response,
                    .gss_request => {
                        if (self.gss_declined) return error.TlsRequired;
                        self.phase = .gss_decline;
                    },
                    else => return error.TlsRequired,
                }
            }
        } else try self.stream.received(count);
        return true;
    }

    /// Copy plaintext into the PG frame buffer. Remainders are owned by this
    /// slot, so no borrowed stream data survives a later TLS mutation.
    pub fn pull(self: *Transport, destination: []u8) !usize {
        self.more = false;
        if (self.phase == .ssl_request or self.phase == .ssl_response or self.phase == .gss_decline or self.peer_closed) return 0;
        var written: usize = 0;
        for (0..32) |_| {
            if (self.plain_start != self.plain_end) {
                const count = @min(self.plain_end - self.plain_start, destination.len - written);
                @memcpy(destination[written..][0..count], self.plain[self.plain_start..][0..count]);
                std.crypto.secureZero(u8, self.plain[self.plain_start..][0..count]);
                written += count;
                self.plain_start += count;
                if (self.plain_start != self.plain_end) break;
                self.plain_start = 0;
                self.plain_end = 0;
            }
            if (self.phase == .open and written == destination.len) break;
            switch (try self.stream.next()) {
                .need_input, .need_output => return written,
                .progress => {},
                .established => self.phase = .open,
                .close_notify => {
                    self.peer_closed = true;
                    return written;
                },
                .data => |data| {
                    const count = @min(data.len, destination.len - written);
                    @memcpy(destination[written..][0..count], data[0..count]);
                    written += count;
                    const remainder = data[count..];
                    @memcpy(self.plain[0..remainder.len], remainder);
                    self.plain_end = remainder.len;
                },
            }
        }
        self.more = true;
        return written;
    }

    pub const Flush = struct { accepted: usize = 0, sent: bool = false };

    /// Accept one protected application fragment only after any pending wire
    /// output has drained. The caller may then retire exactly accepted bytes.
    pub fn flush(self: *Transport, socket: tcp.Socket, output: []const u8, closing: bool) !Flush {
        var result: Flush = .{};
        if (self.phase == .ssl_response or self.phase == .gss_decline) {
            const accepting_ssl = self.phase == .ssl_response;
            const count = try tcp.send(socket, if (accepting_ssl) "S" else "N") orelse return result;
            if (count != 1) return error.SendFailed;
            if (accepting_ssl) {
                self.phase = .handshake;
            } else {
                self.phase = .ssl_request;
                self.gss_declined = true;
                self.prefix_used = 0;
            }
            result.sent = true;
            return result;
        }
        if (self.framing == .tds_prelogin and self.phase != .open and self.wrap_start == self.wrap_end) {
            // Handshake records leave inside PRELOGIN packets; the last
            // packet of the pending flight carries END OF MESSAGE.
            const pending = self.stream.output();
            if (pending.len != 0) {
                const count = @min(pending.len, self.wrap.len - tds_header_bytes);
                const length = count + tds_header_bytes;
                self.wrap[0..tds_header_bytes].* = .{ 0x12, @intFromBool(count == pending.len), @intCast(length >> 8), @truncate(length), 0, 0, self.wrap_packet_id, 0 };
                self.wrap_packet_id +%= 1;
                @memcpy(self.wrap[tds_header_bytes..][0..count], pending[0..count]);
                try self.stream.sent(count);
                self.wrap_start = 0;
                self.wrap_end = length;
            }
        }
        if (self.wrap_start != self.wrap_end) {
            const count = try tcp.send(socket, self.wrap[self.wrap_start..self.wrap_end]) orelse return result;
            if (count == 0) return error.SendFailed;
            self.wrap_start += count;
            if (self.wrap_start == self.wrap_end) {
                self.wrap_start = 0;
                self.wrap_end = 0;
            }
            result.sent = true;
            return result;
        }
        if (self.established() and self.stream.output().len == 0) {
            if (output.len != 0) {
                result.accepted = try self.stream.queueData(output);
            } else if (closing and !self.close_queued) {
                try self.stream.queueAlert(0);
                self.close_queued = true;
            }
        }
        const pending = self.stream.output();
        if (pending.len != 0) {
            const count = try tcp.send(socket, pending) orelse return result;
            if (count == 0) return error.SendFailed;
            try self.stream.sent(count);
            result.sent = true;
        }
        return result;
    }

    pub fn close(self: *Transport) void {
        self.stream.close();
        std.crypto.secureZero(u8, self.plain);
    }
};
