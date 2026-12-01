# Bộ công cụ Hồ Sơ Dị Án: ảnh bằng Gemini API, video bằng code

Hai lệnh chính:
- `gen_images.py`: đọc `jobs_ep01.json`, gọi Gemini API (Nano Banana) tạo ảnh, luôn đính kèm bảng nhân vật để giữ nhất quán.
- `make_video.py`: đọc `effects_ep01.json`, biến ảnh tĩnh thành clip pixel 1920×1080 (đèn chập chờn, sương, khói, nước nhỏ giọt, hộp thoại, ô manh mối, màn hình game) và ghép bản dựng nháp có giọng đọc.

## 1. Cài đặt (một lần)

1. Cài **Python 3.10+** và **ffmpeg**:
   - Windows: `winget install Python.Python.3.12` và `winget install Gyan.FFmpeg`
   - macOS: `brew install python ffmpeg`
2. Mở terminal trong thư mục này, chạy: `pip install -r requirements.txt`
3. Tạo API key tại https://aistudio.google.com/apikey và bật thanh toán cho dự án (tạo ảnh qua API tính phí theo ảnh).
4. Đặt API key vào biến môi trường:
   - Windows (PowerShell): `setx GEMINI_API_KEY "khóa-của-bạn"` rồi mở lại terminal
   - macOS: thêm `export GEMINI_API_KEY="khóa-của-bạn"` vào `~/.zshrc` rồi mở lại terminal
5. Kiểm tra tên model: `python gen_images.py --list-models`. Nếu không thấy `gemini-3.1-flash-image`, sửa `image_model` trong `config.json` theo tên Nano Banana có trong danh sách.

## 1b. Dùng key ShopAIKey (cấu hình mặc định hiện tại)

`config.json` đang đặt `"provider": "shopaikey_native"`: script dùng thư viện Google chính thức nhưng trỏ tới máy chủ `https://api.shopaikey.com`. Ảnh gốc và bảng nhân vật được gửi thẳng từ máy bạn, không cần tải lên mạng.

- Đặt key: Windows `setx SHOPAIKEY_API_KEY "sk-..."`; macOS thêm `export SHOPAIKEY_API_KEY="sk-..."` vào `~/.zshrc`. Mở lại terminal.
- Kiểm tra tên model ảnh: `python gen_images.py --list-models`, rồi sửa `native_model` trong `config.json` nếu tên khác `gemini-3.1-flash-image`.
- Nếu chế độ trên báo lỗi model hoặc không trả ảnh, chuyển sang REST của ShopAIKey: đặt `"provider": "shopaikey_rest"` (model `nano-banana-2.1`, gọi `/images/google/generations`, tối đa 5 ảnh tham chiếu mỗi lần).
- `image_size` mặc định `1K` là đủ, vì mọi ảnh đều được thu về lưới 320×180 khi dựng.
- Sửa `price_per_image_usd` theo giá trên ShopAIKey để `--dry-run` ước tính đúng.
- Muốn dùng key Google trực tiếp: đặt `"provider": "google"` và biến `GEMINI_API_KEY`.

### Tạo ảnh bằng Codex ImageGen

Trong bàn dựng, chọn **Tạo lại ảnh → Model tạo ảnh → Codex ImageGen**, rồi xác nhận.
Bàn dựng gọi công cụ ImageGen tích hợp qua Codex CLI trên máy chạy server. Cần có
lệnh `codex` trong PATH và đăng nhập bằng tài khoản ChatGPT qua `codex login`.
Lượt tạo dùng hạn mức của tài khoản đó. Bảng chi phí USD của bàn dựng chỉ cộng phí API ảnh.

Mỗi ảnh dùng một phiên Codex riêng. Bàn dựng gửi prompt kèm ảnh nền, tham chiếu và
bảng nhân vật theo thứ tự của công việc, rồi lưu PNG về đúng tài sản hoặc tập phim.
Ví dụ, khi tạo cảnh `S01` của tập 02, ImageGen nhận ảnh `LOC_CAN_EP02` trong cuộc
trò chuyện của cảnh đó. Khi tạo chính `LOC_CAN_EP02`, ImageGen chỉ nhận prompt vì
công việc này không khai báo ảnh đầu vào.
Để đặt làm mặc định, dùng **Tổng quan → Cài đặt tạo ảnh**. Có thể chạy thử từ CLI
bằng `python gen_images.py --provider codex_imagegen --episode ep02 --ids S01 --dry-run`.

