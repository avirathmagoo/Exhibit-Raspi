#!/usr/bin/env python3
"""Basic RC522 card reader: prints the UID of every card you scan.

Run:  venv/bin/python read_cards.py      (Ctrl+C to quit)

Stop the player service first, since only one program can use the reader:
      sudo systemctl stop rfid-player
"""
import time

from mfrc522 import MFRC522

POLL_INTERVAL = 0.05   # seconds between polls
REPRINT_AFTER = 1.0    # print the same card again only after it was away this long


def read_uid(reader):
    """One non-blocking poll. Returns the 5 raw bytes (UID + checksum) or None."""
    status, _ = reader.MFRC522_Request(reader.PICC_REQALL)
    if status != reader.MI_OK:
        return None
    status, raw = reader.MFRC522_Anticoll()
    if status != reader.MI_OK or not raw or len(raw) < 5:
        return None
    if raw[0] ^ raw[1] ^ raw[2] ^ raw[3] != raw[4]:
        return None  # corrupted read
    return raw[:4]


def main():
    reader = MFRC522()
    print("Ready. Hold a card on the reader (Ctrl+C to quit)\n")

    last_uid, last_seen = None, 0.0
    try:
        while True:
            uid = read_uid(reader)
            if uid:
                now = time.monotonic()
                if uid != last_uid or now - last_seen > REPRINT_AFTER:
                    hex_str = "".join(f"{b:02X}" for b in uid)
                    dec_str = int.from_bytes(bytes(uid), "big")
                    print(f"UID hex: {hex_str}   decimal: {dec_str}   bytes: {list(uid)}")
                last_uid, last_seen = uid, now
            time.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        print("\nBye")


if __name__ == "__main__":
    main()
