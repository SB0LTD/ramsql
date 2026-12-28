//! Product-owned durable SQL replay and store commit policy.
//! ZPM owns portable framing, change records and native I/O. The product keeps
//! a single active WAL and publishes commits only after stable storage.
//! Checkpoint mode retains its stable writer lock while replacing the manifest
//! and switching the active WAL. Ordinary WAL mode keeps its original file.
//! A rotation runs in phases (beginRotation .. finishRotation): only the cut
//! and the final tail copy, selection and handoff need the writer gate; the
//! image is written from a pinned MVCC snapshot between writers' turns and
//! the old WAL's records after the cut are copied into the new one, so the
//! writers' stall does not grow with the database.
//!
//! Payload kinds: 3 is the committed change record, 4 is two-phase state. Legacy
//! SQL-text kinds are replayed with the alpha grammar only: kind 2 for
//! PostgreSQL 32-bit INTEGER configurations, kind 1 for 64-bit ones. Exactly one
//! legacy kind is accepted per configuration, and a legacy record after any
//! versioned record fails closed. Every legacy record replays in one MVCC
//! transaction that publishes only when all its statements succeed; no
//! database copy is used.
const disk = @import("db_file");
const log = @import("durable_log");
const batches = @import("db_store");
const snapshot = @import("snapshot_envelope");
const manifest = @import("checkpoint_manifest");
const std = @import("std");
const monitor = @import("monitor.sig");

pub const change_kind: u16 = 3;
/// Zero-filled, stable WAL space kept ahead of the appends (PostgreSQL's
/// pre-zeroed WAL segments): commits overwrite it, so their fdatasync need
/// not journal a size change. Grown this many bytes at a time.
pub const wal_reserve_bytes: u64 = 8 * 1024 * 1024;
const database_identity_kind: u16 = 8;
pub const checkpoint_anchor_kind: u16 = 24;
pub const CheckpointIdentity = manifest.DatabaseIdentity;
/// Observer points of a rotation, in order. `cut`: the snapshot is pinned
/// and the old WAL position recorded; `image_published`: the new image is
/// on disk under its final name; `staged`: its WAL (the anchor) too;
/// `tail_copied`: every old-WAL record after the cut is in the new WAL and
/// synced. Until `after_selection` the old generation stays authoritative.
pub const CheckpointPhase = enum { cut, image_published, staged, tail_copied, before_selection, after_selection, after_handoff };
pub const CheckpointObserver = *const fn (CheckpointPhase) void;
pub const DatabaseIdentity = struct { cluster: [16]u8, oid: u32 };

fn databaseIdentityPayload(identity: DatabaseIdentity) [20]u8 {
    var payload: [20]u8 = undefined;
    payload[0..16].* = identity.cluster;
    std.mem.writeInt(u32, payload[16..20], identity.oid, .little);
    return payload;
}

fn appendDatabaseIdentity(file: *disk.File, identity: DatabaseIdentity) !void {
    const payload = databaseIdentityPayload(identity);
    try log.appendKind(file, 1, &payload, database_identity_kind);
}

/// Publish only a complete, synced identity. A previously published file
/// can be reused before the catalog marker only when it is exactly empty.
pub fn publishEmptyDatabase(path: []const u8, temporary: []const u8, identity: DatabaseIdentity) !void {
    if (disk.File.openExisting(path)) |opened| {
        var file = opened;
        defer file.close();
        const expected = databaseIdentityPayload(identity);
        if (try file.length() != log.overhead + expected.len) return error.InvalidDatabaseIdentity;
        var scratch: [expected.len]u8 = undefined;
        const payload = try log.readFrame(&file, &scratch, .{
            .offset = 0, .sequence = 1, .kind = database_identity_kind, .payload_len = expected.len,
        });
        if (!std.mem.eql(u8, payload, &expected)) return error.InvalidDatabaseIdentity;
        return;
    } else |err| {
        if (err != error.FileNotFound) return err;
    }
    var file = try disk.File.createExclusive(temporary);
    defer disk.remove(temporary) catch {};
    defer file.close();
    try appendDatabaseIdentity(&file, identity);
    file.close();
    try disk.publishNew(temporary, path);
}

/// One configured stem owns the fixed writer lock and selector paths. Only the
/// selection read under that lock supplies a generation for its image and WAL.
pub const CheckpointLayout = struct {
    pub const path_capacity = 4096;
    const max_suffix = ".g18446744073709551615.manifest.pending".len;
    pub const Stable = enum { lock, manifest };
    pub const Generation = enum { image, wal };

    stem: []const u8,

    pub fn init(stem: []const u8) !CheckpointLayout {
        if (stem.len == 0 or stem[stem.len - 1] == '/' or stem[stem.len - 1] == '\\') return error.InvalidPath;
        if (stem.len > path_capacity - 1 - max_suffix) return error.PathTooLong;
        for (stem) |byte| if (byte == 0) return error.InvalidPath;
        return .{ .stem = stem };
    }

    pub fn stablePath(self: CheckpointLayout, out: []u8, kind: Stable) ![]const u8 {
        return std.fmt.bufPrint(out, "{s}.{s}", .{ self.stem, @tagName(kind) }) catch return error.PathTooLong;
    }

    pub fn generationPath(self: CheckpointLayout, out: []u8, generation: u64, kind: Generation) ![]const u8 {
        if (generation == 0) return error.InvalidCheckpointManifest;
        return std.fmt.bufPrint(out, "{s}.g{d}.{s}", .{ self.stem, generation, @tagName(kind) }) catch return error.PathTooLong;
    }
};

/// Stages an immutable sealed image and its initial WAL. The caller must
/// freeze the source database and hold its writer lock while sampling the
/// sequence and writing the image. This function never selects the generation;
/// the caller can publish its manifest only after coordinating the WAL cut.
pub fn stageCheckpointGeneration(
    comptime Raw: type,
    layout: CheckpointLayout,
    generation: u64,
    identity: manifest.DatabaseIdentity,
    database: *const Raw,
    sequence: u64,
    scratch: []u8,
) !manifest.Selection {
    if (identity.oid == 0 or generation == 0 or sequence == std.math.maxInt(u64))
        return error.InvalidCheckpointManifest;
    const Writer = snapshot.Writer(disk.File);
    const Sink = struct {
        writer: *Writer,
        pub fn appendAll(self: @This(), bytes: []const u8) !void {
            try self.writer.append(bytes);
        }
    };
    var names: [2][CheckpointLayout.path_capacity]u8 = undefined;
    const image_path = try layout.generationPath(&names[0], generation, .image);
    const pending_image = std.fmt.bufPrint(&names[1], "{s}.pending", .{image_path}) catch return error.PathTooLong;

    var image = try disk.File.createExclusive(pending_image);
    defer disk.remove(pending_image) catch {};
    defer image.close();
    var writer = try Writer.begin(&image, .{
        .database_id = identity.database, .generation = generation,
        .wal_sequence = sequence, .sql_csn = database.csn,
    });
    try Raw.BaseSnapshot.write(database, Sink{ .writer = &writer }, scratch);
    const seal = try writer.finish();
    image.close();

    const selection = generationSelection(identity, generation, sequence, database.csn, seal);
    // A later error may leave an unselected image. Never replace an existing
    // file or remove a final pathname that another operation could own.
    try disk.publishNew(pending_image, image_path);
    try publishGenerationWal(layout, selection);
    return selection;
}

fn generationSelection(identity: manifest.DatabaseIdentity, generation: u64, sequence: u64, csn: u64, seal: snapshot.Seal) manifest.Selection {
    return .{
        .identity = identity, .generation = generation, .base_sequence = sequence,
        .sql_csn = csn, .image_bytes = seal.payload_bytes, .image_digest = seal.digest,
        .anchor_offset = 0, .anchor_length = manifest.record_size, .anchor_kind = checkpoint_anchor_kind,
    };
}

