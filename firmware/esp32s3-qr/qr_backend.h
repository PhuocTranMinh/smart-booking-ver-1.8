#pragma once

// Drop-in backend sender for the existing ESP32-S3 + quirc sketch.
// Requires the Arduino-ESP32 core (WiFiClientSecure, HTTPClient, FreeRTOS).
#include <Arduino.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <HTTPClient.h>
#include "qr_outputs.h"
#include "qr_lcd.h"
#include "qr_presence.h"

#ifndef QR_BACKEND_URL
#define QR_BACKEND_URL "https://smart-booking-ver-1-8.onrender.com/api/iot/qr/validate"
#endif
#ifndef QR_DEVICE_KEY
#define QR_DEVICE_KEY "Goldenpig23119098_0909333999888"
#endif
#ifndef QR_ROOM_SELECT_BUTTON_PIN
#define QR_ROOM_SELECT_BUTTON_PIN 14
#endif

static QueueHandle_t qrBackendQueue = nullptr;
static SemaphoreHandle_t qrAuthMutex = nullptr;
static constexpr size_t QR_BACKEND_TOKEN_MAX = 512;
static constexpr uint8_t QR_MAX_ROOMS = 16;
struct QrRoomSession {
  char token[QR_BACKEND_TOKEN_MAX];
  uint8_t permissions, outputs, pending;
  int64_t bookingEndUs, awayUntilUs, selectedSinceUs, lastSyncUs;
  bool needsScan, offline;
};
static QrRoomSession sessions[QR_MAX_ROOMS];
static uint32_t selectionGeneration = 0;
struct QrRoomOption { int id; char name[64]; char lcdName[64]; };
static QrRoomOption qrRoomOptions[QR_MAX_ROOMS];
static uint8_t qrRoomCount = 0;
static uint8_t qrSelectedRoomIndex = 0;
static volatile int qrSelectedRoomId = 0;
static portMUX_TYPE qrRoomSelectionMux = portMUX_INITIALIZER_UNLOCKED;
static bool qrButtonStableHigh = true;
static bool qrButtonLastRawHigh = true;
static uint32_t qrButtonChangedAt = 0;

struct QrBackendJob {
  char token[QR_BACKEND_TOKEN_MAX];
  int selectedRoomId;
  uint32_t generation;
};



static long readNumberField(const String &json, const char *fieldName) {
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
  return mask;
}

static uint8_t readMaskField(const String &json, const char *fieldName) {
  long value = readNumberField(json, fieldName);
  return value >= 0 && value <= 7 ? value : 0;
}

static String qrApiUrl(const char *path) {
  String validateUrl = QR_BACKEND_URL;
  const int apiPath = validateUrl.indexOf("/api/");
  if (apiPath < 0) return "";
  return validateUrl.substring(0, apiPath) + path;
}

static String qrRoomStateUrl() { return qrApiUrl("/api/iot/room-state"); }

static int getSelectedQrRoomId() {
  portENTER_CRITICAL(&qrRoomSelectionMux);
  int roomId = qrSelectedRoomId;
  portEXIT_CRITICAL(&qrRoomSelectionMux);
  return roomId;
}

static void setSelectedQrRoomId(int roomId) {
  portENTER_CRITICAL(&qrRoomSelectionMux);
  qrSelectedRoomId = roomId;
  portEXIT_CRITICAL(&qrRoomSelectionMux);
}

// Convert before copying into the fixed LCD buffer: one UTF-8 letter may use three bytes.
static void foldQrRoomName(String &name) {
  static const char *const groups[] = {
    "àáảãạăằắẳẵặâầấẩẫậ", "èéẻẽẹêềếểễệ", "ìíỉĩị",
    "òóỏõọôồốổỗộơờớởỡợ", "ùúủũụưừứửữự", "ỳýỷỹỵ", "đ",
    "ÀÁẢÃẠĂẰẮẲẴẶÂẦẤẨẪẬ", "ÈÉẺẼẸÊỀẾỂỄỆ", "ÌÍỈĨỊ",
    "ÒÓỎÕỌÔỒỐỔỖỘƠỜỚỞỠỢ", "ÙÚỦŨỤƯỪỨỬỮỰ", "ỲÝỶỸỴ", "Đ",
    "\u0300\u0301\u0303\u0309\u0323\u0302\u0306\u031b"
  };
  const char bases[] = "aeiouydAEIOUYD";
  for (size_t i = 0; i < sizeof(groups) / sizeof(groups[0]); ++i) {
    char replacement[] = {bases[i], 0}; // Last group contains combining marks.
    for (const char *p = groups[i]; *p;) {
      const size_t bytes = (uint8_t)*p < 0xE0 ? 2 : 3;
      char letter[4] = {};
      memcpy(letter, p, bytes);
      name.replace(letter, replacement);
      p += bytes;
    }
  }
}

