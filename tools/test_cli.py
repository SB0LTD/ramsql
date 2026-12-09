"""Exercise the built RAMSQL command line and its bounded stdin protocol."""

import argparse
import json
import mmap
import os
from pathlib import Path
import subprocess
import tempfile
from release_matrix import source_version


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    default_binary = Path(__file__).resolve().parents[1] / "sig-out" / "bin"
    default_binary /= "ramsql.exe" if os.name == "nt" else "ramsql"
    parser.add_argument("--binary", type=Path, default=default_binary)
    parser.add_argument("--expect-integral-version-banks", action="store_true")
    parser.add_argument("--expect-compact-version-stamps", action="store_true")
    args = parser.parse_args()
    binary = args.binary.resolve()

    def run(arguments=(), source=None):
        return subprocess.run(
            [str(binary), *arguments],
            input=None if source is None else source.encode("utf-8"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=15,
            check=False,
        )

    def expect(label, result, status=0, stdout=b"", stderr=b""):
        actual = (result.returncode, result.stdout, result.stderr)
        expected = (status, stdout, stderr)
        assert actual == expected, f"{label}: expected {expected!r}, got {actual!r}"

    expect("version", run(["--version"]), stdout=("ramsql " + source_version() + "\n").encode())
    # The Windows icon/version resource names the same release.
    resource = (Path(__file__).resolve().parents[1] / "src" / "windows" / "ramsql.rc").read_text(encoding="utf-8")
    numeric = ",".join((source_version().split("-")[0].split(".") + ["0"])[:4])
    assert f"FILEVERSION {numeric}" in resource and f'"ProductVersion", "{source_version()}"' in resource, "src/windows/ramsql.rc version"
    help_result = run(["--help"])
    assert help_result.returncode == 0 and not help_result.stderr, help_result
    assert b"ramsql" in help_result.stdout and b"--stdin" in help_result.stdout
    assert b"--version" in help_result.stdout and b"--create-data" in help_result.stdout
    described = run(["--capabilities", "--rows", "1024", "--versions", "3072", "--workers", "1"])
    assert described.returncode == 0 and not described.stderr, described
    caps = json.loads(described.stdout)
    assert caps['version'] == source_version() and caps['production_ready'] is False
    assert caps['postgres_compat_major'] == 18
    for major in ('16', '18'):
        for command in ('--capabilities', '--machine-capacity'):
            profile = run([command, '--workers', '1', '--postgres-compat', major])
            assert profile.returncode == 0 and not profile.stderr, profile
            assert json.loads(profile.stdout)['postgres_compat_major'] == int(major)
    for major in ('15', '17', '19', '18.7', ''):
        rejected = run(['--capabilities', '--postgres-compat', major])
        assert rejected.returncode == 2 and not rejected.stdout and b'InvalidServerOptions' in rejected.stderr, rejected
    assert caps['rows_per_table'] == 1024 and caps['versions_per_table'] == 3072
    assert caps['backing_bytes'] > 0 and caps['columns'] > 0 and caps['result_rows'] > 0
    assert caps['tls'] is False and caps['bind'] == '127.0.0.1'
    assert caps['postgres_scram_catalog_roles'] is True and caps['postgres_scram_credential_limit'] == 512
    assert caps['sql_execution_workers']==1 and caps['exclusive_sql_workers']==1
    assert caps['parallel_simple_reads'] is False
    cache_fields = ('read_cache_bytes', 'read_cache_region_bytes', 'read_cache_entries', 'read_cache_rows_per_entry',
                    'read_cache_projected_bytes', 'read_cache_projected_entries', 'read_cache_projected_rows_per_entry')
    assert all(caps[field] == 0 for field in cache_fields)
    cache_limit = 8 * 1024 * 1024
    cache_flags = ['--read-cache-bytes', str(cache_limit)]
    for options in (['--workers', '1', *cache_flags],
                    ['--workers', 'auto', '--max-clients', '1', *cache_flags],
                    ['--workers', 'auto', '--memory-budget', '1', *cache_flags],
                    ['--workers', '2', '--protocol', 'mysql', *cache_flags],
                    ['--workers', '2', '--read-cache-bytes', '1']):
        rejected = run(['--capabilities', *options])
        assert rejected.returncode == 2 and not rejected.stdout and b'InvalidServerOptions' in rejected.stderr, rejected
    if caps['native_workers_available'] and caps['compiled_clients'] >= 2:
        parallel = ['--rows', '1024', '--versions', '3072', '--workers', '2']
        cached = json.loads(run(['--capabilities', *parallel, *cache_flags]).stdout)
        assert 0 < cached['read_cache_bytes'] <= cache_limit and cached['read_cache_entries'] > 0
        assert cached['read_cache_rows_per_entry'] == min(128, cached['result_rows'])
        charged = (cached['read_cache_bytes'] + mmap.PAGESIZE - 1) // mmap.PAGESIZE * mmap.PAGESIZE
        assert cached['read_cache_region_bytes'] == charged
        baseline_plan = json.loads(run(['--machine-capacity', *parallel]).stdout)
        cached_plan = json.loads(run(['--machine-capacity', *parallel, *cache_flags]).stdout)
        assert all(cached_plan[field] == cached[field] for field in cache_fields)
        assert cached_plan['legacy_startup_bytes'] - baseline_plan['legacy_startup_bytes'] == cached['read_cache_bytes']
        assert cached_plan['startup_region_bytes'] - baseline_plan['startup_region_bytes'] == charged
        assert cached['read_cache_projected_entries'] == 0
        large = ['--workers', '2', '--max-clients', '2', '--result-rows', '2048',
                 '--table-rows', ','.join(['65536'] + ['1'] * (caps['tables'] - 1)),
                 '--table-versions', ','.join(['131072'] + ['2'] * (caps['tables'] - 1))]
        large_budget = 256 * 1024 * 1024
        large_flags = ['--read-cache-bytes', str(large_budget)]
        medium = json.loads(run(['--capabilities', *large, *large_flags]).stdout)
        assert 0 < medium['read_cache_projected_bytes'] <= large_budget // 8
        assert medium['read_cache_projected_entries'] >= 8
        assert medium['read_cache_projected_rows_per_entry'] == 2048
        assert medium['read_cache_rows_per_entry'] == 128
        assert medium['read_cache_bytes'] <= large_budget
        medium_plan = json.loads(run(['--machine-capacity', *large, *large_flags]).stdout)
        assert all(medium_plan[field] == medium[field] for field in cache_fields)
    with tempfile.TemporaryDirectory(prefix='ramsql-cache-scope-') as directory:
        wal = Path(directory) / 'must-not-be-created.wal'
        rejected = run(['--serve', '--database-cluster', '--workers', '1', '--insecure-local',
                        '--data', str(wal), '--create-data', *cache_flags])
        assert rejected.returncode == 2 and not rejected.stdout and b'InvalidServerOptions' in rejected.stderr, rejected
        assert not wal.exists()
    if caps.get('table_banks'):
        # Table banks: tables take table and schema memory at CREATE; the
        # per-slot storage options of the fixed-slot layout are refused.
        assert caps['integral_version_banks'] is True and caps['row_storage'] == 'typed', caps
        assert caps['table_integral_words'] == [] and caps['table_memory_bytes'] > 0 and caps['schema_memory_bytes'] > 0, caps
        for refused in (['--table-integral-words', '1'], ['--row-storage', 'dense'],
                        ['--table-versions', '8'], ['--initial-rows', '0'], ['--table-memory', '0'],
                        ['--rows', '4', '--initial-rows', '8'], ['--schema-memory', '1MiB']):
            for command in ('--capabilities', '--machine-capacity'):
                rejected = run([command, *refused])
                assert rejected.returncode in (1, 2) and not rejected.stdout, (refused, rejected)
        sized = json.loads(run(['--capabilities', '--rows', '16', '--table-rows', '1000,10', '--table-versions', '3000,20']).stdout)
        assert sized['rows_per_table'] == 1000 and sized['versions_per_table'] == 3000, sized
        assert sized['table_memory_bytes'] < caps['table_memory_bytes'], (sized, caps)
    else:
        assert caps['integral_version_banks'] is args.expect_integral_version_banks, caps
        assert caps['compact_version_stamps'] is args.expect_compact_version_stamps, caps
        if args.expect_compact_version_stamps:
            assert caps['storage_version_bytes'] == 32, caps
        elif args.expect_integral_version_banks:
            assert caps['storage_version_bytes'] == 48, caps
        slots = caps['tables']
        assert caps['table_integral_words'] == [0] * slots, caps
        assert caps['typed_bank_memory_profile'] is False
        assert caps['packed_hash_load_percent'] == 50, caps
        assert caps['query_reference_bytes'] == 4 * caps['query_refs']
        capacity_args = ['--rows', '1024', '--versions', '3072', '--workers', '1']
        def integral_args(words):
            return ['--table-integral-words', ','.join(map(str, words))]
        compact = [1] + [0] * (slots - 1)
        candidate = run(['--capabilities', *capacity_args, *integral_args(compact)])
        if args.expect_integral_version_banks:
            assert candidate.returncode == 0 and not candidate.stderr, candidate
            parsed = json.loads(candidate.stdout)
            assert parsed['table_integral_words'] == compact and parsed['integral_version_banks'] is True
            assert parsed['table_rows'] == caps['table_rows'] and parsed['table_versions'] == caps['table_versions']
            # Typed rows are the default and lay out no row data at startup;
            # fixed banks and explicit dense storage lay it out per slot.
            assert caps['row_storage'] == 'typed' and parsed['row_storage'] == 'dense', (caps, parsed)
            dense_caps = json.loads(run(['--capabilities', *capacity_args, '--row-storage', 'dense']).stdout)
            assert dense_caps['row_storage'] == 'dense' and caps['backing_bytes'] < dense_caps['backing_bytes'], (caps, dense_caps)
            assert parsed['backing_bytes'] < dense_caps['backing_bytes'], (parsed, dense_caps)
            zeros = run(['--capabilities', *capacity_args, *integral_args([0] * slots)])
            assert zeros.returncode == 0 and json.loads(zeros.stdout) == dense_caps, zeros
            clash = run(['--capabilities', *capacity_args, '--row-storage', 'typed', *integral_args(compact)])
            assert clash.returncode == 2 and b'InvalidServerOptions' in clash.stderr, clash
            with tempfile.TemporaryDirectory(prefix='ramsql-typed-capacity-') as directory:
                wal = Path(directory) / 'must-not-be-created.wal'
                large = ['--table-rows', ','.join(map(str, [100_000_000] + [1] * (slots - 1))),
                         '--table-versions', ','.join(map(str, [100_065_536] + [2] * (slots - 1))),
                         *integral_args([6] + [0] * (slots - 1)), '--work-rows', '65536',
                         '--max-clients', '4', '--data', str(wal), '--create-data']

                def facts(command, *arguments):
                    inspected = run([command, *large, *arguments])
                    assert inspected.returncode == 0 and not inspected.stderr, inspected
                    assert not wal.exists()
                    return json.loads(inspected.stdout)

                stock = facts('--capabilities')
                lean_flag = '--typed-bank-memory-profile'
                lean = facts('--capabilities', lean_flag)
                observed = facts('--machine-capacity', lean_flag, '--memory-budget', '1')
                assert observed['startup_fits'] is False and observed['new_region_bytes'] == 0
                assert observed['startup_region_bytes'] >= observed['legacy_startup_bytes']
                for key in ('backing_bytes', 'query_workspace_bytes', 'query_refs', 'query_reference_bytes',
                            'read_context_payload_bytes_per_worker', 'table_storage', 'typed_bank_memory_profile',
                            'compact_version_stamps', 'storage_version_bytes'):
                    assert observed[key] == lean[key], (key, observed, lean)
                assert lean['typed_bank_memory_profile'] is True
                packed = facts('--capabilities', lean_flag, '--packed-hash-load-75')
                assert packed['packed_hash_load_percent'] == 75, packed
                assert packed['table_storage'] == lean['table_storage']
                assert packed['backing_bytes'] == lean['backing_bytes'] - 1_073_741_824
                assert lean['query_refs'] == 65536 * 4 * (caps['relations'] + 4)
                assert stock['query_refs'] == max(400_000_000, lean['query_refs'])
                assert lean['table_storage'][0] == dict(rows=100_000_000, versions=100_065_536,
                    integral_row_words=6, committed_scan_projection=False, secondary_hashes=0)
                assert lean['table_storage'][1:] == stock['table_storage'][1:]
                assert stock['table_storage'][0]['secondary_hashes'] > 0
                if caps['columns'] == 8 and stock['table_storage'][0]['committed_scan_projection']:
                    hash_bytes = stock['table_storage'][0]['secondary_hashes'] * 268_435_456 * 4
                    removed = 7_700_000_000 + hash_bytes + stock['query_reference_bytes'] - lean['query_reference_bytes']
                    assert stock['backing_bytes'] - lean['backing_bytes'] == removed
                    assert observed['startup_region_bytes'] < 14_347_884_288
                overridden = facts('--capabilities', lean_flag, '--query-refs', str(lean['query_refs'] + 123))
                assert overridden['query_refs'] == lean['query_refs'] + 123
                # References end the table region and cost exactly 4 bytes each
                # while no aligned region follows them (value heap off).
                inline = facts('--capabilities', lean_flag, '--value-heap-bytes', '0')
                inline_more = facts('--capabilities', lean_flag, '--value-heap-bytes', '0',
                                    '--query-refs', str(inline['query_refs'] + 123))
                assert inline_more['backing_bytes'] == inline['backing_bytes'] + 123 * 4
                # The value heap and its scratch start 16-byte aligned after the
                # cursor pool (storagePlan): the same growth, rounded to 16 bytes.
                growth = overridden['backing_bytes'] - lean['backing_bytes']
                if lean['value_heap_bytes'] == 0:
                    assert growth == 123 * 4, growth
                else:
                    assert growth % 16 == 0 and abs(growth - 123 * 4) < 16, growth
            for flags in ([lean_flag], [lean_flag, *integral_args([0] * slots)],
                          ['--packed-hash-load-75'], ['--packed-hash-load-75', *integral_args([0] * slots)],
                          ['--query-refs', '1', *integral_args(compact)],
                          [lean_flag, '--query-refs', '0', *integral_args(compact)],
                          [lean_flag, '--query-refs', '2147483648', *integral_args(compact)]):
                rejected = run(['--machine-capacity', *flags])
                assert rejected.returncode == 2 and not rejected.stdout and b'InvalidServerOptions' in rejected.stderr, rejected
        else:
            assert candidate.returncode == 2 and b'InvalidServerOptions' in candidate.stderr, candidate
            packed = run(['--capabilities', '--packed-hash-load-75', *integral_args(compact)])
            assert packed.returncode == 2 and not packed.stdout and b'InvalidServerOptions' in packed.stderr, packed
            rejected = run(['--machine-capacity', '--typed-bank-memory-profile', *integral_args(compact)])
            assert rejected.returncode == 2 and not rejected.stdout and b'InvalidServerOptions' in rejected.stderr, rejected
        for invalid in ([0] * (slots - 1), [0] * (slots + 1), [-1] + compact[1:],
                        [1 << 62] + compact[1:]):
            for command in ('--capabilities', '--machine-capacity'):
                rejected = run([command, *capacity_args, *integral_args(invalid)])
                assert rejected.returncode in (1, 2) and not rejected.stdout, rejected
                assert any(reason in rejected.stderr for reason in
                           (b'InvalidServerOptions', b'InvalidParameterValue', b'InvalidCharacter', b'Overflow')), rejected
    automatic = json.loads(run(["--capabilities", "--workers", "auto", "--max-clients", "2"]).stdout)
    assert 1 <= automatic['workers'] <= 2 and automatic['exclusive_sql_workers'] == 1
    assert automatic['parallel_simple_reads'] is (automatic['workers'] > 1)
    assert run(["--capabilities", "--workers", "0"]).returncode == 2
    if caps['native_workers_available'] and caps['compiled_clients'] >= 17:
        higher = json.loads(run(["--capabilities", "--workers", "17", "--max-clients", "17"]).stdout)
        assert higher['workers'] == 17 and higher['exclusive_sql_workers'] == 1
    with tempfile.TemporaryDirectory(prefix='ramsql-capabilities-') as directory:
        wal = Path(directory) / 'must-not-be-created.wal'
        inspected = subprocess.run([str(binary), '--capabilities', '--data', str(wal)],
                                  capture_output=True, timeout=15)
        assert inspected.returncode == 0 and not wal.exists(), inspected
        inspected = subprocess.run([str(binary), '--capabilities', '--create-data', '--data', str(wal)],
                                  capture_output=True, timeout=15)
        assert inspected.returncode == 0 and not wal.exists(), inspected
        # --create-data never combines with --memory or offline backup.
        for arguments in (['--memory', '--create-data'], ['--create-data', '--memory'],
                          ['--data', str(wal), '--create-data', '--backup-to', str(wal) + '.backup']):
            rejected = subprocess.run([str(binary), *arguments, '--insecure-local', '--port', '0'],
                                      capture_output=True, timeout=15)
            assert rejected.returncode == 2 and b'RAMSQL' not in rejected.stdout, (arguments, rejected)
            assert b'InvalidServerOptions' in rejected.stderr, (arguments, rejected.stderr)
            assert not wal.exists() and not Path(str(wal) + '.backup').exists(), arguments
    for arguments in (["--unknown"], ["--version", "extra"], ["--stdin", "--unknown"]):
        unknown = run(arguments, "")
        assert unknown.returncode == 2, (arguments, unknown.returncode, unknown.stderr)

    for invalid in (["--port"], ["--port", "65536"], ["--protocol", "oracle"], ["--max-clients", "0"], ["--max-clients", str(caps["compiled_clients"] + 1)], ["--idle-ms", "0"], ["--reactor-spin-us"], ["--reactor-spin-us", "100001"], ["--reactor-spin-us", "-1"], ["--rows"], ["--rows", "0"], ["--rows", "18446744073709551615"], ["--versions"], ["--versions", "1"], ["--max-query-work"], ["--max-query-work", "-1"], ["--max-query-work", "18446744073709551616"], ["--demo", "--port", "0"]):
        bad = run(invalid)
        assert bad.returncode == 2, (invalid, bad.returncode, bad.stderr)
    demo = run(["--demo"])
    assert demo.returncode == 0 and demo.stdout and not demo.stderr, demo
    expect("explicit demo", run(["--demo"]), stdout=demo.stdout)
    expect("empty stream", run(["--stdin"], "\n \t\r\n\n"))

    statements = "\n".join([
        "CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT NOT NULL, active BOOLEAN);",
        "INSERT INTO items VALUES (2, 'beta', false);",
        "INSERT INTO items VALUES (1, 'alpha', true);",
        "SELECT id, name, active FROM items ORDER BY id;",
        "UPDATE items SET name = 'updated' WHERE id = 2;",
        "DELETE FROM items WHERE id = 1;",
        "SELECT id, name, active FROM items;",
        "DROP TABLE items;",
        "",
    ])
    expect(
        "database persists across statements",
        run(["--stdin"], statements),
        stdout=(
            b"OK 0\nOK 1\nOK 1\nid\tname\tactive\n"
            b"1\talpha\tTRUE\n2\tbeta\tFALSE\n"
            b"OK 1\nOK 1\nid\tname\tactive\n2\tupdated\tFALSE\nOK 0\n"
        ),
    )

    expect(
        "errors preserve rows and stream continues",
        run(["--stdin"], "\n".join([
            "CREATE TABLE items (id INTEGER PRIMARY KEY);",
            "INSERT INTO items VALUES (1);",
            "INSERT INTO items VALUES (1);",
            "SELECT * FROM missing;",
            "INSERT INTO items VALUES (2);",
            "SELECT * FROM items ORDER BY id;",
            "",
        ])),
        status=1,
        stdout=b"OK 0\nOK 1\nOK 1\nid\n1\n2\n",
        stderr=b"error: PrimaryKeyViolation\nerror: TableNotFound\n",
    )

    expect(
        "UTF-8, escaped quotes and NULL cells",
        run(["--stdin"], "\n".join([
            "CREATE TABLE notes (value TEXT, optional TEXT);",
            "INSERT INTO notes VALUES ('café שלום 🌍''s', NULL);",
            "SELECT * FROM notes;",
            "",
        ])),
        stdout="OK 0\nOK 1\nvalue\toptional\ncafé שלום 🌍's\tNULL\n".encode("utf-8"),
    )

    expect(
        "text cells escape TSV controls and backslashes",
        run(["--stdin"], "\n".join([
            "CREATE TABLE notes (value TEXT);",
            "INSERT INTO notes VALUES ('left\tmiddle\rright\\tail');",
            "SELECT * FROM notes;",
            "",
        ])),
        stdout=b"OK 0\nOK 1\nvalue\nleft\\tmiddle\\rright\\\\tail\n",
    )

    # A complete SQL prefix followed by excessive whitespace must never run.
    # The next line verifies both that the row was not inserted and that line
    # processing resumed after discarding the entire oversized statement.
    expect(
        "oversized line is discarded atomically",
        run(["--stdin"], "\n".join([
            "CREATE TABLE items (id INTEGER);",
            "INSERT INTO items VALUES (7);" + " " * 4096,
            "SELECT * FROM items;",
            "INSERT INTO items VALUES (8);",
            "SELECT * FROM items;",
            "",
        ])),
        status=1,
        stdout=b"OK 0\nid\nOK 1\nid\n8\n",
        stderr=b"error: StatementTooLong\n",
    )

    expect(
        "unterminated final statement",
        run(["--stdin"], "CREATE TABLE items (id INTEGER);\r\nSELECT * FROM items;"),
        stdout=b"OK 0\nid\n",
    )

    create = "CREATE TABLE items (id INTEGER);"
    expect(
        "line at the fixed capacity",
        run(["--stdin"], create.ljust(4096) + "\nSELECT * FROM items;\n"),
        stdout=b"OK 0\nid\n",
    )
    expect(
        "oversized unterminated line",
        run(["--stdin"], create.ljust(4097)),
        status=1,
        stderr=b"error: StatementTooLong\n",
    )
    print("PASS RAMSQL CLI: arguments, demo, SQL stream, error recovery, bounded lines and EOF")


if __name__ == "__main__":
    main()
