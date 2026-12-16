# Double Check PDF

Công cụ kiểm tra chéo hợp đồng **PDF ↔ PDF** và **Word (`.docx`) ↔ PDF**: so sánh bản gốc trước khi gửi ký (`.pdf` hoặc `.docx`) với bản PDF được đối tác gửi lại, tìm thay đổi văn bản, hình ảnh, liên kết và dấu hiệu chữ ẩn. Giao diện web, CLI, OCR, bộ đọc `.docx` và báo cáo hoạt động **100% cục bộ/offline sau khi cài đặt**, không gửi hợp đồng tới dịch vụ bên ngoài.

Kết quả hỗ trợ rà soát hợp đồng; tỷ lệ văn bản giống nhau không thay thế việc xem hình ảnh, cảnh báo và các kiểm tra chưa hoàn tất.

## Cài đặt trên macOS

Yêu cầu Python **>=3.13**, `uv`; Tesseract cùng dữ liệu `vie` và `eng` nếu cần OCR. Các thư viện Python được khai báo trong [pyproject.toml](pyproject.toml), gồm PyMuPDF, pytesseract, Pillow, FastAPI, Uvicorn, python-multipart và Pydantic (parser `.docx` dùng thuần thư viện chuẩn Python, không thêm phụ thuộc ngoài). Không cần Node.js hoặc dịch vụ đám mây.

Nếu muốn đối chiếu `.docx` theo Tầng 1 (chuyển Word → PDF để so sánh từng pixel 1:1), có thể cài thêm **LibreOffice** (`/Applications/LibreOffice.app` hoặc lệnh `soffice` trong `PATH`); nếu không cài, hệ thống vẫn đối chiếu `.docx ↔ PDF` cục bộ ở Tầng 2 (văn bản thuần + xem trước PDF trả về).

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

## Cài đặt và sử dụng trên Windows

Hỗ trợ **Windows 10/11 (64-bit / x64)**. Gói phát hành đã gộp sẵn Python runtime, Web UI tĩnh và **Tesseract OCR (`vie+eng`)**, không cần cài Python, không cần cài Tesseract ngoài và không cần kết nối mạng sau khi cài đặt.

### Cài đặt bằng `DoubleCheckPDF-Setup.exe` hoặc bản Portable

- **Bộ cài chuẩn (`DoubleCheckPDF-Setup.exe`):** Chạy file cài đặt và làm theo hướng dẫn. Mặc định cài cho người dùng hiện tại vào `%LOCALAPPDATA%\Programs\DoubleCheckPDF`, **không yêu cầu quyền Admin (UAC)**. Tạo lối tắt trong Start Menu và tùy chọn biểu tượng trên Desktop (**Double Check PDF**). Khi nâng cấp hoặc gỡ bỏ (`unins000.exe`), bộ cài kiểm tra Win32 mutex `Local\DoubleCheckPDFAppMutex` để đóng an toàn phiên bản đang chạy.
- **Bản Portable (`DoubleCheckPDF-Windows-Portable.zip`):** Giải nén vào một thư mục bất kỳ rồi chạy trực tiếp `DoubleCheckPDF.exe` hoặc `pdfcheck.exe`, không ghi cấu hình cài đặt hệ thống.
- **Tesseract OCR gộp sẵn:** Nằm trong thư mục `tesseract\` ngay cạnh `.exe` (gồm `tesseract.exe`, `tessdata\vie.traineddata`, `tessdata\eng.traineddata` và thông báo bản quyền). Ứng dụng tự nhận diện bộ OCR này trước `Program Files` và `PATH`, đồng thời ghi đè `TESSDATA_PREFIX` nội bộ cho bản gộp nên không bị ảnh hưởng bởi biến môi trường cũ trên máy.

### Dùng Desktop Launcher (`DoubleCheckPDF.exe`)

Mở **Double Check PDF** từ Desktop/Start Menu (hoặc chạy `DoubleCheckPDF.exe`). Launcher khởi động máy chủ cục bộ trên `127.0.0.1:8000` (nếu cổng `8000` đang bận sẽ tự thử tối đa `20` cổng kế tiếp `8001..8020` rồi cổng tạm hệ thống), chờ `/api/health` sẵn sàng, tự mở trình duyệt mặc định tới Web UI và hiện cửa sổ trạng thái:

- Hiển thị địa chỉ cục bộ đang chạy (100% offline) và tình trạng **`OCR (vie+eng): Sẵn sàng`** (hoặc cảnh báo nếu thiếu dữ liệu ngôn ngữ).
- Có 3 nút điều khiển: **Mở lại trình duyệt**, **Sao chép địa chỉ**, **Đóng chương trình** (tắt máy chủ cục bộ sạch sẽ và giải phóng tài nguyên).

Các cờ dòng lệnh tùy chọn của `DoubleCheckPDF.exe`:

| Cờ `DoubleCheckPDF.exe` | Mặc định / hành vi |
| --- | --- |
| `--host HOST` | `127.0.0.1`; `localhost` được đổi thành `127.0.0.1` |
| `--port PORT` | `8000` (`0` = hệ thống tự chọn, hợp lệ `0..65535`) |
| `--allow-non-loopback` | Cho phép bind ngoài loopback; mặc định tắt |
| `--no-browser` | Không tự mở trình duyệt khi máy chủ sẵn sàng |
| `--headless` | Chạy không mở cửa sổ trạng thái Tkinter |
| `--version`, `-h`, `--help` | Hiện phiên bản hoặc trợ giúp |

### Dùng CLI trên Windows (`pdfcheck.exe`)

Trong thư mục cài đặt (`%LOCALAPPDATA%\Programs\DoubleCheckPDF\pdfcheck.exe`) hoặc thư mục giải nén bản Portable, mở PowerShell/Command Prompt để chạy các lệnh CLI giống hệt mục [CLI](#cli):

```powershell
& "$env:LOCALAPPDATA\Programs\DoubleCheckPDF\pdfcheck.exe" --version
& "$env:LOCALAPPDATA\Programs\DoubleCheckPDF\pdfcheck.exe" compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" `
  --ocr auto --ocr-lang vie+eng --output-html "bao-cao.html"
