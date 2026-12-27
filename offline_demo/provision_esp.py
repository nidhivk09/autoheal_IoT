#!/usr/bin/env python3
"""
Provisions the ESP32 (running the offline-demo firmware) over USB serial:
Wi-Fi network + the laptop hub's address + device id, then reboots it.
Same serial console as firmware/scripts/provision.py, but no Azure key.

    .venv/bin/python provision_esp.py --ssid "Hotspot" [--password ...] [--host 192.168.1.20]
"""
import argparse
import getpass
import glob
import subprocess
import sys
import time

import serial


def default_host() -> str:
    try:
        name = subprocess.run(["scutil", "--get", "LocalHostName"], capture_output=True, text=True).stdout.strip()
        if name:
            return f"{name}.local"
    except OSError:
        pass
    return ""


def send(port: serial.Serial, line: str, echo: str | None = None) -> None:
    port.write((line + "\n").encode())
    port.flush()
    time.sleep(0.4)
    reply = port.read(port.in_waiting or 1).decode(errors="replace").strip()
    print(f"> {echo or line}")
    if reply:
        print("  " + reply.replace("\n", "\n  "))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", help="serial port (auto-detected if omitted)")
    ap.add_argument("--ssid", required=True)
    ap.add_argument("--password", help="Wi-Fi password (prompted if omitted)")
    ap.add_argument("--host", default=default_host(),
                    help="laptop hub address: <mac>.local (default) or its IP; optional :port (default 1884)")
    ap.add_argument("--device-id", default="esp32-01")
    ap.add_argument("--baud", type=int, default=115200)
    args = ap.parse_args()

    port_name = args.port
    if not port_name:
        ports = sorted(glob.glob("/dev/cu.usbserial*") + glob.glob("/dev/cu.SLAB_USBtoUART*") +
                       glob.glob("/dev/cu.wchusbserial*") + glob.glob("/dev/cu.usbmodem*"))
        if not ports:
            sys.exit("no ESP32 serial port found; plug it in or pass --port")
        port_name = ports[0]
    password = args.password if args.password is not None else getpass.getpass("Wi-Fi password: ")

    print(f"provisioning {args.device_id} on {port_name}: wifi={args.ssid!r} hub={args.host}")
    with serial.Serial(port_name, args.baud, timeout=1) as port:
        time.sleep(2)
        port.reset_input_buffer()
        send(port, f"set ssid {args.ssid}")
        send(port, f"set pass {password}", echo="set pass ********")
        send(port, f"set host {args.host}")
        send(port, f"set device_id {args.device_id}")
        send(port, "set device_key offline-demo", echo="set device_key (unused offline)")
        send(port, "show")
        send(port, "reboot")
    print("done. Watch it connect:  .venv/bin/pio device monitor -d firmware")
    return 0


if __name__ == "__main__":
    sys.exit(main())