static bool loadQrRooms() {
  const String roomsUrl = qrApiUrl("/api/iot/rooms");
  if (roomsUrl.length() == 0 || WiFi.status() != WL_CONNECTED) return false;
  WiFiClientSecure tls;
  tls.setInsecure();
  HTTPClient http;
  http.setTimeout(8000);
  if (!http.begin(tls, roomsUrl)) return false;
  http.addHeader("X-Device-Key", QR_DEVICE_KEY);
  const int code = http.GET();
  const String body = code == 200 ? http.getString() : "";
  http.end();
  if (code != 200) {
    Serial.printf("[ROOM] Không tải được danh sách phòng (HTTP %d)\n", code);
    return false;
  }

  qrRoomCount = 0;
  int start = 0;
  while (start < body.length() && qrRoomCount < QR_MAX_ROOMS) {
    int end = body.indexOf('\n', start);
    if (end < 0) end = body.length();
    String line = body.substring(start, end);
    line.trim();
    const int separator = line.indexOf('\t');
    if (separator > 0 && separator < (int)line.length() - 1) {
      const int roomId = line.substring(0, separator).toInt();
      const int asciiSeparator = line.indexOf('\t', separator + 1);
      String roomName = line.substring(separator + 1, asciiSeparator < 0 ? line.length() : asciiSeparator);
      String lcdName = asciiSeparator < 0 ? roomName : line.substring(asciiSeparator + 1);
      roomName.trim();
      lcdName.trim();
      foldQrRoomName(lcdName);
      if (roomId > 0 && roomName.length() > 0) {
        qrRoomOptions[qrRoomCount].id = roomId;
        roomName.toCharArray(qrRoomOptions[qrRoomCount].name, sizeof(qrRoomOptions[qrRoomCount].name));
        lcdName.toCharArray(qrRoomOptions[qrRoomCount].lcdName, sizeof(qrRoomOptions[qrRoomCount].lcdName));
        qrRoomCount++;
      }
    }
    start = end + 1;
  }
  if (qrRoomCount == 0) return false;
  qrSelectedRoomIndex = 0;
  setSelectedQrRoomId(qrRoomOptions[0].id);
  Serial.printf("[ROOM] Đang chọn phòng #%d: %s\n", qrSelectedRoomId, qrRoomOptions[0].name);
  setQrLcdRoom(qrRoomOptions[0].lcdName);
  setQrLcdStatus("CHO QUET QR", 0);
  return true;
}

static void beginQrRoomSelector() {
  pinMode(QR_ROOM_SELECT_BUTTON_PIN, INPUT_PULLUP);
  qrButtonStableHigh = digitalRead(QR_ROOM_SELECT_BUTTON_PIN) == HIGH;
  qrButtonLastRawHigh = qrButtonStableHigh;
  qrButtonChangedAt = millis();
  if (!loadQrRooms()) Serial.println("[ROOM] Không có danh sách; chưa thể xác thực QR theo phòng");
}

static void pollQrRoomSelector() {
  const bool rawHigh = digitalRead(QR_ROOM_SELECT_BUTTON_PIN) == HIGH;
  const uint32_t nowMs = millis();
  if (rawHigh != qrButtonLastRawHigh) {
    qrButtonLastRawHigh = rawHigh;
    qrButtonChangedAt = nowMs;
  }
  if (nowMs - qrButtonChangedAt < 40 || rawHigh == qrButtonStableHigh) return;
  qrButtonStableHigh = rawHigh;
  if (rawHigh || qrRoomCount == 0) return;

  if (qrRoomCount < 2) return;
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  const int64_t nowUs = esp_timer_get_time();
  auto &old = sessions[qrSelectedRoomIndex];
  if (old.token[0] && !old.needsScan)
    old.awayUntilUs = nowUs + (int64_t)QR_PIR_HOLD_MS * 1000;
  qrSelectedRoomIndex = (qrSelectedRoomIndex + 1) % qrRoomCount;
  ++selectionGeneration;
  auto &room = qrRoomOptions[qrSelectedRoomIndex];
  auto &next = sessions[qrSelectedRoomIndex];
  setSelectedQrRoomId(room.id);
  if (next.awayUntilUs && nowUs >= next.awayUntilUs) next.needsScan = true;
  next.awayUntilUs = 0;
  next.selectedSinceUs = nowUs;
  const bool resume = next.token[0] && !next.needsScan && nowUs < next.bookingEndUs;
  applyQrWebState(resume ? next.outputs : 0);
  clearQrEndCountdown();
  if (resume) setQrEndCountdown((next.bookingEndUs - nowUs + 999999) / 1000000);
  setQrLcdRoom(room.lcdName);
  setQrLcdStatus("CHO QUET QR", 0);
  xSemaphoreGive(qrAuthMutex);
  Serial.printf("[ROOM] #%d: %s\n", room.id, room.name);
}

