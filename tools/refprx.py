# proxy that prints TDS packet headers and starts
import socket,sys,threading
up=int(sys.argv[1]); s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind(('127.0.0.1',int(sys.argv[2]))); s.listen(20); n=0
def pump(a,b,t):
    buf=b''
    try:
        while True:
            d=a.recv(65536)
            if not d: print(t,'EOF',flush=True); break
            b.sendall(d); buf+=d
            while len(buf)>=8:
                l=int.from_bytes(buf[2:4],'big')
                if len(buf)<l: break
                p=buf[:l]; buf=buf[l:]
                x=p[8:]
                print(t,'type',p[0],'st',hex(p[1]),'len',l,'id',p[6],'w',p[7],x[:60].hex(), ''.join(chr(c) if 32<=c<127 else '' for c in x)[:int(sys.argv[3])],flush=True)
    except OSError as e: print(t,'ERR',e,flush=True)
    try: b.shutdown(2)
    except OSError: pass
while True:
    c,_=s.accept(); n+=1; u=socket.create_connection(('127.0.0.1',up))
    threading.Thread(target=pump,args=(c,u,f'{n}>'),daemon=True).start(); threading.Thread(target=pump,args=(u,c,f'{n}<'),daemon=True).start()
