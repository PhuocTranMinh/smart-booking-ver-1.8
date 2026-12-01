# Gửi QR từ ESP32-S3 lên backend

Sketch hiện tại đã giải mã QR trong `onQrDecoded()`. Header `qr_backend.h` thêm một queue riêng để gửi token sau khi quét, nhờ vậy tác vụ camera không phải chờ HTTP.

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

HTTP `200` nghĩa là backend đã xác thực QR và hoàn tất check-in; phản hồi JSON có `booking_id`, `room_id`, `status`, và trạng thái gửi lệnh thiết bị. Mã `4xx` thường là QR hết hạn, không đúng thời gian check-in, đã dùng/bị thu hồi, hoặc booking không còn hợp lệ. Mã `401` là khóa thiết bị sai; `503` là backend chưa có `IOT_DEVICE_KEY`.

Header mẫu đặt `tls.setInsecure()` để tiện thử với máy chủ HTTPS. Cách này không kiểm tra danh tính chứng thư máy chủ; trước khi dùng thật, thay bằng `tls.setCACert(...)` với CA tin cậy của host. Không dùng HTTP thường cho URL backend vì header thiết bị và QR sẽ đi qua mạng dưới dạng đọc được.
