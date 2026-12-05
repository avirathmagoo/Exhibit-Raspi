# RFID video player (Raspberry Pi 4B + RC522 + mpv)

Folder layout on the Pi (`/home/pi/rfid-player`):

```
player.py
config.json
rfid-player.service
videos/        <- loop.mp4, video1.mp4 ... video10.mp4
```

## 1. Wiring (RC522 runs on 3.3 V ONLY)

| RC522 | Pi pin |
|-------|--------|
| 3.3V  | 1      |
| GND   | 6      |
| RST   | 22 (GPIO25) |
| MISO  | 21 (GPIO9)  |
| MOSI  | 19 (GPIO10) |
| SCK   | 23 (GPIO11) |
| SDA/SS| 24 (GPIO8, CE0) |
| IRQ   | not connected |

Enable SPI: `sudo raspi-config` -> Interface Options -> SPI.

## 2. Install

```bash
sudo apt update
sudo apt install -y mpv ffmpeg python3-venv python3-spidev python3-rpi.gpio
cd ~/rfid-player
python3 -m venv --system-site-packages venv
venv/bin/pip install mfrc522
```

## 3. Prepare the videos (important for smoothness)

Pi 4 hardware-decodes H.264 up to 1080p60. Re-encode everything the same way
(1080p, 30 fps, yuv420p, same audio format) so switching files is as fast as possible:

```bash
mkdir -p videos
for f in raw/*.mp4; do
  ffmpeg -i "$f" -c:v libx264 -preset slow -crf 18 -profile:v high -level 4.1 \
    -pix_fmt yuv420p -r 30 -g 30 \
    -vf "scale=1920:1080:force_original_aspect_ratio=decrease,pad=1920:1080:(ow-iw)/2:(oh-ih)/2" \
    -c:a aac -b:a 160k -ar 48000 -movflags +faststart "videos/$(basename "$f")"
done
```

Do NOT use 4K or H.265 for this; keep files on the local SD card/SSD.

## 4. Test mpv by itself FIRST

```bash
mpv --fullscreen --hwdec=v4l2m2m-copy videos/loop.mp4
```

Look for `Using hardware decoding (v4l2m2m-copy)` in the output. If it is not
used, or the video stutters, fix this before anything else (try `--hwdec=auto`,
or change `mpv_extra_args` in `config.json`). On Raspberry Pi OS Lite this
draws directly on the display; on Desktop it opens a normal fullscreen window.

## 5. Find your card UIDs

```bash
venv/bin/python player.py --scan
```

Scan each card, copy the printed UID into `config.json` next to its video.
This helper supports the common 4-byte UIDs (Mifare Classic cards/tags).

## 6. Run manually

```bash
venv/bin/python player.py                 # normal
LOG_LEVEL=DEBUG venv/bin/python player.py # also prints every RFID read
```

## 7. Start on boot

```bash
sudo cp rfid-player.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rfid-player
```

Edit the `User=` and paths in the service file first if yours differ.
Optional on Lite, to stop the screen blanking: add `consoleblank=0` to
`/boot/firmware/cmdline.txt` (single line, space-separated).

## Debugging

```bash
journalctl -u rfid-player -f        # live logs
sudo systemctl restart rfid-player
sudo systemctl stop rfid-player     # before running manually (only one program can own the reader/display)
```

Log lines to look for: `Card AABBCC01 -> video1.mp4`, `Unknown card ... ignored`,
`Video finished`, `Playing loop video`.

| Symptom | Likely cause |
|---------|--------------|
| `Unknown card` for a card you set up | UID typo/case in config (case is ignored, but digits must match `--scan`) |
| No reads at all | SPI not enabled, wiring, or RC522 on 5 V/loose |
| Same video restarts while card is held | raise `rescan_timeout` (e.g. 1.5) |
| Card needs to be removed too long before retrigger | lower `rescan_timeout` |
| Stutter | hardware decoding not active, or videos not re-encoded as in step 3 |
| No sound | set the HDMI device via `mpv_extra_args`, e.g. `"--audio-device=alsa/hdmi:CARD=vc4hdmi0,DEV=0"` (list with `mpv --audio-device=help`) |
| mpv fails to start under systemd but works manually | user missing from `video`/`render` groups, or another process holds the display |
