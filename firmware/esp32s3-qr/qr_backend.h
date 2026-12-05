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
static SemaphoreHandle_t qrAuthMutex = nullptr;
static constexpr size_t QR_BACKEND_TOKEN_MAX = 512;
static char activeQrToken[QR_BACKEND_TOKEN_MAX] = {0};

struct QrBackendJob {
  char token[QR_BACKEND_TOKEN_MAX];
};

static uint8_t readMaskField(const String &json, const char *fieldName) {
  String fieldTag = String("\"") + fieldName + "\"";
  const int field = json.indexOf(fieldTag);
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

static String qrRoomStateUrl() {
  String validateUrl = QR_BACKEND_URL;
  const int apiPath = validateUrl.indexOf("/api/");
  if (apiPath < 0) return "";
  return validateUrl.substring(0, apiPath) + "/api/iot/room-state";
}

static void clearQrAuthorization() {
  if (!qrAuthMutex) return;
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  activeQrToken[0] = '\0';
  applyQrWebState(0);
  xSemaphoreGive(qrAuthMutex);
}

static void grantQrAuthorization(const char *token) {
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  strncpy(activeQrToken, token, sizeof(activeQrToken) - 1);
  activeQrToken[sizeof(activeQrToken) - 1] = '\0';
  applyQrWebState(0); // QR grants access; the web page chooses the on/off state.
  xSemaphoreGive(qrAuthMutex);
}

static bool copyActiveQrToken(char *out, size_t outSize) {
  if (!qrAuthMutex || !out || outSize == 0) return false;
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  bool present = activeQrToken[0] != '\0';
  if (present) {
    strncpy(out, activeQrToken, outSize - 1);
    out[outSize - 1] = '\0';
  }
  xSemaphoreGive(qrAuthMutex);
  return present;
}

static void applyWebStateIfTokenMatches(const char *token, uint8_t controlMask, uint8_t stateMask) {
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  if (strcmp(activeQrToken, token) == 0) {
    applyQrWebState(stateMask & controlMask & 0x07);
  }
  xSemaphoreGive(qrAuthMutex);
}

static void stopQrOutputsIfTokenMatches(const char *token) {
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  if (strcmp(activeQrToken, token) == 0) applyQrWebState(0);
  xSemaphoreGive(qrAuthMutex);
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
    clearQrAuthorization();
    setQrResultLeds(false); // Red until the backend confirms this QR.
    if (WiFi.status() != WL_CONNECTED) {
      lastAcceptedToken[0] = '\0';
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
      lastAcceptedToken[0] = '\0';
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
      const uint8_t permissions = readMaskField(response, "control_mask");
      grantQrAuthorization(job.token);
      setQrResultLeds(true);
      Serial.printf("[CHECK-IN] QR hợp lệ; web được điều khiển mask=%u\n", permissions);
      if (!permissions) Serial.println("[CHECK-IN] Booking không có tiện ích điều khiển");
    } else {
      lastAcceptedToken[0] = '\0';
      if (code > 0) Serial.println("[CHECK-IN] QR bị từ chối hoặc yêu cầu thất bại");
      else Serial.printf("[BACKEND] Lỗi kết nối: %s\n", HTTPClient::errorToString(code).c_str());
    }
  }
}

static void qrRoomStateTask(void *) {
  char token[QR_BACKEND_TOKEN_MAX];
  uint32_t lastGoodPoll = millis();
  for (;;) {
    vTaskDelay(pdMS_TO_TICKS(5000));
    if (!copyActiveQrToken(token, sizeof(token))) {
      lastGoodPoll = millis();
      continue;
    }
    if (WiFi.status() != WL_CONNECTED) {
      if (millis() - lastGoodPoll > 15000) stopQrOutputsIfTokenMatches(token);
      continue;
    }

    WiFiClientSecure tls;
    tls.setInsecure();
    HTTPClient http;
    http.setTimeout(8000);
    const String stateUrl = qrRoomStateUrl();
    if (stateUrl.length() == 0 || !http.begin(tls, stateUrl)) {
      if (millis() - lastGoodPoll > 15000) stopQrOutputsIfTokenMatches(token);
      continue;
    }
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Device-Key", QR_DEVICE_KEY);
    String body = String("{\"token\":\"") + token + "\"}";
    int code = http.POST(body);
    String response = http.getString();
    http.end();
    if (code == 200) {
      const uint8_t permissions = readMaskField(response, "control_mask");
      const uint8_t state = readMaskField(response, "state_mask");
      applyWebStateIfTokenMatches(token, permissions, state);
      lastGoodPoll = millis();
    } else if (code == 401 || code == 403 || code == 404 || code == 409) {
      xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
      if (strcmp(activeQrToken, token) == 0) {
        activeQrToken[0] = '\0';
        applyQrWebState(0);
      }
      xSemaphoreGive(qrAuthMutex);
      lastGoodPoll = millis();
    } else if (millis() - lastGoodPoll > 15000) {
      stopQrOutputsIfTokenMatches(token);
    }
  }
}

static bool beginQrBackend() {
  qrAuthMutex = xSemaphoreCreateMutex();
  if (!qrAuthMutex) return false;
  pinMode(QR_LED_OK_PIN, OUTPUT);
  pinMode(QR_LED_FAIL_PIN, OUTPUT);
  digitalWrite(QR_LED_OK_PIN, LOW);
  digitalWrite(QR_LED_FAIL_PIN, LOW);
  qrBackendQueue = xQueueCreate(3, sizeof(QrBackendJob));
  if (!qrBackendQueue) return false;
  const bool backendTaskStarted = xTaskCreatePinnedToCore(qrBackendTask, "qr-backend", 8192, nullptr, 1, nullptr, 0) == pdPASS;
  const bool stateTaskStarted = xTaskCreatePinnedToCore(qrRoomStateTask, "qr-room-state", 8192, nullptr, 1, nullptr, 0) == pdPASS;
  return backendTaskStarted && stateTaskStarted;
}

// Call from onQrDecoded(); it copies the payload and returns immediately.
static bool enqueueQrForBackend(const char *payload, size_t len) {
  if (!qrBackendQueue || !payload || len == 0 || len >= QR_BACKEND_TOKEN_MAX) return false;
  QrBackendJob job = {};
  memcpy(job.token, payload, len);
  job.token[len] = '\0';
  return xQueueSend(qrBackendQueue, &job, 0) == pdTRUE;
}
