#ifndef LOWPOWER_H
#define LOWPOWER_H

#include <stdint.h>

// Idle power strategy, in three layers (each can be switched off with a build
// flag so a bench current measurement can compare them one at a time):
//
// 1. Slow clock. Boot runs at the core's default 64 MHz (the radio flasher needs
//    the fast UART clock), then lowPowerSetClock() drops SYSCLK to the internal
//    16 MHz oscillator divided down (CPU_HSIDIV, default /2 = 8 MHz) and turns
//    the PLL off. The CPU only ever does short polling bursts, so it never
//    needed 64 MHz. -D CPU_HSIDIV=n gives 16 MHz >> n (n = 0..2 keeps the UART
//    baud rates accurate; 115200 gets inexact below 4 MHz).
//
// 2. STOP mode between events. lowPowerSleep() puts the MCU in STOP1 (clocks
//    off, RAM and registers kept, a few uA). It wakes on
//      - a falling edge on any button pin (EXTI), and
//      - the RTC wake-up timer, which runs from the internal ~32 kHz LSI.
//    The wake-up timer fires every LOWPOWER_WAKE_MS (and every second while the
//    battery-low LED pulse is running). Each wake the main loop feeds the
//    watchdog and runs its schedule: the 60 s heartbeat, the battery check and
//    the idle power-off. SysTick is stopped in STOP, so every wake adds the
//    time spent asleep (measured by the RTC) to millis(); everything built on
//    millis() keeps real time to within the LSI tolerance (about +-8%).
//    -D LOWPOWER_STOP=0 falls back to plain SLEEP (WFI) with SysTick running.
//
// 3. waitMs() and the radio's AT reply wait sleep (WFI) instead of spinning.
//
// Not touched here: the RA-08H itself. Its firmware polls in a busy loop; see
// Software/RA08H_p2p_bridge.
//
// Because the clock is off in STOP, an attached debugger loses the target while
// the board sleeps. Programming through the usual NRST/SWD header still works
// (the probe resets the chip), but a live debug session needs -D LOWPOWER_STOP=0.

#ifndef LOWPOWER_STOP
#define LOWPOWER_STOP 1
#endif

#ifndef CPU_HSIDIV
#define CPU_HSIDIV 1 // SYSCLK = 16 MHz >> CPU_HSIDIV  (1 -> 8 MHz)
#endif

// How often the RTC wakes the MCU from STOP when no button is pressed. Must stay
// well under the 8 s watchdog (wdtFeed runs every wake).
#ifndef LOWPOWER_WAKE_MS
#define LOWPOWER_WAKE_MS 4000UL
#endif

enum WakeCause : uint8_t { WAKE_NONE = 0, WAKE_RTC = 1, WAKE_BUTTON = 2 };

// Configures a button pin as INPUT_PULLUP and arms a falling-edge interrupt on
// it so a press wakes the MCU from STOP. Buttons are still read by polling.
void lowPowerInitButton(unsigned int pin);

// Switches to the slow clock: SYSCLK = HSI16 / 2^CPU_HSIDIV, PLL off, SysTick and
// both UARTs re-initialised for the new clock. Also starts the RTC wake timer.
// Call once at the end of setup(), after the radio is up.
void lowPowerSetClock();

// Sleeps until a button is pressed or wakeMs elapses (whichever is first), then
// returns what woke it. Returns at once if a button is already down. With
// LOWPOWER_STOP=0 this is a plain WFI (wakes every millisecond).
uint8_t lowPowerSleep(uint32_t wakeMs);

// "STOP1" or "SLEEP", and whether the RTC wake timer started (if it did not,
// sleeping falls back to SLEEP so a button press can never be missed).
const char* lowPowerModeName();
uint32_t lowPowerClockHz();

#endif
