#pragma once

// Drop-in backend sender for the existing ESP32-S3 + quirc sketch.
// Requires the Arduino-ESP32 core (WiFiClientSecure, HTTPClient, FreeRTOS).
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>

#ifndef QR_BACKEND_URL
#define QR_BACKEND_URL "https://YOUR-BACKEND-HOST/api/iot/qr/validate"
#endif
#ifndef QR_DEVICE_KEY
#define QR_DEVICE_KEY "SET_THIS_TO_IOT_DEVICE_KEY"
#endif

static QueueHandle_t qrBackendQueue = nullptr;
static constexpr size_t QR_BACKEND_TOKEN_MAX = 512;

struct QrBackendJob {
  char token[QR_BACKEND_TOKEN_MAX];
};

static void qrBackendTask(void *) {
  QrBackendJob job;
  for (;;) {
    if (xQueueReceive(qrBackendQueue, &job, portMAX_DELAY) != pdTRUE) continue;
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
    if (code == 200) Serial.println("[CHECK-IN] QR hợp lệ, backend đã ghi nhận");
    else if (code > 0) Serial.println("[CHECK-IN] QR bị từ chối hoặc yêu cầu thất bại");
    else Serial.printf("[BACKEND] Lỗi kết nối: %s\n", HTTPClient::errorToString(code).c_str());
  }
}

static bool beginQrBackend() {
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