### Tạo ảnh local bằng Z-Image Turbo

Z-Image hiện tạm tắt. Để bật lại, đặt `z_image.enabled` thành `true` trong `config.json`.

Trong bàn dựng, chọn **Tạo lại ảnh → Model tạo ảnh → Z-Image Turbo (local)**.
Để dùng cho các lượt sau, vào **Tổng quan → Cài đặt tạo ảnh**, chọn Z-Image rồi lưu model mặc định.
Mỗi lượt chạy dùng GPU trên máy, phí API bằng 0. Có thể chọn lại model ShopAIKey trong cùng danh sách.

Bản cài trên máy dùng `sd-cli.exe` và trọng số GGUF trong `E:\webdich\zimage-runtime`,
nằm cạnh mã nguồn `E:\webdich\Z-Image`. CLI được gọi trực tiếp khi đến lượt trong hàng đợi.
Nếu di chuyển bộ chạy, sửa `z_image.runtime_dir` trong `config.json` hoặc đặt biến môi trường
`Z_IMAGE_RUNTIME` trỏ tới thư mục chứa `sd-cli.exe` và `models`.

Z-Image dùng prompt và dùng `base` làm ảnh khởi đầu nếu công việc có ảnh nền.
Với công việc có thêm `refs` hoặc `chars`, giao diện liệt kê các ảnh sẽ bỏ qua
và cho phép xác nhận chỉ dùng prompt và ảnh nền. Chọn ShopAIKey khi cần dùng đủ bảng nhân vật hoặc nhiều ảnh tham chiếu.

```powershell
python gen_images.py --provider z_image --ids LOC_02 --dry-run
python gen_images.py --provider z_image --ids LOC_02
```

Trên CLI, thêm `--z-image-base-only` khi đồng ý bỏ qua các tham chiếu bổ sung.

## 2. Quy trình một tập

| Bước | Lệnh | Ghi chú |
|---|---|---|
| Xem trước việc và chi phí | `python gen_images.py --dry-run` | Không gọi API, không tốn tiền |
| Tạo tài sản còn thiếu | `python gen_images.py --only assets` | 4 nhân vật, địa điểm, góc cận, đạo cụ (khoảng 30 ảnh) |
| **Soát tài sản** | Mở `assets/` | Quan trọng nhất: tài sản sai sẽ lan ra mọi cảnh. Ảnh nào chưa đạt: `python gen_images.py --force --ids CHAR_HON` |
| Tạo ảnh cảnh theo cụm | `python gen_images.py --only scenes --from S13 --to S24` | Ảnh lưu ở `out/images/` |
| Xem nhanh | `python gen_images.py --review` | Tạo bảng ghép `out/review_01.png`… |
| Làm lại ảnh lỗi | `python gen_images.py --force --ids S14,S17` | |
| Dựng clip | `python make_video.py` | Clip lưu ở `out/clips/`, cảnh thiếu ảnh sẽ được bỏ qua và báo lại |
| Dựng lại vài cảnh | `python make_video.py --scenes S14,S15` | |
| Bản dựng nháp | `python make_video.py --roughcut` | Ghép mọi clip + `audio/narration.mp3` thành `out/roughcut_ep01.mp4` |

Ảnh cảnh có thứ tự phụ thuộc (ví dụ S10 chỉnh từ S09, S02_end chỉnh từ S02), nên chạy theo thứ tự số cảnh. Nếu tạo lại một ảnh gốc, nhớ tạo lại cả các ảnh chỉnh từ nó.

### Quản lý nhiều tập

Trong giao diện, bấm **Tạo tập** và nhập tên. Dùng **Thêm cảnh** để nhập prompt, chọn ảnh nền và nhân vật tham chiếu, hoặc tạo thẻ chữ hay dùng lại ảnh có sẵn. Nếu nhập prompt khung cuối, hai khung chia đều thời lượng cảnh. Dùng **Tải lời kể MP3** để nạp bản thu, chọn thời lượng theo các mốc lời kể và bấm **Dựng bản nháp toàn tập**. Bộ chọn **Tập phim** ở đầu trang mở lại tập bất kỳ.

