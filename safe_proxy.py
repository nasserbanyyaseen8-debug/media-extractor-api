"""A loopback HTTP proxy that only connects to public addresses.

yt-dlp's generic extractor opens whatever address a link (or a page it reads) names,
so all of its traffic goes through here to keep it away from private networks.
"""

import ipaddress
import select
import socket
import socketserver
import threading
from urllib.parse import urlsplit


def connect_public(host: str, port: int) -> socket.socket:
    error: OSError = OSError("address is not public")
    for family, kind, proto, _, address in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM):
        ip = ipaddress.ip_address(address[0].split("%")[0])
        ip = getattr(ip, "ipv4_mapped", None) or ip
        if not ip.is_global or ip.is_multicast:
            continue
        sock = socket.socket(family, kind, proto)
        sock.settimeout(20)
        try:
            # Connect to the address that was just checked, not to the name again.
            sock.connect(address)
            return sock
        except OSError as e:
            sock.close()
            error = e
    raise error


def pipe(a: socket.socket, b: socket.socket) -> None:
    while True:
        ready, _, _ = select.select([a, b], [], [], 120)
        if not ready:
            return
        for source in ready:
            data = source.recv(65536)
            if not data:
                return
            (b if source is a else a).sendall(data)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        head = b""
        while b"\r\n\r\n" not in head:
            data = self.request.recv(65536)
            if not data or len(head) > 65536:
                return
            head += data
        head, rest = head.split(b"\r\n\r\n", 1)
        lines = head.split(b"\r\n")
        upstream = None
        try:
            method, target, version = lines[0].decode("latin-1").split(" ", 2)
            tunnel = method == "CONNECT"
            parts = urlsplit("//" + target if tunnel else target)
            upstream = connect_public(parts.hostname, parts.port or (443 if tunnel else 80))
            if tunnel:
                self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                # One request per connection, so a reused one can't name another host unchecked.
                path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
                headers = [h for h in lines[1:] if not h.lower().startswith((b"connection:", b"proxy-"))]
                request = [f"{method} {path} {version}".encode("latin-1"), *headers, b"Connection: close"]
                upstream.sendall(b"\r\n".join(request) + b"\r\n\r\n")
            if rest:
                upstream.sendall(rest)
            pipe(self.request, upstream)
        except (OSError, ValueError, TypeError):
            if upstream is None:
                try:
                    self.request.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
                except OSError:
                    pass
        finally:
            if upstream:
                upstream.close()


class Server(socketserver.ThreadingTCPServer):
    daemon_threads = True


def start() -> str:
    server = Server(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"
