//! Native SB0X process entry for the full RamSQL server (main.sig and
//! server.sig, the code hosted builds run). Analysed only for aarch64-sb0.
//!
//! Entry contract (consolidated SB0 ABI, ZPM `sb0_abi`): x0 = Boot Handoff
//! Block (read-only, magic "SB0H"), x1 = delegated handle table, 16-byte
//! aligned SP. There is no argv and no C runtime start. ZPM's `sb0_sys` owns
//! every trap and the BHB; this file only chooses the arguments and the stack.
//!
//! Options, in order of precedence:
//!  1. Runtime arguments: the BHB's revision-1 argument block
//!     (BootHandoffBlock.args_base/args_size, sb0_sys.arguments), the same
//!     strings a hosted argv would carry, without the program name. Galaxy
//!     fills it from the `arg=` lines of APP.MFT, in order. When present they
//!     replace the baked defaults entirely, as a hosted command line does.
//!  2. Baked defaults: `sb0_args.arguments`, written by tools/build_sb0.py
//!     into the image (`--sb0-arg` there), so an image boots usefully from a
//!     disk whose manifest carries only `profile=server`.
//! Both run through main.runArguments, the hosted option parser.
//!
//! Stack: SB0 runs SQL on the process's own thread (no worker threads), and
//! a reactor needs server.worker_stack_bytes, more than the kernel's process
//! stack (Galaxy caps it at 16 MiB). The server runs on a stack reserved from
//! ZPM page_region (kernel memory objects), as a hosted worker thread would,
//! switched to by sb0_sys.callOnStack.
const root = @import("root");
const sys = @import("sb0_sys");
const pages = @import("page_region");
const baked = @import("sb0_args");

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

fn report(prefix: []const u8, name: []const u8) void {
    sys.debugPrint(prefix);
    sys.debugPrint(name);
    sys.debugPrint("\n");
}

const Run = struct {
    arguments: Arguments,
    status: u8 = 1,
    failure: ?anyerror = null,

    fn body(raw: usize) callconv(.c) void {
        const self: *Run = @ptrFromInt(raw);
        self.status = root.runArguments(&self.arguments) catch |err| {
            self.failure = err;
            return;
        };
    }
};

pub fn start(_: ?*const anyopaque, _: ?*const anyopaque) callconv(.c) noreturn {
    var run: Run = .{ .arguments = .{ .defaults = &baked.arguments } };
    run.arguments.block = sys.arguments() orelse {
        report("RAMSQL-SB0X-ERROR ", "InvalidArgumentBlock");
        sys.processExit(2);
    };
    sys.debugPrint("RAMSQL-SB0X-START\n");
    var stack = pages.reserve(root.worker_stack_bytes) catch |err| {
        report("RAMSQL-SB0X-ERROR stack ", @errorName(err));
        sys.processExit(1);
    };
    sys.callOnStack(stack.bytes, @intFromPtr(&run), Run.body);
    stack.close();
    if (run.failure) |err| {
        report("RAMSQL-SB0X-ERROR ", @errorName(err));
        sys.processExit(if (err == error.UnknownArgument or err == error.InvalidCharacter or err == error.Overflow or
            err == error.InvalidServerOptions or err == error.InvalidArgumentBlock) 2 else 1);
    }
    sys.processExit(run.status);
}
