"""Diagnostic: flat profile of one perf.data by short symbol and by instruction.

Symbols lose their generic arguments (everything inside parentheses), and the
hottest instructions are mapped to source lines with addr2line when the binary
carries line tables.
"""
import collections
import subprocess
import sys


def short(name):
    out, depth = [], 0
    for ch in name:
        if ch == '(':
            depth += 1
            if depth == 1:
                out.append('()')
            continue
        if ch == ')':
            depth -= 1
            continue
        if depth == 0:
            out.append(ch)
    return ''.join(out)


def main():
    perf, data, binary = sys.argv[1:4]
    top_ips = int(sys.argv[4]) if len(sys.argv) > 4 else 30
    script = subprocess.run([perf, 'script', '-i', data, '-F', 'ip,sym'], capture_output=True, text=True).stdout
    by_ip, by_sym, names = collections.Counter(), collections.Counter(), {}
    total = 0
    for line in script.splitlines():
        parts = line.strip().split(None, 1)
        if not parts:
            continue
        try:
            ip = int(parts[0], 16)
        except ValueError:
            continue
        sym = short(parts[1]) if len(parts) > 1 else '?'
        total += 1
        by_ip[ip] += 1
        by_sym[sym] += 1
        names[ip] = sym
    if total == 0:
        print('no samples')
        return
    print(f'samples {total}')
    for sym, n in by_sym.most_common(18):
        print(f'{100 * n / total:6.2f}%  {sym[:150]}')
    hot = [ip for ip, _ in by_ip.most_common(top_ips)]
    lines = {}
    if hot:
        result = subprocess.run(['addr2line', '-e', binary, '-a', *[hex(ip) for ip in hot]], capture_output=True, text=True).stdout.split('\n')
        i = 0
        while i < len(result) - 1:
            if result[i].startswith('0x'):
                lines[int(result[i], 16)] = result[i + 1].rsplit('/', 2)[-1] if i + 1 < len(result) else '?'
                i += 2
            else:
                i += 1
    print('hot instructions:')
    for ip in hot:
        print(f'{100 * by_ip[ip] / total:6.2f}%  {ip:#x}  {lines.get(ip, "?")[:60]:60}  {names[ip][-70:]}')
    # Disassembly around the hottest instructions of the executor's lane task.
    shown = 0
    for ip in hot:
        if 'LaneJob' not in names[ip] or shown == 2:
            continue
        shown += 1
        dump = subprocess.run(['objdump', '-d', '--no-show-raw-insn', f'--start-address={ip - 96:#x}', f'--stop-address={ip + 48:#x}', binary],
                              capture_output=True, text=True).stdout.splitlines()
        print(f'disassembly around {ip:#x}:')
        for line in dump:
            parts = line.split(':', 1)
            try:
                at = int(parts[0].strip(), 16)
            except ValueError:
                continue
            mark = f'{100 * by_ip.get(at, 0) / total:5.1f}%' if by_ip.get(at) else '      '
            print(f'  {mark} {line.strip()[:110]}')


if __name__ == '__main__':
    main()
