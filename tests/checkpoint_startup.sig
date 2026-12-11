//! Product persistence against two manifest-selected native checkpoint generations.
const std = @import("std");
const sig = @import("sig");
const builtin = @import("builtin");
const sql = @import("sql");
const disk = @import("db_file");
const log = @import("durable_log");
const manifest = @import("checkpoint_manifest");
const persistence = @import("persistence");

const Raw = sql.Database(.{
    .tables = 4, .columns = 3, .rows_per_table = 8, .text_bytes = 64,
    .external_storage = true, .split_external_versions = true, .integral_external_versions = true,
    .work_rows = 64, .result_rows = 16, .integer_bits = 32, .tx_writes = 32,
});
const Store = @import("db_store").Store(Raw);
const Persistence = persistence.Persistence(Raw, Store);
const budgets: [4]Raw.TableBudget = .{
    .{ .rows = 8, .versions = 16, .integral_row_words = 2 },
    .{ .rows = 8, .versions = 16 },
    .{ .rows = 8, .versions = 16 },
    .{ .rows = 8, .versions = 16 },
};
const Win = struct {
    extern "kernel32" fn GetCurrentProcessId() callconv(.winapi) u32;
};
const identity: manifest.DatabaseIdentity = .{ .database = "database-id-1234".*, .namespace = "namespace-id-123".*, .oid = 16384 };
var source: Store = .{};
var staged: Store = .{};
var source_wal: Persistence = .{};
var durable: Persistence = .{};
var backing: [2][131072]u8 align(64) = undefined;
var buffers: [2][4096]u8 = undefined;
/// A rotation's own scratch: the store encodes commits into buffers[1]
/// while the image is written and the WAL tail copied.
var rotation_scratch: [4096]u8 = undefined;
/// Staged image bytes (written by publishRotationImage).
var rotation_staging: [64 * 1024]u8 = undefined;
var result: Raw.Result = .{};
var assertions: usize = 0;

fn check(ok: bool) !void {
    assertions += 1;
    if (!ok) {
        std.debug.print("checkpoint startup assertion {d}\n", .{assertions});
        return error.CheckpointStartupContract;
    }
}

fn bind(store: *Store, index: usize) !void {
    store.* = .{};
    store.database_oid = identity.oid;
    const refs = 4096;
    const needed = try Raw.backingBytesFor(budgets, refs);
    try store.database.bindMemoryFor(backing[index][0..needed], budgets, refs);
}

fn path(bytes: []u8, pid: u32, suffix: []const u8) ![]const u8 {
    return std.fmt.bufPrint(bytes, "sig-out/ram-checkpoint-{d}.{s}", .{ pid, suffix });
}

fn refuses(layout: persistence.CheckpointLayout, expected_identity: manifest.DatabaseIdentity, reason: anyerror) !void {
    try bind(&staged, 1);
    if (durable.initCheckpoint(layout.stem, expected_identity, &staged, &buffers[1])) |_| return error.CheckpointAccepted else |err| try check(err == reason);
    try check(staged.storage_failed and staged.commit_fn == null and staged.prepare_fn == null);
    try check(staged.database.csn == 0 and staged.database.tableCount() == 0);
    var path_buf: [128]u8 = undefined;
    var contender: disk.WriterLock = .{};
    try contender.acquire(try layout.stablePath(&path_buf, .lock));
    contender.close();
}

fn refusesMissingLock(owner: *Persistence, store: *Store, stem: []const u8, lock_path: []const u8, scratch: []u8) !void {
    if (owner.initCheckpoint(stem, identity, store, scratch)) |_| return error.MissingWriterLockAccepted else |err| try check(err == error.FileNotFound);
    try check(store.storage_failed and store.commit_fn == null and store.database.csn == 0);
    if (disk.File.openExisting(lock_path)) |created| {
        var unexpected = created;
        unexpected.close();
        return error.WriterLockWasCreated;
    } else |err| try check(err == error.FileNotFound);
}

fn writeManifest(pathname: []const u8, selection: manifest.Selection) !void {
    var selected = try disk.File.createExclusive(pathname);
    defer selected.close();
    try selection.write(&selected);
}

