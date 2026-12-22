/*
  cc1101_beacon.ino - ESP32 + CC1101 beacon for the dual RTL-SDR phase project.
  (For Arduino Uno / Mini / Pro Mini use cc1101_beacon_avr.ino.)

  One sketch for every transmitter; set ROLE_SYNC and TX_FREQ_HZ per board.

  ROLE_SYNC = 1  Sync transmitter (midway between the two antennas).
                 OOK keyed by the CC1101's built-in PN9 generator
                 ("random TX mode", PKTCTRL0.PKT_FORMAT = 2). The receiver
                 recognises the sync by this pattern and uses its sidebands
                 to measure the timing offset between the two RTL-SDRs.
  ROLE_SYNC = 0  Target transmitter: unmodulated carrier (CW).
                 OOK in asynchronous serial mode with GDO0 held HIGH.

  Frequency plan (the receiver looks for targets only at these offsets
  from the sync, +/- 15 kHz for crystal errors):
      sync     869.850 MHz
      targets  869.730, 869.780, 869.920, 869.970 MHz   (sync -120 / -70 / +70 / +120 kHz)
  The plan is symmetric, so the intermodulation product 2*sync - target of
  each target lands on the mirrored target's slot: keep the receiver gain
  moderate so it does not overload.
  869.7-870.0 MHz is the EU sub-band that allows continuous transmission
  at up to 5 mW. Check your national rules.
  The code also works at 300-348, 387-464 and 779-928 MHz (TEST0 and the
  power table follow the band), but the CC1101 module's matching network
  and antenna must be made for the band you use.

  Sync edge shaping (SYNC_SHAPED = 1): the CC1101 ramps the PA through the
  PATABLE on every OOK edge (8 steps per bit) instead of switching hard,
  which lowers the sync's far sidebands. Shaping only works below -1 dBm,
  so the shaped sync transmits at -10 dBm (TX_POWER_DBM is ignored).

  Status LED: on for LED_ON_MS every LED_PERIOD_MS at LED_BRIGHTNESS %, but
  only while the CC1101 answers on SPI and is in TX. It stays dark if the
  module is missing, not responding, or out of TX (the sketch keeps trying
  to restart it). On this board it is on GPIO16 and lights when LOW.

  Wiring (ESP32 VSPI, CC1101 is 3.3 V only):
      CC1101   ESP32
      VCC      3V3
      GND      GND
      SCK      GPIO18
      MISO/SO  GPIO19
      MOSI/SI  GPIO23
      CSN      GPIO5
      GDO0     GPIO4    (needed on target boards)

  Arduino IDE / PlatformIO with the ESP32 Arduino core (2.x or 3.x).
*/

#include <Arduino.h>
#include <SPI.h>

// ----------------------------------------------------------------- settings
#define ROLE_SYNC      1              // 1 = sync transmitter, 0 = target (CW)
#define TX_FREQ_HZ     869850000UL    // carrier frequency, Hz
#define TX_POWER_DBM   0              // -30, -20, -15, -10, 0, 5, 7 or 10 (<= 5 mW in 869.7-870 MHz)
#define SYNC_BAUD      10000UL        // PN9 bit rate of the sync
#define SYNC_SHAPED    1              // sync only: ramped OOK edges at -10 dBm
#define CHECK_MS       500            // how often the radio is checked
#define XTAL_HZ        26000000UL     // CC1101 module crystal

#define PIN_SCK    18
#define PIN_MISO   19
#define PIN_MOSI   23
#define PIN_CS     5
#define PIN_GDO0   4

#define PIN_LED          16
#define LED_ACTIVE_LOW   1            // 1: LED lights when the pin is LOW
#define LED_ON_MS        100
#define LED_PERIOD_MS    1000
#define LED_BRIGHTNESS   50           // percent while on
#define LED_PWM_HZ       5000
#define LED_PWM_BITS     8