```

Nếu muốn chạy nhanh ở mọi nơi, có thể thêm `%LOCALAPPDATA%\Programs\DoubleCheckPDF` vào biến `PATH` của User. (`DoubleCheckPDF.exe` cũng chuyển tiếp các lệnh con `compare` / `serve` về CLI khi truyền trực tiếp làm tham số đầu tiên, nhưng nên gọi `pdfcheck.exe` cho tác vụ dòng lệnh.)

> **Đối chiếu Word (`.docx`) trên Windows:** Ứng dụng tự động nhận diện **Microsoft Word** (qua Windows Registry + PowerShell, ưu tiên hàng đầu) hoặc **LibreOffice** (`Program Files\LibreOffice\program\soffice.exe` / `PATH`) để dựng PDF đối chiếu pixel 1:1 ở Tầng 1; nếu máy không cài sẵn Word hoặc LibreOffice, hệ thống tự động lùi về Tầng 2 thuần Python mà không cần cài đặt thêm.

## Đối chiếu Word (`.docx`) ↔ PDF (Hybrid 2 tầng)

### Quy tắc định dạng 2 ô đầu vào

| Vị trí | Định dạng hỗ trợ | Hành vi khi sai định dạng |
| --- | --- | --- |
| **1 · Bản gốc** (`original_file` / `original_pdf`) | **`.pdf`** hoặc **`.docx`** (OOXML) | `.doc` cũ (OLE2) bị từ chối bằng `UNSUPPORTED_DOC_FORMAT` (`400`, hướng dẫn mở trong Word/LibreOffice rồi `Save As` sang `.docx`); `.docm` hoặc `.docx` chứa macro VBA bị từ chối bằng `MACRO_ENABLED_DOCX` (`422`); `.docx` khóa mật khẩu/mã hóa bị từ chối bằng `ENCRYPTED_DOCX` (`422`) |
| **2 · Bản trả về** (`modified_file` / `modified_pdf`) | **Chỉ `.pdf`** | Nếu đưa `.docx`, `.docm` hoặc `.doc` vào Ô 2 sẽ bị từ chối bằng `MODIFIED_MUST_BE_PDF` (`400`, hướng dẫn đặt tệp Word vào Ô 1). Trên Web UI, nút **Đổi chỗ** tự động bị khóa khi Ô 1 là `.docx` |

### Kiến trúc Hybrid 2 tầng (`docx_via_pdf` và `docx_vs_pdf`)

Mọi tệp `.docx` ở Ô 1 đều đi qua bước kiểm tra ranh giới tin cậy OOXML và quét pháp y XML thuần Python (Pha 1, trong `PdfWorker` 1 GiB) trước khi chuyển tiếp theo `docx_mode` (`auto` hoặc `text_only`):

| Tầng | Chế độ (`comparison_mode`) | Khi nào kích hoạt | Cách xử lý & khả năng kiểm tra |
| --- | --- | --- | --- |
| **Tầng 1** | `docx_via_pdf` | `docx_mode=auto` và máy có **MS Word COM** (ưu tiên trên Windows) hoặc **LibreOffice** (`soffice --headless`, macOS/Linux và dự phòng Windows) | Chạy chuyển đổi Word → PDF trong subprocess riêng **ngoài** `PdfWorker` (timeout `45` giây, không chạm trần bộ nhớ `1 GiB`), hậu kiểm PDF sinh ra rồi chạy đủ pipeline `PDF ↔ PDF` (diff từng ký tự, so từng pixel RGB, overlay 3 màu) và hợp nhất các phát hiện pháp y từ `.docx` XML. Có thể đạt `SAFE_EXACT_MATCH` nếu khớp 100% và không có bất thường |
| **Tầng 2** | `docx_vs_pdf` | `docx_mode=text_only`, hoặc máy không có Word/LibreOffice, hoặc chuyển đổi Tầng 1 thất bại/quá hạn/bị hủy | Dùng parser `.docx` thuần thư viện chuẩn Python (`zipfile` + `xml.etree.ElementTree`): trích xuất theo thứ tự đọc (đoạn văn, bảng/ô gộp, `w:sdt`, text box `w:txbxContent` trong `mc:Choice`, đánh số `word/numbering.xml`, `footnotes.xml`/`endnotes.xml`), khử lặp header/footer PDF khớp `header*.xml`/`footer*.xml`, căn chỉnh luồng 2 tầng và ánh xạ thay đổi về trang PDF trả về (không sinh lỗi giả `PAGE_ADDED`/`PAGE_REMOVED`, `original_page_count=0`, `page_count_diff=0`). Dựng ảnh xem trước trang PDF trả về (`preview_only`) để rà soát chữ ký, con dấu; **không** cấp `SAFE_EXACT_MATCH` (tối đa `REVIEW_REQUIRED`) |

- **Font Drift Guard (Tầng 1 `docx_via_pdf`):** Nếu PDF dựng từ Word (ví dụ LibreOffice dùng font thay thế trên macOS) khác số trang với bản PDF trả về (dựng bằng Word trên Windows) nhưng nội dung chuẩn hóa khớp hoặc chỉ sai khác nhỏ (tương đồng chuẩn hóa `>= 90%`, không chèn/xóa khối lớn), hệ thống không gán nhầm lỗi `PAGE_ADDED`/`PAGE_REMOVED` (`critical`), tự động chuyển diff sang căn chỉnh toàn luồng, giữ ảnh các trang của cả 2 bản ở tab Trực quan và hạ verdict về `REVIEW_REQUIRED` kèm cảnh báo. Nếu đối tác thực sự thêm/xóa trang nội dung mới, vẫn báo `HIGH_RISK_ALERT`.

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

1. Chọn/kéo thả **1 · BẢN GỐC** (`.docx` hoặc `.pdf`) và **2 · BẢN TRẢ VỀ** (chỉ `.pdf`); có nút **Đổi chỗ** (tự động khóa khi Ô 1 là `.docx`) và **Làm mới**.
2. Thanh trạng thái đầu trang hiển thị tình trạng máy chủ/OCR (ưu tiên xếp `vie`, `eng` đầu danh sách) và trạng thái bộ chuyển đổi **`Word → PDF`** (`Microsoft Word` / `LibreOffice` sẵn sàng hoặc chế độ văn bản thuần).
3. Chọn OCR `auto`/`force`/`off` (mặc định `auto`), ngôn ngữ `vie+eng`, phạm vi ảnh `changed_only`/`all`/`none` (mặc định `changed_only`), DPI `96`/`120`/`150`/`200` (mặc định `120`) và **Xử lý file Word (.docx ở Ô 1)** `auto`/`text_only` (mặc định `auto`). Bấm **Bắt đầu đối chiếu hợp đồng**; có thể hủy khi đang xử lý.
4. Xem kết luận (kèm badge chế độ `PDF ↔ PDF`, `Word → PDF (1:1)` hoặc `Word ↔ PDF (Văn bản)`), hai chỉ số tương đồng, số thay đổi theo mức rủi ro, bất thường và cảnh báo. Tải JSON hoặc báo cáo HTML độc lập để xem offline.

| Tab | Chức năng |
| --- | --- |
| **Thay đổi & Rủi ro** | Lọc mức độ, trang và tìm từ khóa trong các thay đổi/lý do |
| **So sánh từng ký tự** | Chọn cặp trang (hoặc từng trang PDF trả về ở chế độ văn bản thuần), xem song song/gộp dòng, chuyển tới thay đổi trước/sau |
| **Đối chiếu trực quan** | Với `pdf_vs_pdf` và `docx_via_pdf`: xem 3 ảnh gốc/trả về/overlay hoặc chỉ overlay, phóng to, tải trang theo nhu cầu ở `120`/`150`/`200` DPI (mặc định `150`). Với `docx_vs_pdf` (văn bản thuần): hiển thị 1 khung ảnh xem trước trang PDF trả về sạch (tải theo nhu cầu gửi `preview_only=true`, không có overlay) |
| **Chữ ẩn & Unicode** | Lọc theo tài liệu và loại bất thường (gồm cả 3 loại Word: `docx_vanished_text`, `docx_track_changes`, `docx_hidden_comment`); xem đoạn trích, vị trí và mã Unicode khi có |

Ảnh phủ dùng đỏ cho phần bị xóa, xanh lá cho phần thêm, vàng cam cho phần sửa. Sai khác RGB rất nhỏ có thể được phát hiện dù chưa đủ ngưỡng tô màu; hãy đọc cảnh báo.

`changed_only` vẫn kiểm tra pixel mọi cặp trang, nhưng chỉ đưa kết quả/ảnh cần thiết vào báo cáo; `all` đưa mọi trang vào báo cáo. `none` tắt kiểm tra hình ảnh trong lần so sánh. Tải ảnh theo nhu cầu là thao tác riêng, không tự cập nhật verdict của báo cáo trước đó.

## CLI

```bash
pdfcheck compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --ocr auto --ocr-lang vie+eng --visual --dpi 120 \
  --output-json "bao-cao.json" --output-html "bao-cao.html"

