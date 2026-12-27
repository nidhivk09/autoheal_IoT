"""
A minimal MQTT 3.1.1 endpoint for the real ESP32 (PubSubClient), routing
everything through Hub instead of a generic topic tree. Supports exactly
what the firmware uses: CONNECT, PUBLISH (QoS 0/1), SUBSCRIBE, UNSUBSCRIBE,
PINGREQ, DISCONNECT, with keep-alive enforcement so a device that silently
drops off Wi-Fi is noticed (like IoT Hub does).
"""
from __future__ import annotations

import logging
import socket
import socketserver
import struct
import threading

from .core import Hub

logger = logging.getLogger("hub.mqtt")


def _read_exact(sock: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = sock.recv(n - len(data))
        if not chunk:
            raise ConnectionError("closed")
        data += chunk
    return data


def _read_packet(sock: socket.socket) -> tuple[int, int, bytes]:
    first = _read_exact(sock, 1)[0]
    mult, length = 1, 0
    while True:
        b = _read_exact(sock, 1)[0]
        length += (b & 0x7F) * mult
        if not b & 0x80:
            break
        mult *= 128
    return first >> 4, first & 0x0F, _read_exact(sock, length) if length else b""


def _encode_len(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n % 128
        n //= 128
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def _str(data: bytes, pos: int) -> tuple[str, int]:
    (n,) = struct.unpack_from("!H", data, pos)
    return data[pos + 2: pos + 2 + n].decode("utf-8", "replace"), pos + 2 + n


class MqttSession:
    kind = "mqtt"

    def __init__(self, sock: socket.socket):
        self.sock = sock
        self._wlock = threading.Lock()
        self.local_ip = sock.getsockname()[0]
        peer = sock.getpeername()
        self.peer = f"{peer[0]}:{peer[1]}"

    def send(self, topic: str, payload: bytes) -> None:
        t = topic.encode()
        body = struct.pack("!H", len(t)) + t + payload
        with self._wlock:
            self.sock.sendall(bytes([0x30]) + _encode_len(len(body)) + body)

    def _raw(self, data: bytes) -> None:
        with self._wlock:
            self.sock.sendall(data)

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def make_server(hub: Hub, host: str = "0.0.0.0", port: int = 1884) -> socketserver.ThreadingTCPServer:
    class Handler(socketserver.BaseRequestHandler):
        def handle(self):
            sock: socket.socket = self.request
            sock.settimeout(15)
            session = MqttSession(sock)
            device_id = None
            try:
                ptype, _, data = _read_packet(sock)
                if ptype != 1:
                    return
                _, pos = _str(data, 0)                     # protocol name
                pos += 1                                   # level
                pos += 1                                   # flags
                (keepalive,) = struct.unpack_from("!H", data, pos)
                pos += 2
                device_id, pos = _str(data, pos)
                session._raw(b"\x20\x02\x00\x00")          # CONNACK accepted
                sock.settimeout(max(keepalive, 10) * 1.5)
                hub.attach(device_id, session)
                while True:
                    ptype, flags, data = _read_packet(sock)
                    if ptype == 3:                         # PUBLISH
                        topic, pos = _str(data, 0)
                        qos = (flags >> 1) & 3
                        if qos:
                            pid = data[pos:pos + 2]
                            pos += 2
                            session._raw(b"\x40\x02" + pid)
                        hub.on_publish(device_id, topic, data[pos:])
                    elif ptype == 8:                       # SUBSCRIBE
                        pid = data[:2]
                        pos, n = 2, 0
                        while pos < len(data):
                            _, pos = _str(data, pos)
                            pos += 1
                            n += 1
                        session._raw(bytes([0x90]) + _encode_len(2 + n) + pid + b"\x00" * n)
                    elif ptype == 10:                      # UNSUBSCRIBE
                        session._raw(b"\xb0\x02" + data[:2])
                    elif ptype == 12:                      # PINGREQ
                        session._raw(b"\xd0\x00")
                    elif ptype == 14:                      # DISCONNECT
                        return
            except (ConnectionError, socket.timeout, OSError) as exc:
                if device_id:
                    logger.info("%s connection ended: %s", device_id, exc.__class__.__name__)
            finally:
                if device_id:
                    hub.detach(device_id, session)
                session.close()

    socketserver.ThreadingTCPServer.allow_reuse_address = True
    server = socketserver.ThreadingTCPServer((host, port), Handler)
    server.daemon_threads = True
    return server
