# Prompt cho Claude Code: xây giao diện HoSoDiAn

Cách dùng: mở Claude Code trong thư mục `HoSoDiAn_Toolkit`, dán toàn bộ phần bên dưới đường kẻ. Muốn duyệt từng bước, thêm ở cuối: "Trình bày kế hoạch và cấu trúc file trước, chờ tôi đồng ý rồi mới viết code".

---

Bạn đang ở trong thư mục HoSoDiAn_Toolkit: bộ công cụ sản xuất video pixel art "Hồ Sơ Dị Án". Hãy đọc README.md, config.json, jobs_ep01.json, effects_ep01.json, gen_images.py, make_video.py trước khi làm.

## Mục tiêu

Xây một giao diện web chạy cục bộ để xem, duyệt và tạo lại ảnh/clip theo từng cảnh, thay cho việc gõ lệnh.

## Công nghệ

- Backend: FastAPI + uvicorn, đặt trong thư mục `ui/` (`ui/app.py`). Chạy bằng `python ui/app.py`, tự mở http://localhost:8800.
- Frontend: một file `ui/static/index.html`, JavaScript thuần, không bước build, không framework nặng. CSS tự viết, giao diện tối, phong cách pixel/RPG nhẹ nhàng.
- Thêm fastapi, uvicorn vào requirements.txt. Chạy được trên Windows và macOS.
- Toàn bộ chữ trên giao diện bằng tiếng Việt.

## Dữ liệu có sẵn (không đổi định dạng)

- `jobs_ep01.json`: "assets" (nhân vật, địa điểm, góc cận, đạo cụ) và "scenes" (S01…S65, kể cả ảnh phụ như S02_end, S11_b, S35_b). Mỗi việc có id, kind, base, refs, chars, prompt.
- `effects_ep01.json`: 66 cảnh, mỗi cảnh có scene, type (NỀN/HĐ/TƯ THẾ/LD/CẬN/UI), duration, seq, fx, dialog, clue, ui.
- Ảnh: `out/images/S*.png`, `assets/characters`, `assets/locations`, `assets/views`, `assets/props`. Clip: `out/clips/S*.mp4`. Nhật ký gọi API: `out/gen_log.csv`.

## Tính năng

1. **Trang Cảnh (mặc định):** lưới 66 cảnh theo thứ tự, mỗi ô hiện ảnh thu nhỏ, số cảnh, loại cảnh, huy hiệu trạng thái (Chưa có ảnh / Có ảnh / Đạt / Làm lại) và dấu đã có clip hay chưa. Bộ lọc theo loại cảnh, trạng thái, và theo địa điểm gốc (base).
2. **Chi tiết cảnh** (bấm vào ô):
   - Ảnh chính cỡ lớn; nếu cảnh có nhiều ảnh trong "seq" hoặc ảnh phụ (_b, _end) thì hiện dạng tab.
   - Nút bật/tắt "Xem dạng pixel cuối": hiển thị ảnh thu về 320×180 rồi phóng Nearest Neighbor, đúng như lúc dựng.
   - Dải ảnh tham chiếu đã dùng: ảnh base, refs, bảng nhân vật CHAR_* trong "chars".
   - Prompt hiển thị trong ô sửa được; nút "Lưu prompt" ghi lại vào jobs_ep01.json (tạo bản sao lưu `jobs_ep01.backup-<thời gian>.json` trước mỗi lần ghi).
   - Trình phát clip nếu đã có `out/clips/<cảnh>.mp4`; hiện duration và fx, sửa được và lưu vào effects_ep01.json (cũng sao lưu trước).
   - Nút: "Đạt", "Làm lại", "Tạo lại ảnh", "Dựng lại clip".
3. **Tạo lại ảnh:** gọi `python gen_images.py --force --ids <id>` bằng subprocess. Trước khi gọi, chép ảnh cũ sang `out/images/_history/<id>_<YYYYMMDD-HHMMSS>.png`. Trước khi chạy, hiện hộp xác nhận ghi rõ số ảnh sẽ tạo và chi phí ước tính (số ảnh × price_per_image_usd trong config.json). Nếu ảnh này là base của ảnh khác (ví dụ S09 là base của S10), cảnh báo và đề nghị tạo lại cả các ảnh phụ thuộc.
4. **Lịch sử và so sánh:** trong chi tiết cảnh, liệt kê các phiên bản trong _history; chế độ so sánh song song (bản hiện tại và một bản cũ) có thanh trượt; nút "Khôi phục bản này".
5. **Dựng lại clip:** gọi `python make_video.py --scenes <cảnh>`. Nút "Dựng bản nháp toàn tập" gọi `python make_video.py --roughcut`.
6. **Trang Tài sản:** các tab Nhân vật, Địa điểm, Góc cận, Đạo cụ; mỗi tài sản xem lớn, sửa prompt, tạo lại (cùng cơ chế sao lưu và xác nhận như trên), kèm danh sách các cảnh đang dùng tài sản đó.
7. **Hàng đợi và log:** mọi lệnh chạy tuần tự trong một hàng đợi, không chạy song song. Một khung log ở cuối màn hình hiện đầu ra của lệnh theo thời gian thực (Server-Sent Events). Có thể chọn nhiều cảnh rồi "Tạo lại ảnh hàng loạt".
8. **Trang Tổng quan:** số ảnh đã có / còn thiếu, số cảnh Đạt / Làm lại, số clip đã dựng, số lần gọi API và chi phí ước tính đọc từ out/gen_log.csv, nhà cung cấp và model đang dùng trong config.json.
9. **Phím tắt trong chi tiết cảnh:** ← → chuyển cảnh, A = Đạt, R = Làm lại, P = bật/tắt xem dạng pixel, Esc = đóng.

## Lưu trạng thái

Trạng thái duyệt (Đạt/Làm lại, ghi chú ngắn) lưu ở `out/review_status.json` theo id ảnh.

## Ràng buộc

- Không thay đổi logic của gen_images.py và make_video.py; CLI cũ vẫn phải chạy được như trước. Nếu cần tái sử dụng hàm, chỉ import, không sửa hành vi.
- Không bao giờ hiển thị hoặc ghi log API key.
- Không xóa file ảnh nào; thay thế luôn đi kèm sao lưu vào _history.
- Phục vụ ảnh từ ổ đĩa có kèm tham số chống cache (ví dụ `?v=<mtime>`) để thấy ngay ảnh mới.
- Chỉ lắng nghe trên 127.0.0.1.

## Kiểm tra trước khi báo xong

- Tạo vài ảnh giữ chỗ trong out/images để thử; khởi động server, kiểm tra các API trả đúng dữ liệu, giao diện mở được, lưu prompt tạo bản sao lưu, hàng đợi chạy được một lệnh thử (dùng `python gen_images.py --dry-run` thay cho lệnh tốn tiền).
- Cập nhật README.md thêm mục "Giao diện" hướng dẫn cài và chạy.
- Xóa ảnh giữ chỗ sau khi kiểm tra.