# Đối chiếu bản gốc Word (.docx) với bản PDF đối tác trả về (Hybrid 2 tầng tự động):
pdfcheck compare "hop-dong-goc.docx" "hop-dong-gui-lai.pdf" \
  --docx-mode auto --output-json "bao-cao.json" --output-html "bao-cao.html"

# Chỉ chặn các thay đổi/bất thường từ mức high trở lên theo quy tắc bên dưới:
pdfcheck compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --fail-on high --quiet --output-json "bao-cao.json"

# Chạy qua module; tắt visual khiến kết quả chưa được xác minh đầy đủ:
python -m pdf_checker compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --ocr off --no-visual
```

Hai đối số vị trí bắt buộc là `original_pdf` (đường dẫn tới file bản gốc `.pdf` hoặc `.docx`) và `modified_pdf` (file PDF đối chiếu), theo đúng thứ tự.

| Cờ `compare` | Mặc định | Giá trị / ý nghĩa |
| --- | --- | --- |
| `--docx-mode` | `auto` | `auto` (Hybrid 2 tầng: ưu tiên Word/LibreOffice → PDF, tự lùi về văn bản thuần) hoặc `text_only` (chỉ văn bản thuần) |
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
| `2` | Lỗi đối số/đầu vào, tệp PDF/Word không hợp lệ (`.doc`, `.docm`, mã hóa, ZIP bomb/XXE), lỗi worker/timeout hoặc lỗi ghi file được CLI xử lý |

**`--fail-on any` chỉ trả `0` khi verdict là `SAFE_EXACT_MATCH` và kiểm tra đầy đủ**: cả Strict/Normalized khớp tuyệt đối, không thay đổi văn bản, bất thường, lệch số trang/kích thước, thay đổi liên kết hay khác biệt hình ảnh; không có cờ `metadata.incomplete` hoặc `metadata.checks.incomplete`. Vì vậy, `--no-visual`, trang cần OCR và chế độ Tầng 2 (`docx_vs_pdf`) không vượt qua ngưỡng mặc định này.

Với `medium`/`high`/`critical`, mã `1` dựa trên mức cao nhất của từng thay đổi hoặc bất thường đạt/vượt ngưỡng. Lệch số trang luôn trả `1` ở `pdf_vs_pdf` và `docx_via_pdf` thông thường, nhưng **không** kích hoạt mã `1` ở `docx_vs_pdf` hoặc trường hợp Font Drift Guard của `docx_via_pdf` (khi không có `page_added`/`page_removed`); thay đổi liên kết trả `1` với `medium`/`high`, còn `critical` không thất bại chỉ vì liên kết. Kiểm tra chưa đầy đủ hoặc chỉ khác hình ảnh không tự làm các ngưỡng này thất bại: **mã `0` ở ngưỡng tùy chỉnh không đồng nghĩa an toàn**.

## API cục bộ

Base URL mặc định: `http://127.0.0.1:8000`. Hai endpoint nhận tệp dùng `multipart/form-data`; tên trường dưới đây phân biệt với cờ CLI.

