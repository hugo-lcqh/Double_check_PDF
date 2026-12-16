# Double Check PDF

Công cụ kiểm tra chéo hợp đồng PDF: so sánh bản gốc trước khi gửi ký với bản được gửi lại, tìm thay đổi văn bản, hình ảnh, liên kết và dấu hiệu chữ ẩn. Giao diện web, CLI, OCR và báo cáo hoạt động **100% cục bộ/offline sau khi cài đặt**, không gửi hợp đồng tới dịch vụ bên ngoài.

Kết quả hỗ trợ rà soát hợp đồng; tỷ lệ văn bản giống nhau không thay thế việc xem hình ảnh, cảnh báo và các kiểm tra chưa hoàn tất.

## Cài đặt trên macOS

Yêu cầu Python **>=3.13**, `uv`; Tesseract cùng dữ liệu `vie` và `eng` nếu cần OCR. Các thư viện Python được khai báo trong [pyproject.toml](pyproject.toml), gồm PyMuPDF, pytesseract, Pillow, FastAPI, Uvicorn, python-multipart và Pydantic. Không cần Node.js hoặc dịch vụ đám mây.

Chạy trong thư mục dự án; các bước tải Python, gói Python và Homebrew cần mạng hoặc nguồn gói đã chuẩn bị sẵn:

```bash
uv venv .venv --python 3.13
uv pip install --python .venv/bin/python -e .
source .venv/bin/activate

brew install tesseract tesseract-lang
tesseract --version
tesseract --list-langs
```

Đảm bảo danh sách ngôn ngữ có cả `vie` và `eng`, và lệnh `tesseract` nằm trong `PATH`. Sau khi cài đủ, ứng dụng không cần mạng Internet để xử lý PDF. Thiếu Tesseract/ngôn ngữ hoặc OCR thất bại sẽ có cảnh báo và dùng văn bản số dự phòng, không được coi là đã kiểm tra đầy đủ.

## Web UI

```bash
pdfcheck serve
# Cách gọi tương đương trong .venv đã kích hoạt:
python -m pdf_checker serve
```

Mở **http://127.0.0.1:8000**. Mặc định chỉ bind loopback `127.0.0.1`, cổng `8000`.

| Cờ `serve` | Mặc định / hành vi |
| --- | --- |
| `--host HOST` | `127.0.0.1`; `localhost` được đổi thành `127.0.0.1` |
| `--port PORT` | `8000`, hợp lệ từ `1` đến `65535` |
| `--allow-non-loopback` | Cho phép bind địa chỉ ngoài loopback; mặc định tắt |
| `-h`, `--help` | Hiện trợ giúp |

Ngay cả khi cho phép bind ngoài loopback, API vẫn kiểm tra Host theo danh sách `localhost`, `127.0.0.1`, `[::1]`, `testserver` (có thể kèm cổng hợp lệ); POST phải cùng origin nếu có header Origin và không được có `Sec-Fetch-Site: same-site/cross-site`.

1. Chọn/kéo thả **Bản PDF Gốc** và **Bản PDF Nhà cung cấp gửi lại**; có nút đổi chỗ và làm mới.
2. Chọn OCR `auto`/`force`/`off` (mặc định `auto`), ngôn ngữ `vie+eng`, phạm vi ảnh `changed_only`/`all`/`none` (mặc định `changed_only`) và DPI `96`/`120`/`150`/`200` (mặc định `120`). Bấm **Bắt đầu đối chiếu hợp đồng**; có thể hủy khi đang xử lý.
3. Xem kết luận, hai chỉ số tương đồng, số thay đổi theo mức rủi ro, bất thường và cảnh báo. Tải JSON hoặc báo cáo HTML độc lập để xem offline.

