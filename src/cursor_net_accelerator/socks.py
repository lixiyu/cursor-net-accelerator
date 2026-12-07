"""本机 ssh -D 用的 SOCKS5 客户端（无认证）。"""

from __future__ import annotations

import ipaddress
import socket


def socks5_connect(
    proxy_host: str,
    proxy_port: int,
    dest_host: str,
    dest_port: int,
    *,
    timeout: float,
    proxy_timeout: float = 0.8,
) -> socket.socket:
    """连到本地 SOCKS5，再由对端去连 dest。失败抛 OSError，调用方决定是否回直连。"""
    sock = socket.create_connection((proxy_host, int(proxy_port)), timeout=proxy_timeout)
    sock.settimeout(timeout)
    try:
        sock.sendall(b"\x05\x01\x00")
        ver, method = _recv_exact(sock, 2)
        if ver != 5 or method != 0:
            raise OSError(f"socks greeting rejected: {ver:#x} {method:#x}")
        req = b"\x05\x01\x00" + _dest_addr(dest_host) + int(dest_port).to_bytes(2, "big")
        sock.sendall(req)
        hdr = _recv_exact(sock, 4)
        if hdr[0] != 5:
            raise OSError(f"socks reply version {hdr[0]}")
        _drain_bind_addr(sock, hdr[3])
        if hdr[1] != 0:
            raise OSError(f"socks connect failed: reply {hdr[1]}")
        return sock
    except Exception:
        try:
            sock.close()
        except OSError:
            pass
        raise


def _dest_addr(host: str) -> bytes:
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raw = host.encode("idna")
        if not raw or len(raw) > 255:
            raise OSError("socks domain length")
        return bytes((0x03, len(raw))) + raw
    if isinstance(ip, ipaddress.IPv4Address):
        return bytes((0x01,)) + ip.packed
    return bytes((0x04,)) + ip.packed


def _drain_bind_addr(sock: socket.socket, atyp: int) -> None:
    if atyp == 1:
        _recv_exact(sock, 4 + 2)
        return
    if atyp == 4:
        _recv_exact(sock, 16 + 2)
        return
    if atyp == 3:
        ln = _recv_exact(sock, 1)[0]
        _recv_exact(sock, ln + 2)
        return
    raise OSError(f"socks bind atyp {atyp}")


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise OSError("socks closed")
        buf += chunk
    return buf
