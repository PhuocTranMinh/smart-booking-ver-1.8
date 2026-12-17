# Gửi QR từ ESP32-S3 lên backend

## Đổi phòng và điều khiển thiết bị

Mỗi nút thường hở nối một đầu vào GND, đầu kia lần lượt vào GPIO 40 (đèn),
GPIO 1 (quạt), GPIO 2 (loa/relay). Firmware dùng điện trở kéo lên bên trong.

GPIO 14 chọn phòng mà phần cứng đang mô phỏng. Khi rời một phòng đã check-in, ESP32 bắt đầu đếm 10 phút vắng mặt. Quay lại trước hạn khi booking còn hiệu lực sẽ khôi phục trạng thái đèn, quạt và relay của riêng phòng đó. Sau hạn, thiết bị tắt và cần quét lại QR. Phòng chưa check-in luôn bắt đầu với ba thiết bị tắt.

Ba nút hoạt động cả khi có Wi-Fi. Website đọc lại trạng thái mỗi 3 giây. ESP32 gửi các thay đổi của nút theo từng phòng và nhận lệnh web trong cùng lượt đồng bộ.

Sau khi check-in, nếu mất liên lạc backend quá 15 giây, lần kiểm tra lỗi kế
tiếp tắt các tải một lần. Từ đó mỗi nút đảo trạng thái tải tương ứng nếu
booking có quyền. ESP32 đồng bộ lại theo web khi nhận phản hồi hợp lệ.
Đến hạn booking, ESP32 tắt tải, khóa nút và phát ba tiếng bíp trên GPIO 48.
Sau mất nguồn, chọn đúng phòng rồi quét lại QR còn hiệu lực.

ESP32 gửi PIR của phòng đang chọn đến `/api/iot/presence` khi trạng thái thay
đổi và khoảng 30 giây một lần khi ổn định. PIR giữ hiện diện 10 phút kể từ
lần cuối tín hiệu ở mức kích hoạt. Nạp firmware và triển khai backend cùng phiên bản.

Sketch hiện tại đã giải mã QR trong `onQrDecoded()`. Header `qr_backend.h` thêm một queue riêng để gửi token sau khi quét, nhờ vậy tác vụ camera không phải chờ HTTP.

## Nút chọn phòng

Nút chọn phòng mặc định nối giữa **GPIO 14** và **GND**. Board dùng `INPUT_PULLUP`, nên không cần điện trở ngoài. Sau khi kết nối Wi‑Fi, ESP32 lấy danh sách phòng từ backend, chọn phòng đầu tiên và in tên lên Serial Monitor ở **115200 baud**. Mỗi lần nhấn nút, board chuyển sang phòng kế tiếp và in tên mới. Có thể đổi chân bằng `QR_ROOM_SELECT_BUTTON_PIN` ở đầu `qr_backend.h`. QR chỉ được chấp nhận nếu booking thuộc phòng đang chọn.

Kết quả xác thực QR hiển thị trên LCD.

## Điều khiển từ website

QR chỉ dùng để check-in và cấp quyền booking; nó không tự bật thiết bị. Sau check-in, người đặt mở mục **Remote thiết bị** trên website và bấm Bật/Tắt. ESP32 chờ 2 giây giữa các vòng đồng bộ: **Đèn** điều khiển LED GPIO 41, **Quạt** điều khiển relay K1 qua GPIO 42 (kích HIGH mặc định), **Loa** tượng trưng relay K2 qua GPIO 47. Booking không chọn tiện ích thì website không cho gửi lệnh và ESP32 cũng không bật ngõ ra đó. Khi quét QR khác, trạng thái cũ bị tắt trước khi xác thực. Sau khi khởi động lại, quét lại QR đang CHECKED_IN để nối lại remote.

Các GPIO ngõ ra khai báo ở đầu `qr_outputs.h`; kiểm tra pinout đúng phiên bản board và đổi chân nếu chúng không được đưa ra header hoặc đang được dùng. GPIO chỉ phát tín hiệu logic: LED cần điện trở hạn dòng; quạt cần mạch driver phù hợp; relay cần module driver tương thích mức logic. Hai relay mặc định bật ở mức HIGH và tắt ở mức LOW. Không nối quạt hoặc cuộn relay trực tiếp vào GPIO. Chỉ dùng tải điện áp thấp trong demo; không đấu điện lưới.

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