| Tab | Chức năng |
| --- | --- |
| **Thay đổi & Rủi ro** | Lọc mức độ, trang và tìm từ khóa trong các thay đổi/lý do |
| **So sánh từng ký tự** | Chọn cặp trang, xem song song/gộp dòng, chuyển tới thay đổi trước/sau |
| **Đối chiếu trực quan** | Xem ba ảnh gốc/trả về/overlay hoặc chỉ overlay, phóng to; tải trang theo nhu cầu ở `120`/`150`/`200` DPI (mặc định `150`) |
| **Chữ ẩn & Unicode** | Lọc theo tài liệu và loại bất thường; xem đoạn trích, vị trí và mã Unicode khi có |

Ảnh phủ dùng đỏ cho phần bị xóa, xanh lá cho phần thêm, vàng cam cho phần sửa. Sai khác RGB rất nhỏ có thể được phát hiện dù chưa đủ ngưỡng tô màu; hãy đọc cảnh báo.

`changed_only` vẫn kiểm tra pixel mọi cặp trang, nhưng chỉ đưa kết quả/ảnh cần thiết vào báo cáo; `all` đưa mọi trang vào báo cáo. `none` tắt kiểm tra hình ảnh trong lần so sánh. Tải ảnh theo nhu cầu là thao tác riêng, không tự cập nhật verdict của báo cáo trước đó.

## CLI

```bash
pdfcheck compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --ocr auto --ocr-lang vie+eng --visual --dpi 120 \
  --output-json "bao-cao.json" --output-html "bao-cao.html"

# Chỉ chặn các thay đổi/bất thường từ mức high trở lên theo quy tắc bên dưới:
pdfcheck compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --fail-on high --quiet --output-json "bao-cao.json"

# Chạy qua module; tắt visual khiến kết quả chưa được xác minh đầy đủ:
python -m pdf_checker compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --ocr off --no-visual
```

Hai đối số bắt buộc là `original_pdf` (bản gốc) và `modified_pdf` (bản gửi lại), theo đúng thứ tự.

| Cờ `compare` | Mặc định | Giá trị / ý nghĩa |
| --- | --- | --- |
| `--ocr` | `auto` | `auto`, `force`, `off` |
| `--ocr-lang` | `vie+eng` | Mã ngôn ngữ gồm đúng 3 chữ cái thường, nối bằng `+`, tối đa 5 mã |
| `--output-json PATH` | Không xuất | Báo cáo chi tiết JSON UTF-8 |
| `--output-html PATH` | Không xuất | Báo cáo HTML độc lập offline |
| `--visual`, `--no-visual` | Bật | Bật dùng `changed_only`; tắt dùng `none` |
| `--dpi` | `120` | Số nguyên `72..250`, dùng cho visual, không đổi DPI OCR |
| `--fail-on` | `any` | `any`, `medium`, `high`, `critical` |
| `-q`, `--quiet` | Tắt | Không in tóm tắt; vẫn xuất file và trả mã thoát, lỗi vẫn ra stderr |
| `-h`, `--help` | — | Hiện trợ giúp |

Cờ toàn cục: `pdfcheck --help`, `pdfcheck --version`. Xem đầy đủ bằng `pdfcheck compare --help` và `pdfcheck serve --help`. Mỗi lệnh cũng dùng được qua `python -m pdf_checker`.

File báo cáo được ghi UTF-8 qua file tạm cùng thư mục rồi thay thế đích, quyền **0600**; tự tạo thư mục cha còn thiếu và ghi đè báo cáo đã có ở đường dẫn đích.

| Exit code | Ý nghĩa |
| --- | --- |
| `0` | Không chạm ngưỡng `--fail-on`; trợ giúp/phiên bản cũng trả `0` |
| `1` | Báo cáo chạm điều kiện thất bại của `--fail-on` |
| `2` | Lỗi đối số/đầu vào, PDF không hợp lệ, lỗi worker/timeout hoặc lỗi ghi file được CLI xử lý |