Từ tập 02, nội dung nằm trong `episodes/ep02/`, gồm `jobs.json`, `effects.json`, `audio/` và `out/`. Các tập dùng chung `assets/` và cấu hình nhà cung cấp. Trong terminal, dùng `python gen_images.py --episode ep02 --dry-run` để xem các việc cần tạo và `python make_video.py --episode ep02 --roughcut` để dựng nháp. Bỏ `--episode` sẽ dùng tập 01 với các đường dẫn cũ.

## 3. Sửa nội dung

- **Prompt:** `jobs_ep01.json`. Mỗi việc có `base` (ảnh được chỉnh sửa), `refs` (ảnh tham chiếu thêm), `chars` (bảng nhân vật đính kèm) và `prompt`.
- **Hiệu ứng và thời lượng:** `effects_ep01.json`. Mỗi cảnh có `duration` (giây), `seq` (chuỗi ảnh và tỷ lệ thời gian), `fx` (danh sách hiệu ứng), `dialog`, `clue`, `ui`. Danh sách hiệu ứng ghi ở đầu file `make_video.py`.
- **Cấu hình chung:** `config.json` (model, giá ước tính, tốc độ chữ chạy, đường dẫn giọng đọc). Đặt `remove_corner_logo` thành `true` nếu dùng ảnh tải từ Flow có logo (cần `pip install opencv-python`).

## 4. Thư mục

```
assets/characters  bảng nhân vật CHAR_*.png (đã có 7 nhân vật chính)
assets/locations   địa điểm LOC_*.png (đã có 8 địa điểm)
assets/views       góc cận VIEW_*, FLASH_*
assets/props       đạo cụ PROP_*
assets/fonts       font chữ cho hộp thoại và màn hình game
audio/             giọng đọc
out/images         ảnh cảnh S01…S65
out/clips          clip từng cảnh
```

## 5. Lưu ý

- Mỗi lần gọi API là một ảnh tính phí; `--dry-run` luôn cho biết số ảnh sắp tạo trước khi chạy thật. Nhật ký mọi lần gọi lưu ở `out/gen_log.csv`.
- Bản dựng nháp dùng để kiểm tra nhịp hình với giọng đọc; nhạc nền, tiếng động và căn chỉnh cuối cùng làm trong phần mềm dựng.
- Màn hình UI và hộp thoại là bản cơ bản; có thể thay bằng thiết kế riêng sau.

## 6. Giao diện

Giao diện tiếng Việt chạy cục bộ bằng FastAPI, không cần Node.js hay bước build.
Trong thư mục `HoSoDiAn_Toolkit`, dùng Python 3.10+:

```bash
python -m pip install -r requirements.txt
python ui/app.py
```

Trình duyệt tự mở **http://localhost:8800**. Server chỉ lắng nghe trên
`127.0.0.1:8800`; giữ terminal mở khi sử dụng. Nếu không muốn tự mở trình duyệt,
chạy `python ui/app.py --no-browser`. Dừng bằng `Ctrl+C`.
Sau khi cập nhật mã, dừng phiên server cũ bằng `Ctrl+C`, chạy lại
`python ui/app.py` rồi tải lại trang. Nếu cổng 8800 đang được sử dụng,
hãy dừng phiên cũ trước khi chạy phiên mới.
FFmpeg phải có trong PATH để dựng clip. Đặt `SHOPAIKEY_API_KEY` hoặc
`GEMINI_API_KEY` trong môi trường của terminal trước khi chạy nếu cần tạo ảnh.
Với ShopAIKey, cũng có thể lưu dòng `SHOPAIKEY_API_KEY=<key>` trong `.env.local`
cạnh `config.json`. Trường `shopaikey.key_env` chỉ chứa tên biến môi trường.
Chỉ xem, sửa, duyệt ảnh và chạy thử không cần API key.

- **Cảnh:** lưới đủ 66 cảnh, lọc theo loại, trạng thái hoặc địa điểm gốc; chọn
  nhiều cảnh để tạo lại ảnh hàng loạt. Cảnh dùng lại tài sản mở đúng ảnh được
  tham chiếu; cảnh UI được vẽ bằng code, không cần gọi API tạo ảnh.
- **Chi tiết:** chọn tab ảnh phụ, xem lưới pixel 320×180, xem tham chiếu,
  lưu prompt, ghi chú, thời lượng và hiệu ứng. Phím tắt: `←`/`→` chuyển cảnh,
  `A` đánh dấu Đạt, `R` đánh dấu Làm lại, `P` bật/tắt pixel, `Esc` đóng.
  Phím tắt không kích hoạt trong ô nhập liệu.
