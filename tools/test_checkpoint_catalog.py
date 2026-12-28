"""Full catalog checkpoint images (RSBASE11): bootstrap, live publication, reopen.

Each catalog class gets its own durable database. The test bootstraps a
checkpoint from it, reopens the checkpoint and compares catalog and data probes
exactly with the source; then a live generation is published (--checkpoint-every
1) and reopened again. One database holds every class at once. Kills at each
publication boundary of a full image run in contract-checkpoint-startup
(test_checkpoint_runtime.py --fixture).

  python tools/test_checkpoint_catalog.py [--binary PATH] [--probe]

--probe prints one JSON line per class (bootstrapped or the refusal) instead of
asserting, for surveying what images keep.
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import tempfile

import test_server as wire
from test_persistence import DurableServer, wal_bytes
from test_checkpoint_runtime import CheckpointServer, IDENTITY, selector


PROBES = (
    "SELECT n.nspname, c.relname, c.relkind::text, c.relnatts::text FROM pg_class c "
    "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast') ORDER BY 1,2",
    "SELECT c.oid::text, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
    "WHERE n.nspname NOT IN ('pg_catalog','information_schema','pg_toast') ORDER BY 1",
    "SELECT schemaname, tablename, indexname, indexdef FROM pg_indexes "
    "WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 3, 1",
    "SELECT conname, contype::text, conrelid::regclass::text, pg_get_constraintdef(oid) FROM pg_constraint "
    "WHERE connamespace IN (SELECT oid FROM pg_namespace WHERE nspname NOT IN ('pg_catalog','information_schema')) ORDER BY 1,3",
    "SELECT table_schema, table_name, column_name, data_type, column_default, is_nullable, is_generated "
    "FROM information_schema.columns WHERE table_schema NOT IN ('pg_catalog','information_schema') ORDER BY 1,2,ordinal_position",
    "SELECT schemaname, viewname, definition FROM pg_views WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY 1,2",
    "SELECT schemaname, matviewname, definition FROM pg_matviews ORDER BY 1,2",
    "SELECT rolname, rolcanlogin::text, rolsuper::text FROM pg_roles WHERE rolname NOT LIKE 'pg_%' ORDER BY 1",
    "SELECT r.rolname, m.rolname FROM pg_auth_members a JOIN pg_roles r ON r.oid=a.roleid "
    "JOIN pg_roles m ON m.oid=a.member WHERE r.rolname NOT LIKE 'pg_%' ORDER BY 1,2",
    "SELECT nspname, pg_get_userbyid(nspowner), coalesce(nspacl::text,'') FROM pg_namespace "
    "WHERE nspname NOT LIKE 'pg_%' AND nspname <> 'information_schema' ORDER BY 1",
    "SELECT n.nspname, t.typname, t.typtype::text FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace "
    "WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND t.typtype IN ('e','d','c') AND t.typrelid=0 ORDER BY 1,2",
    "SELECT enumlabel FROM pg_enum ORDER BY enumtypid, enumsortorder",
    "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE contypid<>0 ORDER BY 1",
    "SELECT classoid::regclass::text, objsubid::text, description FROM pg_description "
    "WHERE objoid >= 16384 ORDER BY 3",
    "SELECT n.nspname, c.relname, coalesce(c.relacl::text,''), c.relrowsecurity::text FROM pg_class c "
    "JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname NOT IN ('pg_catalog','information_schema') ORDER BY 1,2",
    "SELECT schemaname, tablename, policyname, cmd, roles::text, qual FROM pg_policies ORDER BY 1,2,3",
    "SELECT n.nspname, p.proname, pg_get_function_arguments(p.oid), pg_get_function_result(p.oid), "
    "p.prosecdef::text, coalesce(p.proacl::text,'') FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
    "WHERE n.nspname NOT IN ('pg_catalog','information_schema') ORDER BY 1,2,3",
    "SELECT tgname, tgrelid::regclass::text FROM pg_trigger WHERE NOT tgisinternal ORDER BY 1",
    "SELECT schemaname, tablename, rulename, definition FROM pg_rules ORDER BY 1,2,3",
    "SELECT sequence_schema, sequence_name, start_value, increment FROM information_schema.sequences ORDER BY 1,2",
    "SELECT castsource::regtype::text, casttarget::regtype::text FROM pg_cast WHERE oid >= 16384 ORDER BY 1,2",
    "SELECT collname FROM pg_collation WHERE oid >= 16384 ORDER BY 1",
    "SELECT stxname FROM pg_statistic_ext ORDER BY 1",
    "SELECT pubname FROM pg_publication ORDER BY 1",
    "SELECT defaclrole::regrole::text, defaclobjtype::text, defaclacl::text FROM pg_default_acl ORDER BY 1,2",
)


# Each class: setup statements and data probes. "refused" marks a layout an
# image still cannot keep: bootstrap must fail closed and leave no generation.
CLASSES = {
    "secondary_index": dict(setup=(
        "CREATE TABLE t (id INT PRIMARY KEY, v INT, s TEXT)",
        "CREATE INDEX t_v ON t (v)",
        "CREATE INDEX t_sv ON t (s DESC, v)",
        "INSERT INTO t VALUES (1,10,'a'),(2,20,'b'),(3,NULL,'c')",
    ), data=("SELECT id, v, s FROM t ORDER BY id", "SELECT id FROM t WHERE v = 20"),
        reject=("INSERT INTO t VALUES (1,0,'dup')",)),
    # Alone in its database: up to 0.5.1 such an image did not open again.
    "table_settings": dict(setup=(
        "CREATE TABLE settings_only (id INT PRIMARY KEY, body TEXT) WITH (fillfactor = 70)",
        "INSERT INTO settings_only VALUES (1,'a'),(2,'b')",
    ), data=("SELECT * FROM settings_only ORDER BY id",
             "SELECT reloptions::text FROM pg_class WHERE relname = 'settings_only'")),
    "unique_constraint": dict(setup=(
        "CREATE TABLE u (id INT PRIMARY KEY, code TEXT UNIQUE, a INT, b INT, UNIQUE (a, b))",
        "CREATE UNIQUE INDEX u_lower ON u (lower(code))",
        "INSERT INTO u VALUES (1,'x',1,1),(2,'y',1,2)",
    ), data=("SELECT * FROM u ORDER BY id",), reject=("INSERT INTO u VALUES (3,'x',9,9)", "INSERT INTO u VALUES (3,'z',1,1)")),
    "check_and_not_null": dict(setup=(
        "CREATE TABLE c (id INT NOT NULL, n INT CHECK (n > 0), CONSTRAINT c_id CHECK (id >= 0))",
        "INSERT INTO c VALUES (1,5)",
    ), data=("SELECT * FROM c",), reject=("INSERT INTO c VALUES (2,0)", "INSERT INTO c VALUES (NULL,1)")),
    "foreign_key": dict(setup=(
        "CREATE TABLE parent (id INT PRIMARY KEY, name TEXT)",
        "CREATE TABLE child (id INT PRIMARY KEY, parent INT REFERENCES parent(id) ON DELETE CASCADE, up INT REFERENCES child(id))",
        "INSERT INTO parent VALUES (1,'p')",
        "INSERT INTO child VALUES (10,1,NULL),(11,1,10)",
    ), data=("SELECT * FROM child ORDER BY id",), reject=("INSERT INTO child VALUES (12,2,NULL)",)),
    "foreign_key_later_slot": dict(setup=(
        # The referencing table takes the slot a dropped table left, before
        # the table it references: the image orders tables by dependency.
        "CREATE TABLE placeholder (a INT)",
        "CREATE TABLE parent (id INT PRIMARY KEY)",
        "DROP TABLE placeholder",
        "CREATE TABLE child (id INT PRIMARY KEY, parent INT REFERENCES parent(id))",
        "INSERT INTO parent VALUES (1)",
        "INSERT INTO child VALUES (5,1)",
    ), data=("SELECT * FROM child",), reject=("INSERT INTO child VALUES (6,9)",)),
    "foreign_key_cycle": dict(setup=(
        # The image adds the key that closes the cycle after both tables.
        "CREATE TABLE cyc_a (id INT PRIMARY KEY, b INT)",
        "CREATE TABLE cyc_b (id INT PRIMARY KEY, a INT REFERENCES cyc_a(id) ON DELETE CASCADE, up INT REFERENCES cyc_b(id))",
        "ALTER TABLE cyc_a ADD CONSTRAINT cyc_a_b FOREIGN KEY (b) REFERENCES cyc_b(id) ON DELETE SET NULL",
        "INSERT INTO cyc_a VALUES (1,NULL),(2,NULL)",
        "INSERT INTO cyc_b VALUES (10,1,NULL),(20,2,10)",
        "UPDATE cyc_a SET b=10 WHERE id=1",
        "UPDATE cyc_a SET b=20 WHERE id=2",
    ), data=("SELECT * FROM cyc_a ORDER BY id", "SELECT * FROM cyc_b ORDER BY id"),
        reject=("INSERT INTO cyc_a VALUES (3,99)", "INSERT INTO cyc_b VALUES (30,9,NULL)", "INSERT INTO cyc_b VALUES (30,1,99)")),
    "generated_and_identity": dict(setup=(
        "CREATE TABLE g (id INT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, q INT, p INT, total INT GENERATED ALWAYS AS (q * p) STORED, made TEXT DEFAULT 'now')",
        "INSERT INTO g (q,p) VALUES (2,3),(4,5)",
    ), data=("SELECT * FROM g ORDER BY id",)),
    "sequence": dict(setup=(
        "CREATE SEQUENCE s START 7 INCREMENT 3",
        "SELECT nextval('s')",
        "CREATE TABLE serials (id SERIAL PRIMARY KEY, v TEXT)",
        "INSERT INTO serials (v) VALUES ('a'),('b')",
    ), data=("SELECT * FROM serials ORDER BY id",)),
    "view": dict(setup=(
        "CREATE TABLE base (id INT PRIMARY KEY, v INT)",
        "INSERT INTO base VALUES (1,1),(2,2)",
        "CREATE VIEW big AS SELECT id FROM base WHERE v > 1",
        "CREATE VIEW guarded AS SELECT id, v FROM base WHERE v < 10 WITH CHECK OPTION",
    ), data=("SELECT * FROM big", "SELECT * FROM guarded ORDER BY id"), reject=("INSERT INTO guarded VALUES (3,50)",)),
    "materialized_view": dict(setup=(
        "CREATE TABLE facts (k INT, v INT)",
        "INSERT INTO facts VALUES (1,1),(1,2),(2,5)",
        "CREATE MATERIALIZED VIEW sums AS SELECT k, sum(v) AS total FROM facts GROUP BY k",
    ), data=("SELECT * FROM sums ORDER BY k",)),
    "partitions": dict(setup=(
        "CREATE TABLE m (city INT, v INT) PARTITION BY RANGE (city)",
        "CREATE TABLE m_low PARTITION OF m FOR VALUES FROM (0) TO (100)",
        "CREATE TABLE m_high PARTITION OF m FOR VALUES FROM (100) TO (1000)",
        "INSERT INTO m VALUES (5,1),(500,2)",
    ), data=("SELECT * FROM m ORDER BY city", "SELECT * FROM m_high")),
    "schemas_and_owners": dict(setup=(
        "CREATE ROLE owner_role",
        "CREATE SCHEMA app AUTHORIZATION owner_role",
        "CREATE SCHEMA plain",
        "CREATE TABLE app.t (id INT PRIMARY KEY)",
        "CREATE TABLE plain.t (id INT PRIMARY KEY)",
        "INSERT INTO app.t VALUES (1)",
    ), data=("SELECT * FROM app.t",)),
    "roles_and_grants": dict(setup=(
        "CREATE ROLE reader",
        "CREATE ROLE writer LOGIN",
        "GRANT reader TO writer",
        "CREATE TABLE secret (id INT PRIMARY KEY, v TEXT)",
        "GRANT SELECT ON secret TO reader",
        "GRANT UPDATE (v) ON secret TO writer",
        "ALTER DEFAULT PRIVILEGES GRANT SELECT ON TABLES TO reader",
    ), data=()),
    "row_level_security": dict(setup=(
        "CREATE ROLE tenant",
        "CREATE TABLE docs (id INT PRIMARY KEY, owner TEXT)",
        "ALTER TABLE docs ENABLE ROW LEVEL SECURITY",
        "CREATE POLICY mine ON docs FOR SELECT TO tenant USING (owner = current_user)",
        "INSERT INTO docs VALUES (1,'tenant')",
    ), data=("SELECT * FROM docs",)),
    "enum_domain_composite": dict(setup=(
        "CREATE TYPE mood AS ENUM ('sad','ok','happy')",
        "CREATE DOMAIN posint AS integer CHECK (VALUE > 0)",
        "CREATE DOMAIN small_pos AS posint CHECK (VALUE < 100)",
        "CREATE TYPE pair AS (a int, b text)",
        "CREATE TABLE typed (id INT PRIMARY KEY, m mood, q small_pos, p pair)",
        "INSERT INTO typed VALUES (1,'happy',5,ROW(1,'x'))",
    ), data=("SELECT id, m::text, q, (p).a, (p).b FROM typed",), reject=("INSERT INTO typed VALUES (2,'ok',0,NULL)",)),
    "comments": dict(setup=(
        "CREATE SCHEMA docs",
        "CREATE TABLE docs.t (id INT PRIMARY KEY, label TEXT)",
        "COMMENT ON TABLE docs.t IS 'table note'",
        "COMMENT ON COLUMN docs.t.label IS 'column note'",
        "COMMENT ON SCHEMA docs IS 'schema note'",
        "CREATE ROLE noted",
        "COMMENT ON ROLE noted IS 'role note'",
    ), data=()),
    "routines_triggers_rules": dict(setup=(
        "CREATE TABLE r (id INT PRIMARY KEY, v INT)",
        "CREATE TABLE log (id INT)",
        "CREATE FUNCTION add_default(x int, y int DEFAULT 2) RETURNS int LANGUAGE sql AS 'SELECT x + y'",
        "CREATE FUNCTION bump() RETURNS TRIGGER LANGUAGE plpgsql AS 'BEGIN NEW.v := NEW.v + 10; RETURN NEW; END'",
        "CREATE TRIGGER r_bump BEFORE INSERT ON r FOR EACH ROW EXECUTE FUNCTION bump()",
        "CREATE RULE r_log AS ON DELETE TO r DO ALSO INSERT INTO log VALUES (OLD.id)",
        "INSERT INTO r VALUES (1,1)",
    ), data=("SELECT * FROM r", "SELECT add_default(1), add_default(1,5)")),
    "large_objects": dict(setup=(
        "SELECT lo_from_bytea(424242, 'payload'::bytea)",
        "COMMENT ON LARGE OBJECT 424242 IS 'blob'",
    ), data=("SELECT encode(lo_get(424242),'escape')",), options=("--large-object-pages", "64")),
    "composite_of_row_type": dict(setup=(
        # The type follows its row type's table; a table using it follows it.
        "CREATE TABLE rowsrc (id INT, v TEXT)",
        "CREATE TYPE wrapper AS (r rowsrc, n INT)",
        "CREATE TABLE wrapped (id INT PRIMARY KEY, w wrapper)",
        "INSERT INTO rowsrc VALUES (1,'x')",
        "INSERT INTO wrapped VALUES (1, ROW(ROW(7,'seven'),5)), (2, NULL)",
    ), data=("SELECT * FROM rowsrc", "SELECT id, (w).n, ((w).r).id, ((w).r).v FROM wrapped ORDER BY id"),
        reject=("DROP TABLE rowsrc", "INSERT INTO wrapped VALUES (1, NULL)")),
}


def connect(server):
    return server.connect()


def run(server, statements):
    pg = connect(server)
    try:
        for statement in statements:
            pg.ok(statement)
    finally:
        pg.close()


def snapshot(server, data):
    """Every probe's rows (or its error) in order."""
    pg = connect(server)
    try:
        out = []
        for probe in PROBES + tuple(data):
            messages = pg.query(probe)
            errors = wire.errors(messages)
            out.append((probe, ("error", errors[0].get("C")) if errors else wire.rows(messages)))
        return out
    finally:
        pg.close()


