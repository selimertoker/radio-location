/*
  cc1101_beacon_avr.ino - Arduino Uno / Nano / Mini / Pro Mini + CC1101 beacon
  for the dual RTL-SDR phase project. Same behaviour as the ESP32 sketch
  (cc1101_beacon.ino): set ROLE_SYNC and TX_FREQ_HZ per board.

  ROLE_SYNC = 1  Sync transmitter: OOK keyed by the CC1101's PN9 generator.
  ROLE_SYNC = 0  Target transmitter: unmodulated carrier (GDO0 held HIGH).

  !! The CC1101 is a 3.3 V part. Its pins are NOT 5 V tolerant. !!
  5 V boards (Uno, Nano, Mini, 5 V Pro Mini):
    - Power the CC1101 from 3.3 V. The Uno/Nano 3V3 pin is fine (the CC1101
      draws ~30 mA). A 5 V Pro Mini or Mini has no 3.3 V pin: add a 3.3 V
      regulator (e.g. AMS1117-3.3 or MCP1700-3302).
    - Arduino -> CC1101 lines (SCK, MOSI, CSN, GDO0) need a level shifter or
      a divider per line: Arduino pin -- 2.2k --+-- CC1101 pin
                                                 |
                                                3.3k
                                                 |
                                                GND
    - CC1101 SO (MISO) -> Arduino pin 12 directly (3.3 V reads as HIGH).
  3.3 V / 8 MHz Pro Mini: connect everything directly, VCC to VCC.

  Wiring:
      CC1101   Arduino
      VCC      3.3 V (see above)
      GND      GND
      SCK      D13   (via divider on 5 V boards)
      MISO/SO  D12
      MOSI/SI  D11   (via divider on 5 V boards)
      CSN      D10   (via divider on 5 V boards)
      GDO0     D2    (via divider on 5 V boards; needed on target boards)

  Frequency plan: sync 869.850 MHz, targets 869.730 / 869.780 / 869.920 /
  869.970 MHz (sync -120 / -70 / +70 / +120 kHz). SYNC_SHAPED ramps the sync's OOK edges
  (cleaner spectrum, -10 dBm) - see the ESP32 sketch for details.

  Status LED: the built-in LED on D13 (active HIGH), on for 100 ms every
  second at 50 % brightness, only while the CC1101 answers on SPI and is in
  TX. It stays dark if the module is missing, not responding or out of TX. D13 is also the SPI clock and has no hardware
  PWM, so SPI is switched off between the short status checks and the LED
  is dimmed in software. The CC1101 ignores the clock line while CSN is high.
  To use an LED on a PWM pin instead (3, 5, 6, 9), change PIN_LED.
*/

#include <Arduino.h>
#include <SPI.h>

// ----------------------------------------------------------------- settings
#define ROLE_SYNC      0              // 1 = sync transmitter, 0 = target (CW)
#define TX_FREQ_HZ     869920000UL    // carrier frequency, Hz
#define TX_POWER_DBM   0              // -30, -20, -15, -10, 0, 5, 7 or 10
#define SYNC_BAUD      10000UL        // PN9 bit rate of the sync
#define SYNC_SHAPED    1              // sync only: ramped OOK edges at -10 dBm
#define XTAL_HZ        26000000UL     // CC1101 module crystal

#define PIN_CS     10
#define PIN_MISO   12
#define PIN_GDO0   2

#define PIN_LED          13
#define LED_ACTIVE_LOW   0            // built-in LED lights when the pin is HIGH
#define LED_ON_MS        100
#define LED_PERIOD_MS    1000
#define LED_BRIGHTNESS   50           // percent while on
#define LED_SOFT_PWM_US  1000         // software PWM period (1 kHz)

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

// 1 MHz keeps the edges clean through resistor dividers.
static const SPISettings spiSettings(1000000, MSBFIRST, SPI_MODE0);

static const bool LED_SHARES_SPI = (PIN_LED == SCK || PIN_LED == MOSI || PIN_LED == MISO);
static bool spiOn = false;

