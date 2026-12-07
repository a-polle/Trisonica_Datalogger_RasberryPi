# GPS Setup (u-blox NEO-6M on Raspberry Pi 3B+)

Wiring, OS configuration, and verification for using a u-blox NEO-6M GPS module as an offline UTC clock and position source.

## Purpose

The Raspberry Pi 3B+ has no battery-backed RTC. Without a network, `fake-hwclock` restores the last shutdown time on boot, which can be hours or days behind. In testing on this unit, an offline boot started at `18:24` instead of `22:58` and recorded 9,087 rows before NTP corrected the clock.

A GPS module keeps UTC synchronized offline, recovers automatically after power cuts, and records `lat`, `lon`, and `alt_m` on each row.

| Property | Phone hotspot / NTP | GPS (NMEA) |
|---|---|---|
| Works offline | No | Yes |
| Offline clock drift | 1-4 s/day (Pi crystal) | Disciplined continuously |
| Recovery after power cut | Requires reconnect | Automatic |
| Position logging | No | Yes |

## Wiring

![Raspberry Pi 3B+ GPIO pinout](gpio_pinout_pi3bplus.png)

The 4-pin GY-NEO6MV2 breakout connects to the outer (even-numbered) row of the GPIO header:

| Module pin | Pi physical pin | Pi function |
|---|---|---|
| **VCC** | **4** | 5 V |
| **GND** | **6** | Ground |
| **RX** | **8** | GPIO14 / `UART0_TXD` |
| **TX** | **10** | GPIO15 / `UART0_RXD` |

```text
  3.3V  ( 1) ( 2)  5V
 GPIO2  ( 3) ( 4)  5V           <-- VCC
 GPIO3  ( 5) ( 6)  GND          <-- GND
 GPIO4  ( 7) ( 8)  GPIO14 TXD   <-- GPS RX
   GND  ( 9) (10)  GPIO15 RXD   <-- GPS TX
GPIO17  (11) (12)  GPIO18       <-- PPS (optional)
```

Wiring notes:

- Cross TX and RX: module `TX` goes to Pi `RXD` (pin 10), module `RX` goes to Pi `TXD` (pin 8).
- Keep 5 V off GPIO pins 8, 10, and 12 (3.3 V logic only). Pin 4 is safe for GY-NEO6MV2 breakouts because they include an onboard regulator and output 3.3 V TX; power a bare 3.3 V module from pin 1 instead.
- Power off the Pi before connecting jumper wires.

### Optional PPS

Most 4-pin NEO-6M breakouts omit the PPS pin. Over NMEA serial alone, time dispersion is about +-100 ms (roughly one 10 Hz sample interval), which is sufficient for this logger. If you tap a PPS pad on the board, wire it to pin 12 (GPIO18); the `pps-gpio` overlay is already listed below and reduces timing uncertainty to roughly 1 us.

## Pi Configuration

On the Pi 3B+, the hardware PL011 UART defaults to Bluetooth, leaving GPIO14/15 on the clock-dependent mini-UART. Disable Bluetooth to route PL011 to `/dev/serial0`.

Add to `/boot/config.txt`:

```ini
enable_uart=1
dtoverlay=disable-bt              # route PL011 to GPIO14/15
dtoverlay=pps-gpio,gpiopin=18     # unused unless PPS is wired
gpu_mem=16                        # headless unit, frees ~49 MB RAM
```

Remove from `/boot/cmdline.txt`:

```text
console=serial0,115200
```

Disable Bluetooth UART services and reboot:

```bash
sudo systemctl disable --now hciuart bluetooth
sudo reboot
```

Expected device symlinks after reboot:

```text
/dev/serial0 -> ttyAMA0    (PL011 on GPIO14/15)
/dev/serial1 -> ttyS0      (mini-UART)
/dev/pps0                  (present for optional PPS)
```

## Software Setup

On Raspbian Buster (EOL), point `/etc/apt/sources.list` to `legacy.raspbian.org` before installing packages:

```bash
sudo apt install gpsd gpsd-clients chrony pps-tools
```

`/etc/default/gpsd`:

```sh
DEVICES="/dev/serial0"
GPSD_OPTIONS="-n"        # keep polling with no client attached
USBAUTO="false"
START_DAEMON="true"
```

Append to `/etc/chrony/chrony.conf`:

```text
refclock SHM 0 refid NMEA offset 0.140 precision 1e-1 poll 3 filter 3
makestep 1 -1
```

`makestep 1 -1` allows `chrony` to step the clock on any update (not just the first three), so an offline Pi that boots with a stale clock still jumps to UTC once GPS locks. Adjust `offset` using `chronyc sources` if you change modules or baud rates so the NMEA `Last sample` residual stays near zero (on this unit, changing `0.100` to `0.140` reduced the residual from `+40 ms` to `-90 us`).

Enable services at boot (`gpsd.service` can otherwise remain socket-activated and disabled across reboots):

```bash
sudo systemctl enable gpsd gpsd.socket chrony
```

## Verification

```bash
gpspipe -w -n 10          # raw gpsd JSON
cgps                      # live fix status
chronyc sources           # verify NMEA refclock
```

Example 3D fix (`mode`: `1` = no fix, `2` = 2D, `3` = 3D):

```json
{"class":"TPV","mode":3,"time":"2026-08-07T18:04:02.000Z",
 "lat":53.093469,"lon":8.891920,"alt":1.849}
```

Example `chronyc sources` line:

```text
MS Name/IP address    Stratum Poll Reach LastRx Last sample
#* NMEA                     0    3   377      1  +490us[-295us] +/- 100ms
```

- `#`: local reference clock
- `*`: selected source (`-`: valid candidate; normal when NTP is reachable, since NTP has lower dispersion than NMEA)
- `Reach 377`: last eight polls succeeded

Disconnecting the network should switch `chrony` to `#* NMEA` at stratum 1 and switch the logger's `time_source` column to `gps`.

## Field Notes

- Cold start takes 30 s to 15 min with open sky. The module's blue LED blinks at 1 Hz once locked.
- Point the ceramic patch antenna upward with a clear sky view; indoor reception is poor and often fails to decode a fix.
- The logger still records without GPS: `lat`, `lon`, and `alt_m` stay blank and `time_source` falls back to `ntp` or `freerun`.
- Time can lock from a single satellite before a 2D/3D position fix is available, so `time_source=gps` may appear while coordinates are still empty.
- Velocity and heading are not logged because the station is stationary.

## Indoor Test Measurements (2026-08-08)

Measured indoors near a window with 9-10 satellites (worse than open-sky field conditions):

| Time metric | Without GPS (offline) | With GPS (NMEA, calibrated offset) |
|---|---|---|
| Offset from UTC | Hours (4.5 h observed) | < 1 ms residual |
| Jitter (std dev) | n/a | 2.0 ms |
| Reported dispersion | n/a | +-100 ms |
| Offline drift | 1-4 s/day | Continuously disciplined |

Sample-to-sample spacing comes from the TriSonica's 10 Hz output (measured median 0.1002 s, p99 0.1037 s); GPS anchors absolute UTC.

| Position metric | Measured indoors (9-10 sats) | Typical outdoors |
|---|---|---|
| Horizontal scatter | 2.2-4.5 m | ~1-2 m |
| Vertical scatter | 3.0 m | ~2-4 m |
| Reported horizontal error (`epx`/`epy`) | 8.0 / 11.0 m | 2-5 m |
| Reported vertical error (`epv`) | 30.4 m | 5-10 m |

Altitude (`alt_m`) is much noisier than horizontal position (indoors it read `-8.1 m` to `-5.2 m` near sea level) and is not survey-grade. Averaging fixes reduces scatter, not systematic offset.

## Logged GPS Columns

| Column | Description |
|---|---|
| `time_source` | `gps`, `ntp`, or `freerun` |
| `time_synced` | `1` when clock is synchronized, `0` when free-running |
| `lat`, `lon`, `alt_m` | Position (blank without fix) |
| `gps_mode` | `2` (2D) or `3` (3D) |
| `gps_sats` | Satellites used in fix (below ~5 indicates a weak fix) |

```python
synced = df[df.time_synced == 1]
with_fix = df[df.lat.notna()]
```