/// The new generation's WAL: only its synced anchor, published under its
/// final name (never replacing a file).
fn publishGenerationWal(layout: CheckpointLayout, selection: manifest.Selection) !void {
    var names: [2][CheckpointLayout.path_capacity]u8 = undefined;
    const wal_path = try layout.generationPath(&names[0], selection.generation, .wal);
    const pending_wal = std.fmt.bufPrint(&names[1], "{s}.pending", .{wal_path}) catch return error.PathTooLong;
    const anchor = try selection.encode();
    var wal = try disk.File.createExclusive(pending_wal);
    defer disk.remove(pending_wal) catch {};
    defer wal.close();
    try log.appendKind(&wal, try selection.anchorSequence(), &anchor, checkpoint_anchor_kind);
    wal.close();
    try disk.publishNew(pending_wal, wal_path);
}

fn temporaryManifestPath(layout: CheckpointLayout, generation: u64, out: []u8) ![]const u8 {
    return std.fmt.bufPrint(out, "{s}.g{d}.manifest.pending", .{ layout.stem, generation }) catch return error.PathTooLong;
}

fn pathOccupied(path: []const u8) !bool {
    var file = disk.File.openExisting(path) catch |err| switch (err) {
        error.FileNotFound => return false,
        error.DataDirectoryBusy => return true,
        else => return err,
    };
    file.close();
    return true;
}

fn nextGeneration(layout: CheckpointLayout, active: u64) !u64 {
    var buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    var path_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    var number = active;
    // A killed process may leave an unselected file. Skip it without modifying
    // it, with a bounded lookup even when old files were never collected.
    for (0..64) |_| {
        number = std.math.add(u64, number, 1) catch return error.GenerationExhausted;
        if (try pathOccupied(try temporaryManifestPath(layout, number, &buffer))) continue;
        for ([_]CheckpointLayout.Generation{ .image, .wal }) |kind| {
            const path = try layout.generationPath(&path_buffer, number, kind);
            if (try pathOccupied(path)) break;
            const pending = std.fmt.bufPrint(&buffer, "{s}.pending", .{path}) catch return error.PathTooLong;
            if (try pathOccupied(pending)) break;
        } else return number;
    }
    return error.CheckpointGenerationCapacity;
}

/// Empty generation numbers below the selection before a retirement scan
/// stops: the window nextGeneration skips leftovers in.
const retire_window: u64 = 64;
/// Most generations `--checkpoint-keep` retains, the selected one included.
pub const max_keep: usize = 64;

pub const RetireEvent = enum { scanned, removed };
pub const RetireObserver = *const fn (RetireEvent) void;
pub const Retired = struct { removed: u32 = 0, failed: u32 = 0, kept: u32 = 0 };

const GenerationFiles = struct { image: bool = false, wal: bool = false, temporary: bool = false };
const Temporary = enum { image, wal, manifest };

fn temporaryPath(layout: CheckpointLayout, out: []u8, generation: u64, kind: Temporary) ![]const u8 {
    return switch (kind) {
        .manifest => temporaryManifestPath(layout, generation, out),
        .image, .wal => std.fmt.bufPrint(out, "{s}.g{d}.{s}.pending", .{ layout.stem, generation, @tagName(kind) }) catch error.PathTooLong,
    };
}

fn probeGeneration(layout: CheckpointLayout, generation: u64) !GenerationFiles {
    var path: [CheckpointLayout.path_capacity]u8 = undefined;
    var files: GenerationFiles = .{};
    files.image = try pathOccupied(try layout.generationPath(&path, generation, .image));
    files.wal = try pathOccupied(try layout.generationPath(&path, generation, .wal));
    for ([_]Temporary{ .image, .wal, .manifest }) |kind| {
        if (try pathOccupied(try temporaryPath(layout, &path, generation, kind))) files.temporary = true;
    }
    return files;
}

/// One retired pathname. A file that cannot be removed now (on Windows, one
/// another process holds open without FILE_SHARE_DELETE) stays for the next
/// retirement.
fn retireFile(path: []const u8, result: *Retired, observer: ?RetireObserver) bool {
    const present = pathOccupied(path) catch {
        result.failed += 1;
        return false;
    };
    if (!present) return true;
    disk.remove(path) catch {
        result.failed += 1;
        return false;
    };
    result.removed += 1;
    if (observer) |watch| watch(.removed);
    return true;
}

/// Remove superseded checkpoint generations of a selected one, keeping the
/// `keep` newest complete generations (image and WAL) at or below it,
/// the selection included. The caller holds the stem's writer lock and the
/// selection is durable. Files above the selection are never touched; a
/// later rotation skips them and retires them once they fall below it.
/// Every step is crash-safe: generations are removed oldest first and one
/// file at a time, the selected and kept ones never, so a killed process
/// leaves only garbage the next retirement (at startup or rotation) finds
/// by scanning down from the selection until `retire_window` empty numbers.
/// `floor` (zero at startup) bounds later scans below what is known empty.
pub fn retireGenerations(layout: CheckpointLayout, selected: u64, keep: usize, floor: *u64, observer: ?RetireObserver) !Retired {
    if (keep == 0) return .{};
    if (keep > max_keep or selected == 0) return error.InvalidCheckpointKeep;
    var kept: [max_keep]u64 = undefined;
    kept[0] = selected;
    var kept_count: usize = 1;
    var lowest = selected;
    var number = selected;
    var empty: u64 = 0;
    while (number - 1 > floor.* and empty < retire_window) {
        number -= 1;
        const files = try probeGeneration(layout, number);
        if (!files.image and !files.wal and !files.temporary) {
            empty += 1;
            continue;
        }
        empty = 0;
        lowest = number;
        if (files.image and files.wal and kept_count < keep) {
            kept[kept_count] = number;
            kept_count += 1;
        }
    }
    if (observer) |watch| watch(.scanned);
    var result: Retired = .{ .kept = @intCast(kept_count) };
    var lowest_failed: u64 = std.math.maxInt(u64);
    var path: [CheckpointLayout.path_capacity]u8 = undefined;
    number = lowest;
    while (number < selected) : (number += 1) {
        var complete = true;
        // Temporaries below the selection belong to finished or crashed
        // operations, also those of a kept generation.
        for ([_]Temporary{ .manifest, .wal, .image }) |kind| {
            if (!retireFile(try temporaryPath(layout, &path, number, kind), &result, observer)) complete = false;
        }
        if (std.mem.indexOfScalar(u64, kept[0..kept_count], number) == null) {
            if (!retireFile(try layout.generationPath(&path, number, .wal), &result, observer)) complete = false;
            if (!retireFile(try layout.generationPath(&path, number, .image), &result, observer)) complete = false;
        }
        if (!complete) lowest_failed = @min(lowest_failed, number);
    }
    // Below the oldest kept generation and any file that stayed, every
    // number is now empty.
    floor.* = @min(lowest_failed, kept[kept_count - 1]) - 1;
    return result;
}

/// Where an online backup stopped: the generation copied and the last WAL
/// sequence in the copy. Reopening the copy yields exactly that state.
pub const BackupPoint = struct { generation: u64, sequence: u64, image_bytes: u64, wal_bytes: u64 };

fn readSelection(layout: CheckpointLayout, identity: manifest.DatabaseIdentity) !manifest.Selection {
    var path: [CheckpointLayout.path_capacity]u8 = undefined;
    var file = try disk.File.openReadShared(try layout.stablePath(&path, .manifest));
    defer file.close();
    const selection = try manifest.Selection.read(&file, identity);
    if (selection.anchor_offset != 0 or selection.anchor_kind != checkpoint_anchor_kind or
        selection.anchor_length != manifest.record_size) return error.InvalidCheckpointAnchor;
    return selection;
}

