# Gửi QR từ ESP32-S3 lên backend

Sketch hiện tại đã giải mã QR trong `onQrDecoded()`. Header `qr_backend.h` thêm một queue riêng để gửi token sau khi quét, nhờ vậy tác vụ camera không phải chờ HTTP.

## Hai LED báo kết quả

Mặc định GPIO 1 điều khiển LED xanh (QR hợp lệ), GPIO 2 điều khiển LED đỏ (QR bị từ chối hoặc backend không kết nối được). Mỗi LED cần điện trở nối tiếp khoảng 220–330 Ω: GPIO → điện trở → chân dài LED; chân ngắn LED nối GND. Có thể đổi `QR_LED_OK_PIN` và `QR_LED_FAIL_PIN` ở đầu `qr_backend.h` nếu board đang dùng hai chân đó cho phần khác. LED sẽ tắt lúc khởi động, đỏ trong lúc chờ backend, xanh khi nhận HTTP 200.

## Tự bật thiết bị theo booking

QR chứa token; backend dùng token đó tra booking trong Firestore. Nếu booking có **Đèn**, ESP32 bật LED ở GPIO 41; nếu có **Quạt**, bật ngõ ra quạt ở GPIO 42; nếu có **Loa**, bật ngõ ra relay ở GPIO 47. Thiết bị không có trong booking sẽ tắt. Khi quét QR khác, các ngõ ra tắt trước khi backend kiểm tra booking mới. Sau khi khởi động lại, có thể quét lại QR trong lúc booking vẫn đang CHECKED_IN để lấy lại trạng thái.

Các GPIO ngõ ra khai báo ở đầu `qr_outputs.h`; kiểm tra pinout đúng phiên bản board và đổi chân nếu chúng không được đưa ra header hoặc đang được dùng. GPIO chỉ phát tín hiệu logic: LED cần điện trở hạn dòng; quạt cần mạch driver phù hợp; relay cần module driver tương thích mức logic. Mặc định relay active-low; nếu module của bạn active-high, đổi `QR_RELAY_ON_LEVEL` thành `HIGH`. Không nối quạt hoặc cuộn relay trực tiếp vào GPIO. Chỉ dùng tải điện áp thấp trong demo; không đấu điện lưới.

## 1. Cấu hình backend

Đặt biến môi trường `IOT_DEVICE_KEY` trên máy chủ thành một chuỗi bí mật dài, rồi khởi động lại backend. Dùng URL HTTPS công khai của dịch vụ backend.

## 2. Nối vào sketch Arduino

1. Đặt `qr_backend.h` cạnh file `.ino` và thêm đầu file:

   ```cpp
   #include "qr_backend.h"
   ```

2. Thay thân hàm `onQrDecoded()` bằng:

   ```cpp
   void onQrDecoded(const char *payload, size_t len) {
     Serial.printf("[QR] (%u bytes) %s\n", (unsigned)len, payload);
     if (!enqueueQrForBackend(payload, len)) {
       Serial.println("[BACKEND] Hàng đợi đầy hoặc QR quá dài");
     }
   }
   ```

3. Trong `setup()`, sau `startWifi()` gọi:

   ```cpp
   if (!beginQrBackend()) Serial.println("[BACKEND] Không tạo được tác vụ gửi QR");
   ```

4. Sửa `QR_BACKEND_URL` và `QR_DEVICE_KEY` ở đầu `qr_backend.h` cho môi trường chạy của bạn. Không tải sketch đã có khóa lên nơi công khai.

## Phản hồi

HTTP `200` nghĩa là backend đã xác thực QR và hoàn tất check-in; `control_mask` trong phản hồi quyết định ngõ ra nào được bật (Đèn→LED, Quạt→quạt, Loa→relay). Mã `4xx` thường là QR hết hạn, không đúng thời gian check-in, đã dùng/bị thu hồi, hoặc booking không còn hợp lệ. Mã `401` là khóa thiết bị sai; `503` là backend chưa có `IOT_DEVICE_KEY`.

Header mẫu đặt `tls.setInsecure()` để tiện thử với máy chủ HTTPS. Cách này không kiểm tra danh tính chứng thư máy chủ; trước khi dùng thật, thay bằng `tls.setCACert(...)` với CA tin cậy của host. Không dùng HTTP thường cho URL backend vì header thiết bị và QR sẽ đi qua mạng dưới dạng đọc được.