| Phương thức / endpoint | Tham số chính / kết quả |
| --- | --- |
| `GET /` | Web UI; tài nguyên tại `/static/` |
| `GET /api/health` | Trả `status`, `version`, `tesseract_available`, `tesseract_languages`, `docx_converter_available`, `docx_converter_engine` (`"ms_word"`, `"libreoffice"` hoặc `null`) |
| `POST /api/compare` | Bắt buộc `original_file` (`.pdf` hoặc `.docx`), `modified_file` (chỉ `.pdf`); tùy chọn `ocr_mode=auto` (`auto/force/off`), `ocr_lang=vie+eng`, `visual_scope=changed_only` (`changed_only/all/none`), `visual_dpi=120` (**72..200**), `docx_mode=auto` (`auto/text_only`); trả `ComparisonReport` |
| `POST /api/visual-page` | `original_file`, `modified_file`, `page_original`, `page_modified`, `dpi=150` (**72..250**), `preview_only=false`; phải có ít nhất một số trang tính từ **1** và file tương ứng; trả `VisualPageResult` kèm PNG base64 |
| `POST /api/report/html` | Body là JSON `ComparisonReport` hoàn chỉnh; trả HTML dạng attachment (`pdf-diff-report-<ten>.html`, cắt cả đuôi `.docx` và `.pdf`), không cần gửi lại tệp nguồn |

Chi tiết `/api/visual-page`:
- Khi `preview_only=false` (mặc định): số trang không truyền/rỗng/`null`/`none` được hiểu là không có phía đó (thêm hoặc xóa trang); số trang truyền vào phải thuộc tài liệu tương ứng. Nếu `original_file` là `.docx` và có `page_original`, server sẽ chuyển đổi `.docx` sang PDF ở Pha 2 rồi dựng ảnh đối chiếu 2 bên (trả `VISUAL_DIFF_UNSUPPORTED_FOR_DOCX` `400` nếu máy không có MS Word/LibreOffice).
- Khi `preview_only=true`: chỉ dùng để lấy ảnh xem trước sạch của trang PDF trả về (`modified_png_b64`, không overlay); bắt buộc có `page_modified` và không chấp nhận `page_original` (với `.docx` trả `VISUAL_DIFF_UNSUPPORTED_FOR_DOCX` `400`, với PDF trả `INVALID_PAGE_NUMBER` `400`).
- Mỗi lần gọi cần gửi lại file cần dùng, không có ID tài liệu lưu trên server.

```bash
curl --fail-with-body http://127.0.0.1:8000/api/health
curl --fail-with-body http://127.0.0.1:8000/api/compare \
  -F 'original_file=@hop-dong-goc.docx' \
  -F 'modified_file=@hop-dong-gui-lai.pdf' \
  -F 'docx_mode=auto' -F 'ocr_mode=auto' -F 'visual_dpi=120' -o bao-cao.json
curl --fail-with-body http://127.0.0.1:8000/api/report/html \
  -H 'Content-Type: application/json' --data-binary @bao-cao.json -o bao-cao.html
```

Giới hạn mặc định: **50 MiB/file**, **200 trang/PDF**; body multipart tối đa hai lần trần file cộng **64 KiB** overhead, tối đa **2 file + 6 trường** (`MAX_FORM_FIELDS = 6`), mỗi trường **1.024 byte**. Body JSON báo cáo tối đa **50 MiB**, độ sâu tối đa **32** và ngân sách cấu trúc/phân cách **250.000**. HTML sinh ra cũng có trần **50 MiB**.

Lỗi API có dạng `{"detail": "...", "error_code": "..."}`:
- `400`: đầu vào sai (`INVALID_PDF_MAGIC`, `CORRUPT_PDF`, `INVALID_DOCX_MAGIC`, `CORRUPT_DOCX`, `UNSUPPORTED_DOC_FORMAT`, `MODIFIED_MUST_BE_PDF`, `VISUAL_DIFF_UNSUPPORTED_FOR_DOCX`, `INVALID_OCR_LANG`, `INVALID_PAGE_NUMBER`, `EMPTY_FILE`)
- `403`: POST khác origin (`INVALID_ORIGIN`)
- `408`: body quá thời gian (`BODY_TIMEOUT`)
- `413`: vượt giới hạn kích thước/số trang/tài nguyên (`FILE_TOO_LARGE`, `TOO_MANY_PAGES`, `TEXT_LIMIT_EXCEEDED`, `PDF_RESOURCE_LIMIT`, `DOCX_RESOURCE_LIMIT`)
- `422`: cần mật khẩu, chứa macro hoặc tham số không hợp lệ (`ENCRYPTED_PDF`, `ENCRYPTED_DOCX`, `MACRO_ENABLED_DOCX`, `VALIDATION_ERROR`)
- `500` / `503` / `504`: lỗi worker/chuyển đổi (`PDF_WORKER_ERROR`, `DOCX_CONVERSION_FAILED`), máy chủ bận (`SERVER_BUSY`), worker quá thời gian (`PDF_TIMEOUT`). `/docs` và `/redoc` bị tắt; schema mặc định ở `/openapi.json`.