**`--fail-on any` chỉ trả `0` khi verdict là `SAFE_EXACT_MATCH` và kiểm tra đầy đủ**: cả Strict/Normalized khớp tuyệt đối, không thay đổi văn bản, bất thường, lệch số trang/kích thước, thay đổi liên kết hay khác biệt hình ảnh; không có cờ `metadata.incomplete` hoặc `metadata.checks.incomplete`. Vì vậy, `--no-visual` và trang cần OCR không vượt qua ngưỡng mặc định này.

Với `medium`/`high`/`critical`, mã `1` dựa trên mức cao nhất của từng thay đổi hoặc bất thường đạt/vượt ngưỡng. Lệch số trang luôn trả `1`; thay đổi liên kết trả `1` với `medium`/`high`, còn `critical` không thất bại chỉ vì liên kết. Kiểm tra chưa đầy đủ hoặc chỉ khác hình ảnh không tự làm các ngưỡng này thất bại: **mã `0` ở ngưỡng tùy chỉnh không đồng nghĩa an toàn**.

## API cục bộ

Base URL mặc định: `http://127.0.0.1:8000`. Hai endpoint nhận PDF dùng `multipart/form-data`; tên trường dưới đây phân biệt với cờ CLI.

| Phương thức / endpoint | Tham số chính / kết quả |
| --- | --- |
| `GET /` | Web UI; tài nguyên tại `/static/` |
| `GET /api/health` | Trả `status`, `version`, `tesseract_available`, `tesseract_languages` |
| `POST /api/compare` | Bắt buộc `original_file`, `modified_file`; tùy chọn `ocr_mode=auto` (`auto/force/off`), `ocr_lang=vie+eng`, `visual_scope=changed_only` (`changed_only/all/none`), `visual_dpi=120` (**72..200**); trả `ComparisonReport` |
| `POST /api/visual-page` | `original_file`, `modified_file`, `page_original`, `page_modified`, `dpi=150` (**72..250**); phải có ít nhất một số trang, tính từ **1**, và file tương ứng; trả `VisualPageResult` kèm PNG base64 |
| `POST /api/report/html` | Body là JSON `ComparisonReport` hoàn chỉnh; trả HTML dạng attachment, không cần gửi lại PDF |

Ở `/api/visual-page`, số trang không truyền/rỗng/`null`/`none` được hiểu là không có phía đó (thêm hoặc xóa trang); số trang được truyền phải thuộc tài liệu tương ứng. Mỗi lần gọi cần gửi lại file cần dùng, không có ID tài liệu lưu trên server.

```bash
curl --fail-with-body http://127.0.0.1:8000/api/health
curl --fail-with-body http://127.0.0.1:8000/api/compare \
  -F 'original_file=@hop-dong-goc.pdf' \
  -F 'modified_file=@hop-dong-gui-lai.pdf' \
  -F 'ocr_mode=auto' -F 'visual_dpi=120' -o bao-cao.json
curl --fail-with-body http://127.0.0.1:8000/api/report/html \
  -H 'Content-Type: application/json' --data-binary @bao-cao.json -o bao-cao.html
```

Giới hạn mặc định: **50 MiB/file**, **200 trang/PDF**; body multipart tối đa hai lần trần file cộng **64 KiB** overhead, tối đa **2 file + 4 trường**, mỗi trường **1.024 byte**. Body JSON báo cáo tối đa **50 MiB**, độ sâu tối đa **32** và ngân sách cấu trúc/phân cách **250.000**. HTML sinh ra cũng có trần **50 MiB**.

Lỗi API có dạng `{"detail": "...", "error_code": "..."}`: ví dụ `400` đầu vào sai, `413` quá giới hạn, `422` PDF cần mật khẩu/tham số không hợp lệ, `403` POST khác origin, `408` body quá thời gian, `503` bận, `504` worker quá thời gian, `500` lỗi worker. `/docs` và `/redoc` bị tắt; schema mặc định ở `/openapi.json`.

