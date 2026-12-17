#pragma once

#include <Arduino.h>
#include <esp_timer.h>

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
static int64_t qrPirLastSampleUs = 0;

static void beginQrPresenceSensor() {
  pinMode(QR_PIR_PIN, INPUT);
  qrPirLastMotionAt = millis();
  qrPirHasSeenMotion = false;
  qrPirPresent = false;
}

// Returns true only when the held presence estimate changes.
static bool pollQrPresenceSensor() {
  const uint32_t nowMs = millis();
  const int raw = digitalRead(QR_PIR_PIN);
  const bool motion = raw == QR_PIR_ACTIVE_LEVEL;
  if (motion) {
    const int64_t sampleUs = esp_timer_get_time();
    portENTER_CRITICAL(&qrPirMux);
    qrPirLastSampleUs = sampleUs;
    qrPirLastMotionAt = nowMs;
    qrPirHasSeenMotion = true;
    portEXIT_CRITICAL(&qrPirMux);
  }

  portENTER_CRITICAL(&qrPirMux);
  const bool nextPresent = qrPirHasSeenMotion && (uint32_t)(nowMs - qrPirLastMotionAt) < QR_PIR_HOLD_MS;
  const bool changed = nextPresent != qrPirPresent;
  qrPirPresent = nextPresent;
  portEXIT_CRITICAL(&qrPirMux);

  static int previousRaw = -1;
  static unsigned long triggers = 0;
  static uint32_t lastLogAt = 0;
  if (previousRaw >= 0 && raw != previousRaw && motion) ++triggers;
  if (raw != previousRaw || changed || nowMs - lastLogAt >= 5000) {
    Serial.printf("[PIR] GPIO=%d raw=%d motion=%d triggers=%lu presence=%d\n",
                  QR_PIR_PIN, raw, (int)motion, triggers, (int)nextPresent);
    lastLogAt = nowMs;
  }
  previousRaw = raw;
  return changed;
}

static bool isQrPresenceDetected() {
  portENTER_CRITICAL(&qrPirMux);
  const bool present = qrPirPresent;
  portEXIT_CRITICAL(&qrPirMux);
  return present;
}

static bool hasQrMotionSince(int64_t startUs) {
  portENTER_CRITICAL(&qrPirMux);
  const bool present = qrPirPresent && qrPirLastSampleUs >= startUs;
  portEXIT_CRITICAL(&qrPirMux);
  return present;
}
