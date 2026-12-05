#!/usr/bin/env python3
"""RFID-triggered fullscreen video player (Raspberry Pi 4B + RC522 + mpv).

Run normally:        python3 player.py
Print card UIDs:     python3 player.py --scan

Design:
  * ONE mpv process is started once and kept alive (no flashing between videos).
  * A background thread polls the RC522 continuously and pushes card events
    onto a queue. It never waits on video playback.
  * A second thread reads mpv's IPC socket and pushes start/end events onto
    the same queue.
  * The main loop is the only place that makes decisions, so there are no
    locks or races in the logic: it just consumes one queue, one event at a time.
"""
import json
import logging
import os
import queue
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("PLAYER_CONFIG", BASE_DIR / "config.json"))
MPV_SOCKET = "/tmp/rfid-player-mpv.sock"

log = logging.getLogger("player")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        cfg = json.load(f)

    video_dir = (CONFIG_PATH.parent / cfg.get("video_dir", "videos")).resolve()
    loop_path = video_dir / cfg["loop_video"]
    if not loop_path.is_file():
        log.critical("Loop video not found: %s", loop_path)
        sys.exit(1)

    card_paths = {}
    for uid, name in cfg["cards"].items():
        path = video_dir / name
        if path.is_file():
            card_paths[uid.strip().upper()] = str(path)
        else:
            log.error("Video for card %s not found, card disabled: %s", uid, path)

    cfg["loop_path"] = str(loop_path)
    cfg["card_paths"] = card_paths
    cfg.setdefault("poll_interval", 0.05)
    cfg.setdefault("rescan_timeout", 1.0)
    cfg.setdefault("mpv_extra_args", [])
    return cfg


# --------------------------------------------------------------------------- #
# RFID
# --------------------------------------------------------------------------- #
def read_uid(reader):
    """Non-blocking single poll. Returns a hex UID string or None."""
    status, _ = reader.MFRC522_Request(reader.PICC_REQALL)
    if status != reader.MI_OK:
        return None
    status, raw = reader.MFRC522_Anticoll()
    if status != reader.MI_OK or not raw or len(raw) < 5:
        return None
    # 5th byte is a checksum (BCC) of the first four: reject corrupted reads.
    if raw[0] ^ raw[1] ^ raw[2] ^ raw[3] != raw[4]:
        log.debug("Bad UID checksum, ignoring read: %s", raw)
        return None
    return "".join(f"{b:02X}" for b in raw[:4])


class RfidThread(threading.Thread):
    """Polls the reader forever. Emits ("card", uid) when a card ARRIVES.

    A card counts as arriving if its UID differs from the last one seen, or if
    the same UID comes back after being absent for more than `rescan_timeout`.
    A card held on the reader keeps refreshing `last_seen`, so it fires once.
    """

    def __init__(self, events, poll_interval, rescan_timeout):
        super().__init__(daemon=True, name="rfid")
        self.events = events
        self.poll_interval = poll_interval
        self.rescan_timeout = rescan_timeout

    def run(self):
        from mfrc522 import MFRC522  # imported here so --help etc. work anywhere

        reader = None
        last_uid, last_seen = None, 0.0
        while True:
            try:
                if reader is None:
                    reader = MFRC522()
                    log.info("RFID reader initialised")
                uid = read_uid(reader)
            except Exception:
                log.exception("RFID error, re-initialising reader in 1s")
                reader = None
                time.sleep(1)
                continue

            if uid:
                now = time.monotonic()
                log.debug("RFID read %s", uid)
                if uid != last_uid or now - last_seen > self.rescan_timeout:
                    self.events.put(("card", uid))
                last_uid, last_seen = uid, now

            time.sleep(self.poll_interval)