## Hiểu kết quả

### Hai chỉ số giống nhau

- **Strict** so sánh văn bản trích xuất, giữ hoa/thường, dấu câu, khoảng trắng, tab và ký tự ẩn; chỉ chuẩn hóa kết thúc dòng CRLF/CR thành LF.
- **Normalized** áp dụng Unicode NFKC, bỏ các ký tự định dạng vô hình/BiDi được liệt kê trong bộ chuẩn hóa, đổi khoảng trắng không ngắt, gộp chuỗi khoảng trắng/xuống dòng và bỏ khoảng trắng hai đầu. Không chuyển toàn bộ văn bản thành chữ thường.

Tỷ lệ dựa trên `2 × số ký tự khớp / (số ký tự gốc + số ký tự đối chiếu) × 100`, tổng hợp sau ghép trang và diff văn bản, làm tròn hai chữ số. Nội dung không khớp tuyệt đối bị chặn tối đa `99,99%`. Đây là độ tương đồng văn bản trích xuất, không phải tỷ lệ giống nhau của byte PDF hoặc mức chắc chắn pháp lý. Normalized `100%` vẫn có thể đi kèm ký tự ẩn hoặc khác biệt Strict.

### Verdict thực tế

Mã nguồn hiện có **ba verdict**; không có `SAFE_WITH_FORMAT_CHANGES`, và tên JSON của mức rủi ro cao là **`HIGH_RISK_ALERT`**, không phải `HIGH_RISK`. Quy tắc tính verdict theo từng chế độ (`metadata.comparison_mode`):

| Chế độ (`comparison_mode`) | `HIGH_RISK_ALERT` | `REVIEW_REQUIRED` | `SAFE_EXACT_MATCH` |
| --- | --- | --- | --- |
| **`pdf_vs_pdf`** | Có thay đổi/bất thường `critical` hoặc `high`, lệch số trang, hoặc thay đổi liên kết PDF (`link_changes`) | Chưa thuộc mức trên: có thay đổi/bất thường `medium`/`low`, Strict/Normalized chưa khớp, khác hình ảnh/kích thước, dùng OCR, hoặc có kiểm tra chưa hoàn tất | Strict & Normalized khớp 100%, cùng số trang/kích thước, từng pixel RGB khớp tại DPI kiểm tra, 0 thay đổi/bất thường, không OCR, mọi kiểm tra hoàn tất |
| **`docx_via_pdf`** (Tầng 1) | Có thay đổi/bất thường `critical`/`high` (gồm cả từ `.docx` XML như `w:vanish`, Track Changes), lệch số trang thực sự (ngoài Font Drift Guard), hoặc thay đổi liên kết PDF/URI ngoài | Chưa thuộc mức trên: có thay đổi/bất thường `medium`/`low`, Strict/Normalized chưa khớp, khác hình ảnh/kích thước, dùng OCR, kiểm tra chưa hoàn tất / có nội dung tương tác `.docx`/PDF chưa xác minh, hoặc kích hoạt **Font Drift Guard** (khác số trang khi dựng Word→PDF nhưng văn bản khớp toàn luồng) | Strict & Normalized khớp 100%, cùng số trang/kích thước, từng pixel RGB khớp tại DPI kiểm tra, 0 thay đổi/bất thường từ cả `.docx` XML và PDF, không OCR, mọi kiểm tra hoàn tất |
| **`docx_vs_pdf`** (Tầng 2) | Có thay đổi/bất thường `critical`/`high` hoặc thay đổi liên kết ngoài (URI) / hành động ngoài (`Launch`/`GoToR`). Không sinh lỗi lệch số trang | Mọi trường hợp còn lại (kể cả khi văn bản khớp 100%). Kiểm tra đánh dấu `visual_diff_applicable=False` (`visual_status="skipped_docx_source"`), không báo thiếu visual là lỗi hệ thống | **Không bao giờ cấp** vì chưa đối chiếu pixel 1:1 với bản Word gốc (cần xem nhanh ảnh PDF trả về để kiểm tra chữ ký, con dấu) |

Thay đổi định dạng dù mức `low` vẫn cần rà soát. Chữ ký/con dấu làm thay đổi ảnh cũng cần xem thủ công. Tắt visual (ở `pdf_vs_pdf`/`docx_via_pdf`), thiếu/bỏ qua/thất bại OCR, hết ngân sách diff/quét chữ ẩn/ảnh PNG, chưa kiểm tra đủ liên kết hoặc có nội dung tương tác chưa xác minh đều ngăn cấp `SAFE_EXACT_MATCH`. Xem `metadata.warnings`, `metadata.incomplete` và `metadata.checks` để biết lý do.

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

Quét chữ ẩn áp dụng cho cả hai bản:
- **Trên PDF:** chữ trắng/gần trắng trên nền sáng và BiDi mức `critical`; chữ ngoài trang, render vô hình, Unicode vô hình và homoglyph trong ngữ cảnh Latin/chữ số mức `high`; font `0 < size < 2 pt` mức `high`, `2 <= size < 4 pt` mức `medium`. Lớp OCR render ẩn được xử lý riêng để tránh coi mọi PDF scan có lớp text là gian lận.
- **Trên Word (`.docx` XML, áp dụng cho cả Tầng 1 và Tầng 2):** chữ ẩn `w:vanish` / `w:webHidden` (kế thừa từ `styles.xml`, loại trừ paragraph mark `<w:pPr>/<w:rPr>/<w:vanish/>`) tạo `docx_vanished_text` mức `critical` và bị tách khỏi văn bản hiển thị; chữ trắng/trùng màu nền (`w:color` trên nền sáng `luminance >= 128`, hoặc khớp màu nền `w:shd`/`w:highlight` trong dung sai `±15` mỗi kênh RGB) tạo `white_or_camouflaged_text` mức `critical`; cỡ chữ `w:sz`/`w:szCs` `< 2 pt` mức `high` và `2..4 pt` mức `medium` (`tiny_font_text`); Track Changes chưa chốt (`w:ins`/`w:moveTo` giữ vào luồng hiệu lực khớp xuất PDF, `w:del`/`w:moveFrom` tách khỏi văn bản chính) tạo `docx_track_changes` mức `high`; bình luận trong `word/comments.xml` tạo `docx_hidden_comment` mức `medium`; đồng thời quét Unicode vô hình, BiDi override và homoglyph trên thân bài, header/footer, footnote/endnote, comment và văn bản `w:vanish`.

