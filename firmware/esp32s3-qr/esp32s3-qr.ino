/*
 * ESP32-S3 CAM + OV3660 : đọc & giải mã QR (quirc) + XEM CAMERA QUA WEB
 * ---------------------------------------------------------------------
 * Mở trình duyệt:  http://<IP của board>/   (IP in ở Serial Monitor)
 *   - Video trực tiếp từ camera (MJPEG, cổng 81)
 *   - Khung vẽ quanh QR được phát hiện (có đường chéo nếu giải mã được)
 *   - Huy hiệu trạng thái: KHÔNG THẤY / THẤY NHƯNG CHƯA ĐỌC ĐƯỢC / ĐÃ GIẢI MÃ
 *   - Nội dung QR, thời gian giải mã, fps
 * Nếu không vào được WiFi nhà, board tự phát WiFi "QR-CAM-S3" (pass 12345678),
 * vào http://192.168.4.1/
 */
#include <Arduino.h>
#include <WiFi.h>
#include "esp_camera.h"
#include "esp_http_server.h"
#include "img_converters.h"
#include "qr_backend.h"
#include "qr_presence.h"
extern "C" {
#include "quirc.h"
}

// ======================= WIFI =======================
#define WIFI_SSID   "Test"      // <-- sửa
#define WIFI_PASS   "soixyz1123"      // <-- sửa
#define AP_SSID     "QR-CAM-S3"
#define AP_PASS     "12345678"

// ======================= PIN MAP =======================
// Mặc định: Freenove ESP32-S3-WROOM CAM / phần lớn board "ESP32-S3-CAM"
#define PWDN_GPIO_NUM   -1
#define RESET_GPIO_NUM  -1
#define XCLK_GPIO_NUM   15
#define SIOD_GPIO_NUM    4
#define SIOC_GPIO_NUM    5
#define Y9_GPIO_NUM     16
#define Y8_GPIO_NUM     17
#define Y7_GPIO_NUM     18
#define Y6_GPIO_NUM     12
#define Y5_GPIO_NUM     10
#define Y4_GPIO_NUM      8
#define Y3_GPIO_NUM      9
#define Y2_GPIO_NUM     11
#define VSYNC_GPIO_NUM   6
#define HREF_GPIO_NUM    7
#define PCLK_GPIO_NUM   13

#define LED_FLASH_PIN   -1      // GPIO đèn LED/flash nếu có

// ======================= CẤU HÌNH =======================
static framesize_t  gFrameSize  = FRAMESIZE_VGA;
static const uint32_t DEBOUNCE_MS = 3000;
static const size_t   MAX_PAYLOAD = 512;
// Vùng quét ở GIỮA khung hình (px). Nhỏ hơn = giải mã nhanh hơn, giữ nguyên độ nét.
// Đặt 0 để quét toàn khung hình.
static const int      ROI_W = 512;
static const int      ROI_H = 384;
static const uint32_t JPEG_EVERY_MS = 50;     // tối đa ~20 fps cho stream
static const uint8_t  JPEG_QUALITY  = 60;     // 1-100, thấp = nhẹ, ít trễ hơn

// ======================= TRẠNG THÁI DÙNG CHUNG =======================
struct QrState {
  int      regions      = 0;     // số vùng giống QR ở frame gần nhất
  uint32_t lastSeenMs   = 0;     // lần cuối thấy vùng giống QR
  uint32_t lastDecodedMs= 0;     // lần cuối giải mã thành công
  uint32_t decodeMs     = 0;     // thời gian xử lý 1 frame
  float    fps          = 0;
  char     err[40]      = "";
  char     payload[MAX_PAYLOAD] = "";
};
static QrState gSt;
static SemaphoreHandle_t gStMutex;

static uint8_t *gJpg = nullptr;           // JPEG mới nhất
static size_t   gJpgLen = 0;
static uint32_t gJpgSeq = 0;
static SemaphoreHandle_t gJpgMutex;
static volatile int gStreamClients = 0;

static uint8_t *gStage = nullptr;         // bản sao frame để task JPEG xử lý song song
static size_t   gStageLen = 0;
static int      gStageW = 0, gStageH = 0;
static volatile bool gJpegBusy = false;
static TaskHandle_t gJpegTask = nullptr;