// ---------------------------------------------------------- CC1101 registers
enum : uint8_t {
  IOCFG2 = 0x00, IOCFG0 = 0x02, FIFOTHR = 0x03, PKTCTRL1 = 0x07, PKTCTRL0 = 0x08,
  CHANNR = 0x0A, FSCTRL1 = 0x0B, FSCTRL0 = 0x0C, FREQ2 = 0x0D, FREQ1 = 0x0E,
  FREQ0 = 0x0F, MDMCFG4 = 0x10, MDMCFG3 = 0x11, MDMCFG2 = 0x12, MDMCFG1 = 0x13,
  MDMCFG0 = 0x14, MCSM1 = 0x17, MCSM0 = 0x18, FREND1 = 0x21, FREND0 = 0x22,
  FSCAL3 = 0x23, FSCAL2 = 0x24, FSCAL1 = 0x25, FSCAL0 = 0x26,
  TEST2 = 0x2C, TEST1 = 0x2D, TEST0 = 0x2E,
  SRES = 0x30, SCAL = 0x33, STX = 0x35, SIDLE = 0x36, SFTX = 0x3B,
  PARTNUM = 0x30, VERSION = 0x31, MARCSTATE = 0x35, PATABLE = 0x3E,
};
static const uint8_t WRITE_BURST = 0x40, READ_BURST = 0xC0;
static const uint8_t MARC_IDLE = 0x01, MARC_TX = 0x13;

static const SPISettings spiSettings(4000000, MSBFIRST, SPI_MODE0);

// --------------------------------------------------------------- status LED
static bool ledPwmAttached = false;

static void ledPwmAttach() {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcAttach(PIN_LED, LED_PWM_HZ, LED_PWM_BITS);
#else
  ledcSetup(0, LED_PWM_HZ, LED_PWM_BITS);
  ledcAttachPin(PIN_LED, 0);
#endif
  ledPwmAttached = true;
}

static void ledPwmDetach() {
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
  ledcDetach(PIN_LED);
#else
  ledcDetachPin(PIN_LED);
#endif
  ledPwmAttached = false;
}

static void ledSet(bool on) {
  if (on) {
    if (!ledPwmAttached) ledPwmAttach();
    uint32_t full = 1UL << LED_PWM_BITS;
    uint32_t lit = full * LED_BRIGHTNESS / 100;          // time the LED is lit
    uint32_t duty = LED_ACTIVE_LOW ? full - lit : lit;   // duty = time the pin is HIGH
#if defined(ESP_ARDUINO_VERSION_MAJOR) && ESP_ARDUINO_VERSION_MAJOR >= 3
    ledcWrite(PIN_LED, duty);
#else
    ledcWrite(0, duty);
#endif
  } else {
    // Fully off: plain GPIO level (a PWM duty of 100% is not reliable on all cores).
    if (ledPwmAttached) ledPwmDetach();
    pinMode(PIN_LED, OUTPUT);
    digitalWrite(PIN_LED, LED_ACTIVE_LOW ? HIGH : LOW);
  }
}

static bool radioOk = false;          // CC1101 answering and in TX

static void ledUpdate() {
  static int8_t state = -1;
  bool on = radioOk && (millis() % LED_PERIOD_MS) < LED_ON_MS;
  if (on != state) {
    ledSet(on);
    state = on;
  }
}

// --------------------------------------------------------------- SPI access
static bool waitMisoLow() {          // CC1101 pulls SO low when ready
  uint32_t t0 = micros();
  while (digitalRead(PIN_MISO)) {
    if (micros() - t0 > 20000) return false;
  }
  return true;
}

static void select()   { digitalWrite(PIN_CS, LOW); waitMisoLow(); }
static void deselect() { digitalWrite(PIN_CS, HIGH); }

static void strobe(uint8_t cmd) {
  SPI.beginTransaction(spiSettings);
  select();
  SPI.transfer(cmd);
  deselect();
  SPI.endTransaction();
}

static void writeReg(uint8_t addr, uint8_t value) {
  SPI.beginTransaction(spiSettings);
  select();
  SPI.transfer(addr);
  SPI.transfer(value);
  deselect();
  SPI.endTransaction();
}

static void writeBurst(uint8_t addr, const uint8_t *data, uint8_t len) {
  SPI.beginTransaction(spiSettings);
  select();
  SPI.transfer(addr | WRITE_BURST);
  for (uint8_t i = 0; i < len; i++) SPI.transfer(data[i]);
  deselect();
  SPI.endTransaction();
}

static uint8_t readStatus(uint8_t addr) {
  SPI.beginTransaction(spiSettings);
  select();
  SPI.transfer(addr | READ_BURST);
  uint8_t v = SPI.transfer(0);
  deselect();
  SPI.endTransaction();
  return v;
}

static uint8_t marcState() { return readStatus(MARCSTATE) & 0x1F; }

static bool chipResponds() {         // a missing module never pulls SO low
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  bool ok = waitMisoLow();
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
  return ok;
}

static bool radioAlive() {
  if (!chipResponds()) return false;
  uint8_t v = readStatus(VERSION);
  if (v == 0x00 || v == 0xFF) return false;
  return marcState() == MARC_TX;
}

