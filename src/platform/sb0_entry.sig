//! Native SB0X process entry for the full RamSQL server (main.sig and
//! server.sig, the code hosted builds run). Analysed only for aarch64-sb0.
//!
//! Entry contract (consolidated SB0 ABI): x0 = Boot Handoff Block (256 bytes,
//! read-only, magic "SB0H"), x1 = delegated handle table, 16-byte aligned SP.
//! There is no argv and no C runtime start.
//!
//! Options, in order of precedence:
//!  1. Runtime arguments. The BHB reserves bytes 112..256; RamSQL reads an
//!     argument block there: `args_base` (u64 at 112) and `args_size` (u64 at
//!     120) name a read-only region of NUL-terminated UTF-8 arguments, the
//!     same strings a hosted argv would carry, without the program name. The
//!     Galaxy loader fills it from `arg=` lines of APP.MFT, in order (kernel
//!     lane; zeros in a BHB mean "none", since the kernel zeroes the reserved
//!     bytes). When present they replace the baked defaults entirely, as a
//!     hosted command line does.
//!  2. Baked defaults: `sb0_args.arguments`, written by tools/build_sb0.py
//!     into the image (`--sb0-arg` there), so an image boots usefully from a
//!     disk whose manifest carries only `profile=server`.
//! Both run through main.runArguments, the hosted option parser.
const builtin = @import("builtin");
const root = @import("root");
const native = @import("sb0_stream");
const baked = @import("sb0_args");

/// Offsets inside the 256-byte Boot Handoff Block.
pub const bhb_magic: u32 = 0x53423048; // "SB0H" read as a little-endian u32
pub const bhb_args_base_offset = 112;
pub const bhb_args_size_offset = 120;
/// Largest argument block accepted (one page).
pub const max_argument_bytes = 4096;

/// Arguments in caller-owned storage, yielded as hosted argv would be.
pub const Arguments = struct {
    /// Baked defaults, used when `block` is empty.
    defaults: []const [:0]const u8 = &.{},
    /// NUL-terminated runtime arguments.
    block: []const u8 = &.{},
    index: usize = 0,
    offset: usize = 0,

    pub fn next(self: *Arguments) error{InvalidArgumentBlock}!?[:0]const u8 {
        if (self.block.len == 0) {
            if (self.index == self.defaults.len) return null;
            self.index += 1;
            return self.defaults[self.index - 1];
        }
        if (self.offset == self.block.len) return null;
        const rest = self.block[self.offset..];
        var end: usize = 0;
        while (end < rest.len and rest[end] != 0) end += 1;
        if (end == rest.len) return error.InvalidArgumentBlock; // last one unterminated
        self.offset += end + 1;
        return rest[0..end :0];
    }
};

fn readU32(bytes: [*]const u8, offset: usize) u32 {
    var value: u32 = 0;
    for (0..4) |i| value |= @as(u32, bytes[offset + i]) << @intCast(8 * i);
    return value;
}

fn readU64(bytes: [*]const u8, offset: usize) u64 {
    var value: u64 = 0;
    for (0..8) |i| value |= @as(u64, bytes[offset + i]) << @intCast(8 * i);
    return value;
}

/// The runtime argument block a BHB names, or empty. A block that is larger
/// than one page, or a BHB with the wrong magic, yields an error.
pub fn argumentBlock(bhb: ?[*]const u8) error{InvalidArgumentBlock}![]const u8 {
    const bytes = bhb orelse return &.{};
    if (readU32(bytes, 0) != bhb_magic) return error.InvalidArgumentBlock;
    const base = readU64(bytes, bhb_args_base_offset);
    const size = readU64(bytes, bhb_args_size_offset);
    if (size == 0) return &.{};
    if (base == 0 or size > max_argument_bytes) return error.InvalidArgumentBlock;
    const first: [*]const u8 = @ptrFromInt(base);
    return first[0..size];
}

fn report(prefix: []const u8, name: []const u8) void {
    native.debug(prefix);
    native.debug(name);
    native.debug("\n");
}

pub fn start(bhb: ?[*]const u8, handles: ?*const anyopaque) callconv(.c) noreturn {
    _ = handles; // ZPM's SB0 platform backends own the delegated handles.
    var arguments: Arguments = .{ .defaults = &baked.arguments };
    arguments.block = argumentBlock(bhb) catch |err| {
        report("RAMSQL-SB0X-ERROR ", @errorName(err));
        native.processExit(2);
    };
    native.debug("RAMSQL-SB0X-START\n");
    const status = root.runArguments(&arguments) catch |err| {
        report("RAMSQL-SB0X-ERROR ", @errorName(err));
        native.processExit(if (err == error.UnknownArgument or err == error.InvalidCharacter or err == error.Overflow or
            err == error.InvalidServerOptions or err == error.InvalidArgumentBlock) 2 else 1);
    };
    native.processExit(status);
}
