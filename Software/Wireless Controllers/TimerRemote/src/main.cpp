#include <Arduino.h>
#include <stdarg.h>
#include <stdio.h>
#include <string.h>
#include "config.h"
#include "packet.h"
#include "pairing.h"
#include "radio.h"
#include "lowpower.h"
#include "power.h"
#include "roleConfig.h"

// One firmware image for every board. Power flow:
//
//   power button pressed -> board powers up (hardware) -> latch it on
//   -> read role jumpers -> make sure the radio runs the P2P firmware
//   (flash it if not) -> check the battery -> ready (one blink)
//   -> sleep between presses, wake and send immediately.
//
// Status LED patterns (blue D11):
//   solid during boot (stays solid while the radio is being flashed - don't
//     pull the battery)
//   1 blink            ready
//   3 slow blinks      battery too low to run, powering off
//   short flash ~1Hz   battery low (below BATT_LOW_WARN_MV), still running
//   6 fast blinks      radio failed to start / flash, powering off
//   during a long hold: 3 blinks, 1s apart, then solid = release to power off
//
// Packets: button presses are the original 6-byte RemotePacket, unchanged.
// A separate 7-byte RemoteStatusPacket carries the battery level, sent once
// at boot and every ~minute (see packet.h for why it is separate).

// ---- timing -----------------------------------------------------------------
#define DEBOUNCE_MS 20
// Hold the power button at least this long before the power-off countdown
// begins; shorter presses are ordinary button presses.
#define POWEROFF_ARM_MS 1000
#define POWEROFF_BLINKS 3
// How long the power button must be held to turn the remote on. The blue LED
// lights once it has registered. POWERON_BOUNCE_MS is the longest gap in the
// press that is still treated as contact bounce.
#ifndef POWERON_HOLD_MS
#define POWERON_HOLD_MS 700
#endif
#define POWERON_BOUNCE_MS 20
#define STATUS_INTERVAL_MS 15000UL
// Minimum spacing between two consecutive transmissions: lets one packet
// leave the antenna before the next AT command arrives.
#define MIN_TX_GAP_MS 120

// Buzzer: the ESP32 timer (timerLogic.cpp triggerBeep()) extends its
// beep-off timer by 250ms on every BTN_BUZZER packet and lets the tone lapse
// if packets stop, so re-sending well inside that window keeps the tone
// continuous at a small fraction of the old ESP-NOW rate.
#define BUZZER_REPEAT_MS 100

// Power off after this long without a single button press (status frames
// don't count). Covers a lunch break; forgotten remotes don't drain the pack.
#ifndef IDLE_POWEROFF_MS // overridable for bench testing: -D IDLE_POWEROFF_MS=30000UL
#define IDLE_POWEROFF_MS (2UL * 60UL * 60UL * 1000UL)
#endif

// How long the status LED flashes when a button message goes out. A message
// the radio refused instead gets two extra quick flashes.
#define TX_FLASH_MS 40

static uint8_t deviceId[4];
static bool isJudge = false;
static uint8_t myRole = ROLE_JUDGE;
static uint32_t lastTxMs = 0;
static uint32_t nextStatusMs = 0;
static uint32_t lastActivityMs = 0;
static uint32_t nextBattCheckMs = 0;
static bool lowBattery = false;
static uint8_t shutdownReadings = 0;
static bool ra1Fitted = false; // raw jumper states, kept for the boot telemetry line
static bool rb1Fitted = false;
static uint32_t triggerMs = 0; // when the current press (or release, for the power button) was first seen
static uint32_t txCount = 0;
static uint32_t wakesRtc = 0;    // STOP wake-ups by cause, for the [batt] line
static uint32_t wakesButton = 0;

// ---- telemetry ---------------------------------------------------------------
// Timestamped event log on the J2 debug UART (115200, TX only): every button
// down/up with its hold time, the power-off countdown, every transmission with
// its press-to-radio latency, battery checks and the reason for every
// power-off. Build with -D TELEMETRY=0 to compile all of it out.
#ifndef TELEMETRY
#define TELEMETRY 1
#endif