static struct quirc *qr = nullptr;
static int qrW = 0, qrH = 0;

// ======================= HOOK =======================
// Gọi khi đọc được QR mới. KHÔNG blocking dài ở đây: đẩy vào queue cho task mạng.
void onQrDecoded(const char *payload, size_t len) {
  Serial.printf("[QR] (%u bytes) %s\n", (unsigned)len, payload);
  if (!enqueueQrForBackend(payload, len)) {
    Serial.println("[BACKEND] Hàng đợi đầy hoặc QR quá dài");
  }
}

// ======================= CAMERA =======================
static bool initCamera() {
  camera_config_t c = {};
  c.ledc_channel = LEDC_CHANNEL_0;
  c.ledc_timer   = LEDC_TIMER_0;
  c.pin_d0 = Y2_GPIO_NUM;  c.pin_d1 = Y3_GPIO_NUM;
  c.pin_d2 = Y4_GPIO_NUM;  c.pin_d3 = Y5_GPIO_NUM;
  c.pin_d4 = Y6_GPIO_NUM;  c.pin_d5 = Y7_GPIO_NUM;
  c.pin_d6 = Y8_GPIO_NUM;  c.pin_d7 = Y9_GPIO_NUM;
  c.pin_xclk = XCLK_GPIO_NUM;
  c.pin_pclk = PCLK_GPIO_NUM;
  c.pin_vsync = VSYNC_GPIO_NUM;
  c.pin_href = HREF_GPIO_NUM;
  c.pin_sccb_sda = SIOD_GPIO_NUM;
  c.pin_sccb_scl = SIOC_GPIO_NUM;
  c.pin_pwdn = PWDN_GPIO_NUM;
  c.pin_reset = RESET_GPIO_NUM;
  c.xclk_freq_hz = 20000000;
  c.pixel_format = PIXFORMAT_GRAYSCALE;
  c.grab_mode    = CAMERA_GRAB_LATEST;
  if (psramFound()) {
    gFrameSize    = FRAMESIZE_VGA;        // 640x480
    c.fb_count    = 2;
    c.fb_location = CAMERA_FB_IN_PSRAM;
  } else {
    gFrameSize    = FRAMESIZE_QVGA;       // 320x240, RAM trong
    c.fb_count    = 1;
    c.fb_location = CAMERA_FB_IN_DRAM;
  }
  c.frame_size = gFrameSize;

  esp_err_t err = esp_camera_init(&c);
  if (err != ESP_OK) {
    Serial.printf("[CAM] init lỗi 0x%x\n", err);
    return false;
  }

  sensor_t *s = esp_camera_sensor_get();
  Serial.printf("[CAM] sensor PID=0x%04x %s\n", s->id.PID,
                s->id.PID == OV3660_PID ? "(OV3660)" : "(khác OV3660!)");
  if (s->id.PID == OV3660_PID) {
    s->set_vflip(s, 1);
    s->set_saturation(s, -2);
  }
  s->set_hmirror(s, 0);              // đổi 1 nếu ảnh bị đảo gương
  s->set_whitebal(s, 1);
  s->set_exposure_ctrl(s, 1);        // tự động phơi sáng
  s->set_gain_ctrl(s, 1);
  s->set_aec2(s, 1);
  s->set_ae_level(s, -2);            // ép tối bớt: màn hình điện thoại rất sáng so với nền
  s->set_brightness(s, 0);
  s->set_contrast(s, 0);
  s->set_aec_value(s, 200);          // dùng khi chuyển sang phơi sáng thủ công
  s->set_gainceiling(s, GAINCEILING_2X);   // chặn gain cao gây nhiễu/cháy
  s->set_lenc(s, 1);
  return true;
}