fn copyBytes(source: *disk.File, destination: *disk.File, length: u64, scratch: []u8) !void {
    var offset: u64 = 0;
    while (offset < length) {
        const count: usize = @intCast(@min(length - offset, scratch.len));
        const read = try source.readAt(offset, scratch[0..count]);
        if (read == 0 or read > count) return error.BackupUnexpectedEnd;
        try destination.appendAll(scratch[0..read]);
        offset += read;
    }
}

const BackupWal = struct {
    anchor: [manifest.record_size]u8,

    fn verify(self: *BackupWal, _: log.Frame, payload: []const u8) !void {
        if (!std.mem.eql(u8, payload, &self.anchor)) return error.CheckpointAnchorMismatch;
    }

    fn apply(_: *BackupWal, _: log.Frame, _: []const u8) !void {}
};

/// Publish a NEW file copied from an open source, then verify it.
fn copyPublished(source: *disk.File, length: u64, target: []const u8, scratch: []u8, comptime check: anytype, context: anytype) !void {
    var pending_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    const pending = std.fmt.bufPrint(&pending_buffer, "{s}.pending", .{target}) catch return error.PathTooLong;
    var copy = try disk.File.createExclusive(pending);
    // This exact file was exclusively created by this call.
    defer disk.remove(pending) catch {};
    defer copy.close();
    try copyBytes(source, &copy, length, scratch);
    try copy.sync();
    try check(context, &copy, scratch);
    copy.close();
    try disk.publishNew(pending, target);
}

const ImageCheck = struct {
    seal: snapshot.Seal,
    fn run(self: *const ImageCheck, copy: *disk.File, scratch: []u8) !void {
        try snapshot.verify(copy, scratch, self.seal);
    }
};

const WalCheck = struct {
    selection: manifest.Selection,
    recovery: log.Recovery = .{},
    fn run(self: *WalCheck, copy: *disk.File, scratch: []u8) !void {
        var state: BackupWal = .{ .anchor = try self.selection.encode() };
        const anchor: log.Frame = .{
            .offset = self.selection.anchor_offset, .sequence = try self.selection.anchorSequence(),
            .kind = self.selection.anchor_kind, .payload_len = self.selection.anchor_length,
        };
        // The source may be appending its last record while it is read: a
        // physically incomplete or checksum-damaged final frame is cut from
        // the copy. A damaged frame followed by a valid one fails closed.
        self.recovery = try log.recoverAfterFramePolicy(copy, scratch, anchor, &state, BackupWal.verify, BackupWal.apply, null, @as(u32, 1) << change_kind, .discard_corrupt_tail);
    }
};

fn copyGeneration(source: CheckpointLayout, target: CheckpointLayout, selection: manifest.Selection, identity: manifest.DatabaseIdentity, scratch: []u8) !BackupPoint {
    var path: [CheckpointLayout.path_capacity]u8 = undefined;
    var target_image: [CheckpointLayout.path_capacity]u8 = undefined;
    var target_wal: [CheckpointLayout.path_capacity]u8 = undefined;
    // Open both files first: a later retirement cannot take them away
    // (POSIX keeps the open inode; on Windows the shared-delete handle keeps
    // a deleted file readable until it is closed).
    var image = try disk.File.openReadShared(try source.generationPath(&path, selection.generation, .image));
    defer image.close();
    var wal = try disk.File.openReadShared(try source.generationPath(&path, selection.generation, .wal));
    defer wal.close();
    // Everything before the end of its intact frames was appended before
    // the copy began and never changes. The file itself is longer: the
    // writer fills its zero-filled reserve (wal_reserve_bytes) meanwhile.
    const wal_length = try log.frameEnd(&wal, (@as(u32, 1) << checkpoint_anchor_kind) | (@as(u32, 1) << change_kind));
    const image_length = try image.length();
    if (image_length != snapshot.overhead + selection.image_bytes) return error.TruncatedSnapshot;

    const image_path = try target.generationPath(&target_image, selection.generation, .image);
    var image_check: ImageCheck = .{ .seal = .{
        .identity = .{
            .database_id = identity.database, .generation = selection.generation,
            .wal_sequence = selection.base_sequence, .sql_csn = selection.sql_csn,
        },
        .payload_bytes = selection.image_bytes, .digest = selection.image_digest,
    } };
    try copyPublished(&image, image_length, image_path, scratch, ImageCheck.run, &image_check);
    errdefer disk.remove(image_path) catch {};
    const wal_path = try target.generationPath(&target_wal, selection.generation, .wal);
    var wal_check: WalCheck = .{ .selection = selection };
    try copyPublished(&wal, wal_length, wal_path, scratch, WalCheck.run, &wal_check);
    return .{
        .generation = selection.generation, .sequence = wal_check.recovery.sequence,
        .image_bytes = image_length, .wal_bytes = wal_check.recovery.valid_bytes,
    };
}

/// Online backup of a checkpoint database, running or not: copies the
/// manifest-selected image (verified against its seal) and the complete
/// WAL records present when the copy starts into a NEW stem with its own
/// lock and manifest, published last. Never takes the source's writer lock
/// or changes a source file. A retirement or rotation racing the copy
/// moves the selection; the copy then restarts on the new generation.
/// A record appended but not yet flushed by the source may be included:
/// crash recovery of the source replays every intact record it finds the
/// same way. Each target pathname is created exclusively; on failure only
/// files this call created are removed, unless the manifest was already
/// renamed into place (its directory sync failed): the copy is complete
/// then, so its files stay and the target opens.
pub fn copyCheckpoint(source_stem: []const u8, target_stem: []const u8, identity: manifest.DatabaseIdentity, scratch: []u8) !BackupPoint {
    if (scratch.len < manifest.record_size) return error.InvalidWorkspace;
    const source = try CheckpointLayout.init(source_stem);
    const target = try CheckpointLayout.init(target_stem);
    if (std.mem.eql(u8, source_stem, target_stem)) return error.InvalidPath;
    var lock_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    var manifest_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    var pending_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    const lock_path = try target.stablePath(&lock_buffer, .lock);
    const target_manifest = try target.stablePath(&manifest_buffer, .manifest);
    if (try pathOccupied(lock_path) or try pathOccupied(target_manifest)) return error.BackupTargetExists;

    var selection: manifest.Selection = undefined;
    var point: BackupPoint = undefined;
    var attempt: usize = 0;
    while (true) : (attempt += 1) {
        selection = try readSelection(source, identity);
        point = copyGeneration(source, target, selection, identity, scratch) catch |err| {
            if (attempt >= 8) return err;
            const now = readSelection(source, identity) catch return err;
            if (now.generation == selection.generation) return err;
            continue;
        };
        break;
    }
    var image_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    var wal_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
    const image_path = try target.generationPath(&image_buffer, point.generation, .image);
    const wal_path = try target.generationPath(&wal_buffer, point.generation, .wal);
    // Set once the manifest may name these files: from then on they stay.
    var published = false;
    errdefer if (!published) disk.remove(image_path) catch {};
    errdefer if (!published) disk.remove(wal_path) catch {};
    var lock = try disk.File.createExclusive(lock_path);
    errdefer if (!published) disk.remove(lock_path) catch {};
    defer lock.close();
    try lock.sync();
    const pending = try temporaryManifestPath(target, point.generation, &pending_buffer);
    var file = try disk.File.createExclusive(pending);
    defer disk.remove(pending) catch {};
    defer file.close();
    try selection.write(&file);
    file.close();
    disk.publishNew(pending, target_manifest) catch |err| {
        // The rename can land before the directory sync that follows it
        // fails. A manifest in place names a complete copy: keep its
        // files so the target opens, and still report the failure.
        published = pathOccupied(target_manifest) catch true;
        return err;
    };
    return point;
}

