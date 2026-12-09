#pragma once

#include <Arduino.h>

#ifndef QR_PIR_PIN
#define QR_PIR_PIN 21
#endif
#ifndef QR_PIR_ACTIVE_LEVEL
#define QR_PIR_ACTIVE_LEVEL HIGH
#endif
#ifndef QR_PIR_HOLD_MS
#define QR_PIR_HOLD_MS 600000UL // Keep presence for 10 minutes after the last motion.
#endif

static portMUX_TYPE qrPirMux = portMUX_INITIALIZER_UNLOCKED;
static uint32_t qrPirLastMotionAt = 0;
static bool qrPirHasSeenMotion = false;
static bool qrPirPresent = false;

static void beginQrPresenceSensor() {
  pinMode(QR_PIR_PIN, INPUT);
  qrPirLastMotionAt = millis();
  qrPirHasSeenMotion = false;
  qrPirPresent = false;
}

// Returns true only when the held presence estimate changes.
static bool pollQrPresenceSensor() {
  const uint32_t nowMs = millis();
  if (digitalRead(QR_PIR_PIN) == QR_PIR_ACTIVE_LEVEL) {
    portENTER_CRITICAL(&qrPirMux);
    qrPirLastMotionAt = nowMs;
    qrPirHasSeenMotion = true;
    portEXIT_CRITICAL(&qrPirMux);
  }

  portENTER_CRITICAL(&qrPirMux);
  const bool nextPresent = qrPirHasSeenMotion && (uint32_t)(nowMs - qrPirLastMotionAt) < QR_PIR_HOLD_MS;
  const bool changed = nextPresent != qrPirPresent;
  qrPirPresent = nextPresent;
  portEXIT_CRITICAL(&qrPirMux);
  return changed;
}

static bool isQrPresenceDetected() {
  portENTER_CRITICAL(&qrPirMux);
  const bool present = qrPirPresent;
  portEXIT_CRITICAL(&qrPirMux);
  return present;
}