fn selectManifest(lock_path: []const u8, pending: []const u8, selected: []const u8) !void {
    var lock: disk.WriterLock = .{};
    try lock.acquireExisting(lock_path);
    defer lock.close();
    try disk.replaceAtomic(pending, selected);
}

fn buildGeneration(layout: persistence.CheckpointLayout, generation: u64, database: *const Raw, sequence: u64) !manifest.Selection {
    var scratch: [192]u8 = undefined;
    return persistence.stageCheckpointGeneration(Raw, layout, generation, identity, database, sequence, &scratch);
}

fn assertData(client: *Store.Connection, label: []const u8) !void {
    try client.execute("SELECT cents FROM amounts ORDER BY id", &result);
    try check(result.row_count == 2 and result.row(0)[0].integer == 29 and result.row(1)[0] == .null_value);
    try client.execute("SELECT label FROM notes ORDER BY id", &result);
    try check(result.row_count == 2 and std.mem.eql(u8, result.row(1)[0].text.slice(), label));
}

var crash_phase: persistence.CheckpointPhase = undefined;
var pending_selector: []const u8 = &.{};

fn removePendingSelector(phase: persistence.CheckpointPhase) void {
    if (phase == .before_selection) disk.remove(pending_selector) catch @panic("failed to inject selector rename error");
}

fn crashBoundary(phase: persistence.CheckpointPhase) void {
    if (phase != crash_phase) return;
    std.debug.print("CHECKPOINT_CRASH_BOUNDARY {s}\n", .{@tagName(phase)});
    // The supervising process kills this child without running cleanup.
    while (true) std.atomic.spinLoopHint();
}

/// The seeded catalog survives every generation and crash boundary.
fn assertCatalog(client: *Store.Connection) !void {
    try client.execute("SELECT count(*) FROM journal_ids", &result);
    try check(result.row_count == 1 and result.row(0)[0].integer >= 2);
    try client.execute("SELECT obj_description('journal'::regclass, 'pg_class')", &result);
    try check(result.row_count == 1 and std.mem.eql(u8, result.row(0)[0].text.slice(), "kept"));
    try client.execute("SELECT has_table_privilege('auditor', 'journal', 'SELECT')", &result);
    try check(result.row_count == 1 and result.row(0)[0].boolean);
    if (client.execute("INSERT INTO owners VALUES (2,100)", &result)) |_| return error.UniqueLost else |err| try check(err == error.PrimaryKeyViolation);
    if (client.execute("INSERT INTO journal VALUES (99,7)", &result)) |_| return error.ForeignKeyLost else |err| try check(err == error.ForeignKeyViolation);
}

