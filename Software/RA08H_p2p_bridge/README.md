# RA-08H P2P Bridge Firmware

Replacement firmware for the RA-08H (ASR6601) LoRa modules on the ArenaTimer
boards. The stock Ai-Thinker firmware is **LoRaWAN-only** (`release/v1.3.4
LoRaWAN for US915`) and has no device-to-device path — LoRaWAN requires a
gateway and network server, so it can't be used for remote-to-timer links.
This firmware replaces it with raw LoRa P2P.

It exposes the same text protocol the host code already speaks, so
`TimerRemote/src/radio.cpp` and `Software/main/src/loraRemotes.cpp` need no
changes:

```
host -> radio:  AT+TEST=TXLRPKT,"<HEX>"\n
radio -> host:  OK                                     (accepted, transmitting)
                ERROR                                  (bad command or payload)
                +TEST: RXLRPKT,"<HEX>",<rssi>,<snr>    (packet received)
```

Identical on both boards — which side is "remote" vs "timer" is purely a
host-MCU concern.

## Runtime RF config

TX power, spreading factor, bandwidth, and coding rate are adjustable at
runtime, so range/power tuning doesn't require reflashing the radio — only
the host MCU (much cheaper to reflash via SWD, no BOOT-jumper dance needed):

```
host -> radio:  AT+RFCFG=<power>,<sf>,<bw>,<cr>\n
radio -> host:  OK                                (applied)
                ERROR                              (out of range or malformed)

host -> radio:  AT+RFCFG?\n
radio -> host:  +RFCFG: <power>,<sf>,<bw>,<cr>
                OK
```

