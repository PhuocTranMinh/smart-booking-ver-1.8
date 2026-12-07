# Smart Study Room — Capstone demo

Bản demo theo đề tài đặt phòng học thông minh tích hợp chatbot, QR và mô phỏng IoT.

## Chạy trên Windows / PowerShell

Cần Python 3.9 trở lên. Trong PowerShell, chuyển vào thư mục này và chạy:

```powershell
py -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m uvicorn app:app --reload
```

Không cần kích hoạt `.venv` bằng `Activate.ps1`. Mở http://127.0.0.1:8000 và đăng nhập bằng một tài khoản demo:

| Vai trò | Tên đăng nhập | Mật khẩu |
|---|---|---|
| Người dùng | `user` | `demo123` |
| Administrator | `admin` | `admin123` |

## Tính năng

- Đăng nhập demo phân vai User/Administrator. Sau khi đặt phòng, người dùng có thể xem QR check-in và tải ảnh QR PNG về máy; booking CONFIRMED trong danh sách gần đây cũng mở lại QR để tải.
- User tìm phòng, chọn ngày/giờ và thời lượng, đặt trực tiếp hoặc mở bong bóng chat nổi ở góc dưới bên phải. Chatbot chào người dùng mới, có gợi ý hỏi về dịch vụ, loại phòng, bảng giá hoặc bắt đầu đặt; người dùng quen có thể nhập thẳng yêu cầu. Chatbot hỏi đủ số người, ngày tương lai, giờ và thời lượng; ngày quá khứ bị từ chối. Khi chatbot tạo booking sau khi user xác nhận, QR hiện trong popup. QR cũng có nút mở lại từ booking chưa check-in.
- Thẻ bốn phòng dùng ảnh chụp phòng học, phòng họp và phòng máy từ Unsplash; nếu ảnh mạng lỗi, thẻ tự dùng ảnh SVG dự phòng trong `static/images`.
- Chatbot hiểu ngày như `29/09/2026`, `2026-09-29`, `ngày 29 tháng 9`, hôm nay/ngày mai và thứ trong tuần; thời lượng từ 1 phút (có thể ghi `2p` để test) đến 12 tiếng, ví dụ `90 phút`, `2 tiếng`, `2 tiếng 30 phút`.
- Chatbot trả lời yêu cầu giới thiệu loại phòng bằng danh sách phòng, sức chứa, tiện nghi và giá lấy từ database.
- Booking được chống xung đột bằng transaction SQLite/Firestore và chống gửi lặp bằng idempotency. QR ký HMAC, gắn booking/phòng và hạn dùng; Firestore chỉ lưu SHA-256 của token, thời hạn và trạng thái `ACTIVE/USED/REVOKED/EXPIRED`.
- Thiết bị trong phòng gồm đèn (`lamp`), quạt (`fan`) và loa (`speaker`). Sau khi ESP32 check-in, người đặt dùng mục **Remote thiết bị** trên website để bật/tắt các tiện ích trong booking. ESP32 nhận trạng thái web định kỳ và chỉ điều khiển ngõ ra được booking cấp quyền: Đèn→LED, Quạt→quạt, Loa→relay.
- MQTT dùng cho telemetry, trạng thái và lệnh thiết bị. HTTP API tiếp tục hỗ trợ mô phỏng và các thao tác request/response như login, booking, cập nhật phòng.
- Admin dashboard hiển thị occupancy, controller online/offline, trạng thái đèn/quạt/loa, booking và audit log; dữ liệu tự làm mới mỗi 10 giây. Admin có thể khóa/mở thiết bị; thiết bị đã khóa không nhận lệnh bật từ dashboard.
- Admin chỉnh tên phòng, sức chứa, giá riêng; quản lý Đèn, Quạt, Loa, gán theo phòng và đặt phí tiện ích theo giờ. Giá mặc định là Đèn 2.000₫, Quạt 3.000₫, Loa 5.000₫/giờ; Admin có thể đổi. Khi đặt, tổng tiền = tiền phòng theo giờ + phí từng tiện ích đã chọn theo thời lượng. Booking lưu cả tiền phòng, phí tiện ích và tổng tiền. SQLite/Firebase lưu danh mục tiện ích riêng khỏi document phòng.