// ======================= VẼ KHUNG LÊN ẢNH XÁM =======================
static inline void plot(uint8_t *img, int w, int h, int x, int y, int r, uint8_t v) {
  for (int dy = -r; dy <= r; dy++)
    for (int dx = -r; dx <= r; dx++) {
      int xx = x + dx, yy = y + dy;
      if (xx >= 0 && xx < w && yy >= 0 && yy < h) img[yy * w + xx] = v;
    }
}
static void drawLine(uint8_t *img, int w, int h, int x0, int y0, int x1, int y1, int r, uint8_t v) {
  int dx = abs(x1 - x0), sx = x0 < x1 ? 1 : -1;
  int dy = -abs(y1 - y0), sy = y0 < y1 ? 1 : -1;
  int err = dx + dy;
  for (;;) {
    plot(img, w, h, x0, y0, r, v);
    if (x0 == x1 && y0 == y1) break;
    int e2 = 2 * err;
    if (e2 >= dy) { err += dy; x0 += sx; }
    if (e2 <= dx) { err += dx; y0 += sy; }
  }
}
static void drawBox(uint8_t *img, int w, int h, const struct quirc_code &code, bool ok, int ox, int oy) {
  int px[4], py[4];
  for (int i = 0; i < 4; i++) { px[i] = code.corners[i].x + ox; py[i] = code.corners[i].y + oy; }
  for (int i = 0; i < 4; i++) {
    int j = (i + 1) % 4;
    drawLine(img, w, h, px[i], py[i], px[j], py[j], 2, 255);   // viền trắng dày
    drawLine(img, w, h, px[i], py[i], px[j], py[j], 0, 0);     // lõi đen mảnh
  }
  if (ok) {                                                    // đọc được -> thêm 2 đường chéo
    drawLine(img, w, h, px[0], py[0], px[2], py[2], 1, 255);
    drawLine(img, w, h, px[1], py[1], px[3], py[3], 1, 255);
  }
}
static void drawRoi(uint8_t *img, int w, int h, int ox, int oy, int rw, int rh) {
  drawLine(img, w, h, ox,      oy,      ox + rw, oy,      0, 255);
  drawLine(img, w, h, ox + rw, oy,      ox + rw, oy + rh, 0, 255);
  drawLine(img, w, h, ox + rw, oy + rh, ox,      oy + rh, 0, 255);
  drawLine(img, w, h, ox,      oy + rh, ox,      oy,      0, 255);
}

// ======================= QUIRC =======================
static bool initQuirc(int w, int h) {
  if (!qr) qr = quirc_new();
  if (!qr) return false;
  if (quirc_resize(qr, w, h) < 0) return false;
  qrW = w; qrH = h;
  return true;
}

// Trả về true nếu giải mã được. Dùng kiểu cơ bản (không struct) để Arduino IDE
// tự sinh prototype không lỗi.
static bool scanFrame(camera_fb_t *fb, char *out, size_t outSize,
                      int *regions, size_t *outLen, char *err, size_t errSize) {
  // quirc_code (~4KB) + quirc_data (~9KB) để static: KHÔNG đặt trên stack (đây là nguyên
  // nhân treo/reboot khi gặp QR). quirc_decode() còn dùng thêm ~18KB stack bên trong.
  static struct quirc_code code;
  static struct quirc_data data;

  *regions = 0; *outLen = 0; err[0] = 0;
  const int fw = fb->width, fh = fb->height;
  const int rw = (ROI_W > 0 && ROI_W < fw) ? ROI_W : fw;
  const int rh = (ROI_H > 0 && ROI_H < fh) ? ROI_H : fh;
  const int ox = (fw - rw) / 2, oy = (fh - rh) / 2;

  if (rw != qrW || rh != qrH) {
    if (!initQuirc(rw, rh)) { strncpy(err, "quirc OOM", errSize - 1); err[errSize - 1] = 0; return false; }
  }
  int w, h;
  uint8_t *img = quirc_begin(qr, &w, &h);
  for (int y = 0; y < rh; y++) memcpy(img + (size_t)y * rw, fb->buf + (size_t)(oy + y) * fw + ox, rw);
  quirc_end(qr);

  const bool draw = (gStreamClients > 0);      // chỉ vẽ khi có người xem
  bool found = false;
  *regions = quirc_count(qr);
  for (int i = 0; i < *regions; i++) {
    quirc_extract(qr, i, &code);
    quirc_decode_error_t e = quirc_decode(&code, &data);
    bool ok = (e == QUIRC_SUCCESS);
    if (ok && !found && data.payload_len > 0 && (size_t)data.payload_len < outSize) {
      memcpy(out, data.payload, data.payload_len);
      out[data.payload_len] = '\0';
      *outLen = data.payload_len;
      found = true;
    } else if (!ok && !found) {
      strncpy(err, quirc_strerror(e), errSize - 1);
      err[errSize - 1] = 0;
    }
    if (draw) drawBox(fb->buf, fw, fh, code, ok, ox, oy);   // vẽ SAU khi đã copy cho quirc
  }
  if (draw && (rw < fw || rh < fh)) drawRoi(fb->buf, fw, fh, ox, oy, rw, rh);
  return found;
}

