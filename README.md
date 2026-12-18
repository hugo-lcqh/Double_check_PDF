<div align="center">

<img src="docs/assets/hero-banner.svg" alt="Double Check PDF Banner" width="100%" />

<br />

[![Release v0.4.0-beta.1 (Pre-release)](https://img.shields.io/badge/Release-v0.4.0--beta.1_(Pre--release)-f59e0b?style=for-the-badge&logo=github)](https://github.com/hugo-lcqh/Double_check_PDF/releases/tag/v0.4.0-beta.1)
[![Python 3.13+](https://img.shields.io/badge/Python-3.13%2B-3776ab?style=for-the-badge&logo=python&logoColor=white)](pyproject.toml)
[![100% Offline](https://img.shields.io/badge/Privacy-100%25_Offline-10b981?style=for-the-badge&logo=shield&logoColor=white)](#bao-mat)
[![Windows .exe Ready](https://img.shields.io/badge/Windows-Setup_.exe_%26_Portable-0078d4?style=for-the-badge&logo=windows&logoColor=white)](#tai-windows)
[![1.265 Tests Passing](https://img.shields.io/badge/Tests-1.265_Passing-22c55e?style=for-the-badge&logo=pytest&logoColor=white)](#build-va-kiem-chung)
[![Tesseract OCR vie+eng](https://img.shields.io/badge/OCR-Tesseract_vie%2Beng-0ea5e9?style=for-the-badge)](#kien-truc)

<h3>Đối chiếu hợp đồng <code>PDF ↔ PDF</code> &amp; <code>Word (.docx) ↔ PDF</code> hỗ trợ đối chiếu — 100% cục bộ, không gửi tài liệu ra ngoài.</h3>

<p>
  <a href="#co-gi-moi">🆕 Có gì mới (v0.4.0-beta.1)</a> ·
  <a href="#tinh-nang">✨ Tính năng</a> ·
  <a href="#giao-dien">🖼️ Trải nghiệm giao diện</a> ·
  <a href="#tai-windows">⬇️ Tải Windows .exe</a> ·
  <a href="#kien-truc">🏗️ Kiến trúc</a> ·
  <a href="#doc-bao-cao">📋 Đọc báo cáo &amp; Selftest</a> ·
  <a href="#cai-dat-cli">⚡ Cài đặt &amp; CLI</a> ·
  <a href="#bao-mat">🛡️ Bảo mật</a>
</p>

> **Phát hành thử nghiệm `v0.4.0-beta.1` (Pre-release) cho Windows 10/11 (x64):**
> [**⬇️ Tải `DoubleCheckPDF-Setup.exe` (~65 MB)**](https://github.com/hugo-lcqh/Double_check_PDF/releases/tag/v0.4.0-beta.1) · [**📦 Tải `DoubleCheckPDF-Windows-Portable.zip` (~88 MB)**](https://github.com/hugo-lcqh/Double_check_PDF/releases/tag/v0.4.0-beta.1) · [**🔐 `SHA256SUMS.txt`**](https://github.com/hugo-lcqh/Double_check_PDF/releases/tag/v0.4.0-beta.1)
> <sub>Gộp sẵn Python runtime &amp; Tesseract OCR (<code>vie+eng</code>), không cần cài Python hay quyền Admin. Bản ổn định trước đó (<code>v0.2.0</code> / <code>v0.1.0</code>) xem tại <a href="https://github.com/hugo-lcqh/Double_check_PDF/releases">GitHub Releases</a>.</sub>

</div>

> **Lưu ý rà soát:** Kết quả hỗ trợ kiểm tra chéo hợp đồng; tỷ lệ văn bản giống nhau không thay thế việc xem trực tiếp hình ảnh, cảnh báo và các hạng mục kiểm tra chưa hoàn tất. Đây không phải tư vấn pháp lý.

---

<a id="co-gi-moi"></a>
## 🆕 Có gì mới trong `v0.4.0-beta.1`

Bản `v0.4.0-beta.1` bổ sung bản tóm tắt đối chiếu theo từng điều khoản trên cả Web UI lẫn báo cáo HTML tải về, đồng thời loại bỏ các cảnh báo nhiễu do mã hóa tiếng Việt hoặc dàn trang lại khi xuất PDF — **100% xử lý cục bộ theo quy tắc xác định (rule-based), không dùng AI và không kết nối mạng**:

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>📝 Tóm tắt theo điều khoản (Web UI &amp; HTML tĩnh)</h3>
      <ul>
        <li><strong>Tab đầu <code>Tóm tắt</code> kiểu Claude Chat (<code>summary-*.js</code>, <code>clause_locator.py</code>):</strong> Đánh số từng mục theo điều khoản (<code>1. Điều …</code> từ <code>clause_heading</code> / <code>clause_anchor</code>; thiếu tiêu đề thì gom theo trang/vị trí), lập bảng <strong><code>File 1 (Bản mẫu)</code> | <code>File 2 (Bản đối chiếu)</code></strong> in đậm từ ngữ thay đổi, kèm câu ghi chú tiếng Việt dễ hiểu ngay dưới mỗi bảng và nút <strong>Xem chi tiết</strong> nhảy thẳng tới bằng chứng.</li>
        <li><strong>Phụ lục KPI / phạt, thu gọn rủi ro thấp &amp; thẻ mobile:</strong> Hỗ trợ bảng phụ lục KPI / mức phạt vi phạm (<code>Tiêu chí | File 1 | File 2</code>), thu gọn các thay đổi mức thấp vào ngăn <code>Thay đổi ít rủi ro (N)</code> đóng mặc định, và tự chuyển bảng sang bố cục thẻ dọc (card layout) trên màn hình hẹp (<code>≤ 480px</code>).</li>
        <li><strong>Mục <code>Tóm tắt</code> trong báo cáo HTML tải về (<code>reporter.py</code>):</strong> Báo cáo xuất qua <code>--output-html</code> hoặc <code>POST /api/report/html</code> có sẵn mục <strong><code>Tóm tắt</code></strong> cùng cấu trúc đánh số điều khoản, bảng <code>File 1 (Bản mẫu) | File 2 (Bản đối chiếu)</code> in đậm phần đổi và ghi chú tiếng Việt — <strong>HTML/CSS tĩnh 100%, không dùng JavaScript</strong> (<code>CSP default-src 'none'</code>).</li>
      </ul>
    </td>
    <td width="50%" valign="top">
      <h3>🎯 Giảm nhiễu văn bản &amp; hình ảnh (100% cục bộ)</h3>
      <ul>
        <li><strong>Chuẩn hóa Unicode NFC (<code>extractor.py</code>):</strong> Chuẩn hóa văn bản <code>Strict</code> về <strong>Unicode NFC</strong> để chữ tiếng Việt tổ hợp (<code>ơ</code> + <code>U+0323</code>) và dựng sẵn (<code>ợ</code>) không bị báo là thay đổi giả; vẫn giữ nguyên ký tự vô hình zero-width, BiDi, fullwidth và khoảng trắng.</li>
        <li><strong>Dung sai dịch chữ <code>≤ 2 px</code> cho Visual Diff (<code>visual_diff.py</code>):</strong> Khung <code>diff_boxes</code> và ảnh phủ bỏ qua độ lệch mép chữ <code>≤ 2 px</code> do căn lề/dàn dòng lại khi xuất PDF để không khoanh vùng giả; phép kiểm tra khớp pixel RGB chính xác (<code>pixel_exact_match</code>) giữ nguyên không đổi.</li>
        <li><strong>Giữ khung đánh dấu khi phóng to (<code>app.js</code>):</strong> Cửa sổ phóng to ảnh trang (<strong>Zoom modal</strong>) giữ nguyên các khung highlight SVG trên trang đang xem.</li>
        <li><strong>Bỏ nhiễu số trang chân/đầu trang do dồn trang (<code>diff_engine.py</code>):</strong> Số trang độc lập dạng <code>Trang/ Page N</code> (cùng <code>Trang N</code>, <code>Page N</code>, <code>N/M</code>) chỉ đổi vị trí do dồn trang không còn bị báo là thay đổi khi khớp đúng số trang của chính trang đó; các chỉnh sửa nội dung khác vẫn được báo đầy đủ.</li>
      </ul>
    </td>
  </tr>
</table>

> **Trước đó ([`v0.3.0-beta.2`](https://github.com/hugo-lcqh/Double_check_PDF/releases/tag/v0.3.0-beta.2)):** Giao diện Master/Detail tô diff 2 tầng &amp; Focus Mode, chế độ ảnh **Chồng lớp** / **Kéo màn**, đối chiếu tiền bằng số &amp; bằng chữ tiếng Việt, ghi chú khung chữ ký số *(chỉ gắn nhãn, không bao giờ hạ mức cảnh báo)*, gộp trang một phía / đoạn di chuyển và `pdfcheck selftest` — xem tại [Tính năng](#tinh-nang) &amp; [Đọc báo cáo &amp; Selftest](#doc-bao-cao).

---

<a id="tinh-nang"></a>
## ✨ Vì sao cần Double Check PDF?

Khi đối tác gửi lại bản PDF đã ký hoặc đóng dấu, chỉ một sửa đổi nhỏ ở dấu phủ định (`không` → `được` / `quyền`), con số tài chính (`500.000.000` → `550.000.000`, `8%` → `18%`), số tài khoản ngân hàng hay một dòng chữ trắng ẩn (`#FFFFFF`) cũng có thể làm thay đổi hoàn toàn nghĩa vụ pháp lý. **Double Check PDF** hỗ trợ bạn đối chiếu ngay trên máy cá nhân trước khi ký hoặc lưu trữ:

<table>
  <tr>
    <td width="50%" valign="top">
      <h3>🔤 Đối chiếu từng ký tự &amp; % giống nhau</h3>
      Tính song song hai chỉ số <strong>Strict</strong> (chuẩn hóa NFC và xuống dòng; giữ hoa/thường, dấu câu, khoảng trắng, ký tự ẩn) và <strong>Normalized</strong> (chuẩn hóa NFKC, bỏ ký tự định dạng vô hình). Nội dung chưa khớp tuyệt đối luôn bị chặn trần ở <code>99,99%</code> để không tạo cảm giác an toàn giả.
    </td>
    <td width="50%" valign="top">
      <h3>📄 Hybrid Word (<code>.docx</code>) ↔ PDF 2 tầng</h3>
      Đặt file gốc <code>.docx</code> ở Ô <code>A · BẢN GỐC</code> để so với PDF trả về ở Ô <code>B · BẢN CẦN KIỂM TRA</code>. <strong>Tầng 1</strong> (<code>docx_via_pdf</code>) tự dựng PDF qua Microsoft Word / LibreOffice kèm <em>Font Drift Guard</em>; <strong>Tầng 2</strong> (<code>docx_vs_pdf</code>) lùi về parser OOXML thuần Python khi không có bộ chuyển đổi hoặc OOXML không an toàn để mở bằng Word/LibreOffice.
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>⚖️ Chấm điểm rủi ro pháp lý Việt / Anh</h3>
      Phân loại xác định theo 10 quy tắc từ <code>critical</code> đến <code>low</code>: phát hiện đảo vai trò (<code>Bên A → Bên B</code>), đảo phủ định (<code>không / miễn trừ / unless</code>), đổi số tiền/tỷ lệ/tài khoản ngân hàng/MST/CCCD, gom nhóm trang một phía và nhận diện đoạn di chuyển.
    </td>
    <td width="50%" valign="top">
      <h3>🕵️ Quét chữ ẩn, lệch tiền bằng chữ &amp; Track Changes</h3>
      Bắt chữ trắng hoặc trùng màu nền, cỡ chữ siêu nhỏ (<code>&lt; 4 pt</code>), chữ ngoài trang, ký tự vô hình (<code>U+200B</code>), BiDi override, homoglyph, lệch số tiền bằng số và <code>Bằng chữ:</code> trong từng bản, cùng bẫy XML <code>.docx</code> (<code>w:vanish</code>, Track Changes, <code>comments.xml</code>).
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <h3>👁️ Đối chiếu ảnh trực quan 1:1 &amp; OCR <code>vie+eng</code></h3>
      So sánh từng pixel RGB với 3 góc nhìn <strong>Chồng lớp</strong> (mặc định), <strong>Song song</strong> và <strong>Kéo màn (Curtain Slider)</strong> kèm lớp phủ SVG <code>diff_boxes</code> tương tác, phóng to tới 200 DPI trên UI (CLI/API tới 250 DPI) và tích hợp sẵn Tesseract OCR <code>vie+eng</code> cho PDF bản scan.
    </td>
    <td width="50%" valign="top">
      <h3>🔒 100% Cục bộ — Không gửi dữ liệu ra ngoài</h3>
      Không CDN, không gọi API đám mây, không cơ sở dữ liệu. Xử lý upload trong RAM, cô lập tiến trình worker ngân sách <code>1 GiB</code> (<code>RLIMIT_AS</code> / Win32 Job Object) và xuất báo cáo JSON hoặc HTML độc lập xem offline.
    </td>
  </tr>
</table>

---

<a id="giao-dien"></a>
## 🖼️ Trải nghiệm giao diện thực tế

Giao diện Web UI (<code>v0.4.0-beta.1</code>) chạy cục bộ tại `http://127.0.0.1:8000`, tinh giản quy trình từ tải tệp đến rà soát 4 tab **Tóm tắt** · **Điểm khác biệt** · **Hình ảnh trang** · **Chữ ẩn &amp; ký tự lạ**. Sau khi so sánh, mở tab đầu **Tóm tắt** để đọc nhanh theo từng điều khoản (báo cáo HTML tải về cũng có sẵn mục **Tóm tắt** tĩnh tương ứng):

<p align="center">
  <img src="docs/assets/ui-walkthrough.gif" alt="Animation GIF (từ v0.3.0-beta.2) trình diễn luồng sử dụng Double Check PDF qua màn hình tải lên và các tab rà soát chi tiết" width="100%" />
  <br />
  <sub><em>GIF minh họa luồng rà soát chi tiết (ghi trên bản <code>v0.3.0-beta.2</code>, chưa gồm tab đầu <strong>Tóm tắt</strong> mới của <code>v0.4.0-beta.1</code>): Màn tải lên tối giản → Điểm khác biệt (tô diff 2 tầng + so sánh 2 cột A ↔ B) → Hình ảnh trang (Chồng lớp · Kéo màn Curtain Slider · Song song) → Chữ ẩn &amp; Lệch số tiền bằng chữ.</em></sub>
</p>

<p align="center">
  <img src="docs/assets/ui-home.png" alt="Màn hình tải lên tối giản (ảnh từ v0.3.0-beta.2) với ô A Bản gốc, ô B Bản cần kiểm tra và các badge trạng thái cục bộ" width="100%" />
  <br />
  <sub><em>Màn hình tải lên tối giản (ảnh chụp từ <code>v0.3.0-beta.2</code>): chọn cặp <strong>A · BẢN GỐC</strong> (<code>Word .docx</code> hoặc <code>PDF</code>) và <strong>B · BẢN CẦN KIỂM TRA</strong> (chỉ <code>PDF</code>), hiển thị trạng thái xử lý cục bộ, <code>OCR (vie, eng (+123))</code>, chế độ <code>Word (.docx)</code> và ngăn <strong>Tùy chọn nâng cao</strong> thu gọn.</em></sub>
</p>

<table>
  <tr>
    <td width="50%" valign="top">
      <p align="center"><strong>Điểm khác biệt (Master/Detail &amp; Tô diff 2 tầng)</strong></p>
      <img src="docs/assets/ui-risks.png" alt="Điểm khác biệt hiển thị banner Không khớp có 8 thay đổi nghiêm trọng, Focus Mode Cần rà soát, tô diff 2 tầng 500.000.000 thành 550.000.000 và so sánh 2 cột A B căn thẳng hàng" width="100%" />
      <p><sub>Banner <strong>Không khớp — có 8 thay đổi nghiêm trọng</strong> (<code>11 điểm khác biệt · 90,0% nội dung giống · 5 bất thường</code>), Focus Mode <code>Cần rà soát (8)</code>, checklist <code>Đã xem 0 / 8 điểm</code> (<code>Phím J/K</code>), tô diff 2 tầng <code>500.000.000 → 550.000.000</code> và so sánh 2 cột <strong>A ↔ B</strong> căn thẳng hàng.</sub></p>
    </td>
    <td width="50%" valign="top">
      <p align="center"><strong>Chữ ẩn &amp; ký tự lạ (Lệch tiền bằng chữ &amp; Unicode)</strong></p>
      <img src="docs/assets/ui-anomalies.png" alt="Chữ ẩn và ký tự lạ Master Detail phát hiện Số tiền bằng số và bằng chữ không khớp 550.000.000 VNĐ và Năm trăm triệu đồng cùng Chữ trắng; NBSP U+00A0 là khác biệt khoảng trắng" width="100%" />
      <p><sub>Master/Detail phát hiện <strong>Số tiền bằng số và bằng chữ không khớp</strong> mức <code>NGHIÊM TRỌNG</code> (<code>550.000.000 VNĐ</code> ≠ <code>Năm trăm triệu đồng</code> / <code>500.000.000 đồng</code>), NBSP <code>U+00A0</code> được xử lý như khác biệt khoảng trắng, cảnh báo <code>Chữ trắng / Ngụy trang nền</code> và nút <strong>Xem trên ảnh trang</strong>.</sub></p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <p align="center"><strong>Hình ảnh trang (Chế độ Chồng lớp mặc định)</strong></p>
      <img src="docs/assets/ui-visual-diff.png" alt="Hình ảnh trang chế độ Chồng lớp mặc định làm mờ phần giống, nổi bật vùng khác biệt kèm khung SVG diff_boxes và danh sách 21 vùng khác biệt" width="100%" />
      <p><sub>Chế độ <strong>Chồng lớp</strong> mặc định làm mờ nhẹ phần giống, nổi bật vùng sai khác pixel (<code>0.850%</code>, <code>992 × 1404 px</code>), lớp SVG <code>diff_boxes</code> tương tác đồng bộ danh sách <strong>21 vùng khác biệt</strong> bên phải và thanh công cụ 1 hàng.</sub></p>
    </td>
    <td width="50%" valign="top">
      <p align="center"><strong>Hình ảnh trang (Chế độ Kéo màn A ↔ B)</strong></p>
      <img src="docs/assets/ui-visual-curtain.png" alt="Hình ảnh trang chế độ Kéo màn Curtain Slider so sánh trực tiếp 35% Gốc và 65% Trả về với thanh kéo giữa hai trang" width="100%" />
      <p><sub>Chế độ <strong>Kéo màn (Curtain Slider)</strong> kéo trượt trực tiếp giữa <strong>A · Bản gốc</strong> và <strong>B · Bản cần kiểm tra</strong> (<code>35% Gốc · 65% Trả về</code>) kèm nút nhảy nhanh <code>0% Trả về</code> / <code>50% Chia đôi</code> / <code>100% Gốc</code> và lớp vùng khác biệt SVG.</sub></p>
    </td>
  </tr>
</table>

<p align="center"><sub><em>Ghi chú: Toàn bộ ảnh chụp màn hình và GIF phía trên được ghi từ bộ hợp đồng mẫu giả lập ở bản <code>v0.3.0-beta.2</code> (chưa chụp lại giao diện tab <strong>Tóm tắt</strong> mới của <code>v0.4.0-beta.1</code>).</em></sub></p>

---

<a id="tai-windows"></a><a id="cai-dat-cli"></a>
## ⚡ Cài đặt & Bắt đầu nhanh trong 30 giây

### 🪟 Windows 10/11 (x64) — Khuyên dùng (không cần cài Python hay quyền Admin)

Gói phát hành đã gộp sẵn Python runtime, Web UI tĩnh và **Tesseract OCR (`vie+eng`)** trong thư mục `tesseract\` ngay cạnh file chạy. Ứng dụng tự nhận diện bộ OCR gộp sẵn trước `Program Files` và `PATH`, đồng thời ghi đè `TESSDATA_PREFIX` nội bộ nên không xung đột với cấu hình cũ trên máy.

1. Mở trang [**GitHub Releases `v0.4.0-beta.1` (Pre-release)**](https://github.com/hugo-lcqh/Double_check_PDF/releases/tag/v0.4.0-beta.1) (hoặc bản ổn định trước đó tại [**Releases**](https://github.com/hugo-lcqh/Double_check_PDF/releases)) và chọn 1 trong 2 bản (có kèm `SHA256SUMS.txt` để kiểm chứng toàn vẹn):
   - **`DoubleCheckPDF-Setup.exe` (`~65 MB`):** Bộ cài chuẩn cho người dùng cuối, cài vào `%LOCALAPPDATA%\Programs\DoubleCheckPDF` **không yêu cầu quyền Admin (UAC)**, tạo lối tắt Start Menu/Desktop và kiểm tra Win32 mutex `Local\DoubleCheckPDFAppMutex` khi nâng cấp hoặc gỡ (`unins000.exe`).
   - **`DoubleCheckPDF-Windows-Portable.zip` (`~88 MB`):** Giải nén vào bất kỳ thư mục nào và chạy trực tiếp `DoubleCheckPDF.exe` hoặc `pdfcheck.exe`, không ghi cấu hình cài đặt hệ thống.
2. Mở **Double Check PDF** (`DoubleCheckPDF.exe`): launcher khởi chạy máy chủ cục bộ tại `127.0.0.1:8000` (nếu bận sẽ tự dò tối đa `20` cổng kế tiếp `8001..8020` rồi cổng tạm hệ thống), chờ `/api/health` sẵn sàng, tự mở trình duyệt mặc định và hiện cửa sổ trạng thái (`OCR (vie+eng): Sẵn sàng`, 3 nút **Mở lại trình duyệt**, **Sao chép địa chỉ**, **Đóng chương trình**).
3. Nếu cần quét hàng loạt hoặc tích hợp script, mở PowerShell tại thư mục cài đặt (hoặc thêm `%LOCALAPPDATA%\Programs\DoubleCheckPDF` vào `PATH` của User) và gọi `pdfcheck.exe`:

```powershell
& "$env:LOCALAPPDATA\Programs\DoubleCheckPDF\pdfcheck.exe" --version
& "$env:LOCALAPPDATA\Programs\DoubleCheckPDF\pdfcheck.exe" compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" `
  --ocr auto --ocr-lang vie+eng --output-html "bao-cao.html"
```

> **Đối chiếu Word (`.docx`) trên Windows:** Ứng dụng tự động nhận diện **Microsoft Word** (qua Windows Registry + PowerShell, ưu tiên hàng đầu) hoặc **LibreOffice** (`Program Files\LibreOffice\program\soffice.exe` / `PATH`) để dựng PDF đối chiếu pixel 1:1 ở Tầng 1; nếu máy không cài sẵn Word hoặc LibreOffice, hệ thống tự động lùi về Tầng 2 thuần Python mà không cần cài đặt thêm.

---

### 🍎 macOS / 🐧 Linux / Chạy từ mã nguồn (`uv` + `.venv`)

Yêu cầu Python **>= 3.13**, `uv`, cùng `tesseract` và dữ liệu ngôn ngữ `vie`, `eng` (khai báo thư viện trong [pyproject.toml](pyproject.toml), không cần Node.js hay dịch vụ đám mây). Cài thêm **LibreOffice** (`/Applications/LibreOffice.app` hoặc `soffice` trong `PATH`) nếu muốn bật chuyển đổi `.docx → PDF` Tầng 1:

```bash
# 1. Tạo môi trường ảo và cài đặt từ mã nguồn
uv venv .venv --python 3.13
uv pip install --python .venv/bin/python -e .
source .venv/bin/activate

# 2. Cài đặt Tesseract OCR (macOS Homebrew) và kiểm tra vie + eng
brew install tesseract tesseract-lang
tesseract --version
tesseract --list-langs

# 3. Khởi chạy Web UI tại http://127.0.0.1:8000 hoặc đối chiếu ngay qua CLI
pdfcheck serve
pdfcheck compare "hop-dong-goc.docx" "hop-dong-gui-lai.pdf" \
  --docx-mode auto --ocr auto --ocr-lang vie+eng \
  --output-json "bao-cao.json" --output-html "bao-cao.html"
```

> Đảm bảo `tesseract --list-langs` có cả `vie` và `eng` và lệnh `tesseract` nằm trong `PATH`. Nếu thiếu Tesseract hoặc OCR thất bại, hệ thống ghi cảnh báo và dùng văn bản số dự phòng. Thiếu một gói ngôn ngữ vẫn có thể khiến Tesseract trả thành công với gói còn lại; trạng thái OCR thành công không bảo đảm đã dùng đủ ngôn ngữ yêu cầu.

---

<a id="kien-truc"></a>
## 🏗️ Kiến trúc Hybrid 2 Tầng & Luồng xử lý

Mọi tài liệu đi qua lớp kiểm tra bảo mật nghiêm ngặt trước khi trích xuất văn bản, quét pháp y chữ ẩn/Unicode, đối chiếu pixel và chấm điểm rủi ro:

<p align="center">
  <img src="docs/assets/architecture-pipeline.svg" alt="Sơ đồ Kiến trúc Hybrid 2 Tầng và Vành đai Bảo mật Double Check PDF" width="100%" />
</p>

### Quy tắc định dạng 2 ô đầu vào

| Vị trí | Định dạng hỗ trợ | Hành vi khi sai định dạng |
| --- | --- | --- |
| **A · Bản gốc** (`original_file` / `original_pdf`) | **`.pdf`** hoặc **`.docx`** (OOXML) | `.doc` cũ (OLE2) bị từ chối bằng `UNSUPPORTED_DOC_FORMAT` (`400`, hướng dẫn mở trong Word/LibreOffice rồi `Save As` sang `.docx`); `.docm` hoặc `.docx` chứa macro VBA bị từ chối bằng `MACRO_ENABLED_DOCX` (`422`); `.docx` khóa mật khẩu/mã hóa bị từ chối bằng `ENCRYPTED_DOCX` (`422`) |
| **B · Bản cần kiểm tra** (`modified_file` / `modified_pdf`) | **Chỉ `.pdf`** | Đưa `.docx`, `.docm` hoặc `.doc` vào Ô 2 bị từ chối bằng `MODIFIED_MUST_BE_PDF` (`400`). Trên Web UI, nút **Đổi chỗ A ↔ B** tự động bị khóa khi Ô A là `.docx` |

### 3 chế độ đối chiếu (`metadata.comparison_mode`) & Quy tắc Verdict

Mã nguồn hiện có đúng **3 verdict**: `SAFE_EXACT_MATCH`, `REVIEW_REQUIRED` và **`HIGH_RISK_ALERT`** (không có `SAFE_WITH_FORMAT_CHANGES` và tên JSON không phải `HIGH_RISK`):

| Chế độ (`comparison_mode`) | Khi nào kích hoạt & Cơ chế xử lý | `HIGH_RISK_ALERT` | `REVIEW_REQUIRED` | `SAFE_EXACT_MATCH` |
| --- | --- | --- | --- | --- |
| **`pdf_vs_pdf`** | Cả 2 file đầu vào đều là `.pdf`. So sánh ký tự, cấu trúc liên kết, chữ ẩn & từng pixel RGB (văn bản giống khung chữ ký số chỉ được gắn ghi chú) | Có thay đổi/bất thường `critical` hoặc `high`, lệch số trang, hoặc thay đổi liên kết PDF (`link_changes`) | Chưa thuộc mức trên: có thay đổi/bất thường `medium`/`low`, Strict/Normalized chưa khớp, khác ảnh/kích thước, dùng OCR, hoặc kiểm tra chưa hoàn tất | Strict & Normalized khớp 100%, cùng số trang/kích thước, từng pixel RGB khớp tại DPI kiểm tra, 0 thay đổi/bất thường, không OCR, mọi kiểm tra hoàn tất |
| **`docx_via_pdf`** *(Tầng 1)* | Ô A là `.docx`, `docx_mode=auto`, OOXML an toàn để chuyển đổi và máy có **MS Word COM** hoặc **LibreOffice** (`soffice --headless`). Quét pháp y `.docx` XML ở Pha 1, chuyển Word → PDF ở subprocess ngoài `PdfWorker` (timeout `45s`), chạy đủ pipeline `PDF ↔ PDF` và hợp nhất kết quả | Có thay đổi/bất thường `critical`/`high` (gồm cả từ `.docx` XML như `w:vanish`, Track Changes), lệch số trang thực sự (ngoài Font Drift Guard), hoặc thay đổi liên kết PDF/URI ngoài | Chưa thuộc mức trên: có thay đổi/bất thường `medium`/`low`, Strict/Normalized chưa khớp, khác ảnh/kích thước, dùng OCR, nội dung tương tác chưa xác minh, hoặc kích hoạt **Font Drift Guard** (lệch số trang do font khi dựng Word→PDF nhưng chuẩn hóa khớp `>= 90%`, không chèn/xóa khối lớn) | Strict & Normalized khớp 100%, cùng số trang/kích thước, từng pixel RGB khớp tại DPI kiểm tra, 0 thay đổi/bất thường từ cả `.docx` XML và PDF, không OCR, mọi kiểm tra hoàn tất |
| **`docx_vs_pdf`** *(Tầng 2)* | Ô A là `.docx` và `docx_mode=text_only`, không có Word/LibreOffice, OOXML không an toàn để mở bằng bộ chuyển đổi, hoặc chuyển đổi Tầng 1 lỗi/quá hạn. Parser OOXML thuần Python (`zipfile` + `xml.etree.ElementTree`) trích xuất theo thứ tự đọc, khử lặp header/footer, ánh xạ trang PDF trả về và dựng ảnh xem trước (`preview_only`) | Có thay đổi/bất thường `critical`/`high` hoặc thay đổi liên kết ngoài (URI) / hành động ngoài (`Launch`/`GoToR`). Không sinh lỗi giả `PAGE_ADDED`/`PAGE_REMOVED` (`original_page_count=0`, `page_count_diff=0`) | Mọi trường hợp còn lại (kể cả khi văn bản khớp 100%). Đánh dấu `visual_diff_applicable=False` (`visual_status="skipped_docx_source"`), không báo thiếu visual là lỗi | **Không bao giờ cấp** vì chưa đối chiếu pixel 1:1 với bản Word gốc (cần xem nhanh ảnh PDF trả về để kiểm tra chữ ký, con dấu) |

> **Lưu ý:** Thay đổi định dạng mức `low` hay chữ ký/con dấu làm thay đổi ảnh vẫn cần rà soát thủ công. Tắt visual (ở `pdf_vs_pdf`/`docx_via_pdf`), thiếu/bỏ qua/thất bại OCR, hết ngân sách diff/quét chữ ẩn/ảnh PNG, chưa kiểm tra đủ liên kết hoặc có nội dung tương tác chưa xác minh đều ngăn cấp `SAFE_EXACT_MATCH`. Kiểm tra chi tiết tại `metadata.warnings`, `metadata.incomplete` và `metadata.checks`.

---

<a id="doc-bao-cao"></a>
## 📋 Cách đọc báo cáo mới & Tự kiểm tra (`pdfcheck selftest`)

### 1. Cách đọc các mục gộp, chữ ký số, đoạn di chuyển & bất thường số tiền

Trên Web UI (4 tab **Tóm tắt** · **Điểm khác biệt** · **Hình ảnh trang** · **Chữ ẩn & ký tự lạ**), báo cáo HTML offline và tóm tắt CLI, các thay đổi nguyên tử được gom thông minh để nổi bật rủi ro thực chất mà không làm mất bằng chứng gốc:

| Hạng mục trên báo cáo | Cách hiển thị & ý nghĩa khi rà soát |
| --- | --- |
| **Văn bản có dấu hiệu khung chữ ký số** | Thêm ghi chú để người dùng kiểm tra người ký, thời điểm ký và nội dung khung chữ ký; giữ nguyên loại thay đổi, mức rủi ro và mã rủi ro từ quy tắc thông thường. Không xác minh chứng thư hoặc tính hợp lệ mật mã; ghi chú không làm giảm mức cảnh báo hay bỏ qua thay đổi. |
| **Dòng gộp khác biệt khoảng trắng**<br>`N khác biệt chỉ do khoảng trắng — đã ẩn` | Chỉ gom các thay đổi văn bản mức `low` mà chuỗi từ/số sau khi tách khoảng trắng (gồm dấu cách, NBSP `U+00A0`, tab, xuống dòng) hoàn toàn không đổi kể cả ở biên ngữ cảnh — không áp dụng nếu đổi hoa/thường, dấu, ký hiệu (như dấu trừ `U+2212`), ranh giới từ/số hoặc ký tự vô hình/BiDi. Thu gọn thành một mục đóng mặc định ở cuối danh sách (CLI ghi `N khác biệt chỉ do khoảng trắng`; bấm mở để xem từng dòng và nhảy về trang; trong trích đoạn diff, NBSP hiển thị như dấu cách thường, còn ký tự ẩn vẫn hiện `⟨U+…⟩`). Không cộng vào `risk_summary.total_changes`, nhưng vẫn giữ trong mảng JSON `changes` (`"whitespace_only": true`), vẫn làm `Strict < 100%` (`REVIEW_REQUIRED`) và vẫn trả mã thoát `1` với `--fail-on any`. |
| **Nhóm trang / khối một phía**<br>`Trang X–Y chỉ có trong bản B` *(hoặc `bản A`)* | Gộp dải trang liền nhau chỉ có ở một phía (hoặc khối thêm/xóa thuần `>= 40` ký tự sau thu gọn khoảng trắng gắn liền biên dải; với Bản A là Word `text_only` không có số trang thì hiện **`Khối văn bản chỉ có trong bản A`**). Mỗi nhóm trong `page_groups` được đếm **1 lần** trong `risk_summary` theo mức rủi ro cao nhất của các mục con. Nếu trang ở biên dải chỉ thêm/xóa một phần, nhóm ghi rõ **`Trang X có phần nội dung trùng`** (các sửa đổi khác ngoài khối trên trang đó vẫn tách riêng). Khi mở nhóm, từng trang/khối được gắn nhãn nhận diện theo văn bản nếu khớp mẫu:<br>• **`Trang ký số`** (`digital_signature`, ưu tiên): có `Digitally signed by` hoặc `Ký bởi`.<br>• **`Phụ lục`** (`appendix`): có dòng tiêu đề `PHỤ LỤC` hoặc đủ 4 tiêu đề cột `STT` / `HẠNG MỤC` / `ĐƠN VỊ` / `SỐ LƯỢNG` trong phạm vi `160` ký tự. |
| **Đoạn di chuyển**<br>`Đoạn di chuyển từ trang X sang trang Y` | Ghép cặp một-một bảo thủ giữa một khối xóa thuần và một khối thêm thuần (ngoài mục khoảng trắng và nhóm một phía) có độ dài sau thu gọn khoảng trắng `>= 40` ký tự, độ tương đồng ký tự `>= 0,90` trong ngân sách `WorkBudget` hữu hạn và thực sự đổi vị trí (nếu Bản A là Word `text_only` thì ghi vị trí ký tự trong văn bản Word), hỗ trợ nhảy tới cả trang nguồn (A) lẫn trang đích (B). Đoạn di chuyển giữ nguyên nội dung mang mức `low`; nếu vừa đổi chỗ vừa sửa chữ/số bên trong, báo cáo tô đậm phần sửa và chấm `risk_level` / `risk_codes` theo vùng chỉnh sửa thực tế. Các đoạn lặp lại, hòa điểm hoặc chạm trần ngân sách giữ nguyên ở dạng xóa/thêm. |
| **Bất thường tiền bằng số & bằng chữ**<br>`Số tiền bằng số và bằng chữ không khớp` | Rà soát nội bộ **từng tài liệu độc lập** (cả Bản A và Bản B — bắt được ngay cả khi hai bản giống hệt nhau nhưng tự mâu thuẫn giữa số và chữ), hiển thị trong tab **`Chữ ẩn & ký tự lạ`** với mã `amount_words_mismatch` và mức **`critical`** (`HIGH_RISK_ALERT`, tính vào `anomaly_count`). Hỗ trợ số nguyên đồng không âm `0..999.999.999.999.999` kèm `đồng` / `VNĐ` / `VND` đi với mốc `Bằng chữ:` hoặc `(Bằng chữ: …)` gần phía sau (tối đa `240` ký tự và `3` lần xuống dòng, không qua dòng trống hay khoản tiền khác; nhận biến thể `nghìn`/`ngàn`, `tỷ`/`tỉ`, `linh`/`lẻ`, `mươi`/`mười`, `mốt`/`tư`/`lăm`, hậu tố `đồng`/`đồng chẵn`, kể cả cụm vắt qua 2 trang PDF liền kề; bỏ qua cặp mơ hồ hoặc không đọc được). Báo cáo nêu rõ `Bản A`/`Bản B`, vị trí (`Trang X`, `Văn bản Word` hoặc `Trang X của bản dựng Word`), số ghi, cụm bằng chữ và số tiền đọc được từ chữ. |

> **Tương thích ngược JSON:** Các trường (`DiffChange.whitespace_only` mặc định `false`, `DiffChange.clause_heading` / `clause_anchor` mặc định `null`, `ComparisonReport.page_groups` mặc định `[]`, `HiddenTextAnomaly.amount_words` mặc định `null`, `VisualPage.diff_boxes` mặc định `[]`, `change_type="moved"`, `anomaly_type="amount_words_mismatch"`) đều tương thích với JSON báo cáo từ phiên bản trước khi nạp lại hoặc gửi tới `POST /api/report/html`.

### 2. Tự kiểm tra độ nhạy phát hiện với `pdfcheck selftest`

Lệnh `selftest` tạo bản sao đột biến có kiểm soát từ một tệp PDF số hóa bất kỳ trong thư mục tạm cô lập (`PdfWorker`), chạy đối chiếu thật (`ocr_mode=off`, `visual_scope=none`) rồi chấm điểm trên từng phát hiện chi tiết. **Tệp PDF nguồn không bị sửa đổi và không có tệp tạm nào sinh cạnh tệp nguồn.**

```bash
# Cú pháp: pdfcheck selftest <file.pdf> [--seed N] [--output-json]
pdfcheck selftest "hop-dong-mau.pdf"
pdfcheck selftest "hop-dong-mau.pdf" --seed 42
pdfcheck selftest "hop-dong-mau.pdf" --seed 0 --output-json
```

- **7 loại đột biến thử nghiệm (tối đa 1 ca/loại, vùng sửa tách biệt, tất định theo `--seed`, mặc định `0`):**
  1. **`Số tiền`** (`money`) — đổi 1 chữ số trong khoản tiền → kỳ vọng `FINANCIAL_OR_PERCENT_CHANGED` (`critical`).
  2. **`Ngày tháng`** (`date`) — đổi chữ số ngày sang một ngày lịch hợp lệ khác → kỳ vọng `NUMBER_OR_DATE_CHANGED` (`high`).
  3. **`Tỷ lệ phần trăm`** (`percent`) — đổi 1 chữ số trước `%` → kỳ vọng `FINANCIAL_OR_PERCENT_CHANGED` (`critical`).
  4. **`Từ phủ định`** (`negation`) — xóa từ nguyên vẹn `không` (trừ từ ghép loại trừ như `hàng không`) → kỳ vọng `NEGATION_FLIP` (`critical`).
  5. **`Vai trò Bên A/B`** (`party_role`) — đổi `Bên A` ↔ `Bên B` → kỳ vọng `PARTY_ROLE_SWAP` (`critical`).
  6. **`Chữ trắng`** (`white_text`) — chèn marker chữ trắng `10 pt` vào vùng trống trên nền sáng → kỳ vọng `white_or_camouflaged_text` (`critical`).
  7. **`Chữ siêu nhỏ`** (`tiny_text`) — chèn marker cỡ `2 pt` vào vùng trống an toàn → kỳ vọng `tiny_font_text` (`medium`).
- **Ý nghĩa bảng kết quả (`Đột biến | Trang | Kết quả | Chi tiết`) & dòng tổng kết:**
  - **`Bắt được`**: Đột biến đã áp dụng và được bắt đúng trang, đúng trích đoạn/ngữ cảnh glyph (hoặc bbox + marker với chữ ẩn), đạt từ mức rủi ro kỳ vọng trở lên và khớp đúng mã kỳ vọng (`status: "detected"`, `code_mismatch: false`).
  - **`Bắt được (mã khác: …)`**: Đột biến vẫn được bắt đúng vị trí và đạt **từ mức rủi ro kỳ vọng trở lên** (vẫn tính vào số ca bắt được), nhưng bộ phân loại gắn mã rủi ro khác phù hợp ngữ cảnh mạnh hơn (ví dụ sửa ngày nằm cạnh số tài khoản ngân hàng được gắn `PARTY_OR_BANK_CHANGED` mức `critical` thay vì `NUMBER_OR_DATE_CHANGED` mức `high`; trong JSON là `status: "detected"`, `code_mismatch: true`, `matched_codes: [...]`). Nếu mức rủi ro thực tế thấp hơn mức kỳ vọng thì bị chấm là **`Bỏ sót`**.
  - **`Bỏ sót`**: Đột biến đã áp dụng nhưng không tìm thấy phát hiện chi tiết thỏa bằng chứng hoặc mức rủi ro thấp hơn kỳ vọng (`status: "missed"`).
  - **`Bỏ qua`**: Tài liệu không có mẫu văn bản số phù hợp (ví dụ PDF scan thuần ảnh hoặc không có mẫu đó) hay không có vùng glyph/vùng trống an toàn (`status: "skipped"`, cột `Chi tiết` nêu rõ lý do; không tính vào mẫu số `applied`). Nếu cả 7 loại đều bỏ qua (`applied = 0`), lệnh in **`Không có đột biến áp dụng được. Tỷ lệ phát hiện không xác định.`** (`detection_rate: null` trong JSON).
- **Cờ `--output-json`:** In đúng một tài liệu JSON ra `stdout` gồm `seed`, `mutations`, `applied`, `detected`, `missed`, `skipped` và `detection_rate` (`0.0..1.0` hoặc `null`); thông báo lỗi ghi ra `stderr`.
- **Mã thoát (`Exit Code`) của `pdfcheck selftest`:**
  - `0`: Mọi đột biến áp dụng được đều bắt được (`missed == 0`, gồm cả `Bắt được (mã khác: …)` và trường hợp `applied == 0`), hoặc gọi `--help`.
  - `1`: Bỏ sót ít nhất một đột biến đã áp dụng (`missed >= 1`).
  - `2`: Lỗi đối số/đầu vào, tệp PDF không tồn tại/hỏng/khóa mật khẩu/vượt giới hạn tài nguyên, lỗi tạo hoặc hậu kiểm đột biến (`PDF_MUTATION_ERROR`), hoặc lỗi worker/timeout.

---

## 📚 Tài liệu tham chiếu chuyên sâu

<details>
<summary><strong>⌨️ 1. Hướng dẫn CLI đầy đủ (<code>pdfcheck compare</code>, <code>pdfcheck selftest</code>, <code>pdfcheck serve</code>, <code>DoubleCheckPDF.exe</code>) &amp; Exit Code <code>0 / 1 / 2</code></strong></summary>

<br />

#### Ví dụ lệnh thường dùng (`pdfcheck` hoặc `python -m pdf_checker`)

```bash
# So sánh 2 file PDF, bật OCR tự động & xuất báo cáo JSON + HTML
pdfcheck compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --ocr auto --ocr-lang vie+eng --visual --dpi 120 \
  --output-json "bao-cao.json" --output-html "bao-cao.html"

# Đối chiếu bản gốc Word (.docx) với PDF trả về (Hybrid 2 tầng tự động)
pdfcheck compare "hop-dong-goc.docx" "hop-dong-gui-lai.pdf" \
  --docx-mode auto --output-json "bao-cao.json" --output-html "bao-cao.html"

# Chỉ trả về mã thoát 1 khi phát hiện thay đổi/bất thường từ mức high trở lên
pdfcheck compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --fail-on high --quiet --output-json "bao-cao.json"

# Tự kiểm tra khả năng phát hiện 7 loại đột biến trên một tệp PDF
pdfcheck selftest "hop-dong-goc.pdf" --seed 0
pdfcheck selftest "hop-dong-goc.pdf" --seed 0 --output-json

# Chạy qua module; tắt visual khiến kết quả chưa được xác minh đầy đủ
python -m pdf_checker compare "hop-dong-goc.pdf" "hop-dong-gui-lai.pdf" \
  --ocr off --no-visual
```

Hai đối số vị trí bắt buộc của `compare` theo đúng thứ tự: `original_pdf` (`.pdf` hoặc `.docx`) và `modified_pdf` (`.pdf`). Báo cáo được ghi UTF-8 qua file tạm cùng thư mục rồi thay thế đích với quyền **`0600` trên POSIX**, tự tạo thư mục cha còn thiếu và ghi đè báo cáo cũ.

#### Bảng cờ `pdfcheck compare`

| Cờ `compare` | Mặc định | Giá trị / hành vi |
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

Cờ toàn cục: `pdfcheck --help`, `pdfcheck --version`.

#### Bảng đối số &amp; cờ `pdfcheck selftest`

| Đối số / cờ `selftest` | Mặc định | Giá trị / hành vi |
| --- | --- | --- |
| `pdf` *(vị trí, `<file.pdf>`)* | *(bắt buộc)* | Đường dẫn tới tệp PDF nguồn (chỉ đọc, không sửa tệp gốc) |
| `--seed SEED` | `0` | Số nguyên khởi tạo bộ sinh ngẫu nhiên cục bộ cho các đột biến |
| `--output-json` | Tắt | In đúng một tài liệu JSON kết quả ra `stdout` thay cho bảng tiếng Việt |
| `-h`, `--help` | — | Hiện trợ giúp |

#### Bảng cờ `pdfcheck serve` &amp; `DoubleCheckPDF.exe`

| Cờ `pdfcheck serve` | Mặc định / hành vi |
| --- | --- |
| `--host HOST` | `127.0.0.1`; `localhost` được đổi thành `127.0.0.1` |
| `--port PORT` | `8000`, hợp lệ từ `1` đến `65535` |
| `--allow-non-loopback` | Cho phép bind địa chỉ ngoài loopback; mặc định tắt |
| `-h`, `--help` | Hiện trợ giúp |

| Cờ `DoubleCheckPDF.exe` | Mặc định / hành vi |
| --- | --- |
| `--host HOST` | `127.0.0.1`; `localhost` được đổi thành `127.0.0.1` |
| `--port PORT` | `8000` (`0` = hệ thống tự chọn, hợp lệ `0..65535`) |
| `--allow-non-loopback` | Cho phép bind ngoài loopback; mặc định tắt |
| `--no-browser` | Không tự mở trình duyệt khi máy chủ sẵn sàng |
| `--headless` | Chạy không mở cửa sổ trạng thái Tkinter |
| `--version`, `-h`, `--help` | Hiện phiên bản hoặc trợ giúp |

> `DoubleCheckPDF.exe` cũng chuyển tiếp `compare` / `serve` về CLI khi truyền trực tiếp làm tham số đầu tiên, nhưng nên gọi `pdfcheck.exe` cho tác vụ dòng lệnh (bắt buộc dùng `pdfcheck.exe` hoặc `python -m pdf_checker` cho `selftest`). Ngay cả khi bật `--allow-non-loopback`, API vẫn kiểm tra `Host` theo `localhost`, `127.0.0.1`, `[::1]`, `testserver` (có thể kèm cổng hợp lệ); POST phải cùng origin nếu có `Origin` và không có `Sec-Fetch-Site: same-site/cross-site`.

#### Mã thoát (`Exit Code`) của CLI

| Exit code | Ý nghĩa ở `compare` | Ý nghĩa ở `selftest` |
| --- | --- | --- |
| `0` | Không chạm ngưỡng `--fail-on`; `--help` / `--version` cũng trả `0` | Mọi đột biến áp dụng được đều bắt được (`missed == 0`, kể cả khi `applied == 0`), hoặc `--help` |
| `1` | Báo cáo chạm điều kiện thất bại của `--fail-on` | Bỏ sót ít nhất một đột biến đã áp dụng (`missed >= 1`) |
| `2` | Lỗi đối số/đầu vào, tệp PDF/Word không hợp lệ (`.doc`, `.docm`, mã hóa, ZIP bomb/XXE), lỗi worker/timeout hoặc lỗi ghi file được CLI xử lý | Lỗi đối số/đầu vào, tệp PDF không hợp lệ/mã hóa/vượt trần bảo mật, lỗi sinh/xác minh đột biến hoặc lỗi worker/timeout |

- **`--fail-on any` (ở `compare`) chỉ trả `0` khi verdict là `SAFE_EXACT_MATCH` và kiểm tra đầy đủ**: Strict/Normalized khớp 100%, không có thay đổi văn bản (kể cả thay đổi chỉ do khoảng trắng `whitespace_only`), không có bất thường, lệch số trang/kích thước, thay đổi liên kết hay khác biệt hình ảnh; không có `metadata.incomplete` hoặc `metadata.checks.incomplete`. Do đó trường hợp chỉ khác khoảng trắng, `--no-visual`, trang cần OCR và Tầng 2 (`docx_vs_pdf`) đều trả mã `1` ở ngưỡng mặc định này.
- Với **`medium` / `high` / `critical` (ở `compare`)**: mã `1` kích hoạt khi mức cao nhất của từng thay đổi trong `changes` (bao gồm các mục con của `page_groups` và mục `moved`) hoặc từng bất thường trong `anomalies` (bao gồm `amount_words_mismatch` mức `critical`) đạt/vượt ngưỡng. Lệch số trang luôn trả `1` ở `pdf_vs_pdf` và `docx_via_pdf` thông thường, nhưng **không** kích hoạt mã `1` ở `docx_vs_pdf` hay trường hợp **Font Drift Guard** của `docx_via_pdf` (khi không có `page_added`/`page_removed`); thay đổi liên kết trả `1` với `medium`/`high`, còn `critical` không thất bại chỉ vì liên kết. Kiểm tra chưa đầy đủ hoặc chỉ khác hình ảnh không tự làm các ngưỡng tùy chỉnh này thất bại: **mã `0` ở ngưỡng tùy chỉnh không đồng nghĩa an toàn**.

</details>

<details>
<summary><strong>🌐 2. Danh sách REST API Endpoints &amp; Cấu hình Web UI (<code>/</code>, <code>/api/health</code>, <code>/api/compare</code>, <code>/api/visual-page</code>, <code>/api/report/html</code>)</strong></summary>

<br />

Base URL mặc định: `http://127.0.0.1:8000`. Các endpoint nhận tệp dùng `multipart/form-data`. Không lưu ID tài liệu trên server — mỗi lần gọi cần gửi lại tệp nguồn. `/docs` và `/redoc` bị tắt; schema mặc định ở `/openapi.json`.

| Phương thức / Endpoint | Tham số chính / Kết quả |
| --- | --- |
| `GET /` | Web UI tĩnh; tài nguyên phục vụ tại `/static/` |
| `GET /api/health` | Trả `status`, `version`, `tesseract_available`, `tesseract_languages`, `docx_converter_available`, `docx_converter_engine` (`"ms_word"`, `"libreoffice"` hoặc `null`) |
| `POST /api/compare` | Bắt buộc `original_file` (`.pdf` hoặc `.docx`), `modified_file` (chỉ `.pdf`); tùy chọn `ocr_mode=auto` (`auto`/`force`/`off`), `ocr_lang=vie+eng`, `visual_scope=changed_only` (`changed_only`/`all`/`none`), `visual_dpi=120` (**72..200**), `docx_mode=auto` (`auto`/`text_only`); trả `ComparisonReport` |
| `POST /api/visual-page` | `original_file`, `modified_file`, `page_original`, `page_modified`, `dpi=150` (**72..250**), `preview_only=false`; bắt buộc có ít nhất một số trang tính từ **1** và file tương ứng; trả `VisualPageResult` kèm PNG base64 và `diff_boxes` |
| `POST /api/report/html` | Body là JSON `ComparisonReport` hoàn chỉnh; trả file HTML attachment (`pdf-diff-report-<ten>.html`, cắt cả đuôi `.docx` và `.pdf`), không cần gửi lại tệp nguồn |

#### Chi tiết `/api/visual-page` &amp; Các chế độ Web UI

- **`preview_only=false` (mặc định):** số trang bỏ trống/`null`/`none` hiểu là không có phía đó (thêm/xóa trang). Nếu `original_file` là `.docx` và có `page_original`, server chuyển `.docx → PDF` ở Pha 2 để dựng ảnh 2 bên (trả `VISUAL_DIFF_UNSUPPORTED_FOR_DOCX` `400` nếu thiếu MS Word/LibreOffice).
- **`preview_only=true`:** chỉ trả ảnh xem trước sạch của trang PDF trả về (`modified_png_b64`, không overlay); bắt buộc có `page_modified` và không chấp nhận `page_original` (`400` `VISUAL_DIFF_UNSUPPORTED_FOR_DOCX` với `.docx`, `400` `INVALID_PAGE_NUMBER` với PDF).
- **Web UI &amp; `visual_scope`:** `changed_only` (mặc định) vẫn kiểm tra pixel mọi cặp trang nhưng chỉ đưa kết quả/ảnh cần thiết vào báo cáo; `all` đưa mọi trang; `none` tắt kiểm tra hình ảnh. Tải ảnh theo nhu cầu (`120`/`150`/`200` DPI, mặc định `150`) là thao tác riêng, không tự cập nhật verdict của báo cáo trước đó. Vùng khoanh và ảnh phủ bỏ qua lệch ≤2 px ở mép chữ do dàn chữ lại khi xuất PDF; cờ khớp/sai khác pixel RGB vẫn kiểm tra chính xác, không áp dụng dung sai này. Trên Tab **Hình ảnh trang**, chế độ **Chồng lớp** mặc định làm mờ nhẹ nền trùng khớp để làm nổi sai lệch và khung SVG `diff_boxes` (cũng có thể chuyển sang **Song song** hoặc **Kéo màn**).

#### Ví dụ gọi API bằng `curl`

```bash
curl --fail-with-body http://127.0.0.1:8000/api/health

curl --fail-with-body http://127.0.0.1:8000/api/compare \
  -F 'original_file=@hop-dong-goc.docx' \
  -F 'modified_file=@hop-dong-gui-lai.pdf' \
  -F 'docx_mode=auto' -F 'ocr_mode=auto' -F 'visual_dpi=120' -o bao-cao.json

curl --fail-with-body http://127.0.0.1:8000/api/report/html \
  -H 'Content-Type: application/json' --data-binary @bao-cao.json -o bao-cao.html
```

#### Giới hạn payload &amp; Mã lỗi JSON (`{"detail": "...", "error_code": "..."}`)

- Giới hạn mặc định: **50 MiB/file**, **200 trang/PDF**; multipart tối đa `2 × trần file + 64 KiB` overhead, tối đa **2 file + 6 trường** (`MAX_FORM_FIELDS = 6`), mỗi trường tối đa **1.024 byte**. Body JSON báo cáo tối đa **50 MiB**, độ sâu tối đa **32**, ngân sách cấu trúc/phân cách **250.000**; HTML xuất ra trần **50 MiB**.
- `400`: `INVALID_PDF_MAGIC`, `CORRUPT_PDF`, `INVALID_DOCX_MAGIC`, `CORRUPT_DOCX`, `UNSUPPORTED_DOC_FORMAT`, `MODIFIED_MUST_BE_PDF`, `VISUAL_DIFF_UNSUPPORTED_FOR_DOCX`, `INVALID_OCR_LANG`, `INVALID_PAGE_NUMBER`, `EMPTY_FILE`
- `403`: `INVALID_ORIGIN` (POST khác origin)
- `408`: `BODY_TIMEOUT` (đọc body quá 15 giây)
- `413`: `FILE_TOO_LARGE`, `TOO_MANY_PAGES`, `TEXT_LIMIT_EXCEEDED`, `PDF_RESOURCE_LIMIT`, `DOCX_RESOURCE_LIMIT`
- `422`: `ENCRYPTED_PDF`, `ENCRYPTED_DOCX`, `MACRO_ENABLED_DOCX`, `VALIDATION_ERROR`
- `500` / `503` / `504`: `PDF_WORKER_ERROR`, `DOCX_CONVERSION_FAILED`, `SERVER_BUSY`, `PDF_TIMEOUT`

</details>

<details>
<summary><strong>⚖️ 3. Bảng quy tắc phân loại rủi ro (CRITICAL / HIGH / MEDIUM / LOW), Quét chữ ẩn &amp; Chỉ số Strict vs Normalized</strong></summary>

<br />

#### Hai chỉ số độ giống nhau (`Strict` &amp; `Normalized`)

- **Strict:** So sánh văn bản trích xuất sau chuẩn hóa NFC (dấu tiếng Việt dựng sẵn/tổ hợp tương đương chuẩn được coi là giống nhau) và kết thúc dòng `CRLF`/`CR` thành `LF`; vẫn giữ hoa/thường, dấu câu, khoảng trắng, tab, ký tự zero-width, BiDi và fullwidth.
- **Normalized:** Áp dụng Unicode NFKC, loại bỏ các ký tự định dạng vô hình/BiDi trong bộ chuẩn hóa, đổi khoảng trắng không ngắt, gộp chuỗi khoảng trắng/xuống dòng và bỏ khoảng trắng hai đầu (không chuyển toàn bộ văn bản thành chữ thường).
- **Công thức:** `2 × số ký tự khớp / (số ký tự gốc + số ký tự đối chiếu) × 100`, tổng hợp sau ghép trang và diff văn bản, làm tròn 2 chữ số. Nội dung chưa khớp tuyệt đối bị chặn trần tối đa `99,99%`. Lưu ý `Normalized = 100%` vẫn có thể đi kèm ký tự ẩn hoặc khác biệt `Strict`.

#### 10 quy tắc phân loại rủi ro (Việt / Anh) &amp; nhận diện chữ ký số

Đây là bộ quy tắc xác định dựa trên từ khóa Việt/Anh và ngữ cảnh trước/sau thay đổi (không phải mô hình xác suất). Một thay đổi có thể khớp nhiều mã và **mức cao nhất** quyết định `risk_level`. Trong `risk_summary`, các bộ đếm `critical`/`high`/`medium`/`low` và `total_changes` đếm **các mục chính** (mỗi thay đổi thường hoặc `moved` tính 1 mục, mỗi nhóm `page_groups` tính 1 mục theo mức cao nhất của mục con, bỏ qua các dòng `whitespace_only=true`); bất thường được đếm riêng trong `anomaly_count`.

| Mức | Mã / quy tắc |
| --- | --- |
| `critical` | `PAGE_ADDED`, `PAGE_REMOVED`: thêm/xóa cả trang |
| `critical` | `PARTY_ROLE_SWAP`: đổi chủ thể/vai trò (`Bên A → Bên B`, `bên mua → bên bán`, `buyer → seller`…) |
| `critical` | `NEGATION_FLIP`: thêm/bớt/đổi phủ định, miễn trừ, ngoại lệ (`không`, `miễn trừ`, `trừ khi`, `not`, `unless`, `waiver`…; có loại trừ cụm như `hàng không`, `No.` chỉ số hiệu) |
| `critical` | `PARTY_OR_BANK_CHANGED`: đổi giá trị chữ/số trong ngữ cảnh tài khoản, ngân hàng, MST, CCCD, IBAN/SWIFT… |
| `critical` | `FINANCIAL_OR_PERCENT_CHANGED`: đổi đơn vị tiền/tỷ lệ/quy mô hoặc số trong ngữ cảnh tài chính, thanh toán, phạt |
| `high` | `NUMBER_OR_DATE_CHANGED`: đổi số, ngày hoặc đơn vị thời hạn khi chưa thuộc quy tắc tài chính/định danh |
| `high` | `LEGAL_CLAUSE_MODIFIED`: chạm từ khóa pháp lý nhạy cảm về trách nhiệm, thanh toán, chấm dứt/gia hạn, SHTT/bảo mật, tranh chấp, nghĩa vụ |
| `high` | `SUBSTANTIAL_CLAUSE_CHANGE`: sửa từ `40` ký tự; hoặc thêm/xóa đoạn từ `6` từ, hay từ `4` từ có dấu kết câu |
| `medium` | `TEXT_CONTENT_CHANGED`: thay đổi từ/chữ/hoa thường chưa trúng quy tắc cao hơn |
| `low` | `FORMATTING_OR_WHITESPACE`: chỉ khoảng trắng/xuống dòng/dấu câu, không đổi từ/số hay ký hiệu tiền/% |
| Ghi chú chữ ký số | Chỉ bổ sung thông tin nhận diện khung chữ ký; không đặt mức `low`, không thay đổi mức rủi ro đã tính và không xác thực chữ ký. |

#### Quét chữ ẩn, bất thường số tiền, liên kết &amp; nội dung tương tác chưa xác minh

- **Trên PDF:** chữ trắng/gần trắng trên nền sáng và BiDi mức `critical`; chữ ngoài trang, render vô hình, Unicode vô hình và homoglyph trong ngữ cảnh Latin/chữ số mức `high`; font `0 < size < 2 pt` mức `high`, `2 <= size < 4 pt` mức `medium`. Lớp OCR render ẩn được tách xử lý riêng để không báo nhầm PDF scan là gian lận.
- **Trên Word (`.docx` XML — áp dụng cho cả Tầng 1 và Tầng 2):** chữ ẩn `w:vanish` / `w:webHidden` (kế thừa từ `styles.xml`, loại trừ paragraph mark `<w:pPr>/<w:rPr>/<w:vanish/>`) tạo `docx_vanished_text` (`critical`) và bị tách khỏi văn bản hiển thị; chữ trắng/trùng màu nền (`w:color` trên nền sáng `luminance >= 128`, hoặc khớp `w:shd`/`w:highlight` trong dung sai `±15` mỗi kênh RGB) tạo `white_or_camouflaged_text` (`critical`); cỡ chữ `w:sz`/`w:szCs` `< 2 pt` mức `high` và `2..4 pt` mức `medium` (`tiny_font_text`); Track Changes chưa chốt (`w:ins`/`w:moveTo` giữ vào luồng hiệu lực khớp xuất PDF, `w:del`/`w:moveFrom` tách khỏi văn bản chính) được gom nhóm thành `docx_track_changes` (`high`); bình luận trong `word/comments.xml` tạo `docx_hidden_comment` (`medium`); đồng thời quét Unicode vô hình, BiDi override và homoglyph trên thân bài, header/footer, footnote/endnote, comment và văn bản `w:vanish`.
- **Đối chiếu tiền bằng số và bằng chữ (`amount_words_mismatch` — cả Bản A và Bản B):** kiểm tra độc lập từng tài liệu đã trích xuất (trên PDF theo trang, kể cả văn bản OCR nếu được bật; trên `.docx` theo luồng văn bản hiệu lực XML và định vị sang trang PDF chuyển đổi khi khớp duy nhất), phát hiện số nguyên `0..999.999.999.999.999` kèm `đồng`/`VNĐ`/`VND` lệch với cụm sau `Bằng chữ:` gần kề ở mức `critical`.
- **Liên kết:** so fingerprint của đích/hành động/vị trí và thuộc tính liên quan (hoặc đối chiếu External URI từ `.rels` và field `HYPERLINK` của `.docx` với liên kết/hành động ngoài trên PDF trả về). Thay đổi đẩy verdict lên `HIGH_RISK_ALERT`, ghi vào `metadata.checks.link_changes`, không mở URL hay thực thi hành động PDF/Word.
- **Nội dung chưa xác minh (`interactive_content`):** bookmark **`/Outlines`**, lớp tùy chọn **`/OCProperties`**, ảnh thay thế khi in **`/Alternates`**, appearance của liên kết **`/Link /AP`**, JavaScript, action khi mở, biểu mẫu, tệp nhúng, annotation khác trên PDF; và OLE nhúng (`word/embeddings/`), ActiveX (`word/activex/`), `attachedTemplate` ngoài, trường động (`INCLUDETEXT`/`INCLUDEPICTURE`/`DDE`/`DDEAUTO`/`LINK`/`IMPORT`) trên `.docx`. Khi xuất hiện sẽ ghi cảnh báo và chặn `SAFE_EXACT_MATCH`. `/AP` của đồ họa/annotation còn được kiểm tra trong preflight tài nguyên.

</details>

<details id="bao-mat">
<summary><strong>🛡️ 4. Vành đai Bảo mật PDF/OOXML &amp; Quyền riêng tư 100% Offline</strong></summary>

<br />

- **Offline hoàn toàn:** HTML/CSS/JS phục vụ từ chính ứng dụng; không CDN, không font từ xa, không gọi API ngoài hay tải URL nhúng trong PDF. Trình duyệt chỉ giao tiếp với server cục bộ; không có cơ sở dữ liệu hay lưu trữ tệp upload lâu dài.
- **Upload trong RAM:** Multipart dùng bộ đệm giới hạn (`MAX_FORM_FILES = 2`, `MAX_FORM_FIELDS = 6`, tối đa `1.024` byte/trường), đọc theo khối `64 KiB` và đóng khi kết thúc. Tối đa `4` lượt nhận body đồng thời, `2` worker song song, `1` lượt xuất HTML; timeout đọc body `15` giây.
- **Worker tiến trình riêng (`spawn`):** CLI/API xử lý PDF và Pha 1/Pha 3 của `.docx` trong tiến trình `spawn` riêng, timeout `120` giây, trần bộ nhớ **1 GiB** (`PDF_WORKER_MEMORY_BYTES`):
  - *macOS / Linux:* giới hạn không gian địa chỉ qua `RLIMIT_AS` (macOS tính cả không gian ảo đã dành sẵn).
  - *Windows:* áp dụng **Win32 Job Object** (`JOB_OBJECT_LIMIT_PROCESS_MEMORY` + `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`), giới hạn RAM worker 1 GiB và buộc hệ điều hành chấm dứt toàn bộ tiến trình con (như `tesseract.exe`) khi worker đóng; các lệnh OCR chạy nền với cờ `CREATE_NO_WINDOW`. Worker bị dừng khi quá hạn; API cũng dừng khi client ngắt kết nối.
- **Cô lập chuyển đổi Word → PDF (Tầng 1):** Pha 2 (`docx_converter.py`) chỉ chạy sau khi `.docx` vượt qua kiểm tra OOXML ở Pha 1, trong subprocess riêng **ngoài** `PdfWorker` (`DOCX_CONVERT_TIMEOUT_SECONDS = 45` giây, tự dọn cây tiến trình nếu quá hạn hoặc client ngắt kết nối). Dùng thư mục tạm trên đĩa (`0700` trên POSIX) với tên cố định `input.docx`/`output.pdf`, truyền đường dẫn qua biến môi trường `PDFCHECK_DOCX_IN`/`PDFCHECK_DOCX_OUT` (không nội suy tên file người dùng vào lệnh shell/PowerShell). Trên Windows, PowerShell STA đặt `Visible = $false`, `DisplayAlerts = 0`, `AutomationSecurity = 3` (tắt macro), mở `ReadOnly = $true` và chỉ thoát Word nếu không còn tài liệu khác; LibreOffice chạy `--headless` với profile tạm cô lập. PDF sinh ra được hậu kiểm qua `validate_pdf_bytes` và `open_pdf_safely`. Word/LibreOffice không được tìm từ CWD; Tesseract trên Windows loại trừ CWD, còn trên hệ khác dùng `PATH`.
- **Bảo mật OOXML (`.docx`) — chống ZIP bomb, XXE/DTD &amp; Macro:**
  - Từ chối `.doc` cũ (`UNSUPPORTED_DOC_FORMAT`), `.docm` / `word/vbaProject.bin` / `vbaData.xml` / Content-Type `macroEnabled` (`MACRO_ENABLED_DOCX`), và `.docx`/entry mã hóa (`ENCRYPTED_DOCX`).
  - Chống ZIP bomb &amp; path traversal: tối đa **2.000** entry (`MAX_DOCX_ENTRIES`), **16 MiB**/entry (`MAX_DOCX_MEMBER_BYTES`), **64 MiB** tổng giải nén (`MAX_DOCX_UNCOMPRESSED_BYTES`), tỷ lệ nén tối đa **100:1** với entry > 64 KiB (`MAX_DOCX_COMPRESSION_RATIO`), đọc khối 64 KiB; chặn `..`, đường dẫn tuyệt đối, `\`, null byte, ký tự điều khiển, symlink và entry trùng tên; bắt buộc có `[Content_Types].xml` và `word/document.xml` (hoặc target từ `_rels/.rels`); không giải nén `word/media/*` (chỉ đếm ảnh từ thư mục ZIP).
  - Chống XXE / DTD / XML bomb: xử lý BOM/encoding an toàn, chặn mọi phần XML chứa `<!DOCTYPE` hoặc `<!ENTITY`; tối đa độ sâu **256** (`DOCX_MAX_XML_DEPTH`) và **500.000** node XML (`DOCX_MAX_XML_NODES`).
- **Đường dẫn Tesseract an toàn (Windows):** Chỉ tìm trong `tesseract\` cạnh `.exe` / `_MEIPASS`, `Program Files\Tesseract-OCR` và `PATH`; không tìm `tesseract.exe` trong thư mục làm việc hiện tại (CWD).
- **Preflight PDF:** Kiểm tra header `%PDF-`, PDF hỏng/cần mật khẩu, số trang; trần `100.000` object, `32 MiB`/stream sau giải mã, `128 MiB` ngân sách giải mã, `16 triệu` pixel/ảnh PDF; kiểm tra ảnh nội tuyến, chuỗi bộ lọc/tham số giải mã và hình học JPEG trước render (`PDF_RESOURCE_LIMIT`).
- **OCR / Render &amp; Tệp tạm:** Mặc định tối đa `50` lần thử OCR trang/tài liệu, timeout `30` giây/trang, raster OCR `200` DPI với `--psm 6`. `auto` kích hoạt OCR ở trang có `< 30` ký tự sau strip và có ảnh/nét vẽ hoặc không có chữ. Ảnh render cạnh tối đa `3.000 px`. Văn bản tối đa `500.000` ký tự/trang, `10 triệu` ký tự/tài liệu. Ảnh/text OCR có thể ghi tạm vào `TemporaryDirectory` trên đĩa (`0700` trên POSIX) và dọn sạch khi kết thúc; Word và selftest cũng dùng tệp tạm trên đĩa; file báo cáo CLI ghi quyền `0600` trên POSIX. Thiếu một gói ngôn ngữ vẫn có thể trả OCR thành công với gói còn lại.
- **Báo cáo &amp; HTTP Headers:** Văn bản động escape HTML, UI dùng text node; ngân sách ảnh base64 `24 MiB` / `36 triệu` pixel; HTML trần `50 MiB` với CSP `default-src 'none'; style-src 'unsafe-inline'; img-src data:;`. HTTP kèm `Content-Security-Policy`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`.
- **Biến môi trường cấu hình trần (đọc lúc nạp module):** `PDFCHECK_MAX_FILE_MB` mặc định `50` (kẹp `1..200`, đơn vị MiB) và `PDFCHECK_MAX_PAGES` mặc định `200` (kẹp `1..500`). Giá trị rỗng/không phải số nguyên dùng mặc định; khởi động lại tiến trình sau khi đổi. Web UI vẫn giữ trần chọn file `50 MiB`.

</details>

<details id="build-va-kiem-chung">
<summary><strong>🛠️ 5. Cấu trúc mã nguồn, Tự build Windows <code>.exe</code>, Kiểm thử (1.265 tests) &amp; Giấy phép</strong></summary>

<br />

#### Cấu trúc thư mục mã nguồn (`src/pdf_checker/`)

```text
src/pdf_checker/
├── __init__.py                # Phiên bản gói (0.4.0b1)
├── __main__.py                # Điểm vào python -m pdf_checker
├── api.py                     # FastAPI server, upload RAM, /api/compare, /api/visual-page, /api/report/html
├── cli.py                     # CLI pdfcheck compare / selftest / serve & exit code 0/1/2
├── launcher.py                # Trình khởi chạy GUI Windows DoubleCheckPDF.exe
├── service.py                 # Điều phối pipeline Hybrid 2 tầng & cô lập tiến trình PdfWorker
├── security.py                # Vành đai bảo mật PDF/OOXML, preflight, giới hạn tài nguyên & Tesseract path
├── models.py                  # Schema Pydantic (ComparisonReport, DiffChange, PageGroup, VisualPage...)
├── extractor.py               # Trích xuất PDF, OCR auto/force, gộp dòng tab-leader & hình học /Sig
├── docx_extractor.py          # Parser OOXML thuần Python, quét chữ ẩn, Track Changes (gom nhóm) & XML
├── docx_converter.py          # Chuyển đổi .docx -> .pdf cô lập qua MS Word COM / LibreOffice
├── signature_appearance.py    # Ghi chú văn bản có dấu hiệu khung chữ ký, không xác thực mật mã
├── clause_locator.py          # Định vị tiêu đề điều khoản/phụ lục theo tọa độ văn bản diff
├── diff_engine.py             # Đối chiếu cấp ký tự, chỉ số Strict / Normalized và ghi chú chữ ký để tham khảo
├── moved_blocks.py            # Ghép cặp bảo thủ đoạn văn bản di chuyển giữa Bản A và Bản B
├── page_coverage.py           # Gom nhóm dải trang / khối văn bản chỉ có ở một phía
├── risk_analyzer.py           # 10 quy tắc chấm điểm rủi ro pháp lý Việt/Anh, độc lập với ghi chú chữ ký
├── report_items.py            # Chiếu kết quả thành danh sách chính & mục chỉ khoảng trắng đã ẩn
├── hidden_text.py             # Quét chữ trắng, cỡ chữ < 4pt, chữ ngoài trang, Unicode vô hình, BiDi, homoglyph
├── amount_words.py            # Bộ đọc & phân tích số tiền bằng chữ tiếng Việt (0..999.999.999.999.999 đồng)
├── amount_check.py            # Đối chiếu số tiền bằng số với cụm "Bằng chữ:" trên từng bản (PDF & .docx)
├── visual_diff.py             # Đối chiếu pixel RGB, tạo ảnh phủ & hộp khác biệt diff_boxes
├── reporter.py                # Xuất báo cáo JSON & HTML độc lập 100% offline (CSP strict)
├── selftest_mutations.py      # Sinh 7 loại đột biến pháp lý/chữ ẩn có seed cho PDF
├── selftest.py                # Chạy đối chiếu cô lập & chấm điểm tỷ lệ phát hiện của selftest
└── static/                    # Web UI offline 4 tab (index.html, app.js, summary-*.js, styles.css)
```

#### Tự build Windows `.exe` qua GitHub Actions hoặc PowerShell

Mọi thành phần đóng gói Windows nằm trong [packaging/windows/](packaging/windows/) và workflow [build-windows.yml](.github/workflows/build-windows.yml). Gói Tesseract OCR (`tesseract-ocr/tesseract` `5.5.0` — `tesseract-ocr-w64-setup-5.5.0.20241111.exe`) cùng `vie.traineddata` và `eng.traineddata` (`tessdata_fast` `4.1.0`) đã được ghim sẵn SHA-256 trong [packaging/windows/tesseract-sources.json](packaging/windows/tesseract-sources.json) theo chính sách **`fail-closed`**.

##### Cách 1: Build tự động qua GitHub Actions (không cần máy Windows)

1. Workflow chạy tự động trên `windows-latest` khi push vào `main`, mở PR vào `main`, chạy thủ công **Actions → Build Windows Executable → Run workflow** (`workflow_dispatch`, có tùy chọn `allow_unpinned_tesseract` nếu muốn thử nghiệm bản Tesseract chưa ghim SHA-256), hoặc push tag `v*` (ví dụ `git tag v0.4.0-beta.1 && git push origin v0.4.0-beta.1`).
2. CI cài Python 3.13 (x64), Inno Setup 6 (`ISCC.exe`), chạy toàn bộ `pytest` (`1.265` tests), đóng gói PyInstaller `--onedir`, smoke-test `pdfcheck.exe` (OCR `vie+eng` + smoke test `Word (.docx) ↔ PDF` bằng [tests/fixtures/windows-smoke-contract.docx](tests/fixtures/windows-smoke-contract.docx) trên máy không cài MS Word để kiểm chứng fallback thuần văn bản) và `DoubleCheckPDF.exe --headless`, kiểm thử cài/gỡ `/VERYSILENT` (`-VerifyInstaller`), rồi xuất artifact `double-check-pdf-windows`.
3. Khi push tag `v*`, job `release` kiểm tra `sha256sum -c SHA256SUMS.txt` và đính kèm `DoubleCheckPDF-Setup.exe`, `DoubleCheckPDF-Windows-Portable.zip` và `SHA256SUMS.txt` vào GitHub Release — đồng thời tự đánh dấu **`Pre-release`** nếu tên tag chứa dấu `-` (như `v0.4.0-beta.1`).

##### Cách 2: Build cục bộ trên Windows 10/11 (x64)

Yêu cầu: Windows 10/11 64-bit, **Python 3.13+ (x64)**, **7-Zip** (`7z.exe`), **Inno Setup 6** (`ISCC.exe`, có thể bỏ qua với `-SkipInstaller`) và mạng khi tải dependency. `-TesseractCacheDir` chỉ tránh tải Tesseract; build vẫn chạy `pip install` nếu không dùng `-SkipVenvInstall` với dependency đã cài sẵn.

```powershell
# (Chỉ cần chạy lại khi cập nhật phiên bản Tesseract mới trong tesseract-sources.json):
powershell -ExecutionPolicy Bypass -File packaging\windows\fetch_tesseract.ps1 -ResolveChecksums

# Chạy pipeline build 10 bước -> xuất kết quả vào dist\release\:
powershell -ExecutionPolicy Bypass -File packaging\windows\build_windows.ps1
```

| Tham số `build_windows.ps1` | Công dụng |
| --- | --- |
| `-VerifyInstaller` | Chạy kiểm thử cài và gỡ `/VERYSILENT` trên `DoubleCheckPDF-Setup.exe` vừa tạo |
| `-TesseractCacheDir PATH` | Dùng cache chứa sẵn 3 tệp của `tesseract-sources.json`; không bỏ bước `pip install` |
| `-AllowUnpinnedTesseract` | Cho phép chạy thử khi `sha256` trong `tesseract-sources.json` để trống |
| `-SkipInstaller` | Chỉ đóng gói `DoubleCheckPDF-Windows-Portable.zip`, bỏ qua `ISCC.exe` |
| `-PythonExe PATH` / `-SevenZipPath PATH` / `-IsccPath PATH` | Chỉ định tường minh đường dẫn Python, `7z.exe` hoặc `ISCC.exe` |

#### Kiểm thử phát triển (`pytest` — 1.265 tests)

```bash
uv pip install --python .venv/bin/python -e '.[dev]'
pdfcheck --help
pdfcheck compare --help
pdfcheck selftest --help
pdfcheck serve --help
python -m pdf_checker compare --help
python -m pdf_checker selftest --help
python -m pytest
```

`pyproject.toml` cấu hình `pytest` đọc `tests/`, thêm `src/` vào đường dẫn import; hiện không khai báo lệnh lint/typecheck riêng.

#### Lưu ý nghĩa vụ giấy phép khi phân phối

- **PyMuPDF (giấy phép kép GNU AGPL-3.0 hoặc Artifex Commercial License):** theo metadata của gói. Khi phân phối file `.exe` / gói Portable đóng gói kèm PyMuPDF hoặc triển khai dịch vụ qua mạng, cần đáp ứng đầy đủ điều kiện của **GNU AGPL-3.0** (bao gồm cung cấp mã nguồn tương ứng theo điều khoản AGPL-3.0) hoặc sở hữu **Artifex Commercial License** phù hợp; chế độ chạy cục bộ/offline không tự quyết định quyền phân phối.
- **Tesseract OCR &amp; dữ liệu `tessdata_fast` (`vie`, `eng`):** phát hành theo giấy phép **Apache-2.0**. Quá trình đóng gói Windows sao chép các tệp thông báo bản quyền (`COPYING*`, `LICENSE*`, `AUTHORS*`, `NOTICE*` từ bộ cài nguồn) vào thư mục `tesseract\` trong bản cài đặt và bản Portable; cần giữ nguyên các thông báo bản quyền/giấy phép này khi tái phân phối.

</details>