## API chính

- `POST /api/auth/login`, `POST /api/auth/register`, `GET /api/auth/me`
- `GET /api/health` báo đang dùng `firestore` hay SQLite local.
- `GET /api/rooms`, `GET /api/amenities`, `GET /api/availability?start=...&end=...&people=...&amenities=id1,id2`
- `POST /api/bookings`, `GET /api/bookings`, `POST /api/bookings/{id}/cancel`
- `POST /api/chat` với `{ "message": "phòng 4 người ngày mai lúc 14h trong 2 tiếng", "session_id": "demo" }`
- `GET /api/qr/image?token=...`, `POST /api/qr/validate`
- `GET/POST /api/bookings/{booking_id}/remote` cho người đặt điều khiển tiện ích đã đặt sau khi check-in; giao diện nằm trong mục **Remote thiết bị**.
- `POST /api/iot/qr/validate` dùng cho ESP32; cần header `X-Device-Key` khớp biến môi trường `IOT_DEVICE_KEY`, body `{ "token": "...", "selected_room_id": 1 }`. Backend chỉ check-in nếu QR thuộc phòng đang chọn; response có `control_mask` theo tiện ích đã đặt.
- `POST /api/iot/room-state` nhận cùng token và khóa thiết bị, chỉ trả trạng thái web cho booking đã check-in và còn hiệu lực. ESP32 gọi định kỳ để đồng bộ thao tác Bật/Tắt trên mục Remote thiết bị.
- `GET /api/iot/rooms` trả danh sách phòng cho nút chọn phòng trên ESP32; endpoint cần `X-Device-Key`.
- `POST /api/iot/telemetry` nhận HTTP telemetry mô phỏng; payload có thể gồm `devices: {"lamp": true, "fan": false, "speaker": true}`.
- `POST /api/admin/rooms/{id}/devices` để Admin cập nhật trạng thái thiết bị; backend gửi lệnh MQTT nếu có broker, nếu không thì cập nhật mô phỏng HTTP.
- `GET /api/admin/bookings`, `GET /api/admin/audit`, `GET /api/admin/devices`, `GET/PATCH /api/admin/amenities`, `PUT /api/admin/rooms/{id}/amenities`, `PATCH /api/admin/rooms/{id}`, `PATCH /api/admin/devices/{room_id}/{device}`

Ngày giờ API dùng ISO 8601. Khi chưa đặt credential Firebase, app dùng SQLite local. Khi có credential, Firestore là nguồn dữ liệu chính. Lần khởi động đầu tạo dữ liệu mẫu nếu cần và nhập các bản ghi SQLite hiện có mà chưa tồn tại trên Firestore. Các lần sau không ghi đè cấu hình cloud. `QR_SECRET` và `ROOM_DB` là biến tùy chọn.

### ESP32-S3 quét QR và xác thực qua backend

Đặt `IOT_DEVICE_KEY` thành một chuỗi bí mật dài trên backend, khởi động lại dịch vụ, rồi xem [hướng dẫn firmware ESP32](firmware/esp32s3-qr/README.md). Một nút trên board chuyển phòng và in tên phòng lên Serial Monitor; backend chỉ chấp nhận QR khớp phòng đang chọn. Sau check-in, ESP32 đồng bộ trạng thái từ **Remote thiết bị** qua `/api/iot/room-state`. Không đưa khóa backend vào JavaScript của website hay chia sẻ công khai sketch đã điền khóa. Dùng URL HTTPS cho backend.

### Cấu hình Firebase/Firestore

Firestore dùng các collection theo loại dữ liệu: `users`, `rooms`, `amenities`, `room_amenities`, `devices`, `bookings`, `qr_tokens`, `booking_events`, `device_logs`, `idempotency`, `audit` và `app_meta`. `rooms` giữ trạng thái mới nhất để giao diện đọc nhanh; lịch sử sự kiện booking, QR và telemetry được lưu riêng. `room_amenities` là bảng liên kết chuẩn, còn `amenity_ids` trong phòng là bản tóm tắt để tra phòng nhanh. `app_meta` chỉ giữ cấu hình/mốc migration, không giữ danh mục tiện ích nữa. Dữ liệu cũ được chuẩn hóa bằng script có xem trước và backup; xem [Hướng dẫn Firebase](docs/FIREBASE_UPLOAD.md). `/api/health` báo kết nối Firestore sau khi app khởi động.

