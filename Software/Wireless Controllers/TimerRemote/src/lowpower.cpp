#include "lowpower.h"
#include "radio.h"
#include <Arduino.h>

// ---- wake sources: buttons ---------------------------------------------------------

static const uint8_t MAX_WAKE_PINS = 6;
static unsigned int wakePins[MAX_WAKE_PINS];
static uint8_t wakePinCount = 0;
static volatile bool buttonWoke = false;

// The interrupt only exists to wake the core from STOP (the HAL EXTI handler
// clears the flag); the main loop finds the pressed button by polling.
static void wakeIsr() {
    buttonWoke = true;
}

void lowPowerInitButton(unsigned int pin) {
    pinMode(pin, INPUT_PULLUP);
    // attachInterrupt keeps the pull-up configured above.
    attachInterrupt(digitalPinToInterrupt(pin), wakeIsr, FALLING);
    if (wakePinCount < MAX_WAKE_PINS) wakePins[wakePinCount++] = pin;
}

static bool anyButtonDown() {
    for (uint8_t i = 0; i < wakePinCount; i++) {
        if (digitalRead(wakePins[i]) == LOW) return true;
    }
    return false;
}

// ---- RTC: wake-up timer and a millisecond clock ------------------------------------
// Clocked by the internal LSI (~32 kHz, +-8%): there is no 32 kHz crystal on the
// board. RTCCLK / 16 (PREDIV_A = 15) = ~2 kHz, so the wake-up timer counts in
// 0.5 ms steps and the sub-second register gives 0.5 ms resolution. The calendar
// second (PREDIV_S = 1999) is only used as the upper part of the time stamp.

#define RTC_PREDIV_A 15
#define RTC_PREDIV_S 1999
#define RTC_TICKS_PER_MS 2UL // 2 kHz

static bool rtcReady = false;
static uint32_t rtcWakeMs = 0;
static volatile bool rtcWoke = false;

extern "C" void RTC_TAMP_IRQHandler(void) {
    RTC->SCR = RTC_SCR_CWUTF; // clear the wake-up flag or the interrupt re-fires forever
    rtcWoke = true;
}

static bool rtcWaitFlag(volatile uint32_t* reg, uint32_t mask, bool set) {
    for (uint32_t n = 0; n < 200000UL; n++) {
        if (((*reg & mask) != 0) == set) return true;
    }
    return false;
}

static bool rtcInit() {
    RCC->APBENR1 |= RCC_APBENR1_PWREN | RCC_APBENR1_RTCAPBEN;
    (void)RCC->APBENR1;

    RCC->CSR |= RCC_CSR_LSION;
    if (!rtcWaitFlag(&RCC->CSR, RCC_CSR_LSIRDY, true)) return false;

    PWR->CR1 |= PWR_CR1_DBP; // backup-domain write access (RTC clock select)
    const uint32_t lsiSel = (2UL << RCC_BDCR_RTCSEL_Pos); // 10 = LSI
    if ((RCC->BDCR & (RCC_BDCR_RTCEN | RCC_BDCR_RTCSEL)) != (RCC_BDCR_RTCEN | lsiSel)) {
        RCC->BDCR |= RCC_BDCR_BDRST; // the clock source can only be changed from a reset domain
        RCC->BDCR &= ~RCC_BDCR_BDRST;
        RCC->BDCR |= lsiSel | RCC_BDCR_RTCEN;
    }

    RTC->WPR = 0xCA; // unlock; left unlocked
    RTC->WPR = 0x53;
    RTC->ICSR |= RTC_ICSR_INIT;
    if (!rtcWaitFlag(&RTC->ICSR, RTC_ICSR_INITF, true)) return false;
    RTC->PRER = ((uint32_t)RTC_PREDIV_A << 16) | RTC_PREDIV_S;
    RTC->TR = 0;
    RTC->DR = 0x00002101; // reset value: 1 Jan, year 0
    RTC->CR = RTC_CR_BYPSHAD; // read the counters directly (no shadow-register sync after STOP)
    RTC->ICSR &= ~RTC_ICSR_INIT;

    // The wake-up timer's interrupt reaches the core through EXTI line 19.
    EXTI->IMR1 |= EXTI_IMR1_IM19;
    NVIC_SetPriority(RTC_TAMP_IRQn, 3);
    NVIC_EnableIRQ(RTC_TAMP_IRQn);
    return true;
}

// Milliseconds since the RTC was started, modulo 24 h.
static uint32_t rtcMs() {
    uint32_t tr, ssr, tr2, ssr2;
    do { // counters are read live (BYPSHAD): retry if a tick landed between reads
        ssr = RTC->SSR;
        tr = RTC->TR;
        ssr2 = RTC->SSR;
        tr2 = RTC->TR;
    } while (ssr != ssr2 || tr != tr2);
    const uint32_t h = ((tr >> 20) & 3) * 10 + ((tr >> 16) & 15);
    const uint32_t m = ((tr >> 12) & 7) * 10 + ((tr >> 8) & 15);
    const uint32_t s = ((tr >> 4) & 7) * 10 + (tr & 15);
    const uint32_t sub = ((RTC_PREDIV_S - (ssr & 0x7FFF)) * 1000UL) / (RTC_PREDIV_S + 1);
    return ((h * 60 + m) * 60 + s) * 1000UL + sub;
}