// ======================= TASK JPEG (core 0) =======================
// Nén JPEG ở task riêng để việc giải mã QR không phải chờ.
static void jpegTask(void *) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, portMAX_DELAY);
    uint8_t *j = nullptr; size_t jl = 0;
    if (fmt2jpg(gStage, gStageLen, gStageW, gStageH, PIXFORMAT_GRAYSCALE, JPEG_QUALITY, &j, &jl)) {
      xSemaphoreTake(gJpgMutex, portMAX_DELAY);
      uint8_t *old = gJpg;
      gJpg = j; gJpgLen = jl; gJpgSeq++;
      xSemaphoreGive(gJpgMutex);
      free(old);
    }
    gJpegBusy = false;
  }
}

// ======================= TASK QUÉT =======================
static void scanTask(void *) {
  static char payload[MAX_PAYLOAD];
  static char last[MAX_PAYLOAD] = {0};
  uint32_t lastMs = 0, lastJpgMs = 0, lastWarn = 0;
  uint32_t frames = 0, t0 = millis();
  float fps = 0;

  for (;;) {
    camera_fb_t *fb = esp_camera_fb_get();
    if (!fb) { vTaskDelay(pdMS_TO_TICKS(50)); continue; }

    uint32_t t = millis();
    int rRegions = 0; size_t rLen = 0; char rErr[40];
    bool rOk = scanFrame(fb, payload, sizeof(payload), &rRegions, &rLen, rErr, sizeof(rErr));
    uint32_t dt = millis() - t;
    uint32_t now = millis();

    // cập nhật trạng thái cho web
    xSemaphoreTake(gStMutex, portMAX_DELAY);
    gSt.regions = rRegions;
    gSt.decodeMs = dt;
    gSt.fps = fps;
    if (rRegions > 0) gSt.lastSeenMs = now;
    if (rOk) {
      gSt.lastDecodedMs = now;
      strncpy(gSt.payload, payload, sizeof(gSt.payload) - 1);
      gSt.err[0] = 0;
    } else if (rRegions > 0) {
      strncpy(gSt.err, rErr, sizeof(gSt.err) - 1);
    }
    xSemaphoreGive(gStMutex);

    // đẩy frame sang task JPEG (chỉ khi có người xem và task rảnh)
    if (gStreamClients > 0 && !gJpegBusy && now - lastJpgMs >= JPEG_EVERY_MS) {
      if (!gStage) {
        gStage = (uint8_t *)heap_caps_malloc(fb->len, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
        if (!gStage) gStage = (uint8_t *)malloc(fb->len);
      }
      if (gStage) {
        memcpy(gStage, fb->buf, fb->len);
        gStageLen = fb->len; gStageW = fb->width; gStageH = fb->height;
        gJpegBusy = true;
        lastJpgMs = now;
        xTaskNotifyGive(gJpegTask);
      }
    }
    esp_camera_fb_return(fb);

    // log serial
    if (rOk) {
      if (strcmp(payload, last) != 0 || now - lastMs > DEBOUNCE_MS) {
        strncpy(last, payload, sizeof(last) - 1);
        lastMs = now;
        Serial.printf("[QR] decode %lu ms\n", (unsigned long)dt);
        onQrDecoded(payload, rLen);
      }
    } else if (rRegions > 0 && now - lastWarn > 1000) {
      lastWarn = now;
      Serial.printf("[QR] THẤY %d vùng giống QR nhưng chưa đọc được: %s\n", rRegions, rErr);
    }

    if (++frames % 30 == 0) {
      fps = 30000.0f / (millis() - t0);
      t0 = millis();
    }
    vTaskDelay(1);
  }
}

// ======================= WEB =======================
static const char PAGE[] PROGMEM = R"HTML(<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>QR CAM</title>
<style>
body{font-family:system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:12px;text-align:center}
img{max-width:100%;border:2px solid #444;border-radius:6px;background:#000}
#b{display:inline-block;margin:10px 0;padding:10px 18px;border-radius:8px;font-weight:700;font-size:18px}
.r{background:#7a1f1f}.y{background:#8a6d00}.g{background:#1c6b2b}
#p{font-family:monospace;word-break:break-all;background:#222;padding:8px;border-radius:6px;margin:8px auto;max-width:640px;text-align:left}
small{color:#999}
.c{display:inline-block;text-align:left;background:#1b1b1b;border-radius:8px;padding:8px 14px;margin-top:8px}
.c label{display:block;margin:6px 0;font-size:14px}.c input[type=range]{width:200px;vertical-align:middle}
</style></head><body>
<h3>ESP32-S3 CAM — QR</h3>
<img id="v" alt="stream">
<div><span id="b" class="r">...</span></div>
<div id="p">-</div>
<small id="i"></small><br>
<div class="c"><b>Chỉnh ảnh</b>
<label>AE level <input type="range" id="ae_level" min="-2" max="2" step="1" value="-2"></label>
<label>Brightness <input type="range" id="brightness" min="-2" max="2" step="1" value="0"></label>
<label>Contrast <input type="range" id="contrast" min="-2" max="2" step="1" value="0"></label>
<label><input type="checkbox" id="auto_exp" checked> Tự động phơi sáng</label>
<label>Phơi sáng thủ công <input type="range" id="aec_value" min="0" max="1200" step="10" value="200"></label>
<label><input type="checkbox" id="vflip" checked> Lật dọc</label>
<label><input type="checkbox" id="hmirror"> Lật ngang</label>
</div>
<script>
function send(v,x){fetch('/ctl?v='+v+'&val='+x).catch(()=>{});}
for(const id of ['ae_level','brightness','contrast','aec_value'])
 document.getElementById(id).addEventListener('change',e=>send(id,e.target.value));
for(const id of ['auto_exp','vflip','hmirror'])
 document.getElementById(id).addEventListener('change',e=>send(id,e.target.checked?1:0));
document.getElementById('v').src='http://'+location.hostname+':81/stream';
async function tick(){
 try{
  const s=await (await fetch('/status')).json();
  const b=document.getElementById('b');
  if(s.decodedAgo>=0 && s.decodedAgo<3000){b.className='g';b.textContent='ĐÃ GIẢI MÃ QR';}
  else if(s.seenAgo>=0 && s.seenAgo<800){b.className='y';b.textContent='THẤY QR nhưng chưa đọc được ('+(s.err||'?')+')';}
  else{b.className='r';b.textContent='KHÔNG THẤY QR';}
  document.getElementById('p').textContent=s.payload||'-';
  document.getElementById('i').textContent='xử lý/frame: '+s.decodeMs+' ms · '+s.fps.toFixed(1)+' fps · vùng QR: '+s.regions;
 }catch(e){}
 setTimeout(tick,300);
}
tick();
</script></body></html>)HTML";

static esp_err_t indexHandler(httpd_req_t *req) {
  httpd_resp_set_type(req, "text/html; charset=utf-8");
  return httpd_resp_send(req, PAGE, HTTPD_RESP_USE_STRLEN);
}

static void jsonEsc(const char *in, char *out, size_t outSize) {
  size_t o = 0;
  for (size_t i = 0; in[i] && o + 7 < outSize && i < 200; i++) {
    unsigned char ch = in[i];
    if (ch == '"' || ch == '\\') { out[o++] = '\\'; out[o++] = ch; }
    else if (ch < 0x20)          { o += snprintf(out + o, outSize - o, "\\u%04x", ch); }
    else                         { out[o++] = ch; }
  }
  out[o] = 0;
}

static esp_err_t statusHandler(httpd_req_t *req) {
  static char json[1600], pe[1400], ee[120];
  xSemaphoreTake(gStMutex, portMAX_DELAY);
  uint32_t now = millis();
  long seenAgo    = gSt.lastSeenMs    ? (long)(now - gSt.lastSeenMs)    : -1;
  long decodedAgo = gSt.lastDecodedMs ? (long)(now - gSt.lastDecodedMs) : -1;
  jsonEsc(gSt.payload, pe, sizeof(pe));
  jsonEsc(gSt.err, ee, sizeof(ee));
  snprintf(json, sizeof(json),
           "{\"regions\":%d,\"seenAgo\":%ld,\"decodedAgo\":%ld,\"decodeMs\":%lu,\"fps\":%.2f,\"err\":\"%s\",\"payload\":\"%s\"}",
           gSt.regions, seenAgo, decodedAgo, (unsigned long)gSt.decodeMs, gSt.fps, ee, pe);
  xSemaphoreGive(gStMutex);
  httpd_resp_set_type(req, "application/json");
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_sendstr(req, json);
}

static esp_err_t ctlHandler(httpd_req_t *req) {
  char q[96], v[24], val[16];
  if (httpd_req_get_url_query_str(req, q, sizeof(q)) != ESP_OK ||
      httpd_query_key_value(q, "v", v, sizeof(v)) != ESP_OK ||
      httpd_query_key_value(q, "val", val, sizeof(val)) != ESP_OK) {
    httpd_resp_send_err(req, HTTPD_400_BAD_REQUEST, nullptr);
    return ESP_FAIL;
  }
  int x = atoi(val);
  sensor_t *s = esp_camera_sensor_get();
  int r = -1;
  if      (!strcmp(v, "ae_level"))   r = s->set_ae_level(s, x);
  else if (!strcmp(v, "brightness")) r = s->set_brightness(s, x);
  else if (!strcmp(v, "contrast"))   r = s->set_contrast(s, x);
  else if (!strcmp(v, "aec_value"))  r = s->set_aec_value(s, x);
  else if (!strcmp(v, "vflip"))      r = s->set_vflip(s, x);
  else if (!strcmp(v, "hmirror"))    r = s->set_hmirror(s, x);
  else if (!strcmp(v, "auto_exp")) {   // bật/tắt cả auto exposure lẫn auto gain
    r = s->set_exposure_ctrl(s, x);
    s->set_gain_ctrl(s, x);
    if (!x) s->set_agc_gain(s, 0);
  }
  Serial.printf("[CTL] %s=%d -> %d\n", v, x, r);
  httpd_resp_set_hdr(req, "Cache-Control", "no-store");
  return httpd_resp_sendstr(req, r == 0 ? "OK" : "ERR");
}

static esp_err_t streamHandler(httpd_req_t *req) {
  httpd_resp_set_type(req, "multipart/x-mixed-replace;boundary=frame");
  httpd_resp_set_hdr(req, "Access-Control-Allow-Origin", "*");
  gStreamClients++;
  uint8_t *local = nullptr; size_t cap = 0; uint32_t lastSeq = 0;
  esp_err_t res = ESP_OK;
  char hdr[96];

  while (res == ESP_OK) {
    size_t n = 0;
    xSemaphoreTake(gJpgMutex, portMAX_DELAY);
    if (gJpg && gJpgSeq != lastSeq) {
      if (gJpgLen > cap) {
        free(local);
        local = (uint8_t *)malloc(gJpgLen + 1024);
        cap = local ? gJpgLen + 1024 : 0;
      }
      if (local) { memcpy(local, gJpg, gJpgLen); n = gJpgLen; lastSeq = gJpgSeq; }
    }
    xSemaphoreGive(gJpgMutex);

    if (!n) { vTaskDelay(pdMS_TO_TICKS(15)); continue; }

    int hl = snprintf(hdr, sizeof(hdr),
                      "\r\n--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %u\r\n\r\n", (unsigned)n);
    res = httpd_resp_send_chunk(req, hdr, hl);
    if (res == ESP_OK) res = httpd_resp_send_chunk(req, (const char *)local, n);
  }
  gStreamClients--;
  free(local);
  return res;
}

static void startWeb() {
  httpd_config_t cfg = HTTPD_DEFAULT_CONFIG();
  cfg.stack_size = 8192;

  httpd_uri_t uIndex  = {"/",       HTTP_GET, indexHandler,  nullptr};
  httpd_uri_t uStatus = {"/status", HTTP_GET, statusHandler, nullptr};
  httpd_uri_t uStream = {"/stream", HTTP_GET, streamHandler, nullptr};
  httpd_uri_t uCtl    = {"/ctl",    HTTP_GET, ctlHandler,    nullptr};

  cfg.server_port = 80;
  httpd_handle_t h1 = nullptr, h2 = nullptr;
  if (httpd_start(&h1, &cfg) == ESP_OK) {
    httpd_register_uri_handler(h1, &uIndex);
    httpd_register_uri_handler(h1, &uStatus);
    httpd_register_uri_handler(h1, &uCtl);
  }
  cfg.server_port = 81;          // server riêng cho stream (stream chặn handler)
  cfg.ctrl_port += 1;
  if (httpd_start(&h2, &cfg) == ESP_OK) {
    httpd_register_uri_handler(h2, &uStream);
  }
}

static void startWifi() {
  WiFi.mode(WIFI_STA);
  WiFi.begin(WIFI_SSID, WIFI_PASS);
  Serial.printf("[WIFI] kết nối %s ", WIFI_SSID);
  uint32_t t = millis();
  while (WiFi.status() != WL_CONNECTED && millis() - t < 15000) { delay(250); Serial.print('.'); }
  if (WiFi.status() == WL_CONNECTED) {
    Serial.printf("\n[WIFI] OK. Mở:  http://%s/\n", WiFi.localIP().toString().c_str());
  } else {
    WiFi.mode(WIFI_AP_STA);
    WiFi.softAP(AP_SSID, AP_PASS);
    Serial.printf("\n[WIFI] Không vào được WiFi. Phát WiFi \"%s\" (pass %s). Mở:  http://%s/\n",
                  AP_SSID, AP_PASS, WiFi.softAPIP().toString().c_str());
  }
  WiFi.setSleep(false);
}

// ======================= SETUP / LOOP =======================
void setup() {
  beginQrOutputs();
  beginBackupButtons();
  Serial.begin(115200);
  delay(1500);
  Serial.println("\n== ESP32-S3 CAM QR reader ==");
  Serial.printf("[MEM] PSRAM found=%d size=%u free=%u | heap free=%u\n",
                psramFound(), (unsigned)ESP.getPsramSize(),
                (unsigned)ESP.getFreePsram(), (unsigned)ESP.getFreeHeap());
  if (!psramFound()) {
    Serial.println("[WARN] Khong thay PSRAM -> Tools > PSRAM: thu OPI PSRAM / QSPI PSRAM. Dang dung QVGA trong RAM.");
  }
  if (LED_FLASH_PIN >= 0) { pinMode(LED_FLASH_PIN, OUTPUT); digitalWrite(LED_FLASH_PIN, HIGH); }

  gStMutex  = xSemaphoreCreateMutex();
  gJpgMutex = xSemaphoreCreateMutex();

  beginQrDisplay();
  beginQrPresenceSensor();


  if (!initCamera()) { delay(2000); ESP.restart(); }

  startWifi();
  if (!beginQrBackend()) Serial.println("[BACKEND] Không tạo được tác vụ gửi QR");
  startWeb();

  xTaskCreatePinnedToCore(jpegTask, "jpeg", 8192, nullptr, 1, &gJpegTask, 0);
  // Stack 32KB: quirc_decode() cần ~18KB stack. 20KB trước đây bị tràn khi gặp QR.
  xTaskCreatePinnedToCore(scanTask, "qrscan", 32768, nullptr, 2, nullptr, 1);
}

void loop() {
  static uint32_t lastRecovery = 0;
  if (millis() - lastRecovery >= 15000) {
    lastRecovery = millis();
    if (WiFi.status() != WL_CONNECTED) WiFi.reconnect();
    else if (!getSelectedQrRoomId() && qrAuthMutex) loadQrRooms();
  }
  pollQrRoomSelector();
  pollQrPresenceSensor();
  pollQrLcdRoomScroll();
  pollQrLcdStatus(showPresenceForSelectedRoom());
  pollBackupControls();
  pollQrEndBuzzer();
  vTaskDelay(pdMS_TO_TICKS(10));
}