fn crashFixture(action: []const u8, stem: []const u8, phase_name: []const u8) !void {
    if (std.mem.eql(u8, action, "seed")) {
        var source_path: [4096]u8 = undefined;
        const legacy = try std.fmt.bufPrint(&source_path, "{s}.legacy", .{stem});
        var file = try disk.File.createExclusive(legacy);
        file.close();
        try bind(&source, 0);
        _ = try source_wal.initExisting(legacy, &source, &buffers[0]);
        defer source_wal.close();
        var sql_client: Store.Connection = .{ .store = &source, .id = 1 };
        // A full catalog (RSBASE11): role, unique and foreign keys, a
        // view, a comment and a grant ride every generation of the fixture.
        try sql_client.execute("CREATE ROLE auditor", &result);
        try sql_client.execute("CREATE TABLE owners (id INT PRIMARY KEY, code INT UNIQUE)", &result);
        try sql_client.execute("CREATE TABLE journal (id INT PRIMARY KEY, owner INT REFERENCES owners(id))", &result);
        try sql_client.execute("CREATE VIEW journal_ids AS SELECT id FROM journal", &result);
        try sql_client.execute("COMMENT ON TABLE journal IS 'kept'", &result);
        try sql_client.execute("GRANT SELECT ON journal TO auditor", &result);
        try sql_client.execute("INSERT INTO owners VALUES (1,100)", &result);
        try sql_client.execute("INSERT INTO journal VALUES (1,1)", &result);
        try source_wal.bootstrapCheckpoint(stem, identity, &buffers[0]);
        return;
    }
    crash_phase = std.meta.stringToEnum(persistence.CheckpointPhase, phase_name) orelse return error.InvalidFixturePhase;
    try bind(&staged, 1);
    const opened = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    defer durable.close();
    var sql_client: Store.Connection = .{ .store = &staged, .id = 2 };
    if (std.mem.eql(u8, action, "fault")) {
        // Commits land in the old WAL at every phase of the rotation: after
        // the cut, between image rows, after the tail catch-up. Each is
        // acknowledged (flushed) before the next phase begins.
        try sql_client.execute("INSERT INTO journal VALUES (2)", &result);
        try durable.beginRotation(&crashBoundary);
        try sql_client.execute("INSERT INTO journal VALUES (3)", &result);
        var between_rows: RowWriter = .{ .client = &sql_client };
        try durable.writeRotationImage(&rotation_scratch, &rotation_staging, .{ .context = &between_rows, .run = RowWriter.run });
        try check(between_rows.done);
        try durable.publishRotationImage(&crashBoundary);
        try check(try durable.catchUpRotation(&rotation_scratch) == 0);
        try sql_client.execute("INSERT INTO journal VALUES (5)", &result);
        try check(durable.rotationBehind() == 1);
        try durable.finishRotation(&rotation_scratch, std.math.maxInt(u64), &crashBoundary);
        return error.CrashBoundaryNotReached;
    }
    if (std.mem.eql(u8, action, "fail_selection")) {
        try sql_client.execute("INSERT INTO journal VALUES (2)", &result);
        var pending_buffer: [persistence.CheckpointLayout.path_capacity]u8 = undefined;
        pending_selector = try std.fmt.bufPrint(&pending_buffer, "{s}.g2.manifest.pending", .{stem});
        defer pending_selector = &.{};
        if (durable.rotateCheckpoint(&buffers[1], &removePendingSelector)) |_| {
            return error.CheckpointShouldHaveFailed;
        } else |err| try check(err == error.FileRenameFailed);
        try check(staged.storage_failed and durable.file.poisoned and durable.sequence == 10);
        if (sql_client.execute("INSERT INTO journal VALUES (3)", &result)) |_| {
            return error.CheckpointWriterShouldBeFenced;
        } else |err| try check(err == error.StorageUnavailable);
        try sql_client.execute("SELECT id FROM journal ORDER BY id", &result);
        try check(result.row_count == 2 and result.row(1)[0].integer == 2);
        return;
    }
    const failed = std.mem.eql(u8, action, "verify_failed");
    if (!failed and !std.mem.eql(u8, action, "verify")) return error.InvalidFixtureMode;
    // The seed logs eight records, so WAL sequence 9 is the first anchor
    // and 10 the first acknowledged DML; 11-13 follow it in the old WAL
    // (rows 3-5). The new WAL's anchor is 11 and holds them as 12-14.
    // Physical slot allocation must not matter.
    const expected = expectation(crash_phase, failed);
    try check(opened.sequence == expected.sequence);
    try check(durable.checkpoint_selection.?.generation == @as(u64, if (expected.selected_new) 2 else 1));
    try check(try journalIds(&sql_client, expected.rows, 0));
    try assertCatalog(&sql_client);
    try sql_client.execute("INSERT INTO journal VALUES (20)", &result);
    // A failed process may have left an unselected generation 2. Skip it.
    try durable.rotateCheckpoint(&buffers[1], null);
    try sql_client.execute("INSERT INTO journal VALUES (21)", &result);
    const sequence = durable.sequence;
    durable.close();
    try bind(&staged, 1);
    const reopened = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    try check(reopened.sequence == sequence and !reopened.truncated_tail);
    sql_client = .{ .store = &staged, .id = 3 };
    try check(try journalIds(&sql_client, expected.rows, 2));
    try assertCatalog(&sql_client);
    std.debug.print("CHECKPOINT_CRASH_RECOVERED {s} {d} assertions\n", .{@tagName(crash_phase), assertions});
}

/// Inserts row 4 from between the image's rows, once.
const RowWriter = struct {
    client: *Store.Connection,
    done: bool = false,

    fn run(raw: ?*anyopaque) bool {
        const self: *RowWriter = @ptrCast(@alignCast(raw.?));
        if (self.done) return false;
        self.client.execute("INSERT INTO journal VALUES (4)", &result) catch @panic("insert between image rows failed");
        self.done = true;
        return true;
    }
};

