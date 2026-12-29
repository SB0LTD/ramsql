"""Independent CLI and PG admission checks for machine-scoped memory grants."""
import argparse
import json
import mmap
import os
from pathlib import Path
import subprocess
import tempfile
import time
from test_server import PG, Server, errors, startup_packet, expect_closed

ROOT=Path(__file__).resolve().parents[1]

def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary',type=Path,default=ROOT/'sig-out/bin'/('ramsql.exe' if os.name=='nt' else 'ramsql'))
    args=parser.parse_args();binary=args.binary.resolve(strict=True)
    def report(*arguments):
        result=subprocess.run([str(binary),'--machine-capacity',*arguments],capture_output=True,timeout=15)
        assert result.returncode==0 and not result.stderr,result
        return json.loads(result.stdout)
    native=report('--workers','1')
    assert native['scope']=='machine_capacity' and native['usable_cpus']>0
    assert 0<=native['available_physical']<=native['physical_total']
    assert native['process_budget_bytes']<=native['physical_total']
    assert native['preferred_storage_bytes']+native['preferred_execution_bytes']==native['shared_pool_bytes']
    assert native['server_region_budgeting'] and not native['elastic_sql_storage'] and not native['parallel_sql']
    assert native['startup_fits'] is (native['startup_region_bytes']<=native['new_region_bytes'])
    automatic=report('--max-clients','4')
    assert 1<=automatic['read_workers']<=min(automatic['suggested_cpu_workers'],4)
    assert automatic['parallel_sql'] is (automatic['read_workers']>1)
    assert report('--workers','auto','--max-clients','1')['read_workers']==1
    assert report('--protocol','mysql')['read_workers']==1
    assert report('--workers','auto','--memory-budget','1')['read_workers']==1
    with Server(binary,max_clients=4,extra_arguments=('--workers','auto')) as server:
        client=PG(server.raw())
        try:
            client.startup()
            client.ok('SELECT 1',[['1']])
        finally:
            client.close()
    capped=report('--memory-budget',str(256*1024**2),'--os-headroom',str(32*1024**2))
    assert capped['process_budget_bytes']<=256*1024**2 and capped['headroom_bytes']==32*1024**2
    with tempfile.TemporaryDirectory(prefix='ramsql-machine-capacity-') as directory:
        wal=Path(directory)/'must-not-exist.wal'
        large=report('--data',str(wal),'--rows','100000000')
        assert large['startup_region_bytes']>native['startup_region_bytes']
        assert large['startup_fits'] is (large['startup_region_bytes']<=large['new_region_bytes'])
        assert not wal.exists()
        tight_options=('--data',str(wal),'--create-data','--memory-budget','1')
        tight=report(*tight_options)
        assert tight['startup_region_bytes']==native['startup_region_bytes']
        assert tight['startup_fits'] is False and tight['startup_region_bytes']>tight['new_region_bytes']
        failed=subprocess.run([str(binary),'--serve','--insecure-local',*tight_options,'--port','0'],
                              capture_output=True,timeout=15)
        assert failed.returncode==1 and not failed.stdout and not wal.exists() and b'BudgetExceeded' in failed.stderr,failed
    for bad in (['--memory-budget','0'],['--memory-budget','-1'],['--memory-budget','18446744073709551616']):
        result=subprocess.run([str(binary),'--machine-capacity',*bad],capture_output=True,timeout=15)
        assert result.returncode==2,(bad,result)
    caps=json.loads(subprocess.check_output([str(binary),'--capabilities','--workers','1']))
    regions=[caps[key] for key in ('backing_bytes','query_workspace_bytes','client_metadata_bytes')]
    assert native['legacy_startup_bytes']==sum(regions)
    assert native['startup_region_bytes']==sum((size+mmap.PAGESIZE-1)//mmap.PAGESIZE*mmap.PAGESIZE for size in regions)
    # Include native image commitment and real startup requirements. A fixed
    # 256 MiB cap is not portable across architectures/build modes/toolchains.
    # Allow a few complete client buffers, but fewer than the 32 SQL slots: the
    # slack below is 32 MiB and more, however little of it the start used.
    # Admission charges each client its bounded working set (server lane,
    # B12 wave 7), not its whole result and response reservation.
    per_client=caps['admission_bytes_per_client']+128*1024
    # Table banks: the server writes its 4,096 table descriptors and the
    # schema region's relation table at startup (about 21 MiB more resident
    # than eight fixed slots), which the --machine-capacity process never
    # touches. Windows commits whole reservations up front, so those pages
    # are already in startup_region_bytes there.
    fixed=16*1024**2 if caps.get('table_banks') and os.name!='nt' else 0
    for workers in (1,4):
        if workers>1:
            if not caps['native_workers_available']:
                continue
        fixture=report('--max-clients','32','--workers',str(workers))
        existing=max(fixture['process_committed'],fixture['process_resident'])
        byte_cap=existing+fixture['startup_region_bytes']+per_client*2+max(16*1024**2,per_client//2)+fixed
        with Server(binary,max_clients=32,extra_arguments=('--memory-budget',str(byte_cap),
                    '--os-headroom',str(32*1024**2),'--workers',str(workers))) as server:
            held=[]
            try:
                rejection=None
                for _ in range(32):
                    client=PG(server.raw());client.sock.sendall(startup_packet())
                    messages=[]
                    while True:
                        message=client.message();messages.append(message)
                        if message[0] in (b'E',b'Z'):
                            break
                    failure=errors(messages)
                    if failure:
                        assert failure[0]['C']=='53200' and failure[0]['S']=='FATAL',failure
                        expect_closed(client);client.close(terminate=False);rejection=failure;break
                    assert messages[-1][0]==b'Z',messages
                    held.append(client)
                assert held and rejection is not None,(workers,len(held),rejection)
                for client in held:
                    client.ok('SELECT 1',[['1']])
                released=held.pop();released.close()
                time.sleep(0.1)
                replacement=PG(server.raw())
                try:
                    replacement.startup();replacement.ok('SELECT 1',[['1']])
                finally:
                    replacement.close()
            finally:
                for client in held:
                    client.close()
    # --capacity auto sizes every budget not set explicitly from this machine.
    def capabilities(*arguments):
        result=subprocess.run([str(binary),'--capabilities',*arguments],capture_output=True,timeout=60)
        assert result.returncode==0 and not result.stderr,result
        return json.loads(result.stdout)
    auto=capabilities('--capacity','auto')
    assert auto['rows_per_table']>=4096 and auto['work_rows']>=4096 and auto['clients']>=4 and auto['workers']>=1,auto
    sized=capabilities('--capacity','auto','--rows','8192','--max-clients','6','--workers','2')
    assert sized['rows_per_table']==8192 and sized['clients']==6 and sized['workers']==2,sized
    machine=report('--capacity','auto')
    assert machine['startup_fits'],machine
    assert subprocess.run([str(binary),'--capabilities','--capacity','sometimes'],capture_output=True,timeout=15).returncode==2
    # A plan that cannot fit fails before mapping anything, naming its bytes.
    refused=subprocess.run([str(binary),'--memory','--insecure-local','--port','0','--rows','100000000',
        '--os-headroom',str(1<<20)],capture_output=True,timeout=60)
    assert refused.returncode==1 and b'startup needs ' in refused.stderr and b'--capacity auto' in refused.stderr,refused
    print('PASS machine capacity: native facts, checked plans, preflight, startup and real PG memory admission/reuse')

if __name__=='__main__':
    main()
