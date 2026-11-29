//! Memory bandwidth bound for scan-dominated reads (docs/ANALYTICS_PROOF.md).
//!
//! Sequential 64-bit sums over a 1 GiB buffer, far larger than any runner's
//! last-level cache, on 1, 2 and 4 joined workers (each sums its own
//! contiguous share). The best of three passes is the machine's streaming
//! read bound; a query's scan bytes divided by it is the least time the
//! query's scan can take. Memory comes from OS pages; no heap.
const sig = @import("sig");
const pages = @import("page_region");
const workers = @import("worker_thread");

const total_bytes: usize = 1 << 30;
const max_threads = 8;

const Job = struct {
    words: []const u64,
    sum: u64 = 0,
};

fn sumWords(context: ?*anyopaque) void {
    const job: *Job = @ptrCast(@alignCast(context.?));
    var lanes: [4]@Vector(8, u64) = @splat(@splat(0));
    var i: usize = 0;
    while (i + 32 <= job.words.len) : (i += 32) {
        inline for (0..4) |lane| lanes[lane] +%= job.words[i + lane * 8 ..][0..8].*;
    }
    var sum: u64 = 0;
    inline for (0..4) |lane| sum +%= @reduce(.Add, lanes[lane]);
    while (i < job.words.len) : (i += 1) sum +%= job.words[i];
    job.sum = sum;
}

fn write(text: []const u8) !void {
    try sig.io.File.stdout().writeStreamingAll(.{}, text);
}

pub fn main() !void {
    var region = try pages.reserve(total_bytes);
    defer region.close();
    const words = try region.view(u64, 0, total_bytes / 8);
    for (words, 0..) |*word, index| word.* = index *% 0x9e3779b97f4a7c15;
    var expected: u64 = 0;
    for (words) |word| expected +%= word;
    var buffer: [256]u8 = undefined;
    for ([_]usize{ 1, 2, 4, 8 }) |count| {
        if (count > 1 and !workers.available) break;
        var best: u64 = ~@as(u64, 0);
        for (0..3) |_| {
            var jobs: [max_threads]Job = undefined;
            var threads: [max_threads]workers.Thread = @splat(.{});
            const share = words.len / count;
            for (0..count) |index| {
                const end = if (index + 1 == count) words.len else (index + 1) * share;
                jobs[index] = .{ .words = words[index * share .. end] };
            }
            const began = sig.os.clockMonotonicNs();
            for (1..count) |index| try threads[index].start(&sumWords, &jobs[index]);
            sumWords(&jobs[0]);
            for (1..count) |index| try threads[index].join();
            const elapsed: u64 = @intCast(sig.os.clockMonotonicNs() - began);
            var sum: u64 = 0;
            for (jobs[0..count]) |job| sum +%= job.sum;
            if (sum != expected) return error.BandwidthSumMismatch;
            best = @min(best, elapsed);
        }
        const gbps = @as(f64, @floatFromInt(total_bytes)) / @as(f64, @floatFromInt(best));
        try write(try sig.fmt.bufPrint(&buffer, "{{\"probe\":\"sequential_read\",\"bytes\":{d},\"threads\":{d},\"best_ns\":{d},\"gb_per_s\":{d:.2}}}\n", .{ total_bytes, count, best, gbps }));
    }
}