Liên kết được so fingerprint của đích/hành động/vị trí và thuộc tính liên quan (hoặc đối chiếu External URI từ `.rels` và field `HYPERLINK` của `.docx` với liên kết/hành động ngoài trên PDF trả về); thay đổi đưa verdict lên `HIGH_RISK_ALERT`, ghi trong `metadata.checks.link_changes`, không tự tạo mục thay đổi văn bản. Ứng dụng chỉ đọc cấu trúc, không mở URL hoặc thực thi hành động PDF/Word.

Nội dung chưa xác minh trên PDF (bookmark **`/Outlines`**, lớp tùy chọn **`/OCProperties`**, ảnh thay thế khi in **`/Alternates`**, appearance của liên kết **`/Link /AP`**, JavaScript, action khi mở, biểu mẫu, tệp nhúng, annotation khác) và trên `.docx` (OLE nhúng `word/embeddings/`, ActiveX `word/activex/`, `attachedTemplate` ngoài, trường động `INCLUDETEXT`/`INCLUDEPICTURE`/`DDE`/`DDEAUTO`/`LINK`/`IMPORT`) được ghi cảnh báo vào `interactive_content` và chặn kết luận `SAFE_EXACT_MATCH`, kể cả hai tài liệu giống nhau. `/AP` của đồ họa/annotation còn được kiểm tra trong preflight tài nguyên; không có cam kết xác minh đầy đủ mọi trạng thái tương tác/in ấn.

## Bảo mật và giới hạn xử lý