#if TELEMETRY
static void tlog(const char* fmt, ...) __attribute__((format(printf, 1, 2)));
static void tlog(const char* fmt, ...) {
    char buf[128];
    int n = snprintf(buf, sizeof(buf), "[%7lu] ", (unsigned long)millis());
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(buf + n, sizeof(buf) - n, fmt, ap);
    va_end(ap);
    debugPort().println(buf);
}
#else
#define tlog(...) ((void)0)
#endif

static const char* btnName(uint8_t id) __attribute__((unused));
static const char* btnName(uint8_t id) {
    switch (id) {
    case BTN_START: return "START";
    case BTN_PAUSE: return "PAUSE";
    case BTN_RESET: return "RESET";
    case BTN_TIME_SEL: return "TIME_SEL";
    case BTN_BUZZER: return "BUZZER";
    case 0: return "READY"; // ready remote's single button (buttonId is unused)
    default: return "?";
    }
}

static const char* roleName(uint8_t role) __attribute__((unused));
static const char* roleName(uint8_t role) {
    switch (role) {
    case ROLE_JUDGE: return "JUDGE";
    case ROLE_RED_READY: return "RED_READY";
    case ROLE_BLUE_READY: return "BLUE_READY";
    default: return "?";
    }
}

// powerOff() with the reason on the log. Waits for the UART to drain first:
// with no button held the board loses power the instant the latch lets go.
[[noreturn]] static void powerOffBecause(const char* why) {
    tlog("[pwr] powering off: %s", why);
    debugPort().flush();
    powerOff();
}

// True when the board powered up but must not stay on: the button was let go
// too soon, or nothing pressed it at all (see initVariant). No latch is set;
// setup() just parks until the rail disappears.
static bool refusedPowerOn = false;

// True once the power button has stayed down for POWERON_HOLD_MS. False as soon
// as it has been up for POWERON_BOUNCE_MS in a row (short gaps are contact
// bounce), which also covers "never pressed".
static bool buttonHeldToPowerOn() {
    pinMode(PIN_RESET, INPUT_PULLUP);
    delayMicroseconds(100); // let the pull-up settle before the first sample
    const uint32_t start = millis();
    uint32_t lastDownMs = start;
    while (millis() - start < POWERON_HOLD_MS) {
        if (digitalRead(PIN_RESET) == LOW) {
            lastDownMs = millis();
        } else if (millis() - lastDownMs >= POWERON_BOUNCE_MS) {
            return false;
        }
    }
    return true;
}

// STM32duino calls this before setup(). The power button only keeps the board
// alive while it is physically held; setting the latch is what keeps it on
// afterwards. On a power-on reset the latch is set only if the button is held
// for POWERON_HOLD_MS, so a knock on the button does not turn a remote on: let
// go early and the board simply loses power.
//
// The same check covers unplugging USB. VBUS decays slowly (R16/C7), the
// charger releases the 3.3 V regulator at ~4 V, but Q4 keeps SYSOFF low until
// VBUS is under ~1.5 V, so for about a second the MCU has power with nobody
// pressing anything. No latch, and the board dies when Q4 lets go.
//
// The J2 pin 6 jumper is the same net as the button, so it counts as a hold.
// Any other reset (watchdog, ST-Link, NRST) latches at once.
void initVariant() {
    const bool powerOnReset = (RCC->CSR & RCC_CSR_PWRRSTF) != 0; // POR/BOR only, read before anything clears it
    if (powerOnReset && !buttonHeldToPowerOn()) {
        refusedPowerOn = true;
        return;
    }
    powerLatchOn();
}

// ---- role jumpers ------------------------------------------------------------
// Sampled once with the internal pull-ups, then returned to analog mode so
// the (possibly floating) pins draw nothing while asleep.
static void readRoleJumpers() {
    pinMode(PIN_ROLE_JUDGE, INPUT_PULLUP);
    pinMode(PIN_ROLE_COLOR, INPUT_PULLUP);
    waitMs(2);
    ra1Fitted = (digitalRead(PIN_ROLE_JUDGE) == LOW);
    rb1Fitted = (digitalRead(PIN_ROLE_COLOR) == LOW);
    pinMode(PIN_ROLE_JUDGE, INPUT_ANALOG);
    pinMode(PIN_ROLE_COLOR, INPUT_ANALOG);

    isJudge = JUDGE_WHEN_RA1_FITTED ? ra1Fitted : !ra1Fitted;
    bool isBlue = BLUE_WHEN_RB1_FITTED ? rb1Fitted : !rb1Fitted;
    myRole = isJudge ? ROLE_JUDGE : (isBlue ? ROLE_BLUE_READY : ROLE_RED_READY);
}

