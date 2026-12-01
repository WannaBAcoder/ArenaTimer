#include "radio.h"
#include "config.h"
#include "rfConfig.h"
#include "radioFlash.h"
#include <Arduino.h>
#include <stdlib.h>
#include <string.h>

// USART1: PA9 (TX, -> module LPRXD) / PA10 (RX, <- module TXD)
static HardwareSerial radioSerial(PIN_RADIO_RX, PIN_RADIO_TX);
// One-way debug output only, to J2 pin 5. No RX wired, hence NC.
static HardwareSerial debugSerial(NC, PIN_DEBUG_TX);

// P2P firmware version this build expects the module to run. Must match
// BRIDGE_FW_VERSION in Software/RA08H_p2p_bridge/src/main.c, and radio_image.h
// must be regenerated from that build (tools/embed_radio_image.py). A module
// with an older (or no) version is re-flashed at boot.
#define RADIO_FW_VERSION 2

// How long to wait after the wake-up byte before the real command. The module
// wakes from STOP3 in about a millisecond or two; raise this if commands to a
// sleeping radio come back with no reply.
#ifndef RADIO_WAKE_MS
#define RADIO_WAKE_MS 5
#endif

static bool radioSleepActive = false; // module is in AT+SLEEP=1 mode: wake it before each command

HardwareSerial& radioPort() { return radioSerial; }
HardwareSerial& debugPort() { return debugSerial; }

// Re-opens both UARTs. Their baud-rate generators are set from the system clock
// when begin() runs, so this must follow any change to that clock.
void radioSerialsReinit() {
    debugSerial.flush();
    debugSerial.end();
    debugSerial.begin(115200);
    radioSerial.flush();
    radioSerial.end();
    radioSerial.begin(RADIO_BAUD);
}

// Sends one boot-time AT command, retrying briefly rather than trusting a
// single fixed delay: the radio's own boot sequence (oscillator startup,
// RTC init, radio hardware init) can take longer than the delay before this
// is first called, and every boot-time command has to land before the radio
// is fully up - unlike a button-press TXLRPKT, which always happens long
// after boot. Confirmed on hardware: a single attempt right after reset can
// time out. Prints the result on the debug line.
static bool sendBootCommandWithRetry(const char* cmd, const char* label) {
    char resp[64];
    bool ok = false;
    for (int attempt = 0; attempt < 5 && !ok; attempt++) {
        radioSendATCommand(cmd, resp, sizeof(resp), 300);
        ok = (strstr(resp, "OK") != nullptr);
        if (!ok) delay(200);
    }

    debugSerial.print("[radio] ");
    debugSerial.print(label);
    debugSerial.print(" ");
    debugSerial.print(cmd);
    debugSerial.println(ok ? " -> OK" : " -> FAILED after retries");
    return ok;
}

static void resetRadio() {
    pinMode(PIN_RADIO_BOOT, INPUT); // BOOT low (R20) so it starts the app image
    pinMode(PIN_RADIO_RST, OUTPUT);
    digitalWrite(PIN_RADIO_RST, LOW);
    delay(10);
    digitalWrite(PIN_RADIO_RST, HIGH);
    delay(500); // let the module boot before talking to it
}

// True if the module answers like Software/RA08H_p2p_bridge. Only that
// firmware replies "+RFCFG:" to AT+RFCFG? - the stock LoRaWAN image (or a
// blank module, which is silent) does not.
static bool radioIsP2p() {
    char resp[96];
    for (int attempt = 0; attempt < 5; attempt++) {
        // Collect everything that arrives for a short window rather than just
        // the first line: the P2P firmware prints its boot log once at
        // power-up, and a stray log line must not be mistaken for the reply
        // (a false "not P2P" verdict would trigger a needless reflash).
        while (radioSerial.available()) radioSerial.read();
        radioSerial.print("AT+RFCFG?\r\n");
        size_t n = 0;
        uint32_t start = millis();
        while (millis() - start < 250 && n < sizeof(resp) - 1) {
            if (radioSerial.available()) resp[n++] = radioSerial.read();
        }
        resp[n] = '\0';
        if (strstr(resp, "+RFCFG:") != nullptr) return true;
        delay(150);
    }
    return false;
}

// Version of the P2P firmware in the module (AT+VER?), or -1 if it does not
// say: images older than version 2 do not know the command and answer ERROR.
static int radioFwVersion() {
    char resp[64];
    for (int attempt = 0; attempt < 3; attempt++) {
        while (radioSerial.available()) radioSerial.read();
        radioSerial.print("AT+VER?\r\n");
        size_t n = 0;
        uint32_t start = millis();
        while (millis() - start < 250 && n < sizeof(resp) - 1) {
            if (radioSerial.available()) resp[n++] = radioSerial.read();
            else __WFI();
        }
        resp[n] = '\0';
        const char* tag = strstr(resp, "+VER:");
        if (tag != nullptr) return atoi(tag + 5);
        if (strstr(resp, "ERROR") != nullptr) return -1; // it answered, it just predates the command
        delay(100);
    }
    return -1;
}