static bool resetChip() {            // manual power-on reset, datasheet 19.1.2
  digitalWrite(PIN_CS, HIGH); delayMicroseconds(5);
  digitalWrite(PIN_CS, LOW);  delayMicroseconds(10);
  digitalWrite(PIN_CS, HIGH); delayMicroseconds(45);
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  bool ok = waitMisoLow();
  SPI.transfer(SRES);
  ok = waitMisoLow() && ok;
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
  return ok;
}

// ----------------------------------------------------- band-specific values
// PA table values for -30, -20, -15, -10, 0, 5, 7, 10 dBm (TI DN013).
static const int8_t PA_DBM[8] = {-30, -20, -15, -10, 0, 5, 7, 10};
static const uint8_t PA_315[8] = {0x12, 0x0D, 0x1C, 0x34, 0x51, 0x85, 0xCB, 0xC2};
static const uint8_t PA_433[8] = {0x12, 0x0E, 0x1D, 0x34, 0x60, 0x84, 0xC8, 0xC0};
static const uint8_t PA_868[8] = {0x03, 0x0F, 0x1E, 0x27, 0x50, 0x81, 0xCB, 0xC2};
static const uint8_t PA_915[8] = {0x03, 0x0E, 0x1E, 0x27, 0x8E, 0xCD, 0xC7, 0xC0};
// OOK shaping ramps: off, -30, -20, -15, -10 dBm (PA_POWER = 4).
static const uint8_t RAMP_315[5] = {0x00, 0x12, 0x0D, 0x1C, 0x34};
static const uint8_t RAMP_433[5] = {0x00, 0x12, 0x0E, 0x1D, 0x34};
static const uint8_t RAMP_868[5] = {0x00, 0x03, 0x0F, 0x1E, 0x27};
static const uint8_t RAMP_915[5] = {0x00, 0x03, 0x0E, 0x1E, 0x27};

static bool bandOk(uint32_t hz) {
  return (hz >= 300000000UL && hz <= 348000000UL) ||
         (hz >= 387000000UL && hz <= 464000000UL) ||
         (hz >= 779000000UL && hz <= 928000000UL);
}

static const uint8_t *rampTable(uint32_t hz) {
  return hz < 348000001UL ? RAMP_315 : hz < 464000001UL ? RAMP_433 :
         hz < 900000000UL ? RAMP_868 : RAMP_915;
}

static uint8_t paValue(uint32_t hz, int dbm) {
  const uint8_t *t = hz < 348000001UL ? PA_315 : hz < 464000001UL ? PA_433 :
                     hz < 900000000UL ? PA_868 : PA_915;
  for (uint8_t i = 0; i < 8; i++) if (PA_DBM[i] >= dbm) return t[i];
  return t[7];
}

static uint8_t test0Value(uint32_t hz) {   // VCO selection calibration per band
  bool low = hz < 322880000UL || (hz >= 378000000UL && hz < 430500000UL) ||
             (hz >= 779000000UL && hz < 861000000UL);
  return low ? 0x0B : 0x09;
}

// ------------------------------------------------------------ configuration
static uint32_t setFrequency(uint32_t hz) {
  uint32_t w = (uint32_t)(((uint64_t)hz * 65536ULL + XTAL_HZ / 2) / XTAL_HZ);
  writeReg(FREQ2, (w >> 16) & 0xFF);
  writeReg(FREQ1, (w >> 8) & 0xFF);
  writeReg(FREQ0, w & 0xFF);
  return (uint32_t)(((uint64_t)w * XTAL_HZ) >> 16);
}

static float setDataRate(uint32_t baud) {
  // R = (256 + M) * 2^E * f_xosc / 2^28
  for (uint8_t e = 0; e < 16; e++) {
    uint64_t den = (uint64_t)XTAL_HZ << e;
    uint64_t num = ((uint64_t)baud << 28);
    int32_t m = (int32_t)((num + den / 2) / den) - 256;
    if (m < 256) {
      if (m < 0) m = 0;
      writeReg(MDMCFG4, 0x80 | e);        // upper nibble = RX filter, unused
      writeReg(MDMCFG3, (uint8_t)m);
      return (256.0f + m) * (float)((uint64_t)XTAL_HZ << e) / 268435456.0f;
    }
  }
  return 0;
}

