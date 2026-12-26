//! The cluster journal: what a restart reads back. Executable assertion count.
const std = @import("std");
const disk = @import("db_file");
const catalogs = @import("database_catalog");
const Catalog = catalogs.Catalog(3, 63);
const path = "contract-database-catalog.cluster";
var assertions: usize = 0;

fn check(ok: bool) !void {
    assertions += 1;
    if (!ok) return error.DatabaseCatalogContractFailed;
}

fn name(catalog: *const Catalog, oid: u32) ?[]const u8 {
    for (&catalog.entries) |*entry| if (entry.oid == oid) return entry.slice();
    return null;
}

fn create(catalog: *Catalog, oid: u32, database: []const u8) !void {
    try catalog.reserve(oid);
    try catalog.publish(oid, 10, database);
}

pub fn main() !void {
    disk.remove(path) catch {};
    defer disk.remove(path) catch {};
    {
        var catalog: Catalog = .{};
        try catalog.open(path, true);
        defer catalog.close();
        try catalog.initializeIdentity(@splat(7));
        try create(&catalog, 5, "postgres");
        try create(&catalog, 6, "sales");
        // sales was renamed (in the shared objects, not here): its first
        // name is free for another database.
        try create(&catalog, 7, "sales");
        try check(!catalog.canCreate());
        // An OID that may have a file is never used again.
        try check(if (catalog.reserve(7)) |_| false else |err| err == error.InvalidDatabaseCatalog);
        try check(!catalog.failed);
    }
    {
        var catalog: Catalog = .{};
        try catalog.open(path, false);
        defer catalog.close();
        try check(std.mem.eql(u8, name(&catalog, 5).?, "postgres"));
        try check(std.mem.eql(u8, name(&catalog, 6).?, "sales"));
        try check(std.mem.eql(u8, name(&catalog, 7).?, "sales"));
        try check(catalog.high_water == 7 and std.mem.eql(u8, &catalog.identity.?, &(@as([16]u8, @splat(7)))));
        // The drop names an OID, so it drops the right one.
        try catalog.drop(6);
        try catalog.markWritableTemplate();
        // CREATE DATABASE stopped after its reservation.
        try catalog.reserve(8);
    }
    {
        var catalog: Catalog = .{};
        try catalog.open(path, false);
        defer catalog.close();
        try check(name(&catalog, 6) == null and name(&catalog, 8) == null);
        try check(std.mem.eql(u8, name(&catalog, 7).?, "sales"));
        try check(catalog.writable_template and catalog.high_water == 8);
        try create(&catalog, 9, "sales");
    }
    // A torn last record is not a database.
    var file = try disk.File.open(path);
    try file.truncate(try file.length() - 1);
    try file.sync();
    file.close();
    {
        var catalog: Catalog = .{};
        const opened = catalog.open(path, false);
        if (opened) |_| {
            defer catalog.close();
            try check(name(&catalog, 9) == null and name(&catalog, 7) != null);
        } else |_| try check(false);
    }
    std.debug.print("database catalog contract: {d} assertions\n", .{assertions});
}