## Hiểu kết quả

### Hai chỉ số giống nhau

- **Strict** so sánh văn bản trích xuất, giữ hoa/thường, dấu câu, khoảng trắng, tab và ký tự ẩn; chỉ chuẩn hóa kết thúc dòng CRLF/CR thành LF.
- **Normalized** áp dụng Unicode NFKC, bỏ các ký tự định dạng vô hình/BiDi được liệt kê trong bộ chuẩn hóa, đổi khoảng trắng không ngắt, gộp chuỗi khoảng trắng/xuống dòng và bỏ khoảng trắng hai đầu. Không chuyển toàn bộ văn bản thành chữ thường.

Tỷ lệ dựa trên `2 × số ký tự khớp / (số ký tự gốc + số ký tự đối chiếu) × 100`, tổng hợp sau ghép trang và diff văn bản, làm tròn hai chữ số. Nội dung không khớp tuyệt đối bị chặn tối đa `99,99%`. Đây là độ tương đồng văn bản trích xuất, không phải tỷ lệ giống nhau của byte PDF hoặc mức chắc chắn pháp lý. Normalized `100%` vẫn có thể đi kèm ký tự ẩn hoặc khác biệt Strict.

### Verdict thực tế

Mã nguồn hiện có **ba verdict**; không có `SAFE_WITH_FORMAT_CHANGES`, và tên JSON của mức rủi ro cao là **`HIGH_RISK_ALERT`**, không phải `HIGH_RISK`.

| Verdict | Điều kiện, theo thứ tự ưu tiên |
| --- | --- |
| `HIGH_RISK_ALERT` | Có thay đổi/bất thường mức `critical` hoặc `high`, lệch số trang, hoặc thay đổi liên kết PDF |
| `REVIEW_REQUIRED` | Nếu chưa thuộc mức trên: có thay đổi/bất thường, Strict/Normalized chưa khớp, khác hình ảnh/kích thước, trang cần/đã dùng OCR, hoặc có kiểm tra chưa hoàn tất |
| `SAFE_EXACT_MATCH` | Văn bản Strict và Normalized khớp, cùng số trang/kích thước và từng pixel RGB tại độ phân giải kiểm tra khớp; không thay đổi/bất thường, không cần OCR, mọi kiểm tra cần thiết đã hoàn tất |

Thay đổi định dạng dù mức `low` vẫn cần rà soát. Chữ ký/con dấu làm thay đổi ảnh cũng cần xem thủ công. Tắt visual, thiếu/bỏ qua/thất bại OCR, hết ngân sách diff/quét chữ ẩn/ảnh PNG, chưa kiểm tra đủ liên kết hoặc có nội dung tương tác chưa xác minh đều ngăn cấp `SAFE_EXACT_MATCH`. Xem `metadata.warnings`, `metadata.incomplete` và `metadata.checks` để biết lý do.

### Quy tắc phân loại rủi ro

Đây là quy tắc xác định với từ khóa Việt/Anh và ngữ cảnh trước/sau thay đổi, không phải điểm xác suất hay mô hình hiểu pháp lý. Một thay đổi có thể có nhiều mã; **mức cao nhất** quyết định `risk_level`. Các bộ đếm `critical/high/medium/low` trong `risk_summary` đếm thay đổi; bất thường được đếm riêng bằng `anomaly_count`.

