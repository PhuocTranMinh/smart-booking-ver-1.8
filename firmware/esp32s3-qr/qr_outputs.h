#pragma once

// Use GPIOs exposed and unused on your exact ESP32-S3-CAM board.
#ifndef QR_AUX_LED_PIN
#define QR_AUX_LED_PIN 41
#endif
#ifndef QR_FAN_DRIVER_PIN
#define QR_FAN_DRIVER_PIN 42
#endif
#ifndef QR_RELAY_DRIVER_PIN
#define QR_RELAY_DRIVER_PIN 47
#endif
#ifndef QR_RELAY_ON_LEVEL
// Many relay modules are active-low. Set this to HIGH for an active-high module.
#define QR_RELAY_ON_LEVEL LOW
#endif

static constexpr uint8_t QR_PERMISSION_LED = 1 << 0;
static constexpr uint8_t QR_PERMISSION_FAN = 1 << 1;
static constexpr uint8_t QR_PERMISSION_RELAY = 1 << 2;

static constexpr uint8_t qrRelayOffLevel = QR_RELAY_ON_LEVEL == HIGH ? LOW : HIGH;

static void beginQrOutputs() {
  pinMode(QR_AUX_LED_PIN, OUTPUT);
  pinMode(QR_FAN_DRIVER_PIN, OUTPUT);
  pinMode(QR_RELAY_DRIVER_PIN, OUTPUT);
  digitalWrite(QR_AUX_LED_PIN, LOW);
  digitalWrite(QR_FAN_DRIVER_PIN, LOW);
  digitalWrite(QR_RELAY_DRIVER_PIN, qrRelayOffLevel);
}

// Apply the permissions returned by the backend: permitted devices turn on,
// and every device absent from this booking stays off.
static void applyQrDeviceMask(uint8_t mask) {
  digitalWrite(QR_AUX_LED_PIN, (mask & QR_PERMISSION_LED) ? HIGH : LOW);
  digitalWrite(QR_FAN_DRIVER_PIN, (mask & QR_PERMISSION_FAN) ? HIGH : LOW);
  digitalWrite(QR_RELAY_DRIVER_PIN, (mask & QR_PERMISSION_RELAY) ? QR_RELAY_ON_LEVEL : qrRelayOffLevel);
}
