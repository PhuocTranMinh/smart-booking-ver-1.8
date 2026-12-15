#pragma once

#include <Arduino.h>
#include <Wire.h>


#ifndef QR_LCD_SDA_PIN
#define QR_LCD_SDA_PIN 38
#endif
#ifndef QR_LCD_SCL_PIN
#define QR_LCD_SCL_PIN 39
#endif
#ifndef QR_LCD_I2C_ADDR
#define QR_LCD_I2C_ADDR 0x27
#endif
#ifndef QR_BUZZER_PIN
#define QR_BUZZER_PIN 48
#endif
#ifndef QR_BUZZER_ON_LEVEL
#define QR_BUZZER_ON_LEVEL HIGH
#endif

// Common PCF8574 backpack mapping: P0=RS, P1=RW, P2=EN, P3=backlight,
// P4..P7=D4..D7. If the LCD backpack differs, use a compatible mapping.
static constexpr uint8_t QR_LCD_RS = 0x01;
static constexpr uint8_t QR_LCD_EN = 0x04;
static constexpr uint8_t QR_LCD_BACKLIGHT = 0x08;
static uint8_t qrLcdAddress = QR_LCD_I2C_ADDR;
static SemaphoreHandle_t qrLcdMutex = nullptr;
static char qrLcdCachedLines[2][17] = {{0}, {0}};
static char qrLcdRoomName[65] = "SMART ROOM";
static size_t qrLcdRoomOffset = 0;
static uint32_t qrLcdRoomScrollAt = 0;
static uint32_t qrLcdStatusUntil = 0;
static bool qrLcdStatusSticky = false;

static portMUX_TYPE qrEndTimerMux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t qrEndDeadlineMs = 0;
static uint32_t qrEndAlarmStartedMs = 0;
static bool qrEndTimerArmed = false;
static bool qrEndAlarmRunning = false;
static bool qrEndAlarmDone = false;

static void qrLcdExpanderWrite(uint8_t value) {
  Wire.beginTransmission(qrLcdAddress);
  Wire.write(value | QR_LCD_BACKLIGHT);
  Wire.endTransmission();
}

static void qrLcdWriteNibble(uint8_t nibble, bool dataMode) {
  uint8_t value = (nibble & 0xF0) | QR_LCD_BACKLIGHT | (dataMode ? QR_LCD_RS : 0);
  qrLcdExpanderWrite(value | QR_LCD_EN);
  delayMicroseconds(1);
  qrLcdExpanderWrite(value & ~QR_LCD_EN);
  delayMicroseconds(50);
}

static void qrLcdSend(uint8_t value, bool dataMode) {
  qrLcdWriteNibble(value & 0xF0, dataMode);
  qrLcdWriteNibble((value << 4) & 0xF0, dataMode);
}

static void qrLcdSetCursor(uint8_t column, uint8_t row) {
  static const uint8_t rowOffsets[] = {0x00, 0x40};
  qrLcdSend(0x80 | (rowOffsets[row & 1] + (column & 0x0F)), false);
}

static void qrLcdWriteLineLocked(uint8_t row, const char *text) {
  char line[17];
  memset(line, ' ', 16);
  line[16] = '\0';
  if (text) {
    for (uint8_t i = 0; i < 16 && text[i]; i++) {
      unsigned char ch = (unsigned char)text[i];
      // HD44780 ROM fonts do not render UTF-8; use plain ASCII fallbacks.
      line[i] = (ch >= 32 && ch <= 126) ? (char)ch : ' ';
    }
  }
  if (strncmp(qrLcdCachedLines[row], line, 16) == 0) return;
  qrLcdSetCursor(0, row);
  for (uint8_t i = 0; i < 16; i++) qrLcdSend((uint8_t)line[i], true);
  memcpy(qrLcdCachedLines[row], line, sizeof(line));
}

static void beginQrDisplay() {
  qrLcdMutex = xSemaphoreCreateMutex();
  pinMode(QR_BUZZER_PIN, OUTPUT);
  digitalWrite(QR_BUZZER_PIN, QR_BUZZER_ON_LEVEL == HIGH ? LOW : HIGH);
  Wire.begin(QR_LCD_SDA_PIN, QR_LCD_SCL_PIN);
  Wire.setClock(100000);
  delay(50);
  bool backpackFound = false;
  for (uint8_t address = 0x20; address <= 0x27; address++) {
    Wire.beginTransmission(address);
    if (Wire.endTransmission() == 0) { qrLcdAddress = address; backpackFound = true; break; }
  }
  if (!backpackFound) {
    for (uint8_t address = 0x38; address <= 0x3F; address++) {
      Wire.beginTransmission(address);
      if (Wire.endTransmission() == 0) { qrLcdAddress = address; backpackFound = true; break; }
    }
  }
  Serial.printf("[LCD] I2C %s, dia chi=0x%02X (SDA=%d, SCL=%d)\n",
                backpackFound ? "tim thay backpack" : "khong tim thay backpack",
                qrLcdAddress, QR_LCD_SDA_PIN, QR_LCD_SCL_PIN);
  qrLcdWriteNibble(0x30, false); delay(5);
  qrLcdWriteNibble(0x30, false); delayMicroseconds(150);
  qrLcdWriteNibble(0x30, false); delayMicroseconds(150);
  qrLcdWriteNibble(0x20, false);
  qrLcdSend(0x28, false); // 4-bit, 2 lines, 5x8 font
  qrLcdSend(0x0C, false); // display on, cursor off
  qrLcdSend(0x06, false); // move cursor right
  qrLcdSend(0x01, false); delay(2);
  memset(qrLcdCachedLines, 0, sizeof(qrLcdCachedLines));
  if (!qrLcdMutex) return;
  xSemaphoreTake(qrLcdMutex, portMAX_DELAY);
  qrLcdWriteLineLocked(0, "SMART ROOM");
  qrLcdWriteLineLocked(1, "KHOI DONG...");
  xSemaphoreGive(qrLcdMutex);
}