// (Re)starts the free-running wake-up timer with the given period.
static bool rtcSetWakePeriod(uint32_t ms) {
    RTC->CR &= ~RTC_CR_WUTE;
    if (!rtcWaitFlag(&RTC->ICSR, RTC_ICSR_WUTWF, true)) return false;
    RTC->WUTR = ms * RTC_TICKS_PER_MS - 1;
    RTC->CR &= ~RTC_CR_WUCKSEL; // 000: RTCCLK / 16
    RTC->SCR = RTC_SCR_CWUTF;
    RTC->CR |= RTC_CR_WUTIE | RTC_CR_WUTE;
    rtcWakeMs = ms;
    return true;
}

// ---- slow clock ---------------------------------------------------------------------

void lowPowerSetClock() {
    // Let the last debug line finish before the baud generator changes.
    debugPort().flush();
    delay(2);

    // HSISYS = HSI16 / 2^CPU_HSIDIV. The PLL (still the system clock) takes the
    // undivided HSI16, so changing the divider here does not disturb it.
    RCC->CR = (RCC->CR & ~RCC_CR_HSIDIV) | ((uint32_t)CPU_HSIDIV << RCC_CR_HSIDIV_Pos);
    for (uint32_t n = 0; n < 100000UL && !(RCC->CR & RCC_CR_HSIRDY); n++) {
    }
    RCC->CFGR &= ~RCC_CFGR_SW; // 000 = HSISYS
    for (uint32_t n = 0; n < 100000UL && (RCC->CFGR & RCC_CFGR_SWS) != 0; n++) {
    }
    RCC->CR &= ~RCC_CR_PLLON;

    // At or below 24 MHz the flash needs no wait states (voltage range 1).
    FLASH->ACR &= ~FLASH_ACR_LATENCY;

    SystemCoreClockUpdate();
    HAL_InitTick(TICK_INT_PRIORITY); // SysTick reload for the new clock; millis() carries on

    radioSerialsReinit(); // baud-rate generators follow the clock

    rtcReady = rtcInit() && rtcSetWakePeriod(LOWPOWER_WAKE_MS);
}

// ---- sleep --------------------------------------------------------------------------

uint8_t lowPowerSleep(uint32_t wakeMs) {
#if LOWPOWER_STOP
    if (rtcReady) {
        if (anyButtonDown()) return WAKE_BUTTON;
        if (wakeMs != rtcWakeMs && !rtcSetWakePeriod(wakeMs)) rtcReady = false;

        // Let any debug text finish leaving the UART: it is clocked off in STOP.
        debugPort().flush();
        delayMicroseconds(200);

        buttonWoke = false;
        rtcWoke = false;
        const uint32_t t0 = rtcMs();

        __disable_irq();
        // A press between the check above and the sleep would otherwise wait for
        // the next RTC wake. With interrupts masked, the WFI below still returns
        // at once for any interrupt that is already pending.
        if (anyButtonDown()) {
            __enable_irq();
            return WAKE_BUTTON;
        }
        PWR->CR1 = (PWR->CR1 & ~PWR_CR1_LPMS) | PWR_CR1_LPMS_0; // STOP1
        SCB->SCR |= SCB_SCR_SLEEPDEEP_Msk;
        __DSB();
        __WFI();
        SCB->SCR &= ~SCB_SCR_SLEEPDEEP_Msk;
        __enable_irq(); // the wake-up interrupt (button or RTC) runs now and clears itself

        // The divider should survive STOP; if it ever came back at /1 the UART
        // baud rates and SysTick would be wrong, so put it back and re-derive.
        if ((RCC->CR & RCC_CR_HSIDIV) != ((uint32_t)CPU_HSIDIV << RCC_CR_HSIDIV_Pos)) {
            RCC->CR = (RCC->CR & ~RCC_CR_HSIDIV) | ((uint32_t)CPU_HSIDIV << RCC_CR_HSIDIV_Pos);
            SystemCoreClockUpdate();
            HAL_InitTick(TICK_INT_PRIORITY);
        }

        // SysTick did not run while stopped: add the sleep time to millis().
        const uint32_t dt = (rtcMs() + 86400000UL - t0) % 86400000UL;
        uwTick += dt;

        return buttonWoke ? WAKE_BUTTON : (rtcWoke ? WAKE_RTC : WAKE_NONE);
    }
#endif
    (void)wakeMs;
    __WFI(); // SLEEP: the 1 ms SysTick wakes it
    return WAKE_NONE;
}

const char* lowPowerModeName() {
#if LOWPOWER_STOP
    return rtcReady ? "STOP1" : "SLEEP (RTC failed)";
#else
    return "SLEEP";
#endif
}

uint32_t lowPowerClockHz() {
    return SystemCoreClock;
}