# --------------------------------------------------------------------------- #
# mpv
# --------------------------------------------------------------------------- #
class Mpv:
    """One long-lived mpv process, controlled through its JSON IPC socket."""

    def __init__(self, extra_args, events):
        self.extra_args = extra_args
        self.events = events
        self.proc = None
        self.sock = None
        self.generation = 0  # bumped on every (re)start; used to drop stale events
        self._lock = threading.Lock()

    def start(self):
        self.stop()
        self.generation += 1
        try:
            os.unlink(MPV_SOCKET)
        except FileNotFoundError:
            pass

        cmd = [
            "mpv",
            "--idle=yes",            # stay open (black fullscreen) with nothing loaded
            "--force-window=yes",
            "--fullscreen",          # scales to any monitor, keeps aspect (letterbox)
            "--keep-open=no",
            "--no-osc", "--osd-level=0",
            "--no-input-default-bindings",
            "--cursor-autohide=always",
            "--msg-level=all=warn",
            f"--input-ipc-server={MPV_SOCKET}",
            *self.extra_args,
        ]
        log.info("Starting mpv: %s", " ".join(cmd))
        self.proc = subprocess.Popen(cmd)

        deadline = time.monotonic() + 10
        while True:
            if self.proc.poll() is not None:
                raise RuntimeError(f"mpv exited during startup (code {self.proc.returncode})")
            if time.monotonic() > deadline:
                raise RuntimeError("Timed out waiting for mpv IPC socket")
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                s.connect(MPV_SOCKET)
                break
            except OSError:
                s.close()
                time.sleep(0.1)

        self.sock = s
        threading.Thread(target=self._read_loop, args=(s, self.generation),
                         daemon=True, name="mpv-events").start()

    def _read_loop(self, sock, gen):
        try:
            with sock.makefile("r", encoding="utf-8") as f:
                for line in f:
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    event = msg.get("event")
                    if event == "start-file":
                        self.events.put(("start", gen))
                    elif event == "end-file":
                        self.events.put(("end", gen, msg.get("reason")))
        except OSError:
            pass
        self.events.put(("died", gen))

    def command(self, *args):
        data = (json.dumps({"command": list(args)}) + "\n").encode()
        try:
            with self._lock:
                self.sock.sendall(data)
            return True
        except (OSError, AttributeError) as e:
            log.error("mpv command %s failed: %s", args, e)
            return False

    def stop(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


# --------------------------------------------------------------------------- #
# Application
# --------------------------------------------------------------------------- #
class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.events = queue.Queue()
        self.mpv = Mpv(cfg["mpv_extra_args"], self.events)
        self.mode = "loop"        # "loop" or "card"
        self.pending = 0          # loadfile commands sent whose start-file we haven't seen
        self.last_load = 0.0

    def play(self, path, loop):
        """Play `path` immediately, replacing whatever is playing."""
        ok = (self.mpv.command("set_property", "loop-file", "inf" if loop else "no")
              and self.mpv.command("loadfile", path, "replace"))
        if ok:
            self.pending += 1
            self.last_load = time.monotonic()
        self.mode = "loop" if loop else "card"

    def play_loop(self):
        log.info("Playing loop video")
        self.play(self.cfg["loop_path"], loop=True)

    def start_mpv(self):
        while True:
            try:
                self.mpv.start()
                break
            except Exception:
                log.exception("mpv failed to start, retrying in 3s")
                time.sleep(3)
        self.pending = 0
        self.play_loop()

    # -- event handlers ------------------------------------------------------
    def on_card(self, uid):
        path = self.cfg["card_paths"].get(uid)
        if path is None:
            log.info("Unknown card %s ignored", uid)
            return
        log.info("Card %s -> %s", uid, Path(path).name)
        self.play(path, loop=False)

    def on_end(self, reason):
        if reason == "eof":
            # A natural end. Ignore end events caused by our own "replace":
            # those are never "eof", but a *stale* eof can arrive just after we
            # issued a new loadfile, so skip while a load is still pending.
            if self.pending and time.monotonic() - self.last_load > 5:
                self.pending = 0  # safety net: never get stuck
            if self.pending == 0:
                log.info("Video finished")
                self.play_loop()
        elif reason == "error":
            log.error("mpv could not play the file")
            if self.mode == "loop":
                time.sleep(2)  # avoid a tight error loop
            self.play_loop()

    # -- main loop -----------------------------------------------------------
    def run(self):
        self.start_mpv()
        rfid = RfidThread(self.events, self.cfg["poll_interval"], self.cfg["rescan_timeout"])
        rfid.start()
        log.info("Ready. %d cards configured.", len(self.cfg["card_paths"]))

        while True:
            try:
                ev = self.events.get(timeout=1)
            except queue.Empty:
                if not rfid.is_alive():
                    log.critical("RFID thread died, exiting so systemd restarts us")
                    sys.exit(1)
                continue

            if ev[0] == "card":
                self.on_card(ev[1])
                continue
            if ev[1] != self.mpv.generation:
                continue  # event from an mpv instance that no longer exists

            if ev[0] == "start":
                self.pending = max(0, self.pending - 1)
            elif ev[0] == "end":
                self.on_end(ev[2])
            elif ev[0] == "died":
                log.error("mpv died, restarting")
                self.start_mpv()


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #
def scan_mode():
    from mfrc522 import MFRC522

    reader = MFRC522()
    print("Hold a card on the reader to see its UID (Ctrl+C to quit)")
    last, seen = None, 0.0
    while True:
        uid = read_uid(reader)
        now = time.monotonic()
        if uid:
            if uid != last or now - seen > 1.0:
                print(uid, flush=True)
            last, seen = uid, now
        time.sleep(0.05)


def main():
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)-7s %(message)s",
    )
    if "--scan" in sys.argv:
        scan_mode()
        return

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    app = App(load_config())
    try:
        app.run()
    except KeyboardInterrupt:
        pass
    finally:
        app.mpv.stop()


if __name__ == "__main__":
    main()