bool radioInit() {
    debugSerial.begin(115200);
    // 9600, not 115200: the module's AT interface sits on its LPUART, whose
    // baud rate cannot exceed 9600. Hardware limit of the RA-08H, not a
    // preference - see Software/RA08H_p2p_bridge/README.md.
    radioSerial.begin(RADIO_BAUD);

    resetRadio();

    // Flash the embedded image if the module has no P2P firmware at all, or an
    // older version than this build expects. An outdated image that answers is
    // still usable, so a failed update of one of those is not fatal.
    const bool p2p = radioIsP2p();
    const int fwVer = p2p ? radioFwVersion() : -1;
    if (!p2p || fwVer < RADIO_FW_VERSION) {
        if (!p2p) {
            debugSerial.println("[radio] no P2P firmware detected");
        } else {
            debugSerial.print("[radio] firmware v");
            debugSerial.print(fwVer);
            debugSerial.print(" in the module, v");
            debugSerial.print(RADIO_FW_VERSION);
            debugSerial.println(" embedded: updating");
        }
        if (!radioFlashFirmware() && !p2p) return false;
        resetRadio();
        if (!radioIsP2p()) {
            debugSerial.println("[radio] still no answer after flashing");
            return false;
        }
    }

    // The radio doesn't persist RF settings across resets - it always comes
    // up on its own compiled-in defaults - so push the desired config (see
    // rfConfig.h) on every boot. To retune, edit rfConfig.h and reflash the
    // STM32 (fast, ST-Link only) rather than the radio itself.
    char rfCfgCmd[48];
    snprintf(rfCfgCmd, sizeof(rfCfgCmd), "AT+RFCFG=%d,%d,%d,%d", RF_TX_POWER, RF_SF, RF_BW, RF_CR);
    bool ok = sendBootCommandWithRetry(rfCfgCmd, "RFCFG");

    char rxModeCmd[24];
    snprintf(rxModeCmd, sizeof(rxModeCmd), "AT+RXMODE=%d", RF_RX_MODE);
    ok = sendBootCommandWithRetry(rxModeCmd, "RXMODE") && ok;

#if RF_IDLE_SLEEP
    // Let the module's MCU sleep between commands. One try, and not fatal: the
    // radio is already up and configured, so a refusal just leaves it awake
    // (and every command goes out without the wake-up prelude).
    if (RF_RX_MODE == 0) {
        char resp[32];
        radioSendATCommand("AT+SLEEP=1", resp, sizeof(resp), 300);
        radioSleepActive = (strstr(resp, "OK") != nullptr);
        debugSerial.println(radioSleepActive ? "[radio] idle sleep ON (STOP3 between commands)"
                                             : "[radio] idle sleep not available, radio stays awake");
    }
#endif

    debugSerial.println("[radio] init complete");
    return ok;
}

// Rouses a sleeping module (see AT+SLEEP in the bridge): the start bit of the
// first byte wakes it but the first byte or two can be lost while it does, so
// send an empty line (ignored by the bridge) and give it a moment.
static void radioWake() {
    radioSerial.print("\r\n");
    radioSerial.flush();
    delay(RADIO_WAKE_MS);
}

size_t radioSendATCommand(const char* cmd, char* respBuf, size_t bufLen, uint32_t timeoutMs) {
    if (radioSleepActive) radioWake();
    while (radioSerial.available()) radioSerial.read(); // flush stale bytes

    radioSerial.print(cmd);
    radioSerial.print("\r\n");

    // p2p_bridge always replies with one CRLF-terminated line (OK/ERROR), so
    // return as soon as that line is complete instead of busy-waiting the
    // full timeout on every call - the radio typically replies in well under
    // a millisecond, but this function used to block for the entire
    // timeoutMs regardless, stalling loop() (and therefore every other
    // button) for up to 2s per press. timeoutMs is now purely a fallback for
    // a genuinely unresponsive radio.
    size_t received = 0;
    uint32_t start = millis();
    while (millis() - start < timeoutMs && received < bufLen - 1) {
        if (radioSerial.available()) {
            respBuf[received++] = radioSerial.read();
            if (received >= 2 && respBuf[received - 2] == '\r' && respBuf[received - 1] == '\n') {
                break;
            }
        } else {
            __WFI(); // the UART or the 1 ms tick wakes it; no need to spin
        }
    }
    respBuf[received] = '\0';
    return received;
}

// Targets the custom P2P firmware in Software/RA08H_p2p_bridge. Confirmed on
// hardware: the module replies OK and the packet is received on the far end.
bool radioSendPacket(const uint8_t* data, size_t len) {
    char hexPayload[64];
    size_t hexLen = 0;
    for (size_t i = 0; i < len && hexLen + 2 < sizeof(hexPayload); i++) {
        static const char hexDigits[] = "0123456789ABCDEF";
        hexPayload[hexLen++] = hexDigits[(data[i] >> 4) & 0xF];
        hexPayload[hexLen++] = hexDigits[data[i] & 0xF];
    }
    hexPayload[hexLen] = '\0';

    char cmd[96];
    snprintf(cmd, sizeof(cmd), "AT+TEST=TXLRPKT,\"%s\"", hexPayload);

    char resp[96];
    radioSendATCommand(cmd, resp, sizeof(resp), 2000);

    bool ok = (strstr(resp, "OK") != nullptr);
    debugSerial.print("[radio] TX ");
    debugSerial.print(hexPayload);
    debugSerial.println(ok ? " -> OK" : " -> NO ACK");
    return ok;
}