const Expectation = struct { rows: usize, sequence: u64, selected_new: bool };

/// What a kill at `phase` leaves acknowledged (fault), or a failed
/// selector switch (fail_selection).
fn expectation(phase: persistence.CheckpointPhase, failed: bool) Expectation {
    if (failed) return .{ .rows = 2, .sequence = 10, .selected_new = false };
    return switch (phase) {
        .cut => .{ .rows = 2, .sequence = 10, .selected_new = false },
        .image_published, .staged => .{ .rows = 4, .sequence = 12, .selected_new = false },
        .tail_copied, .before_selection => .{ .rows = 5, .sequence = 13, .selected_new = false },
        .after_selection, .after_handoff => .{ .rows = 5, .sequence = 14, .selected_new = true },
    };
}

/// journal holds ids 1..rows, then `extra` of 20, 21.
fn journalIds(client: *Store.Connection, rows: usize, extra: usize) !bool {
    try client.execute("SELECT id FROM journal ORDER BY id", &result);
    if (result.row_count != rows + extra) return false;
    for (0..rows + extra) |i| {
        const wanted: i64 = if (i < rows) @intCast(i + 1) else @intCast(20 + i - rows);
        if (result.row(i)[0].integer != wanted) return false;
    }
    return true;
}

var retire_crash_at: usize = 0;
var retire_events: usize = 0;

fn retireBoundary(event: persistence.RetireEvent) void {
    retire_events += 1;
    if (retire_events != retire_crash_at) return;
    std.debug.print("CHECKPOINT_RETIRE_BOUNDARY {d} {s}\n", .{ retire_events, @tagName(event) });
    // The supervising process kills this child without running cleanup.
    while (true) std.atomic.spinLoopHint();
}

fn present(pathname: []const u8) !bool {
    var file = disk.File.openExisting(pathname) catch |err| switch (err) {
        error.FileNotFound => return false,
        // The open WAL of the selected generation.
        error.DataDirectoryBusy => return true,
        else => return err,
    };
    file.close();
    return true;
}

/// Generation files left on disk: bit 0 image, 1 WAL, 2 any temporary.
fn generationFiles(stem: []const u8, generation: u64) !u8 {
    var buffer: [persistence.CheckpointLayout.path_capacity]u8 = undefined;
    var bits: u8 = 0;
    if (try present(try std.fmt.bufPrint(&buffer, "{s}.g{d}.image", .{ stem, generation }))) bits |= 1;
    if (try present(try std.fmt.bufPrint(&buffer, "{s}.g{d}.wal", .{ stem, generation }))) bits |= 2;
    for ([_][]const u8{ "image.pending", "wal.pending", "manifest.pending" }) |suffix| {
        if (try present(try std.fmt.bufPrint(&buffer, "{s}.g{d}.{s}", .{ stem, generation, suffix }))) bits |= 4;
    }
    return bits;
}

fn leftover(stem: []const u8, generation: u64, suffix: []const u8) !void {
    var buffer: [persistence.CheckpointLayout.path_capacity]u8 = undefined;
    var file = try disk.File.createExclusive(try std.fmt.bufPrint(&buffer, "{s}.g{d}.{s}", .{ stem, generation, suffix }));
    file.close();
}