static void setQrLcdRoom(const char *asciiName) {
  if (!qrLcdMutex) return;
  xSemaphoreTake(qrLcdMutex, portMAX_DELAY);
  size_t out = 0;
  if (asciiName) {
    for (size_t i = 0; asciiName[i] && out < sizeof(qrLcdRoomName) - 1; i++) {
      const unsigned char ch = (unsigned char)asciiName[i];
      if (ch >= 32 && ch <= 126) qrLcdRoomName[out++] = (char)ch;
      else if ((ch & 0xC0) != 0x80) qrLcdRoomName[out++] = ' ';
    }
  }
  qrLcdRoomName[out] = '\0';
  if (out == 0) strcpy(qrLcdRoomName, "PHONG");
  qrLcdRoomOffset = 0;
  qrLcdRoomScrollAt = millis();
  char line[17] = {0};
  strncpy(line, qrLcdRoomName, 16);
  qrLcdWriteLineLocked(0, line);
  xSemaphoreGive(qrLcdMutex);
}

static void pollQrLcdRoomScroll() {
  if (!qrLcdMutex) return;
  xSemaphoreTake(qrLcdMutex, portMAX_DELAY);
  const size_t length = strlen(qrLcdRoomName);
  if (length > 16 && millis() - qrLcdRoomScrollAt >= 550) {
    qrLcdRoomScrollAt = millis();
    qrLcdRoomOffset = (qrLcdRoomOffset + 1) % (length + 3);
    char line[17];
    for (size_t i = 0; i < 16; i++) {
      const size_t pos = qrLcdRoomOffset + i;
      line[i] = pos < length ? qrLcdRoomName[pos] : ' ';
    }
    line[16] = '\0';
    qrLcdWriteLineLocked(0, line);
  }
  xSemaphoreGive(qrLcdMutex);
}

static void setQrLcdStatus(const char *status, uint32_t holdMs = 6000) {
  if (!qrLcdMutex) return;
  xSemaphoreTake(qrLcdMutex, portMAX_DELAY);
  qrLcdWriteLineLocked(1, status);
  qrLcdStatusSticky = holdMs == 0 && strcmp(status, "CHO QUET QR") != 0;
  qrLcdStatusUntil = millis() + holdMs;
  xSemaphoreGive(qrLcdMutex);
}

static void pollQrLcdStatus(bool present) {
  if (!qrLcdMutex) return;
  xSemaphoreTake(qrLcdMutex, portMAX_DELAY);
  if (!qrLcdStatusSticky && (int32_t)(millis() - qrLcdStatusUntil) >= 0) {
    qrLcdWriteLineLocked(1, present ? "DANG CO NGUOI" : "CHO QUET QR");
  }
  xSemaphoreGive(qrLcdMutex);
}

static void setQrEndCountdown(uint32_t secondsRemaining) {
  portENTER_CRITICAL(&qrEndTimerMux);
  qrEndDeadlineMs = millis() + secondsRemaining * 1000UL;
  qrEndTimerArmed = true;
  qrEndAlarmRunning = false;
  qrEndAlarmDone = false;
  portEXIT_CRITICAL(&qrEndTimerMux);
}

static void clearQrEndCountdown() {
  portENTER_CRITICAL(&qrEndTimerMux);
  qrEndTimerArmed = false;
  qrEndAlarmRunning = false;
  qrEndAlarmDone = false;
  portEXIT_CRITICAL(&qrEndTimerMux);
  digitalWrite(QR_BUZZER_PIN, QR_BUZZER_ON_LEVEL == HIGH ? LOW : HIGH);
}

static void pollQrEndBuzzer() {
  const uint32_t current = millis();
  bool alarmStartedNow = false;
  bool shouldBuzz = false;
  portENTER_CRITICAL(&qrEndTimerMux);
  if (qrEndTimerArmed && (int32_t)(current - qrEndDeadlineMs) >= 0) {
    qrEndTimerArmed = false;
    qrEndAlarmRunning = true;
    qrEndAlarmDone = true;
    qrEndAlarmStartedMs = current;
    alarmStartedNow = true;
  }
  if (qrEndAlarmRunning) {
    const uint32_t elapsed = current - qrEndAlarmStartedMs;
    if (elapsed >= 1500) qrEndAlarmRunning = false;
    else shouldBuzz = ((elapsed / 250) % 2) == 0; // Three short beeps.
  }
  portEXIT_CRITICAL(&qrEndTimerMux);

  digitalWrite(QR_BUZZER_PIN, shouldBuzz ? QR_BUZZER_ON_LEVEL : (QR_BUZZER_ON_LEVEL == HIGH ? LOW : HIGH));
  if (alarmStartedNow) Serial.println("[BUZZER] HET GIO - GPIO48"); // The buzzer signals the end time; LCD remains focused on room/QR status.
}