## MQTT cho thiết bị

Đặt các biến môi trường sau để kết nối broker. Nếu `MQTT_BROKER` chưa được đặt, app chạy demo HTTP mà không cần MQTT.

| Biến | Ý nghĩa |
|---|---|
| `MQTT_BROKER` | Hostname broker, ví dụ hostname cấp bởi MQTT service |
| `MQTT_PORT` | Cổng broker; mặc định 8883 khi TLS bật, nếu không là 1883 |
| `MQTT_TLS` | `true` bật TLS (mặc định), `false` cho kết nối không TLS |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | Tài khoản broker (nếu broker yêu cầu) |
| `MQTT_CLIENT_ID` | Client ID backend, mặc định `smart-room-backend` |

Topic dùng tiền tố `rooms/{room_id}`; tên thiết bị là `lamp`, `fan`, `speaker`:

| Topic | Hướng | Nội dung |
|---|---|---|
| `rooms/{room_id}/telemetry` | Controller → backend | Telemetry tổng hợp: `{"online":true,"occupied":true,"devices":{"lamp":true,"fan":false,"speaker":true}}` |
| `rooms/{room_id}/status` | Controller → backend | Trạng thái phòng/thiết bị hiện tại, cùng định dạng JSON |
| `rooms/{room_id}/command` | Backend → controller | Lệnh thiết bị: `{"command_id":"…","devices":{"lamp":true,"fan":true,"speaker":true},"at":"…"}` |
| `rooms/{room_id}/devices/{device}/status` | Controller → backend | Trạng thái riêng, ví dụ `rooms/1/devices/lamp/status` với `{"on":true}` |
| `rooms/{room_id}/devices/{device}/command` | Dành cho lệnh riêng từng thiết bị | Có thể dùng khi triển khai controller; demo hiện gửi lệnh nhóm trên topic `/command` để tránh thiết bị nhận lặp lệnh |

Backend đăng ký nhận ba loại topic telemetry/status ở trên; lệnh nhóm gửi QoS 1, không retained. Controller cần đăng ký subscribe `rooms/+/command` và phản hồi status sau khi thực thi lệnh. Ví dụ telemetry có thể gửi định kỳ mỗi 5–10 giây hoặc mỗi khi trạng thái thay đổi.

## Kết nối chatbot với Groq

Chatbot dùng model `openai/gpt-oss-20b` qua Groq Chat Completions API. Các câu mẫu như chào hỏi, dịch vụ, bảng giá, loại phòng và cú pháp booking quen thuộc vẫn được xử lý nội bộ. Khi người dùng diễn đạt yêu cầu đặt phòng tự nhiên hoặc bằng tiếng Anh, Groq trích xuất số người, ngày, giờ, thời lượng, tiện ích và loại phòng; app dùng dữ liệu thật để kiểm tra phòng trống, tính giá và vẫn yêu cầu xác nhận trước khi tạo booking. AI không tự bịa tình trạng phòng, giá hoặc tự xác nhận giao dịch. Câu hỏi kiến thức chưa có mẫu cũng được gửi tới Groq để trả lời.