/// Generations 1-4 (4 selected) plus temporaries a killed rotation leaves:
/// retirement with keep 2 removes seven files after its scan.
const retire_keep = 2;
fn retireFixture(action: []const u8, stem: []const u8, argument: []const u8) !void {
    if (std.mem.eql(u8, action, "retire_seed")) {
        try crashFixture("seed", stem, "staged");
        try bind(&staged, 1);
        _ = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
        defer durable.close();
        var sql_client: Store.Connection = .{ .store = &staged, .id = 2 };
        for ([_][]const u8{ "INSERT INTO journal VALUES (2)", "INSERT INTO journal VALUES (3)", "INSERT INTO journal VALUES (4)" }) |statement| {
            try sql_client.execute(statement, &result);
            try durable.rotateCheckpoint(&buffers[1], null);
        }
        try check(durable.checkpoint_selection.?.generation == 4);
        try leftover(stem, 2, "wal.pending");
        try leftover(stem, 3, "manifest.pending");
        try leftover(stem, 1, "image.pending");
        return;
    }
    try bind(&staged, 1);
    const opened = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    defer durable.close();
    var sql_client: Store.Connection = .{ .store = &staged, .id = 2 };
    if (std.mem.eql(u8, action, "retire_fault")) {
        retire_crash_at = try std.fmt.parseInt(usize, argument, 10);
        _ = try durable.retireCheckpoints(retire_keep, &retireBoundary);
        return error.CrashBoundaryNotReached;
    }
    if (!std.mem.eql(u8, action, "retire_verify")) return error.InvalidFixtureMode;
    // Killed anywhere in retirement: the selection and its data are intact.
    try check(durable.checkpoint_selection.?.generation == 4 and !opened.truncated_tail);
    try sql_client.execute("SELECT id FROM journal ORDER BY id", &result);
    try check(result.row_count == 4);
    for (0..4) |i| try check(result.row(i)[0].integer == @as(i64, @intCast(i + 1)));
    try assertCatalog(&sql_client);
    // Keep 0 leaves every file, also a generation a killed run left half removed.
    const untouched = try generationFiles(stem, 1);
    const disabled = try durable.retireCheckpoints(0, null);
    try check(disabled.removed == 0 and try generationFiles(stem, 1) == untouched);
    const finished = try durable.retireCheckpoints(retire_keep, null);
    try check(finished.failed == 0 and finished.kept == 2);
    try check(try generationFiles(stem, 1) == 0 and try generationFiles(stem, 2) == 0);
    try check(try generationFiles(stem, 3) == 3 and try generationFiles(stem, 4) == 3);
    // A later rotation retires the generation that fell out of the window.
    try sql_client.execute("INSERT INTO journal VALUES (5)", &result);
    try durable.rotateCheckpoint(&buffers[1], null);
    const next = try durable.retireCheckpoints(retire_keep, null);
    try check(next.removed == 2 and try generationFiles(stem, 3) == 0);
    try check(try generationFiles(stem, 4) == 3 and try generationFiles(stem, 5) == 3);
    const sequence = durable.sequence;
    durable.close();
    try bind(&staged, 1);
    const reopened = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    try check(reopened.sequence == sequence and durable.checkpoint_selection.?.generation == 5);
    sql_client = .{ .store = &staged, .id = 3 };
    try sql_client.execute("SELECT id FROM journal ORDER BY id", &result);
    try check(result.row_count == 5);
    // Keep 1: only the selected generation stays.
    const single = try durable.retireCheckpoints(1, null);
    try check(single.kept == 1 and try generationFiles(stem, 4) == 0 and try generationFiles(stem, 5) == 3);
    std.debug.print("CHECKPOINT_RETIRE_RECOVERED {s} {d} assertions\n", .{ argument, assertions });
}