| Mức | Mã / quy tắc |
| --- | --- |
| `critical` | `PAGE_ADDED`, `PAGE_REMOVED`: thêm/xóa cả trang |
| `critical` | `PARTY_ROLE_SWAP`: đổi chủ thể/vai trò, ví dụ Bên A → Bên B, bên mua → bên bán, buyer → seller |
| `critical` | `NEGATION_FLIP`: thêm/bớt/đổi phủ định, miễn trừ, ngoại lệ như “không”, “miễn trừ”, “trừ khi”, “not”, “unless”, “waiver”; có loại trừ cụm như “hàng không”, “No.” chỉ số hiệu |
| `critical` | `PARTY_OR_BANK_CHANGED`: đổi giá trị chữ/số trong ngữ cảnh tài khoản, ngân hàng, MST, CCCD, IBAN/SWIFT… |
| `critical` | `FINANCIAL_OR_PERCENT_CHANGED`: đổi đơn vị tiền/tỷ lệ/quy mô hoặc số trong ngữ cảnh tài chính, thanh toán, phạt |
| `high` | `NUMBER_OR_DATE_CHANGED`: đổi số, ngày hoặc đơn vị thời hạn khi chưa thuộc quy tắc tài chính/định danh |
| `high` | `LEGAL_CLAUSE_MODIFIED`: chạm từ khóa pháp lý nhạy cảm về trách nhiệm, thanh toán, chấm dứt/gia hạn, SHTT/bảo mật, tranh chấp, nghĩa vụ |
| `high` | `SUBSTANTIAL_CLAUSE_CHANGE`: sửa từ 40 ký tự; hoặc thêm/xóa đoạn từ 6 từ, hay từ 4 từ có dấu kết câu |
| `medium` | `TEXT_CONTENT_CHANGED`: thay đổi từ/chữ/hoa thường chưa trúng quy tắc cao hơn |
| `low` | `FORMATTING_OR_WHITESPACE`: chỉ khoảng trắng/xuống dòng/dấu câu, không đổi từ/số hay ký hiệu tiền/% theo bộ kiểm tra |

Quét chữ ẩn áp dụng cho cả hai bản: chữ trắng/gần trắng trên nền sáng và BiDi mức `critical`; chữ ngoài trang, render vô hình, Unicode vô hình và homoglyph trong ngữ cảnh Latin/chữ số mức `high`; font `0 < size < 2 pt` mức `high`, `2 <= size < 4 pt` mức `medium`. Lớp OCR render ẩn được xử lý riêng để tránh coi mọi PDF scan có lớp text là gian lận.

Liên kết được so fingerprint của đích/hành động/vị trí và thuộc tính liên quan; thay đổi đưa verdict lên `HIGH_RISK_ALERT`, ghi trong `metadata.checks.link_changes`, không tự tạo mục thay đổi văn bản. Ứng dụng chỉ đọc cấu trúc, không mở URL hoặc thực thi hành động PDF.

Nội dung chưa xác minh như bookmark **`/Outlines`**, lớp tùy chọn **`/OCProperties`**, ảnh thay thế khi in **`/Alternates`**, appearance của liên kết **`/Link /AP`**, JavaScript, action khi mở, biểu mẫu, tệp nhúng và annotation khác được ghi cảnh báo và chặn kết luận an toàn, kể cả hai PDF giống nhau. `/AP` của đồ họa/annotation còn được kiểm tra trong preflight tài nguyên; không có cam kết xác minh đầy đủ mọi trạng thái tương tác/in ấn.

## Bảo mật và giới hạn xử lý