1. Tạo API key trong [Groq Console](https://console.groq.com/keys). Giữ tài khoản ở Free tier nếu không muốn dùng gói trả phí. Không gửi key qua chat, không đặt vào mã nguồn hoặc trình duyệt.
2. Local PowerShell, chỉ áp dụng cho cửa sổ hiện tại:

```powershell
$env:GROQ_API_KEY = "dán-key-của-bạn"
.venv\Scripts\python.exe -m uvicorn app:app --reload
```

3. Trên Render → dịch vụ web → **Environment**, tạo `GROQ_API_KEY` dưới dạng Secret. `GROQ_MODEL` mặc định trong `render.yaml` là `openai/gpt-oss-20b`. Redeploy và mở `/api/health`; `ai_provider` cần là `groq`, `ai_enabled` là `true`, `ai_model` là `openai/gpt-oss-20b`.

Groq Free tier có giới hạn request và token theo ngày/phút; khi hết quota, chatbot sẽ chuyển về phản hồi dự phòng. Không nâng tài khoản lên Developer tier nếu muốn tránh tính phí theo token. Xem [danh sách model](https://console.groq.com/docs/models), [giới hạn Free tier](https://console.groq.com/docs/rate-limits) và [thông tin thanh toán](https://console.groq.com/docs/billing-faqs).

## Public lên Render

File `render.yaml` đã có sẵn. Push project lên GitHub, vào Render chọn **New → Blueprint**, kết nối repo và chọn branch. Nếu project nằm trong thư mục con, đặt Root Directory thành `outputs/smart-room-demo` (hoặc đường dẫn thực tế chứa `render.yaml`). Render sẽ dùng build/start command và tạo `QR_SECRET` tự động. Sau khi deploy xong, mở URL `onrender.com` do Render cấp.

Nếu chưa cấu hình credential Firestore, Render chạy SQLite trên filesystem tạm nên booking và cấu hình có thể mất khi spin down/restart/deploy. Khi `FIREBASE_SERVICE_ACCOUNT_JSON` đã được cấu hình hợp lệ, dữ liệu nghiệp vụ được lưu trên Firestore và tồn tại qua các lần deploy.

## Đối chiếu yêu cầu Capstone

Đã có trong demo phần mềm: đăng nhập phân vai demo; tra phòng theo ngày/giờ/thời lượng/sức chứa/Đèn/Quạt/Loa; hội thoại nhiều lượt; booking, trạng thái, hủy, lịch sử sự kiện; chống trùng lịch và idempotency; QR HMAC với kiểm tra chủ booking/phòng/thời hạn/cửa sổ check-in; MQTT topic cho telemetry/status/command; giao diện quản trị occupancy, online/offline, thiết bị, cấu hình phòng/giá, cấu hình khóa thiết bị và audit; tự đánh dấu `NO_SHOW`, hoàn tất booking và tắt trạng thái thiết bị mô phỏng. Firestore tách lịch sử QR, booking và thiết bị; migration tạo backup trước khi chuẩn hóa.

Các hạng mục chưa thể hoàn tất chỉ bằng demo web:

1. **Phần cứng:** đã có sketch ESP32-S3 quét QR, gửi backend và điều khiển LED/quạt/relay theo tiện ích booking; chưa có cảm biến PIR, watchdog, FSM đầy đủ, xác nhận lệnh phần cứng hoặc kiểm chứng trên board thật. Backend nhận/gửi MQTT khi cấu hình broker.
2. **Chatbot AI:** dùng Groq `openai/gpt-oss-20b` để trả lời câu hỏi chưa có mẫu; các câu hỏi booking và dữ liệu phòng vẫn do code cục bộ xử lý. Cần đặt `GROQ_API_KEY` trong Render Secret.
3. **Kiểm thử nghiệm thu:** chưa chạy bộ 100 câu tiếng Việt, thử đặt đồng thời tải cao, đo thời gian QR dưới 2 giây, thử ngắt mạng/khôi phục với controller thật, hoặc xác minh quyền trên deployment Render/Firestore. Các mục này cần môi trường nghiệm thu và thiết bị/broker thật; không nên coi mô phỏng local là bằng chứng đã đạt.
4. **Tài khoản:** user/admin demo vẫn được định nghĩa trong app; tài khoản đăng ký được lưu trong `users` với mật khẩu đã băm. Phiên đăng nhập nằm trong RAM, chưa dùng Firebase Authentication. Không dùng tài khoản demo cho dữ liệu người dùng thật.

Nếu không dùng Git trên máy, giải nén ZIP rồi vào repo GitHub trên trình duyệt → **Add file → Upload files**, tải các file đã cập nhật lên đúng thư mục project và chọn **Commit changes**; Render sẽ tự deploy theo cấu hình repo. Không upload `.venv`, `rooms.db`, `__pycache__` hoặc JSON service account. Nếu deploy Firestore, giữ nguyên Secret File/biến môi trường Firebase ở Render và kiểm tra lại `/api/health` sau deploy.

Các chỉnh sửa trong bản này mới được kiểm tra cú pháp Python và JavaScript; chưa kết nối Firestore/broker thật để kiểm chứng hành vi trên dịch vụ.