- **Offline:** HTML/CSS/JavaScript phục vụ từ chính ứng dụng, không CDN, font từ xa, API ngoài hay tải URL trong PDF. Trình duyệt chỉ gọi server cục bộ. Không có cơ sở dữ liệu hoặc lưu PDF upload lâu dài.
- **Upload trong RAM:** multipart dùng bộ đệm có trần (`MAX_FORM_FILES = 2`, `MAX_FORM_FIELDS = 6`, mỗi trường tối đa `1.024` byte), đọc theo khối 64 KiB và đóng khi kết thúc. Tối đa 4 lượt nhận body, 2 worker đồng thời và 1 lượt xuất HTML; body có timeout 15 giây.
- **Worker tiến trình riêng:** CLI/API xử lý PDF và Pha 1/Pha 3 của `.docx` bằng tiến trình `spawn`, timeout 120 giây, ngân sách bộ nhớ **1 GiB** (`PDF_WORKER_MEMORY_BYTES`). Trên macOS/Linux giới hạn không gian địa chỉ qua `RLIMIT_AS` (macOS cộng phần không gian ảo đã dành sẵn, không phải cam kết RSS tuyệt đối 1 GiB). Trên Windows áp dụng **Win32 Job Object** (`JOB_OBJECT_LIMIT_PROCESS_MEMORY` kết hợp `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), vừa giới hạn RAM tiến trình worker ở mức 1 GiB vừa buộc hệ điều hành chấm dứt toàn bộ tiến trình con (như `tesseract.exe` đang chạy OCR) khi worker đóng; các lệnh OCR chạy nền với cờ `CREATE_NO_WINDOW`. Worker bị dừng khi quá hạn; API cũng dừng khi client ngắt kết nối.
- **Cô lập chuyển đổi Word → PDF (Tầng 1):** Pha 2 (`docx_converter.py`) chỉ chạy sau khi `.docx` đã vượt qua kiểm tra OOXML ở Pha 1, và chạy trong subprocess riêng **ngoài** `PdfWorker` để MS Word / LibreOffice không bị crash bởi trần không gian ảo `1 GiB` (timeout `45` giây `DOCX_CONVERT_TIMEOUT_SECONDS`, tự dọn cây tiến trình nếu quá hạn hoặc client ngắt kết nối). Dùng thư mục tạm `0700` với tên tệp cố định `input.docx`/`output.pdf`, không bao giờ nội suy tên tệp người dùng vào dòng lệnh hay script PowerShell (truyền đường dẫn qua `PDFCHECK_DOCX_IN`/`PDFCHECK_DOCX_OUT`). Trên Windows, PowerShell STA bật `Visible = $false`, `DisplayAlerts = 0`, `AutomationSecurity = 3` (tắt macro), mở `ReadOnly = $true` và chỉ thoát Word nếu không còn tài liệu khác đang mở; LibreOffice chạy `--headless` với profile tạm cô lập. PDF đầu ra được hậu kiểm lại qua `validate_pdf_bytes` và `open_pdf_safely`; nếu chuyển đổi lỗi sẽ tự động lùi về Tầng 2. Không bao giờ tìm MS Word hay LibreOffice trong thư mục làm việc hiện tại (CWD).
- **Bảo mật OOXML (`.docx`) — chống ZIP bomb, XXE/DTD và Macro:**
  - Từ chối `.doc` cũ (`UNSUPPORTED_DOC_FORMAT`), `.docm` / `word/vbaProject.bin` / `vbaData.xml` / Content-Type chứa `macroEnabled` (`MACRO_ENABLED_DOCX`), và `.docx`/entry bị mã hóa (`ENCRYPTED_DOCX`).
  - Chống ZIP bomb & path traversal: tối đa **2.000** entry (`MAX_DOCX_ENTRIES`), **16 MiB**/entry (`MAX_DOCX_MEMBER_BYTES`), **64 MiB** tổng dung lượng giải nén (`MAX_DOCX_UNCOMPRESSED_BYTES`), tỷ lệ nén tối đa **100:1** với entry > 64 KiB (`MAX_DOCX_COMPRESSION_RATIO`), đọc từng khối 64 KiB; chặn `..`, đường dẫn tuyệt đối, backslash `\`, null byte, ký tự điều khiển, symlink/file đặc biệt và entry trùng tên; bắt buộc có `[Content_Types].xml` và `word/document.xml` (hoặc target từ `_rels/.rels`); không giải nén dữ liệu `word/media/*` (chỉ đếm ảnh từ thư mục ZIP).
  - Chống XXE / DTD / XML bomb: xử lý BOM/encoding an toàn, chặn mọi phần XML chứa `<!DOCTYPE` hoặc `<!ENTITY`; giới hạn độ sâu tối đa **256** (`DOCX_MAX_XML_DEPTH`) và ngân sách tối đa **500.000** node XML (`DOCX_MAX_XML_NODES`).
- **Đường dẫn Tesseract an toàn (Windows):** Bộ giải quyết đường dẫn chỉ kiểm tra thư mục `tesseract\` gộp cạnh `.exe` / `_MEIPASS`, thư mục `Program Files\Tesseract-OCR` và `PATH`, không tìm `tesseract.exe` từ thư mục làm việc hiện tại (CWD).
- **Preflight:** kiểm tra header `%PDF-`, PDF hỏng/cần mật khẩu, số trang; trần 100.000 object, 32 MiB mỗi stream sau giải mã, 128 MiB ngân sách giải mã và 16 triệu pixel mỗi ảnh PDF. Kiểm tra cả ảnh nội tuyến, chuỗi bộ lọc/tham số giải mã và hình học JPEG trước render; cấu trúc không kiểm chứng được có thể bị từ chối bằng `PDF_RESOURCE_LIMIT`.
- **OCR/render:** mặc định tối đa 50 lần thử OCR trang trên mỗi tài liệu, mỗi lần Tesseract timeout 30 giây, raster OCR 200 DPI với `--psm 6`. `auto` xét trang có ít hơn 30 ký tự sau strip và có ảnh/nét vẽ hoặc không có chữ. Ảnh render có cạnh tối đa 3.000 px nên DPI thực tế có thể thấp hơn yêu cầu. Văn bản tối đa 500.000 ký tự/trang, 10 triệu ký tự/tài liệu.
- **Tệp tạm OCR:** ảnh và text OCR có thể ghi tạm trong thư mục riêng do `TemporaryDirectory` tạo (0700), được dọn khi kết thúc. Vì vậy “không lưu trữ” không có nghĩa OCR không bao giờ ghi xuống đĩa. Quyền 0600 được áp dụng rõ ràng cho file báo cáo do CLI ghi; không áp đặt quyền này cho bản PDF nguồn hoặc file tải xuống do trình duyệt quản lý.
- **Báo cáo:** văn bản động được escape HTML, UI dùng node văn bản; PNG nhúng được kiểm tra. Ngân sách ảnh base64 24 MiB và 36 triệu pixel; hết ngân sách sẽ bỏ ảnh thiếu, ghi cảnh báo và yêu cầu rà soát. HTML có trần 50 MiB và CSP `default-src 'none'; style-src 'unsafe-inline'; img-src data:;`.
- **HTTP:** CSP giới hạn tài nguyên về cùng nguồn, cấm object/frame; thêm `nosniff`, `DENY`, `no-referrer`, `no-store`. Kiểm tra Host/Origin bảo vệ các yêu cầu tới ứng dụng cục bộ.

Hai biến môi trường được đọc lúc nạp module: `PDFCHECK_MAX_FILE_MB` mặc định `50`, kẹp `1..200` (đơn vị thực tế MiB); `PDFCHECK_MAX_PAGES` mặc định `200`, kẹp `1..500`. Giá trị rỗng/không phải số nguyên dùng mặc định. Khởi động lại tiến trình sau khi đổi. Web UI vẫn áp trần chọn file 50 MiB, không tự theo trần server đã tăng.

## Build gói phát hành Windows (.exe)

Mọi thành phần đóng gói Windows nằm trong [packaging/windows/](packaging/windows/) và workflow [build-windows.yml](.github/workflows/build-windows.yml). Gói Tesseract OCR (`tesseract-ocr/tesseract` `5.5.0` (`tesseract-ocr-w64-setup-5.5.0.20241111.exe`)) cùng `vie.traineddata` và `eng.traineddata` (`tessdata_fast` `4.1.0`) được khai báo trong [packaging/windows/tesseract-sources.json](packaging/windows/tesseract-sources.json) với chính sách kiểm tra SHA-256 **`fail-closed`** (bắt buộc khớp mã băm 64 ký tự hex viết thường, trừ khi bật cờ bootstrap tường minh).

### Cách 1: Build tự động qua GitHub Actions (không cần máy Windows)

1. **Chốt SHA-256 trong `packaging/windows/tesseract-sources.json`:**
   - Mặc định các trường `"sha256"` trong [packaging/windows/tesseract-sources.json](packaging/windows/tesseract-sources.json) đang để rỗng `""` nên build mặc định sẽ dừng để đảm bảo an toàn chuỗi cung ứng.
   - Chạy `fetch_tesseract.ps1 -ResolveChecksums` trên một máy Windows có mạng (xem Cách 2) hoặc tính SHA-256 của 3 URL trong manifest rồi điền vào `"sha256"` và commit lên repo.
   - *(Chỉ dùng để bootstrap/thử nghiệm trước khi có SHA-256):* trên tab **Actions → Build Windows Executable → Run workflow** (`workflow_dispatch`), có thể bật tạm `allow_unpinned_tesseract: true` (truyền `-AllowUnpinnedTesseract`).
2. **Đẩy code hoặc tạo tag phát hành lên GitHub:**
   - Workflow chạy tự động trên runner `windows-latest` khi push vào `main`, mở PR vào `main`, chạy thủ công `workflow_dispatch`, hoặc push tag `v*` (ví dụ `git tag v0.1.0 && git push origin v0.1.0`).
   - CI tự cài Python 3.13 (x64), Inno Setup 6 (`ISCC.exe`), chạy toàn bộ `pytest`, build PyInstaller `--onedir`, smoke-test `pdfcheck.exe` (OCR `vie+eng`) và `DoubleCheckPDF.exe --headless`, kiểm thử cài/gỡ `/VERYSILENT` (`-VerifyInstaller`), rồi xuất artifact `double-check-pdf-windows`.
3. **Tải sản phẩm build:**
   - Từ mục **Artifacts** của workflow run trên GitHub Actions, hoặc từ mục **Releases** (khi push tag `v*`, job `release` kiểm tra `sha256sum -c SHA256SUMS.txt` và tự đính kèm 3 tệp):
     - `DoubleCheckPDF-Setup.exe` — bộ cài Inno Setup cho người dùng cuối.
     - `DoubleCheckPDF-Windows-Portable.zip` — gói portable giải nén chạy ngay.
     - `SHA256SUMS.txt` — danh sách SHA-256 để kiểm chứng tính toàn vẹn.

### Cách 2: Build trực tiếp trên máy Windows 10/11 (x64)

**Yêu cầu trên máy build:**

- Windows 10/11 64-bit, **Python 3.13+ (64-bit)**.
- **7-Zip** (`7z.exe`) để giải nén bộ cài Tesseract UB-Mannheim không cần quyền Admin.
- **Inno Setup 6** (`ISCC.exe`) để biên dịch `DoubleCheckPDF-Setup.exe` (có thể bỏ qua nếu truyền `-SkipInstaller`).
- Kết nối mạng khi tạo `.venv` và tải Tesseract lần đầu (hoặc truyền `-TesseractCacheDir <thư_mục>` nếu đã tải sẵn 3 tệp theo `tesseract-sources.json`).

**Các bước thực hiện trong PowerShell tại thư mục gốc repo:**

```powershell
# Bước 1 (chỉ cần khi chưa điền SHA-256 hoặc khi đổi phiên bản Tesseract trong tesseract-sources.json):
powershell -ExecutionPolicy Bypass -File packaging\windows\fetch_tesseract.ps1 -ResolveChecksums

# Kiểm tra packaging\windows\tesseract-sources.json đã cập nhật đủ 3 giá trị "sha256" trước khi commit.

# Bước 2: Chạy pipeline build 10 bước (tạo .venv, icon .ico, staging Tesseract vie+eng,
# chạy pytest, đóng gói PyInstaller --onedir, smoke-test .exe, tạo ZIP, bộ cài & SHA256SUMS.txt):
powershell -ExecutionPolicy Bypass -File packaging\windows\build_windows.ps1
```

Tham số hữu ích của `build_windows.ps1`:

| Tham số | Công dụng |
| --- | --- |
| `-VerifyInstaller` | Chạy kiểm thử cài và gỡ `/VERYSILENT` trên `DoubleCheckPDF-Setup.exe` vừa tạo |
| `-TesseractCacheDir PATH` | Dùng thư mục cache offline chứa sẵn 3 tệp của `tesseract-sources.json` |
| `-AllowUnpinnedTesseract` | Cho phép chạy thử khi `sha256` trong `tesseract-sources.json` còn trống |
| `-SkipInstaller` | Chỉ đóng gói `DoubleCheckPDF-Windows-Portable.zip`, bỏ qua `ISCC.exe` |
| `-PythonExe PATH` / `-SevenZipPath PATH` / `-IsccPath PATH` | Chỉ định tường minh đường dẫn Python, `7z.exe` hoặc `ISCC.exe` |

Sau khi hoàn tất, các tệp phát hành nằm trong `dist\release\` (`DoubleCheckPDF-Setup.exe`, `DoubleCheckPDF-Windows-Portable.zip`, `SHA256SUMS.txt`) và thư mục chạy thô nằm tại `dist\DoubleCheckPDF\`.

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

Lưu ý nghĩa vụ giấy phép khi phân phối mã nguồn hoặc gói `.exe`/Portable:

- **PyMuPDF (giấy phép kép GNU AGPL-3.0 hoặc Artifex Commercial License):** theo metadata của gói. Khi phân phối file `.exe` / gói Portable đóng gói kèm PyMuPDF hoặc triển khai dịch vụ qua mạng, cần đáp ứng đầy đủ điều kiện của **GNU AGPL-3.0** (bao gồm cung cấp mã nguồn tương ứng theo điều khoản AGPL-3.0) hoặc sở hữu **Artifex Commercial License** phù hợp; chế độ chạy cục bộ/offline không tự quyết định quyền phân phối.
- **Tesseract OCR & dữ liệu `tessdata_fast` (`vie`, `eng`):** phát hành theo giấy phép **Apache-2.0**. Quá trình đóng gói Windows sao chép các tệp thông báo bản quyền (`COPYING*`, `LICENSE*`, `AUTHORS*`, `NOTICE*` từ bộ cài nguồn) vào thư mục `tesseract\` trong bản cài đặt và bản Portable; cần giữ nguyên các thông báo bản quyền/giấy phép này khi tái phân phối.