def rejects(server, statements):
    pg = connect(server)
    try:
        for statement in statements:
            messages = pg.query(statement)
            assert wire.errors(messages), f"restored constraint lost: {statement!r} accepted"
    finally:
        pg.close()


def compare(label, want, got):
    for (probe, expected), (_, actual) in zip(want, got):
        assert expected == actual, f"{label}: {probe}\n  source   {expected!r}\n  restored {actual!r}"


def bootstrap(binary, wal, stem, options=()):
    return subprocess.run([str(binary), "--data", str(wal), "--bootstrap-checkpoint",
                           "--checkpoint-stem", str(stem), "--checkpoint-id", IDENTITY, *options],
                          capture_output=True, text=True, timeout=120)


def exercise(binary, root, name, case, probe_only):
    options = ("--workers", "1", *case.get("options", ()))
    wal = root / f"{name}.wal"
    stem = root / name
    data = case.get("data", ())
    with DurableServer(binary, wal, create=True, storage_options=options) as server:
        run(server, case["setup"])
        source = snapshot(server, data)
    before = wal_bytes(wal)
    created = bootstrap(binary, wal, stem, case.get("options", ()))
    assert wal_bytes(wal) == before, "bootstrap changed its source WAL"
    if created.returncode != 0:
        reason = created.stderr.strip().splitlines()[-1] if created.stderr.strip() else str(created.returncode)
        if not probe_only:
            assert case.get("refused"), f"{name}: bootstrap refused: {created.stderr}"
            assert not stem.with_suffix(".manifest").exists() and not stem.with_suffix(".g1.image").exists()
        return {"class": name, "bootstrap": "refused", "reason": reason}
    if not probe_only:
        assert not case.get("refused"), f"{name}: an unsupported layout bootstrapped"
        assert selector(stem) == 1
    result = {"class": name, "bootstrap": "ok"}
    with CheckpointServer(binary, stem, storage_options=options) as server:
        reopened = snapshot(server, data)
    try:
        compare(name + " (bootstrap)", source, reopened)
        result["reopen"] = "equal"
    except AssertionError as failure:
        if not probe_only:
            raise
        result["reopen"] = str(failure).splitlines()[0]
        return result
    # A live generation of the same catalog: published at the next commit.
    with CheckpointServer(binary, stem, storage_options=(*options, "--checkpoint-every", "1")) as server:
        run(server, ("CREATE TABLE marker (id INT PRIMARY KEY)", "INSERT INTO marker VALUES (1)"))
        generation = selector(stem)
    result["live_generation"] = generation
    if not probe_only:
        assert generation >= 2, f"{name}: no live generation was published"
    with CheckpointServer(binary, stem, storage_options=options) as server:
        run(server, ("DROP TABLE marker",))
    with CheckpointServer(binary, stem, storage_options=options) as server:
        again = snapshot(server, data)
        if not probe_only:
            rejects(server, case.get("reject", ()))
    try:
        compare(name + " (live generation)", source, again)
        result["live_reopen"] = "equal"
    except AssertionError as failure:
        if not probe_only:
            raise
        result["live_reopen"] = str(failure).splitlines()[0]
    return result