// ---- transmit ----------------------------------------------------------------
static void transmit(const uint8_t* data, size_t len, bool flashLed, const char* what) {
    uint32_t queuedMs = millis();
    while (millis() - lastTxMs < MIN_TX_GAP_MS) {
        waitMs(1);
    }
    uint32_t start = millis();
    if (flashLed) ledOn();
    bool accepted = radioSendPacket(data, len);
    lastTxMs = millis();
    txCount++;
    if (flashLed) {
        tlog("[tx] #%lu %s %s: %lu ms from trigger (waited %lu, radio %lu)", (unsigned long)txCount, what,
             accepted ? "ok" : "NO ACK", (unsigned long)(lastTxMs - triggerMs), (unsigned long)(start - queuedMs),
             (unsigned long)(lastTxMs - start));
    } else {
        tlog("[tx] #%lu %s %s (radio %lu ms)", (unsigned long)txCount, what, accepted ? "ok" : "NO ACK",
             (unsigned long)(lastTxMs - start));
    }
    if (flashLed) {
        // The flash starts as the command is handed to the radio, so it adds
        // no latency to the message itself.
        while (millis() - start < TX_FLASH_MS) waitMs(1);
        ledOff();
        if (!accepted) {
            waitMs(80);
            ledBlink(2, 60, 80);
        }
    }
}

static void sendButton(uint8_t buttonId) {
    RemotePacket pkt;
    memcpy(pkt.deviceId, deviceId, sizeof(deviceId));
    pkt.role = myRole;
    pkt.buttonId = buttonId;
    transmit(reinterpret_cast<uint8_t*>(&pkt), sizeof(pkt), true, btnName(buttonId));
}

static void sendStatus(uint16_t batteryMv) {
    RemoteStatusPacket pkt;
    memcpy(pkt.deviceId, deviceId, sizeof(deviceId));
    pkt.role = myRole;
    pkt.buttonId = BTN_STATUS;
    pkt.battery = batteryMvToCode(batteryMv);
    tlog("[status] sending battery frame: %u mV (code %u)", batteryMv, pkt.battery);
    transmit(reinterpret_cast<uint8_t*>(&pkt), sizeof(pkt), false, "STATUS");
}

// ---- power-off gesture -------------------------------------------------------
// True if the power button stayed down for the whole interval.
static bool holdFor(uint32_t ms) {
    uint32_t start = millis();
    while (millis() - start < ms) {
        if (!powerButtonDown()) return false;
        waitMs(2);
    }
    return true;
}

// Called once the button has been held POWEROFF_ARM_MS. Counts down with LED
// blinks, then waits for release. Returns only if the hold was abandoned
// early (no command is sent in that case).
static void powerOffGesture() {
    tlog("[pwr] held %d ms: power-off countdown started (release early to cancel)", POWEROFF_ARM_MS);
    for (uint8_t n = 1; n <= POWEROFF_BLINKS; n++) {
        ledOn();
        tlog("[pwr] countdown blink %d/%d", n, POWEROFF_BLINKS);
        if (!holdFor(200)) {
            if (n == POWEROFF_BLINKS) powerOffBecause("released on the last blink"); // committed
            ledOff();
            tlog("[pwr] cancelled at blink %d, nothing sent", n);
            return;
        }
        if (n < POWEROFF_BLINKS) {
            ledOff();
            if (!holdFor(800)) {
                tlog("[pwr] cancelled after blink %d, nothing sent", n);
                return;
            }
        }
    }
    // LED stays solid: release now to power off.
    tlog("[pwr] READY TO RELEASE: LED solid, let go of the button to power off");
    while (powerButtonDown()) waitMs(5);
    powerOffBecause("button released after hold");
}

