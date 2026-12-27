"""
HTTP endpoints of the local hub.

TLS, localhost only (https://localhost:8443), the IoT Hub service API that
controller/iothub_rest.py and cloud/functions/shared_code/device_client.py
already call, unchanged:
  POST  /twins/{id}/methods        invoke a direct method
  GET   /twins/{id}                read a twin
  PATCH /twins/{id}                update desired properties
plus the stand-ins for the other Azure pieces:
  POST  /api/remediation_dispatcher   the remediation Function's HTTP trigger
  POST  /escalations                  the human-escalation chat webhook

Plain HTTP on the LAN (http://<laptop>:8080), for the real ESP32 and you:
  GET   /firmware/{file}.bin       OTA images (the ESP32 can't do our self-signed TLS)
  GET   /                          hub console (connections, traffic, ladders)
  GET   /api/state                 the console's data
"""
from __future__ import annotations

import html
import json
import logging
import re
import socket
import ssl
import subprocess
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .core import Hub

logger = logging.getLogger("hub.http")

TWIN_RE = re.compile(r"^/twins/([^/?]+)(/methods)?/?(\?.*)?$")


def lan_addresses() -> list[str]:
    ips = set()
    try:
        out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3).stdout
        ips.update(re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", out))
    except Exception:  # noqa: BLE001
        pass
    ips.discard("127.0.0.1")
    return sorted(ips)


def local_hostname() -> str:
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True,
                              timeout=3).stdout.strip()
        if name:
            return name + ".local"
    except Exception:  # noqa: BLE001
        pass
    return socket.gethostname()


def make_handler(hub: Hub, remediation, ingestion, sims: dict, firmware_dir: Path, public: bool):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # quiet
            logger.debug(fmt, *args)

        def _json(self, status: int, body) -> None:
            data = json.dumps(body, default=str).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            try:
                return json.loads(self.rfile.read(n))
            except json.JSONDecodeError:
                return {}

        # ----------------------------------------------------------- GET
        def do_GET(self):
            path = self.path.split("?")[0]
            if public:
                if path.startswith("/firmware/"):
                    return self._firmware(path[len("/firmware/"):])
                if path == "/api/state":
                    return self._json(200, state())
                if path in ("/", "/index.html"):
                    data = CONSOLE_HTML.encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                return self._json(404, {"error": "not found"})
            m = TWIN_RE.match(self.path)
            if m and not m.group(2):
                return self._json(200, hub.get_twin(m.group(1)))
            self._json(404, {"error": "not found"})

        def _firmware(self, name: str) -> None:
            f = (firmware_dir / Path(name).name)
            if not f.is_file() or f.suffix != ".bin":
                return self._json(404, {"error": "no such image"})
            data = f.read_bytes()
            hub.note("-", f"OTA download {f.name} by {self.client_address[0]} ({len(data)} B)")
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        # ---------------------------------------------------------- POST
        def do_POST(self):
            if public:
                return self._json(404, {"error": "not found"})
            path = self.path.split("?")[0]
            body = self._body()
            m = TWIN_RE.match(self.path)
            if m and m.group(2):
                timeout = float(body.get("responseTimeoutInSeconds") or 15)
                status, res = hub.invoke_method(m.group(1), body.get("methodName", ""),
                                                body.get("payload") or {}, timeout)
                return self._json(status, res)
            if path == "/api/remediation_dispatcher":
                ok = remediation.dispatch(body)
                return self._json(202 if ok else 400, {"queued": body.get("kind")} if ok else {"error": "bad"})
            if path == "/escalations":
                text = body.get("text") or body.get("content") or json.dumps(body)
                hub.escalations.appendleft((time.time(), text))
                hub.note("-", f"ESCALATED TO HUMAN: {text[:150]}")
                return self._json(200, {"ok": True})
            self._json(404, {"error": "not found"})

        def do_PATCH(self):
            if public:
                return self._json(404, {"error": "not found"})
            m = TWIN_RE.match(self.path)
            if m and not m.group(2):
                desired = (self._body().get("properties") or {}).get("desired") or {}
                return self._json(200, hub.update_desired(m.group(1), desired))
            self._json(404, {"error": "not found"})

    def state() -> dict:
        now = time.time()
        devices = []
        for dev_id in sorted(set(hub.twins) | set(hub.sessions)):
            s = hub.sessions.get(dev_id)
            devices.append({
                "id": dev_id, "connected": s is not None, "kind": "simulated" if dev_id in sims else "ESP32 (real)",
                "peer": s.peer if s else "", "since": now - hub.connected_at.get(dev_id, now) if s else None,
                "last_msg_age": now - hub.last_message_at[dev_id] if dev_id in hub.last_message_at else None,
                "fw": (hub.twins.get(dev_id, {}).get("reported", {}).get("firmware") or {}).get("version", ""),
            })
        return {
            "hostname": local_hostname(), "ips": lan_addresses(), "devices": devices,
            "counters": dict(hub.counters),
            "log": [{"t": t, "device": d, "text": x} for t, d, x in list(hub.log)],
            "detections": [{"t": t, "device": d, "signal": s} for t, d, s in ingestion.detections[-30:][::-1]],
            "ladders": [{"t": t, "job": j, "result": r} for t, j, r in list(remediation.history)[:20]],
            "escalations": [{"t": t, "text": x} for t, x in list(hub.escalations)[:10]],
        }

    return Handler


