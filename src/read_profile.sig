//! Checked native read-path phase measurements; excludes sockets and scheduling.
const sql=@import("sql");
const sig=@import("sig");
const pages=@import("page_region");
const p=@import("profile");
const DB=sql.Database(.{.external_storage=true,.external_workspace=true,.external_results=true,
    .tables=p.tables,.columns=p.columns,.rows_per_table=p.rows,.text_bytes=p.text_bytes,
    .expr_nodes=p.expr_nodes,.result_rows=p.result_rows,.work_rows=p.work_rows,
    .tx_writes=p.tx_writes,.transactions=p.transactions,.summary_groups=p.summary_groups,
    .compact_integral_scans=p.compact_integral_scans,
    // The server's shape: with table banks (default) tables and their
    // definitions live in regions bound at startup, as in server.sig.
    .external_schema=p.table_banks,.external_banks=p.table_banks,
    .projection_columns=p.projection_columns,.result_width=@min(48,p.projection_columns),
    .workspace_row_cells=p.workspace_row_cells,.rollup_columns=p.rollup_columns,
    // Version storage as server.sig storageConfig chooses it.
    .split_external_versions=p.integral_version_banks or p.compact_version_stamps,
    .integral_external_versions=p.integral_version_banks,.compact_external_version_stamps=p.compact_version_stamps});
// Zeroed and initialised in place: no image of the database in the binary.
var db:DB=undefined;
var context:DB.ReadContext=.{};
var result:DB.Result=.{};
const count=10000;
// As server.sig plans them: every table slot in the schema budget, and a
// bank arena with room for the lookup table plus each slot's first block.
const budget:if(p.table_banks) DB.SchemaBudget else void=if(p.table_banks) .{.tables=p.tables,.columns=p.tables*16,.view_bytes=p.tables*128} else {};
const policy:if(p.table_banks) DB.BankPolicy else void=if(p.table_banks) .{.rows=16,.versions=64,.max_rows=1<<20,.typed_rows=p.integral_version_banks} else {};
// Typed rows (as the server's RowArena pool) from one word arena.
var row_arena:sql.WordArena=undefined;
var row_arenas:if(p.table_banks) DB.RowArenas else void=undefined;
fn acquireRows(arena:*anyopaque,words:usize) ?[]u64 {
    const self:*sql.WordArena=@ptrCast(@alignCast(arena));
    return self.acquire(words);
}
fn releaseRows(arena:*anyopaque,block:[]u64) void {
    const self:*sql.WordArena=@ptrCast(@alignCast(arena));
    self.release(block);
}
const query="SELECT id,value FROM lookup WHERE id=511";
fn checked() !void {
    if(result.row_count!=1 or result.column_count!=2 or result.row(0)[0]!=.integer or
        result.row(0)[0].integer!=511 or result.row(0)[1]!=.integer or
        result.row(0)[1].integer!=1533) return error.IncorrectRead;
}
pub fn main() !void {
    @memset(@as([*]u8,@ptrCast(&db))[0..@sizeOf(DB)],0);
    db.initFresh();
    const words=if(comptime p.table_banks) 4*try DB.tableBankWords(policy,1024,4096,0)+p.tables*try DB.tableBankWords(policy,policy.rows,0,0) else 0;
    var storage=if(comptime p.table_banks) try pages.reserve(try DB.bankBytes(try DB.queryReferenceCount(4096),words))
        else try pages.reserve(try DB.backingBytes(8192,16384,16384));
    defer storage.close();
    var schema:@TypeOf(storage)=undefined;
    if(comptime p.table_banks) schema=try pages.reserve(try DB.schemaBytes(budget));
    defer if(comptime p.table_banks) schema.close();
    var rows:@TypeOf(storage)=undefined;
    defer if(comptime p.table_banks) rows.close();
    if(comptime p.table_banks) {
        try db.bindBankMemory(storage.bytes,policy,try DB.queryReferenceCount(4096));
        try db.bindSchemaMemory(schema.bytes,budget);
        rows=try pages.reserve(8<<20);
        row_arena=sql.WordArena.init(try rows.view(u64,0,1<<20));
        row_arenas=.{.context=&row_arena,.acquire=acquireRows,.release=releaseRows};
        db.bindRowArenas(&row_arenas);
    } else try db.bindMemory(storage.bytes,8192,16384,16384);
    var workspace=try pages.reserve(try DB.queryWorkspaceBytes(4096));defer workspace.close();
    try db.bindWorkspaceMemory(workspace.bytes,4096);
    var scratch=try pages.reserve(try DB.ReadContext.backingBytesFor(4096,16384));defer scratch.close();
    try context.bindMemoryFor(scratch.bytes,4096,16384);
    var output=try pages.reserve(try DB.Result.rowBytes(32));defer output.close();
    try result.bindMemory(output.bytes,32);
    try db.execute("CREATE TABLE lookup(id INT PRIMARY KEY,value INT)",&result);
    var text:[128]u8=undefined;
    for(0..512) |id| try db.execute(try sig.fmt.bufPrint(&text,"INSERT INTO lookup VALUES({d},{d})",.{id,id*3}),&result);
    const snapshot:DB.Snapshot=.{.csn=db.csn};
    for(0..1000) |_| {try db.execute(query,&result);try context.execute(&db,query,snapshot,&result);try checked();}
    const start=sig.os.clockMonotonicNs();
    for(0..count) |_| {try db.execute(query,&result);try checked();}
    const legacy=sig.os.clockMonotonicNs()-start;
    var prepare:i64=0;var run:i64=0;
    for(0..count) |_| {
        const began=sig.os.clockMonotonicNs();
        try context.prepare(&db,query,snapshot);
        const bound=sig.os.clockMonotonicNs();
        try context.run(&result);
        const done=sig.os.clockMonotonicNs();
        prepare+=bound-began;run+=done-bound;try checked();
    }
    var message:[512]u8=undefined;
    try sig.io.File.stdout().writeStreamingAll(.{},try sig.fmt.bufPrint(&message,
        "{{\"schema\":1,\"scope\":\"native_read_phases\",\"iterations\":{d},\"legacy_ns\":{d},\"prepare_ns\":{d},\"run_ns\":{d},\"correctness_checked\":true,\"timing_boundary\":\"prepare/run include phase clock overhead; excludes sockets and scheduling\"}}\n",
        .{count,legacy,prepare,run}));
}
