#pragma once

// Drop-in backend sender for the existing ESP32-S3 + quirc sketch.
// Requires the Arduino-ESP32 core (WiFiClientSecure, HTTPClient, FreeRTOS).
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include "qr_outputs.h"

#ifndef QR_BACKEND_URL
#define QR_BACKEND_URL "https://smart-booking-ver-1-8.onrender.com/api/iot/qr/validate"
#endif
#ifndef QR_DEVICE_KEY
#define QR_DEVICE_KEY "Goldenpig23119098_0909333999888"
#endif
#ifndef QR_LED_OK_PIN
#define QR_LED_OK_PIN 1
#endif
#ifndef QR_LED_FAIL_PIN
#define QR_LED_FAIL_PIN 2
#endif

static QueueHandle_t qrBackendQueue = nullptr;
static constexpr size_t QR_BACKEND_TOKEN_MAX = 512;

struct QrBackendJob {
  char token[QR_BACKEND_TOKEN_MAX];
};

static uint8_t readControlMask(const String &json) {
  const int field = json.indexOf("\"control_mask\"");
  if (field < 0) return 0;
  const int colon = json.indexOf(':', field);
  if (colon < 0) return 0;
  const int end = json.indexOf(',', colon + 1);
  const int objectEnd = json.indexOf('}', colon + 1);
  const int valueEnd = end >= 0 && (objectEnd < 0 || end < objectEnd) ? end : objectEnd;
  if (valueEnd < 0) return 0;
  const long mask = json.substring(colon + 1, valueEnd).toInt();
  return mask >= 0 && mask <= 7 ? (uint8_t)mask : 0;
}

static void setQrResultLeds(bool accepted) {
  digitalWrite(QR_LED_OK_PIN, accepted ? HIGH : LOW);
  digitalWrite(QR_LED_FAIL_PIN, accepted ? LOW : HIGH);
}

static void qrBackendTask(void *) {
  QrBackendJob job;
  static char lastAcceptedToken[QR_BACKEND_TOKEN_MAX] = {0};
  for (;;) {
    if (xQueueReceive(qrBackendQueue, &job, portMAX_DELAY) != pdTRUE) continue;
    // The scanner can see one QR for a long time; don't re-check-in a token
    // the backend already accepted (QR check-in tokens are single use).
    if (strcmp(job.token, lastAcceptedToken) == 0) continue;
    applyQrDeviceMask(0);
    setQrResultLeds(false); // Red until the backend confirms this QR.
    if (WiFi.status() != WL_CONNECTED) {
      Serial.println("[BACKEND] WiFi chưa kết nối; bỏ lượt QR này");
      continue;
    }

    WiFiClientSecure tls;
    // Prototype setting: encrypts traffic but does not verify the server
    // certificate. Before public/real deployment, replace with tls.setCACert()
    // and the trusted CA certificate for your backend host.
    tls.setInsecure();
    HTTPClient http;
    http.setTimeout(8000);
    if (!http.begin(tls, QR_BACKEND_URL)) {
      Serial.println("[BACKEND] Không mở được kết nối HTTPS");
      continue;
    }
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Device-Key", QR_DEVICE_KEY);
    // Signed QR tokens use URL-safe characters, so they need no JSON escaping.
    String body = String("{\"token\":\"") + job.token + "\"}";
    int code = http.POST(body);
    String response = http.getString();
    http.end();
    Serial.printf("[BACKEND] HTTP %d: %s\n", code, response.c_str());
    if (code == 200) {
      strncpy(lastAcceptedToken, job.token, sizeof(lastAcceptedToken) - 1);
      lastAcceptedToken[sizeof(lastAcceptedToken) - 1] = '\0';
      const uint8_t permissions = readControlMask(response);
      applyQrDeviceMask(permissions);
      setQrResultLeds(true);
      Serial.printf("[CHECK-IN] QR hợp lệ; bật thiết bị theo booking, mask=%u\n", permissions);
      if (!permissions) Serial.println("[CHECK-IN] Booking không có thiết bị được cấp quyền; tất cả ngõ ra tắt");
    }
    else if (code > 0) Serial.println("[CHECK-IN] QR bị từ chối hoặc yêu cầu thất bại");
    else Serial.printf("[BACKEND] Lỗi kết nối: %s\n", HTTPClient::errorToString(code).c_str());
  }
}

static bool beginQrBackend() {
  pinMode(QR_LED_OK_PIN, OUTPUT);
  pinMode(QR_LED_FAIL_PIN, OUTPUT);
  digitalWrite(QR_LED_OK_PIN, LOW);
  digitalWrite(QR_LED_FAIL_PIN, LOW);
  qrBackendQueue = xQueueCreate(3, sizeof(QrBackendJob));
  if (!qrBackendQueue) return false;
  return xTaskCreatePinnedToCore(qrBackendTask, "qr-backend", 8192, nullptr, 1, nullptr, 0) == pdPASS;
}

// Call from onQrDecoded(); it copies the payload and returns immediately.
static bool enqueueQrForBackend(const char *payload, size_t len) {
  if (!qrBackendQueue || !payload || len == 0 || len >= QR_BACKEND_TOKEN_MAX) return false;
  QrBackendJob job = {};
  memcpy(job.token, payload, len);
  job.token[len] = '\0';
  return xQueueSend(qrBackendQueue, &job, 0) == pdTRUE;
}