// ---- buttons -----------------------------------------------------------------
// The power button (PA6) is also the Judge's RESET and the ready remote's
// only button. Its command is sent on RELEASE, and only if it was a short
// tap - otherwise holding it to power off would first fire a RESET / ready /
// tap-out at the timer. Cost: the command goes out when the finger lifts
// (typically 50-150ms after the press) instead of the instant it lands.
static void handlePowerButton(uint8_t buttonId) {
    const char* name = btnName(buttonId);
    waitMs(DEBOUNCE_MS);
    if (!powerButtonDown()) { // noise
        tlog("[btn] %s glitch (<%d ms), ignored", name, DEBOUNCE_MS);
        return;
    }
    lastActivityMs = millis();
    tlog("[btn] %s DOWN (power button: sends on release if held < %d ms)", name, POWEROFF_ARM_MS);

    uint32_t start = millis();
    while (powerButtonDown()) {
        if (millis() - start >= POWEROFF_ARM_MS) {
            powerOffGesture();
            while (powerButtonDown()) waitMs(5);
            waitMs(DEBOUNCE_MS);
            tlog("[btn] %s released after a long hold, nothing sent", name);
            return;
        }
        waitMs(2);
    }
    uint32_t held = millis() - start;
    waitMs(DEBOUNCE_MS);
    triggerMs = millis(); // this command goes out on release, so latency counts from here
    tlog("[btn] %s UP after %lu ms: sending", name, (unsigned long)held);
    sendButton(buttonId);
}

// Everything else is immediate: debounce, send once, wait for release.
// BUZZER repeats while held (see BUZZER_REPEAT_MS).
static void handleButton(uint32_t pin, uint8_t buttonId) {
    const char* name = btnName(buttonId);
    uint32_t pressMs = millis();
    triggerMs = pressMs;
    waitMs(DEBOUNCE_MS);
    if (digitalRead(pin) != LOW) { // noise
        tlog("[btn] %s glitch (<%d ms), ignored", name, DEBOUNCE_MS);
        return;
    }
    lastActivityMs = millis();
    tlog("[btn] %s DOWN", name);

    sendButton(buttonId);

    uint16_t repeats = 0;
    if (buttonId == BTN_BUZZER) {
        uint32_t lastSend = millis();
        while (digitalRead(pin) == LOW) {
            if (millis() - lastSend >= BUZZER_REPEAT_MS) {
                lastSend = millis();
                triggerMs = lastSend;
                repeats++;
                sendButton(buttonId);
            }
            waitMs(5);
        }
        tlog("[btn] %s UP after %lu ms (%d repeats)", name, (unsigned long)(millis() - pressMs), repeats);
    } else {
        while (digitalRead(pin) == LOW) waitMs(5);
        tlog("[btn] %s UP after %lu ms", name, (unsigned long)(millis() - pressMs));
    }
    waitMs(DEBOUNCE_MS);
}

// ---- battery / status ---------------------------------------------------------
static void powerOffLowBattery(const char* why) {
    ledBlink(3, 400, 300);
    powerOffBecause(why);
}

