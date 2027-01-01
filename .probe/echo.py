import socket,threading
u=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); u.bind(("0.0.0.0",28145))
t=socket.create_server(("0.0.0.0",28145))
def tcp():
    while 1:
        c,a=t.accept(); print("tcp from",a[0],flush=True); c.sendall(b"reply"); c.close()
threading.Thread(target=tcp,daemon=True).start()
while 1:
    d,a=u.recvfrom(999); print("udp from",a[0],flush=True); u.sendto(b"reply",a)