def serve_tls(hub, remediation, ingestion, sims, firmware_dir, cert: Path, key: Path, port: int = 8443):
    server = ThreadingHTTPServer(("127.0.0.1", port),
                                 make_handler(hub, remediation, ingestion, sims, firmware_dir, public=False))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    server.daemon_threads = True
    return server


def serve_public(hub, remediation, ingestion, sims, firmware_dir, port: int = 8080):
    server = ThreadingHTTPServer(("0.0.0.0", port),
                                 make_handler(hub, remediation, ingestion, sims, firmware_dir, public=True))
    server.daemon_threads = True
    return server


CONSOLE_HTML = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Local IoT Hub console</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
:root{--bg:#0f1419;--panel:#171e26;--line:#26313d;--fg:#d8dee6;--mute:#8a97a6;--ok:#3fb37f;--bad:#e5534b;--warn:#d9a23b;--acc:#58a6ff}
*{box-sizing:border-box}body{margin:0;font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg)}
header{padding:16px 24px;border-bottom:1px solid var(--line);display:flex;gap:24px;align-items:baseline;flex-wrap:wrap}
h1{font-size:18px;margin:0}h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mute);margin:0 0 10px}
.mute{color:var(--mute)}code{font:12px ui-monospace,Menlo,monospace;color:var(--acc)}
main{display:grid;grid-template-columns:1fr 1fr;gap:16px;padding:16px 24px}
section{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 16px;min-width:0}
table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:5px 6px;border-bottom:1px solid var(--line);font-size:13px;vertical-align:top}
th{color:var(--mute);font-weight:500}.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:6px}
.log{font:12px ui-monospace,Menlo,monospace;max-height:420px;overflow:auto;white-space:pre-wrap;word-break:break-word}
.log div{padding:2px 0;border-bottom:1px dashed #1f2832}.wide{grid-column:1/-1}
@media(max-width:900px){main{grid-template-columns:1fr}}
</style></head><body>
<header><h1>Local IoT Hub</h1><span class="mute">stands in for Azure IoT Hub, Event Hub ingestion and the remediation Function</span>
<span>MQTT for the ESP32: <code id="addr"></code></span><span class="mute" id="ctr"></span>
<a style="margin-left:auto;color:var(--acc)" href="http://localhost:8000/" target="_blank">Open dashboard &rarr;</a></header>
<main>
<section><h2>Device connections</h2><table id="dev"></table></section>
<section><h2>Cloud detections &amp; escalation ladders</h2><div id="det" class="log"></div></section>
<section class="wide"><h2 style="display:flex;justify-content:space-between">Hub traffic (methods, twin patches, device events)<label style="text-transform:none;letter-spacing:0;font-weight:400"><input type="checkbox" id="polls"> show routine get_health polls</label></h2><div id="log" class="log"></div></section>
</main>
<script>
const t=s=>new Date(s*1000).toLocaleTimeString();const esc=s=>String(s).replace(/[&<>]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;'}[c]));
async function tick(){try{const s=await (await fetch('/api/state')).json();
document.getElementById('addr').textContent=s.hostname+':1884  ('+s.ips.join(', ')+')';
document.getElementById('ctr').textContent=(s.counters.d2c||0)+' messages in, '+(s.counters.methods||0)+' direct methods';
document.getElementById('dev').innerHTML='<tr><th>Device</th><th>Type</th><th>Status</th><th>Firmware</th><th>Last msg</th></tr>'+s.devices.map(d=>
`<tr><td>${esc(d.id)}</td><td>${d.kind}</td><td><span class="dot" style="background:${d.connected?'var(--ok)':'var(--bad)'}"></span>${d.connected?'connected '+esc(d.peer):'offline'}</td><td>${esc(d.fw)}</td><td>${d.last_msg_age==null?'-':d.last_msg_age.toFixed(0)+' s ago'}</td></tr>`).join('');
document.getElementById('det').innerHTML=[...s.escalations.map(e=>`<div style="color:var(--bad)">${t(e.t)} ESCALATED: ${esc(e.text)}</div>`),
 ...s.detections.map(d=>`<div style="color:var(--warn)">${t(d.t)} detection ${esc(d.signal)} on ${esc(d.device)}</div>`),
 ...s.ladders.map(l=>`<div>${t(l.t)} ladder ${esc(l.job.kind)} ${esc(l.job.device_id||'#'+l.job.incident_id)} ${esc(l.job.signal||l.job.action||'')} &rarr; ${esc(JSON.stringify(l.result))}</div>`)].join('')||'<span class="mute">nothing yet</span>';
const polls=document.getElementById('polls').checked;
const col=x=>/FAULT|failed|rolling back|ESCALAT|timed out|not online|link lost/.test(x)?'var(--bad)':/ota|OTA|firmware/.test(x)?'var(--acc)':/edge:|healed|recovery event|reboot|restarting/.test(x)?'var(--ok)':/twin desired|method/.test(x)?'var(--warn)':'';
document.getElementById('log').innerHTML=s.log.filter(l=>polls||!/^method get_health\\(/.test(l.text)).slice(0,150).map(l=>`<div style="color:${col(l.text)}"><span class="mute">${t(l.t)}</span> <b>${esc(l.device)}</b> ${esc(l.text)}</div>`).join('')||'<span class="mute">nothing yet</span>';
}catch(e){}}
tick();setInterval(tick,1500);
</script></body></html>"""