- **Offline:** HTML/CSS/JavaScript phục vụ từ chính ứng dụng, không CDN, font từ xa, API ngoài hay tải URL trong PDF. Trình duyệt chỉ gọi server cục bộ. Không có cơ sở dữ liệu hoặc lưu PDF upload lâu dài.
- **Upload trong RAM:** multipart dùng bộ đệm có trần, đọc theo khối 64 KiB và đóng khi kết thúc. Tối đa 4 lượt nhận body PDF, 2 worker PDF đồng thời và 1 lượt xuất HTML; body có timeout 15 giây.
- **Worker tiến trình riêng:** CLI/API xử lý PDF bằng tiến trình `spawn`, timeout 120 giây; giới hạn không gian địa chỉ qua `RLIMIT_AS` với ngân sách 1 GiB (macOS cộng phần không gian ảo đã dành sẵn, không phải cam kết RSS tuyệt đối 1 GiB). Worker bị dừng khi quá hạn; API cũng dừng khi client ngắt kết nối.
- **Preflight:** kiểm tra header `%PDF-`, PDF hỏng/cần mật khẩu, số trang; trần 100.000 object, 32 MiB mỗi stream sau giải mã, 128 MiB ngân sách giải mã và 16 triệu pixel mỗi ảnh PDF. Kiểm tra cả ảnh nội tuyến, chuỗi bộ lọc/tham số giải mã và hình học JPEG trước render; cấu trúc không kiểm chứng được có thể bị từ chối bằng `PDF_RESOURCE_LIMIT`.
- **OCR/render:** mặc định tối đa 50 lần thử OCR trang trên mỗi tài liệu, mỗi lần Tesseract timeout 30 giây, raster OCR 200 DPI với `--psm 6`. `auto` xét trang có ít hơn 30 ký tự sau strip và có ảnh/nét vẽ hoặc không có chữ. Ảnh render có cạnh tối đa 3.000 px nên DPI thực tế có thể thấp hơn yêu cầu. Văn bản tối đa 500.000 ký tự/trang, 10 triệu ký tự/tài liệu.
- **Tệp tạm OCR:** ảnh và text OCR có thể ghi tạm trong thư mục riêng do `TemporaryDirectory` tạo (0700), được dọn khi kết thúc. Vì vậy “không lưu trữ” không có nghĩa OCR không bao giờ ghi xuống đĩa. Quyền 0600 được áp dụng rõ ràng cho file báo cáo do CLI ghi; không áp đặt quyền này cho bản PDF nguồn hoặc file tải xuống do trình duyệt quản lý.
- **Báo cáo:** văn bản động được escape HTML, UI dùng node văn bản; PNG nhúng được kiểm tra. Ngân sách ảnh base64 24 MiB và 36 triệu pixel; hết ngân sách sẽ bỏ ảnh thiếu, ghi cảnh báo và yêu cầu rà soát. HTML có trần 50 MiB và CSP `default-src 'none'; style-src 'unsafe-inline'; img-src data:;`.
- **HTTP:** CSP giới hạn tài nguyên về cùng nguồn, cấm object/frame; thêm `nosniff`, `DENY`, `no-referrer`, `no-store`. Kiểm tra Host/Origin bảo vệ các yêu cầu tới ứng dụng cục bộ.

Hai biến môi trường được đọc lúc nạp module: `PDFCHECK_MAX_FILE_MB` mặc định `50`, kẹp `1..200` (đơn vị thực tế MiB); `PDFCHECK_MAX_PAGES` mặc định `200`, kẹp `1..500`. Giá trị rỗng/không phải số nguyên dùng mặc định. Khởi động lại tiến trình sau khi đổi. Web UI vẫn áp trần chọn file 50 MiB, không tự theo trần server đã tăng.

## Kiểm chứng và giấy phép phụ thuộc

```bash
# Cài thêm công cụ kiểm thử khi chuẩn bị môi trường:
uv pip install --python .venv/bin/python -e '.[dev]'
pdfcheck --help
pdfcheck compare --help
pdfcheck serve --help
python -m pdf_checker compare --help
python -m pytest
```

`pyproject.toml` cấu hình pytest đọc `tests/`, thêm `src/` vào đường dẫn import; hiện không khai báo lệnh lint/typecheck riêng.

**PyMuPDF có giấy phép kép GNU AGPL-3.0 hoặc Artifex Commercial License**, theo metadata của gói. Trước khi phân phối hoặc triển khai dịch vụ qua mạng, cần xem điều kiện AGPL-3.0 và lựa chọn giấy phép thương mại phù hợp; chế độ chạy local không tự quyết định quyền phân phối. Xem thông tin giấy phép trong gói PyMuPDF đang sử dụng.
