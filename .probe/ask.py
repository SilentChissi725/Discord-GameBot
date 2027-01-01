import socket,sys
t=(sys.argv[1],12012)
for kind in ("udp","tcp"):
    try:
        if kind=="udp": s=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)
        else: s=socket.socket()
        s.settimeout(3); s.connect(t); s.send(b"hi") if kind=="udp" else None
        print("  ",kind,"answer:",s.recv(99))
    except OSError as e: print("  ",kind,"NO ANSWER",e)