def everything(binary, root):
    """Every supported class in one database, with suffix WAL after the image."""
    statements = []
    data = []
    reject = []
    for name, case in CLASSES.items():
        if case.get("refused") or case.get("options") or name in ("foreign_key_later_slot",):
            continue
        # The classes' relation, type and role names are distinct.
        statements.extend(case["setup"])
        data.extend(case.get("data", ()))
        reject.extend(case.get("reject", ()))
    return {"setup": statements, "data": data, "reject": reject}


def main():
    args = argparse.ArgumentParser(description=__doc__)
    root = Path(__file__).resolve().parents[1] / "sig-out" / "bin"
    suffix = ".exe" if os.name == "nt" else ""
    args.add_argument("--binary", type=Path, default=root / ("ramsql" + suffix))
    args.add_argument("--probe", action="store_true")
    args.add_argument("--only", action="append")
    options = args.parse_args()
    binary = options.binary.resolve()
    output = Path(tempfile.mkdtemp(prefix="ramsql-checkpoint-catalog-"))
    results = []
    for name, case in CLASSES.items():
        if options.only and name not in options.only:
            continue
        results.append(exercise(binary, output, name, case, options.probe))
        if options.probe:
            print(json.dumps(results[-1], sort_keys=True), flush=True)
    if not options.only:
        results.append(exercise(binary, output, "everything", everything(binary, output), options.probe))
        if options.probe:
            print(json.dumps(results[-1], sort_keys=True), flush=True)
    print(json.dumps({"suite": "checkpoint_catalog", "pass": True, "probe": options.probe,
                      "classes": len(results),
                      "bootstrapped": sum(r["bootstrap"] == "ok" for r in results),
                      "refused": sorted(r["class"] for r in results if r["bootstrap"] == "refused"),
                      "evidence_directory": str(output)}, sort_keys=True))


if __name__ == "__main__":
    main()