const ImagePayload = struct {
    file: *disk.File,
    bytes: u64,

    pub fn length(self: ImagePayload) !u64 {
        return self.bytes;
    }

    pub fn readAt(self: ImagePayload, offset: u64, out: []u8) !usize {
        if (offset >= self.bytes) return 0;
        const count = @min(out.len, self.bytes - offset);
        return self.file.readAt(snapshot.header_size + offset, out[0..count]);
    }
};

pub fn Persistence(comptime Raw: type, comptime Store: type) type {
    return struct {
        const Self = @This();
        const OpenMode = enum { open_or_create, existing, exclusive };
        const prepare_kind = Raw.PreparedWal.wal_kind;
        const legacy_kind: u16 = if (@hasDecl(Raw, "integer_type") and Raw.integer_type == .integer32) 2 else 1;
        pub const accepted_kinds: u32 = (@as(u32, 1) << legacy_kind) | (@as(u32, 1) << change_kind) | (@as(u32, 1) << prepare_kind);
        file: disk.File = .{},
        writer_lock: disk.WriterLock = .{},
        store: ?*Store = null,
        replay_result: Raw.Result = .{},
        legacy_rows: [if (Raw.Result.external_rows) Raw.Result.default_width else 0]Raw.Cell = undefined,
        /// Bounded overlay that validates each whole change record first.
        replay_scratch: Raw.ReplayScratch = .{},
        recovery_payload: []u8 = &.{},
        pending_frames: [Store.prepared_capacity]?log.Frame = @splat(null),
        /// WAL sequence of the last durable record (the commit order).
        sequence: u64 = 0,
        max_batch_bytes: usize = 0,
        seen_change_record: bool = false,
        active: bool = false,
        expected_identity: ?DatabaseIdentity = null,
        seen_identity: bool = false,
        checkpoint_layout: ?CheckpointLayout = null,
        checkpoint_selection: ?manifest.Selection = null,
        /// Generation numbers at or below this are known to hold no file
        /// (retireGenerations); zero after every open.
        retire_floor: u64 = 0,
        /// The rotation between beginRotation and finishRotation or
        /// abandonRotation, and what its pinned image reads (pin).
        rotation: ?Rotation = null,
        frozen: Raw.BaseSnapshot.Frozen = .{},
        /// Group commit (PERF-03/04): the last appended sequence, readable
        /// by a flusher outside the writer gate, and the last sequence known
        /// to be on stable storage. `flush_failed` is sticky: after one failed
        /// flush no later flush may prove anything durable (Linux may report
        /// success after dropping the failed pages).
        appended: std.atomic.Value(u64) = .init(0),
        durable: std.atomic.Value(u64) = .init(0),
        flush_failed: std.atomic.Value(bool) = .init(false),

        /// self and all caller storage must retain stable addresses until close.
        /// store must be newly initialized. recovery_buffer must fit the
        /// largest permitted committed transaction; after recovery it becomes
        /// the store's commit encode buffer, so every record the server writes
        /// fits on recovery. Call before binding listeners; any recovery error
        /// aborts startup.
        pub fn init(self: *Self, path: []const u8, store: *Store, recovery_buffer: []u8) !log.Recovery {
            return self.initImpl(path, store, recovery_buffer, .open_or_create, null);
        }

        /// Offline maintenance requires a real existing source; a misspelled
        /// database path must never silently become an empty valid backup.
        pub fn initExisting(self: *Self, path: []const u8, store: *Store, recovery_buffer: []u8) !log.Recovery {
            return self.initImpl(path, store, recovery_buffer, .existing, null);
        }

        pub fn initDatabase(self: *Self, path: []const u8, store: *Store, recovery_buffer: []u8, identity: DatabaseIdentity, create: bool) !log.Recovery {
            return self.initImpl(path, store, recovery_buffer, if (create) .exclusive else .existing, identity);
        }

        /// Called under cluster ownership with no other source sessions. The
        /// reserved destination path becomes eligible for catalog publication
        /// only after the new WAL is synced and replayed into an empty store.
        pub fn forkDatabase(self: *Self, path: []const u8, identity: DatabaseIdentity, scratch: []u8) !void {
            const source = self.expected_identity orelse return error.InvalidDatabaseIdentity;
            if (identity.oid == 0 or source.oid == identity.oid or !std.mem.eql(u8, &source.cluster, &identity.cluster))
                return error.InvalidDatabaseIdentity;
            const live = self.store orelse return error.PersistenceClosed;
            if (!self.active or self.file.poisoned or live.storage_failed) return error.StorageUnavailable;
            if (live.preparedCount() != 0) return error.DatabaseBusy;
            var file = try disk.File.createExclusive(path);
            defer file.close();
            const kinds = accepted_kinds | (@as(u32, 1) << database_identity_kind);
            var identities: ForkIdentities = .{ .source = source, .destination = identity.oid };
            try log.cloneFrames(&self.file, &file, scratch, self.sequence, kinds, &identities, ForkIdentities.rewrite);
        }

        const ForkIdentities = struct {
            source: DatabaseIdentity,
            destination: u32,

            fn rewrite(self: *ForkIdentities, frame: log.Frame, payload: []u8) !void {
                if (frame.sequence == 1) {
                    if (frame.kind != database_identity_kind or payload.len != 20 or
                        !std.mem.eql(u8, payload[0..16], &self.source.cluster) or
                        std.mem.readInt(u32, payload[16..20], .little) != self.source.oid)
                        return error.InvalidDatabaseIdentity;
                    std.mem.writeInt(u32, payload[16..20], self.destination, .little);
                } else if (frame.kind == database_identity_kind) {
                    return error.InvalidDatabaseIdentity;
                } else if (frame.kind == prepare_kind) {
                    try Raw.PreparedWal.rebindDatabase(payload, self.source.oid, self.destination);
                }
            }
        };

        fn requireFresh(self: *Self, store: *Store, recovery_buffer: []u8) !void {
            if (self.active or self.store != null or store.commit_fn != null or store.prepare_fn != null) return error.PersistenceAlreadyOpen;
            if (store.database.csn != 0 or store.database.tableCount() != 0 or store.preparedCount() != 0) return error.PersistenceRequiresEmptyStore;
            if (recovery_buffer.len == 0) return error.InvalidWorkspace;
        }

        fn initImpl(self: *Self, path: []const u8, store: *Store, recovery_buffer: []u8, mode: OpenMode, identity: ?DatabaseIdentity) !log.Recovery {
            try self.requireFresh(store, recovery_buffer);
            if (comptime Raw.Result.external_rows) try self.replay_result.bindMemory(std.mem.asBytes(&self.legacy_rows), 1);
            store.durability_required = true;
            store.storage_failed = true;
            self.file = switch (mode) {
                .open_or_create => try disk.File.open(path),
                .existing => try disk.File.openExisting(path),
                .exclusive => try disk.File.createExclusive(path),
            };
            self.store = store;
            self.recovery_payload = recovery_buffer;
            self.pending_frames = @splat(null);
            self.max_batch_bytes = recovery_buffer.len;
            self.seen_change_record = false;
            self.expected_identity = identity;
            self.seen_identity = false;
            self.sequence = 0;
            errdefer {
                self.file.close();
                self.store = null;
                self.recovery_payload = &.{};
            }
            if (mode == .exclusive) {
                const created = identity orelse return error.InvalidDatabaseIdentity;
                try appendDatabaseIdentity(&self.file, created);
            }
            const kinds = accepted_kinds | if (identity != null) @as(u32, 1) << database_identity_kind else @as(u32, 0);
            const recovery = try log.recoverFramesWithFinishPolicy(&self.file, recovery_buffer, self, Self.replay, Self.finishRecovery, kinds, .fail_closed);
            try self.file.reserveAhead(wal_reserve_bytes);
            self.attach(store, recovery_buffer, recovery, true);
            return recovery;
        }

        const CheckpointReplay = struct {
            persistence: *Self,
            anchor: [manifest.record_size]u8,
            image: *disk.File,
            seal: snapshot.Seal,
            scratch: []u8,

            fn verify(self: *CheckpointReplay, _: log.Frame, payload: []const u8) !void {
                if (!std.mem.eql(u8, payload, &self.anchor)) return error.CheckpointAnchorMismatch;
                // The borrowed anchor payload is consumed before reusing scratch
                // to verify and restore the image. WAL replay has not started.
                const staged = self.persistence.store orelse return error.PersistenceClosed;
                try snapshot.verify(self.image, self.scratch, self.seal);
                const source: ImagePayload = .{ .file = self.image, .bytes = self.seal.payload_bytes };
                try Raw.BaseSnapshot.restore(&staged.database, source, self.seal.identity.sql_csn, self.scratch, &self.persistence.replay_scratch);
            }

            fn apply(self: *CheckpointReplay, frame: log.Frame, payload: []const u8) !void {
                return self.persistence.replay(frame, payload);
            }
        };

        /// Open the manifest-selected generation under the same stable writer
        /// lock on every restart. The caller supplies trusted configuration and
        /// a fresh unpublished store, which it discards on any failure.
        pub fn initCheckpoint(self: *Self, stem: []const u8, identity: manifest.DatabaseIdentity, store: *Store, recovery_buffer: []u8) !log.Recovery {
            try self.requireFresh(store, recovery_buffer);
            if (store.database_oid != identity.oid or store.prepared_limit != 0) return error.InvalidCheckpointStore;
            if (recovery_buffer.len < manifest.record_size) return error.InvalidWorkspace;
            const layout = try CheckpointLayout.init(stem);
            store.durability_required = true;
            store.storage_failed = true;
            var path: [CheckpointLayout.path_capacity]u8 = undefined;
            try self.writer_lock.acquireExisting(try layout.stablePath(&path, .lock));
            errdefer self.writer_lock.close();
            const selection = selected: {
                var file = try disk.File.openExisting(try layout.stablePath(&path, .manifest));
                defer file.close();
                break :selected try manifest.Selection.read(&file, identity);
            };
            if (selection.anchor_offset != 0 or selection.anchor_kind != checkpoint_anchor_kind or
                selection.anchor_length != manifest.record_size) return error.InvalidCheckpointAnchor;
            var image = try disk.File.openExisting(try layout.generationPath(&path, selection.generation, .image));
            defer image.close();
            self.file = try disk.File.openExisting(try layout.generationPath(&path, selection.generation, .wal));
            errdefer self.file.close();
            self.store = store;
            errdefer self.store = null;
            self.max_batch_bytes = recovery_buffer.len;
            self.expected_identity = null;
            self.seen_identity = false;
            self.seen_change_record = true;
            var state: CheckpointReplay = .{
                .persistence = self,
                .anchor = try selection.encode(),
                .image = &image,
                .seal = .{
                    .identity = .{
                        .database_id = identity.database, .generation = selection.generation,
                        .wal_sequence = selection.base_sequence, .sql_csn = selection.sql_csn,
                    },
                    .payload_bytes = selection.image_bytes, .digest = selection.image_digest,
                },
                .scratch = recovery_buffer,
            };
            const anchor: log.Frame = .{
                .offset = selection.anchor_offset, .sequence = try selection.anchorSequence(),
                .kind = selection.anchor_kind, .payload_len = selection.anchor_length,
            };
            const recovery = try log.recoverAfterFramePolicy(&self.file, recovery_buffer, anchor, &state, CheckpointReplay.verify, CheckpointReplay.apply, null, @as(u32, 1) << change_kind, .fail_closed);
            try self.file.reserveAhead(wal_reserve_bytes);
            self.checkpoint_layout = layout;
            self.checkpoint_selection = selection;
            self.attach(store, recovery_buffer, recovery, false);
            return recovery;
        }

        /// Take a checkpoint copy of an ordinary WAL while its handle is held
        /// exclusively. Used offline before serving from the new stem.
        pub fn bootstrapCheckpoint(self: *Self, stem: []const u8, identity: CheckpointIdentity, scratch: []u8) !void {
            const store = self.store orelse return error.PersistenceClosed;
            if (!self.active or self.file.poisoned or store.storage_failed or self.checkpoint_selection != null or
                store.database_oid != identity.oid or store.prepared_limit != 0 or store.preparedCount() != 0)
                return error.InvalidCheckpointStore;
            const layout = try CheckpointLayout.init(stem);
            var lock_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
            var manifest_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
            var pending_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
            const lock_path = try layout.stablePath(&lock_buffer, .lock);
            const target = try layout.stablePath(&manifest_buffer, .manifest);
            const pending = try temporaryManifestPath(layout, 1, &pending_buffer);
            if (try pathOccupied(target)) return error.CheckpointAlreadyExists;
            var lock = try disk.File.createExclusive(lock_path);
            defer lock.close();
            try lock.sync();
            const selected = try stageCheckpointGeneration(Raw, layout, 1, identity, &store.database, self.sequence, scratch);
            var file = try disk.File.createExclusive(pending);
            defer disk.remove(pending) catch {};
            defer file.close();
            try selected.write(&file);
            file.close();
            try disk.publishNew(pending, target);
        }

        const ImageWriter = snapshot.Writer(disk.File);
        /// Image bytes go to `staging` (when given) and reach the file in
        /// flushRotationImage, which the caller runs without the store
        /// lock: a slow disk (dirty-page throttling) then stalls no writer.
        /// Only bytes that do not fit are written at once.
        const ImageSink = struct {
            rotation: *Rotation,
            pub fn appendAll(self: @This(), bytes: []const u8) !void {
                const rotation = self.rotation;
                const writer = &rotation.writer.?;
                if (bytes.len > rotation.staging.len - rotation.staged and rotation.staged != 0) {
                    try writer.append(rotation.staging[0..rotation.staged]);
                    rotation.staged = 0;
                }
                if (bytes.len > rotation.staging.len) return writer.append(bytes);
                @memcpy(rotation.staging[rotation.staged..][0..bytes.len], bytes);
                rotation.staged += bytes.len;
            }
        };

        /// One rotation in progress. Every file it names belongs to its
        /// generation, which no manifest selects until finishRotation.
        pub const Rotation = struct {
            generation: u64,
            /// The old WAL's last sequence at the cut: the image's base.
            base_sequence: u64,
            /// The old WAL read through a shared handle and the position of
            /// its first record not yet in the new WAL.
            source: disk.File,
            cursor: log.CopyCursor,
            pinned: bool = true,
            image: disk.File = .{},
            image_open: bool = false,
            writer: ?ImageWriter = null,
            image_published: bool = false,
            selection: ?manifest.Selection = null,
            next_wal: disk.File = .{},
            wal_open: bool = false,
            wal_published: bool = false,
            /// Image bytes not yet written (ImageSink).
            staging: []u8 = &.{},
            staged: usize = 0,
        };

        /// Switch an already running checkpoint database to a fresh WAL in
        /// one call: every phase below with the caller's server write gate
        /// held throughout (offline tools, tests, small images). Readers of
        /// the database may run; nothing changes it meanwhile.
        pub fn rotateCheckpoint(self: *Self, scratch: []u8, observer: ?CheckpointObserver) !void {
            try self.beginRotation(observer);
            errdefer self.abandonRotation();
            try self.writeRotationImage(scratch, &.{}, null);
            try self.publishRotationImage(observer);
            try self.finishRotation(scratch, std.math.maxInt(u64), observer);
        }

        /// Phase 1, writer gate held, no flush in flight, no staged commit:
        /// pin the committed state (Raw.BaseSnapshot.pin, which refuses
        /// while a transaction is open) and record the old WAL position.
        /// Bounded: no row is read.
        pub fn beginRotation(self: *Self, observer: ?CheckpointObserver) !void {
            if (self.rotation != null) return error.CheckpointInProgress;
            const layout = self.checkpoint_layout orelse return error.InvalidCheckpointStore;
            const previous = self.checkpoint_selection orelse return error.InvalidCheckpointStore;
            const store = self.store orelse return error.PersistenceClosed;
            if (!self.active or self.file.poisoned or store.storage_failed or store.prepare_fn != null or
                self.flush_failed.load(.acquire)) return error.StorageUnavailable;
            // A staged commit's record is in the old WAL but not in the image.
            if (comptime @hasDecl(Store, "stagedCount")) if (store.stagedCount() != 0) return error.CheckpointNoChanges;
            if (self.sequence >= std.math.maxInt(u64) - 1) return error.GenerationExhausted;
            if (store.database.csn < previous.sql_csn) return error.InvalidCheckpointStore;
            // Sequence reservations can add WAL records without publishing
            // a row/catalog transaction or advancing the SQL snapshot clock.
            if (self.sequence <= try previous.anchorSequence()) return error.CheckpointNoChanges;
            const generation = try nextGeneration(layout, previous.generation);
            var path: [CheckpointLayout.path_capacity]u8 = undefined;
            var source = try disk.File.openReadShared(try layout.generationPath(&path, previous.generation, .wal));
            errdefer source.close();
            // Under the gate the old WAL ends with record `self.sequence`.
            const offset = try self.file.length();
            try Raw.BaseSnapshot.pin(&store.database, &self.frozen);
            self.rotation = .{
                .generation = generation, .base_sequence = self.sequence,
                .source = source, .cursor = .{ .offset = offset, .sequence = self.sequence },
            };
            if (observer) |watch| watch(.cut);
        }

        /// Phase 2, writer gate held on entry and on return: stream the
        /// pinned image into its pending file. `pause` may let writers in
        /// between rows (Raw.BaseSnapshot.writePinned); a structural
        /// transaction meanwhile ends it with SnapshotInterrupted. Unpins
        /// once the image is read: its versions may then be reclaimed.
        pub fn writeRotationImage(self: *Self, scratch: []u8, staging: []u8, pause: ?Raw.BaseSnapshot.Pause) !void {
            const rotation = if (self.rotation) |*value| value else return error.InvalidCheckpointStore;
            const layout = self.checkpoint_layout orelse return error.InvalidCheckpointStore;
            const previous = self.checkpoint_selection orelse return error.InvalidCheckpointStore;
            const store = self.store orelse return error.PersistenceClosed;
            if (rotation.image_open or !rotation.pinned) return error.InvalidCheckpointStore;
            var names: [2][CheckpointLayout.path_capacity]u8 = undefined;
            const image_path = try layout.generationPath(&names[0], rotation.generation, .image);
            const pending_image = std.fmt.bufPrint(&names[1], "{s}.pending", .{image_path}) catch return error.PathTooLong;
            rotation.image = try disk.File.createExclusive(pending_image);
            rotation.image_open = true;
            rotation.writer = try ImageWriter.begin(&rotation.image, .{
                .database_id = previous.identity.database, .generation = rotation.generation,
                .wal_sequence = rotation.base_sequence, .sql_csn = self.frozen.csn,
            });
            rotation.staging = staging;
            rotation.staged = 0;
            try Raw.BaseSnapshot.writePinned(&store.database, &self.frozen, ImageSink{ .rotation = rotation }, scratch, pause);
            Raw.BaseSnapshot.unpin(&store.database);
            rotation.pinned = false;
        }

        /// Image bytes staged but not yet written.
        pub fn rotationStaged(self: *const Self) usize {
            const rotation = self.rotation orelse return 0;
            return rotation.staged;
        }

        /// Writes the staged image bytes; no lock needed (only this
        /// rotation's file and staging, owned by the caller's thread).
        pub fn flushRotationImage(self: *Self) !void {
            const rotation = if (self.rotation) |*value| value else return;
            if (rotation.staged == 0) return;
            try rotation.writer.?.append(rotation.staging[0..rotation.staged]);
            rotation.staged = 0;
        }

        /// Phase 3, no gate needed (only this rotation's files): seal and
        /// sync the image, publish it, then the new WAL with its anchor,
        /// opened for the tail copy.
        pub fn publishRotationImage(self: *Self, observer: ?CheckpointObserver) !void {
            const rotation = if (self.rotation) |*value| value else return error.InvalidCheckpointStore;
            const layout = self.checkpoint_layout orelse return error.InvalidCheckpointStore;
            const previous = self.checkpoint_selection orelse return error.InvalidCheckpointStore;
            if (rotation.pinned or rotation.writer == null) return error.InvalidCheckpointStore;
            var names: [2][CheckpointLayout.path_capacity]u8 = undefined;
            const image_path = try layout.generationPath(&names[0], rotation.generation, .image);
            const pending_image = std.fmt.bufPrint(&names[1], "{s}.pending", .{image_path}) catch return error.PathTooLong;
            try self.flushRotationImage();
            const seal = try rotation.writer.?.finish();
            rotation.writer = null;
            rotation.image.close();
            rotation.image_open = false;
            const selection = generationSelection(previous.identity, rotation.generation, rotation.base_sequence, self.frozen.csn, seal);
            disk.publishNew(pending_image, image_path) catch |err| {
                disk.remove(pending_image) catch {};
                return err;
            };
            rotation.image_published = true;
            if (observer) |watch| watch(.image_published);
            try publishGenerationWal(layout, selection);
            rotation.wal_published = true;
            rotation.next_wal = try disk.File.openExisting(try layout.generationPath(&names[0], rotation.generation, .wal));
            rotation.wal_open = true;
            try rotation.next_wal.reserveAhead(wal_reserve_bytes);
            rotation.selection = selection;
            if (observer) |watch| watch(.staged);
        }

        /// Phase 4, no gate needed: copy the old WAL's records appended
        /// since the cut (renumbered after the new anchor) into the new WAL,
        /// unsynced. Commits go on meanwhile. Returns how many appended
        /// records are still not copied.
        pub fn catchUpRotation(self: *Self, scratch: []u8) !u64 {
            const rotation = if (self.rotation) |*value| value else return error.InvalidCheckpointStore;
            if (!rotation.wal_open) return error.InvalidCheckpointStore;
            _ = try log.copyFrames(&rotation.source, &rotation.next_wal, scratch, &rotation.cursor, self.appended.load(.acquire), 1, @as(u32, 1) << change_kind);
            return self.appended.load(.acquire) -| rotation.cursor.sequence;
        }

        /// Records appended to the old WAL since the last catch-up.
        pub fn rotationBehind(self: *const Self) u64 {
            const rotation = self.rotation orelse return 0;
            return self.sequence -| rotation.cursor.sequence;
        }

        /// Phase 5, writer gate held, no flush in flight, no staged commit:
        /// copy the last records (refusing with CheckpointBehind when more
        /// than `max_records` remain), sync the new WAL, then select the
        /// generation and hand the writer over to its WAL. Until the
        /// manifest switch the old generation is authoritative and holds
        /// every record; afterwards the new one holds all of them.
        pub fn finishRotation(self: *Self, scratch: []u8, max_records: u64, observer: ?CheckpointObserver) !void {
            const rotation = if (self.rotation) |*value| value else return error.InvalidCheckpointStore;
            const layout = self.checkpoint_layout orelse return error.InvalidCheckpointStore;
            const store = self.store orelse return error.PersistenceClosed;
            const selected = rotation.selection orelse return error.InvalidCheckpointStore;
            if (!self.active or self.file.poisoned or store.storage_failed or self.flush_failed.load(.acquire))
                return error.StorageUnavailable;
            if (comptime @hasDecl(Store, "stagedCount")) if (store.stagedCount() != 0) return error.CheckpointNoChanges;
            if (self.sequence -| rotation.cursor.sequence > max_records) return error.CheckpointBehind;
            _ = try log.copyFrames(&rotation.source, &rotation.next_wal, scratch, &rotation.cursor, self.sequence, 1, @as(u32, 1) << change_kind);
            if (rotation.cursor.sequence != self.sequence) return error.InvalidSequence;
            try rotation.next_wal.sync();
            if (observer) |watch| watch(.tail_copied);
            var manifest_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
            var pending_buffer: [CheckpointLayout.path_capacity]u8 = undefined;
            const target = try layout.stablePath(&manifest_buffer, .manifest);
            const pending = try temporaryManifestPath(layout, rotation.generation, &pending_buffer);
            var file = try disk.File.createExclusive(pending);
            defer disk.remove(pending) catch {};
            defer file.close();
            try selected.write(&file);
            file.close();
            if (observer) |watch| watch(.before_selection);
            disk.replaceAtomic(pending, target) catch |err| {
                // The rename may have succeeded before sync failed. Appending
                // to either WAL could lose acknowledgements after recovery,
                // and the new generation's files may be the selected ones.
                store.storage_failed = true;
                self.file.poison();
                rotation.image_published = false;
                rotation.wal_published = false;
                return err;
            };
            if (observer) |watch| watch(.after_selection);

            // From this point the new generation is authoritative. No
            // fallible work may separate selector publication from handoff.
            var old_wal = self.file;
            self.file = rotation.next_wal;
            rotation.wal_open = false;
            // The anchor took base + 1; record s of the old WAL is s + 1 here.
            const next_sequence = rotation.cursor.sequence + 1;
            self.sequence = next_sequence;
            // The new WAL is synced through its last record.
            self.appended.store(next_sequence, .release);
            self.raiseDurable(next_sequence);
            self.checkpoint_selection = selected;
            old_wal.close();
            rotation.source.close();
            self.rotation = null;
            if (observer) |watch| watch(.after_handoff);
        }

        /// End a rotation that will not be selected, writer gate held:
        /// release the pin, close its files and remove the ones it created.
        /// The old generation stays selected and keeps every record.
        pub fn abandonRotation(self: *Self) void {
            const rotation = if (self.rotation) |*value| value else return;
            if (rotation.pinned) if (self.store) |store| Raw.BaseSnapshot.unpin(&store.database);
            const layout = self.checkpoint_layout.?;
            var names: [2][CheckpointLayout.path_capacity]u8 = undefined;
            if (rotation.image_open) {
                rotation.image.close();
                if (layout.generationPath(&names[0], rotation.generation, .image)) |image_path| {
                    if (std.fmt.bufPrint(&names[1], "{s}.pending", .{image_path})) |pending| disk.remove(pending) catch {} else |_| {}
                } else |_| {}
            }
            if (rotation.wal_open) rotation.next_wal.close();
            // Unselected files this rotation created; a failed removal
            // leaves them to nextGeneration (skipped) and retirement.
            if (rotation.wal_published) if (layout.generationPath(&names[0], rotation.generation, .wal)) |wal_path| disk.remove(wal_path) catch {} else |_| {};
            if (rotation.image_published) if (layout.generationPath(&names[0], rotation.generation, .image)) |image_path| disk.remove(image_path) catch {} else |_| {};
            rotation.source.close();
            self.rotation = null;
        }

        /// Retire superseded generations of the selected one under this
        /// writer lock (retireGenerations). Never while the selection may
        /// be uncertain: a poisoned writer keeps every file.
        pub fn retireCheckpoints(self: *Self, keep: usize, observer: ?RetireObserver) !Retired {
            const selected = self.checkpoint_selection orelse return error.InvalidCheckpointStore;
            if (!self.active or self.file.poisoned) return error.StorageUnavailable;
            return self.retireSelected(selected.generation, keep, observer);
        }

        /// retireCheckpoints of a generation this thread just selected
        /// (finishRotation), without the writer gate: only the generation
        /// files below it are touched. One retirement at a time.
        pub fn retireSelected(self: *Self, generation: u64, keep: usize, observer: ?RetireObserver) !Retired {
            const layout = self.checkpoint_layout orelse return error.InvalidCheckpointStore;
            return retireGenerations(layout, generation, keep, &self.retire_floor, observer);
        }

        pub fn checkpointBaseSequence(self: *const Self) ?u64 {
            const selected = self.checkpoint_selection orelse return null;
            return selected.anchorSequence() catch unreachable;
        }

        fn attach(self: *Self, store: *Store, recovery_buffer: []u8, recovery: log.Recovery, allow_prepare: bool) void {
            self.sequence = recovery.sequence;
            self.appended.store(recovery.sequence, .release);
            self.durable.store(recovery.sequence, .release);
            self.flush_failed.store(false, .release);
            self.recovery_payload = &.{};
            store.encode_buffer = recovery_buffer;
            store.commit_ctx = self;
            store.commit_fn = &Self.commit;
            store.prepare_fn = if (allow_prepare) &Self.commitPrepared else null;
            store.storage_failed = false;
            self.active = true;
        }

        fn replay(self: *Self, frame: log.Frame, payload: []const u8) !void {
            const store = self.store orelse return error.PersistenceClosed;
            if (frame.kind == database_identity_kind) {
                const expected = self.expected_identity orelse return error.InvalidDatabaseIdentity;
                if (self.seen_identity or frame.sequence != 1 or payload.len != 20 or
                    !std.mem.eql(u8, payload[0..16], &expected.cluster) or
                    std.mem.readInt(u32, payload[16..20], .little) != expected.oid) return error.InvalidDatabaseIdentity;
                self.seen_identity = true;
                return;
            }
            if (self.expected_identity != null and !self.seen_identity) return error.InvalidDatabaseIdentity;
            if (frame.kind == change_kind) {
                // Validated as a whole before anything applies; no copy needed.
                try store.database.applyChangeRecord(payload, &self.replay_scratch);
                self.seen_change_record = true;
                self.sequence = frame.sequence;
                return;
            }
            if (frame.kind == prepare_kind) {
                try self.replayPrepared(store, frame, payload);
                self.seen_change_record = true;
                self.sequence = frame.sequence;
                return;
            }
            if (frame.kind != legacy_kind or self.seen_change_record) return error.UnsupportedLogVersion;
            // Check the complete length framing BEFORE applying anything;
            // malformed tails must not publish even their first valid statement.
            var iterator: batches.BatchIterator = .{ .bytes = payload };
            if ((try iterator.next()) == null) return error.InvalidCommitBatch;
            while (try iterator.next()) |_| {}
            // One MVCC transaction per record: it publishes only when every
            // statement succeeded; any error aborts all of them.
            const database = &store.database;
            const slot = try database.begin();
            errdefer database.abort(slot);
            iterator = .{ .bytes = payload };
            while (try iterator.next()) |statement| {
                try database.statement(slot, statement, &self.replay_result, .{ .mode = .legacy_alpha });
            }
            database.publishCommit(slot);
            self.sequence = frame.sequence;
        }

        fn replayPrepared(self: *Self, store: *Store, frame: log.Frame, payload: []const u8) !void {
            switch (try Raw.PreparedWal.decode(payload)) {
                .prepare => |prepared| {
                    const index = try store.rememberPrepared(prepared, frame.sequence);
                    self.pending_frames[index] = frame;
                },
                .decision => |decision| {
                    const index = try store.recoveredDecisionIndex(decision);
                    // The decision is decoded by value before reusing scratch.
                    if (decision.commit) try self.restorePending(store, index);
                    try store.resolveRecoveredPrepared(index, decision.commit);
                    self.pending_frames[index] = null;
                },
            }
        }

        fn restorePending(self: *Self, store: *Store, index: usize) !void {
            const frame = self.pending_frames[index] orelse return error.InvalidChangeRecord;
            const payload = try log.readFrame(&self.file, self.recovery_payload, frame);
            switch (try Raw.PreparedWal.decode(payload)) {
                .prepare => |prepared| try store.restorePreparedEntry(index, prepared),
                .decision => return error.InvalidChangeRecord,
            }
        }

        fn finishRecovery(self: *Self) !void {
            const store = self.store orelse return error.PersistenceClosed;
            if (self.expected_identity != null and !self.seen_identity) return error.InvalidDatabaseIdentity;
            if (store.preparedCount() > store.prepared_limit) return error.TransactionCapacity;
            while (true) {
                var first: ?usize = null;
                for (self.pending_frames, 0..) |maybe_frame, index| {
                    const frame = maybe_frame orelse continue;
                    if (first == null or frame.sequence < self.pending_frames[first.?].?.sequence) first = index;
                }
                const index = first orelse break;
                try self.restorePending(store, index);
                self.pending_frames[index] = null;
            }
        }

        fn commit(context: ?*anyopaque, payload: []const u8) anyerror!void {
            const self: *Self = @ptrCast(@alignCast(context orelse return error.PersistenceClosed));
            _ = Raw.changeRecordOps(payload) catch return error.InvalidCommitBatch;
            _ = try self.appendRecord(change_kind, payload);
        }

        fn commitPrepared(context: ?*anyopaque, payload: []const u8) anyerror!u64 {
            const self: *Self = @ptrCast(@alignCast(context orelse return error.PersistenceClosed));
            _ = Raw.PreparedWal.decode(payload) catch return error.InvalidCommitBatch;
            return self.appendRecord(prepare_kind, payload);
        }

        fn appendRecord(self: *Self, kind: u16, payload: []const u8) !u64 {
            try self.checkAppend(payload);
            // log.appendKind: the frame, then the stable flush (timed for
            // ramsql_stat_server).
            log.appendKindUnsynced(&self.file, self.sequence + 1, payload, kind) catch |err| {
                self.flush_failed.store(true, .release);
                walFailed("append", err);
                return err;
            };
            monitor.walWritten(payload.len + log.header_size + log.trailer_size);
            self.timedSync() catch |err| {
                self.flush_failed.store(true, .release);
                walFailed("fsync", err);
                return err;
            };
            self.sequence += 1;
            self.appended.store(self.sequence, .release);
            // The flush covered every earlier staged record too.
            self.raiseDurable(self.sequence);
            return self.sequence;
        }

        fn checkAppend(self: *Self, payload: []const u8) !void {
            if (self.store == null) return error.PersistenceClosed;
            if (!self.active or self.file.poisoned or self.flush_failed.load(.acquire)) return error.StorageUnavailable;
            if (self.sequence == 0xffffffffffffffff) return error.GenerationExhausted;
            if (payload.len > self.max_batch_bytes) return error.TransactionLogCapacity;
        }

        fn timedSync(self: *Self) !void {
            const started = monitor.monotonic_ns();
            try self.file.sync();
            monitor.walSynced(monitor.monotonic_ns() - started);
        }

        fn walFailed(step: []const u8, err: anyerror) void {
            monitor.event(.err, "wal_error", .{ .step = step, .reason = @errorName(err), .writes_disabled = true });
        }

        fn raiseDurable(self: *Self, sequence: u64) void {
            _ = self.durable.fetchMax(sequence, .acq_rel);
        }

        /// Group commit hooks for a server whose writers share one gate. The
        /// store then stages eligible commits (append without flush) and the
        /// server flushes them in batches outside the gate.
        pub fn enableGroupCommit(self: *Self) void {
            const store = self.store orelse return;
            if (store.commit_ctx != @as(?*anyopaque, @ptrCast(self))) return;
            store.stage_fn = &Self.stageCommit;
            store.flush_fn = &Self.flushStaged;
            // Early lock release (store.early_publication) stays off: the
            // server would have to hold read replies until the log is
            // durable through what they could see (readsUndurable), and
            // reads must never wait for writers' flushes.
        }

        /// Under the writer gate: append one change record without the
        /// stable flush. An I/O error poisons the writer (appendAll).
        fn stageCommit(context: ?*anyopaque, payload: []const u8) anyerror!u64 {
            const self: *Self = @ptrCast(@alignCast(context orelse return error.PersistenceClosed));
            _ = Raw.changeRecordOps(payload) catch return error.InvalidCommitBatch;
            try self.checkAppend(payload);
            log.appendKindUnsynced(&self.file, self.sequence + 1, payload, change_kind) catch |err| {
                self.flush_failed.store(true, .release);
                walFailed("append", err);
                return err;
            };
            monitor.walWritten(payload.len + log.header_size + log.trailer_size);
            self.sequence += 1;
            self.appended.store(self.sequence, .release);
            return self.sequence;
        }

        /// Under the writer gate: flush everything appended (synchronous
        /// settlement, used before a checkpoint or defensively).
        fn flushStaged(context: ?*anyopaque) anyerror!u64 {
            const self: *Self = @ptrCast(@alignCast(context orelse return error.PersistenceClosed));
            if (!self.active or self.flush_failed.load(.acquire)) return error.StorageUnavailable;
            const upto = self.sequence;
            self.timedSync() catch |err| {
                self.flush_failed.store(true, .release);
                walFailed("fsync", err);
                return err;
            };
            self.raiseDurable(upto);
            return upto;
        }

        /// Outside the writer gate, by one flusher at a time (the caller
        /// coordinates flushers and keeps checkpoint rotation away while
        /// one runs). Returns the sequence now durable. Never touches the
        /// writer's poison flag; on error the caller poisons it under the
        /// gate and fails every staged commit.
        pub fn flushConcurrent(self: *Self) !u64 {
            if (self.flush_failed.load(.acquire)) return error.StorageUnavailable;
            const upto = self.appended.load(.acquire);
            if (upto <= self.durable.load(.acquire)) return self.durable.load(.acquire);
            const started = monitor.monotonic_ns();
            self.file.syncConcurrent() catch |err| {
                self.flush_failed.store(true, .release);
                walFailed("fsync", err);
                return err;
            };
            monitor.walSynced(monitor.monotonic_ns() - started);
            self.raiseDurable(upto);
            return self.durable.load(.acquire);
        }

        /// Detaches the hook before releasing the writer lock. The store remains
        /// durability-required and refuses future writes until explicitly reopened.
        pub fn close(self: *Self) void {
            if (self.store) |store| {
                if (store.commit_ctx == @as(?*anyopaque, @ptrCast(self))) {
                    store.commit_fn = null;
                    store.prepare_fn = null;
                    store.commit_ctx = null;
                    store.encode_buffer = &.{};
                    store.storage_failed = true;
                }
            }
            self.abandonRotation();
            self.file.close();
            self.writer_lock.close();
            self.checkpoint_layout = null;
            self.checkpoint_selection = null;
            self.retire_floor = 0;
            self.store = null;
            self.active = false;
        }
    };
}