// --------------------------------------------------------------- SPI access
static void spiBegin() {
  if (!spiOn) { SPI.begin(); spiOn = true; }
}

static void spiEnd() {           // frees D13 for the LED
  if (spiOn && LED_SHARES_SPI) { SPI.end(); spiOn = false; }
}

static bool waitMisoLow() {      // CC1101 pulls SO low when ready
  uint32_t t0 = micros();
  while (digitalRead(PIN_MISO)) {
    if (micros() - t0 > 20000UL) return false;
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

static bool chipResponds() {     // a missing module never pulls SO low
  SPI.beginTransaction(spiSettings);
  digitalWrite(PIN_CS, LOW);
  bool ok = waitMisoLow();
  digitalWrite(PIN_CS, HIGH);
  SPI.endTransaction();
  return ok;
}

static bool radioAlive() {       // call with SPI on
  if (!chipResponds()) return false;
  uint8_t v = readStatus(VERSION);
  if (v == 0x00 || v == 0xFF) return false;
  return marcState() == MARC_TX;
}

static bool resetChip() {        // manual power-on reset, datasheet 19.1.2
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

static void printHex(uint8_t v) {
  Serial.print(F("0x"));
  if (v < 0x10) Serial.print('0');
  Serial.print(v, HEX);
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

static const uint8_t *rampTable(uint32_t hz) {
  return hz < 348000001UL ? RAMP_315 : hz < 464000001UL ? RAMP_433 :
         hz < 900000000UL ? RAMP_868 : RAMP_915;
}

static bool bandOk(uint32_t hz) {
  return (hz >= 300000000UL && hz <= 348000000UL) ||
         (hz >= 387000000UL && hz <= 464000000UL) ||
         (hz >= 779000000UL && hz <= 928000000UL);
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
    uint64_t num = (uint64_t)baud << 28;
    int32_t m = (int32_t)((num + den / 2) / den) - 256;
    if (m < 256) {
      if (m < 0) m = 0;
      writeReg(MDMCFG4, 0x80 | e);
      writeReg(MDMCFG3, (uint8_t)m);
      return (256.0f + m) * (float)((uint64_t)XTAL_HZ << e) / 268435456.0f;
    }
  }
  return 0;
}

static bool startTransmitter() {
  if (!bandOk(TX_FREQ_HZ)) {
    Serial.println(F("TX_FREQ_HZ is outside the CC1101 bands"));
    return false;
  }
  spiBegin();
  if (!resetChip()) {
    Serial.println(F("CC1101 did not respond (MISO never went low). Check wiring/power."));
    spiEnd();
    return false;
  }
  uint8_t part = readStatus(PARTNUM), ver = readStatus(VERSION);
  Serial.print(F("CC1101 PARTNUM="));
  printHex(part);
  Serial.print(F(" VERSION="));
  printHex(ver);
  Serial.println();
  if (ver == 0x00 || ver == 0xFF) {
    Serial.println(F("Unexpected VERSION - SPI wiring problem?"));
    spiEnd();
    return false;
  }

  if (!ROLE_SYNC) pinMode(PIN_GDO0, INPUT);   // don't fight GDO0 while idle

  writeReg(IOCFG2, 0x2E);
  writeReg(IOCFG0, ROLE_SYNC ? 0x2E : 0x0D);
  writeReg(FIFOTHR, 0x47);
  writeReg(PKTCTRL1, 0x00);
  writeReg(PKTCTRL0, ROLE_SYNC ? 0x22 : 0x32);
  writeReg(CHANNR, 0x00);
  writeReg(FSCTRL1, 0x06);
  writeReg(FSCTRL0, 0x00);
  uint32_t f = setFrequency(TX_FREQ_HZ);
  float r = setDataRate(SYNC_BAUD);
  writeReg(MDMCFG2, 0x30);
  writeReg(MDMCFG1, 0x02);
  writeReg(MDMCFG0, 0xF8);
  writeReg(MCSM1, 0x30);
  writeReg(MCSM0, 0x18);
  writeReg(FREND1, 0x56);
  const bool shaped = ROLE_SYNC && SYNC_SHAPED;
  writeReg(FREND0, shaped ? 0x14 : 0x11);      // shaped: ramp through PATABLE[0..4]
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
  uint8_t s = marcState();
  spiEnd();
  if (s != MARC_TX) {
    Serial.print(F("Failed to enter TX, MARCSTATE="));
    printHex(s);
    Serial.println();
    return false;
  }
  if (!ROLE_SYNC) {                            // carrier on
    pinMode(PIN_GDO0, OUTPUT);
    digitalWrite(PIN_GDO0, HIGH);
  }

  Serial.print(ROLE_SYNC ? F("SYNC (PN9 OOK)") : F("TARGET (CW)"));
  Serial.print(F(" transmitting at "));
  Serial.print(f / 1000UL);
  if (shaped) {
    Serial.print(F(" kHz, shaped, -10 dBm"));
  } else {
    Serial.print(F(" kHz, PA="));
    printHex(pa[1]);
    Serial.print(F(" ("));
    Serial.print(TX_POWER_DBM);
    Serial.print(F(" dBm)"));
  }
  if (ROLE_SYNC) {
    Serial.print(F(", "));
    Serial.print(r, 1);
    Serial.print(F(" baud (python: --sync-baud "));
    Serial.print(r, 1);
    Serial.print(')');
  }
  Serial.println();
  return true;
}

// --------------------------------------------------------------- status LED
static void ledWrite(bool lit) {
  digitalWrite(PIN_LED, (lit != (bool)LED_ACTIVE_LOW) ? HIGH : LOW);
}

static bool radioOk = false;     // CC1101 answering and in TX

static void ledUpdate() {
  if (spiOn && LED_SHARES_SPI) return;          // pin busy with SPI
  bool window = radioOk && (millis() % LED_PERIOD_MS) < LED_ON_MS;
  if (!window) {
    ledWrite(false);
    return;
  }
  if (!LED_SHARES_SPI && digitalPinHasPWM(PIN_LED)) {
    uint8_t lit = (uint16_t)255 * LED_BRIGHTNESS / 100;
    analogWrite(PIN_LED, LED_ACTIVE_LOW ? 255 - lit : lit);
    return;
  }
  // Software PWM: lit for LED_BRIGHTNESS % of every LED_SOFT_PWM_US.
  uint32_t phase = micros() % LED_SOFT_PWM_US;
  ledWrite(phase < (uint32_t)LED_SOFT_PWM_US * LED_BRIGHTNESS / 100);
}

// ---------------------------------------------------------------- main
void setup() {
  Serial.begin(115200);
  pinMode(PIN_CS, OUTPUT);
  digitalWrite(PIN_CS, HIGH);
  pinMode(PIN_LED, OUTPUT);
  ledWrite(false);
  if (startTransmitter()) {
    spiBegin();
    radioOk = radioAlive();
    spiEnd();
  }
  pinMode(PIN_LED, OUTPUT);
  ledWrite(false);
}

void loop() {
  ledUpdate();
  static uint32_t lastCheck = 0, lastRestart = 0;
  // Check the radio in the LED's off time (D13 is also the SPI clock),
  // just before the next blink, so a failure stops the very next blink.
  uint16_t phase = millis() % LED_PERIOD_MS;
  if (millis() - lastCheck >= 500 && phase > LED_ON_MS + 50) {
    lastCheck = millis();
    spiBegin();
    bool ok = radioAlive();
    spiEnd();
    if (!ok && radioOk) Serial.println(F("Radio stopped transmitting - restarting"));
    if (!ok && millis() - lastRestart >= 2000) {   // retry at most every 2 s
      lastRestart = millis();
      if (startTransmitter()) {
        spiBegin();
        ok = radioAlive();
        spiEnd();
      }
    }
    radioOk = ok;
    pinMode(PIN_LED, OUTPUT);
    ledWrite(false);
  }
}
