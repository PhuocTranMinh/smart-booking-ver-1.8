#pragma once
#include "driver/gpio.h"

// Use GPIOs exposed and unused on your exact ESP32-S3-CAM board.
#ifndef QR_AUX_LED_PIN
#define QR_AUX_LED_PIN 41
#endif
#ifndef QR_FAN_RELAY_PIN
#define QR_FAN_RELAY_PIN 42
#endif
#ifndef QR_RELAY_DRIVER_PIN
#define QR_RELAY_DRIVER_PIN 47
#endif
#ifndef QR_RELAY_ON_LEVEL
// Many relay modules are active-low. Set this to HIGH for an active-high module.
#define QR_RELAY_ON_LEVEL LOW
#endif
#ifndef QR_FAN_RELAY_ON_LEVEL
// Most 5 V relay modules use a low-level trigger. Change to HIGH if needed.
#define QR_FAN_RELAY_ON_LEVEL LOW
#endif

static constexpr uint8_t QR_PERMISSION_LED = 1 << 0;
static constexpr uint8_t QR_PERMISSION_FAN = 1 << 1;
static constexpr uint8_t QR_PERMISSION_RELAY = 1 << 2;

static constexpr uint8_t qrRelayOffLevel = QR_RELAY_ON_LEVEL == HIGH ? LOW : HIGH;
static constexpr uint8_t qrFanRelayOffLevel = QR_FAN_RELAY_ON_LEVEL == HIGH ? LOW : HIGH;

static void beginQrOutputs() {
  gpio_set_level((gpio_num_t)QR_FAN_RELAY_PIN, qrFanRelayOffLevel);
  gpio_set_level((gpio_num_t)QR_RELAY_DRIVER_PIN, qrRelayOffLevel);
  pinMode(QR_AUX_LED_PIN, OUTPUT);
  pinMode(QR_FAN_RELAY_PIN, OUTPUT);
  pinMode(QR_RELAY_DRIVER_PIN, OUTPUT);
  digitalWrite(QR_AUX_LED_PIN, LOW);
  digitalWrite(QR_FAN_RELAY_PIN, qrFanRelayOffLevel);
  digitalWrite(QR_RELAY_DRIVER_PIN, qrRelayOffLevel);
}

// Apply the permissions returned by the backend: permitted devices turn on,
// and every device absent from this booking stays off.
static void applyQrWebState(uint8_t mask) {
  digitalWrite(QR_AUX_LED_PIN, (mask & QR_PERMISSION_LED) ? HIGH : LOW);
  digitalWrite(QR_FAN_RELAY_PIN, (mask & QR_PERMISSION_FAN) ? QR_FAN_RELAY_ON_LEVEL : qrFanRelayOffLevel);
  digitalWrite(QR_RELAY_DRIVER_PIN, (mask & QR_PERMISSION_RELAY) ? QR_RELAY_ON_LEVEL : qrRelayOffLevel);
}