static bool startTransmitter() {
  if (!bandOk(TX_FREQ_HZ)) {
    Serial.println("TX_FREQ_HZ is outside the CC1101 bands");
    return false;
  }
  if (!resetChip()) {
    Serial.println("CC1101 did not respond (MISO never went low). Check wiring/power.");
    return false;
  }
  uint8_t part = readStatus(PARTNUM), ver = readStatus(VERSION);
  Serial.printf("CC1101 PARTNUM=0x%02X VERSION=0x%02X\n", part, ver);
  if (ver == 0x00 || ver == 0xFF) {
    Serial.println("Unexpected VERSION - SPI wiring problem?");
    return false;
  }

  if (!ROLE_SYNC) pinMode(PIN_GDO0, INPUT);   // don't fight GDO0 while idle

  writeReg(IOCFG2, 0x2E);                      // GDO2 high-Z
  writeReg(IOCFG0, ROLE_SYNC ? 0x2E : 0x0D);   // target: async serial data on GDO0
  writeReg(FIFOTHR, 0x47);
  writeReg(PKTCTRL1, 0x00);
  // PKT_FORMAT: 2 = random TX (PN9), 3 = async serial. LENGTH_CONFIG = 2 (infinite).
  writeReg(PKTCTRL0, ROLE_SYNC ? 0x22 : 0x32);
  writeReg(CHANNR, 0x00);
  writeReg(FSCTRL1, 0x06);
  writeReg(FSCTRL0, 0x00);
  uint32_t f = setFrequency(TX_FREQ_HZ);
  float r = setDataRate(SYNC_BAUD);
  writeReg(MDMCFG2, 0x30);                     // ASK/OOK, no Manchester, no preamble/sync
  writeReg(MDMCFG1, 0x02);
  writeReg(MDMCFG0, 0xF8);
  writeReg(MCSM1, 0x30);
  writeReg(MCSM0, 0x18);                       // auto-calibrate on IDLE -> TX
  writeReg(FREND1, 0x56);
  const bool shaped = ROLE_SYNC && SYNC_SHAPED;
  // OOK: '0' -> PATABLE[0], '1' -> PATABLE[PA_POWER]; shaped: ramp through 0..4
  writeReg(FREND0, shaped ? 0x14 : 0x11);
  writeReg(FSCAL3, 0xE9);
  writeReg(FSCAL2, 0x2A);
  writeReg(FSCAL1, 0x00);
  writeReg(FSCAL0, 0x1F);
  writeReg(TEST2, 0x81);
  writeReg(TEST1, 0x35);
  writeReg(TEST0, test0Value(TX_FREQ_HZ));
  uint8_t pa[2] = {0x00, paValue(TX_FREQ_HZ, TX_POWER_DBM)};
  if (shaped) writeBurst(PATABLE, rampTable(TX_FREQ_HZ), 5);
  else writeBurst(PATABLE, pa, 2);

  strobe(SIDLE);
  strobe(SFTX);
  strobe(SCAL);
  uint32_t t0 = millis();
  while (marcState() != MARC_IDLE && millis() - t0 < 100) {}

  strobe(STX);
  t0 = millis();
  while (marcState() != MARC_TX && millis() - t0 < 100) {}
  if (marcState() != MARC_TX) {
    Serial.printf("Failed to enter TX, MARCSTATE=0x%02X\n", marcState());
    return false;
  }
  if (!ROLE_SYNC) {                            // carrier on
    pinMode(PIN_GDO0, OUTPUT);
    digitalWrite(PIN_GDO0, HIGH);
  }

  if (shaped) Serial.printf("SYNC (PN9 OOK, shaped) transmitting at %.4f MHz, -10 dBm", f / 1e6);
  else Serial.printf("%s transmitting at %.4f MHz, PA=0x%02X (%d dBm)",
                     ROLE_SYNC ? "SYNC (PN9 OOK)" : "TARGET (CW)", f / 1e6, pa[1], TX_POWER_DBM);
  if (ROLE_SYNC) Serial.printf(", %.1f baud (python: --sync-baud %.1f)", r, r);
  Serial.println();
  return true;
}

// ---------------------------------------------------------------- main
void setup() {
  Serial.begin(115200);
  delay(200);
  ledSet(false);
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_CS);
  radioOk = startTransmitter() && radioAlive();
}

void loop() {
  ledUpdate();
  static uint32_t lastCheck = 0, lastRestart = 0;
  if (millis() - lastCheck >= CHECK_MS) {
    lastCheck = millis();
    bool ok = radioAlive();
    if (!ok && radioOk) Serial.println("Radio stopped transmitting - restarting");
    if (!ok && millis() - lastRestart >= 2000) {   // retry at most every 2 s
      lastRestart = millis();
      ok = startTransmitter() && radioAlive();
    }
    radioOk = ok;
  }
}