| field | range | meaning |
|---|---|---|
| power | -3 to 22 | dBm (SX1262's actual max is 22, not the 14 the defaults use) |
| sf | 5 to 12 | spreading factor |
| bw | 0, 1, 2 | 0 = 125 kHz, 1 = 250 kHz, 2 = 500 kHz |
| cr | 1 to 4 | coding rate, 1 = 4/5 ... 4 = 4/8 |

**Not persisted** — RFCFG changes are RAM-only and reset to the `DEFAULT_*`
values in `main.c` on every power-up/reset. The host is expected to re-send
its desired config (from its own persistent settings) after every boot; see
`TimerRemote/src/radio.cpp`'s `radioInit()` and `Software/main/src/loraRemotes.cpp`'s
`loraInit()` for where that happens.

Spreading factor and bandwidth must match on both ends of a link — the two
radios can't demodulate each other's packets otherwise. TX power is
one-sided and only needs to change on the transmitting radio.

## Runtime RX mode

Also adjustable at runtime: whether the radio sits in continuous receive or
sleeps between transmits. A LoRa remote in this system only ever sends
button presses and never needs to receive, so leaving it in continuous RX —
the SX1262's most power-hungry state — burns battery for no functional
benefit. The timer needs the opposite: it must always be listening.

```
host -> radio:  AT+RXMODE=<mode>\n
radio -> host:  OK                                (applied)
                ERROR                              (out of range or malformed)

host -> radio:  AT+RXMODE?\n
radio -> host:  +RXMODE: <mode>
                OK
```

| mode | meaning |
|---|---|
| 0 | TX-only — radio sleeps between sends, wakes automatically to transmit |
| 1 | continuous RX (default) — always listening, as before this command existed |

Same as RFCFG: not persisted, RAM-only, reset to `DEFAULT_RX_MODE` on every
power-up. Waking from sleep to transmit needs no special handling — any SPI
transaction wakes the SX1262 automatically (a documented hardware feature),
and this firmware already relies on that exact transition after every
completed TX regardless of RX mode.

Both host projects' `rfConfig.h` currently default to `RF_RX_MODE = 1`
(continuous, matching pre-RXMODE behavior) even on remotes, until TX-only
mode has been measured and validated on real hardware. Flip to `0` on a
remote's `rfConfig.h` once confirmed worthwhile, and reflash just that
board's STM32/ESP32 — no radio reflash needed, same firmware image runs
either mode.

## Idle sleep and firmware version

```
host -> radio:  AT+SLEEP=<0|1>\n          radio -> host:  OK / ERROR
host -> radio:  AT+SLEEP?\n               radio -> host:  +SLEEP: <n>\r\nOK
host -> radio:  AT+VER?\n                 radio -> host:  +VER: <n>\r\nOK
```

`AT+SLEEP=1` lets the ASR6601 itself sleep in STOP3 between commands instead of
spinning in its main loop (which costs about 4 mA on a remote even though the
SX1262 is asleep). Default 0, RAM-only like the other settings. It only takes
effect together with `AT+RXMODE=0`; a radio that has to listen never sleeps.
Waking works off the LPUART RX start bit, but the first byte or two of the
command can be lost while the core wakes, so the host sends `"\r\n"` (an empty
line is ignored) and waits a few ms before the real command - see `radioWake()`
in `TimerRemote/src/radio.cpp`. Before every send in this mode the radio is
re-configured (channel + TX config) rather than trusting its state to have
survived the sleep. A half-received command line that stalls for 200 ms is
discarded in every mode.

`AT+VER?` returns `BRIDGE_FW_VERSION`; images older than v2 answer `ERROR`. The
remote compares it with its embedded image and re-flashes the radio when it is
older, so new bridge firmware reaches every remote on its next boot.

**Not yet verified on hardware:** STOP3 entry and wake, the wake-up prelude timing
(`RADIO_WAKE_MS`), and the idle current.

## Radio configuration (power-on defaults)

| setting | value |
|---|---|
| frequency | 915 MHz (US915) |
| spreading factor | SF7 |
| bandwidth | 125 kHz |
| coding rate | 4/5 |
| TX power | 14 dBm |
| preamble | 8 symbols |
| max payload | 32 bytes |

## UART wiring

Two different UART peripherals are used, matching how the stock firmware did
it and matching the board's existing traces:

- **LPUART RX** — GPIOD pin 12 (`LPRXD`/IO60), commands arrive from the host MCU
- **UART0 TX** — GPIOB pin 1 (`TXD`/IO17), responses go out; shared with the
  flash/debug port

Both at **9600 baud**. This is a hardware limit, not a preference: the AT
interface runs on the LPUART, whose baud rate cannot exceed 9600.

## Building

Needs the ASR6601 SDK. The Ai-Thinker copy (`Ai-Thinker-Open/Ai-Thinker-LoRaWAN-Ra-08`)
has been taken down from GitHub; the chip vendor's own repo,
`https://github.com/asrlora/asr_lora_6601`, has the same layout and builds this
project. It lives on the dev machine at `C:\Users\vinni\Documents\GitHub\asr_lora_6601`
(outside this repo; re-clone it if it is ever lost). The project builds in
place - it does not need to be dropped into the SDK tree. From Git Bash:

```bash
export TREMO_SDK_PATH=/c/Users/vinni/Documents/GitHub/asr_lora_6601
export PATH="$PATH:$HOME/.platformio/packages/toolchain-gccarmnoneeabi/bin:/c/ProgramData/chocolatey/bin"
make
cp out/RA08H_p2p_bridge.bin p2p_bridge.bin   # the tracked prebuilt image
```

The output goes to `out/` (git-ignored). After updating `p2p_bridge.bin`, run
`python "../Wireless Controllers/TimerRemote/tools/embed_radio_image.py"` so the
remote carries the new image; bump `BRIDGE_FW_VERSION` here and `RADIO_FW_VERSION`
in `TimerRemote/src/radio.cpp` together when a remote must re-flash its radio.

No WSL required — PlatformIO's bundled `toolchain-gccarmnoneeabi` (xPack GNU
Arm Embedded GCC) plus chocolatey's `make` build it natively on Windows, which
is what the SDK's own `envsetup.sh` falls back to when `arm-none-eabi-gcc` is
already on PATH.

A prebuilt `p2p_bridge.bin` is included.

## Flashing

The RA-08H enters download mode when **BOOT (IO2, module pin 15) is high at
reset**. On these boards that pad is tied to GND by the JP1 solder jumper, so:

1. Cut the JP1 bridge, wire that pad to VCC (needs a pullup — a bare floating
   wire is not enough).
2. Power-cycle the board.
3. Flash — the adapter's RX taps the existing `TXD` trace, no bodge needed:

```bash
python $TREMO_SDK_PATH/build/scripts/tremo_loader.py -p COM16 -b 921600 flash 0x08000000 p2p_bridge.bin
```

4. Return BOOT to GND and power-cycle again for normal boot.

Future board revisions should provision a proper programming header — doing
this by hand does not scale past a handful of boards.

## Debugging note

**Start the serial listener _before_ power-cycling the board.** This firmware
prints its boot log once and then goes quiet, so a listener attached a few
seconds later sees nothing and looks identical to a dead board. That false
signal cost a long debugging detour; `uart_probe`-style firmware that prints
in a loop is not affected, which makes the contrast misleading.

Expected boot output:

```
=== p2p_bridge boot ===
CKPT: xo32k enabled
... (per-step init checkpoints) ...
CKPT: rf config applied (power=14 sf=7 bw=0 cr=1)
READY
```

`READY` means the radio is initialized and listening.

## Verified

Bench test, two boards a few inches apart, 3/3 packets received intact at
RSSI −5 dBm / SNR 13 dB.