- **Tài sản:** xem nhân vật, địa điểm, góc cận, đạo cụ và các cảnh sử dụng chúng.
  Với tài sản nhập sẵn chưa có prompt, nhập rồi lưu mô tả để thêm công việc tạo
  ảnh vào danh sách hiện có.
- **Tạo lại ảnh:** luôn có hộp xác nhận số ảnh và chi phí, tính cả ảnh phụ mà
  CLI tự chọn (ví dụ `S02_end` khi chọn `S02`). Với ShopAIKey, chọn model
  Gemini Image, Nano Banana hoặc GPT Image ngay trong hộp này. Danh sách ưu tiên
  model có trong danh sách của key, rồi sắp theo đơn giá. Model vừa bị ShopAIKey
  báo không có kênh sẽ tạm bị chặn. Nếu đổi gói của key, bấm **Tải lại danh sách**
  để kiểm tra lại quyền dùng model. Nút này đọc các model của key và giá theo
  lượt có trên [bảng giá công khai](https://shopaikey.com/models). Nếu giá chưa
  có hoặc khác gói đang dùng, lưu **Đơn giá theo gói của tôi** theo USD/ảnh.
  Đổi model hoặc đơn giá sẽ cập nhật dự toán. Có thể chọn tạo lại cả ảnh phụ
  thuộc. Cần tạo các tham chiếu còn thiếu trước; không chạy tác vụ trả phí khi
  thiếu tham chiếu. Khi prompt/cấu hình thay đổi sau dự toán, cần xác nhận lại.
- **Lịch sử:** ảnh cũ được chép vào `out/images/_history/` trước khi thay thế,
  kể cả ảnh tài sản. So sánh song song hoặc bằng thanh trượt; khôi phục cũng
  sao lưu bản hiện tại. Ảnh tạo lại/khôi phục trở về trạng thái chưa duyệt.
- **Hàng đợi:** mọi lệnh chạy lần lượt; nhật ký cập nhật trực tiếp qua SSE.
  Nút **Chạy thử miễn phí** chạy `gen_images.py --dry-run`. Hàng đợi và nhật ký
  giao diện chỉ tồn tại trong phiên server; chờ tác vụ xong trước khi đóng.
  Không chạy thêm CLI tạo ảnh bên ngoài khi hàng đợi đang hoạt động.
- **Tổng quan:** tiến độ ảnh/clip, kết quả tạo ảnh và chi phí dự kiến từ
  `out/gen_log.csv`. Trong khung **Nhà cung cấp & chi phí**, bấm **Cài đặt tạo ảnh**
  để kiểm tra trạng thái nạp key, chỉnh đơn giá và lưu model mặc định cho giao diện.
  **Tải lại danh sách** kiểm tra riêng danh sách chung và Gemini Image. Kết quả
  cho biết đường nào kết nối được và có bao nhiêu model tạo ảnh được liệt kê.
  CSV chỉ ghi kết quả cuối mỗi công việc, không ghi mọi lần
  gọi lại API. Dự toán cộng đơn giá đã xác nhận của từng ảnh thành công.
  Với bản ghi cũ không có đơn giá riêng, giao diện dùng giá mặc định trong
  cấu hình.

Prompt và hiệu ứng được sao lưu thành `*.backup-<thời gian>.json` trước mỗi lần
lưu. Hai CLI vẫn dùng cấu hình mặc định khi chạy với các lệnh cũ. Trạng thái duyệt và ghi
chú nằm trong `out/review_status.json` theo ID ảnh; cảnh dùng chung ảnh cũng
dùng chung trạng thái. Cảnh UI dùng ID cảnh để lưu trạng thái.

### Kiểm thử giao diện

```bash
python -m pip install httpx
python -m unittest discover -s ui/tests -v
```

Các bài kiểm thử dùng bản sao dự án trong thư mục tạm, tạo rồi dọn ảnh giữ chỗ,
kiểm tra sao lưu, khôi phục, dự toán, bảo vệ đường dẫn và hàng đợi bằng CLI
`--dry-run` thật. Bài thử thay ảnh dùng script giả trong bản sao tạm, không gọi
API trả phí và không sửa dữ liệu sản xuất.
