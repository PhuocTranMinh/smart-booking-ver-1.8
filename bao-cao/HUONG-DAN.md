# Hệ thống cho thuê phòng học

Bản báo cáo từ bìa đến hết Chương 3. Mở main.tex ở thư mục gốc. Dùng pdfLaTeX với BibTeX và kiểu IEEEtran. Nếu dùng Overleaf, tải gói source ZIP lên dưới dạng project mới và chọn pdfLaTeX.

Trên máy có TeX Live hoặc MiKTeX với bộ font tiếng Việt T5 (vntex), TikZ và các gói trong phần đầu main.tex, chạy:

    latexmk -pdf -interaction=nonstopmode -halt-on-error main.tex

Nếu thiếu latexmk, chạy lần lượt pdflatex main.tex, bibtex main, pdflatex main.tex, pdflatex main.tex. Kết quả là main.pdf.

Ba chương nằm trong chapters. Biểu mẫu nằm trong repository. Các lưu đồ dùng TikZ ngay trong chapter3.tex. Hai khung TODO trong chương này dành cho ảnh thật của giao diện tra cứu và đề xuất chatbot. File TAILIEUTHAMKHAO.bib liệt kê các nguồn nội bộ đã sử dụng.

Bản này dùng bìa, lề, mã hóa T5 và cách đánh số trang của mẫu. Đã cập nhật MSSV ghi trực tiếp ở hai bìa, bỏ lệnh nạp bộ macro toán của đề tài cũ và bỏ gói subfigure cùng chức năng với subcaption. Định danh liên kết PDF được tạo riêng cho các trang có số hiển thị trùng. Lớp book bỏ qua tùy chọn 13.5pt trong nguyên mẫu. Báo cáo giữ cách xử lý này để bảo toàn cỡ chữ thực tế của mẫu.

Ngày thực hiện và tháng trên bìa lấy từ mẫu theo yêu cầu. Số điện thoại sinh viên và kết quả kiểm tra tương đồng để trống cho đến khi có thông tin chính thức. Tên tiếng Anh “Study Room Rental System” là bản dịch của tên đề tài. Giấy cam đoan và các phiếu chưa ký.