static bool selectedPresenceLocked() {
  auto &s = sessions[qrSelectedRoomIndex];
  return s.token[0] && !s.needsScan && esp_timer_get_time() < s.bookingEndUs
      && hasQrMotionSince(s.selectedSinceUs);
}

static bool showPresenceForSelectedRoom() {
  if (!qrAuthMutex) return false;
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  bool present = selectedPresenceLocked();
  xSemaphoreGive(qrAuthMutex);
  return present;
}

static bool qrJobIsCurrent(const QrBackendJob &job) {
  return job.selectedRoomId == getSelectedQrRoomId() && job.generation == selectionGeneration;
}

static bool grantQrAuthorization(const QrBackendJob &job, uint8_t permissions, uint32_t seconds) {
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  bool current = qrJobIsCurrent(job);
  if (current) {
    auto &s = sessions[qrSelectedRoomIndex];
    s = {};
    strcpy(s.token, job.token);
    s.permissions = permissions;
    s.selectedSinceUs = s.lastSyncUs = esp_timer_get_time();
    s.bookingEndUs = s.selectedSinceUs + (int64_t)seconds * 1000000;
    setQrEndCountdown(seconds);
    applyQrWebState(0);
    setQrLcdStatus("QR HOP LE", 6000);
  }
  xSemaphoreGive(qrAuthMutex);
  return current;
}

static void setQrJobStatus(const QrBackendJob &job, const char *message, uint32_t holdMs = 6000) {
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  if (qrJobIsCurrent(job)) setQrLcdStatus(message, holdMs);
  xSemaphoreGive(qrAuthMutex);
}

static void qrBackendTask(void *) {
  QrBackendJob job;
  for (;;) {
    if (xQueueReceive(qrBackendQueue, &job, portMAX_DELAY) != pdTRUE) continue;
    // The scanner can see one QR for a long time; don't re-check-in a token
    // the backend already accepted (QR check-in tokens are single use).
    xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
    auto &session = sessions[qrSelectedRoomIndex];
    bool skip = !qrJobIsCurrent(job) || session.needsScan || strcmp(session.token, job.token) == 0;
    if (session.needsScan && qrJobIsCurrent(job)) setQrLcdStatus("CHO DONG BO", 2000);
    xSemaphoreGive(qrAuthMutex);
    if (skip) continue;
    if (WiFi.status() != WL_CONNECTED) {
      Serial.println("[BACKEND] WiFi chưa kết nối; bỏ lượt QR này");
      setQrJobStatus(job, "LOI WIFI", 6000);
      continue;
    }
    setQrJobStatus(job, "DANG XAC THUC", 0);

    WiFiClientSecure tls;
    // Prototype setting: encrypts traffic but does not verify the server
    // certificate. Before public/real deployment, replace with tls.setCACert()
    // and the trusted CA certificate for your backend host.
    tls.setInsecure();
    HTTPClient http;
    http.setTimeout(8000);
    if (!http.begin(tls, QR_BACKEND_URL)) {
      Serial.println("[BACKEND] Không mở được kết nối HTTPS");
      setQrJobStatus(job, "LOI HTTPS", 6000);
      continue;
    }
    http.addHeader("Content-Type", "application/json");
    http.addHeader("X-Device-Key", QR_DEVICE_KEY);
    // Signed QR tokens use URL-safe characters, so they need no JSON escaping.
    String body = String("{\"token\":\"") + job.token + "\",\"selected_room_id\":" + String(job.selectedRoomId) + "}";
    int code = http.POST(body);
    String response = http.getString();
    http.end();
    Serial.printf("[BACKEND] HTTP %d: %s\n", code, response.c_str());
    if (code == 200) {
      const uint8_t permissions = readMaskField(response, "control_mask");
      long seconds = readNumberField(response, "seconds_until_end");
      if (seconds <= 0 || seconds > 2147483) {
        setQrJobStatus(job, "LOI GIO BOOKING");
        continue;
      }
      if (!grantQrAuthorization(job, permissions, seconds)) {
        Serial.println("[ROOM] Bỏ kết quả QR cũ vì phòng đã được đổi");
        continue;
      }

      Serial.printf("[CHECK-IN] QR hợp lệ; web được điều khiển mask=%u\n", permissions);
      if (!permissions) Serial.println("[CHECK-IN] Booking không có tiện ích điều khiển");
    } else {
      setQrJobStatus(job, response.indexOf("Chưa tới giờ") >= 0 ? "CHUA TOI GIO" :
                     code == 401 ? "LOI DEVICE KEY" : "QR KHONG HOP LE", 6000);
      if (code > 0) Serial.println("[CHECK-IN] QR bị từ chối hoặc yêu cầu thất bại");
      else Serial.printf("[BACKEND] Lỗi kết nối: %s\n", HTTPClient::errorToString(code).c_str());
    }
  }
}

