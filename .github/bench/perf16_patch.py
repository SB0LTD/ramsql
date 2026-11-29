"""Apply the PERF-16 idle-release rule to a RAMSQL server.sig (diagnostic
build of another branch: the scan lane's perf/analytics)."""
import sys

p = sys.argv[1]
t = open(p, encoding='utf-8').read()
a = """    fn releaseIdlePages(self: *Client) void {
        if (self.socket == tcp.invalid_socket or self.output_len != 0 or self.closing or self.blocked) return;
"""
assert t.count(a) == 1, 'releaseIdlePages not found'
t = t.replace(a, a + """        if (monotonicClock() - self.touched < 250 * 1000000) return;
""")
open(p, 'w', encoding='utf-8').write(t)
print('perf16 idle rule applied')