// Measures the battery every BATT_CHECK_MS: sets the low-battery flag (LED
// flashing, with hysteresis) and powers the remote off, after telling the
// timer, once the voltage has stayed under BATT_SHUTDOWN_MV.
static void batteryMonitor() {
    if ((int32_t)(millis() - nextBattCheckMs) < 0) return;
    // A transmission pulls up to ~120mA; don't measure while the cell is
    // still sagging from one.
    if (millis() - lastTxMs < 500) return;
    nextBattCheckMs = millis() + BATT_CHECK_MS;

    uint16_t mv = batteryReadMv();

    bool wasLow = lowBattery;
    if (!lowBattery && mv < BATT_LOW_WARN_MV) lowBattery = true;
    else if (lowBattery && mv > BATT_LOW_CLEAR_MV) lowBattery = false;
    tlog("[batt] %u mV%s | adc %u vref %u vdda %u | idle %lu s | tx %lu | wakes rtc %lu btn %lu", mv,
         lowBattery ? " LOW" : "", batteryDbgSens, batteryDbgVref, batteryDbgVddaMv,
         (unsigned long)((millis() - lastActivityMs) / 1000UL), (unsigned long)txCount, (unsigned long)wakesRtc,
         (unsigned long)wakesButton);
    if (lowBattery != wasLow) tlog("[batt] low-battery LED warning %s", lowBattery ? "ON" : "OFF");

    if (mv < BATT_SHUTDOWN_MV) {
        shutdownReadings++;
        tlog("[batt] below %d mV: reading %d of %d", BATT_SHUTDOWN_MV, shutdownReadings, BATT_SHUTDOWN_READINGS);
        if (shutdownReadings >= BATT_SHUTDOWN_READINGS) {
            sendStatus(mv); // last report so the timer shows why it went quiet
            powerOffLowBattery("battery below shutdown threshold");
        }
    } else {
        shutdownReadings = 0;
    }
}

// Short LED flash while the battery is low. The main loop wakes once a second
// in that state (see loop()), so this gives the ~1 Hz warning flash.
static void lowBatteryPulse() {
    ledOn();
    waitMs(100);
    ledOff();
}

static void statusTick() {
    if (millis() - lastActivityMs >= IDLE_POWEROFF_MS) {
        ledBlink(2, 300, 300);
        powerOffBecause("idle timeout");
    }

    if ((int32_t)(millis() - nextStatusMs) < 0) return;

    sendStatus(batteryReadMv());
    // Spread the remotes' heartbeats out a little so they don't all key up
    // in the same instant.
    nextStatusMs = millis() + STATUS_INTERVAL_MS + (deviceId[3] & 0x0F) * 500UL;
}