// Lamp, fan, speaker. Active-low buttons to GND.
static constexpr uint8_t backupButtonPins[] = {40, 1, 2};

static void beginBackupButtons() {
  for (uint8_t pin : backupButtonPins) pinMode(pin, INPUT_PULLUP);
}

static void pollBackupControls() {
  if (!qrAuthMutex) return;
  uint8_t pressed = 0;
  static uint32_t sampled = 0;
  static int previous = -1, stable = -1;
  if (millis() - sampled >= 25) {
    sampled = millis();
    int raw = 0;
    for (unsigned i = 0; i < sizeof(backupButtonPins); ++i) {
      if (digitalRead(backupButtonPins[i]) == HIGH) raw |= 1 << i;
    }
    if (raw == previous && raw != stable) {
      if (stable >= 0) pressed = stable & ~raw;
      stable = raw;
    }
    previous = raw;
  }
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  auto &s = sessions[qrSelectedRoomIndex];
  if (s.token[0]) {
    if (esp_timer_get_time() >= s.bookingEndUs) {
      s = {};
      applyQrWebState(0);
    } else if (pressed && !s.needsScan) {
      uint8_t bits = pressed & s.permissions;
      s.pending |= bits;
      s.outputs ^= bits;
      applyQrWebState(s.outputs);
    }
  }
  xSemaphoreGive(qrAuthMutex);
}

static void reportPirTask(void *) {
  int8_t reported[QR_MAX_ROOMS];
  memset(reported, -1, sizeof(reported));
  uint32_t sentAt[QR_MAX_ROOMS] = {};
  for (;;) {
    for (uint8_t i = 0; i < qrRoomCount && WiFi.status() == WL_CONNECTED; ++i) {
      xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
      bool selected = i == qrSelectedRoomIndex;
      bool present = selected && selectedPresenceLocked();
      bool tracked = selected || sessions[i].token[0] || reported[i] == 1;
      xSemaphoreGive(qrAuthMutex);
      if (!tracked || (reported[i] == present && millis() - sentAt[i] < 30000)) continue;
      WiFiClientSecure tls;
      tls.setInsecure();
      HTTPClient http;
      http.setTimeout(5000);
      if (!http.begin(tls, qrApiUrl("/api/iot/presence"))) continue;
      http.addHeader("X-Device-Key", QR_DEVICE_KEY);
      http.addHeader("Content-Type", "application/json");
      String body = String("{\"room_id\":") + qrRoomOptions[i].id + ",\"occupied\":" + (present ? "true}" : "false}");
      if (http.POST(body) == 200) {
        reported[i] = present;
        sentAt[i] = millis();
      }
      http.end();
    }
    vTaskDelay(pdMS_TO_TICKS(2000));
  }
}