pub fn main(init: std.process.Init.Minimal) !void {
    var args_buffer: [8192]u8 = undefined;
    var args = sig.process.Argv_Iterator.init(init.args.vector, &args_buffer);
    _ = try args.next();
    if (try args.next()) |argument| {
        // On Windows the iterator reuses its decode buffer for each argument.
        var action_buffer: [16]u8 = undefined;
        if (argument.len > action_buffer.len) return error.InvalidFixtureMode;
        const action = action_buffer[0..argument.len];
        @memcpy(action, argument);
        var stem_buffer: [persistence.CheckpointLayout.path_capacity]u8 = undefined;
        const stem_argument = (try args.next()) orelse return error.InvalidFixtureMode;
        if (stem_argument.len > stem_buffer.len) return error.InvalidFixtureMode;
        const stem = stem_buffer[0..stem_argument.len];
        @memcpy(stem, stem_argument);
        const phase = (try args.next()) orelse return error.InvalidFixtureMode;
        if (std.mem.startsWith(u8, action, "retire_")) return retireFixture(action, stem, phase);
        return crashFixture(action, stem, phase);
    }
    const pid: u32 = if (builtin.os.tag == .windows) Win.GetCurrentProcessId() else if (builtin.os.tag == .macos) @intCast(std.c.getpid()) else @intCast(std.os.linux.getpid());
    var names: [12][128]u8 = undefined;
    const stem = try std.fmt.bufPrint(&names[0], "sig-out/ram-checkpoint-{d}", .{pid});
    const layout = try persistence.CheckpointLayout.init(stem);
    const legacy = try path(&names[1], pid, "source");
    const lock_path = try layout.stablePath(&names[2], .lock);
    const selected_path = try layout.stablePath(&names[3], .manifest);
    const pending_path = try path(&names[4], pid, "pending");
    const first_image = try layout.generationPath(&names[5], 7, .image);
    const first_wal = try layout.generationPath(&names[6], 7, .wal);
    const next_image = try layout.generationPath(&names[7], 8, .image);
    const next_wal = try layout.generationPath(&names[8], 8, .wal);
    const hidden_image = try path(&names[9], pid, "image-hidden");
    const hidden_wal = try path(&names[10], pid, "wal-hidden");
    const hidden_lock = try path(&names[11], pid, "lock-hidden");
    defer for ([_][]const u8{ legacy, lock_path, selected_path, pending_path, first_image, first_wal, next_image, next_wal, hidden_image, hidden_wal, hidden_lock }) |file|
        disk.remove(file) catch {};

    if (persistence.CheckpointLayout.init("")) |_| return error.EmptyStemAccepted else |err| try check(err == error.InvalidPath);
    if (persistence.CheckpointLayout.init("sig-out/")) |_| return error.DirectoryStemAccepted else |err| try check(err == error.InvalidPath);
    var small_path: [2]u8 = undefined;
    if (layout.generationPath(&small_path, 0, .image)) |_| return error.ZeroGenerationAccepted else |err| try check(err == error.InvalidCheckpointManifest);
    if (layout.generationPath(&small_path, 1, .image)) |_| return error.ShortPathAccepted else |err| try check(err == error.PathTooLong);

    var initial_file = try disk.File.createExclusive(legacy);
    initial_file.close();
    try bind(&source, 0);
    _ = try source_wal.initExisting(legacy, &source, &buffers[0]);
    defer source_wal.close();
    var writer: Store.Connection = .{ .store = &source, .id = 1 };
    try writer.execute("CREATE TABLE amounts (id INT PRIMARY KEY, cents BIGINT)", &result);
    try writer.execute("CREATE TABLE notes (id INT PRIMARY KEY, label TEXT)", &result);
    try writer.execute("INSERT INTO amounts VALUES (1,20),(2,NULL)", &result);
    try writer.execute("INSERT INTO notes VALUES (1,'held')", &result);
    const first_selection = try buildGeneration(layout, 7, &source.database, source_wal.sequence);
    if (buildGeneration(layout, 7, &source.database, source_wal.sequence)) |_| {
        return error.ExistingGenerationReplaced;
    } else |err| try check(err == error.FileRenameFailed);
    if (buildGeneration(layout, 0, &source.database, source_wal.sequence)) |_| {
        return error.ZeroGenerationStaged;
    } else |err| try check(err == error.InvalidCheckpointManifest);

    source_wal.close();
    var bootstrap_lock = try disk.File.createExclusive(lock_path);
    bootstrap_lock.close();
    try writeManifest(pending_path, first_selection);
    try selectManifest(lock_path, pending_path, selected_path);

    var foreign = identity;
    foreign.namespace[0] ^= 1;
    try refuses(layout, foreign, error.CheckpointDatabaseMismatch);

    try bind(&staged, 1);
    const first = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    defer durable.close();
    try check(first.sequence == (try first_selection.anchorSequence()) and !first.truncated_tail);
    try check(staged.database.csn == first_selection.sql_csn and staged.commit_fn != null and staged.prepare_fn == null);
    try bind(&source, 0);
    if (source_wal.initCheckpoint(stem, identity, &source, &buffers[0])) |_| return error.DuplicateWriter else |err| try check(err == error.DataDirectoryBusy);
    if (builtin.os.tag != .windows) {
        // POSIX permits renaming the lock name while the original owner
        // holds the inode. A new startup must not create a detached lock.
        try disk.publishNew(lock_path, hidden_lock);
        try bind(&source, 0);
        try refusesMissingLock(&source_wal, &source, stem, lock_path, &buffers[0]);
        try disk.publishNew(hidden_lock, lock_path);
    }
    var client: Store.Connection = .{ .store = &staged, .id = 2 };
    try client.execute("BEGIN", &result);
    try client.execute("UPDATE amounts SET cents=29 WHERE id=1", &result);
    try client.execute("INSERT INTO notes VALUES (2,'first suffix')", &result);
    try client.execute("COMMIT", &result);
    try check(durable.sequence == first.sequence + 1 and staged.database.csn == first_selection.sql_csn + 1);

    const next_selection = try buildGeneration(layout, 8, &staged.database, durable.sequence);
    try writeManifest(pending_path, next_selection);
    if (selectManifest(lock_path, pending_path, selected_path)) |_| return error.SelectedWhileWriterActive else |err| try check(err == error.DataDirectoryBusy);
    durable.close();
    try check(staged.storage_failed and staged.commit_fn == null);
    if (client.execute("DELETE FROM amounts", &result)) |_| return error.ClosedStoreCommitted else |err| try check(err == error.StorageUnavailable);

    var wal = try disk.File.openExisting(first_wal);
    defer wal.close();
    const valid = try wal.length();
    try wal.appendAll("RAMSQLW1");
    try wal.sync();
    wal.close();
    try bind(&staged, 1);
    const still_first = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    try check(still_first.sequence == first.sequence + 1 and still_first.truncated_tail and still_first.valid_bytes == valid);
    client = .{ .store = &staged, .id = 3 };
    try assertData(&client, "first suffix");
    durable.close();

    // Both generations exist. Changing only the selector moves the next
    // restart to the new files using the same stable stem and lock.
    try selectManifest(lock_path, pending_path, selected_path);
    try disk.publishNew(next_image, hidden_image);
    try refuses(layout, identity, error.FileNotFound);
    try disk.publishNew(hidden_image, next_image);
    try disk.publishNew(next_wal, hidden_wal);
    try refuses(layout, identity, error.FileNotFound);
    var wrong = try disk.File.createExclusive(next_wal);
    defer wrong.close();
    const wrong_anchor = try first_selection.encode();
    const anchor_sequence = try next_selection.anchorSequence();
    try log.appendKind(&wrong, anchor_sequence, &wrong_anchor, persistence.checkpoint_anchor_kind);
    try wrong.appendAll("RAMSQLW1");
    try wrong.sync();
    const wrong_length = try wrong.length();
    wrong.close();
    try refuses(layout, identity, error.CheckpointAnchorMismatch);
    wrong = try disk.File.openExisting(next_wal);
    try check(try wrong.length() == wrong_length);
    wrong.close();
    try disk.remove(next_wal);
    try disk.publishNew(hidden_wal, next_wal);

    try bind(&staged, 1);
    const second = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    try check(second.sequence == anchor_sequence and !second.truncated_tail and staged.database.csn == next_selection.sql_csn);
    client = .{ .store = &staged, .id = 4 };
    try assertData(&client, "first suffix");
    try client.execute("UPDATE notes SET label='second suffix' WHERE id=2", &result);
    try check(durable.sequence == second.sequence + 1 and staged.database.csn == next_selection.sql_csn + 1);
    durable.close();

    try bind(&staged, 1);
    const reopened = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    try check(reopened.sequence == second.sequence + 1 and !reopened.truncated_tail);
    client = .{ .store = &staged, .id = 5 };
    try assertData(&client, "second suffix");
    durable.close();
    try disk.publishNew(lock_path, hidden_lock);
    try bind(&staged, 1);
    try refusesMissingLock(&durable, &staged, stem, lock_path, &buffers[1]);
    try disk.publishNew(hidden_lock, lock_path);
    try bind(&staged, 1);
    const after_lock_restored = try durable.initCheckpoint(stem, identity, &staged, &buffers[1]);
    try check(after_lock_restored.sequence == reopened.sequence);
    wal = try disk.File.openExisting(first_wal);
    try check(try wal.length() == valid);
    wal.close();
    std.debug.print("{{\"suite\":\"checkpoint_startup\",\"pass\":true,\"assertions\":{d}}}\n", .{assertions});
}