// ---- setup / loop --------------------------------------------------------------
void setup() {
    if (refusedPowerOn) {
        // Button let go too soon, or never pressed (see initVariant). Do
        // nothing - no radio init, nothing that could be cut off half-way - and
        // wait for the rail to disappear.
        for (;;) {
            __WFI();
        }
    }

    getDeviceId(deviceId);
    readRoleJumpers();

    ledOn(); // solid while booting

    if (isJudge) {
        lowPowerInitButton(PIN_START);
        lowPowerInitButton(PIN_PAUSE);
        lowPowerInitButton(PIN_TSEL);
        lowPowerInitButton(PIN_BUZZ);
    }
    lowPowerInitButton(PIN_RESET);

    if (!radioInit()) {
        ledOff();
        ledBlink(6, 100, 100);
        powerOffBecause("radio failed to start");
    }

    // The radio is up, so the fast boot clock (the radio flasher needs it) is no
    // longer needed: from here the CPU only ever polls, so drop the clock. This
    // comes BEFORE the first battery reading on purpose: at 64 MHz the ADC's
    // sample window is only ~10 us, too short for a 500k (1M/1M) battery divider
    // to charge the sampling capacitor without C9's help (readings came out ~9%
    // low on boards without a working C9). At 8 MHz the window is ~80 us.
    lowPowerSetClock(); // also re-opens the UARTs
    tlog("[boot] clock %lu MHz, idle mode %s, wake every %lu ms", (unsigned long)(lowPowerClockHz() / 1000000UL),
         lowPowerModeName(), (unsigned long)LOWPOWER_WAKE_MS);

    uint16_t mv = batteryReadMv();
    debugPort().print(wdtCausedReset() ? "[boot] (after watchdog reset) role=" : "[boot] role=");
    debugPort().print(myRole);
    debugPort().print(" battery=");
    debugPort().print(mv);
    debugPort().println("mV");
    tlog("[boot] fw %s %s | %s | id %02X%02X%02X%02X", __DATE__, __TIME__, roleName(myRole), deviceId[0],
         deviceId[1], deviceId[2], deviceId[3]);
    tlog("[boot] battery raw: adc %u vref %u vdda %u mV", batteryDbgSens, batteryDbgVref, batteryDbgVddaMv);
    tlog("[boot] jumpers: RA1 %s, RB1 %s | idle power-off %lu s", ra1Fitted ? "fitted" : "open",
         rb1Fitted ? "fitted" : "open", (unsigned long)(IDLE_POWEROFF_MS / 1000UL));
    if (isJudge) {
        tlog("[boot] inputs (1 = released): START %d PAUSE %d TIME_SEL %d BUZZER %d RESET %d", digitalRead(PIN_START),
             digitalRead(PIN_PAUSE), digitalRead(PIN_TSEL), digitalRead(PIN_BUZZ), digitalRead(PIN_RESET));
    } else {
        tlog("[boot] inputs (1 = released): READY %d", digitalRead(PIN_RESET));
    }
    if (mv < BATT_MIN_BOOT_MV) {
        // Don't refuse to start on one reading: a bad first measurement would
        // lock out a healthy board. Re-measure a few times, 100 ms apart, and
        // only give up if it stays low.
        for (int i = 1; i <= 3 && mv < BATT_MIN_BOOT_MV; i++) {
            waitMs(100);
            mv = batteryReadMv();
            tlog("[boot] battery re-check %d: %u mV", i, mv);
        }
        if (mv < BATT_MIN_BOOT_MV) {
            ledOff();
            powerOffLowBattery("battery too low to boot");
        }
    }

    // The press that powered the board on may still be down; its release is
    // not a command and must not start the power-off timer.
    while (powerButtonDown()) waitMs(5);
    waitMs(DEBOUNCE_MS);

    ledOff();
    waitMs(150);
    ledBlink(1, 150, 0);

    // Fresh reading for the first report instead of reusing the boot one, which
    // was taken right as the radio came up. Logged if the two disagree.
    const uint16_t bootMv = mv;
    mv = batteryReadMv();
    if ((mv > bootMv ? mv - bootMv : bootMv - mv) > 100) {
        tlog("[boot] battery reading moved %u -> %u mV since the boot check", bootMv, mv);
    }
    sendStatus(mv);
    nextStatusMs = millis() + STATUS_INTERVAL_MS + (deviceId[3] & 0x0F) * 500UL;
    lastActivityMs = millis();
    lowBattery = (mv < BATT_LOW_WARN_MV);
    nextBattCheckMs = millis() + BATT_CHECK_MS;

    // Started only now: radio flashing above can legitimately take longer
    // than the timeout.
    wdtStart();
    tlog("[boot] ready: heartbeat every %lu s, battery check every %lu s", (unsigned long)(STATUS_INTERVAL_MS / 1000UL),
         (unsigned long)(BATT_CHECK_MS / 1000UL));
}

void loop() {
    wdtFeed();
#ifdef WDT_SELFTEST
    // Bench test only (-D WDT_SELFTEST): hang 20s after boot without feeding
    // the watchdog; the board should reset and print the watchdog-reset boot line.
    if (millis() > 20000UL) {
        for (;;) {
        }
    }
#endif
    if (isJudge) {
        if (digitalRead(PIN_START) == LOW) handleButton(PIN_START, BTN_START);
        if (digitalRead(PIN_PAUSE) == LOW) handleButton(PIN_PAUSE, BTN_PAUSE);
        if (digitalRead(PIN_TSEL) == LOW) handleButton(PIN_TSEL, BTN_TIME_SEL);
        if (digitalRead(PIN_BUZZ) == LOW) handleButton(PIN_BUZZ, BTN_BUZZER);
        if (powerButtonDown()) handlePowerButton(BTN_RESET);
    } else {
        // buttonId is unused for ready/tap-out packets - the timer decides
        // ready-up vs tap-out from its own state, not from packet content.
        if (powerButtonDown()) handlePowerButton(0);
    }

    batteryMonitor();
    statusTick();
    if (lowBattery) lowBatteryPulse();

    // Sleep until a button or the RTC wake-up timer (every few seconds, every
    // second while the low-battery LED is pulsing). See lowpower.h.
    switch (lowPowerSleep(lowBattery ? 1000UL : LOWPOWER_WAKE_MS)) {
    case WAKE_RTC: wakesRtc++; break;
    case WAKE_BUTTON: wakesButton++; break;
    default: break;
    }
}