static void syncRoom(uint8_t i) {
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  auto &s = sessions[i];
  const int64_t nowUs = esp_timer_get_time();
  if (!s.token[0] || nowUs >= s.bookingEndUs) {
    if (i != qrSelectedRoomIndex) s = {};
    xSemaphoreGive(qrAuthMutex);
    return;
  }
  if (s.awayUntilUs && nowUs >= s.awayUntilUs) s.needsScan = true;
  QrRoomSession snapshot = s;
  xSemaphoreGive(qrAuthMutex);

  int code = -1;
  String response;
  if (WiFi.status() == WL_CONNECTED) {
    WiFiClientSecure tls;
    tls.setInsecure();
    HTTPClient http;
    http.setTimeout(5000);
    if (http.begin(tls, qrRoomStateUrl())) {
      http.addHeader("Content-Type", "application/json");
      http.addHeader("X-Device-Key", QR_DEVICE_KEY);
      String body = String("{\"token\":\"") + snapshot.token + "\",\"button_mask\":" + String(snapshot.pending)
                  + ",\"button_state\":" + String(snapshot.outputs)
                  + ",\"require_rescan\":" + (snapshot.needsScan ? "true}" : "false}");
      code = http.POST(body);
      response = http.getString();
      http.end();
    }
  }
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  if (strcmp(s.token, snapshot.token) == 0) {
    const bool selected = i == qrSelectedRoomIndex;
    if ((code == 200 && snapshot.needsScan) || code == 401 || code == 403 || code == 404 || code == 409) {
      s = {};
      if (selected) {
        applyQrWebState(0);
        if (code == 409 && response.indexOf("hết giờ") >= 0) setQrEndCountdown(0);
        else clearQrEndCountdown();
      }
    } else if (code == 200 && !s.needsScan) {
      s.lastSyncUs = esp_timer_get_time();
      s.offline = false;
      s.permissions = readMaskField(response, "control_mask");
      s.pending &= ~(snapshot.pending & ~(snapshot.outputs ^ s.outputs));
      s.outputs = ((readMaskField(response, "state_mask") & ~s.pending) | (s.outputs & s.pending)) & s.permissions;
      if (selected && s.lastSyncUs < s.bookingEndUs) applyQrWebState(s.outputs);
    } else if (code != 200 && selected && !s.offline && esp_timer_get_time() - s.lastSyncUs > 15000000) {
      s.offline = true;
      s.outputs &= s.pending;
      if (selected) applyQrWebState(s.needsScan ? 0 : s.outputs);
    }
  }
  xSemaphoreGive(qrAuthMutex);
}

static void qrRoomStateTask(void *) {
  for (;;) {
    for (uint8_t i = 0; i < qrRoomCount; ++i) syncRoom(i);
    vTaskDelay(pdMS_TO_TICKS(2000));
  }
}

static bool beginQrBackend() {
  qrAuthMutex = xSemaphoreCreateMutex();
  if (!qrAuthMutex) return false;
  setQrLcdStatus("CHO QUET QR", 0);
  beginQrRoomSelector();
  qrBackendQueue = xQueueCreate(3, sizeof(QrBackendJob));
  if (!qrBackendQueue) return false;
  const bool backendTaskStarted = xTaskCreatePinnedToCore(qrBackendTask, "qr-backend", 8192, nullptr, 1, nullptr, 0) == pdPASS;
  const bool stateTaskStarted = xTaskCreatePinnedToCore(qrRoomStateTask, "qr-room-state", 8192, nullptr, 1, nullptr, 0) == pdPASS;
  const bool pirStarted = xTaskCreatePinnedToCore(reportPirTask, "pir-report", 8192, nullptr, 1, nullptr, 0) == pdPASS;
  return backendTaskStarted && stateTaskStarted && pirStarted;
}

// Call from onQrDecoded(); it copies the payload and returns immediately.
static bool enqueueQrForBackend(const char *payload, size_t len) {
  if (!qrBackendQueue || !payload || len == 0 || len >= QR_BACKEND_TOKEN_MAX) return false;
  QrBackendJob job = {};
  xSemaphoreTake(qrAuthMutex, portMAX_DELAY);
  job.selectedRoomId = getSelectedQrRoomId();
  job.generation = selectionGeneration;
  xSemaphoreGive(qrAuthMutex);
  if (job.selectedRoomId <= 0) {
    Serial.println("[ROOM] Chưa tải được phòng; QR chưa gửi backend");
    return false;
  }
  memcpy(job.token, payload, len);
  job.token[len] = '\0';
  return xQueueSend(qrBackendQueue, &job, 0) == pdTRUE;
}
