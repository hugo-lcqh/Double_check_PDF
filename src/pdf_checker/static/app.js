"use strict";

(function () {
  const MAX_CLIENT_FILE_BYTES = 50 * 1024 * 1024;
  const CHANGES_BATCH_SIZE = 50;
  const OCR_LANG_RE = /^[a-z]{3}(?:\+[a-z]{3})*$/;
  const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;
  const DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";
  const PRIORITY_OCR_LANGS = ["vie", "eng"];

  const VERDICT_CLASS_MAP = {
    SAFE_EXACT_MATCH: "verdict-safe",
    REVIEW_REQUIRED: "verdict-review",
    HIGH_RISK_ALERT: "verdict-high-risk",
  };

  const VERDICT_FALLBACK_LABELS = {
    SAFE_EXACT_MATCH: "AN TOÀN - KHỚP 100%",
    REVIEW_REQUIRED: "CẦN RÀ SOÁT",
    HIGH_RISK_ALERT: "CẢNH BÁO RỦI RO CAO",
  };

  const RISK_LABELS = {
    critical: "NGHIÊM TRỌNG",
    high: "CAO",
    medium: "TRUNG BÌNH",
    low: "THẤP",
  };

  const RISK_ORDER = {
    critical: 0,
    high: 1,
    medium: 2,
    low: 3,
  };

  const CHANGE_TYPE_LABELS = {
    insert: "Thêm nội dung",
    delete: "Xoá nội dung",
    replace: "Thay đổi nội dung",
    page_added: "Thêm trang mới",
    page_removed: "Xoá trang",
  };

  const PAGE_STATUS_LABELS = {
    matched: "Khớp hoàn toàn",
    modified: "Có thay đổi",
    added: "Trang mới thêm",
    removed: "Trang bị xoá",
  };

  const EXTRACTION_LABELS = {
    digital: "Digital",
    ocr: "OCR",
    empty: "Trống",
  };

  const OCR_MODE_LABELS = {
    auto: "Tự động (auto)",
    force: "Bắt buộc (force)",
    off: "Tắt (off)",
  };

  const DOCX_MODE_LABELS = {
    auto: "Tự động chuyển PDF (auto)",
    text_only: "Chỉ văn bản thuần (text_only)",
  };

  const DOCX_CONVERTER_ENGINE_LABELS = {
    ms_word: "Microsoft Word",
    libreoffice: "LibreOffice",
  };

  const COMPARISON_MODE_LABELS = {
    pdf_vs_pdf: "PDF ↔ PDF",
    docx_via_pdf: "Word → PDF (1:1)",
    docx_vs_pdf: "Word ↔ PDF (Văn bản)",
  };

  const DOCUMENT_FORMAT_LABELS = {
    pdf: "PDF",
    docx: "Word (.docx)",
  };

  const ANOMALY_TYPE_LABELS = {
    white_or_camouflaged_text: "Chữ trắng / Ngụy trang nền",
    tiny_font_text: "Cỡ chữ siêu nhỏ",
    off_page_text: "Văn bản ngoài lề trang",
    invisible_render_mode: "Chế độ hiển thị ẩn (Tr 3)",
    invisible_unicode: "Ký tự Unicode vô hình",
    bidi_override: "Ký tự đảo hướng Bidi",
    homoglyph_char: "Ký tự đồng hình giả mạo",
    docx_vanished_text: "Chữ ẩn trong Word (w:vanish / webHidden)",
    docx_track_changes: "Theo dõi chỉnh sửa Word (Track Changes)",
    docx_hidden_comment: "Ghi chú ẩn trong Word (Comment)",
  };

  const SIDE_LABELS = {
    original: "PDF Gốc",
    modified: "PDF Gửi lại",
  };

  const ERROR_CODE_MESSAGES = {
    EMPTY_FILE: "Tệp tải lên bị rỗng (0 byte). Vui lòng chọn lại tệp hợp lệ.",
    FILE_TOO_LARGE: "Dung lượng tệp vượt quá giới hạn cho phép của hệ thống.",
    INVALID_PDF_MAGIC: "Tệp không phải định dạng PDF hợp lệ (thiếu chữ ký đầu tệp %PDF-).",
    CORRUPT_PDF: "Tệp PDF bị lỗi cấu trúc hoặc không thể đọc được.",
    ENCRYPTED_PDF: "Tệp PDF đang được mã hóa / khóa mật khẩu. Vui lòng mở khóa trước khi đối chiếu.",
    TOO_MANY_PAGES: "Số trang của tài liệu vượt quá giới hạn xử lý an toàn.",
    TEXT_LIMIT_EXCEEDED: "Dung lượng văn bản trích xuất vượt quá giới hạn bảo vệ bộ nhớ.",
    PDF_RESOURCE_LIMIT: "Tài liệu PDF vượt quá giới hạn tài nguyên xử lý an toàn.",
    INVALID_OCR_LANG: "Mã ngôn ngữ OCR không hợp lệ. Chỉ dùng mã 3 chữ cái thường cách nhau bởi dấu '+' (ví dụ: vie+eng).",
    INVALID_PAGE_NUMBER: "Số trang yêu cầu đối chiếu trực quan không hợp lệ.",
    INVALID_DOCX_MAGIC: "Tệp Word (.docx) không hợp lệ hoặc không đúng cấu trúc OOXML.",
    CORRUPT_DOCX: "Tệp Word (.docx) bị lỗi cấu trúc ZIP/XML và không thể đọc được.",
    UNSUPPORTED_DOC_FORMAT: "Định dạng Word cũ (.doc) chưa được hỗ trợ. Vui lòng mở trong Microsoft Word hoặc LibreOffice, chọn Save As / Lưu thành .docx rồi tải lại.",
    MODIFIED_MUST_BE_PDF: "Ô 2 · Bản trả về bắt buộc phải là tệp PDF (.pdf). Nếu đây là bản Word gốc, vui lòng đặt vào Ô 1 · BẢN GỐC.",
    VISUAL_DIFF_UNSUPPORTED_FOR_DOCX: "Không thể dựng ảnh đối chiếu pixel 2 bên cho tệp Word (.docx) khi chưa có MS Word hoặc LibreOffice.",
    ENCRYPTED_DOCX: "Tệp Word (.docx) đang được mã hóa / đặt mật khẩu bảo vệ. Vui lòng gỡ mật khẩu trước khi đối chiếu.",
    MACRO_ENABLED_DOCX: "Tệp Word chứa Macro (.docm / VBA) bị từ chối vì lý do bảo mật. Vui lòng lưu lại dưới dạng .docx không chứa macro.",
    DOCX_RESOURCE_LIMIT: "Tệp Word (.docx) vượt quá giới hạn bảo vệ bộ nhớ / chống ZIP bomb hoặc độ sâu XML cho phép.",
    DOCX_CONVERSION_FAILED: "Không thể chuyển đổi tệp Word (.docx) sang PDF cục bộ. Bạn có thể chọn chế độ 'Chỉ đối chiếu văn bản thuần'.",
    SERVER_BUSY: "Máy chủ cục bộ đang bận xử lý yêu cầu khác. Vui lòng đợi giây lát rồi thử lại.",
    PDF_TIMEOUT: "Quá trình xử lý tài liệu vượt quá thời gian cho phép. Hãy thử giảm DPI hoặc đổi chế độ xử lý.",
  };

  const state = {
    health: {
      tesseractAvailable: false,
      tesseractLanguages: [],
      docxConverterAvailable: false,
      docxConverterEngine: null,
    },
    files: {
      original: null,
      modified: null,
    },
    comparedFiles: {
      original: null,
      modified: null,
    },
    report: null,
    visualMap: new Map(),
    visualRequests: new Map(),
    comparisonRunId: 0,
    activeTab: "tab-changes",
    changeFilters: {
      risk: "all",
      page: "all",
      search: "",
    },
    changesPagination: {
      limit: CHANGES_BATCH_SIZE,
      filterKey: "",
    },
    charDiff: {
      slotIndex: 0,
      mode: "side",
      activeHunk: -1,
      hunkCount: 0,
    },
    visual: {
      slotIndex: 0,
      layout: "tri",
      errorMessage: null,
    },
    anomalyFilters: {
      side: "all",
      type: "all",
    },
    compareAbortController: null,
    htmlExportAbortController: null,
    loadingTimerId: null,
    lastFocusedBeforeModal: null,
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) {
      node.className = className;
    }
    if (text !== undefined && text !== null) {
      node.textContent = String(text);
    }
    return node;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) {
      return "0 B";
    }
    if (bytes < 1024) {
      return bytes + " B";
    }
    if (bytes < 1024 * 1024) {
      return (bytes / 1024).toFixed(1) + " KB";
    }
    return (bytes / (1024 * 1024)).toFixed(2) + " MB";
  }

  function formatPercent(val) {
    const num = Number(val);
    if (!Number.isFinite(num)) {
      return "0.00%";
    }
    return num.toFixed(2) + "%";
  }

  function formatDateTime(isoString) {
    if (!isoString) {
      return "—";
    }
    const parsed = new Date(isoString);
    if (Number.isNaN(parsed.getTime())) {
      return String(isoString);
    }
    try {
      return parsed.toLocaleString("vi-VN", {
        year: "numeric",
        month: "2-digit",
        day: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch (_err) {
      return String(isoString);
    }
  }

  function getFileExtension(filename) {
    if (typeof filename !== "string") {
      return "";
    }
    const trimmed = filename.trim().toLowerCase();
    const dotIdx = trimmed.lastIndexOf(".");
    if (dotIdx <= 0) {
      return "";
    }
    return trimmed.slice(dotIdx);
  }

  function getSelectedFileFormat(file) {
    if (!file) {
      return null;
    }
    const ext = getFileExtension(file.name);
    if (ext === ".docx" || file.type === DOCX_MIME) {
      return "docx";
    }
    if (ext === ".pdf" || file.type === "application/pdf") {
      return "pdf";
    }
    return "other";
  }

  function isWordFile(file) {
    return getSelectedFileFormat(file) === "docx";
  }

  function isDocxTextOnlyReport() {
    const meta = state.report && state.report.metadata;
    if (!meta) {
      return false;
    }
    const checks = meta.checks || {};
    return meta.comparison_mode === "docx_vs_pdf" || checks.visual_diff_applicable === false;
  }

  function isDocxHybridReport() {
    const meta = state.report && state.report.metadata;
    return Boolean(meta && meta.comparison_mode === "docx_via_pdf");
  }

  function getConverterEngineLabel(engine) {
    if (!engine) {
      return "Bộ chuyển đổi cục bộ";
    }
    return DOCX_CONVERTER_ENGINE_LABELS[engine] || String(engine);
  }

  function getSideDisplayLabel(side, meta) {
    if (side === "original" && meta && meta.original_format === "docx") {
      return "Word Gốc (.docx)";
    }
    return SIDE_LABELS[side] || side;
  }

  function formatOcrLanguagesSummary(langs) {
    const cleanLangs = Array.isArray(langs)
      ? langs
          .map(function (item) {
            return typeof item === "string" ? item.trim() : "";
          })
          .filter(Boolean)
      : [];
    if (cleanLangs.length === 0) {
      return { shortText: "sẵn sàng", fullText: "sẵn sàng" };
    }
    const unique = [];
    const seen = new Set();
    PRIORITY_OCR_LANGS.forEach(function (priorityLang) {
      if (cleanLangs.includes(priorityLang) && !seen.has(priorityLang)) {
        seen.add(priorityLang);
        unique.push(priorityLang);
      }
    });
    cleanLangs.forEach(function (lang) {
      if (!seen.has(lang)) {
        seen.add(lang);
        unique.push(lang);
      }
    });
    const fullText = unique.join(", ");
    if (unique.length <= 4) {
      return { shortText: fullText, fullText: fullText };
    }
    const headCount = unique.includes("vie") && unique.includes("eng") ? 2 : 3;
    const shortText = unique.slice(0, headCount).join(", ") + " (+" + (unique.length - headCount) + ")";
    return { shortText: shortText, fullText: fullText };
  }

  function getVisualSlots() {
    if (!state.report) {
      return [];
    }
    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const visuals = Array.isArray(state.report.visual_pages) ? state.report.visual_pages : [];
    const meta = state.report.metadata || {};

    if (isDocxHybridReport() && pageDiffs.length > 0 && pageDiffs.every(function (pd) { return pd.page_original === null || pd.page_original === undefined; })) {
      if (visuals.length > 0) {
        return visuals.map(function (vp) {
          const status =
            vp.page_original === null || vp.page_original === undefined
              ? "added"
              : vp.page_modified === null || vp.page_modified === undefined
                ? "removed"
                : hasVisualDifference(vp)
                  ? "modified"
                  : "matched";
          return {
            page_original: vp.page_original,
            page_modified: vp.page_modified,
            status: status,
          };
        });
      }
      const origCount = Number(meta.original_page_count || 0);
      const modCount = Number(meta.modified_page_count || 0);
      const maxCount = Math.max(origCount, modCount);
      if (maxCount > 0) {
        const slots = [];
        for (let idx = 1; idx <= maxCount; idx += 1) {
          const pOrig = idx <= origCount ? idx : null;
          const pMod = idx <= modCount ? idx : null;
          slots.push({
            page_original: pOrig,
            page_modified: pMod,
            status: pOrig === null ? "added" : pMod === null ? "removed" : "modified",
          });
        }
        return slots;
      }
    }
    return pageDiffs;
  }

  function formatPagePair(pageOrig, pageMod) {
    if (isDocxTextOnlyReport() && (pageOrig === null || pageOrig === undefined) && pageMod !== null && pageMod !== undefined) {
      return "Trang PDF trả về " + pageMod;
    }
    const origLabel = pageOrig !== null && pageOrig !== undefined ? "Trang gốc " + pageOrig : "Không có ở bản gốc";
    const modLabel = pageMod !== null && pageMod !== undefined ? "Trang trả về " + pageMod : "Không có ở bản trả về";
    if (pageOrig !== null && pageOrig !== undefined && pageMod !== null && pageMod !== undefined) {
      if (pageOrig === pageMod) {
        return "Trang " + pageOrig;
      }
      return "Trang gốc " + pageOrig + " → Trang trả về " + pageMod;
    }
    return origLabel + " / " + modLabel;
  }

  function visualKey(pageOrig, pageMod) {
    return String(pageOrig ?? "none") + ":" + String(pageMod ?? "none");
  }

  function hasVisualDifference(visual) {
    return Boolean(visual && (
      visual.pixel_exact_match === false || visual.has_visual_diff === true ||
      visual.diff_pixel_count > 0 || visual.pixel_diff_pct > 0 || visual.diff_pixel_ratio > 0
    ));
  }

  function isSafeBase64Png(value) {
    return typeof value === "string" && value.length > 0 && BASE64_RE.test(value);
  }

  function buildPngDataUrl(b64) {
    if (!isSafeBase64Png(b64)) {
      return null;
    }
    return "data:image/png;base64," + b64;
  }

  function setViewState(view) {
    const emptyEl = byId("state-empty");
    const loadingEl = byId("state-loading");
    const errorEl = byId("state-error");
    const workspaceEl = byId("report-workspace");

    emptyEl.classList.toggle("hidden", view !== "empty");
    loadingEl.classList.toggle("hidden", view !== "loading");
    errorEl.classList.toggle("hidden", view !== "error");
    workspaceEl.classList.toggle("hidden", view !== "success");
  }

  function showError(title, message, errorCode, detail) {
    stopLoadingTicker();
    byId("error-title").textContent = title || "Không thể hoàn tất đối chiếu PDF";
    byId("error-message").textContent = message || "Đã xảy ra lỗi không xác định.";
    byId("error-code-badge").textContent = errorCode ? String(errorCode) : "LỖI XỬ LÝ";

    const detailEl = byId("error-detail");
    if (detail && detail !== message) {
      detailEl.textContent = String(detail);
      detailEl.classList.remove("hidden");
    } else {
      detailEl.textContent = "";
      detailEl.classList.add("hidden");
    }

    setViewState("error");
    byId("state-error").scrollIntoView({ behavior: "smooth", block: "nearest" });
  }

  function startLoadingTicker(isWordOriginal, docxMode) {
    stopLoadingTicker();
    const loadingTitle = byId("loading-title");
    const stages = isWordOriginal
      ? [
          {
            id: "step-1",
            label: "1. Xác thực OOXML (.docx) & quét pháp y XML",
            text: "Đang kiểm tra bảo mật OOXML và quét chữ ẩn, Track Changes, Comment trong tệp Word...",
          },
          {
            id: "step-2",
            label:
              docxMode === "text_only"
                ? "2. Trích xuất văn bản PDF trả về (chế độ văn bản thuần)"
                : "2. Chuyển đổi Word → PDF cục bộ (nếu có MS Word / LibreOffice)",
            text:
              docxMode === "text_only"
                ? "Đang trích xuất văn bản sạch và khử lặp đầu/chân trang từ tệp PDF trả về..."
                : "Đang chạy bộ chuyển đổi cục bộ để dựng trang PDF từ tệp Word gốc...",
          },
          {
            id: "step-3",
            label: "3. Đối chiếu từng ký tự & chấm điểm rủi ro pháp lý",
            text: "Đang đối chiếu nội dung, kiểm tra liên kết ngoài và chấm điểm rủi ro pháp lý...",
          },
          {
            id: "step-4",
            label: "4. Dựng ảnh đối chiếu trực quan / xem trước PDF",
            text: "Đang tạo ảnh đối chiếu trực quan hoặc ảnh xem trước trang PDF trả về...",
          },
        ]
      : [
          {
            id: "step-1",
            label: "1. Kiểm tra định dạng & đọc trang PDF",
            text: "Đang kiểm tra định dạng an toàn và trích xuất nội dung PDF...",
          },
          {
            id: "step-2",
            label: "2. Quét chữ ẩn, font siêu nhỏ & Unicode",
            text: "Đang quét văn bản ẩn, chữ trắng, cỡ chữ siêu nhỏ và ký tự Unicode...",
          },
          {
            id: "step-3",
            label: "3. Đối chiếu từng ký tự & chấm điểm rủi ro",
            text: "Đang căn chỉnh trang, đối chiếu từng ký tự và phân tích rủi ro pháp lý...",
          },
          {
            id: "step-4",
            label: "4. Dựng ảnh đối chiếu trực quan",
            text: "Đang dựng ảnh đối chiếu trực quan pixel theo cấu hình...",
          },
        ];

    loadingTitle.textContent = isWordOriginal
      ? "Đang đối chiếu hợp đồng Word (.docx) ↔ PDF..."
      : "Đang đối chiếu hợp đồng PDF...";

    stages.forEach(function (step) {
      byId(step.id).textContent = step.label;
    });

    let idx = 0;

    function applyStage(currentIdx) {
      byId("loading-stage").textContent = stages[currentIdx].text;
      stages.forEach(function (step, i) {
        const node = byId(step.id);
        node.classList.toggle("is-done", i < currentIdx);
        node.classList.toggle("is-active", i === currentIdx);
      });
    }

    applyStage(0);
    state.loadingTimerId = window.setInterval(function () {
      if (idx < stages.length - 1) {
        idx += 1;
        applyStage(idx);
      }
    }, 1400);
  }

  function stopLoadingTicker() {
    if (state.loadingTimerId !== null) {
      window.clearInterval(state.loadingTimerId);
      state.loadingTimerId = null;
    }
  }

  /* ---------------- Health Check ---------------- */
  async function checkServerHealth() {
    const pill = byId("health-pill");
    const dot = byId("health-dot");
    const text = byId("health-text");
    const converterPill = byId("docx-converter-pill");
    const converterDot = byId("docx-converter-dot");
    const converterText = byId("docx-converter-text");
    const footerVersion = byId("footer-version");

    try {
      const response = await fetch("/api/health", {
        method: "GET",
        cache: "no-store",
      });
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      const data = await response.json();
      const version = data && data.version ? "v" + String(data.version) : "v0.1.0";
      footerVersion.textContent = "Phiên bản " + version;

      const langs = Array.isArray(data && data.tesseract_languages) ? data.tesseract_languages : [];
      state.health = {
        tesseractAvailable: Boolean(data && data.tesseract_available),
        tesseractLanguages: langs,
        docxConverterAvailable: Boolean(data && data.docx_converter_available),
        docxConverterEngine: data && data.docx_converter_engine ? String(data.docx_converter_engine) : null,
      };

      pill.classList.remove("status-pill-muted", "status-pill-error", "status-pill-warn", "status-pill-ok");
      dot.classList.remove("status-dot-pending", "status-dot-error", "status-dot-warn", "status-dot-safe");

      if (state.health.tesseractAvailable) {
        const langSummary = formatOcrLanguagesSummary(langs);
        pill.classList.add("status-pill-ok");
        dot.classList.add("status-dot-safe");
        text.textContent = "Máy chủ sẵn sàng · OCR (" + langSummary.shortText + ")";
        pill.title = "Ngôn ngữ Tesseract OCR khả dụng: " + langSummary.fullText;
      } else {
        pill.classList.add("status-pill-warn");
        dot.classList.add("status-dot-warn");
        text.textContent = "Máy chủ sẵn sàng · Không có Tesseract OCR";
        pill.title = "Tesseract OCR chưa được cài đặt trên máy cục bộ.";
      }

      converterPill.classList.remove("status-pill-muted", "status-pill-error", "status-pill-warn", "status-pill-ok");
      converterDot.classList.remove("status-dot-pending", "status-dot-error", "status-dot-warn", "status-dot-safe");

      if (state.health.docxConverterAvailable) {
        const engineLabel = getConverterEngineLabel(state.health.docxConverterEngine);
        converterPill.classList.add("status-pill-ok");
        converterDot.classList.add("status-dot-safe");
        converterText.textContent = "Word → PDF: " + engineLabel + " (1:1)";
        converterPill.title =
          "Hỗ trợ tự động chuyển đổi Word (.docx) sang PDF bằng " + engineLabel + " để đối chiếu ảnh pixel 1:1.";
      } else {
        converterPill.classList.add("status-pill-warn");
        converterDot.classList.add("status-dot-warn");
        converterText.textContent = "Word (.docx): Thuần văn bản";
        converterPill.title =
          "Không phát hiện Microsoft Word hoặc LibreOffice trên máy. Hệ thống vẫn đối chiếu tệp .docx theo chế độ văn bản thuần và xem trước PDF trả về.";
      }

      updateDocxModeUI();
      updateSubmitState();
    } catch (_err) {
      pill.classList.remove("status-pill-muted", "status-pill-ok", "status-pill-warn");
      pill.classList.add("status-pill-error");
      dot.classList.remove("status-dot-pending", "status-dot-safe", "status-dot-warn");
      dot.classList.add("status-dot-error");
      text.textContent = "Không kết nối được API cục bộ (/api/health)";

      converterPill.classList.remove("status-pill-muted", "status-pill-ok", "status-pill-warn");
      converterPill.classList.add("status-pill-error");
      converterDot.classList.remove("status-dot-pending", "status-dot-safe", "status-dot-warn");
      converterDot.classList.add("status-dot-error");
      converterText.textContent = "Word → PDF: chưa kết nối";
    }
  }

  /* ---------------- Dual Upload & Form ---------------- */
  function updateDropzoneUI(side) {
    const file = state.files[side];
    const dropzone = byId("dropzone-" + side);
    const infoBox = byId("file-info-" + side);
    const nameEl = byId("file-name-" + side);
    const sizeEl = byId("file-size-" + side);
    const formatBadge = byId("file-format-" + side);
    const chipBadge = byId("file-chip-badge-" + side);
    const fileIsWord = side === "original" && isWordFile(file);

    if (file) {
      dropzone.classList.add("has-file");
      dropzone.classList.toggle("has-word-file", fileIsWord);
      infoBox.classList.remove("hidden");
      nameEl.textContent = file.name;
      nameEl.title = file.name;
      sizeEl.textContent = formatBytes(file.size);

      if (side === "original") {
        formatBadge.textContent = fileIsWord ? "WORD (.DOCX)" : "PDF";
        formatBadge.className = "format-badge " + (fileIsWord ? "format-badge-word" : "format-badge-pdf");
        chipBadge.textContent = fileIsWord ? "WORD" : "PDF";
        chipBadge.className = "format-chip-badge " + (fileIsWord ? "format-chip-word" : "format-chip-pdf");
      } else {
        formatBadge.textContent = "PDF";
        formatBadge.className = "format-badge format-badge-pdf";
        chipBadge.textContent = "PDF";
        chipBadge.className = "format-chip-badge format-chip-pdf";
      }
    } else {
      dropzone.classList.remove("has-file", "has-word-file");
      infoBox.classList.add("hidden");
      nameEl.textContent = "";
      sizeEl.textContent = "";
      byId("input-" + side).value = "";
      if (side === "original") {
        formatBadge.textContent = "PDF / WORD";
        formatBadge.className = "format-badge format-badge-neutral";
        chipBadge.textContent = "PDF";
        chipBadge.className = "format-chip-badge";
      } else {
        formatBadge.textContent = "CHỈ PDF";
        formatBadge.className = "format-badge format-badge-pdf";
      }
    }
    updateDocxModeUI();
    updateSwapButtonState();
    updateSubmitState();
  }

  function updateSwapButtonState() {
    const btnSwap = byId("btn-swap");
    const isBusy = state.compareAbortController !== null;
    const origIsWord = isWordFile(state.files.original);

    if (origIsWord) {
      btnSwap.disabled = true;
      btnSwap.title = "Không thể đổi chỗ khi Ô 1 là tệp Word (.docx) vì Ô 2 · Bản trả về bắt buộc phải là tệp PDF.";
      btnSwap.setAttribute(
        "aria-label",
        "Đổi chỗ bị vô hiệu hóa vì Ô 1 đang là tệp Word (.docx) và Ô 2 chỉ chấp nhận tệp PDF"
      );
    } else {
      btnSwap.disabled = isBusy;
      btnSwap.title = "Đổi chỗ 2 file";
      btnSwap.setAttribute("aria-label", "Đổi vị trí giữa bản Gốc và bản PDF Đối chiếu");
    }
  }

  function updateDocxModeUI() {
    const field = byId("field-docx-mode");
    const help = byId("docx-mode-help");
    const modeSelect = byId("select-docx-mode");
    const origIsWord = isWordFile(state.files.original);
    field.classList.toggle("is-highlighted", origIsWord);

    if (!origIsWord) {
      help.textContent = "Áp dụng khi Ô 1 là tệp Word (.docx). Bỏ qua khi đối chiếu PDF ↔ PDF.";
      return;
    }

    if (modeSelect.value === "text_only") {
      help.textContent =
        "Chế độ văn bản thuần: chạy nhanh hoàn toàn bằng Python, quét pháp y XML Word và hiển thị xem trước trang PDF trả về (không dựng ảnh Overlay pixel).";
    } else if (state.health.docxConverterAvailable) {
      const engineLabel = getConverterEngineLabel(state.health.docxConverterEngine);
      help.textContent =
        "Đang chọn bản gốc Word (.docx): hệ thống sẽ dùng " +
        engineLabel +
        " cục bộ để chuyển sang PDF và đối chiếu ảnh 1:1 (tự động lùi về văn bản thuần nếu gặp lỗi).";
    } else {
      help.textContent =
        "Đang chọn bản gốc Word (.docx): máy chưa có Microsoft Word hoặc LibreOffice nên chế độ Tự động sẽ đối chiếu văn bản thuần + xem trước PDF trả về.";
    }
  }

  function updateSubmitState() {
    const bothSelected = Boolean(state.files.original && state.files.modified);
    const isBusy = state.compareAbortController !== null;
    const btnCompare = byId("btn-compare");
    const hint = byId("form-hint");
    const origIsWord = isWordFile(state.files.original);
    const docxMode = byId("select-docx-mode").value;

    btnCompare.disabled = !bothSelected || isBusy;
    updateSwapButtonState();

    if (isBusy) {
      hint.textContent = "Hệ thống đang xử lý đối chiếu...";
    } else if (bothSelected) {
      if (origIsWord) {
        if (docxMode === "text_only") {
          hint.textContent =
            "Đã sẵn sàng đối chiếu Word (.docx) ↔ PDF ở chế độ văn bản thuần siêu nhanh. Nhấn nút để bắt đầu.";
        } else if (state.health.docxConverterAvailable) {
          hint.textContent =
            "Đã sẵn sàng đối chiếu Word (.docx) → PDF (1:1 qua " +
            getConverterEngineLabel(state.health.docxConverterEngine) +
            ") với bản PDF trả về.";
        } else {
          hint.textContent =
            "Đã sẵn sàng đối chiếu Word (.docx) ↔ PDF (chưa có Word/LibreOffice nên hệ thống sẽ đối chiếu văn bản thuần + xem trước PDF).";
        }
      } else {
        hint.textContent = "Đã sẵn sàng đối chiếu 2 bản PDF. Nhấn nút để bắt đầu kiểm tra.";
      }
    } else if (state.files.original) {
      hint.textContent = "Còn thiếu: Bản PDF Nhà cung cấp gửi lại.";
    } else if (state.files.modified) {
      hint.textContent = "Còn thiếu: Bản Gốc (Word .docx hoặc PDF) trước khi gửi ký.";
    } else {
      hint.textContent = "Vui lòng chọn Bản Gốc (.docx hoặc .pdf) và Bản PDF trả về (tối đa 50 MB / file) để bắt đầu.";
    }
  }

  function setFileForSide(side, file) {
    if (!file) {
      return;
    }
    const ext = getFileExtension(file.name);
    if (side === "original") {
      if (ext === ".doc") {
        showError(
          "Định dạng Word cũ (.doc) chưa được hỗ trợ",
          "Tệp '" +
            file.name +
            "' đang ở định dạng Word 97-2003 (.doc). Vui lòng mở tệp trong Microsoft Word hoặc LibreOffice, chọn Save As / Lưu thành định dạng .docx rồi tải lại.",
          "UNSUPPORTED_DOC_FORMAT",
          null
        );
        return;
      }
      if (ext === ".docm") {
        showError(
          "Tệp Word chứa Macro (.docm) bị từ chối",
          "Tệp '" +
            file.name +
            "' là tài liệu Word có Macro (.docm). Vì lý do bảo mật, hệ thống không xử lý tệp chứa macro. Vui lòng lưu lại dưới dạng .docx không macro trước khi đối chiếu.",
          "MACRO_ENABLED_DOCX",
          null
        );
        return;
      }
    } else if (side === "modified") {
      if (ext === ".docx" || ext === ".doc" || ext === ".docm" || file.type === DOCX_MIME) {
        showError(
          "Ô 2 · Bản trả về chỉ chấp nhận tệp PDF",
          "Tệp '" +
            file.name +
            "' là tài liệu Word (" +
            (ext || ".docx") +
            "). Bản trả về đã ký bắt buộc phải là tệp .pdf — nếu đây là bản hợp đồng gốc, vui lòng đặt vào Ô 1 · BẢN GỐC.",
          "MODIFIED_MUST_BE_PDF",
          null
        );
        return;
      }
    }

    invalidateSelectedPair();
    if (file.size === 0) {
      showError(
        "Tệp tài liệu rỗng",
        "Tệp '" + file.name + "' có dung lượng 0 byte. Vui lòng chọn một tệp hợp lệ.",
        "EMPTY_FILE",
        null
      );
      return;
    }
    if (file.size > MAX_CLIENT_FILE_BYTES) {
      showError(
        "Tệp vượt quá dung lượng cho phép",
        "Tệp '" + file.name + "' (" + formatBytes(file.size) + ") vượt quá giới hạn mặc định 50 MB.",
        "FILE_TOO_LARGE",
        null
      );
      return;
    }
    state.files[side] = file;
    updateDropzoneUI(side);
  }

  function setupDropzone(side) {
    const dropzone = byId("dropzone-" + side);
    const input = byId("input-" + side);
    const clearBtn = byId("btn-clear-" + side);

    dropzone.addEventListener("click", function (event) {
      if (event.target === clearBtn || clearBtn.contains(event.target)) {
        return;
      }
      input.click();
    });

    dropzone.addEventListener("keydown", function (event) {
      if (event.key === "Enter" || event.key === " ") {
        if (event.target === clearBtn) {
          return;
        }
        event.preventDefault();
        input.click();
      }
    });

    input.addEventListener("change", function () {
      if (input.files && input.files.length > 0) {
        setFileForSide(side, input.files[0]);
        input.value = "";
      }
    });

    clearBtn.addEventListener("click", function (event) {
      event.stopPropagation();
      invalidateSelectedPair();
      state.files[side] = null;
      updateDropzoneUI(side);
    });

    ["dragenter", "dragover"].forEach(function (evtName) {
      dropzone.addEventListener(evtName, function (event) {
        event.preventDefault();
        event.stopPropagation();
        dropzone.classList.add("is-dragover");
      });
    });

    ["dragleave", "dragend"].forEach(function (evtName) {
      dropzone.addEventListener(evtName, function (event) {
        event.preventDefault();
        event.stopPropagation();
        dropzone.classList.remove("is-dragover");
      });
    });

    dropzone.addEventListener("drop", function (event) {
      event.preventDefault();
      event.stopPropagation();
      dropzone.classList.remove("is-dragover");
      const droppedFiles = event.dataTransfer && event.dataTransfer.files;
      if (droppedFiles && droppedFiles.length > 0) {
        setFileForSide(side, droppedFiles[0]);
      }
    });
  }

  function swapFiles() {
    if (isWordFile(state.files.original)) {
      updateSwapButtonState();
      return;
    }
    invalidateSelectedPair();
    const prevOrig = state.files.original;
    state.files.original = state.files.modified;
    state.files.modified = prevOrig;
    updateDropzoneUI("original");
    updateDropzoneUI("modified");
  }

  function beginComparisonRun() {
    // Invalidate response handlers before aborting any work from the previous run.
    state.comparisonRunId += 1;
    if (state.compareAbortController) {
      state.compareAbortController.abort();
      state.compareAbortController = null;
    }
    for (const controller of state.visualRequests.values()) {
      controller.abort();
    }
    state.visualRequests.clear();
    cancelHtmlExport();
    return state.comparisonRunId;
  }

  function invalidateSelectedPair() {
    beginComparisonRun();
    stopLoadingTicker();
    state.comparedFiles.original = null;
    state.comparedFiles.modified = null;
    state.report = null;
    state.visualMap.clear();
    state.visual.errorMessage = null;
    state.lastFocusedBeforeModal = null;
    closeImageModal();
    setViewState("empty");
    updateSubmitState();
  }

  function resetAll() {
    invalidateSelectedPair();
    state.files.original = null;
    state.files.modified = null;
    state.changeFilters = { risk: "all", page: "all", search: "" };
    state.changesPagination = { limit: CHANGES_BATCH_SIZE, filterKey: "" };
    state.anomalyFilters = { side: "all", type: "all" };
    state.charDiff = { slotIndex: 0, mode: "side", activeHunk: -1, hunkCount: 0 };
    state.visual = { slotIndex: 0, layout: "tri", errorMessage: null };

    byId("select-ocr-mode").value = "auto";
    byId("input-ocr-lang").value = "vie+eng";
    byId("select-visual-scope").value = "changed_only";
    byId("select-visual-dpi").value = "120";
    byId("select-docx-mode").value = "auto";
    byId("filter-change-search").value = "";
    byId("filter-anomaly-side").value = "all";
    byId("filter-anomaly-type").value = "all";

    updateDropzoneUI("original");
    updateDropzoneUI("modified");
  }

  /* ---------------- API Calls ---------------- */
  async function parseApiError(response) {
    let payload = null;
    try {
      payload = await response.json();
    } catch (_err) {
      payload = null;
    }
    const errorCode = payload && typeof payload.error_code === "string" ? payload.error_code : null;
    let detail = "";
    if (payload && typeof payload.detail === "string") {
      detail = payload.detail;
    } else if (payload && Array.isArray(payload.detail)) {
      detail = payload.detail
        .map(function (item) {
          return item && item.msg ? String(item.msg) : "";
        })
        .filter(Boolean)
        .join("; ");
    } else {
      detail = "Máy chủ trả về mã lỗi HTTP " + response.status + ".";
    }
    const friendly =
      (errorCode && ERROR_CODE_MESSAGES[errorCode]) ||
      "Quá trình kiểm tra PDF không thể hoàn tất. Vui lòng kiểm tra lại file đầu vào.";
    return { errorCode: errorCode, friendly: friendly, detail: detail };
  }

  async function runCompare(event) {
    if (event) {
      event.preventDefault();
    }
    if (!state.files.original || !state.files.modified) {
      showError(
        "Thiếu tệp đối chiếu",
        "Vui lòng chọn đầy đủ cả Bản Gốc (.docx hoặc .pdf) và Bản PDF Nhà cung cấp gửi lại.",
        "MISSING_FILE",
        null
      );
      return;
    }

    const ocrMode = byId("select-ocr-mode").value;
    const ocrLang = byId("input-ocr-lang").value.trim();
    const visualScope = byId("select-visual-scope").value;
    const visualDpi = byId("select-visual-dpi").value;
    const docxMode = byId("select-docx-mode").value;

    if (!OCR_LANG_RE.test(ocrLang)) {
      showError(
        "Ngôn ngữ OCR không hợp lệ",
        ERROR_CODE_MESSAGES.INVALID_OCR_LANG,
        "INVALID_OCR_LANG",
        "Giá trị đã nhập: " + ocrLang
      );
      return;
    }

    const origFile = state.files.original;
    const modFile = state.files.modified;

    const wasLoadingVisuals = state.visualRequests.size > 0;
    const runId = beginComparisonRun();
    const controller = new AbortController();
    state.compareAbortController = controller;
    updateSubmitState();
    setViewState("loading");
    if (wasLoadingVisuals) {
      renderVisualTab();
    }
    startLoadingTicker(isWordFile(origFile), docxMode);

    const formData = new FormData();
    formData.append("original_file", origFile, origFile.name);
    formData.append("modified_file", modFile, modFile.name);
    formData.append("ocr_mode", ocrMode);
    formData.append("ocr_lang", ocrLang);
    formData.append("visual_scope", visualScope);
    formData.append("visual_dpi", visualDpi);
    formData.append("docx_mode", docxMode);

    try {
      const response = await fetch("/api/compare", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });

      if (!response.ok) {
        const parsedErr = await parseApiError(response);
        if (runId === state.comparisonRunId) {
          showError("Đối chiếu hợp đồng thất bại", parsedErr.friendly, parsedErr.errorCode, parsedErr.detail);
        }
        return;
      }

      const report = await response.json();
      if (runId !== state.comparisonRunId) {
        return;
      }
      stopLoadingTicker();
      state.comparedFiles.original = origFile;
      state.comparedFiles.modified = modFile;
      loadReportIntoState(report);
      renderReport();
      setViewState("success");
      byId("verdict-banner").scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (err) {
      if (runId !== state.comparisonRunId) {
        return;
      }
      stopLoadingTicker();
      if (err && err.name === "AbortError") {
        if (state.report) {
          setViewState("success");
        } else {
          setViewState("empty");
        }
        return;
      }
      showError(
        "Không thể kết nối máy chủ cục bộ",
        "Vui lòng đảm bảo ứng dụng Double Check PDF đang chạy trên máy cục bộ và thử lại.",
        "NETWORK_ERROR",
        err && err.message ? err.message : null
      );
    } finally {
      if (runId === state.comparisonRunId) {
        state.compareAbortController = null;
        updateSubmitState();
      }
    }
  }

  async function loadVisualPageOnDemand(pageDiff) {
    if (!pageDiff || !state.report || state.compareAbortController) {
      return;
    }
    const previewOnly = isDocxTextOnlyReport();
    if (!state.comparedFiles.modified || (!previewOnly && !state.comparedFiles.original)) {
      state.visual.errorMessage = "Không còn giữ tệp đối chiếu trong phiên trình duyệt. Vui lòng đối chiếu lại.";
      renderVisualTab();
      return;
    }
    if (previewOnly && (pageDiff.page_modified === null || pageDiff.page_modified === undefined)) {
      state.visual.errorMessage = "Không có số trang PDF trả về để xem trước.";
      renderVisualTab();
      return;
    }

    const key = visualKey(pageDiff.page_original, pageDiff.page_modified);
    if (state.visualRequests.has(key)) {
      return;
    }
    const runId = state.comparisonRunId;
    const controller = new AbortController();
    const requestedDpi = Number(byId("select-ondemand-dpi").value || 150);

    const formData = new FormData();
    if (previewOnly) {
      formData.append("modified_file", state.comparedFiles.modified, state.comparedFiles.modified.name);
      formData.append("page_modified", String(pageDiff.page_modified));
      formData.append("dpi", String(requestedDpi));
      formData.append("preview_only", "true");
    } else {
      formData.append("original_file", state.comparedFiles.original, state.comparedFiles.original.name);
      formData.append("modified_file", state.comparedFiles.modified, state.comparedFiles.modified.name);
      if (pageDiff.page_original !== null && pageDiff.page_original !== undefined) {
        formData.append("page_original", String(pageDiff.page_original));
      }
      if (pageDiff.page_modified !== null && pageDiff.page_modified !== undefined) {
        formData.append("page_modified", String(pageDiff.page_modified));
      }
      formData.append("dpi", String(requestedDpi));
      formData.append("preview_only", "false");
    }

    state.visualRequests.set(key, controller);
    state.visual.errorMessage = null;
    renderVisualTab();

    try {
      const response = await fetch("/api/visual-page", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });

      if (!response.ok) {
        const parsedErr = await parseApiError(response);
        if (runId === state.comparisonRunId) {
          state.visual.errorMessage = parsedErr.friendly + " (" + parsedErr.detail + ")";
        }
        return;
      }

      const visualResult = await response.json();
      upsertVisualResult(visualResult, runId, requestedDpi);
    } catch (err) {
      if (runId === state.comparisonRunId) {
        state.visual.errorMessage =
          "Không thể tải ảnh đối chiếu trực quan: " + (err && err.message ? err.message : "Lỗi kết nối");
      }
    } finally {
      if (runId === state.comparisonRunId) {
        state.visualRequests.delete(key);
        renderVisualTab();
        updateTabBadges();
      }
    }
  }

  function setHtmlExportPending(pending) {
    byId("btn-download-html").disabled = pending;
    byId("btn-download-html-text").textContent = pending ? "Đang tạo HTML..." : "Tải báo cáo HTML";
  }

  function cancelHtmlExport() {
    state.htmlExportAbortController?.abort();
    state.htmlExportAbortController = null;
    setHtmlExportPending(false);
  }

  async function downloadHtmlReport() {
    if (!state.report || state.compareAbortController || state.htmlExportAbortController) {
      return;
    }
    const controller = new AbortController();
    state.htmlExportAbortController = controller;
    setHtmlExportPending(true);

    try {
      const response = await fetch("/api/report/html", {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
        },
        body: JSON.stringify(state.report),
        signal: controller.signal,
      });

      if (!response.ok) {
        const parsedErr = await parseApiError(response);
        if (controller === state.htmlExportAbortController) {
          showError("Không thể xuất báo cáo HTML", parsedErr.friendly, parsedErr.errorCode, parsedErr.detail);
        }
        return;
      }

      const htmlText = await response.text();
      if (controller !== state.htmlExportAbortController) {
        return;
      }
      let filename = "bao-cao-doi-chieu-pdf.html";
      const disposition = response.headers.get("Content-Disposition");
      if (disposition) {
        const match = /filename="?([^";]+)"?/i.exec(disposition);
        if (match && match[1]) {
          filename = match[1].replace(/[\\/\r\n]/g, "_");
        }
      }

      const blob = new Blob([htmlText], { type: "text/html;charset=utf-8" });
      triggerBlobDownload(blob, filename);
    } catch (err) {
      if (controller === state.htmlExportAbortController) {
        showError(
          "Lỗi tải báo cáo HTML",
          "Không thể kết nối tới máy chủ để xuất báo cáo HTML tự chứa.",
          "EXPORT_HTML_ERROR",
          err && err.message ? err.message : null
        );
      }
    } finally {
      if (controller === state.htmlExportAbortController) {
        state.htmlExportAbortController = null;
        setHtmlExportPending(false);
      }
    }
  }

  function downloadJsonReport() {
    if (!state.report) {
      return;
    }
    const serialized = JSON.stringify(state.report, null, 2);
    const blob = new Blob([serialized], { type: "application/json;charset=utf-8" });
    triggerBlobDownload(blob, "bao-cao-doi-chieu-pdf.json");
  }

  function triggerBlobDownload(blob, filename) {
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(function () {
      URL.revokeObjectURL(url);
    }, 1000);
  }

  /* ---------------- Report State Management ---------------- */
  function loadReportIntoState(report) {
    state.report = report;
    state.visualMap.clear();
    const visuals = Array.isArray(report.visual_pages) ? report.visual_pages : [];
    visuals.forEach(function (vp) {
      state.visualMap.set(visualKey(vp.page_original, vp.page_modified), vp);
    });

    state.changeFilters = { risk: "all", page: "all", search: "" };
    state.changesPagination = { limit: CHANGES_BATCH_SIZE, filterKey: "" };
    state.anomalyFilters = { side: "all", type: "all" };
    byId("filter-change-search").value = "";
    byId("filter-anomaly-side").value = "all";
    byId("filter-anomaly-type").value = "all";

    const pageDiffs = Array.isArray(report.page_diffs) ? report.page_diffs : [];
    const firstChangedSlot = pageDiffs.findIndex(function (p) {
      return p.status !== "matched";
    });
    const initialSlot = firstChangedSlot >= 0 ? firstChangedSlot : 0;

    state.charDiff = {
      slotIndex: initialSlot,
      mode: "side",
      activeHunk: -1,
      hunkCount: 0,
    };

    const visualSlots = getVisualSlots();
    const firstVisualDiffSlot = visualSlots.findIndex(function (p) {
      const vp = state.visualMap.get(visualKey(p.page_original, p.page_modified));
      return hasVisualDifference(vp) || Boolean(vp && (vp.size_mismatch || vp.diff_png_b64));
    });
    const firstPreviewSlot = isDocxTextOnlyReport()
      ? visualSlots.findIndex(function (p) {
          const vp = state.visualMap.get(visualKey(p.page_original, p.page_modified));
          return Boolean(vp && vp.modified_png_b64);
        })
      : -1;
    const initialVisualSlot =
      firstVisualDiffSlot >= 0
        ? firstVisualDiffSlot
        : firstPreviewSlot >= 0
          ? firstPreviewSlot
          : Math.min(initialSlot, Math.max(0, visualSlots.length - 1));
    state.visual = {
      slotIndex: initialVisualSlot,
      layout: "tri",
      errorMessage: null,
    };

    if (Array.isArray(report.changes) && report.changes.length > 0) {
      activateTab("tab-changes");
    } else if (Array.isArray(report.anomalies) && report.anomalies.length > 0) {
      activateTab("tab-anomalies");
    } else if (firstVisualDiffSlot >= 0) {
      activateTab("tab-visual");
    } else {
      activateTab("tab-changes");
    }
  }

  function upsertVisualResult(visualResult, runId, requestedDpi) {
    if (runId !== state.comparisonRunId || !visualResult || !state.report) {
      return;
    }
    visualResult.requested_dpi = requestedDpi;
    const hasRgbDiff = visualResult.pixel_exact_match === false;
    const hasVisualDiff = hasVisualDifference(visualResult);
    if (hasVisualDiff) {
      // The HTML renderer uses this flag for its visual page badges.
      visualResult.has_visual_diff = true;
    }
    if (!visualResult.diff_pixel_ratio && visualResult.pixel_diff_pct > 0 && visualResult.pixel_diff_pct <= 100) {
      visualResult.diff_pixel_ratio = visualResult.pixel_diff_pct;
    }
    const key = visualKey(visualResult.page_original, visualResult.page_modified);
    state.visualMap.set(key, visualResult);

    if (!Array.isArray(state.report.visual_pages)) {
      state.report.visual_pages = [];
    }
    const existingIdx = state.report.visual_pages.findIndex(function (vp) {
      return visualKey(vp.page_original, vp.page_modified) === key;
    });
    if (existingIdx >= 0) {
      state.report.visual_pages[existingIdx] = visualResult;
    } else {
      state.report.visual_pages.push(visualResult);
    }

    if (isDocxTextOnlyReport()) {
      return;
    }

    const needsDowngrade = hasVisualDiff && state.report.verdict === "SAFE_EXACT_MATCH";
    if (!needsDowngrade && !hasRgbDiff) {
      return;
    }

    const pair = formatPagePair(visualResult.page_original, visualResult.page_modified);
    const difference = hasRgbDiff ? "sai khác pixel RGB" : "khác biệt hình ảnh";
    const reviewHint = hasRgbDiff
      ? "Ảnh phủ dựa trên độ sáng thang xám và có thể bỏ sót thay đổi màu. Hãy đối chiếu ảnh gốc và ảnh trả về."
      : "Vui lòng kiểm tra ảnh để xác nhận các thay đổi.";
    const warning = `Phát hiện ${difference} ở ${pair} khi tải ảnh theo yêu cầu (DPI yêu cầu: ${requestedDpi}). ${reviewHint}`;
    const meta = state.report.metadata;
    if (needsDowngrade) {
      state.report.verdict = "REVIEW_REQUIRED";
      state.report.verdict_label = VERDICT_FALLBACK_LABELS.REVIEW_REQUIRED;
      state.report.verdict_summary = warning;
    }
    meta.checks = { ...meta.checks, visual_exact_match: false };
    const warnings = meta.warnings || [];
    if (!warnings.includes(warning)) {
      meta.warnings = [...warnings, warning];
    }
    cancelHtmlExport();
    renderVerdictAndMetadata(meta);
    renderWarnings(meta, renderComparisonChecks(meta));
  }

  /* ---------------- Rendering: Verdict & KPIs ---------------- */
  function renderReport() {
    if (!state.report) {
      return;
    }
    const meta = state.report.metadata || {};
    renderVerdictAndMetadata(meta);
    renderWarnings(meta, renderComparisonChecks(meta));
    renderKpis();
    updateTabBadges();
    populatePageSelectors();
    syncRiskFilterChipUI();
    renderChangesTab();
    renderCharDiffTab();
    renderVisualTab();
    renderAnomaliesTab();
  }

  function renderVerdictAndMetadata(meta) {
    const report = state.report;
    const banner = byId("verdict-banner");
    banner.className = "verdict-banner " + (VERDICT_CLASS_MAP[report.verdict] || "verdict-review");

    const mode = meta.comparison_mode || "pdf_vs_pdf";
    const modeBadge = byId("verdict-mode-badge");
    let modeText = COMPARISON_MODE_LABELS[mode] || mode;
    let modeClass = "mode-badge mode-badge-pdf";
    if (mode === "docx_via_pdf") {
      modeClass = "mode-badge mode-badge-hybrid";
      if (meta.docx_converter_engine) {
        modeText = "Word → PDF (1:1 · " + getConverterEngineLabel(meta.docx_converter_engine) + ")";
      }
    } else if (mode === "docx_vs_pdf") {
      modeClass = "mode-badge mode-badge-text";
    }
    modeBadge.textContent = modeText;
    modeBadge.className = modeClass;

    byId("verdict-label").textContent =
      report.verdict_label || VERDICT_FALLBACK_LABELS[report.verdict] || "CẦN RÀ SOÁT";
    byId("verdict-summary").textContent = report.verdict_summary || "";

    const origFmt = meta.original_format || "pdf";
    const modFmt = meta.modified_format || "pdf";
    byId("meta-orig-label").textContent = origFmt === "docx" ? "Bản Gốc (Word .docx)" : "Bản PDF Gốc";
    byId("meta-mod-label").textContent = "Bản " + (DOCUMENT_FORMAT_LABELS[modFmt] || "PDF") + " Trả về";
    byId("meta-orig-file").textContent = meta.original_filename || "—";
    byId("meta-mod-file").textContent = meta.modified_filename || "—";

    const origPages = Number(meta.original_page_count || 0);
    const modPages = Number(meta.modified_page_count || 0);
    const diffPages = Number(meta.page_count_diff || 0);
    let pageSummary = "";
    if (mode === "docx_vs_pdf") {
      pageSummary = "Luồng văn bản Word ↔ " + modPages + " trang PDF trả về";
    } else {
      const origPrefix = mode === "docx_via_pdf" ? origPages + " trang Word→PDF" : origPages + " trang gốc";
      pageSummary = origPrefix + " ↔ " + modPages + " trang trả về";
      if (diffPages > 0) {
        pageSummary += " (+" + diffPages + " trang)";
      } else if (diffPages < 0) {
        pageSummary += " (" + diffPages + " trang)";
      }
    }
    byId("meta-pages").textContent = pageSummary;

    const ocrLabel = OCR_MODE_LABELS[meta.ocr_mode] || String(meta.ocr_mode || "auto");
    let configSummary = ocrLabel;
    if (origFmt === "docx") {
      const docxModeLabel = DOCX_MODE_LABELS[meta.docx_mode] || String(meta.docx_mode || "auto");
      configSummary = "Word: " + docxModeLabel + " · OCR: " + ocrLabel;
    }
    byId("meta-ocr-time").textContent = configSummary + " · " + formatDateTime(meta.compared_at);

    const modeInfoBanner = byId("mode-info-banner");
    const modeInfoTitle = byId("mode-info-title");
    const modeInfoBody = byId("mode-info-body");
    if (mode === "docx_vs_pdf") {
      modeInfoTitle.textContent = "Chế độ đối chiếu Word (.docx) ↔ PDF văn bản thuần (Tầng 2)";
      modeInfoBody.textContent =
        "Hệ thống đã quét pháp y XML Word (chữ ẩn, Track Changes, Comment, liên kết) và đối chiếu toàn luồng văn bản với PDF trả về. Vì chưa có ảnh gốc dựng từ Word nên không đối chiếu pixel 1:1 — hãy xem nhanh ảnh PDF trả về ở tab Đối chiếu trực quan để xác nhận chữ ký/con dấu.";
      modeInfoBanner.classList.remove("hidden");
    } else {
      modeInfoTitle.textContent = "";
      modeInfoBody.textContent = "";
      modeInfoBanner.classList.add("hidden");
    }
  }

  function renderComparisonChecks(meta) {
    const checks = meta.checks || {};
    const visualApplicable =
      checks.visual_diff_applicable !== false && checks.visual_status !== "skipped_docx_source";
    const visualComplete =
      !visualApplicable ||
      (checks.visual_status === "completed" && typeof checks.visual_exact_match === "boolean");
    const ocrComplete = checks.ocr_complete === true;
    const textComplete = checks.extraction_incomplete === false && checks.diff_incomplete === false;
    const pageSizesChecked = !visualApplicable || typeof checks.page_sizes_match === "boolean";

    let visualLabel = "Chưa xác minh";
    if (!visualApplicable) {
      visualLabel = "Không áp dụng (bản gốc Word)";
    } else if (checks.visual_exact_match === false) {
      visualLabel = "Có khác biệt hình ảnh";
    } else if (checks.visual_status === "disabled") {
      visualLabel = "Đã tắt";
    } else if (visualComplete) {
      visualLabel = "Khớp hình ảnh";
    }

    let textLabel = "Chưa xác nhận";
    if (checks.extraction_incomplete === true && checks.diff_incomplete === true) {
      textLabel = "Trích xuất và đối chiếu chưa đầy đủ";
    } else if (checks.extraction_incomplete === true) {
      textLabel = "Trích xuất chưa đầy đủ";
    } else if (checks.diff_incomplete === true) {
      textLabel = "Đối chiếu chưa đầy đủ";
    } else if (textComplete) {
      textLabel = "Đã trích xuất và đối chiếu";
    }

    const ocrLabel = ocrComplete
      ? (checks.ocr_required ? "Đã hoàn tất" : "Không cần OCR")
      : "Chưa xác nhận hoàn tất";
    const pageSizeLabel = !visualApplicable
      ? "Không áp dụng (bản gốc Word)"
      : pageSizesChecked
        ? (checks.page_sizes_match ? "Khớp" : "Có khác biệt")
        : "Chưa xác minh đầy đủ";
    const rows = [
      ["So sánh hình ảnh", visualLabel],
      ["Nhận dạng OCR", ocrLabel],
      ["Kiểm tra văn bản", textLabel],
      ["Kích thước trang", pageSizeLabel],
    ];
    const banner = byId("verdict-banner");
    let details = banner.querySelector("#comparison-checks");
    if (!details) {
      details = el("dl", "meta-strip");
      details.id = "comparison-checks";
      details.setAttribute("aria-label", "Trạng thái kiểm tra");
      banner.appendChild(details);
    }
    details.replaceChildren();
    for (const [label, value] of rows) {
      const cell = el("div", "meta-cell");
      cell.append(el("dt", null, label), el("dd", null, value));
      details.appendChild(cell);
    }

    return meta.incomplete === true || !visualComplete || !ocrComplete || !textComplete || !pageSizesChecked;
  }

  function renderWarnings(meta, incomplete) {
    const warnings = Array.isArray(meta.warnings) ? meta.warnings.slice() : [];
    const ocrPages = Array.isArray(meta.ocr_used_pages) ? meta.ocr_used_pages : [];
    if (ocrPages.length > 0) {
      warnings.unshift("Đã sử dụng Tesseract OCR cục bộ cho các trang: " + ocrPages.join(", ") + ".");
    }

    const banner = byId("warnings-banner");
    const title = banner.querySelector(".warning-title");
    title.textContent = incomplete ? "Kết quả kiểm tra chưa đầy đủ" : "Lưu ý khi đối chiếu";
    const list = byId("warnings-list");
    list.replaceChildren();

    warnings.forEach(function (msg) {
      list.appendChild(el("li", null, msg));
    });
    list.classList.toggle("hidden", warnings.length === 0);
    banner.classList.toggle("hidden", !incomplete && warnings.length === 0);
  }

  function renderKpis() {
    const sim = (state.report && state.report.similarity) || {};
    const risk = (state.report && state.report.risk_summary) || {};

    const strictVal = Number(sim.strict_similarity || 0);
    const normVal = Number(sim.normalized_similarity || 0);

    byId("kpi-strict-value").textContent = formatPercent(strictVal);
    const strictBar = byId("kpi-strict-bar");
    strictBar.style.width = Math.max(0, Math.min(100, strictVal)) + "%";
    strictBar.className =
      "progress-fill " + (sim.strict_exact_match ? "progress-fill-safe" : strictVal >= 98 ? "progress-fill-warn" : "progress-fill-danger");

    const strictBadge = byId("kpi-strict-badge");
    strictBadge.textContent = sim.strict_exact_match ? "Khớp tuyệt đối" : "Có sai khác";
    strictBadge.className = "pill-mini " + (sim.strict_exact_match ? "pill-safe" : "pill-warn");

    byId("kpi-strict-sub").textContent =
      "Xoá " + Number(sim.total_deleted_chars || 0) + " ký tự · Thêm " + Number(sim.total_inserted_chars || 0) + " ký tự";

    byId("kpi-norm-value").textContent = formatPercent(normVal);
    const normBar = byId("kpi-norm-bar");
    normBar.style.width = Math.max(0, Math.min(100, normVal)) + "%";
    normBar.className = "progress-fill " + (sim.normalized_exact_match ? "progress-fill-safe" : "progress-fill-secondary");

    const normBadge = byId("kpi-norm-badge");
    normBadge.textContent = sim.normalized_exact_match ? "Khớp nội dung" : "Khác nội dung";
    normBadge.className = "pill-mini " + (sim.normalized_exact_match ? "pill-safe" : "pill-warn");

    byId("kpi-norm-sub").textContent =
      "Gốc: " + Number(sim.original_char_count || 0) + " · Trả về: " + Number(sim.modified_char_count || 0) + " ký tự";

    byId("kpi-changes-total").textContent = String(Number(risk.total_changes || 0));
    byId("kpi-count-critical").textContent = String(Number(risk.critical || 0));
    byId("kpi-count-high").textContent = String(Number(risk.high || 0));
    byId("kpi-count-medium").textContent = String(Number(risk.medium || 0));
    byId("kpi-count-low").textContent = String(Number(risk.low || 0));

    const anomalyCount = Number(risk.anomaly_count || 0);
    byId("kpi-anomaly-value").textContent = String(anomalyCount);
    const anomalyBadge = byId("kpi-anomaly-badge");
    anomalyBadge.textContent = anomalyCount === 0 ? "Sạch" : "Cần kiểm tra";
    anomalyBadge.className = "pill-mini " + (anomalyCount === 0 ? "pill-safe" : "pill-danger");
    byId("kpi-anomaly-sub").textContent =
      anomalyCount === 0
        ? "Không phát hiện chữ ẩn, Track Changes, font siêu nhỏ hay ký tự đánh lừa."
        : "Phát hiện " + anomalyCount + " dấu hiệu chữ ẩn, Track Changes/Comment hoặc Unicode bất thường.";
  }

  function updateTabBadges() {
    if (!state.report) {
      return;
    }
    const changes = Array.isArray(state.report.changes) ? state.report.changes : [];
    const pages = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const anomalies = Array.isArray(state.report.anomalies) ? state.report.anomalies : [];
    const checks = (state.report.metadata && state.report.metadata.checks) || {};
    const visualSlots = getVisualSlots();
    const textOnlyMode = isDocxTextOnlyReport();

    let visualBadgeCount = 0;
    if (state.visualMap.size === 0) {
      if (textOnlyMode) {
        const previewableSlots = visualSlots.filter(function (pd) {
          return pd && hasPageNumber(pd.page_modified);
        });
        const changedPreviewable = previewableSlots.filter(function (pd) {
          return pd.status !== "matched";
        });
        visualBadgeCount = changedPreviewable.length > 0 ? changedPreviewable.length : previewableSlots.length;
      } else {
        const visualVerifiedClean =
          checks.visual_status === "completed" && checks.visual_exact_match === true;
        if (!visualVerifiedClean) {
          const changedSlots = visualSlots.filter(function (pd) {
            return pd && pd.status !== "matched";
          });
          visualBadgeCount = changedSlots.length > 0 ? changedSlots.length : visualSlots.length;
        }
      }
    } else if (textOnlyMode) {
      state.visualMap.forEach(function (vp) {
        if (vp && vp.modified_png_b64) {
          visualBadgeCount += 1;
        }
      });
    } else if (checks.visual_status === "disabled" || checks.visual_status === "not_checked") {
      let unloadedCount = 0;
      visualSlots.forEach(function (pd) {
        if (!pd) {
          return;
        }
        const vp = state.visualMap.get(visualKey(pd.page_original, pd.page_modified));
        if (vp) {
          if (hasVisualDifference(vp) || vp.size_mismatch) {
            visualBadgeCount += 1;
          }
        } else {
          unloadedCount += 1;
          if (pd.status !== "matched") {
            visualBadgeCount += 1;
          }
        }
      });
      if (visualBadgeCount === 0 && unloadedCount > 0) {
        visualBadgeCount = unloadedCount;
      }
    } else {
      state.visualMap.forEach(function (vp) {
        if (hasVisualDifference(vp) || (vp && vp.size_mismatch)) {
          visualBadgeCount += 1;
        }
      });
    }

    byId("tab-badge-changes").textContent = String(changes.length);
    byId("tab-badge-pages").textContent = String(pages.length);
    byId("tab-badge-visual").textContent = String(visualBadgeCount);
    byId("tab-badge-anomalies").textContent = String(anomalies.length);
  }

  function populatePageSelectors() {
    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];

    const changePageSelect = byId("filter-change-page");
    changePageSelect.replaceChildren();
    changePageSelect.appendChild(createOption("all", "Tất cả các trang (" + pageDiffs.length + ")"));

    const charDiffSelect = byId("select-diff-page");
    charDiffSelect.replaceChildren();

    const visualSelect = byId("select-visual-page");
    visualSelect.replaceChildren();

    pageDiffs.forEach(function (pd, index) {
      const pairLabel = formatPagePair(pd.page_original, pd.page_modified);
      const statusLabel = PAGE_STATUS_LABELS[pd.status] || pd.status;
      const optionText =
        pairLabel + " — " + statusLabel + " (" + formatPercent(pd.strict_similarity) + ")";

      changePageSelect.appendChild(createOption(String(index), pairLabel + " (" + pd.change_count + " thay đổi)"));
      charDiffSelect.appendChild(createOption(String(index), optionText));
    });

    const visualSlots = getVisualSlots();
    visualSlots.forEach(function (slot, index) {
      const pairLabel = formatPagePair(slot.page_original, slot.page_modified);
      const statusLabel = PAGE_STATUS_LABELS[slot.status] || slot.status;
      visualSelect.appendChild(createOption(String(index), pairLabel + " — " + statusLabel));
    });

    changePageSelect.value = state.changeFilters.page;
    charDiffSelect.value = String(state.charDiff.slotIndex);
    visualSelect.value = String(state.visual.slotIndex);
  }

  function createOption(value, label) {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = label;
    return opt;
  }

  /* ---------------- Tabs & Keyboard Navigation ---------------- */
  const TAB_IDS = ["tab-changes", "tab-char-diff", "tab-visual", "tab-anomalies"];
  const TAB_PANEL_MAP = {
    "tab-changes": "panel-changes",
    "tab-char-diff": "panel-char-diff",
    "tab-visual": "panel-visual",
    "tab-anomalies": "panel-anomalies",
  };

  function activateTab(tabId) {
    if (!TAB_PANEL_MAP[tabId]) {
      return;
    }
    state.activeTab = tabId;
    TAB_IDS.forEach(function (id) {
      const btn = byId(id);
      const panel = byId(TAB_PANEL_MAP[id]);
      const isSelected = id === tabId;
      btn.classList.toggle("is-active", isSelected);
      btn.setAttribute("aria-selected", isSelected ? "true" : "false");
      btn.setAttribute("tabindex", isSelected ? "0" : "-1");
      panel.classList.toggle("hidden", !isSelected);
    });
  }

  function setupTabs() {
    TAB_IDS.forEach(function (id, index) {
      const btn = byId(id);
      btn.addEventListener("click", function () {
        activateTab(id);
      });
      btn.addEventListener("keydown", function (event) {
        let nextIndex = null;
        if (event.key === "ArrowRight") {
          nextIndex = (index + 1) % TAB_IDS.length;
        } else if (event.key === "ArrowLeft") {
          nextIndex = (index - 1 + TAB_IDS.length) % TAB_IDS.length;
        } else if (event.key === "Home") {
          nextIndex = 0;
        } else if (event.key === "End") {
          nextIndex = TAB_IDS.length - 1;
        }
        if (nextIndex !== null) {
          event.preventDefault();
          const targetId = TAB_IDS[nextIndex];
          activateTab(targetId);
          byId(targetId).focus();
        }
      });
    });
  }

  /* ---------------- Tab 1: Changes & Risks ---------------- */
  function syncRiskFilterChipUI() {
    const chips = document.querySelectorAll("[data-risk-filter]");
    chips.forEach(function (chip) {
      const value = chip.getAttribute("data-risk-filter");
      const selected = value === state.changeFilters.risk;
      chip.classList.toggle("is-selected", selected);
      chip.setAttribute("aria-pressed", selected ? "true" : "false");
    });
  }

  function hasPageNumber(value) {
    return value !== null && value !== undefined;
  }

  function parseChangeIdNumber(id) {
    if (typeof id !== "string") {
      return null;
    }
    const match = /(\d+)\s*$/.exec(id.trim());
    if (!match) {
      return null;
    }
    const num = Number.parseInt(match[1], 10);
    return Number.isSafeInteger(num) ? num : null;
  }

  function compareChangeIds(idA, idB) {
    const strA = String(idA ?? "");
    const strB = String(idB ?? "");
    const numA = parseChangeIdNumber(strA);
    const numB = parseChangeIdNumber(strB);
    if (numA !== null && numB !== null) {
      const idxA = strA.search(/\d+\s*$/);
      const idxB = strB.search(/\d+\s*$/);
      const prefixA = idxA >= 0 ? strA.slice(0, idxA) : "";
      const prefixB = idxB >= 0 ? strB.slice(0, idxB) : "";
      if (prefixA === prefixB && numA !== numB) {
        return numA - numB;
      }
    }
    if (strA < strB) {
      return -1;
    }
    if (strA > strB) {
      return 1;
    }
    return 0;
  }

  function resolveSlotIndexForChange(change, pageDiffs) {
    if (!change || !Array.isArray(pageDiffs) || pageDiffs.length === 0) {
      return -1;
    }
    const chgOrig = hasPageNumber(change.page_original) ? change.page_original : null;
    const chgMod = hasPageNumber(change.page_modified) ? change.page_modified : null;

    const exactIdx = pageDiffs.findIndex(function (pd) {
      if (!pd) {
        return false;
      }
      const pdOrig = hasPageNumber(pd.page_original) ? pd.page_original : null;
      const pdMod = hasPageNumber(pd.page_modified) ? pd.page_modified : null;
      return pdOrig === chgOrig && pdMod === chgMod;
    });
    if (exactIdx >= 0) {
      return exactIdx;
    }

    const isDocxMode = isDocxTextOnlyReport() || isDocxHybridReport();
    const hasNullSide = chgOrig === null || chgMod === null;

    if (chgMod !== null) {
      const modIdx = pageDiffs.findIndex(function (pd) {
        if (!pd) {
          return false;
        }
        const pdOrig = hasPageNumber(pd.page_original) ? pd.page_original : null;
        const pdMod = hasPageNumber(pd.page_modified) ? pd.page_modified : null;
        if (pdMod !== chgMod) {
          return false;
        }
        return isDocxMode || hasNullSide || pdOrig === null;
      });
      if (modIdx >= 0) {
        return modIdx;
      }
      const anyModIdx = pageDiffs.findIndex(function (pd) {
        return pd && hasPageNumber(pd.page_modified) && pd.page_modified === chgMod;
      });
      if (anyModIdx >= 0) {
        return anyModIdx;
      }
    }

    if (chgOrig !== null) {
      const origIdx = pageDiffs.findIndex(function (pd) {
        if (!pd) {
          return false;
        }
        const pdOrig = hasPageNumber(pd.page_original) ? pd.page_original : null;
        const pdMod = hasPageNumber(pd.page_modified) ? pd.page_modified : null;
        if (pdOrig !== chgOrig) {
          return false;
        }
        return isDocxMode || hasNullSide || pdMod === null;
      });
      if (origIdx >= 0) {
        return origIdx;
      }
      const anyOrigIdx = pageDiffs.findIndex(function (pd) {
        return pd && hasPageNumber(pd.page_original) && pd.page_original === chgOrig;
      });
      if (anyOrigIdx >= 0) {
        return anyOrigIdx;
      }
    }

    return -1;
  }

  function findSlotIndexForChange(change) {
    const pageDiffs = Array.isArray(state.report && state.report.page_diffs) ? state.report.page_diffs : [];
    const idx = resolveSlotIndexForChange(change, pageDiffs);
    return idx >= 0 ? idx : 0;
  }

  function extractFirstDiffRun(tokens) {
    if (!Array.isArray(tokens) || tokens.length === 0) {
      return null;
    }
    let started = false;
    let deletedText = "";
    let insertedText = "";
    for (let i = 0; i < tokens.length; i += 1) {
      const tok = tokens[i];
      if (!tok || typeof tok.text !== "string") {
        continue;
      }
      if (tok.op === "delete" || tok.op === "insert") {
        started = true;
        if (tok.op === "delete") {
          deletedText += tok.text;
        } else {
          insertedText += tok.text;
        }
      } else if (started) {
        break;
      }
    }
    return started ? { deletedText: deletedText, insertedText: insertedText } : null;
  }

  function extractHunkSummaries(tokens) {
    const hunks = [];
    if (!Array.isArray(tokens) || tokens.length === 0) {
      return hunks;
    }
    let origPos = 0;
    let modPos = 0;
    let origPrefix = "";
    let modPrefix = "";
    let current = null;

    for (let i = 0; i < tokens.length; i += 1) {
      const tok = tokens[i];
      if (!tok || typeof tok.text !== "string") {
        continue;
      }
      const len = tok.text.length;
      if (tok.op === "delete" || tok.op === "insert") {
        if (!current) {
          current = {
            index: hunks.length,
            tokenEndIndex: i,
            origStart: origPos,
            origEnd: origPos,
            modStart: modPos,
            modEnd: modPos,
            deletedText: "",
            insertedText: "",
            origContextBefore: origPrefix.slice(-80),
            modContextBefore: modPrefix.slice(-80),
            origContextAfter: "",
            modContextAfter: "",
          };
          hunks.push(current);
        }
        current.tokenEndIndex = i;
        if (tok.op === "delete") {
          current.deletedText += tok.text;
          origPos += len;
          current.origEnd = origPos;
          origPrefix = (origPrefix + tok.text).slice(-120);
        } else {
          current.insertedText += tok.text;
          modPos += len;
          current.modEnd = modPos;
          modPrefix = (modPrefix + tok.text).slice(-120);
        }
      } else {
        current = null;
        origPos += len;
        modPos += len;
        origPrefix = (origPrefix + tok.text).slice(-120);
        modPrefix = (modPrefix + tok.text).slice(-120);
      }
    }

    for (let hIdx = 0; hIdx < hunks.length; hIdx += 1) {
      const h = hunks[hIdx];
      let origAfter = "";
      let modAfter = "";
      for (let tIdx = h.tokenEndIndex + 1; tIdx < tokens.length; tIdx += 1) {
        const nextTok = tokens[tIdx];
        if (!nextTok || typeof nextTok.text !== "string") {
          continue;
        }
        if (nextTok.op !== "insert" && origAfter.length < 80) {
          origAfter += nextTok.text;
        }
        if (nextTok.op !== "delete" && modAfter.length < 80) {
          modAfter += nextTok.text;
        }
        if (origAfter.length >= 80 && modAfter.length >= 80) {
          break;
        }
      }
      h.origContextAfter = origAfter.slice(0, 80);
      h.modContextAfter = modAfter.slice(0, 80);
    }

    return hunks;
  }

  function contextBeforeMatches(hunkCtx, changeCtx, posAtStart) {
    if (!hunkCtx || !changeCtx) {
      return false;
    }
    if (hunkCtx.endsWith(changeCtx)) {
      return true;
    }
    if (posAtStart <= hunkCtx.length && hunkCtx.length >= 3 && changeCtx.endsWith(hunkCtx)) {
      return true;
    }
    return false;
  }

  function contextAfterMatches(hunkCtx, changeCtx) {
    if (!hunkCtx || !changeCtx) {
      return false;
    }
    if (hunkCtx.startsWith(changeCtx)) {
      return true;
    }
    if (hunkCtx.length >= 3 && changeCtx.startsWith(hunkCtx)) {
      return true;
    }
    return false;
  }

  function findHunkIndexForChange(page, change, slotIdx) {
    const tokens = page && Array.isArray(page.inline_tokens) ? page.inline_tokens : [];
    const hunks = extractHunkSummaries(tokens);
    if (hunks.length === 0) {
      return -1;
    }
    if (!change || hunks.length === 1) {
      return 0;
    }

    const pageDiffs = Array.isArray(state.report && state.report.page_diffs) ? state.report.page_diffs : [];
    const allChanges = Array.isArray(state.report && state.report.changes) ? state.report.changes : [];
    let ordinalIdx = 0;
    let foundOrdinal = false;
    for (let i = 0; i < allChanges.length; i += 1) {
      const item = allChanges[i];
      if (resolveSlotIndexForChange(item, pageDiffs) !== slotIdx) {
        continue;
      }
      if (item === change || (change.id && item && item.id === change.id)) {
        foundOrdinal = true;
        break;
      }
      ordinalIdx += 1;
    }
    if (!foundOrdinal) {
      ordinalIdx = 0;
    }

    const firstRun = extractFirstDiffRun(change.tokens);
    const chgOrig =
      typeof change.original_text === "string"
        ? change.original_text
        : typeof change.old_text === "string"
          ? change.old_text
          : "";
    const chgMod =
      typeof change.modified_text === "string"
        ? change.modified_text
        : typeof change.new_text === "string"
          ? change.new_text
          : "";
    const ctxBefore = typeof change.context_before === "string" ? change.context_before : "";
    const ctxAfter = typeof change.context_after === "string" ? change.context_after : "";
    const hasModOff =
      typeof change.char_offset_modified === "number" &&
      Number.isFinite(change.char_offset_modified) &&
      change.char_offset_modified >= 0 &&
      hasPageNumber(page.page_modified);
    const hasOrigOff =
      typeof change.char_offset_original === "number" &&
      Number.isFinite(change.char_offset_original) &&
      change.char_offset_original >= 0 &&
      hasPageNumber(page.page_original) &&
      !isDocxTextOnlyReport();

    let bestIdx = -1;
    let bestScore = -1;
    let bestOffsetDist = Infinity;
    let bestOrdinalDist = Infinity;

    for (let i = 0; i < hunks.length; i += 1) {
      const h = hunks[i];
      let score = 0;

      const exactFirstRun =
        firstRun !== null &&
        h.deletedText === firstRun.deletedText &&
        h.insertedText === firstRun.insertedText;
      const exactFullText =
        (chgOrig.length > 0 || chgMod.length > 0) &&
        h.deletedText === chgOrig &&
        h.insertedText === chgMod;

      if (exactFirstRun || exactFullText) {
        score += 2000;
      } else {
        const delPrefixOk =
          (h.deletedText.length > 0 && chgOrig.startsWith(h.deletedText)) ||
          (h.deletedText.length === 0 && chgOrig.length === 0);
        const insPrefixOk =
          (h.insertedText.length > 0 && chgMod.startsWith(h.insertedText)) ||
          (h.insertedText.length === 0 && chgMod.length === 0);
        if (delPrefixOk && insPrefixOk && (h.deletedText.length > 0 || h.insertedText.length > 0)) {
          score += 1200;
        } else if (
          (h.deletedText.length > 0 && chgOrig.includes(h.deletedText)) ||
          (h.insertedText.length > 0 && chgMod.includes(h.insertedText))
        ) {
          score += 600;
        }
      }

      if (hasModOff) {
        if (h.modStart === change.char_offset_modified) {
          score += 500;
        } else if (h.modStart <= change.char_offset_modified && change.char_offset_modified <= h.modEnd) {
          score += 250;
        }
      }

      if (hasOrigOff) {
        if (h.origStart === change.char_offset_original) {
          score += 400;
        } else if (h.origStart <= change.char_offset_original && change.char_offset_original <= h.origEnd) {
          score += 200;
        }
      }

      if (
        ctxBefore &&
        (contextBeforeMatches(h.modContextBefore, ctxBefore, h.modStart) ||
          contextBeforeMatches(h.origContextBefore, ctxBefore, h.origStart))
      ) {
        score += 350;
      }

      if (
        ctxAfter &&
        (contextAfterMatches(h.modContextAfter, ctxAfter) ||
          contextAfterMatches(h.origContextAfter, ctxAfter))
      ) {
        score += 150;
      }

      const offsetDist = hasModOff
        ? Math.abs(h.modStart - change.char_offset_modified)
        : hasOrigOff
          ? Math.abs(h.origStart - change.char_offset_original)
          : Infinity;
      const ordinalDist = Math.abs(i - ordinalIdx);

      if (
        score > bestScore ||
        (score === bestScore && offsetDist < bestOffsetDist) ||
        (score === bestScore && offsetDist === bestOffsetDist && ordinalDist < bestOrdinalDist)
      ) {
        bestScore = score;
        bestIdx = i;
        bestOffsetDist = offsetDist;
        bestOrdinalDist = ordinalDist;
      }
    }

    if (bestScore <= 0) {
      return Math.max(0, Math.min(ordinalIdx, hunks.length - 1));
    }
    return bestIdx >= 0 ? bestIdx : 0;
  }

  function renderChangesTab() {
    const container = byId("changes-list");
    const summaryEl = byId("changes-filter-summary");
    container.replaceChildren();

    const allChanges = Array.isArray(state.report.changes) ? state.report.changes : [];
    if (allChanges.length === 0) {
      const checks = state.report.metadata?.checks;
      const textVerified =
        checks?.extraction_incomplete === false && checks?.diff_incomplete === false && checks?.ocr_complete === true;
      summaryEl.textContent = "0 điểm thay đổi văn bản.";
      const box = el("div", textVerified ? "empty-box empty-box-safe" : "empty-box");
      box.appendChild(el("h3", null, "Không phát hiện thay đổi văn bản"));
      box.appendChild(
        el(
          "p",
          null,
          textVerified
            ? "Hãy kiểm tra thêm tab Đối chiếu trực quan nếu có chữ ký hoặc con dấu."
            : "Kiểm tra văn bản chưa được xác nhận đầy đủ. Xem trạng thái từng bước ở phần kết quả."
        )
      );
      container.appendChild(box);
      return;
    }

    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const selectedRisk = state.changeFilters.risk;
    const selectedPageSlot = state.changeFilters.page;
    const searchQuery = state.changeFilters.search.trim().toLowerCase();

    const filterKey = [selectedRisk, selectedPageSlot, searchQuery].join("\u0000");
    if (state.changesPagination.filterKey !== filterKey) {
      state.changesPagination.filterKey = filterKey;
      state.changesPagination.limit = CHANGES_BATCH_SIZE;
    }

    const filtered = allChanges
      .filter(function (chg) {
        if (selectedRisk !== "all" && chg.risk_level !== selectedRisk) {
          return false;
        }
        if (selectedPageSlot !== "all") {
          const targetSlotIdx = Number(selectedPageSlot);
          if (Number.isInteger(targetSlotIdx) && pageDiffs[targetSlotIdx]) {
            if (resolveSlotIndexForChange(chg, pageDiffs) !== targetSlotIdx) {
              return false;
            }
          }
        }
        if (searchQuery) {
          const haystack = [
            chg.id,
            chg.original_text,
            chg.modified_text,
            chg.context_before,
            chg.context_after,
            (chg.risk_reasons || []).join(" "),
            (chg.risk_codes || []).join(" "),
          ]
            .join(" ")
            .toLowerCase();
          if (!haystack.includes(searchQuery)) {
            return false;
          }
        }
        return true;
      })
      .sort(function (a, b) {
        const ra = RISK_ORDER[a.risk_level] !== undefined ? RISK_ORDER[a.risk_level] : 9;
        const rb = RISK_ORDER[b.risk_level] !== undefined ? RISK_ORDER[b.risk_level] : 9;
        if (ra !== rb) {
          return ra - rb;
        }
        return compareChangeIds(a.id, b.id);
      });

    if (filtered.length === 0) {
      summaryEl.textContent = "Đang hiển thị 0 / " + allChanges.length + " điểm thay đổi.";
      const box = el("div", "empty-box");
      box.appendChild(el("h3", null, "Không có thay đổi khớp bộ lọc hiện tại"));
      box.appendChild(el("p", null, "Hãy thử đổi mức độ rủi ro, trang hoặc xoá từ khóa tìm kiếm."));
      container.appendChild(box);
      return;
    }

    const visibleLimit = Math.max(CHANGES_BATCH_SIZE, Number(state.changesPagination.limit) || CHANGES_BATCH_SIZE);
    const visibleChanges = filtered.slice(0, visibleLimit);
    const remaining = filtered.length - visibleChanges.length;

    if (remaining > 0) {
      summaryEl.textContent =
        filtered.length === allChanges.length
          ? "Đang hiển thị " + visibleChanges.length + " / " + allChanges.length + " điểm thay đổi."
          : "Đang hiển thị " +
            visibleChanges.length +
            " / " +
            filtered.length +
            " điểm thay đổi khớp bộ lọc (tổng " +
            allChanges.length +
            ").";
    } else {
      summaryEl.textContent = "Đang hiển thị " + filtered.length + " / " + allChanges.length + " điểm thay đổi.";
    }

    const fragment = document.createDocumentFragment();
    visibleChanges.forEach(function (chg) {
      fragment.appendChild(buildChangeCard(chg));
    });

    if (remaining > 0) {
      const nextBatch = Math.min(CHANGES_BATCH_SIZE, remaining);
      const pager = el("div", "submit-bar changes-pagination");
      pager.setAttribute("role", "region");
      pager.setAttribute("aria-label", "Phân trang danh sách thay đổi");

      pager.appendChild(
        el(
          "p",
          "submit-hint tabular-nums",
          "Đang hiển thị " + visibleChanges.length + " / " + filtered.length + " điểm thay đổi."
        )
      );

      const actions = el("div", "toolbar-group");

      const showMoreBtn = el("button", "btn btn-secondary", "Hiển thị thêm (còn " + remaining + " mục)");
      showMoreBtn.type = "button";
      showMoreBtn.setAttribute("data-action", "changes-show-more");
      showMoreBtn.setAttribute(
        "aria-label",
        "Hiển thị thêm " + nextBatch + " mục trong tổng số còn " + remaining + " mục"
      );
      showMoreBtn.addEventListener("click", function () {
        state.changesPagination.limit = visibleLimit + CHANGES_BATCH_SIZE;
        renderChangesTab();
      });

      const showAllBtn = el("button", "btn btn-ghost", "Hiện tất cả");
      showAllBtn.type = "button";
      showAllBtn.setAttribute("data-action", "changes-show-all");
      showAllBtn.setAttribute("aria-label", "Hiển thị tất cả " + filtered.length + " điểm thay đổi");
      showAllBtn.addEventListener("click", function () {
        state.changesPagination.limit = filtered.length;
        renderChangesTab();
      });

      actions.appendChild(showMoreBtn);
      actions.appendChild(showAllBtn);
      pager.appendChild(actions);
      fragment.appendChild(pager);
    }

    container.appendChild(fragment);
  }

  function buildChangeCard(chg) {
    const riskLevel = RISK_LABELS[chg.risk_level] ? chg.risk_level : "low";
    const card = el("article", "change-card change-card-" + riskLevel);

    const header = el("div", "change-card-header");
    const tags = el("div", "change-card-tags");
    tags.appendChild(el("span", "badge risk-" + riskLevel, RISK_LABELS[riskLevel]));
    tags.appendChild(el("span", "badge risk-low", CHANGE_TYPE_LABELS[chg.change_type] || chg.change_type));
    tags.appendChild(el("span", "change-page-tag", formatPagePair(chg.page_original, chg.page_modified)));
    tags.appendChild(el("span", "change-id", chg.id));
    tags.appendChild(
      el("span", "change-delta", "-" + Number(chg.deleted_chars || 0) + " / +" + Number(chg.inserted_chars || 0) + " ký tự")
    );

    const jumpBtn = el("button", "btn btn-ghost btn-sm", "Xem trong trang →");
    jumpBtn.type = "button";
    jumpBtn.addEventListener("click", function () {
      const slotIdx = findSlotIndexForChange(chg);
      const pageDiffs = Array.isArray(state.report && state.report.page_diffs) ? state.report.page_diffs : [];
      const targetPage = pageDiffs[slotIdx] || null;
      const targetHunk = findHunkIndexForChange(targetPage, chg, slotIdx);
      state.charDiff.slotIndex = slotIdx;
      state.charDiff.activeHunk = targetHunk;
      byId("select-diff-page").value = String(slotIdx);
      activateTab("tab-char-diff");
      renderCharDiffTab(true);
    });

    header.appendChild(tags);
    header.appendChild(jumpBtn);
    card.appendChild(header);

    const reasons = Array.isArray(chg.risk_reasons) ? chg.risk_reasons : [];
    const codes = Array.isArray(chg.risk_codes) ? chg.risk_codes : [];
    if (reasons.length > 0 || codes.length > 0) {
      const reasonBox = el("div", "risk-reasons-box");
      if (reasons.length > 0) {
        const ul = el("ul", "risk-reasons-list");
        reasons.forEach(function (r) {
          ul.appendChild(el("li", null, r));
        });
        reasonBox.appendChild(ul);
      }
      if (codes.length > 0) {
        const codeRow = el("div", "risk-codes-row");
        codes.forEach(function (code) {
          codeRow.appendChild(el("span", "code-pill", code));
        });
        reasonBox.appendChild(codeRow);
      }
      card.appendChild(reasonBox);
    }

    const inlineBox = el("div", "inline-diff-box");
    if (chg.context_before) {
      inlineBox.appendChild(el("span", "diff-context", "…" + chg.context_before));
    }
    const tokens = Array.isArray(chg.tokens) ? chg.tokens : [];
    if (tokens.length > 0) {
      tokens.forEach(function (tok) {
        appendDiffTokenNode(inlineBox, tok, null);
      });
    } else {
      if (chg.original_text) {
        inlineBox.appendChild(el("del", "diff-del", chg.original_text));
      }
      if (chg.modified_text) {
        inlineBox.appendChild(el("ins", "diff-ins", chg.modified_text));
      }
    }
    if (chg.context_after) {
      inlineBox.appendChild(el("span", "diff-context", chg.context_after + "…"));
    }
    card.appendChild(inlineBox);

    const pairGrid = el("div", "change-pair-grid");
    const origSide = el("div", "change-side-box");
    origSide.appendChild(el("div", "change-side-label", "Nội dung ở Bản Gốc"));
    origSide.appendChild(el("p", "change-side-text", chg.original_text || "(Trống — không có ở bản gốc)"));

    const modSide = el("div", "change-side-box");
    modSide.appendChild(el("div", "change-side-label", "Nội dung ở Bản Trả về"));
    modSide.appendChild(el("p", "change-side-text", chg.modified_text || "(Trống — đã bị xoá)"));

    pairGrid.appendChild(origSide);
    pairGrid.appendChild(modSide);
    card.appendChild(pairGrid);

    return card;
  }

  function appendDiffTokenNode(parent, token, hunkIndex) {
    if (!token || typeof token.text !== "string") {
      return;
    }
    if (token.op === "delete") {
      const delNode = el("del", "diff-del", token.text);
      if (hunkIndex !== null) {
        delNode.setAttribute("data-hunk-index", String(hunkIndex));
      }
      parent.appendChild(delNode);
    } else if (token.op === "insert") {
      const insNode = el("ins", "diff-ins", token.text);
      if (hunkIndex !== null) {
        insNode.setAttribute("data-hunk-index", String(hunkIndex));
      }
      parent.appendChild(insNode);
    } else {
      parent.appendChild(document.createTextNode(token.text));
    }
  }

  /* ---------------- Tab 2: Character-by-Character Diff ---------------- */
  function assignHunkIndices(tokens) {
    let hunkIdx = -1;
    let inDiffRun = false;
    const mapped = tokens.map(function (tok) {
      const isDiff = tok && (tok.op === "delete" || tok.op === "insert");
      if (isDiff) {
        if (!inDiffRun) {
          hunkIdx += 1;
          inDiffRun = true;
        }
        return { token: tok, hunk: hunkIdx };
      }
      inDiffRun = false;
      return { token: tok, hunk: null };
    });
    return { mapped: mapped, totalHunks: hunkIdx + 1 };
  }

  function renderCharDiffTab(shouldScrollActiveHunk) {
    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const metaStrip = byId("char-diff-meta");
    const viewer = byId("char-diff-viewer");
    metaStrip.replaceChildren();
    viewer.replaceChildren();

    byId("btn-mode-side").classList.toggle("is-active", state.charDiff.mode === "side");
    byId("btn-mode-side").setAttribute("aria-pressed", state.charDiff.mode === "side" ? "true" : "false");
    byId("btn-mode-inline").classList.toggle("is-active", state.charDiff.mode === "inline");
    byId("btn-mode-inline").setAttribute("aria-pressed", state.charDiff.mode === "inline" ? "true" : "false");

    if (pageDiffs.length === 0) {
      updateHunkNav(0, -1);
      viewer.appendChild(el("div", "empty-box", "Không có dữ liệu trang để hiển thị."));
      return;
    }

    const safeSlot = Math.max(0, Math.min(state.charDiff.slotIndex, pageDiffs.length - 1));
    state.charDiff.slotIndex = safeSlot;
    byId("select-diff-page").value = String(safeSlot);
    const page = pageDiffs[safeSlot];

    const statusBadgeClass = "badge status-" + (page.status || "matched");
    metaStrip.appendChild(el("span", statusBadgeClass, PAGE_STATUS_LABELS[page.status] || page.status));
    metaStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Strict: " + formatPercent(page.strict_similarity)));
    metaStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Normalized: " + formatPercent(page.normalized_similarity)));
    metaStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Thay đổi: " + Number(page.change_count || 0)));
    metaStrip.appendChild(
      el(
        "span",
        "page-summary-metric tabular-nums",
        "-" + Number(page.deleted_chars || 0) + " / +" + Number(page.inserted_chars || 0) + " ký tự"
      )
    );
    const origExt = EXTRACTION_LABELS[page.extraction_method_original] || "—";
    const modExt = EXTRACTION_LABELS[page.extraction_method_modified] || "—";
    metaStrip.appendChild(el("span", "page-summary-metric", "Trích xuất: Gốc " + origExt + " · Trả về " + modExt));

    const tokens = Array.isArray(page.inline_tokens) ? page.inline_tokens : [];
    if (tokens.length === 0) {
      updateHunkNav(0, -1);
      const box = el("div", "empty-box " + (page.exact_match ? "empty-box-safe" : ""));
      box.appendChild(
        el("h3", null, page.exact_match ? "Trang này khớp văn bản 100%" : "Trang không có nội dung văn bản trích xuất")
      );
      box.appendChild(
        el(
          "p",
          null,
          page.exact_match
            ? "Không có sai khác ký tự nào ở trang này. Bạn có thể chuyển sang tab Đối chiếu trực quan để kiểm tra chữ ký hoặc con dấu."
            : "Trang PDF này trống hoặc chỉ chứa hình ảnh."
        )
      );
      viewer.appendChild(box);
      return;
    }

    const { mapped, totalHunks } = assignHunkIndices(tokens);
    state.charDiff.hunkCount = totalHunks;
    if (totalHunks === 0) {
      state.charDiff.activeHunk = -1;
    } else if (state.charDiff.activeHunk >= totalHunks) {
      state.charDiff.activeHunk = 0;
    }
    updateHunkNav(totalHunks, state.charDiff.activeHunk);

    if (state.charDiff.mode === "inline") {
      const col = el("div", "diff-column");
      const header = el("div", "diff-column-header");
      header.appendChild(el("span", null, "So sánh gộp dòng — " + formatPagePair(page.page_original, page.page_modified)));
      header.appendChild(el("span", "tabular-nums", totalHunks + " cụm khác biệt"));
      const body = el("div", "diff-column-body");
      mapped.forEach(function (item) {
        appendDiffTokenNode(body, item.token, item.hunk);
      });
      col.appendChild(header);
      col.appendChild(body);
      viewer.appendChild(col);
    } else {
      const grid = el("div", "side-by-side-grid");

      const leftCol = el("div", "diff-column");
      const leftHead = el("div", "diff-column-header");
      let leftTitle = "Bản PDF Gốc (Không có trang này)";
      if (isDocxTextOnlyReport()) {
        leftTitle =
          "Bản Word Gốc (.docx) · Khớp đoạn trang " +
          (page.page_modified !== null && page.page_modified !== undefined ? page.page_modified : "—");
      } else if (isDocxHybridReport()) {
        leftTitle =
          page.page_original !== null && page.page_original !== undefined
            ? "Word gốc (dựng PDF) · Trang " + page.page_original
            : "Word gốc (Không có trang này)";
      } else if (page.page_original !== null && page.page_original !== undefined) {
        leftTitle = "Bản PDF Gốc · Trang " + page.page_original;
      }
      leftHead.appendChild(el("span", null, leftTitle));
      leftHead.appendChild(el("span", "badge risk-critical", "Xoá: -" + Number(page.deleted_chars || 0)));
      const leftBody = el("div", "diff-column-body");

      const rightCol = el("div", "diff-column");
      const rightHead = el("div", "diff-column-header");
      rightHead.appendChild(
        el(
          "span",
          null,
          page.page_modified !== null && page.page_modified !== undefined
            ? "Bản PDF Trả về · Trang " + page.page_modified
            : "Bản PDF Trả về (Trang đã bị xoá)"
        )
      );
      rightHead.appendChild(el("span", "badge status-matched", "Thêm: +" + Number(page.inserted_chars || 0)));
      const rightBody = el("div", "diff-column-body");

      mapped.forEach(function (item) {
        const tok = item.token;
        if (tok.op === "equal") {
          leftBody.appendChild(document.createTextNode(tok.text));
          rightBody.appendChild(document.createTextNode(tok.text));
        } else if (tok.op === "delete") {
          appendDiffTokenNode(leftBody, tok, item.hunk);
        } else if (tok.op === "insert") {
          appendDiffTokenNode(rightBody, tok, item.hunk);
        }
      });

      leftCol.appendChild(leftHead);
      leftCol.appendChild(leftBody);
      rightCol.appendChild(rightHead);
      rightCol.appendChild(rightBody);
      grid.appendChild(leftCol);
      grid.appendChild(rightCol);
      viewer.appendChild(grid);
    }

    if (state.charDiff.activeHunk >= 0) {
      highlightActiveHunk(Boolean(shouldScrollActiveHunk));
    }
  }

  function updateHunkNav(total, activeIdx) {
    const prevBtn = byId("btn-prev-hunk");
    const nextBtn = byId("btn-next-hunk");
    const counter = byId("hunk-counter");

    prevBtn.disabled = total === 0;
    nextBtn.disabled = total === 0;
    if (total === 0) {
      counter.textContent = "0 / 0";
    } else if (activeIdx < 0) {
      counter.textContent = "— / " + total;
    } else {
      counter.textContent = (activeIdx + 1) + " / " + total;
    }
  }

  function stepHunk(delta) {
    const total = state.charDiff.hunkCount;
    if (total === 0) {
      return;
    }
    if (state.charDiff.activeHunk < 0) {
      state.charDiff.activeHunk = delta > 0 ? 0 : total - 1;
    } else {
      state.charDiff.activeHunk = (state.charDiff.activeHunk + delta + total) % total;
    }
    updateHunkNav(total, state.charDiff.activeHunk);
    highlightActiveHunk(true);
  }

  function highlightActiveHunk(shouldScroll) {
    const viewer = byId("char-diff-viewer");
    const previous = viewer.querySelectorAll(".diff-hunk-active");
    previous.forEach(function (node) {
      node.classList.remove("diff-hunk-active");
    });
    if (state.charDiff.activeHunk < 0) {
      return;
    }
    const targets = viewer.querySelectorAll('[data-hunk-index="' + state.charDiff.activeHunk + '"]');
    targets.forEach(function (node) {
      node.classList.add("diff-hunk-active");
    });
    if (shouldScroll && targets.length > 0 && typeof targets[0].scrollIntoView === "function") {
      targets[0].scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  /* ---------------- Tab 3: Visual Page Diff ---------------- */
  function renderVisualTab() {
    const pageDiffs = getVisualSlots();
    const chipsContainer = byId("visual-page-chips");
    const statusStrip = byId("visual-page-status");
    const stage = byId("visual-stage");
    const loadBtn = byId("btn-load-visual-page");
    const legend = byId("visual-legend");
    const docxNote = byId("visual-docx-note");
    const layoutGroup = byId("visual-layout-group");
    const previewOnlyMode = isDocxTextOnlyReport();
    const hybridMode = isDocxHybridReport();

    chipsContainer.replaceChildren();
    statusStrip.replaceChildren();
    stage.replaceChildren();

    legend.classList.toggle("hidden", previewOnlyMode);
    docxNote.classList.toggle("hidden", !previewOnlyMode);
    layoutGroup.classList.toggle("hidden", previewOnlyMode);

    byId("btn-visual-layout-tri").classList.toggle("is-active", state.visual.layout === "tri");
    byId("btn-visual-layout-tri").setAttribute("aria-pressed", state.visual.layout === "tri" ? "true" : "false");
    byId("btn-visual-layout-overlay").classList.toggle("is-active", state.visual.layout === "overlay");
    byId("btn-visual-layout-overlay").setAttribute("aria-pressed", state.visual.layout === "overlay" ? "true" : "false");

    if (pageDiffs.length === 0) {
      loadBtn.disabled = true;
      stage.appendChild(el("div", "empty-box", "Không có trang PDF để đối chiếu trực quan."));
      return;
    }

    const safeSlot = Math.max(0, Math.min(state.visual.slotIndex, pageDiffs.length - 1));
    state.visual.slotIndex = safeSlot;
    byId("select-visual-page").value = String(safeSlot);

    pageDiffs.forEach(function (pd, idx) {
      const vp = state.visualMap.get(visualKey(pd.page_original, pd.page_modified));
      const hasDiff = previewOnlyMode
        ? pd.status !== "matched"
        : hasVisualDifference(vp) || (vp && vp.size_mismatch) || pd.status !== "matched";
      const chipLabel = previewOnlyMode
        ? "Tr. " + (pd.page_modified ?? idx + 1)
        : pd.page_original !== null && pd.page_modified !== null && pd.page_original === pd.page_modified
          ? "Tr. " + pd.page_original
          : "G" + (pd.page_original ?? "—") + "/T" + (pd.page_modified ?? "—");
      const chip = el("button", "page-chip" + (hasDiff ? " has-diff" : "") + (idx === safeSlot ? " is-active" : ""), chipLabel);
      chip.type = "button";
      chip.setAttribute("aria-pressed", idx === safeSlot ? "true" : "false");
      if (hasDiff) {
        chip.setAttribute("aria-label", chipLabel + " · Có thay đổi");
      }
      chip.addEventListener("click", function () {
        state.visual.slotIndex = idx;
        state.visual.errorMessage = null;
        renderVisualTab();
      });
      chipsContainer.appendChild(chip);
    });

    const page = pageDiffs[safeSlot];
    const key = visualKey(page.page_original, page.page_modified);
    const visual = state.visualMap.get(key) || null;
    const isLoadingThis = state.visualRequests.has(key);

    loadBtn.disabled = isLoadingThis;
    if (previewOnlyMode) {
      loadBtn.textContent = isLoadingThis
        ? "Đang tải ảnh xem trước..."
        : visual && visual.modified_png_b64
          ? "Tải lại ảnh xem trước ở DPI đã chọn"
          : "Tải ảnh xem trước trang này";
    } else {
      loadBtn.textContent = isLoadingThis
        ? "Đang dựng ảnh..."
        : visual && visual.diff_png_b64
          ? "Tải lại ảnh ở DPI đã chọn"
          : "Tải ảnh trang này";
    }

    statusStrip.appendChild(el("span", "badge status-" + (page.status || "matched"), formatPagePair(page.page_original, page.page_modified)));
    if (previewOnlyMode) {
      statusStrip.appendChild(el("span", "badge risk-low", "Xem trước PDF trả về (không có Overlay pixel)"));
      if (visual) {
        if (visual.requested_dpi) {
          statusStrip.appendChild(el("span", "page-summary-metric tabular-nums", "DPI yêu cầu: " + visual.requested_dpi));
        }
        if (visual.width && visual.height) {
          statusStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Kích thước: " + visual.width + " × " + visual.height + " px"));
        }
      } else {
        statusStrip.appendChild(el("span", "page-summary-metric", "Chưa tải ảnh xem trước cho trang này."));
      }
    } else if (visual) {
      const hasVisualDiff = hasVisualDifference(visual);
      let visualLabel = "Chưa ghi nhận khác biệt hình ảnh";
      if (visual.pixel_exact_match === false) {
        visualLabel = "Có sai khác pixel RGB";
      } else if (hasVisualDiff) {
        visualLabel = "Có khác biệt hình ảnh";
      } else if (visual.pixel_exact_match === true) {
        visualLabel = "Khớp hình ảnh";
      }
      statusStrip.appendChild(
        el("span", "badge " + (hasVisualDiff ? "risk-medium" : "status-matched"), visualLabel)
      );
      statusStrip.appendChild(
        el("span", "page-summary-metric tabular-nums", "Pixel khác biệt theo thang xám: " + Number(visual.diff_pixel_ratio || 0).toFixed(3) + "%")
      );
      if (visual.requested_dpi) {
        statusStrip.appendChild(el("span", "page-summary-metric tabular-nums", "DPI yêu cầu: " + visual.requested_dpi));
      }
      if (visual.width && visual.height) {
        statusStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Kích thước: " + visual.width + " × " + visual.height + " px"));
      }
      if (Array.isArray(visual.diff_boxes) && visual.diff_boxes.length > 0) {
        statusStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Số vùng biến đổi: " + visual.diff_boxes.length));
      }
      if (visual.size_mismatch) {
        statusStrip.appendChild(el("span", "badge risk-high", "Khác kích thước trang"));
      }
    } else {
      statusStrip.appendChild(el("span", "page-summary-metric", "Chưa tải ảnh trực quan cho trang này."));
    }

    if (state.visual.errorMessage) {
      const errBox = el("div", "warning-banner", state.visual.errorMessage);
      stage.appendChild(errBox);
    }

    if (isLoadingThis) {
      const loadingBox = el("div", "visual-placeholder");
      loadingBox.appendChild(el("div", "spinner"));
      loadingBox.appendChild(
        el("h3", null, previewOnlyMode ? "Đang dựng ảnh xem trước PDF trả về..." : "Đang dựng ảnh đối chiếu trực quan...")
      );
      loadingBox.appendChild(
        el(
          "p",
          null,
          previewOnlyMode
            ? "Hệ thống đang render ảnh sạch cho trang PDF trả về đã chọn."
            : "Hệ thống đang render pixel và tạo lớp phủ highlight cho trang đã chọn."
        )
      );
      stage.appendChild(loadingBox);
      return;
    }

    const origSrc = visual ? buildPngDataUrl(visual.original_png_b64) : null;
    const modSrc = visual ? buildPngDataUrl(visual.modified_png_b64) : null;
    const diffSrc = visual ? buildPngDataUrl(visual.diff_png_b64) : null;

    if (previewOnlyMode) {
      if (!modSrc) {
        const placeholder = el("div", "visual-placeholder");
        placeholder.appendChild(el("h3", null, "Xem trước trang PDF trả về theo yêu cầu"));
        placeholder.appendChild(
          el(
            "p",
            null,
            "Chọn nút bên dưới để tải ảnh xem trước sắc nét của trang PDF trả về nhằm kiểm tra chữ ký và con dấu."
          )
        );
        const triggerBtn = el("button", "btn btn-primary", "Tải ảnh xem trước trang PDF này");
        triggerBtn.type = "button";
        triggerBtn.addEventListener("click", function () {
          loadVisualPageOnDemand(page);
        });
        placeholder.appendChild(triggerBtn);
        stage.appendChild(placeholder);
        return;
      }

      const singleGrid = el("div", "visual-grid visual-grid-single");
      const previewTitle = "Xem trước Bản PDF Trả về — Trang " + (page.page_modified ?? "—");
      singleGrid.appendChild(
        buildVisualCard(previewTitle, modSrc, "Ảnh xem trước " + formatPagePair(page.page_original, page.page_modified))
      );
      stage.appendChild(singleGrid);
      return;
    }

    if (!origSrc && !modSrc && !diffSrc) {
      const placeholder = el("div", "visual-placeholder");
      placeholder.appendChild(el("h3", null, "Ảnh xem trước tải theo yêu cầu"));
      placeholder.appendChild(
        el(
          "p",
          null,
          visual
            ? "Trang này đã có kết quả đối chiếu hình ảnh. Chọn nút bên dưới để dựng ảnh xem trước."
            : "Chọn nút bên dưới để dựng ảnh đối chiếu cho trang này."
        )
      );
      const triggerBtn = el("button", "btn btn-primary", "Tải đối chiếu trực quan trang này");
      triggerBtn.type = "button";
      triggerBtn.addEventListener("click", function () {
        loadVisualPageOnDemand(page);
      });
      placeholder.appendChild(triggerBtn);
      stage.appendChild(placeholder);
      return;
    }

    const isOverlayOnly = state.visual.layout === "overlay";
    const grid = el("div", isOverlayOnly ? "visual-grid visual-grid-single" : "visual-grid");
    const origPaneTitle = hybridMode ? "Word gốc (dựng PDF)" : "Bản PDF Gốc";

    if (isOverlayOnly) {
      if (diffSrc) {
        grid.appendChild(buildVisualCard("Ảnh Overlay khác biệt (Đỏ · Xanh · Vàng)", diffSrc, "Ảnh Overlay khác biệt " + formatPagePair(page.page_original, page.page_modified)));
      }
    } else {
      if (origSrc) {
        grid.appendChild(buildVisualCard(origPaneTitle, origSrc, "Ảnh trang " + origPaneTitle + " " + formatPagePair(page.page_original, page.page_modified)));
      }
      if (modSrc) {
        grid.appendChild(buildVisualCard("Bản PDF Trả về", modSrc, "Ảnh trang Bản PDF Trả về " + formatPagePair(page.page_original, page.page_modified)));
      }
      if (diffSrc) {
        grid.appendChild(buildVisualCard("Overlay khác biệt", diffSrc, "Ảnh Overlay khác biệt " + formatPagePair(page.page_original, page.page_modified)));
      }
    }

    stage.appendChild(grid);
  }

  function buildVisualCard(title, dataUrl, altText) {
    const card = el("article", "visual-card");
    const header = el("div", "visual-card-header");
    header.appendChild(el("span", null, title));
    header.appendChild(el("span", "code-pill", "Bấm để phóng to"));

    const btn = el("button", "visual-img-btn");
    btn.type = "button";
    btn.setAttribute("aria-label", "Phóng to " + title);

    const img = document.createElement("img");
    img.className = "visual-img";
    img.src = dataUrl;
    img.alt = altText;
    btn.appendChild(img);

    btn.addEventListener("click", function () {
      openImageModal(title, dataUrl, altText);
    });

    card.appendChild(header);
    card.appendChild(btn);
    return card;
  }

  /* ---------------- Lightbox Modal ---------------- */
  function openImageModal(title, dataUrl, altText) {
    state.lastFocusedBeforeModal = document.activeElement;
    const modal = byId("image-modal");
    byId("image-modal-title").textContent = title;
    const img = byId("image-modal-img");
    img.src = dataUrl;
    img.alt = altText;
    modal.classList.remove("hidden");
    byId("btn-close-modal").focus();
  }

  function closeImageModal() {
    const modal = byId("image-modal");
    if (modal.classList.contains("hidden")) {
      return;
    }
    modal.classList.add("hidden");
    byId("image-modal-img").removeAttribute("src");
    if (state.lastFocusedBeforeModal && typeof state.lastFocusedBeforeModal.focus === "function") {
      state.lastFocusedBeforeModal.focus();
    }
  }

  /* ---------------- Tab 4: Hidden Text & Unicode Anomalies ---------------- */
  function renderAnomaliesTab() {
    const container = byId("anomalies-container");
    const summaryEl = byId("anomalies-filter-summary");
    container.replaceChildren();

    const allAnomalies = Array.isArray(state.report.anomalies) ? state.report.anomalies : [];
    const meta = (state.report && state.report.metadata) || {};
    if (allAnomalies.length === 0) {
      summaryEl.textContent = "0 bất thường được phát hiện.";
      const box = el("div", "empty-box empty-box-safe");
      box.appendChild(el("h3", null, "Không phát hiện chữ ẩn hay bất thường Unicode"));
      box.appendChild(
        el(
          "p",
          null,
          "Cả 2 bản hợp đồng đều không có chữ trắng ngụy trang, cỡ chữ siêu nhỏ, văn bản ngoài lề, chữ ẩn Word, Track Changes, Comment ẩn, ký tự vô hình Zero-Width, Bidi hay ký tự đồng hình giả mạo."
        )
      );
      container.appendChild(box);
      return;
    }

    const sideFilter = state.anomalyFilters.side;
    const typeFilter = state.anomalyFilters.type;
    const filtered = allAnomalies.filter(function (anom) {
      if (sideFilter !== "all" && anom.document_side !== sideFilter) {
        return false;
      }
      if (typeFilter !== "all" && anom.anomaly_type !== typeFilter) {
        return false;
      }
      return true;
    });

    summaryEl.textContent = "Đang hiển thị " + filtered.length + " / " + allAnomalies.length + " cảnh báo.";

    if (filtered.length === 0) {
      const box = el("div", "empty-box");
      box.appendChild(el("h3", null, "Không có cảnh báo khớp bộ lọc"));
      box.appendChild(el("p", null, "Hãy chọn lại bộ lọc tài liệu hoặc loại bất thường."));
      container.appendChild(box);
      return;
    }

    const wrap = el("div", "table-wrap");
    const table = el("table", "data-table");
    const thead = document.createElement("thead");
    const headRow = document.createElement("tr");
    ["Mức độ", "Tài liệu & Trang", "Loại bất thường", "Mô tả chi tiết", "Đoạn trích & Mã Unicode"].forEach(function (label) {
      headRow.appendChild(el("th", null, label));
    });
    thead.appendChild(headRow);
    table.appendChild(thead);

    const tbody = document.createElement("tbody");
    filtered.forEach(function (anom) {
      const row = document.createElement("tr");
      const riskLevel = RISK_LABELS[anom.risk_level] ? anom.risk_level : "medium";

      const tdRisk = document.createElement("td");
      tdRisk.appendChild(el("span", "badge risk-" + riskLevel, RISK_LABELS[riskLevel]));
      row.appendChild(tdRisk);

      const tdLoc = document.createElement("td");
      tdLoc.appendChild(el("div", null, getSideDisplayLabel(anom.document_side, meta)));
      const locText =
        anom.document_side === "original" && meta.comparison_mode === "docx_vs_pdf"
          ? "XML Word (mục " + anom.page_num + ") · " + anom.id
          : "Trang " + anom.page_num + " · " + anom.id;
      tdLoc.appendChild(el("div", "change-id", locText));
      row.appendChild(tdLoc);

      const tdType = document.createElement("td");
      tdType.appendChild(el("strong", null, ANOMALY_TYPE_LABELS[anom.anomaly_type] || anom.anomaly_type));
      row.appendChild(tdType);

      const tdDesc = document.createElement("td");
      tdDesc.textContent = anom.description || "—";
      row.appendChild(tdDesc);

      const tdSnippet = document.createElement("td");
      if (anom.snippet) {
        tdSnippet.appendChild(el("code", "snippet-code", anom.snippet));
      }
      if (Array.isArray(anom.codepoints) && anom.codepoints.length > 0) {
        const cpRow = el("div", "risk-codes-row");
        anom.codepoints.forEach(function (cp) {
          cpRow.appendChild(el("span", "code-pill", cp));
        });
        tdSnippet.appendChild(cpRow);
      }
      if (Array.isArray(anom.bbox) && anom.bbox.length === 4) {
        const bboxText =
          "Vị trí (pt): [" +
          anom.bbox
            .map(function (v) {
              return Number(v).toFixed(1);
            })
            .join(", ") +
          "]";
        tdSnippet.appendChild(el("div", "change-id", bboxText));
      }
      row.appendChild(tdSnippet);

      tbody.appendChild(row);
    });

    table.appendChild(tbody);
    wrap.appendChild(table);
    container.appendChild(wrap);
  }

  /* ---------------- Event Wiring ---------------- */
  function bindEvents() {
    setupDropzone("original");
    setupDropzone("modified");
    setupTabs();

    byId("btn-swap").addEventListener("click", swapFiles);
    byId("btn-reset").addEventListener("click", resetAll);
    byId("compare-form").addEventListener("submit", runCompare);
    byId("select-docx-mode").addEventListener("change", function () {
      updateDocxModeUI();
      updateSubmitState();
    });

    byId("btn-cancel-compare").addEventListener("click", function () {
      if (state.compareAbortController) {
        state.compareAbortController.abort();
      }
    });

    byId("btn-retry").addEventListener("click", function () {
      runCompare(null);
    });

    byId("btn-dismiss-error").addEventListener("click", function () {
      setViewState(state.report ? "success" : "empty");
    });

    byId("btn-download-html").addEventListener("click", downloadHtmlReport);
    byId("btn-download-json").addEventListener("click", downloadJsonReport);

    byId("btn-jump-anomalies").addEventListener("click", function () {
      activateTab("tab-anomalies");
      byId("tab-anomalies").scrollIntoView({ behavior: "smooth", block: "nearest" });
    });

    document.querySelectorAll("[data-jump-risk]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const level = btn.getAttribute("data-jump-risk");
        state.changeFilters.risk = level || "all";
        syncRiskFilterChipUI();
        activateTab("tab-changes");
        renderChangesTab();
        byId("tab-changes").scrollIntoView({ behavior: "smooth", block: "nearest" });
      });
    });

    document.querySelectorAll("[data-risk-filter]").forEach(function (chip) {
      chip.addEventListener("click", function () {
        state.changeFilters.risk = chip.getAttribute("data-risk-filter") || "all";
        syncRiskFilterChipUI();
        renderChangesTab();
      });
    });

    byId("filter-change-page").addEventListener("change", function (event) {
      state.changeFilters.page = event.target.value;
      renderChangesTab();
    });

    byId("filter-change-search").addEventListener("input", function (event) {
      state.changeFilters.search = event.target.value;
      renderChangesTab();
    });

    byId("btn-clear-filters").addEventListener("click", function () {
      state.changeFilters = { risk: "all", page: "all", search: "" };
      byId("filter-change-page").value = "all";
      byId("filter-change-search").value = "";
      syncRiskFilterChipUI();
      renderChangesTab();
    });

    byId("select-diff-page").addEventListener("change", function (event) {
      state.charDiff.slotIndex = Number(event.target.value) || 0;
      state.charDiff.activeHunk = -1;
      renderCharDiffTab();
    });

    byId("btn-mode-side").addEventListener("click", function () {
      state.charDiff.mode = "side";
      renderCharDiffTab();
    });

    byId("btn-mode-inline").addEventListener("click", function () {
      state.charDiff.mode = "inline";
      renderCharDiffTab();
    });

    byId("btn-prev-hunk").addEventListener("click", function () {
      stepHunk(-1);
    });

    byId("btn-next-hunk").addEventListener("click", function () {
      stepHunk(1);
    });

    byId("select-visual-page").addEventListener("change", function (event) {
      state.visual.slotIndex = Number(event.target.value) || 0;
      state.visual.errorMessage = null;
      renderVisualTab();
    });

    byId("btn-visual-layout-tri").addEventListener("click", function () {
      state.visual.layout = "tri";
      renderVisualTab();
    });

    byId("btn-visual-layout-overlay").addEventListener("click", function () {
      state.visual.layout = "overlay";
      renderVisualTab();
    });

    byId("btn-load-visual-page").addEventListener("click", function () {
      const visualSlots = getVisualSlots();
      const page = visualSlots[state.visual.slotIndex];
      if (page) {
        loadVisualPageOnDemand(page);
      }
    });

    byId("filter-anomaly-side").addEventListener("change", function (event) {
      state.anomalyFilters.side = event.target.value;
      renderAnomaliesTab();
    });

    byId("filter-anomaly-type").addEventListener("change", function (event) {
      state.anomalyFilters.type = event.target.value;
      renderAnomaliesTab();
    });

    byId("btn-close-modal").addEventListener("click", closeImageModal);
    byId("image-modal-backdrop").addEventListener("click", closeImageModal);
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        closeImageModal();
      }
    });
  }

  function init() {
    bindEvents();
    updateDocxModeUI();
    updateSubmitState();
    setViewState("empty");
    checkServerHealth();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
