# Gửi QR từ ESP32-S3 lên backend

Sketch hiện tại đã giải mã QR trong `onQrDecoded()`. Header `qr_backend.h` thêm một queue riêng để gửi token sau khi quét, nhờ vậy tác vụ camera không phải chờ HTTP.

## Nút chọn phòng

Nút chọn phòng mặc định nối giữa **GPIO 40** và **GND**. Board dùng `INPUT_PULLUP`, nên không cần điện trở ngoài. Sau khi kết nối Wi‑Fi, ESP32 lấy danh sách phòng từ backend, chọn phòng đầu tiên và in tên lên Serial Monitor ở **115200 baud**. Mỗi lần nhấn nút, board chuyển sang phòng kế tiếp và in tên mới. Có thể đổi chân bằng `QR_ROOM_SELECT_BUTTON_PIN` ở đầu `qr_backend.h`. QR chỉ được chấp nhận nếu booking thuộc phòng đang chọn.

## Hai LED báo kết quả

Mặc định GPIO 1 điều khiển LED xanh (QR hợp lệ), GPIO 2 điều khiển LED đỏ (QR bị từ chối hoặc backend không kết nối được). Mỗi LED cần điện trở nối tiếp khoảng 220–330 Ω: GPIO → điện trở → chân dài LED; chân ngắn LED nối GND. Có thể đổi `QR_LED_OK_PIN` và `QR_LED_FAIL_PIN` ở đầu `qr_backend.h` nếu board đang dùng hai chân đó cho phần khác. LED sẽ tắt lúc khởi động, đỏ trong lúc chờ backend, xanh khi nhận HTTP 200.

## Điều khiển từ website

QR chỉ dùng để check-in và cấp quyền booking; nó không tự bật thiết bị. Sau check-in, người đặt mở mục **Remote thiết bị** trên website và bấm Bật/Tắt. ESP32 hỏi backend mỗi 5 giây để đồng bộ: **Đèn** điều khiển LED GPIO 41, **Quạt** điều khiển ngõ ra GPIO 42, **Loa** điều khiển relay GPIO 47. Booking không chọn tiện ích thì website không cho gửi lệnh và ESP32 cũng không bật ngõ ra đó. Khi quét QR khác, trạng thái cũ bị tắt trước khi xác thực. Sau khi khởi động lại, quét lại QR đang CHECKED_IN để nối lại remote.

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

HTTP `200` nghĩa là backend đã xác thực QR và hoàn tất check-in; `control_mask` quyết định thiết bị nào booking có quyền dùng. `/api/iot/room-state` trả `state_mask` theo thao tác trên website; ESP32 bật đúng những ngõ ra này. Mã `4xx` thường là QR hết hạn, check-in chưa tới giờ, hoặc booking không còn hiệu lực. Mã `401` là khóa thiết bị sai; `503` là backend chưa có `IOT_DEVICE_KEY`.

Header mẫu đặt `tls.setInsecure()` để tiện thử với máy chủ HTTPS. Cách này không kiểm tra danh tính chứng thư máy chủ; trước khi dùng thật, thay bằng `tls.setCACert(...)` với CA tin cậy của host. Không dùng HTTP thường cho URL backend vì header thiết bị và QR sẽ đi qua mạng dưới dạng đọc được.
