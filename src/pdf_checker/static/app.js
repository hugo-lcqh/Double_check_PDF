"use strict";

(function () {
  const MAX_CLIENT_FILE_BYTES = 50 * 1024 * 1024;
  const CHANGES_BATCH_SIZE = 50;
  const TWO_TIER_MAX_LEN = 200;
  const WORD_NUM_CHAR_RE = /[0-9A-Za-z\u00C0-\u024F\u1E00-\u1EFF.,/%-]/;
  const WORD_NUM_CORE_RE = /[0-9A-Za-z\u00C0-\u024F\u1E00-\u1EFF]/;
  const INVISIBLE_CODEPOINT_RE = /[\u200B-\u200F\u202A-\u202E\u2060\u2066-\u2069\uFEFF\u00AD]/;
  const INVISIBLE_CODEPOINT_GLOBAL_RE = new RegExp(INVISIBLE_CODEPOINT_RE.source, "g");
  const INVISIBLE_OR_WS_ONLY_RE = /^[\s\u00A0\u200B-\u200F\u202A-\u202E\u2060\u2066-\u2069\uFEFF\u00AD]+$/;
  const VISUAL_ZOOM_LEVELS = ["75", "100", "125", "150", "200"];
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
    signature_added: "Có chữ ký số được thêm vào",
    insert: "Thêm nội dung",
    delete: "Xoá nội dung",
    replace: "Thay đổi nội dung",
    page_added: "Thêm trang mới",
    page_removed: "Xoá trang",
    moved: "Đoạn di chuyển",
  };

  const CHANGE_TYPE_SHORT_LABELS = {
    signature_added: "Chữ ký số",
    insert: "+ Thêm",
    delete: "- Xoá",
    replace: "Sửa",
    page_added: "+ Trang",
    page_removed: "- Trang",
    moved: "Di chuyển",
  };

  const RISK_CHIP_BASE_LABELS = {
    important: "Cần rà soát",
    all: "Tất cả",
    critical: "Nghiêm trọng",
    high: "Cao",
    medium: "Trung bình",
    low: "Thấp",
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
    amount_words_mismatch: "Số tiền bằng số và bằng chữ không khớp",
  };

  const RISK_CODE_LABELS = {
    DIGITAL_SIGNATURE_ADDED: "Có chữ ký số được thêm vào",
    PAGE_ADDED: "Thêm trang",
    PAGE_REMOVED: "Xoá trang",
    FORMATTING_OR_WHITESPACE: "Đổi định dạng hoặc khoảng trắng",
    PARTY_ROLE_SWAP: "Đổi vai trò các bên",
    NEGATION_FLIP: "Đảo nghĩa phủ định",
    PARTY_OR_BANK_CHANGED: "Đổi bên/ngân hàng/MST",
    FINANCIAL_OR_PERCENT_CHANGED: "Đổi số tiền hoặc tỷ lệ",
    NUMBER_OR_DATE_CHANGED: "Đổi số hoặc ngày",
    LEGAL_CLAUSE_MODIFIED: "Sửa điều khoản pháp lý",
    SUBSTANTIAL_CLAUSE_CHANGE: "Sửa điều khoản lớn",
    TEXT_CONTENT_CHANGED: "Đổi nội dung văn bản",
  };

  const PAGE_KIND_LABELS = {
    digital_signature: "Trang ký số",
    appendix: "Phụ lục",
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
    INVALID_PAGE_NUMBER: "Số trang yêu cầu hiển thị ảnh không hợp lệ.",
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
    reportItems: null,
    summaryRendered: false,
    visualFindings: null,
    visualMap: new Map(),
    visualRequests: new Map(),
    comparisonRunId: 0,
    activeTab: "tab-changes",
    uploadCollapsed: false,
    advancedOptionsOpen: false,
    techDetailsExpanded: false,
    reviewedIds: new Set(),
    changeFilters: {
      risk: "all",
      page: "all",
      search: "",
      onlyUnreviewed: false,
    },
    changeDetail: {
      selectedId: null,
      viewMode: "split",
      expandedIds: new Set(),
      mobileView: "list",
      currentFiltered: [],
    },
    changesPagination: {
      limit: CHANGES_BATCH_SIZE,
      filterKey: "",
    },
    visual: {
      slotIndex: 0,
      layout: "overlay",
      zoomMode: "fit",
      curtainPos: 50,
      selectedBoxIdx: null,
      errorMessage: null,
    },
    anomalyFilters: {
      side: "all",
      type: "all",
    },
    anomalyDetail: {
      selectedId: null,
      mobileView: "list",
      currentFiltered: [],
    },
    compareAbortController: null,
    htmlExportAbortController: null,
    loadingTimerId: null,
    lastFocusedBeforeModal: null,
    modalBboxSvg: null,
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

  function formatPercentVi(val) {
    const num = Number(val);
    if (!Number.isFinite(num)) {
      return "0,0%";
    }
    if (num >= 100) {
      return "100%";
    }
    if (num >= 99.95) {
      return "99,9%";
    }
    return num.toFixed(1).replace(".", ",") + "%";
  }

  function formatShortDateTime(isoString) {
    if (!isoString) {
      return "";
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
      });
    } catch (_err) {
      return String(isoString);
    }
  }

  function computeRiskDistPcts(counts) {
    const keys = ["critical", "high", "medium", "low"];
    const total = keys.reduce(function (acc, key) {
      return acc + Math.max(0, Number(counts[key] || 0));
    }, 0);
    const result = { critical: 0, high: 0, medium: 0, low: 0 };
    if (total <= 0) {
      return result;
    }
    const nonZeroKeys = keys.filter(function (key) {
      return Number(counts[key] || 0) > 0;
    });
    const raw = {};
    let sum = 0;
    nonZeroKeys.forEach(function (key) {
      raw[key] = (Number(counts[key]) / total) * 100;
      result[key] = Math.max(1, Math.floor(raw[key]));
      sum += result[key];
    });
    if (sum < 100) {
      const sortedByRemainder = nonZeroKeys.slice().sort(function (a, b) {
        return (raw[b] - Math.floor(raw[b])) - (raw[a] - Math.floor(raw[a]));
      });
      let remaining = 100 - sum;
      let idx = 0;
      while (remaining > 0 && sortedByRemainder.length > 0) {
        const key = sortedByRemainder[idx % sortedByRemainder.length];
        result[key] += 1;
        remaining -= 1;
        idx += 1;
      }
    } else if (sum > 100) {
      const sortedBySize = nonZeroKeys.slice().sort(function (a, b) {
        return result[b] - result[a];
      });
      let excess = sum - 100;
      let idx = 0;
      while (excess > 0 && sortedBySize.length > 0) {
        const key = sortedBySize[idx % sortedBySize.length];
        if (result[key] > 1) {
          result[key] -= 1;
          excess -= 1;
        }
        idx += 1;
        if (idx > 200) {
          break;
        }
      }
    }
    return result;
  }

  function formatVerdictHeading(report) {
    const risk = state.reportItems.riskSummary;
    const critical = Number(risk.critical || 0);
    const high = Number(risk.high || 0);
    const totalChanges = Number(risk.total_changes || 0);
    const anomalyCount = Number(risk.anomaly_count || 0);
    const verdict = report && report.verdict;

    if (verdict === "SAFE_EXACT_MATCH") {
      return "Khớp hoàn toàn — không phát hiện thay đổi";
    }
    if (verdict === "HIGH_RISK_ALERT") {
      if (critical > 0) {
        return "Không khớp — có " + critical + " thay đổi nghiêm trọng";
      }
      if (high > 0) {
        return "Không khớp — có " + high + " thay đổi rủi ro cao";
      }
      if (anomalyCount > 0) {
        return "Cảnh báo rủi ro cao — có " + anomalyCount + " bất thường";
      }
    }
    if (verdict === "REVIEW_REQUIRED") {
      if (totalChanges > 0) {
        return "Cần rà soát — có " + totalChanges + " điểm khác biệt";
      }
      if (anomalyCount > 0) {
        return "Cần rà soát — có " + anomalyCount + " bất thường";
      }
      if (state.reportItems.whitespace.length > 0) {
        return "Cần rà soát — có khác biệt khoảng trắng theo chế độ Strict";
      }
    }
    return (report && report.verdict_label) || VERDICT_FALLBACK_LABELS[verdict] || "CẦN RÀ SOÁT";
  }

  function formatNumberVi(val) {
    const num = Number(val);
    if (!Number.isFinite(num)) {
      return "0";
    }
    try {
      return Math.round(num).toLocaleString("vi-VN");
    } catch (_err) {
      return String(Math.round(num));
    }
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

  function formatTimeOnly(isoString) {
    if (!isoString) {
      return "";
    }
    const parsed = new Date(isoString);
    if (Number.isNaN(parsed.getTime())) {
      return "";
    }
    try {
      return parsed.toLocaleTimeString("vi-VN", {
        hour: "2-digit",
        minute: "2-digit",
        second: "2-digit",
      });
    } catch (_err) {
      return "";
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
    const hasOrig = hasPageNumber(pageOrig);
    const hasMod = hasPageNumber(pageMod);
    if (isDocxTextOnlyReport() && !hasOrig && hasMod) {
      return "Trang PDF trả về " + pageMod;
    }
    if (hasOrig && hasMod) {
      if (pageOrig === pageMod) {
        return "Trang " + pageOrig;
      }
      return "Trang A" + pageOrig + " → B" + pageMod;
    }
    if (!hasOrig && hasMod) {
      return "Trang " + pageMod + " (chỉ ở B)";
    }
    if (hasOrig && !hasMod) {
      return "Trang " + pageOrig + " (chỉ ở A)";
    }
    return "Không xác định trang";
  }

  function formatVisualChipLabel(pd, idx, previewOnlyMode) {
    if (previewOnlyMode) {
      return "Trang " + (pd.page_modified ?? idx + 1);
    }
    const hasOrig = hasPageNumber(pd.page_original);
    const hasMod = hasPageNumber(pd.page_modified);
    if (hasOrig && hasMod) {
      if (pd.page_original === pd.page_modified) {
        return "Trang " + pd.page_original;
      }
      return "Trang A" + pd.page_original + " → B" + pd.page_modified;
    }
    if (!hasOrig && hasMod) {
      return "Trang " + pd.page_modified + " (chỉ ở B)";
    }
    if (hasOrig && !hasMod) {
      return "Trang " + pd.page_original + " (chỉ ở A)";
    }
    return "Trang " + (idx + 1);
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

  function setAdvancedOptionsOpen(open) {
    state.advancedOptionsOpen = Boolean(open);
    const panel = byId("advanced-options-panel");
    const btn = byId("btn-toggle-advanced");
    panel.classList.toggle("hidden", !state.advancedOptionsOpen);
    btn.classList.toggle("is-open", state.advancedOptionsOpen);
    btn.setAttribute("aria-expanded", state.advancedOptionsOpen ? "true" : "false");
  }

  function updateUploadReturnBar() {
    const showBack = Boolean(state.report) && !state.uploadCollapsed;
    const hasAnyFile = Boolean(state.files.original || state.files.modified);
    byId("btn-collapse-upload").classList.toggle("hidden", !showBack);
    byId("upload-return-bar").classList.toggle("hidden", !showBack && !hasAnyFile);
  }

  function updateScrollTopButton() {
    const btn = byId("btn-scroll-top");
    if (!btn) {
      return;
    }
    const scrolled = typeof window.scrollY === "number" && window.scrollY > 240;
    const show = Boolean(state.report) && state.uploadCollapsed && scrolled;
    btn.classList.toggle("hidden", !show);
  }

  function setUploadCollapsed(collapsed) {
    state.uploadCollapsed = Boolean(collapsed) && Boolean(state.report);
    if (document.body && document.body.classList) {
      document.body.classList.toggle("has-report", state.uploadCollapsed);
    }
    byId("upload-section").classList.toggle("is-collapsed", state.uploadCollapsed);
    byId("header-status-pills").classList.toggle("hidden", state.uploadCollapsed);
    byId("header-report-pair").classList.toggle("hidden", !state.uploadCollapsed);
    byId("header-report-actions").classList.toggle("hidden", !state.uploadCollapsed);
    updateUploadReturnBar();
    updateScrollTopButton();
  }

  function updateCollapsedUploadBar(meta) {
    const safeMeta = meta || {};
    const origName =
      safeMeta.original_filename ||
      (state.comparedFiles.original && state.comparedFiles.original.name) ||
      (state.files.original && state.files.original.name) ||
      "Bản Gốc";
    const modName =
      safeMeta.modified_filename ||
      (state.comparedFiles.modified && state.comparedFiles.modified.name) ||
      (state.files.modified && state.files.modified.name) ||
      "Bản Trả về";

    const origEl = byId("header-orig-name");
    origEl.textContent = origName;
    origEl.title = origName;

    const modEl = byId("header-mod-name");
    modEl.textContent = modName;
    modEl.title = modName;
  }

  function setTechDetailsExpanded(expanded) {
    state.techDetailsExpanded = Boolean(expanded);
    const drawer = byId("verdict-tech-details");
    const toggleBtn = byId("btn-toggle-checks-drawer");
    drawer.classList.toggle("hidden", !state.techDetailsExpanded);
    toggleBtn.setAttribute("aria-expanded", state.techDetailsExpanded ? "true" : "false");
    toggleBtn.textContent = state.techDetailsExpanded ? "Ẩn chi tiết kỹ thuật" : "Chi tiết kỹ thuật";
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

    if (view === "empty") {
      setUploadCollapsed(false);
    }
    updateScrollTopButton();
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

    setUploadCollapsed(false);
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
            label: "4. Dựng ảnh trang / xem trước PDF",
            text: "Đang tạo ảnh đối chiếu hoặc ảnh xem trước trang PDF trả về...",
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
            label: "4. Dựng ảnh trang để đối chiếu",
            text: "Đang dựng ảnh trang theo cấu hình để đối chiếu từng pixel...",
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
    const fallbackVersion = "0.4.0-beta.1";
    footerVersion.textContent = "Phiên bản v" + fallbackVersion;

    try {
      const response = await fetch("/api/health", {
        method: "GET",
        cache: "no-store",
      });
      if (!response.ok) {
        throw new Error("HTTP " + response.status);
      }
      const data = await response.json();
      const version = data && data.version ? String(data.version).replace(/b(\d+)$/, "-beta.$1") : fallbackVersion;
      footerVersion.textContent = "Phiên bản v" + version;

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
    const emptyBox = byId("dropzone-empty-" + side);
    const infoBox = byId("file-info-" + side);
    const nameEl = byId("file-name-" + side);
    const sizeEl = byId("file-size-" + side);
    const formatBadge = byId("file-format-" + side);
    const chipBadge = byId("file-chip-badge-" + side);
    const fileIsWord = side === "original" && isWordFile(file);

    if (file) {
      dropzone.classList.add("has-file");
      dropzone.classList.toggle("has-word-file", fileIsWord);
      emptyBox.classList.add("hidden");
      infoBox.classList.remove("hidden");
      nameEl.textContent = file.name;
      nameEl.title = file.name;
      sizeEl.textContent = formatBytes(file.size);

      if (side === "original") {
        formatBadge.textContent = fileIsWord ? "WORD (.DOCX)" : "PDF";
        chipBadge.textContent = fileIsWord ? "DOCX" : "PDF";
        chipBadge.className = "file-type-doc " + (fileIsWord ? "file-type-docx" : "file-type-pdf");
      } else {
        formatBadge.textContent = "Chỉ PDF";
        chipBadge.textContent = "PDF";
        chipBadge.className = "file-type-doc file-type-pdf";
      }
    } else {
      dropzone.classList.remove("has-file", "has-word-file");
      emptyBox.classList.remove("hidden");
      infoBox.classList.add("hidden");
      nameEl.textContent = "";
      sizeEl.textContent = "";
      byId("input-" + side).value = "";
      if (side === "original") {
        formatBadge.textContent = "Word (.docx) hoặc PDF";
        chipBadge.textContent = "PDF";
        chipBadge.className = "file-type-doc file-type-pdf";
      } else {
        formatBadge.textContent = "Chỉ PDF";
        chipBadge.textContent = "PDF";
        chipBadge.className = "file-type-doc file-type-pdf";
      }
    }
    updateDocxModeUI();
    updateSwapButtonState();
    updateSubmitState();
    updateUploadReturnBar();
  }

  function updateSwapButtonState() {
    const btnSwap = byId("btn-swap");
    const isBusy = state.compareAbortController !== null;
    const origIsWord = isWordFile(state.files.original);

    if (origIsWord) {
      btnSwap.disabled = true;
      btnSwap.title = "Không thể đổi chỗ khi Bản A là tệp Word (.docx) vì Bản B bắt buộc phải là tệp PDF.";
      btnSwap.setAttribute(
        "aria-label",
        "Đổi chỗ bị vô hiệu hóa vì Bản A đang là tệp Word (.docx) và Bản B chỉ chấp nhận tệp PDF"
      );
    } else {
      btnSwap.disabled = isBusy;
      btnSwap.title = "Đổi chỗ A ↔ B";
      btnSwap.setAttribute("aria-label", "Đổi chỗ bản A và bản B");
    }
  }

  function updateDocxModeUI() {
    const field = byId("field-docx-mode");
    const help = byId("docx-mode-help");
    const modeSelect = byId("select-docx-mode");
    const modePill = byId("upload-mode-pill");
    const modeDesc = byId("upload-mode-desc");
    const origNote = byId("dropzone-note-original");
    const origIsWord = isWordFile(state.files.original);
    field.classList.toggle("is-highlighted", origIsWord);

    if (!origIsWord) {
      modePill.textContent = "PDF ↔ PDF";
      modeDesc.textContent = "Tự nhận chế độ theo định dạng file. Cài đặt mặc định phù hợp với hầu hết hợp đồng.";
      help.textContent = "Áp dụng khi Bản A là tệp Word (.docx). Bỏ qua khi đối chiếu PDF ↔ PDF.";
      if (origNote) {
        origNote.textContent = "Bản PDF gốc sẽ được đối chiếu từng ký tự, chữ ẩn và hình ảnh từng trang.";
      }
      return;
    }

    modePill.textContent = "Word ↔ PDF";
    if (modeSelect.value === "text_only") {
      modeDesc.textContent = "Đang chọn đối chiếu văn bản thuần siêu nhanh + quét pháp y XML Word + xem trước PDF.";
      help.textContent =
        "Chế độ văn bản thuần: chạy nhanh hoàn toàn bằng Python, quét pháp y XML Word và hiển thị xem trước trang PDF trả về (không dựng ảnh Overlay pixel).";
      if (origNote) {
        origNote.textContent = "Bản Word sẽ được quét pháp y XML và đối chiếu văn bản với bản PDF trả về.";
      }
    } else if (state.health.docxConverterAvailable) {
      const engineLabel = getConverterEngineLabel(state.health.docxConverterEngine);
      modeDesc.textContent =
        "Tự nhận chế độ theo định dạng file. Sẽ chuyển Word → PDF bằng " + engineLabel + " để so 1:1.";
      help.textContent =
        "Đang chọn bản gốc Word (.docx): hệ thống sẽ dùng " +
        engineLabel +
        " cục bộ để chuyển sang PDF và đối chiếu ảnh 1:1 (tự động lùi về văn bản thuần nếu gặp lỗi).";
      if (origNote) {
        origNote.textContent = "Bản Word sẽ được tự chuyển sang PDF để so cả chữ lẫn hình ảnh từng trang.";
      }
    } else {
      modeDesc.textContent = "Chưa có MS Word / LibreOffice — hệ thống sẽ đối chiếu văn bản thuần + xem trước PDF.";
      help.textContent =
        "Đang chọn bản gốc Word (.docx): máy chưa có Microsoft Word hoặc LibreOffice nên chế độ Tự động sẽ đối chiếu văn bản thuần + xem trước PDF trả về.";
      if (origNote) {
        origNote.textContent = "Bản Word sẽ được quét pháp y XML và đối chiếu văn bản với bản PDF trả về.";
      }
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
          hint.textContent = "Sẵn sàng đối chiếu Word ↔ PDF (văn bản thuần). Thường mất vài giây.";
        } else if (state.health.docxConverterAvailable) {
          hint.textContent =
            "Thường mất 5–20 giây (chuyển Word → PDF bằng " +
            getConverterEngineLabel(state.health.docxConverterEngine) +
            ").";
        } else {
          hint.textContent = "Sẵn sàng đối chiếu Word ↔ PDF (văn bản thuần + xem trước PDF).";
        }
      } else {
        hint.textContent = "Thường mất 5–20 giây cho hợp đồng 10 trang.";
      }
    } else if (state.files.original) {
      hint.textContent = "Thêm bản B để bắt đầu.";
    } else if (state.files.modified) {
      hint.textContent = "Thêm bản A để bắt đầu.";
    } else {
      hint.textContent = "Chọn bản A (.docx hoặc .pdf) và bản B (.pdf, tối đa 50 MB) để bắt đầu.";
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
    const pickBtn = byId("btn-pick-" + side);
    const clearBtn = byId("btn-clear-" + side);

    pickBtn.addEventListener("click", function (event) {
      event.stopPropagation();
      input.click();
    });

    dropzone.addEventListener("click", function (event) {
      if (
        event.target === input ||
        event.target === clearBtn ||
        clearBtn.contains(event.target) ||
        event.target === pickBtn ||
        pickBtn.contains(event.target)
      ) {
        return;
      }
      if (!state.files[side]) {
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
    clearSummary();
    return state.comparisonRunId;
  }

  function invalidateSelectedPair() {
    beginComparisonRun();
    stopLoadingTicker();
    state.comparedFiles.original = null;
    state.comparedFiles.modified = null;
    state.report = null;
    state.reportItems = null;
    state.visualFindings = null;
    state.visualMap.clear();
    state.visual.errorMessage = null;
    state.reviewedIds.clear();
    state.changeDetail = {
      selectedId: null,
      viewMode: "split",
      expandedIds: new Set(),
      mobileView: "list",
      currentFiltered: [],
    };
    state.lastFocusedBeforeModal = null;
    closeImageModal();
    setTechDetailsExpanded(false);
    setViewState("empty");
    setUploadCollapsed(false);
    updateSubmitState();
  }

  function resetAll() {
    invalidateSelectedPair();
    state.files.original = null;
    state.files.modified = null;
    state.changeFilters = { risk: "all", page: "all", search: "", onlyUnreviewed: false };
    state.changesPagination = { limit: CHANGES_BATCH_SIZE, filterKey: "" };
    state.anomalyFilters = { side: "all", type: "all" };
    state.visual = {
      slotIndex: 0,
      layout: "overlay",
      zoomMode: "fit",
      curtainPos: 50,
      selectedBoxIdx: null,
      errorMessage: null,
    };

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
      setUploadCollapsed(true);
      byId("report-workspace").scrollIntoView({ behavior: "smooth", block: "start" });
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
          "Không thể tải ảnh trang: " + (err && err.message ? err.message : "Lỗi kết nối");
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
    state.reportItems = projectReportItems(report);
    state.visualFindings = indexVisualFindings(report, state.reportItems);
    state.visualMap.clear();
    const visuals = Array.isArray(report.visual_pages) ? report.visual_pages : [];
    visuals.forEach(function (vp) {
      state.visualMap.set(visualKey(vp.page_original, vp.page_modified), vp);
    });

    state.reviewedIds.clear();
    state.changeDetail = {
      selectedId: null,
      viewMode: "split",
      expandedIds: new Set(),
      mobileView: "list",
      currentFiltered: [],
      evidence: null,
      whitespaceOpen: false,
    };
    state.changeFilters = {
      risk: getDefaultRiskFilter(state.reportItems.main),
      page: "all",
      search: "",
      onlyUnreviewed: false,
    };
    state.changesPagination = { limit: CHANGES_BATCH_SIZE, filterKey: "" };
    state.anomalyFilters = { side: "all", type: "all" };
    state.anomalyDetail = {
      selectedId: null,
      mobileView: "list",
      currentFiltered: [],
    };
    byId("filter-change-search").value = "";
    byId("filter-anomaly-side").value = "all";
    byId("filter-anomaly-type").value = "all";

    const pageDiffs = Array.isArray(report.page_diffs) ? report.page_diffs : [];
    const firstChangedSlot = pageDiffs.findIndex(function (p) {
      return p.status !== "matched";
    });
    const initialSlot = firstChangedSlot >= 0 ? firstChangedSlot : 0;

    const visualSlots = getVisualSlots();
    visualSlots.forEach(getIndexedVisualFindings);
    const firstVisualDiffSlot = visualSlots.findIndex(function (p) {
      const vp = state.visualMap.get(visualKey(p.page_original, p.page_modified));
      return hasVisualDifference(vp) || Boolean(vp && (vp.size_mismatch || vp.diff_png_b64));
    });
    const firstPreviewSlot = isDocxTextOnlyReport()
      ? (function () {
          const withTextAndPreview = visualSlots.findIndex(function (p) {
            const vp = state.visualMap.get(visualKey(p.page_original, p.page_modified));
            return Boolean(vp && vp.modified_png_b64) && getChangesForVisualPage(p).length > 0;
          });
          if (withTextAndPreview >= 0) {
            return withTextAndPreview;
          }
          const withText = visualSlots.findIndex(function (p) {
            return getChangesForVisualPage(p).length > 0;
          });
          if (withText >= 0) {
            return withText;
          }
          return visualSlots.findIndex(function (p) {
            const vp = state.visualMap.get(visualKey(p.page_original, p.page_modified));
            return Boolean(vp && vp.modified_png_b64);
          });
        })()
      : -1;
    const initialVisualSlot =
      firstVisualDiffSlot >= 0
        ? firstVisualDiffSlot
        : firstPreviewSlot >= 0
          ? firstPreviewSlot
          : Math.min(initialSlot, Math.max(0, visualSlots.length - 1));
    state.visual = {
      slotIndex: initialVisualSlot,
      layout: "overlay",
      zoomMode: "fit",
      curtainPos: 50,
      selectedBoxIdx: null,
      errorMessage: null,
    };

    if (state.reportItems.main.length || state.reportItems.whitespace.length) {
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
    const previousVisual = state.visualMap.get(key);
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
    const summaryChanged = needsDowngrade || hasVisualDifference(previousVisual) !== hasVisualDiff ||
      (previousVisual?.size_mismatch === true) !== (visualResult.size_mismatch === true);
    if (summaryChanged) clearSummary();
    if (!needsDowngrade && !hasRgbDiff) {
      if (summaryChanged && state.activeTab === "tab-summary") renderSummary();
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
    renderKpis();
    const incomplete = renderComparisonChecks(meta);
    updateCollapsedUploadBar(meta);
    renderWarnings(meta, incomplete);
    if (state.activeTab === "tab-summary") renderSummary();
  }

  /* ---------------- Rendering: Verdict & KPIs ---------------- */
  function renderReport() {
    if (!state.report) {
      return;
    }
    const meta = state.report.metadata || {};
    renderVerdictAndMetadata(meta);
    const incomplete = renderComparisonChecks(meta);
    setTechDetailsExpanded(false);
    updateCollapsedUploadBar(meta);
    renderWarnings(meta, incomplete);
    renderKpis();
    updateTabBadges();
    populatePageSelectors();
    syncRiskFilterChipUI();
    renderChangesTab();
    renderVisualTab();
    renderAnomaliesTab();
  }

  function renderVerdictAndMetadata(meta) {
    const report = state.report;
    const banner = byId("verdict-banner");
    const verdictClass = VERDICT_CLASS_MAP[report.verdict] || "verdict-review";
    banner.className = "verdict-banner " + verdictClass + (state.activeTab !== "tab-changes" ? " is-compact" : "");

    byId("verdict-icon-danger").classList.toggle("hidden", report.verdict !== "HIGH_RISK_ALERT");
    byId("verdict-icon-safe").classList.toggle("hidden", report.verdict !== "SAFE_EXACT_MATCH");
    byId("verdict-icon-review").classList.toggle(
      "hidden",
      report.verdict === "HIGH_RISK_ALERT" || report.verdict === "SAFE_EXACT_MATCH"
    );

    const mode = meta.comparison_mode || "pdf_vs_pdf";
    const modeBadge = byId("verdict-mode-badge");
    let modeText = COMPARISON_MODE_LABELS[mode] || mode;
    if (mode === "docx_via_pdf" && meta.docx_converter_engine) {
      modeText = "Word → PDF (" + getConverterEngineLabel(meta.docx_converter_engine) + ")";
    }
    modeBadge.textContent = modeText;

    byId("verdict-label").textContent = formatVerdictHeading(report);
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
    let shortPageSummary = "";
    if (mode === "docx_vs_pdf") {
      pageSummary = "Luồng văn bản Word ↔ " + modPages + " trang PDF trả về";
      shortPageSummary = modPages + " trang PDF";
    } else {
      const origPrefix = mode === "docx_via_pdf" ? origPages + " trang Word→PDF" : origPages + " trang gốc";
      pageSummary = origPrefix + " ↔ " + modPages + " trang trả về";
      if (diffPages > 0) {
        pageSummary += " (+" + diffPages + " trang)";
      } else if (diffPages < 0) {
        pageSummary += " (" + diffPages + " trang)";
      }
      shortPageSummary = origPages === modPages ? modPages + " trang" : origPages + " ↔ " + modPages + " trang";
    }
    byId("meta-pages").textContent = pageSummary;

    const shortTime = formatShortDateTime(meta.compared_at);
    byId("verdict-meta-info").textContent = shortTime ? shortPageSummary + " · " + shortTime : shortPageSummary;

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
    modeInfoTitle.textContent = "";
    modeInfoBody.textContent = "";
    modeInfoBanner.classList.add("hidden");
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
    let details = byId("comparison-checks");
    if (!details) {
      details = el("dl", "meta-strip");
      details.id = "comparison-checks";
      details.setAttribute("aria-label", "Trạng thái kiểm tra");
      byId("verdict-tech-details").appendChild(details);
    }
    details.replaceChildren();
    for (const [label, value] of rows) {
      const cell = el("div", "meta-cell");
      cell.append(el("dt", null, label), el("dd", null, value));
      details.appendChild(cell);
    }

    return meta.incomplete === true || !visualComplete || !ocrComplete || !textComplete || !pageSizesChecked;
  }

  function cleanLinkTargetLabel(rawTarget) {
    const trimmed = String(rawTarget || "").trim().replace(/\.$/, "");
    return trimmed.replace(/^URI\s+/i, "").trim();
  }

  function localizeWarningMessage(rawMsg) {
    if (typeof rawMsg !== "string") {
      return String(rawMsg ?? "");
    }
    let text = rawMsg.trim();
    if (!text) {
      return "";
    }

    let sidePrefix = "";
    const leadingSide = /^\[(original|modified)\]\s*/i.exec(text);
    if (leadingSide) {
      sidePrefix = leadingSide[1].toLowerCase() === "original" ? "Bản A" : "Bản B";
      text = text.slice(leadingSide[0].length).trim();
    }

    // Replace any remaining embedded [original]/[modified] markers
    text = text
      .replace(/\[original\]\s*/gi, "Bản A · ")
      .replace(/\[modified\]\s*/gi, "Bản B · ");

    // Localize raw PDF link comparison warnings (e.g. "Liên kết PDF tại trang –/8, vị trí 1 (0 → 2 liên kết): ...")
    const linkMatch = /^Liên kết PDF tại trang\s+([^/,]+)\/([^,]+),\s*vị trí\s+(\d+)\s*\((\d+)\s*→\s*(\d+)\s*liên kết\):\s*(.+?)\.?$/.exec(text);
    if (linkMatch) {
      const aRaw = linkMatch[1].trim();
      const bRaw = linkMatch[2].trim();
      const pos = linkMatch[3];
      const cntA = Number(linkMatch[4]);
      const cntB = Number(linkMatch[5]);
      let detail = linkMatch[6].trim();
      let ocrNote = "";
      const ocrNoteMatch = /\s*\(trang đối chiếu là bản scan OCR\)\s*$/i.exec(detail);
      if (ocrNoteMatch) {
        ocrNote = " (trang đối chiếu là bản scan OCR)";
        detail = detail.slice(0, ocrNoteMatch.index).trim();
      }
      const isDash = function (v) { return !v || v === "–" || v === "—" || v === "-"; };
      let pageLabel = "";
      if (isDash(aRaw) && !isDash(bRaw)) {
        pageLabel = "Trang " + bRaw + " (chỉ ở B)";
      } else if (!isDash(aRaw) && isDash(bRaw)) {
        pageLabel = "Trang " + aRaw + " (chỉ ở A)";
      } else if (aRaw === bRaw) {
        pageLabel = "Trang " + aRaw;
      } else {
        pageLabel = "Trang A" + aRaw + " → B" + bRaw;
      }

      const arrowParts = detail.split(" → ");
      const leftPart = arrowParts[0] ? cleanLinkTargetLabel(arrowParts[0]) : "";
      const rightPart = arrowParts.length > 1 ? cleanLinkTargetLabel(arrowParts.slice(1).join(" → ")) : "";

      let actionText = "";
      if (cntA === 0 && cntB > 0) {
        actionText = "thêm " + cntB + " liên kết" + (rightPart && rightPart !== "không có" ? " (" + rightPart + ")" : "");
      } else if (cntA > 0 && cntB === 0) {
        actionText = "bị bỏ " + cntA + " liên kết" + (leftPart && leftPart !== "không có" ? " (" + leftPart + ")" : "");
      } else if (leftPart && rightPart) {
        actionText = "đổi liên kết (" + cntA + " → " + cntB + "): " + leftPart + " → " + rightPart;
      } else {
        actionText = "thay đổi liên kết (" + cntA + " → " + cntB + "): " + detail;
      }
      text = pageLabel + ", vị trí " + pos + ": " + actionText + ocrNote + ".";
      return sidePrefix ? sidePrefix + " · " + text : text;
    }

    // Localize English extractor & diff engine warnings
    const pageRules = [
      [
        /^Page (\d+): hybrid page supplemented with OCR from (\d+) embedded image region\(s\)\.?$/i,
        function (m) { return "Trang " + m[1] + ": trang kết hợp đã được bổ sung OCR từ " + m[2] + " vùng ảnh nhúng."; },
      ],
      [
        /^Page (\d+): hybrid page contains (\d+) large embedded image\(s\) outside digital text that were not OCR'd because OCR is disabled\.?$/i,
        function (m) { return "Trang " + m[1] + ": trang kết hợp có " + m[2] + " vùng ảnh nhúng lớn chưa được OCR vì OCR đang tắt."; },
      ],
      [
        /^Page (\d+): hybrid embedded-image inspection incomplete \(work budget exceeded\)\. Digital text was retained\.?$/i,
        function (m) { return "Trang " + m[1] + ": kiểm tra ảnh nhúng chưa hoàn tất (vượt giới hạn xử lý); đã giữ văn bản gốc."; },
      ],
      [
        /^Page (\d+): hybrid embedded-image OCR skipped because Tesseract executable is not available; retained digital text only\.?$/i,
        function (m) { return "Trang " + m[1] + ": bỏ qua OCR ảnh nhúng vì máy chưa cài Tesseract; chỉ giữ văn bản số."; },
      ],
      [
        /^Page (\d+): hybrid embedded-image OCR skipped because MAX_OCR_PAGES \((\d+)\) limit was reached\.?$/i,
        function (m) { return "Trang " + m[1] + ": bỏ qua OCR ảnh nhúng vì đã chạm giới hạn " + m[2] + " trang OCR."; },
      ],
      [
        /^Page (\d+): Tesseract OCR failed on embedded image; retained digital text\.?$/i,
        function (m) { return "Trang " + m[1] + ": nhận dạng OCR ảnh nhúng thất bại; đã giữ văn bản số."; },
      ],
      [
        /^Page (\d+): Tesseract OCR executable not found; retained digital text extraction for hybrid page images\.?$/i,
        function (m) { return "Trang " + m[1] + ": không tìm thấy Tesseract OCR; chỉ giữ văn bản số cho trang kết hợp."; },
      ],
      [
        /^Page (\d+): OCR is needed but was disabled\.?$/i,
        function (m) { return "Trang " + m[1] + ": cần nhận dạng OCR nhưng chế độ OCR đang tắt."; },
      ],
      [
        /^Page (\d+): OCR skipped because Tesseract executable is not available; fell back to digital text\.?$/i,
        function (m) { return "Trang " + m[1] + ": bỏ qua OCR vì máy chưa cài Tesseract; tạm dùng văn bản số."; },
      ],
      [
        /^Page (\d+): OCR skipped because MAX_OCR_PAGES \((\d+)\) limit was reached\.?$/i,
        function (m) { return "Trang " + m[1] + ": bỏ qua OCR vì đã chạm giới hạn " + m[2] + " trang OCR."; },
      ],
      [
        /^Page (\d+): Tesseract OCR executable not found; fell back to digital text extraction\.?$/i,
        function (m) { return "Trang " + m[1] + ": không tìm thấy Tesseract OCR; tạm dùng văn bản số."; },
      ],
      [
        /^Page (\d+): Tesseract OCR failed; fell back to digital text\.?$/i,
        function (m) { return "Trang " + m[1] + ": nhận dạng OCR thất bại; tạm dùng văn bản số."; },
      ],
      [
        /^Page (\d+): text render-mode inspection incomplete \(work budget exceeded or trace unavailable\)\. Digital text was retained\.?$/i,
        function (m) { return "Trang " + m[1] + ": kiểm tra chế độ hiển thị chữ chưa hoàn tất (vượt giới hạn xử lý); đã giữ văn bản số."; },
      ],
      [
        /^Page (\d+): line patch splicing incomplete \(work budget exceeded\)\. Unmerged text was retained\.?$/i,
        function (m) { return "Trang " + m[1] + ": ghép dòng văn bản chưa hoàn tất (vượt giới hạn xử lý); đã giữ văn bản gốc."; },
      ],
      [
        /^Page (\d+): page-alignment Counter budget exceeded\.?$/i,
        function (m) { return "Trang " + m[1] + ": căn chỉnh trang vượt giới hạn xử lý."; },
      ],
      [
        /^OCR page limit \((\d+)\) reached; remaining pages fell back to digital extraction\.?$/i,
        function (m) { return "Đã chạm giới hạn " + m[1] + " trang OCR; các trang còn lại dùng trích xuất văn bản số."; },
      ],
      [
        /^Tesseract OCR executable not found; fell back to digital text extraction\.?$/i,
        function () { return "Không tìm thấy Tesseract OCR; tạm dùng trích xuất văn bản số."; },
      ],
      [
        /^Tesseract OCR executable not found; retained digital text extraction for hybrid page images\.?$/i,
        function () { return "Không tìm thấy Tesseract OCR; chỉ giữ văn bản số cho trang kết hợp."; },
      ],
      [
        /^Precomputed page alignment used a limited diff because of the work budget\.?$/i,
        function () { return "Căn chỉnh trang dùng so sánh rút gọn do vượt giới hạn xử lý."; },
      ],
    ];

    let matchedRule = false;
    for (let i = 0; i < pageRules.length; i += 1) {
      const m = pageRules[i][0].exec(text);
      if (m) {
        text = pageRules[i][1](m);
        matchedRule = true;
        break;
      }
    }
    if (!matchedRule) {
      const genericPage = /^Page (\d+):\s*(.+)$/i.exec(text);
      if (genericPage) {
        text = "Trang " + genericPage[1] + ": " + genericPage[2];
      }
    }

    return sidePrefix ? sidePrefix + " · " + text : text;
  }

  function renderWarnings(meta, incomplete) {
    const rawWarnings = Array.isArray(meta.warnings) ? meta.warnings.slice() : [];
    const warnings = rawWarnings.map(localizeWarningMessage).filter(Boolean);
    const ocrPages = Array.isArray(meta.ocr_used_pages) ? meta.ocr_used_pages : [];
    if (ocrPages.length > 0) {
      warnings.unshift("Đã sử dụng Tesseract OCR cục bộ cho các trang: " + ocrPages.join(", ") + ".");
    }
    if (meta && meta.comparison_mode === "docx_vs_pdf") {
      const filteredWarnings = warnings.filter(function (msg) {
        return !msg.startsWith("Đang sử dụng chế độ đối chiếu văn bản thuần");
      });
      warnings.length = 0;
      warnings.push(
        "Chế độ đối chiếu Word (.docx) ↔ PDF văn bản thuần (Tầng 2): Hệ thống đã quét pháp y XML Word (chữ ẩn, Track Changes, Comment, liên kết) và đối chiếu toàn luồng văn bản với PDF trả về. Vì chưa có ảnh gốc dựng từ Word nên không đối chiếu pixel 1:1 — hãy xem nhanh ảnh PDF trả về ở tab Hình ảnh trang để xác nhận chữ ký/con dấu."
      );
      filteredWarnings.forEach(function (msg) {
        warnings.push(msg);
      });
    }

    const banner = byId("warnings-banner");
    const title = byId("warnings-title") || banner.querySelector(".warning-title");
    const list = byId("warnings-list");
    list.replaceChildren();

    const displayItems =
      warnings.length > 0
        ? warnings
        : incomplete
          ? ["Một số bước xác minh (OCR, hình ảnh hoặc kích thước trang) chưa hoàn tất đầy đủ — mở Chi tiết kỹ thuật để xem trạng thái từng bước."]
          : [];

    if (incomplete) {
      title.textContent =
        warnings.length > 0
          ? warnings.length + " lưu ý về độ đầy đủ"
          : "Kết quả kiểm tra chưa đầy đủ";
    } else {
      title.textContent =
        warnings.length > 0
          ? warnings.length + " lưu ý khi đối chiếu"
          : "Lưu ý khi đối chiếu";
    }

    displayItems.forEach(function (msg) {
      list.appendChild(el("li", null, msg));
    });
    list.classList.toggle("hidden", displayItems.length === 0);
    banner.open = false;
    banner.classList.toggle("hidden", !incomplete && warnings.length === 0);
  }

  function renderKpis() {
    const sim = (state.report && state.report.similarity) || {};
    const risk = state.reportItems.riskSummary;

    const strictVal = Number(sim.strict_similarity || 0);
    const normVal = Number(sim.normalized_similarity || 0);
    const totalChanges = Number(risk.total_changes || 0);
    const criticalCount = Number(risk.critical || 0);
    const highCount = Number(risk.high || 0);
    const mediumCount = Number(risk.medium || 0);
    const lowCount = Number(risk.low || 0);
    const anomalyCount = Number(risk.anomaly_count || 0);

    // 3 hero stats in verdict banner
    byId("stat-changes-count").textContent = formatNumberVi(totalChanges);

    const simEl = byId("stat-similarity-value");
    simEl.textContent = formatPercentVi(normVal);
    simEl.title =
      "Giống nội dung (Normalized): " +
      formatPercent(normVal) +
      " · Giống tuyệt đối (Strict): " +
      formatPercent(strictVal);

    const anomEl = byId("stat-anomalies-count");
    anomEl.textContent = formatNumberVi(anomalyCount);
    anomEl.classList.toggle("is-warn", anomalyCount > 0);

    // Compact 1-line summary for Tabs 2/3/4
    byId("verdict-compact-stats").textContent =
      formatNumberVi(totalChanges) +
      " điểm khác biệt · " +
      formatPercentVi(normVal) +
      " nội dung giống · " +
      formatNumberVi(anomalyCount) +
      " bất thường";

    // CSP-safe Risk Distribution Bar ([data-pct="0..100"])
    const distBar = byId("risk-dist-bar");
    const riskCounts = {
      critical: criticalCount,
      high: highCount,
      medium: mediumCount,
      low: lowCount,
    };
    const totalRisk = criticalCount + highCount + mediumCount + lowCount;
    const pcts = computeRiskDistPcts(riskCounts);
    distBar.classList.toggle("hidden", totalRisk <= 0);
    ["critical", "high", "medium", "low"].forEach(function (level) {
      const seg = byId("risk-seg-" + level);
      const count = riskCounts[level];
      seg.setAttribute("data-pct", String(pcts[level]));
      seg.classList.toggle("hidden", count <= 0);
      byId("legend-count-" + level).textContent = formatNumberVi(count);
    });

    // Technical details drawer metrics (Strict %, Normalized %, char counts)
    byId("tech-strict-value").textContent =
      formatPercent(strictVal) + " · " + (sim.strict_exact_match ? "Khớp tuyệt đối" : "Có sai khác");
    byId("tech-norm-value").textContent =
      formatPercent(normVal) + " · " + (sim.normalized_exact_match ? "Khớp nội dung" : "Khác nội dung");
    byId("tech-chars-diff").textContent =
      "Xoá " +
      formatNumberVi(sim.total_deleted_chars || 0) +
      " · Thêm " +
      formatNumberVi(sim.total_inserted_chars || 0) +
      " ký tự";
    byId("tech-chars-total").textContent =
      "Bản A: " +
      formatNumberVi(sim.original_char_count || 0) +
      " · Bản B: " +
      formatNumberVi(sim.modified_char_count || 0) +
      " ký tự";
  }

  function updateTabBadges() {
    if (!state.report) {
      return;
    }
    const changes = state.reportItems.main;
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
    byId("tab-badge-visual").textContent = String(visualBadgeCount);
    const anomBadge = byId("tab-badge-anomalies");
    anomBadge.textContent = String(anomalies.length);
    anomBadge.classList.toggle("is-warn", anomalies.length > 0);
  }

  function populatePageSelectors() {
    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];

    const changePageSelect = byId("filter-change-page");
    changePageSelect.replaceChildren();
    changePageSelect.appendChild(createOption("all", "Tất cả các trang (" + pageDiffs.length + ")"));

    const visualSelect = byId("select-visual-page");
    visualSelect.replaceChildren();

    pageDiffs.forEach(function (pd, index) {
      const pairLabel = formatPagePair(pd.page_original, pd.page_modified);
      const count = state.reportItems.slotCounts[index];
      changePageSelect.appendChild(createOption(String(index), pairLabel + " (" + count + " điểm)"));
    });

    const visualSlots = getVisualSlots();
    const previewOnlyMode = isDocxTextOnlyReport();
    visualSlots.forEach(function (slot, index) {
      const pairLabel = formatPagePair(slot.page_original, slot.page_modified);
      let statusLabel;
      if (previewOnlyMode) {
        const txtCount = getChangesForVisualPage(slot).length;
        statusLabel = txtCount > 0 ? txtCount + " thay đổi chữ" : "Không đổi nội dung";
      } else {
        statusLabel = PAGE_STATUS_LABELS[slot.status] || slot.status;
      }
      visualSelect.appendChild(createOption(String(index), pairLabel + " — " + statusLabel));
    });

    changePageSelect.value = state.changeFilters.page;
    visualSelect.value = String(state.visual.slotIndex);
  }

  function createOption(value, label) {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = label;
    return opt;
  }

  /* ---------------- Tabs & Keyboard Navigation ---------------- */
  const TAB_IDS = ["tab-summary", "tab-changes", "tab-visual", "tab-anomalies"];
  const TAB_PANEL_MAP = {
    "tab-summary": "panel-summary",
    "tab-changes": "panel-changes",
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
    const verdictBanner = byId("verdict-banner");
    if (verdictBanner) {
      verdictBanner.classList.toggle("is-compact", tabId !== "tab-changes");
    }
    if (tabId === "tab-summary") renderSummary();
  }

  function clearSummary() {
    const panel = byId("panel-summary");
    if (state.summaryRendered && panel.contains(document.activeElement)) byId("tab-summary").focus();
    panel.replaceChildren();
    state.summaryRendered = false;
  }

  function renderSummary() {
    if (!state.report || state.summaryRendered) return;
    const panel = byId("panel-summary");
    state.summaryRendered = true;
    try {
      SummaryView.render(panel, SummaryContent.build(state.report, state.reportItems), {
        el, displayDiffText, visualizeInvisibleInSnippet, riskLabels: RISK_LABELS,
        detailAction: summaryDetailAction,
      });
    } catch (error) {
      console.error("Không thể dựng tóm tắt đối chiếu", error);
      const message = el("p", "summary-notice", "Không thể hiển thị tóm tắt. Vui lòng xem các tab chi tiết.");
      message.setAttribute("role", "alert");
      panel.replaceChildren(message);
    }
  }

  function summaryDetailAction(evidence) {
    if (evidence.tab === "tab-changes") {
      const { group, entry, parentId } = evidence;
      if (group) return () => openChangeDetail(group, entry, parentId);
      if (parentId === null) return () => openChangeDetail(entry.change, entry, null);
      return () => openChangeDetail(entry.change);
    }
    if (evidence.tab === "tab-anomalies") {
      return () => openAnomalyDetail(evidence.anomaly);
    }
    if (evidence.tab === "tab-visual") {
      const slots = getVisualSlots();
      const page = evidence.page;
      const index = page ? slots.findIndex((slot) =>
        visualKey(slot.page_original, slot.page_modified) === visualKey(page.page_original, page.page_modified))
        : state.visual.slotIndex;
      return slots[index] ? () => openVisualSlot(index) : null;
    }
    const warnings = byId("warnings-banner");
    const messages = state.report.metadata?.warnings;
    if (evidence.links && Array.isArray(messages) && !warnings.classList.contains("hidden") &&
        evidence.links.some((link) => messages.includes(link))) {
      return () => {
        warnings.open = true;
        byId("warnings-summary").focus();
      };
    }
    return null;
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
  function getDefaultRiskFilter(changes) {
    if (!Array.isArray(changes) || changes.length === 0) {
      return "all";
    }
    let importantCount = 0;
    let lowCount = 0;
    changes.forEach(function (chg) {
      if (!chg) {
        return;
      }
      if (chg.risk_level === "critical" || chg.risk_level === "high") {
        importantCount += 1;
      } else if (chg.risk_level === "low") {
        lowCount += 1;
      }
    });
    return importantCount > 0 && lowCount > 0 ? "important" : "all";
  }

  function updateRiskChipCounts(changes) {
    const list = Array.isArray(changes) ? changes : [];
    const counts = {
      all: list.length,
      important: 0,
      critical: 0,
      high: 0,
      medium: 0,
      low: 0,
    };
    list.forEach(function (chg) {
      if (!chg) {
        return;
      }
      const level = chg.risk_level;
      if (level === "critical" || level === "high") {
        counts.important += 1;
      }
      if (Object.prototype.hasOwnProperty.call(counts, level)) {
        counts[level] += 1;
      }
    });
    document.querySelectorAll("[data-risk-filter]").forEach(function (chip) {
      const key = chip.getAttribute("data-risk-filter");
      const baseLabel = RISK_CHIP_BASE_LABELS[key] || key;
      const count = Object.prototype.hasOwnProperty.call(counts, key) ? counts[key] : 0;
      chip.textContent = baseLabel + " (" + count + ")";
    });
  }

  function syncRiskFilterChipUI() {
    const chips = document.querySelectorAll("[data-risk-filter]");
    chips.forEach(function (chip) {
      const value = chip.getAttribute("data-risk-filter");
      const selected = value === state.changeFilters.risk;
      chip.classList.toggle("is-selected", selected);
      chip.setAttribute("aria-pressed", selected ? "true" : "false");
    });
    const unreviewedBtn = byId("btn-filter-unreviewed");
    const onlyUnreviewed = Boolean(state.changeFilters.onlyUnreviewed);
    unreviewedBtn.classList.toggle("is-selected", onlyUnreviewed);
    unreviewedBtn.setAttribute("aria-pressed", onlyUnreviewed ? "true" : "false");
  }

  function updateFocusBanner(allChanges) {
    const banner = byId("changes-focus-banner");
    const textEl = byId("changes-focus-text");
    const btn = byId("btn-show-all-from-focus");
    const list = Array.isArray(allChanges) ? allChanges : [];

    if (state.changeFilters.risk !== "important" || list.length === 0) {
      banner.classList.add("hidden");
      return;
    }

    let importantCount = 0;
    let lowCount = 0;
    let mediumCount = 0;
    list.forEach(function (chg) {
      if (!chg) {
        return;
      }
      if (chg.risk_level === "critical" || chg.risk_level === "high") {
        importantCount += 1;
      } else if (chg.risk_level === "low") {
        lowCount += 1;
      } else if (chg.risk_level === "medium") {
        mediumCount += 1;
      }
    });
    const hiddenCount = lowCount + mediumCount;
    if (hiddenCount <= 0) {
      banner.classList.add("hidden");
      return;
    }

    textEl.textContent =
      "Đang tập trung vào " +
      importantCount +
      " điểm trọng yếu (Nghiêm trọng + Cao)";
    btn.textContent =
      lowCount > 0
        ? "Hiện thêm " + lowCount + " khác biệt định dạng (Thấp)"
        : "Hiện tất cả " + list.length + " điểm thay đổi";
    banner.classList.remove("hidden");
  }

  /* ---------------- Two-Tier Diff Engine (ADR-02, shared by Tab 1 & Tab 2) ---------------- */
  function formatCodepointGlyph(ch) {
    if (ch === " ") {
      return "␣";
    }
    if (ch === "\t") {
      return "⇥";
    }
    if (ch === "\n" || ch === "\r") {
      return "↵";
    }
    if (ch === "\u00A0" || INVISIBLE_CODEPOINT_RE.test(ch)) {
      const cp = ch.codePointAt(0);
      return "⟨U+" + cp.toString(16).toUpperCase().padStart(4, "0") + "⟩";
    }
    return ch;
  }

  function visualizeInvisibleWhitespace(text, diff = false) {
    if (typeof text !== "string" || text.length === 0) {
      return "";
    }
    const normalized = text.replace(/\r\n/g, "\n");
    const chars = Array.from(normalized);
    let out = "";
    for (let i = 0; i < chars.length; i += 1) {
      out += diff && chars[i] === "\u00A0" ? " " : formatCodepointGlyph(chars[i]);
    }
    return out;
  }

  function visualizeInvisibleInSnippet(text) {
    if (typeof text !== "string" || text.length === 0) {
      return "";
    }
    if (INVISIBLE_OR_WS_ONLY_RE.test(text)) {
      return visualizeInvisibleWhitespace(text);
    }
    const chars = Array.from(text);
    let out = "";
    for (let i = 0; i < chars.length; i += 1) {
      const ch = chars[i];
      if (INVISIBLE_CODEPOINT_RE.test(ch) || ch === "\u00A0") {
        out += formatCodepointGlyph(ch);
      } else {
        out += ch;
      }
    }
    return out;
  }

  function displayDiffText(text, markWhitespace = false) {
    if (markWhitespace && INVISIBLE_OR_WS_ONLY_RE.test(text)) {
      return visualizeInvisibleWhitespace(text, true);
    }
    return text.replace(/\u00A0/g, " ").replace(INVISIBLE_CODEPOINT_GLOBAL_RE, formatCodepointGlyph);
  }

  function appendVisualizedSnippet(container, text) {
    if (typeof text !== "string" || text.length === 0) {
      container.appendChild(el("span", "diff-context", "(Không có trích đoạn)"));
      return;
    }
    if (INVISIBLE_OR_WS_ONLY_RE.test(text)) {
      container.appendChild(el("span", "anomaly-invis-mark", visualizeInvisibleWhitespace(text)));
      return;
    }
    const chars = Array.from(text);
    let buf = "";
    for (let i = 0; i < chars.length; i += 1) {
      const ch = chars[i];
      if (INVISIBLE_CODEPOINT_RE.test(ch) || ch === "\u00A0") {
        if (buf) {
          container.appendChild(document.createTextNode(buf));
          buf = "";
        }
        container.appendChild(el("span", "anomaly-invis-mark", formatCodepointGlyph(ch)));
      } else {
        buf += ch;
      }
    }
    if (buf) {
      container.appendChild(document.createTextNode(buf));
    }
  }

  function mergeAdjacentDiffSegs(segs) {
    const out = [];
    for (let i = 0; i < segs.length; i += 1) {
      const seg = segs[i];
      if (!seg || !seg.text) {
        continue;
      }
      const prev = out[out.length - 1];
      if (prev && prev.op === seg.op && prev.tier === seg.tier) {
        prev.text += seg.text;
      } else {
        out.push({
          text: seg.text,
          tier: seg.tier,
          op: seg.op,
          isInvisible: Boolean(seg.isInvisible),
        });
      }
    }
    return out;
  }

  function buildStyledDiffSegments(text, baseTier, op, preserveBaseTierForWs) {
    if (typeof text !== "string" || text.length === 0) {
      return [];
    }
    if (INVISIBLE_OR_WS_ONLY_RE.test(text)) {
      return [
        {
          text: visualizeInvisibleWhitespace(text, true),
          tier: preserveBaseTierForWs ? baseTier : 2,
          op: op,
          isInvisible: true,
        },
      ];
    }
    const chars = Array.from(text);
    const segs = [];
    let buf = "";
    for (let i = 0; i < chars.length; i += 1) {
      const ch = chars[i];
      if (INVISIBLE_CODEPOINT_RE.test(ch)) {
        if (buf) {
          segs.push({ text: buf, tier: baseTier, op: op, isInvisible: false });
          buf = "";
        }
        segs.push({
          text: formatCodepointGlyph(ch),
          tier: 2,
          op: op,
          isInvisible: true,
        });
      } else {
        buf += ch === "\u00A0" ? " " : ch;
      }
    }
    if (buf) {
      segs.push({ text: buf, tier: baseTier, op: op, isInvisible: false });
    }
    return mergeAdjacentDiffSegs(segs);
  }

  function computeTwoTierPair(origText, modText) {
    const orig = typeof origText === "string" ? origText : "";
    const mod = typeof modText === "string" ? modText : "";
    if (!orig && !mod) {
      return { origSegs: [], modSegs: [] };
    }
    if (!orig) {
      return {
        origSegs: [],
        modSegs: buildStyledDiffSegments(mod, 1, "insert", false),
      };
    }
    if (!mod) {
      return {
        origSegs: buildStyledDiffSegments(orig, 1, "delete", false),
        modSegs: [],
      };
    }
    if (orig.length > TWO_TIER_MAX_LEN || mod.length > TWO_TIER_MAX_LEN) {
      return {
        origSegs: buildStyledDiffSegments(orig, 1, "delete", false),
        modSegs: buildStyledDiffSegments(mod, 1, "insert", false),
      };
    }

    const a = Array.from(orig);
    const b = Array.from(mod);
    let lcp = 0;
    while (lcp < a.length && lcp < b.length && a[lcp] === b[lcp]) {
      lcp += 1;
    }
    let lcs = 0;
    while (
      lcs < a.length - lcp &&
      lcs < b.length - lcp &&
      a[a.length - 1 - lcs] === b[b.length - 1 - lcs]
    ) {
      lcs += 1;
    }

    const prefix = lcp > 0 ? a.slice(0, lcp).join("") : "";
    const origCore = a.slice(lcp, a.length - lcs).join("");
    const modCore = b.slice(lcp, b.length - lcs).join("");
    const suffix = lcs > 0 ? a.slice(a.length - lcs).join("") : "";
    const allWsOrInvis = INVISIBLE_OR_WS_ONLY_RE.test(orig) && INVISIBLE_OR_WS_ONLY_RE.test(mod);

    const origSegs = [];
    const modSegs = [];
    if (prefix) {
      buildStyledDiffSegments(prefix, 1, "delete", allWsOrInvis).forEach(function (s) {
        origSegs.push(s);
      });
      buildStyledDiffSegments(prefix, 1, "insert", allWsOrInvis).forEach(function (s) {
        modSegs.push(s);
      });
    }
    if (origCore) {
      buildStyledDiffSegments(origCore, 2, "delete", false).forEach(function (s) {
        origSegs.push(s);
      });
    }
    if (modCore) {
      buildStyledDiffSegments(modCore, 2, "insert", false).forEach(function (s) {
        modSegs.push(s);
      });
    }
    if (suffix) {
      buildStyledDiffSegments(suffix, 1, "delete", allWsOrInvis).forEach(function (s) {
        origSegs.push(s);
      });
      buildStyledDiffSegments(suffix, 1, "insert", allWsOrInvis).forEach(function (s) {
        modSegs.push(s);
      });
    }
    return {
      origSegs: mergeAdjacentDiffSegs(origSegs),
      modSegs: mergeAdjacentDiffSegs(modSegs),
    };
  }

  function extractLeftWordBoundary(text) {
    if (typeof text !== "string" || text.length === 0) {
      return { keep: text || "", expanded: "" };
    }
    const chars = Array.from(text);
    let idx = chars.length;
    while (idx > 0 && WORD_NUM_CHAR_RE.test(chars[idx - 1])) {
      idx -= 1;
    }
    // Trim leading non-alphanumeric punctuation (e.g. a lone "." or "-" after space)
    while (idx < chars.length && !WORD_NUM_CORE_RE.test(chars[idx])) {
      idx += 1;
    }
    if (idx >= chars.length) {
      return { keep: text, expanded: "" };
    }
    return {
      keep: chars.slice(0, idx).join(""),
      expanded: chars.slice(idx).join(""),
    };
  }

  function extractRightWordBoundary(text, nextStartsWithWordNum) {
    if (typeof text !== "string" || text.length === 0) {
      return { expanded: "", rest: text || "" };
    }
    const chars = Array.from(text);
    let idx = 0;
    while (idx < chars.length && WORD_NUM_CHAR_RE.test(chars[idx])) {
      idx += 1;
    }
    if (idx === 0) {
      return { expanded: "", rest: text };
    }
    // Strip sentence-ending punctuation (., ,, -) unless bridging directly into another word/number diff
    if (!nextStartsWithWordNum || idx < chars.length) {
      while (idx > 0 && (chars[idx - 1] === "." || chars[idx - 1] === "," || chars[idx - 1] === "-")) {
        idx -= 1;
      }
    }
    if (idx === 0) {
      return { expanded: "", rest: text };
    }
    return {
      expanded: chars.slice(0, idx).join(""),
      rest: chars.slice(idx).join(""),
    };
  }

  function diffRunStartsWithWordNum(run) {
    const d = run.deleted || "";
    const i = run.inserted || "";
    const dFirst = d.length > 0 ? Array.from(d)[0] : "";
    const iFirst = i.length > 0 ? Array.from(i)[0] : "";
    if (dFirst && /\s/.test(dFirst) && (!iFirst || /\s/.test(iFirst))) {
      return false;
    }
    return (dFirst !== "" && WORD_NUM_CHAR_RE.test(dFirst)) || (iFirst !== "" && WORD_NUM_CHAR_RE.test(iFirst));
  }

  function diffRunEndsWithWordNum(run) {
    const d = run.deleted || "";
    const i = run.inserted || "";
    const dChars = d.length > 0 ? Array.from(d) : [];
    const iChars = i.length > 0 ? Array.from(i) : [];
    const dLast = dChars.length > 0 ? dChars[dChars.length - 1] : "";
    const iLast = iChars.length > 0 ? iChars[iChars.length - 1] : "";
    if (dLast && /\s/.test(dLast) && (!iLast || /\s/.test(iLast))) {
      return false;
    }
    return (dLast !== "" && WORD_NUM_CHAR_RE.test(dLast)) || (iLast !== "" && WORD_NUM_CHAR_RE.test(iLast));
  }

  function buildTwoTierTokenRuns(tokens, contextBefore, contextAfter, allowContextExpand) {
    const rawRuns = [];
    let hunkIdx = -1;
    const list = Array.isArray(tokens) ? tokens : [];

    for (let i = 0; i < list.length; i += 1) {
      const tok = list[i];
      if (!tok || typeof tok.text !== "string" || tok.text.length === 0) {
        continue;
      }
      if (tok.op === "delete" || tok.op === "insert") {
        const last = rawRuns[rawRuns.length - 1];
        if (last && last.kind === "diff") {
          if (tok.op === "delete") {
            last.deleted += tok.text;
          } else {
            last.inserted += tok.text;
          }
        } else {
          hunkIdx += 1;
          rawRuns.push({
            kind: "diff",
            deleted: tok.op === "delete" ? tok.text : "",
            inserted: tok.op === "insert" ? tok.text : "",
            hunk: hunkIdx,
          });
        }
      } else {
        const last = rawRuns[rawRuns.length - 1];
        if (last && last.kind === "equal") {
          last.text += tok.text;
        } else {
          rawRuns.push({ kind: "equal", text: tok.text });
        }
      }
    }

    let ctxBeforeRest = typeof contextBefore === "string" ? contextBefore : "";
    let ctxAfterRest = typeof contextAfter === "string" ? contextAfter : "";

    for (let idx = 0; idx < rawRuns.length; idx += 1) {
      const run = rawRuns[idx];
      if (run.kind !== "diff") {
        continue;
      }
      const isShort = run.deleted.length <= TWO_TIER_MAX_LEN && run.inserted.length <= TWO_TIER_MAX_LEN;
      const isPureWsOrInvis =
        (!run.deleted || INVISIBLE_OR_WS_ONLY_RE.test(run.deleted)) &&
        (!run.inserted || INVISIBLE_OR_WS_ONLY_RE.test(run.inserted));
      if (!isShort || isPureWsOrInvis) {
        continue;
      }

      if (diffRunStartsWithWordNum(run)) {
        if (idx > 0 && rawRuns[idx - 1].kind === "equal") {
          const leftSplit = extractLeftWordBoundary(rawRuns[idx - 1].text);
          if (leftSplit.expanded) {
            rawRuns[idx - 1].text = leftSplit.keep;
            run.deleted = leftSplit.expanded + run.deleted;
            run.inserted = leftSplit.expanded + run.inserted;
          }
        } else if (idx === 0 && allowContextExpand && ctxBeforeRest) {
          const leftSplit = extractLeftWordBoundary(ctxBeforeRest);
          if (leftSplit.expanded) {
            ctxBeforeRest = leftSplit.keep;
            run.deleted = leftSplit.expanded + run.deleted;
            run.inserted = leftSplit.expanded + run.inserted;
          }
        }
      }

      if (diffRunEndsWithWordNum(run)) {
        if (idx < rawRuns.length - 1 && rawRuns[idx + 1].kind === "equal") {
          const afterNext = rawRuns[idx + 2];
          const nextStartsWord = Boolean(afterNext && afterNext.kind === "diff" && diffRunStartsWithWordNum(afterNext));
          const rightSplit = extractRightWordBoundary(rawRuns[idx + 1].text, nextStartsWord);
          if (rightSplit.expanded) {
            rawRuns[idx + 1].text = rightSplit.rest;
            run.deleted += rightSplit.expanded;
            run.inserted += rightSplit.expanded;
          }
        } else if (idx === rawRuns.length - 1 && allowContextExpand && ctxAfterRest) {
          const rightSplit = extractRightWordBoundary(ctxAfterRest, false);
          if (rightSplit.expanded) {
            ctxAfterRest = rightSplit.rest;
            run.deleted += rightSplit.expanded;
            run.inserted += rightSplit.expanded;
          }
        }
      }
    }

    const items = [];
    for (let idx = 0; idx < rawRuns.length; idx += 1) {
      const run = rawRuns[idx];
      if (run.kind === "equal") {
        if (run.text) {
          items.push({ kind: "equal", text: run.text });
        }
      } else {
        const pair = computeTwoTierPair(run.deleted, run.inserted);
        items.push({
          kind: "diff",
          deleted: run.deleted,
          inserted: run.inserted,
          origSegs: pair.origSegs,
          modSegs: pair.modSegs,
          hunk: run.hunk,
        });
      }
    }

    return {
      contextBeforeRest: ctxBeforeRest,
      contextAfterRest: ctxAfterRest,
      items: items,
    };
  }

  function buildTwoTierChangeData(chg, allowContextExpand) {
    const tokens = Array.isArray(chg && chg.tokens) && chg.tokens.length > 0
      ? chg.tokens
      : (function () {
          const fallback = [];
          if (chg && chg.original_text) {
            fallback.push({ op: "delete", text: String(chg.original_text) });
          }
          if (chg && chg.modified_text) {
            fallback.push({ op: "insert", text: String(chg.modified_text) });
          }
          return fallback;
        })();

    const result = buildTwoTierTokenRuns(
      tokens,
      chg && chg.context_before ? String(chg.context_before) : "",
      chg && chg.context_after ? String(chg.context_after) : "",
      Boolean(allowContextExpand)
    );
    result.items.forEach(function (item) {
      if (item.kind === "equal") item.text = displayDiffText(item.text);
    });

    // Aggregate hero segments across the change items
    const heroOrigSegs = [];
    const heroModSegs = [];
    let firstDiff = -1;
    let lastDiff = -1;
    for (let i = 0; i < result.items.length; i += 1) {
      if (result.items[i].kind === "diff") {
        if (firstDiff < 0) {
          firstDiff = i;
        }
        lastDiff = i;
      }
    }
    if (firstDiff >= 0) {
      for (let i = firstDiff; i <= lastDiff; i += 1) {
        const item = result.items[i];
        if (item.kind === "equal") {
          heroOrigSegs.push({ text: item.text, tier: 1, op: "delete", isInvisible: false });
          heroModSegs.push({ text: item.text, tier: 1, op: "insert", isInvisible: false });
        } else {
          item.origSegs.forEach(function (s) {
            heroOrigSegs.push(s);
          });
          item.modSegs.forEach(function (s) {
            heroModSegs.push(s);
          });
        }
      }
    }

    return {
      contextBeforeRest: displayDiffText(result.contextBeforeRest),
      contextAfterRest: displayDiffText(result.contextAfterRest),
      items: result.items,
      heroOrigSegs: mergeAdjacentDiffSegs(heroOrigSegs),
      heroModSegs: mergeAdjacentDiffSegs(heroModSegs),
    };
  }

  function truncateDiffSegs(segs, maxLen) {
    const out = [];
    let used = 0;
    for (let i = 0; i < segs.length; i += 1) {
      const seg = segs[i];
      if (!seg || !seg.text) {
        continue;
      }
      const chars = Array.from(seg.text);
      if (used + chars.length <= maxLen) {
        out.push(seg);
        used += chars.length;
      } else {
        const remain = Math.max(0, maxLen - used - 1);
        if (remain > 0) {
          out.push({
            text: chars.slice(0, remain).join("") + "…",
            tier: seg.tier,
            op: seg.op,
            isInvisible: seg.isInvisible,
          });
        } else if (out.length > 0) {
          out[out.length - 1] = Object.assign({}, out[out.length - 1], {
            text: out[out.length - 1].text + "…",
          });
        } else {
          out.push({ text: "…", tier: seg.tier, op: seg.op, isInvisible: false });
        }
        break;
      }
    }
    return out;
  }

  function appendDiffSegs(container, segs, hunkIndex) {
    for (let i = 0; i < segs.length; i += 1) {
      const seg = segs[i];
      if (!seg || !seg.text) {
        continue;
      }
      const isDel = seg.op === "delete";
      const tag = isDel ? "del" : "ins";
      const cls = isDel
        ? (seg.tier === 2 ? "diff-del-strong" : "diff-del")
        : (seg.tier === 2 ? "diff-ins-strong" : "diff-ins");
      const node = el(tag, cls, seg.text);
      if (hunkIndex !== null && hunkIndex !== undefined) {
        node.setAttribute("data-hunk-index", String(hunkIndex));
      }
      container.appendChild(node);
    }
  }

  function appendTwoTierSide(container, changeData, side) {
    if (changeData.contextBeforeRest) {
      container.appendChild(el("span", "diff-context", "…" + changeData.contextBeforeRest));
    }
    let hasSideContent = false;
    changeData.items.forEach(function (item) {
      if (item.kind === "equal") {
        container.appendChild(document.createTextNode(item.text));
        hasSideContent = true;
      } else {
        const segs = side === "original" ? item.origSegs : item.modSegs;
        if (segs.length > 0) {
          appendDiffSegs(container, segs, null);
          hasSideContent = true;
        }
      }
    });
    if (!hasSideContent) {
      container.appendChild(
        el(
          "span",
          "diff-context",
          side === "original" ? "(Trống — không có ở bản gốc)" : "(Trống — đã bị xoá)"
        )
      );
    }
    if (changeData.contextAfterRest) {
      container.appendChild(el("span", "diff-context", changeData.contextAfterRest + "…"));
    }
  }

  function appendTwoTierInline(container, changeData) {
    if (changeData.contextBeforeRest) {
      container.appendChild(el("span", "diff-context", "…" + changeData.contextBeforeRest));
    }
    changeData.items.forEach(function (item) {
      if (item.kind === "equal") {
        container.appendChild(document.createTextNode(item.text));
      } else {
        appendDiffSegs(container, item.origSegs, null);
        appendDiffSegs(container, item.modSegs, null);
      }
    });
    if (changeData.contextAfterRest) {
      container.appendChild(el("span", "diff-context", changeData.contextAfterRest + "…"));
    }
  }

  function updateReviewProgressUI(scopeChanges, totalAllChanges) {
    const wrap = byId("review-progress-wrap");
    const textEl = byId("review-progress-text");
    const barEl = byId("review-progress-bar");
    const doneBadge = byId("review-progress-done-badge");

    if (!totalAllChanges) {
      wrap.classList.add("hidden");
      return;
    }
    const list = Array.isArray(scopeChanges) ? scopeChanges : [];
    const totalInScope = list.length;
    let reviewedInScope = 0;
    list.forEach(function (chg) {
      if (chg && state.reviewedIds.has(chg.id)) {
        reviewedInScope += 1;
      }
    });

    wrap.classList.remove("hidden");
    textEl.textContent = "Đã xem " + reviewedInScope + " / " + totalInScope + " điểm";
    barEl.value = totalInScope > 0 ? Math.round((reviewedInScope / totalInScope) * 100) : 0;
    doneBadge.classList.toggle("hidden", !(totalInScope > 0 && reviewedInScope === totalInScope));
  }

  function formatShortPageTag(chg) {
    if (!chg) {
      return "—";
    }
    const hasOrig = hasPageNumber(chg.page_original);
    const hasMod = hasPageNumber(chg.page_modified);
    if (isDocxTextOnlyReport() && !hasOrig && hasMod) {
      return "Trang PDF " + chg.page_modified;
    }
    if (hasOrig && hasMod) {
      if (chg.page_original === chg.page_modified) {
        return "Trang " + chg.page_original;
      }
      return "A" + chg.page_original + " → B" + chg.page_modified;
    }
    if (hasOrig) {
      return "Trang " + chg.page_original + " (chỉ ở A)";
    }
    if (hasMod) {
      return "Trang " + chg.page_modified + " (chỉ ở B)";
    }
    return "—";
  }

  function formatWordPosition(offset) {
    return Number.isInteger(offset) ? "vị trí " + formatNumberVi(offset + 1) + " trong văn bản Word" : "văn bản Word";
  }

  function formatMoveLocation(page, offset) {
    return hasPageNumber(page) ? "trang " + page : formatWordPosition(offset);
  }

  function formatGroupMember(entry) {
    const member = entry.member;
    const location = hasPageNumber(member.page_num)
      ? "Trang " + member.page_num
      : formatWordPosition(entry.change.char_offset_original);
    const kind = Object.hasOwn(PAGE_KIND_LABELS, member.page_kind) ? PAGE_KIND_LABELS[member.page_kind] : "";
    return location[0].toUpperCase() + location.slice(1) + (kind ? " · " + kind : "");
  }

  function formatPartialPages(group) {
    const partial = new Set();
    group.entries.forEach(function ({ member }) {
      if (member.partial && hasPageNumber(member.page_num)) partial.add(member.page_num);
    });
    return Array.from(partial, (page) => "Trang " + page + " có phần nội dung trùng").join(" · ");
  }

  function matchesGroupEvidence(entry, slot, query) {
    return (slot === null || entry.slots.has(slot)) &&
      (formatGroupMember(entry).toLowerCase().includes(query) || matchesChangeSearch(entry.change, query));
  }

  function compactSnippet(text, maxLen) {
    if (typeof text !== "string") {
      return "";
    }
    const normalized = text.replace(/\s+/g, " ").trim();
    if (!normalized) {
      return "";
    }
    if (normalized.length <= maxLen) {
      return normalized;
    }
    return normalized.slice(0, Math.max(1, maxLen - 1)) + "…";
  }

  const SIGNATURE_APPEARANCE_NOTE =
    "Có thể là chữ ký số được thêm vào — hãy kiểm tra người ký, thời điểm ký và nội dung khung chữ ký.";
  let detailSignatureNoteTag = null;

  function appendSignatureNoteTag(container, change) {
    if (!Array.isArray(change.risk_reasons) || !change.risk_reasons.includes(SIGNATURE_APPEARANCE_NOTE)) {
      return null;
    }
    const tag = el("span", "badge signature-note-tag", "Có thể có chữ ký số");
    tag.title = SIGNATURE_APPEARANCE_NOTE;
    container.appendChild(tag);
    return tag;
  }

  function getChangeReasonSubtitle(chg) {
    if (!chg || chg.entries || chg.change_type === "moved") {
      return "";
    }
    const reasons = Array.isArray(chg.risk_reasons) ? chg.risk_reasons : [];
    for (let i = 0; i < reasons.length; i += 1) {
      if (typeof reasons[i] === "string" && reasons[i].trim()) {
        return reasons[i].trim();
      }
    }
    return "";
  }

  function formatChangeTitle(chg) {
    if (!chg) {
      return "Điểm khác biệt";
    }
    if (chg.entries) {
      const first = chg.entries[0].member.page_num;
      const last = chg.entries.at(-1).member.page_num;
      const label = hasPageNumber(first)
        ? "Trang " + first + (last !== first ? "–" + last : "")
        : "Khối văn bản";
      return label + " chỉ có trong bản " + (chg.document_side === "original" ? "A" : "B");
    }
    if (chg.change_type === "moved") {
      return CHANGE_TYPE_LABELS.moved + " từ " + formatMoveLocation(chg.page_original, chg.char_offset_original) +
        " sang " + formatMoveLocation(chg.page_modified, chg.char_offset_modified);
    }
    const cType = chg.change_type || "replace";
    if (cType === "signature_added") {
      return CHANGE_TYPE_LABELS[cType] + " (Trang " + chg.page_modified + ")";
    }
    const orig = typeof chg.original_text === "string" ? chg.original_text : "";
    const mod = typeof chg.modified_text === "string" ? chg.modified_text : "";
    if (INVISIBLE_CODEPOINT_RE.test(orig) || INVISIBLE_CODEPOINT_RE.test(mod)) {
      return "Ký tự Unicode vô hình";
    }
    if ((!orig || INVISIBLE_OR_WS_ONLY_RE.test(orig)) && (!mod || INVISIBLE_OR_WS_ONLY_RE.test(mod))) {
      return "Khác khoảng trắng / định dạng";
    }
    if (cType === "insert" || cType === "page_added") {
      const preview = compactSnippet(displayDiffText(mod), 56);
      return preview ? "Thêm: " + preview : (CHANGE_TYPE_LABELS[cType] || "Thêm nội dung");
    }
    if (cType === "delete" || cType === "page_removed") {
      const preview = compactSnippet(displayDiffText(orig), 56);
      return preview ? "Xoá: " + preview : (CHANGE_TYPE_LABELS[cType] || "Xoá nội dung");
    }

    const changeData = buildTwoTierChangeData(chg, true);
    const expandedOrig = changeData.heroOrigSegs.map(function (s) { return s.text; }).join("");
    const expandedMod = changeData.heroModSegs.map(function (s) { return s.text; }).join("");
    const fromSnippet = compactSnippet(expandedOrig || displayDiffText(orig), 30);
    const toSnippet = compactSnippet(expandedMod || displayDiffText(mod), 30);
    if (fromSnippet && toSnippet) {
      return fromSnippet + " → " + toSnippet;
    }
    if (toSnippet) {
      return "Thêm: " + toSnippet;
    }
    if (fromSnippet) {
      return "Xoá: " + fromSnippet;
    }
    return CHANGE_TYPE_LABELS[cType] || "Thay đổi nội dung";
  }

  function formatChangeSummary(chg) {
    if (!chg) {
      return "";
    }
    const cType = chg.change_type || "replace";
    if (cType === "signature_added") {
      const preview = compactSnippet(displayDiffText(chg.modified_text || "", true), 48);
      return formatChangeTitle(chg) + (preview ? " · " + preview : "");
    }
    if (cType === "insert" || cType === "page_added") {
      const insertedChars = Number(chg.inserted_chars || (typeof chg.modified_text === "string" ? chg.modified_text.length : 0));
      const preview = compactSnippet(displayDiffText(chg.modified_text || "", true), 36);
      return "+ Thêm mới " + formatNumberVi(insertedChars) + " ký tự" + (preview ? " · " + preview : "");
    }
    if (cType === "delete" || cType === "page_removed") {
      const deletedChars = Number(chg.deleted_chars || (typeof chg.original_text === "string" ? chg.original_text.length : 0));
      const preview = compactSnippet(displayDiffText(chg.original_text || "", true), 36);
      return "− Xoá " + formatNumberVi(deletedChars) + " ký tự" + (preview ? " · " + preview : "");
    }
    const origClean = compactSnippet(displayDiffText(chg.original_text || "", true), 26);
    const modClean = compactSnippet(displayDiffText(chg.modified_text || "", true), 26);
    if (!origClean && !modClean) {
      return "[Khoảng trắng / ký tự ẩn]";
    }
    return (origClean || "(trống)") + " → " + (modClean || "(trống)");
  }

  function getSelectedFilteredChange() {
    const list = Array.isArray(state.changeDetail.currentFiltered) ? state.changeDetail.currentFiltered : [];
    if (list.length === 0) {
      return null;
    }
    const match = list.find(function (c) {
      return c && c.id === state.changeDetail.selectedId;
    });
    return match || list[0];
  }

  function toggleChangeReviewed(changeId) {
    if (!changeId) {
      return;
    }
    const filteredBefore = Array.isArray(state.changeDetail.currentFiltered)
      ? state.changeDetail.currentFiltered
      : [];
    const prevIdx = filteredBefore.findIndex(function (c) {
      return c && c.id === changeId;
    });
    const willBeReviewed = !state.reviewedIds.has(changeId);
    if (willBeReviewed) {
      state.reviewedIds.add(changeId);
    } else {
      state.reviewedIds.delete(changeId);
    }

    if (state.changeFilters.onlyUnreviewed && willBeReviewed && prevIdx >= 0) {
      const remainingAfter = filteredBefore.filter(function (c) {
        return c && c.id !== changeId;
      });
      if (remainingAfter.length > 0) {
        const nextChoice = remainingAfter[Math.min(prevIdx, remainingAfter.length - 1)];
        state.changeDetail.selectedId = nextChoice.id;
      } else {
        state.changeDetail.selectedId = null;
      }
    }

    renderChangesTab();
  }

  function findVisualSlotIndexForChange(chg, side) {
    if (!chg) {
      return -1;
    }
    const slots = getVisualSlots();
    if (!Array.isArray(slots) || slots.length === 0) {
      return -1;
    }
    const chgOrig = hasPageNumber(chg.page_original) ? chg.page_original : null;
    const chgMod = hasPageNumber(chg.page_modified) ? chg.page_modified : null;

    if (side) {
      if (side === "original" && isDocxTextOnlyReport()) return -1;
      const field = "page_" + side;
      return hasPageNumber(chg[field]) ? slots.findIndex((slot) => slot[field] === chg[field]) : -1;
    }

    if (isDocxTextOnlyReport()) {
      if (chgMod === null) {
        return -1;
      }
      return slots.findIndex(function (s) {
        return s && hasPageNumber(s.page_modified) && s.page_modified === chgMod;
      });
    }

    const exact = slots.findIndex(function (s) {
      if (!s) {
        return false;
      }
      const sOrig = hasPageNumber(s.page_original) ? s.page_original : null;
      const sMod = hasPageNumber(s.page_modified) ? s.page_modified : null;
      return sOrig === chgOrig && sMod === chgMod;
    });
    if (exact >= 0) {
      return exact;
    }

    if (chgMod !== null) {
      const byMod = slots.findIndex(function (s) {
        return s && hasPageNumber(s.page_modified) && s.page_modified === chgMod;
      });
      if (byMod >= 0) {
        return byMod;
      }
    }

    if (chgOrig !== null) {
      const byOrig = slots.findIndex(function (s) {
        return s && hasPageNumber(s.page_original) && s.page_original === chgOrig;
      });
      if (byOrig >= 0) {
        return byOrig;
      }
    }

    return -1;
  }

  function jumpToVisualForChange(chg, side) {
    openVisualSlot(findVisualSlotIndexForChange(chg, side));
  }

  function openVisualSlot(visualSlotIdx) {
    if (visualSlotIdx < 0) return;
    state.visual.slotIndex = visualSlotIdx;
    state.visual.selectedBoxIdx = null;
    state.visual.errorMessage = null;
    byId("select-visual-page").value = String(visualSlotIdx);
    activateTab("tab-visual");
    renderVisualTab();
    byId("select-visual-page").focus();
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

  function indexPageSlots(pages) {
    const index = { pair: new Map(), original: new Map(), modified: new Map(), byId: new Map() };
    pages.forEach(function (page, position) {
      const key = visualKey(page.page_original, page.page_modified);
      if (!index.pair.has(key)) index.pair.set(key, position);
      if (hasPageNumber(page.page_original) && !index.original.has(page.page_original)) {
        index.original.set(page.page_original, position);
      }
      if (hasPageNumber(page.page_modified) && !index.modified.has(page.page_modified)) {
        index.modified.set(page.page_modified, position);
      }
      index.byId.set(page.slot_index, position);
    });
    return index;
  }

  function resolveSlotIndexForChange(change, index) {
    const orig = change.page_original;
    const mod = change.page_modified;
    return index.pair.get(visualKey(orig, mod)) ??
      index.modified.get(mod) ?? index.original.get(orig);
  }

  function findSlotIndexesForChange(change, index) {
    const slots = change.change_type === "moved"
      ? [index.original.get(change.page_original), index.modified.get(change.page_modified)]
      : [resolveSlotIndexForChange(change, index)];
    return new Set(slots.filter(Number.isInteger));
  }

  function projectReportItems(report) {
    const changes = report.changes || [];
    const pages = report.page_diffs || [];
    const index = indexPageSlots(pages);
    const changeById = new Map(changes.map((change) => [change.id, change]));
    const parentByChild = new Map();
    const slotCounts = pages.map(() => 0);
    const main = [];
    const whitespace = [];
    const riskSummary = {
      critical: 0, high: 0, medium: 0, low: 0, total_changes: 0,
      anomaly_count: (report.anomalies || []).length,
    };

    (report.page_groups || []).forEach(function (group) {
      const side = group.document_side;
      const entries = group.members.flatMap(function (member) {
        const slot = index.byId.get(member.slot_index) ?? index[side].get(member.page_num);
        const pageNum = member.page_num ?? pages[slot]?.["page_" + side];
        return member.change_ids.map(function (id) {
          const change = changeById.get(id);
          return {
            change: change,
            member: { ...member, page_num: pageNum },
            slots: slot === undefined ? findSlotIndexesForChange(change, index) : new Set([slot]),
          };
        });
      });
      const item = { ...group, entries: entries, slots: new Set(), sortId: null };
      entries.forEach(function (entry) {
        parentByChild.set(entry.change.id, item);
        entry.slots.forEach((slot) => item.slots.add(slot));
      });
    });

    changes.forEach(function (change) {
      if (change.whitespace_only === true) {
        whitespace.push({ change: change, slots: findSlotIndexesForChange(change, index) });
        return;
      }
      const group = parentByChild.get(change.id);
      if (group && group.sortId !== null) return;
      if (group) group.sortId = change.id;
      const item = group || { ...change, slots: findSlotIndexesForChange(change, index) };
      main.push(item);
      item.slots.forEach((slot) => { slotCounts[slot] += 1; });
      riskSummary[item.risk_level] += 1;
    });
    riskSummary.total_changes = main.length;
    // Reports from before page grouping already carry their own summary.
    const summary = report.page_groups == null && !whitespace.length && report.risk_summary
      ? report.risk_summary : riskSummary;
    main.sort(function (a, b) {
      return RISK_ORDER[a.risk_level] - RISK_ORDER[b.risk_level] ||
        compareChangeIds(a.sortId || a.id, b.sortId || b.id);
    });
    return { main: main, whitespace: whitespace, slotCounts: slotCounts, riskSummary: summary };
  }

  function matchesChangeSearch(change, query) {
    return !query || [
      change.id, change.original_text, change.modified_text, change.context_before,
      change.context_after, (change.risk_reasons || []).join(" "), (change.risk_codes || []).join(" "),
    ].join(" ").replace(/\u00A0/g, " ").toLowerCase().includes(query);
  }

  function matchesEvidence(entry, slot, query) {
    return (slot === null || entry.slots.has(slot)) && matchesChangeSearch(entry.change, query);
  }

  function renderChangesTab() {
    if (!state.report) {
      return;
    }
    const container = byId("changes-list");
    const summaryEl = byId("changes-filter-summary");
    const clearBtn = byId("btn-clear-filters");
    container.replaceChildren();

    const { main: allChanges, whitespace } = state.reportItems;
    updateRiskChipCounts(allChanges);
    syncRiskFilterChipUI();
    updateFocusBanner(allChanges);

    if (allChanges.length === 0 && whitespace.length === 0) {
      state.changeDetail.currentFiltered = [];
      state.changeDetail.selectedId = null;
      state.changeDetail.mobileView = "list";
      updateReviewProgressUI([], 0);
      clearBtn.classList.add("hidden");

      const checks = state.report.metadata?.checks;
      const textVerified =
        checks?.extraction_incomplete === false && checks?.diff_incomplete === false && checks?.ocr_complete === true;
      summaryEl.textContent = "0 điểm thay đổi văn bản.";
      summaryEl.classList.remove("hidden");
      const box = el("div", textVerified ? "empty-box empty-box-safe" : "empty-box");
      box.appendChild(el("h3", null, "Không phát hiện thay đổi văn bản"));
      box.appendChild(
        el(
          "p",
          null,
          textVerified
            ? "Hãy kiểm tra thêm tab Hình ảnh trang nếu có chữ ký hoặc con dấu."
            : "Kiểm tra văn bản chưa được xác nhận đầy đủ. Xem trạng thái từng bước ở phần kết quả."
        )
      );
      container.appendChild(box);
      renderChangeDetailPane([], true);
      return;
    }

    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const selectedRisk = state.changeFilters.risk;
    const pageFilter = Number(state.changeFilters.page);
    const selectedPageSlot = pageDiffs[pageFilter] ? pageFilter : null;
    const searchQuery = state.changeFilters.search.replace(/\u00A0/g, " ").trim().toLowerCase();
    const onlyUnreviewed = Boolean(state.changeFilters.onlyUnreviewed);
    const isActivelyFiltered =
      selectedRisk !== "all" || selectedPageSlot !== null || Boolean(searchQuery) || onlyUnreviewed;
    clearBtn.classList.toggle("hidden", !isActivelyFiltered);

    const filterKey = [selectedRisk, selectedPageSlot, searchQuery, onlyUnreviewed ? "1" : "0"].join("\u0000");
    if (state.changesPagination.filterKey !== filterKey) {
      state.changesPagination.filterKey = filterKey;
      state.changesPagination.limit = CHANGES_BATCH_SIZE;
    }

    const scopeChanges = allChanges.filter(function (chg) {
      if (selectedRisk === "important") {
        if (chg.risk_level !== "critical" && chg.risk_level !== "high") return false;
      } else if (selectedRisk !== "all" && chg.risk_level !== selectedRisk) {
        return false;
      }
      if (selectedPageSlot !== null && !chg.slots.has(selectedPageSlot)) return false;
      if (chg.entries && searchQuery) {
        return (chg.id + " " + formatChangeTitle(chg)).toLowerCase().includes(searchQuery) ||
          chg.entries.some((entry) => matchesGroupEvidence(entry, selectedPageSlot, searchQuery));
      }
      return matchesChangeSearch(chg, searchQuery);
    });

    updateReviewProgressUI(scopeChanges, allChanges.length);

    const filtered = onlyUnreviewed
      ? scopeChanges.filter(function (chg) {
          return !state.reviewedIds.has(chg.id);
        })
      : scopeChanges;

    state.changeDetail.currentFiltered = filtered;

    const visibleWhitespace = whitespace.filter((entry) => matchesEvidence(entry, selectedPageSlot, searchQuery));
    const evidence = state.changeDetail.evidence;
    if (evidence && (
      evidence.parentId === null ? !visibleWhitespace.includes(evidence.entry) :
        !filtered.some((item) => item.id === evidence.parentId) ||
          (selectedPageSlot !== null && !evidence.entry.slots.has(selectedPageSlot))
    )) {
      state.changeDetail.evidence = null;
    }

    if (filtered.length === 0) {
      state.changeDetail.selectedId = null;
      summaryEl.textContent = "Đang hiển thị 0 / " + allChanges.length + " điểm thay đổi.";
      summaryEl.classList.remove("hidden");
      if (visibleWhitespace.length > 0) {
        container.appendChild(buildWhitespaceDisclosure(visibleWhitespace));
        renderChangeDetailPane([], false);
        return;
      }
      state.changeDetail.mobileView = "list";
      const box = el("div", "empty-box");
      box.appendChild(
        el("h3", null, onlyUnreviewed && scopeChanges.length > 0 ? "Tất cả mục trong phạm vi này đã được rà soát" : "Không có thay đổi khớp bộ lọc hiện tại")
      );
      box.appendChild(
        el(
          "p",
          null,
          onlyUnreviewed && scopeChanges.length > 0
            ? "Bạn có thể tắt bộ lọc Chưa duyệt để xem lại các mục đã đánh dấu."
            : "Hãy thử đổi mức độ rủi ro, trang hoặc xoá từ khóa tìm kiếm."
        )
      );
      container.appendChild(box);
      renderChangeDetailPane([], false);
      return;
    }

    let activeIdx = filtered.findIndex(function (chg) {
      return chg && cIdMatch(chg, state.changeDetail.selectedId);
    });
    if (activeIdx < 0) {
      activeIdx = 0;
      state.changeDetail.selectedId = filtered[0].id;
    }

    let visibleLimit = Math.max(CHANGES_BATCH_SIZE, Number(state.changesPagination.limit) || CHANGES_BATCH_SIZE);
    if (activeIdx >= visibleLimit) {
      visibleLimit = Math.ceil((activeIdx + 1) / CHANGES_BATCH_SIZE) * CHANGES_BATCH_SIZE;
      state.changesPagination.limit = visibleLimit;
    }

    const visibleChanges = filtered.slice(0, visibleLimit);
    const remaining = filtered.length - visibleChanges.length;

    const showFilterSummary = isActivelyFiltered || remaining > 0;
    if (showFilterSummary) {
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
      summaryEl.classList.remove("hidden");
    } else {
      summaryEl.textContent = "";
      summaryEl.classList.add("hidden");
    }

    const fragment = document.createDocumentFragment();
    visibleChanges.forEach(function (chg, idx) {
      const isSelected = chg.id === state.changeDetail.selectedId;
      const isReviewed = state.reviewedIds.has(chg.id);
      fragment.appendChild(buildChangeMasterItem(chg, isSelected, isReviewed, idx));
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

      const showMoreBtn = el("button", "btn btn-secondary btn-sm", "Hiển thị thêm (còn " + remaining + " mục)");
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

      const showAllBtn = el("button", "btn btn-ghost btn-sm", "Hiện tất cả");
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
    if (visibleWhitespace.length > 0) {
      container.appendChild(buildWhitespaceDisclosure(visibleWhitespace));
    }
    renderChangeDetailPane(filtered, false);
  }

  function cIdMatch(chg, id) {
    return Boolean(chg && id !== null && id !== undefined && chg.id === id);
  }

  function updateMasterActiveItemUI(shouldScroll) {
    const listEl = byId("changes-list");
    const cards = listEl.querySelectorAll(".change-card");
    let activeCard = null;
    cards.forEach(function (card) {
      const isSelected = card.getAttribute("data-change-id") === state.changeDetail.selectedId;
      card.classList.toggle("is-active", isSelected);
      const selectBtn = card.querySelector(".change-item-select");
      if (selectBtn) {
        selectBtn.setAttribute("aria-current", isSelected ? "true" : "false");
      }
      if (isSelected) {
        activeCard = card;
      }
    });
    if (shouldScroll && activeCard && typeof activeCard.scrollIntoView === "function") {
      activeCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  function stepDetailChange(delta) {
    if (state.changeDetail.evidence?.parentId === null) return;
    const filtered = Array.isArray(state.changeDetail.currentFiltered) ? state.changeDetail.currentFiltered : [];
    if (filtered.length === 0) {
      return;
    }
    const currentIdx = filtered.findIndex(function (c) {
      return c && c.id === state.changeDetail.selectedId;
    });
    const safeCurrent = currentIdx >= 0 ? currentIdx : 0;
    const nextIdx = Math.max(0, Math.min(filtered.length - 1, safeCurrent + delta));
    if (nextIdx === safeCurrent && currentIdx >= 0) {
      return;
    }
    state.changeDetail.selectedId = filtered[nextIdx].id;
    state.changeDetail.evidence = null;

    const visibleLimit = Math.max(CHANGES_BATCH_SIZE, Number(state.changesPagination.limit) || CHANGES_BATCH_SIZE);
    if (nextIdx >= visibleLimit) {
      state.changesPagination.limit = Math.ceil((nextIdx + 1) / CHANGES_BATCH_SIZE) * CHANGES_BATCH_SIZE;
      renderChangesTab();
      updateMasterActiveItemUI(true);
    } else {
      updateMasterActiveItemUI(true);
      renderChangeDetailPane(filtered, false);
    }
  }

  function buildMasterPreviewRow(chg) {
    const row = el("span", "chg change-item-preview");
    if (chg.entries) {
      const labels = new Set(chg.entries.map((entry) => entry.member.page_kind)
        .filter((kind) => Object.hasOwn(PAGE_KIND_LABELS, kind)));
      if (labels.size) {
        row.appendChild(el("span", null, Array.from(labels, (kind) => PAGE_KIND_LABELS[kind]).join(" · ")));
      }
      const note = formatPartialPages(chg);
      if (note || !labels.size) row.appendChild(el("span", null, note || formatGroupMember(chg.entries[0])));
      return row;
    }
    const cType = chg.change_type || "replace";
    if (cType === "signature_added") {
      const rawMod = typeof chg.modified_text === "string" ? chg.modified_text : "";
      const preview = compactSnippet(displayDiffText(rawMod), 48);
      const sigText = CHANGE_TYPE_SHORT_LABELS[cType] + (preview ? " · " + preview : "");
      row.appendChild(el("ins", "diff-ins", sigText));
      return row;
    }
    if (cType === "insert" || cType === "page_added") {
      const insertedChars = Number(
        chg.inserted_chars || (typeof chg.modified_text === "string" ? chg.modified_text.length : 0)
      );
      const rawMod = typeof chg.modified_text === "string" ? chg.modified_text : "";
      const preview = INVISIBLE_OR_WS_ONLY_RE.test(rawMod)
        ? displayDiffText(rawMod, true).slice(0, 24)
        : compactSnippet(displayDiffText(rawMod), 26);
      const insText = "+ Thêm " + formatNumberVi(insertedChars) + " ký tự" + (preview ? " · " + preview : "");
      row.appendChild(el("ins", "diff-ins", insText));
      return row;
    }
    if (cType === "delete" || cType === "page_removed") {
      const deletedChars = Number(
        chg.deleted_chars || (typeof chg.original_text === "string" ? chg.original_text.length : 0)
      );
      const rawOrig = typeof chg.original_text === "string" ? chg.original_text : "";
      const preview = INVISIBLE_OR_WS_ONLY_RE.test(rawOrig)
        ? displayDiffText(rawOrig, true).slice(0, 24)
        : compactSnippet(displayDiffText(rawOrig), 26);
      const delText = "− Xoá " + formatNumberVi(deletedChars) + " ký tự" + (preview ? " · " + preview : "");
      row.appendChild(el("del", "diff-del", delText));
      return row;
    }

    const changeData = buildTwoTierChangeData(chg, true);
    if (cType === "moved" && !changeData.heroOrigSegs.length && !changeData.heroModSegs.length) {
      row.appendChild(el("span", null, compactSnippet(displayDiffText(chg.original_text || ""), 56)));
      return row;
    }
    const origText = changeData.heroOrigSegs.map(function (s) { return s.text; }).join("");
    const modText = changeData.heroModSegs.map(function (s) { return s.text; }).join("");
    const fromLabel = origText ? compactSnippet(origText, 24) || origText.slice(0, 24) : "(không có)";
    const toLabel = modText ? compactSnippet(modText, 24) || modText.slice(0, 24) : "(xoá)";

    row.appendChild(el("del", "diff-del", fromLabel));
    const arrow = el("span", "chg-arrow", "→");
    arrow.setAttribute("aria-hidden", "true");
    row.appendChild(arrow);
    row.appendChild(el("ins", "diff-ins", toLabel));
    return row;
  }

  function buildChangeMasterItem(chg, isSelected, isReviewed, displayIndex) {
    const riskLevel = RISK_LABELS[chg.risk_level] ? chg.risk_level : "low";
    const cardClass =
      "change-card change-item change-card-" +
      riskLevel +
      (isSelected ? " is-active" : "") +
      (isReviewed ? " is-reviewed" : "");
    const card = el("article", cardClass);
    card.setAttribute("data-change-id", chg.id);

    const checkBtn = el("button", "change-check-btn" + (isReviewed ? " is-checked" : ""), "✓");
    checkBtn.type = "button";
    checkBtn.setAttribute("role", "checkbox");
    checkBtn.setAttribute("aria-checked", isReviewed ? "true" : "false");
    checkBtn.setAttribute("data-action", "toggle-review");
    const orderNum = Number.isInteger(displayIndex) ? displayIndex + 1 : 1;
    checkBtn.setAttribute("aria-label", "Đánh dấu đã xem điểm " + orderNum);
    checkBtn.title = isReviewed ? "Bỏ đánh dấu đã xem" : "Đánh dấu đã xem";
    checkBtn.addEventListener("click", function (event) {
      event.stopPropagation();
      toggleChangeReviewed(chg.id);
    });

    const selectBtn = el("button", "change-item-select");
    selectBtn.type = "button";
    selectBtn.setAttribute("aria-current", isSelected ? "true" : "false");

    const topRow = el("span", "change-item-top");
    topRow.appendChild(el("span", "badge risk-" + riskLevel, RISK_LABELS[riskLevel]));
    appendSignatureNoteTag(topRow, chg);
    if (!chg.entries) topRow.appendChild(el("span", "change-page-tag", formatShortPageTag(chg)));
    if (isReviewed) {
      topRow.appendChild(el("span", "change-seen-tag", "✓ Đã xem"));
    }

    selectBtn.appendChild(topRow);

    const cType = chg.change_type || "replace";
    if (chg.entries || cType === "moved") {
      const titleEl = el("span", "change-item-title", orderNum + ". " + formatChangeTitle(chg));
      const previewEl = buildMasterPreviewRow(chg);
      if (!chg.entries) previewEl.title = formatChangeSummary(chg);
      selectBtn.appendChild(titleEl);
      selectBtn.appendChild(previewEl);
    } else if (
      cType === "signature_added" ||
      cType === "insert" ||
      cType === "page_added" ||
      cType === "delete" ||
      cType === "page_removed"
    ) {
      const titleEl = el("span", "change-item-title", orderNum + ". " + formatChangeTitle(chg));
      titleEl.title = formatChangeSummary(chg);
      selectBtn.appendChild(titleEl);

      const subtitle =
        cType === "signature_added"
          ? compactSnippet(displayDiffText(chg.modified_text || ""), 56) || getChangeReasonSubtitle(chg)
          : getChangeReasonSubtitle(chg);
      if (subtitle) {
        selectBtn.appendChild(el("span", "change-item-reason", subtitle));
      }
    } else {
      const titleRow = el("span", "change-item-title chg");
      titleRow.appendChild(el("span", "change-item-num", orderNum + "."));
      const previewContent = buildMasterPreviewRow(chg);
      const previewChildren = previewContent.childNodes
        ? Array.from(previewContent.childNodes)
        : previewContent.children.slice();
      previewChildren.forEach(function (child) {
        titleRow.appendChild(child);
      });
      titleRow.title = formatChangeSummary(chg);
      selectBtn.appendChild(titleRow);

      const reasonSubtitle = getChangeReasonSubtitle(chg);
      if (reasonSubtitle) {
        selectBtn.appendChild(el("span", "change-item-reason", reasonSubtitle));
      }
    }
    selectBtn.addEventListener("click", function () {
      state.changeDetail.selectedId = chg.id;
      state.changeDetail.evidence = null;
      state.changeDetail.mobileView = "detail";
      updateMasterActiveItemUI(false);
      renderChangeDetailPane(state.changeDetail.currentFiltered, false);
      byId("detail-title").focus();
    });

    card.appendChild(checkBtn);
    card.appendChild(selectBtn);
    return card;
  }

  function buildDetailHeroBox(chg, changeData) {
    const heroBox = el("div", "detail-hero-box");
    heroBox.appendChild(el("span", "detail-hero-label", "THAY ĐỔI"));

    const cType = chg.change_type || "replace";
    const diffRow = el("div", "detail-hero-diff");

    if (cType === "signature_added") {
      const charCount = Number(
        chg.inserted_chars || (typeof chg.modified_text === "string" ? chg.modified_text.length : 0)
      );
      diffRow.classList.add("is-long");
      diffRow.appendChild(
        el(
          "span",
          "detail-hero-single-badge detail-hero-single-ins",
          CHANGE_TYPE_SHORT_LABELS[cType] + " · +" + formatNumberVi(charCount) + " ký tự"
        )
      );
      const previewSegs = truncateDiffSegs(
        buildStyledDiffSegments(String(chg.modified_text || ""), 1, "insert", false),
        120
      );
      if (previewSegs.length > 0) {
        const valWrap = el("span", "detail-hero-side");
        const valSpan = el("span", "detail-hero-value detail-hero-value-b");
        appendDiffSegs(valSpan, previewSegs, null);
        valWrap.appendChild(valSpan);
        diffRow.appendChild(valWrap);
      }
    } else if (cType === "insert" || cType === "page_added") {
      const charCount = Number(
        chg.inserted_chars || (typeof chg.modified_text === "string" ? chg.modified_text.length : 0)
      );
      diffRow.classList.add("is-long");
      diffRow.appendChild(
        el("span", "detail-hero-single-badge detail-hero-single-ins", "+ Thêm mới " + formatNumberVi(charCount) + " ký tự")
      );
      const previewSegs = truncateDiffSegs(
        buildStyledDiffSegments(String(chg.modified_text || ""), 1, "insert", false),
        120
      );
      if (previewSegs.length > 0) {
        const valWrap = el("span", "detail-hero-side");
        const valSpan = el("span", "detail-hero-value detail-hero-value-b");
        appendDiffSegs(valSpan, previewSegs, null);
        valWrap.appendChild(valSpan);
        diffRow.appendChild(valWrap);
      }
    } else if (cType === "delete" || cType === "page_removed") {
      const charCount = Number(
        chg.deleted_chars || (typeof chg.original_text === "string" ? chg.original_text.length : 0)
      );
      diffRow.classList.add("is-long");
      diffRow.appendChild(
        el("span", "detail-hero-single-badge detail-hero-single-del", "− Xoá " + formatNumberVi(charCount) + " ký tự")
      );
      const previewSegs = truncateDiffSegs(
        buildStyledDiffSegments(String(chg.original_text || ""), 1, "delete", false),
        120
      );
      if (previewSegs.length > 0) {
        const valWrap = el("span", "detail-hero-side");
        const valSpan = el("span", "detail-hero-value detail-hero-value-a");
        appendDiffSegs(valSpan, previewSegs, null);
        valWrap.appendChild(valSpan);
        diffRow.appendChild(valWrap);
      }
    } else if (cType === "moved" && !changeData.heroOrigSegs.length && !changeData.heroModSegs.length) {
      diffRow.appendChild(el("span", null, compactSnippet(displayDiffText(chg.original_text || ""), 140)));
    } else {
      const origRawLen = changeData.heroOrigSegs.reduce(function (acc, s) {
        return acc + (s.text ? s.text.length : 0);
      }, 0);
      const modRawLen = changeData.heroModSegs.reduce(function (acc, s) {
        return acc + (s.text ? s.text.length : 0);
      }, 0);
      if (origRawLen + modRawLen > 80 || origRawLen > 50 || modRawLen > 50) {
        diffRow.classList.add("is-long");
      }

      const sideA = el("span", "detail-hero-side");
      sideA.appendChild(el("span", "detail-hero-tag detail-hero-tag-a", "A"));
      const valA = el("span", "detail-hero-value detail-hero-value-a");
      const heroA = truncateDiffSegs(changeData.heroOrigSegs, 140);
      if (heroA.length > 0) {
        appendDiffSegs(valA, heroA, null);
      } else {
        valA.appendChild(el("span", "diff-context", "(không có)"));
      }
      sideA.appendChild(valA);

      const arrowIcon = el("span", "detail-hero-arrow", "→");
      arrowIcon.setAttribute("aria-hidden", "true");

      const sideB = el("span", "detail-hero-side");
      sideB.appendChild(el("span", "detail-hero-tag detail-hero-tag-b", "B"));
      const valB = el("span", "detail-hero-value detail-hero-value-b");
      const heroB = truncateDiffSegs(changeData.heroModSegs, 140);
      if (heroB.length > 0) {
        appendDiffSegs(valB, heroB, null);
      } else {
        valB.appendChild(el("span", "diff-context", "(đã xoá)"));
      }
      sideB.appendChild(valB);

      diffRow.appendChild(sideA);
      diffRow.appendChild(arrowIcon);
      diffRow.appendChild(sideB);
    }

    heroBox.appendChild(diffRow);

    const reasons = Array.isArray(chg.risk_reasons) ? chg.risk_reasons : [];
    const codes = Array.isArray(chg.risk_codes) ? chg.risk_codes : [];
    const isHighRisk = chg.risk_level === "critical" || chg.risk_level === "high";
    const reasonWrap = el("div", "detail-hero-reasons");

    const reasonItems =
      reasons.length > 0
        ? reasons
        : ["Thay đổi định dạng hoặc câu chữ nhỏ chưa kích hoạt cảnh báo rủi ro đặc biệt."];
    reasonItems.forEach(function (reasonText) {
      const p = el("p", "detail-reason-row");
      const icon = el(
        "span",
        "detail-reason-icon" + (isHighRisk && reasonText !== SIGNATURE_APPEARANCE_NOTE ? " is-high" : ""),
        reasonText === SIGNATURE_APPEARANCE_NOTE ? "ℹ" : "!"
      );
      icon.setAttribute("aria-hidden", "true");
      p.appendChild(icon);
      p.appendChild(el("span", null, reasonText));
      reasonWrap.appendChild(p);
    });

    if (codes.length > 0) {
      const codeRow = el("div", "risk-codes-row");
      codes.forEach(function (code) {
        const label = Object.hasOwn(RISK_CODE_LABELS, code) ? RISK_CODE_LABELS[code] :
          code.toLowerCase().replace(/_+/g, " ").trim().replace(/^./u, (letter) => letter.toUpperCase());
        codeRow.appendChild(el("span", "code-pill", label || "Quy tắc khác"));
      });
      reasonWrap.appendChild(codeRow);
    }

    heroBox.appendChild(reasonWrap);
    return heroBox;
  }

  function buildDiffLegend() {
    const legend = el("div", "detail-diff-legend");

    const itemA = el("span", "detail-legend-item");
    itemA.appendChild(el("del", "diff-del", "bị xoá"));
    itemA.appendChild(document.createTextNode(" chỉ có ở A"));

    const itemB = el("span", "detail-legend-item");
    itemB.appendChild(el("ins", "diff-ins", "thêm mới"));
    itemB.appendChild(document.createTextNode(" chỉ có ở B"));

    const itemStrong = el("span", "detail-legend-item");
    itemStrong.appendChild(el("del", "diff-del-strong", "đậm"));
    itemStrong.appendChild(el("ins", "diff-ins-strong", "đậm"));
    itemStrong.appendChild(document.createTextNode(" đúng ký tự khác nhau"));

    legend.appendChild(itemA);
    legend.appendChild(itemB);
    legend.appendChild(itemStrong);
    return legend;
  }

  function openChangeEvidence(entry, parentId) {
    state.changeDetail.evidence = { entry: entry, parentId: parentId };
    state.changeDetail.mobileView = "detail";
    renderChangeDetailPane(state.changeDetail.currentFiltered, false);
    byId("detail-title").focus();
  }

  function buildEvidenceList(entries, parentId) {
    const list = el("ul", "change-evidence-list");
    const wrap = el("div", "change-evidence");
    wrap.appendChild(list);
    let shown = 0;
    const more = el("button", "btn btn-secondary btn-sm");
    more.type = "button";

    function appendBatch(moveFocus) {
      const batch = entries.slice(shown, shown + CHANGES_BATCH_SIZE);
      let firstButton = null;
      batch.forEach(function (entry) {
        const chg = entry.change;
        const row = el("li", "change-evidence-row");
        const label = entry.member ? formatGroupMember(entry) : formatPagePair(chg.page_original, chg.page_modified);
        const open = el("button", "change-evidence-select");
        open.type = "button";
        open.setAttribute("aria-controls", "change-detail-pane");
        open.appendChild(el("span", "change-item-title", label));
        const risk = RISK_LABELS[chg.risk_level] ? chg.risk_level : "low";
        open.appendChild(el("span", "badge risk-" + risk, RISK_LABELS[risk]));
        open.appendChild(el("span", "change-evidence-snippet", formatChangeSummary(chg)));
        open.addEventListener("click", () => openChangeEvidence(entry, parentId));
        row.appendChild(open);
        list.appendChild(row);
        if (!firstButton) firstButton = open;
      });
      shown += batch.length;
      const remaining = entries.length - shown;
      more.textContent = "Hiển thị thêm (còn " + remaining + " mục)";
      more.classList.toggle("hidden", remaining === 0);
      if (moveFocus) firstButton?.focus();
    }

    appendBatch(false);
    more.addEventListener("click", () => appendBatch(true));
    wrap.appendChild(more);
    return wrap;
  }

  function buildWhitespaceDisclosure(entries) {
    const disclosure = el("details", "whitespace-disclosure");
    disclosure.open = state.changeDetail.whitespaceOpen;
    disclosure.appendChild(el("summary", null, entries.length + " khác biệt chỉ do khoảng trắng — đã ẩn"));
    function renderContents() {
      if (disclosure.open && !disclosure.querySelector(".change-evidence")) {
        disclosure.appendChild(buildEvidenceList(entries, null));
      }
    }
    disclosure.addEventListener("toggle", function () {
      if (!disclosure.parentNode) return;
      state.changeDetail.whitespaceOpen = disclosure.open;
      renderContents();
    });
    renderContents();
    return disclosure;
  }

  function renderGroupOverview(body, group) {
    const note = formatPartialPages(group);
    if (note) body.appendChild(el("p", "change-group-note", note));
    const slot = state.changeFilters.page === "all" ? null : Number(state.changeFilters.page);
    const query = state.changeFilters.search.replace(/\u00A0/g, " ").trim().toLowerCase();
    const matching = [];
    const other = [];
    group.entries.forEach(function (entry) {
      (matchesGroupEvidence(entry, slot, query) ? matching : other).push(entry);
    });
    body.appendChild(buildEvidenceList(matching.concat(other), group.id));
  }

  function appendMovePageLinks(body, change) {
    const links = el("div", "detail-footer-actions");
    ["original", "modified"].forEach(function (side) {
      if (findVisualSlotIndexForChange(change, side) < 0) return;
      const label = side === "original" ? "A · Trang nguồn " : "B · Trang đích ";
      const button = el("button", "btn btn-secondary", label + change["page_" + side]);
      button.type = "button";
      button.addEventListener("click", () => jumpToVisualForChange(change, side));
      links.appendChild(button);
    });
    if (links.children.length) body.appendChild(links);
  }

  function renderChangeDetailPane(filteredChanges, noChangesInReport) {
    const workspace = byId("changes-workspace");
    const riskBadge = byId("detail-risk-badge");
    detailSignatureNoteTag?.remove();
    detailSignatureNoteTag = null;
    const counterEl = byId("detail-nav-counter");
    const locationEl = byId("detail-meta-location");
    const titleEl = byId("detail-title");
    const prevBtn = byId("btn-detail-prev");
    const nextBtn = byId("btn-detail-next");
    const reviewBtn = byId("btn-detail-review");
    const jumpVisualBtn = byId("btn-detail-jump-visual");
    const footer = byId("change-detail-footer");
    const body = byId("change-detail-body");
    body.replaceChildren();

    const list = Array.isArray(filteredChanges) ? filteredChanges : [];
    const evidence = state.changeDetail.evidence;
    const whitespaceActive = evidence?.parentId === null;
    workspace.classList.toggle("is-mobile-detail", state.changeDetail.mobileView === "detail" && (list.length > 0 || whitespaceActive));

    if (list.length === 0 && !whitespaceActive) {
      const whitespaceOnly = state.reportItems.whitespace.length > 0 && state.reportItems.main.length === 0;
      riskBadge.className = "badge risk-low hidden";
      riskBadge.textContent = "";
      byId("detail-meta-label").textContent = "Điểm ";
      counterEl.textContent = "0 / 0";
      locationEl.textContent = "";
      titleEl.textContent = whitespaceOnly ? "Khác biệt khoảng trắng theo chế độ Strict" :
        noChangesInReport ? "Không có điểm khác biệt" : "Chưa có điểm nào khớp bộ lọc";
      prevBtn.disabled = true;
      nextBtn.disabled = true;
      reviewBtn.disabled = true;
      reviewBtn.className = "btn btn-primary";
      reviewBtn.setAttribute("aria-pressed", "false");
      reviewBtn.textContent = "Đánh dấu đã xem";
      jumpVisualBtn.disabled = true;
      footer.classList.add("hidden");

      const box = el("div", noChangesInReport ? "empty-box empty-box-safe" : "empty-box");
      if (whitespaceOnly) {
        box.appendChild(el("p", null, "Mở mục khoảng trắng trong danh sách để xem chi tiết từng khác biệt."));
        body.appendChild(box);
        return;
      }
      box.appendChild(
        el("h3", null, noChangesInReport ? "Không có sai khác văn bản nào cần rà soát" : "Chọn một điểm thay đổi để xem chi tiết")
      );
      box.appendChild(
        el(
          "p",
          null,
          noChangesInReport
            ? "Toàn bộ văn bản khớp nhau. Bạn có thể kiểm tra thêm tab Hình ảnh trang hoặc Chữ ẩn & ký tự lạ."
            : "Hãy điều chỉnh bộ lọc ở cột trái để hiển thị các điểm thay đổi."
        )
      );
      body.appendChild(box);
      return;
    }

    let activeIdx = list.findIndex(function (c) {
      return c && c.id === state.changeDetail.selectedId;
    });
    if (activeIdx < 0 && list.length > 0) {
      activeIdx = 0;
      state.changeDetail.selectedId = list[0].id;
    }
    const item = list[activeIdx];
    const entry = evidence && (whitespaceActive || evidence.parentId === item?.id) ? evidence.entry : null;
    const chg = entry?.change || item;
    const group = !whitespaceActive && item?.entries ? item : null;
    const riskLevel = RISK_LABELS[chg.risk_level] ? chg.risk_level : "low";

    riskBadge.className = "badge risk-" + riskLevel;
    riskBadge.textContent = RISK_LABELS[riskLevel];
    if (riskBadge.parentNode) detailSignatureNoteTag = appendSignatureNoteTag(riskBadge.parentNode, chg);
    byId("detail-meta-label").textContent = whitespaceActive ? "Khoảng trắng" : "Điểm ";
    counterEl.textContent = whitespaceActive ? "" : (activeIdx + 1) + " / " + list.length;
    locationEl.textContent = group && !entry ? "" : " · " +
      (entry?.member ? formatGroupMember(entry) : formatPagePair(chg.page_original, chg.page_modified));
    titleEl.textContent = whitespaceActive ? "Khác biệt chỉ do khoảng trắng" : formatChangeTitle(group || chg);

    prevBtn.disabled = whitespaceActive || activeIdx <= 0;
    nextBtn.disabled = whitespaceActive || activeIdx >= list.length - 1;

    footer.classList.remove("hidden");
    const isReviewed = !whitespaceActive && state.reviewedIds.has(item.id);
    reviewBtn.disabled = whitespaceActive;
    reviewBtn.className = isReviewed ? "btn btn-done" : "btn btn-primary";
    reviewBtn.classList.toggle("hidden", whitespaceActive);
    reviewBtn.setAttribute("aria-pressed", isReviewed ? "true" : "false");
    reviewBtn.textContent = isReviewed ? "✓ Đã xem điểm này" : "Đánh dấu đã xem";

    jumpVisualBtn.textContent = isDocxTextOnlyReport() ? "Xem ảnh PDF trả về" : "Xem trên ảnh trang";
    const visualSide = entry?.member && hasPageNumber(entry.member.page_num) ? group.document_side : undefined;
    const canJump = (!group || entry) && chg.change_type !== "moved" && findVisualSlotIndexForChange(chg, visualSide) >= 0;
    jumpVisualBtn.disabled = !canJump;
    jumpVisualBtn.classList.toggle("hidden", !canJump);
    footer.classList.toggle("hidden", whitespaceActive && !canJump);

    if (group && !entry) {
      renderGroupOverview(body, group);
      return;
    }
    if (group) {
      const back = el("button", "btn btn-secondary", "← Các mục trong nhóm");
      back.type = "button";
      back.addEventListener("click", function () {
        state.changeDetail.evidence = null;
        renderChangeDetailPane(list, false);
        body.querySelector(".change-evidence-select")?.focus();
      });
      body.appendChild(back);
    }

    const cType = chg.change_type || "replace";
    const changeData = buildTwoTierChangeData(chg, cType === "replace");

    if (cType === "moved") appendMovePageLinks(body, chg);
    body.appendChild(buildDetailHeroBox(chg, changeData));
    body.appendChild(buildSmartChangeDiffView(chg, changeData));
    body.appendChild(buildDiffLegend());
  }

  function countTextLines(text) {
    if (typeof text !== "string" || text.length === 0) {
      return 0;
    }
    return text.replace(/\r\n/g, "\n").split("\n").length;
  }

  function appendTwoTierSideCore(container, changeData, side) {
    let hasSideContent = false;
    changeData.items.forEach(function (item) {
      if (item.kind === "equal") {
        container.appendChild(document.createTextNode(item.text));
        hasSideContent = true;
      } else {
        const segs = side === "original" ? item.origSegs : item.modSegs;
        if (segs.length > 0) {
          appendDiffSegs(container, segs, null);
          hasSideContent = true;
        }
      }
    });
    if (!hasSideContent) {
      container.appendChild(
        el(
          "span",
          "diff-context",
          side === "original" ? "(Trống — không có ở bản gốc)" : "(Trống — đã bị xoá)"
        )
      );
    }
  }

  function appendTwoTierInlineCore(container, changeData) {
    changeData.items.forEach(function (item) {
      if (item.kind === "equal") {
        container.appendChild(document.createTextNode(item.text));
      } else {
        appendDiffSegs(container, item.origSegs, null);
        appendDiffSegs(container, item.modSegs, null);
      }
    });
  }

  function appendVisualizedBlockLine(container, lineText) {
    if (typeof lineText !== "string" || lineText.length === 0) {
      container.appendChild(document.createTextNode(" "));
      return;
    }
    const chars = Array.from(lineText);
    let buf = "";
    for (let i = 0; i < chars.length; i += 1) {
      const ch = chars[i];
      if (INVISIBLE_CODEPOINT_RE.test(ch)) {
        if (buf) {
          container.appendChild(document.createTextNode(buf));
          buf = "";
        }
        container.appendChild(el("span", "anomaly-invis-mark", formatCodepointGlyph(ch)));
      } else {
        buf += ch === "\u00A0" ? " " : ch;
      }
    }
    if (buf) {
      container.appendChild(document.createTextNode(buf));
    }
  }

  function buildCleanBlockLines(text, kind, isLong, isExpanded) {
    const isInsert = kind === "insert";
    const cls =
      "diff-block-lines " +
      (isInsert ? "diff-block-ins" : "diff-block-del") +
      (isLong ? " detail-scroll-box" + (isExpanded ? " is-expanded" : "") : "");
    const wrap = el("div", cls);
    const normalized = typeof text === "string" ? text.replace(/\r\n/g, "\n") : "";
    const lines = normalized.length > 0 ? normalized.split("\n") : [""];
    const markChar = isInsert ? "+" : "−";

    lines.forEach(function (lineText) {
      const row = el("div", "diff-block-line");
      const mark = el("span", "diff-block-mark", markChar);
      mark.setAttribute("aria-hidden", "true");
      const textNode = el("span", "diff-block-line-text");
      appendVisualizedBlockLine(textNode, lineText);
      row.appendChild(mark);
      row.appendChild(textNode);
      wrap.appendChild(row);
    });
    return wrap;
  }

  function buildCompareEmptySlot(isInsert, charCount, lineCount, hasContext) {
    const slot = el("div", "compare-empty-slot");
    const safeLines = Math.max(1, Number(lineCount) || 1);
    const whereText = hasContext ? "giữa hai đoạn ngữ cảnh trên và dưới." : "tại vị trí này.";
    if (isInsert) {
      slot.appendChild(el("p", "compare-empty-title", "— Không có nội dung tại vị trí này ở Bản gốc —"));
      slot.appendChild(
        el(
          "p",
          "compare-empty-desc",
          "Bản cần kiểm tra đã chèn thêm +" +
            formatNumberVi(charCount) +
            " ký tự (" +
            formatNumberVi(safeLines) +
            " dòng) vào " +
            whereText
        )
      );
    } else {
      slot.appendChild(el("p", "compare-empty-title", "— Nội dung này đã bị xoá khỏi Bản cần kiểm tra —"));
      slot.appendChild(
        el(
          "p",
          "compare-empty-desc",
          "Đã bỏ đi " +
            formatNumberVi(charCount) +
            " ký tự (" +
            formatNumberVi(safeLines) +
            " dòng) " +
            whereText
        )
      );
    }
    return slot;
  }

  function buildCompareContextRow(labelText, contentText, rowModifier) {
    const row = el("div", "compare-row compare-row-context " + rowModifier);
    const cellA = el("div", "compare-ctx-cell compare-ctx-a");
    cellA.appendChild(el("span", "compare-ctx-label", labelText));
    cellA.appendChild(el("p", "compare-ctx-text", contentText));

    const cellB = el("div", "compare-ctx-cell compare-ctx-b");
    cellB.appendChild(el("span", "compare-ctx-label", labelText));
    cellB.appendChild(el("p", "compare-ctx-text", contentText));

    row.appendChild(cellA);
    row.appendChild(cellB);
    return row;
  }

  function bindSyncedDetailScroll(boxA, boxB) {
    if (!boxA || !boxB) {
      return;
    }
    let syncing = false;
    function sync(src, dst) {
      if (syncing) {
        return;
      }
      syncing = true;
      try {
        const srcMax = Math.max(0, (src.scrollHeight || 0) - (src.clientHeight || 0));
        const dstMax = Math.max(0, (dst.scrollHeight || 0) - (dst.clientHeight || 0));
        const nextTop =
          srcMax > 0 && dstMax > 0
            ? Math.round((src.scrollTop / srcMax) * dstMax)
            : src.scrollTop;
        if (dst.scrollTop !== nextTop) {
          dst.scrollTop = nextTop;
        }
      } finally {
        const release = function () {
          syncing = false;
        };
        if (typeof window.requestAnimationFrame === "function") {
          window.requestAnimationFrame(release);
        } else {
          window.setTimeout(release, 0);
        }
      }
    }
    boxA.addEventListener("scroll", function () {
      sync(boxA, boxB);
    });
    boxB.addEventListener("scroll", function () {
      sync(boxB, boxA);
    });
  }

  function buildSmartChangeDiffView(chg, changeData) {
    const section = el("div", "detail-diff-section");
    const cType = chg.change_type || "replace";
    const isInsert = cType === "insert" || cType === "page_added" || cType === "signature_added";
    const isDelete = cType === "delete" || cType === "page_removed";
    const isSingleSide = isInsert || isDelete;
    const isExpanded = state.changeDetail.expandedIds.has(chg.id);
    const data = changeData || buildTwoTierChangeData(chg, !isSingleSide);

    const origText = String(chg.original_text || "");
    const modText = String(chg.modified_text || "");
    const mainText = isInsert ? modText : isDelete ? origText : "";
    const singleCharCount = isInsert
      ? Number(chg.inserted_chars || modText.length)
      : Number(chg.deleted_chars || origText.length);
    const singleLineCount = isSingleSide ? Math.max(1, countTextLines(mainText)) : 0;
    const useBlockLines = isSingleSide && (mainText.length > 120 || singleLineCount >= 3);

    const maxSideLen = isSingleSide ? mainText.length : Math.max(origText.length, modText.length);
    const maxLines = isSingleSide ? singleLineCount : Math.max(countTextLines(origText), countTextLines(modText));
    const isLong = isSingleSide ? maxSideLen > 360 || maxLines > 8 : maxSideLen > 500 || maxLines > 10;

    const ctxBefore = isSingleSide
      ? displayDiffText(chg.context_before || "")
      : (data.contextBeforeRest || "");
    const ctxAfter = isSingleSide
      ? displayDiffText(chg.context_after || "")
      : (data.contextAfterRest || "");
    const hasContext = Boolean(ctxBefore || ctxAfter);

    // Unified view bar for ALL change types (replace, insert, delete, page_added, page_removed)
    const viewBar = el("div", "detail-view-bar");
    viewBar.appendChild(el("span", "detail-view-title", "So sánh trực tiếp Bản gốc (A) và Bản kiểm tra (B)"));

    const viewControls = el("div", "detail-view-controls");
    const toggleGroup = el("div", "detail-view-toggle");
    toggleGroup.setAttribute("role", "group");
    toggleGroup.setAttribute("aria-label", "Chế độ xem chi tiết thay đổi");

    const btnSplit = el(
      "button",
      "btn btn-toggle btn-sm" + (state.changeDetail.viewMode === "split" ? " is-active" : ""),
      "Song song"
    );
    btnSplit.type = "button";
    btnSplit.setAttribute("data-detail-view", "split");
    btnSplit.setAttribute("aria-pressed", state.changeDetail.viewMode === "split" ? "true" : "false");
    btnSplit.addEventListener("click", function () {
      state.changeDetail.viewMode = "split";
      renderChangeDetailPane(state.changeDetail.currentFiltered, false);
    });

    const btnInline = el(
      "button",
      "btn btn-toggle btn-sm" + (state.changeDetail.viewMode === "inline" ? " is-active" : ""),
      "Gộp dòng"
    );
    btnInline.type = "button";
    btnInline.setAttribute("data-detail-view", "inline");
    btnInline.setAttribute("aria-pressed", state.changeDetail.viewMode === "inline" ? "true" : "false");
    btnInline.addEventListener("click", function () {
      state.changeDetail.viewMode = "inline";
      renderChangeDetailPane(state.changeDetail.currentFiltered, false);
    });

    toggleGroup.appendChild(btnSplit);
    toggleGroup.appendChild(btnInline);
    viewControls.appendChild(toggleGroup);

    if (isLong) {
      const expandBtn = el("button", "btn btn-ghost btn-sm detail-expand-btn", isExpanded ? "Thu gọn" : "Mở rộng toàn bộ");
      expandBtn.type = "button";
      expandBtn.setAttribute("data-action", "toggle-detail-expand");
      expandBtn.setAttribute("aria-expanded", isExpanded ? "true" : "false");
      expandBtn.addEventListener("click", function () {
        if (state.changeDetail.expandedIds.has(chg.id)) {
          state.changeDetail.expandedIds.delete(chg.id);
        } else {
          state.changeDetail.expandedIds.add(chg.id);
        }
        renderChangeDetailPane(state.changeDetail.currentFiltered, false);
      });
      viewControls.appendChild(expandBtn);
    }

    viewBar.appendChild(viewControls);
    section.appendChild(viewBar);

    if (state.changeDetail.viewMode === "inline") {
      const inlineBox = el("div", "inline-diff-box");
      if (ctxBefore) {
        const ctxEl = el("div", "inline-ctx-block");
        ctxEl.appendChild(el("span", "compare-ctx-label", "Giống nhau · Ngay trước chỗ đổi"));
        ctxEl.appendChild(el("p", "compare-ctx-text", "…" + ctxBefore));
        inlineBox.appendChild(ctxEl);
      }

      if (isSingleSide && useBlockLines) {
        const blockWrap = el("div", "inline-diff-content");
        blockWrap.appendChild(buildCleanBlockLines(mainText, isInsert ? "insert" : "delete", isLong, isExpanded));
        inlineBox.appendChild(blockWrap);
      } else {
        const content = el(
          "div",
          "inline-diff-content" + (isLong ? " detail-scroll-box" + (isExpanded ? " is-expanded" : "") : "")
        );
        if (isSingleSide) {
          if (mainText) {
            appendDiffSegs(content, buildStyledDiffSegments(mainText, 1, isInsert ? "insert" : "delete", false), null);
          } else {
            content.appendChild(el("span", "diff-context", "(Không có ký tự hiển thị)"));
          }
        } else {
          appendTwoTierInlineCore(content, data);
        }
        inlineBox.appendChild(content);
      }

      if (ctxAfter) {
        const ctxEl = el("div", "inline-ctx-block inline-ctx-block-after");
        ctxEl.appendChild(el("span", "compare-ctx-label", "Giống nhau · Ngay sau chỗ đổi"));
        ctxEl.appendChild(el("p", "compare-ctx-text", ctxAfter + "…"));
        inlineBox.appendChild(ctxEl);
      }

      section.appendChild(inlineBox);
      return section;
    }

    // Split mode (default): 2-column aligned comparison A <-> B for ALL change types
    const pairGrid = el("div", "change-pair-grid compare-align-grid");

    // Row 1: Column Headers with clear status pills
    const headRow = el("div", "compare-row compare-row-header");
    const headA = el("div", "compare-head-cell compare-head-a");
    headA.appendChild(el("span", null, "A · Bản gốc"));
    const statusAText = isInsert
      ? "Không có đoạn này"
      : isDelete
        ? "Đã bị xoá −" + formatNumberVi(singleCharCount) + " ký tự"
        : "Bản gốc";
    const statusAClass = isDelete ? "compare-status-pill compare-status-del" : "compare-status-pill compare-status-neutral";
    headA.appendChild(el("span", statusAClass, statusAText));

    const headB = el("div", "compare-head-cell compare-head-b");
    headB.appendChild(el("span", null, "B · Bản cần kiểm tra"));
    const statusBText = isInsert
      ? "Thêm mới +" + formatNumberVi(singleCharCount) + " ký tự"
      : isDelete
        ? "Không còn ở Bản B"
        : "Bản kiểm tra";
    const statusBClass = isInsert ? "compare-status-pill compare-status-ins" : "compare-status-pill compare-status-neutral";
    headB.appendChild(el("span", statusBClass, statusBText));

    headRow.appendChild(headA);
    headRow.appendChild(headB);
    pairGrid.appendChild(headRow);

    // Row 2: Aligned Context Before (both sides show identical anchor)
    if (ctxBefore) {
      pairGrid.appendChild(buildCompareContextRow("Giống nhau · Ngay trước chỗ đổi", "…" + ctxBefore, "compare-row-before"));
    }

    // Row 3: Direct Diff Comparison Row
    const diffRow = el("div", "compare-row compare-row-diff");
    const cellA = el("div", "compare-diff-cell change-side-orig");
    cellA.setAttribute("data-side-label", "A · Bản gốc");
    const cellB = el("div", "compare-diff-cell change-side-mod");
    cellB.setAttribute("data-side-label", "B · Bản cần kiểm tra");

    if (isInsert) {
      cellA.appendChild(buildCompareEmptySlot(true, singleCharCount, singleLineCount, hasContext));
      if (useBlockLines) {
        cellB.appendChild(buildCleanBlockLines(mainText, "insert", isLong, isExpanded));
      } else {
        const modP = el("p", "change-side-text");
        if (mainText) {
          appendDiffSegs(modP, buildStyledDiffSegments(mainText, 1, "insert", false), null);
        } else {
          modP.appendChild(el("span", "diff-context", "(Không có ký tự hiển thị)"));
        }
        cellB.appendChild(modP);
      }
    } else if (isDelete) {
      if (useBlockLines) {
        cellA.appendChild(buildCleanBlockLines(mainText, "delete", isLong, isExpanded));
      } else {
        const origP = el("p", "change-side-text");
        if (mainText) {
          appendDiffSegs(origP, buildStyledDiffSegments(mainText, 1, "delete", false), null);
        } else {
          origP.appendChild(el("span", "diff-context", "(Không có ký tự hiển thị)"));
        }
        cellA.appendChild(origP);
      }
      cellB.appendChild(buildCompareEmptySlot(false, singleCharCount, singleLineCount, hasContext));
    } else {
      const origContent = el(
        "p",
        "change-side-text" + (isLong ? " detail-scroll-box" + (isExpanded ? " is-expanded" : "") : "")
      );
      appendTwoTierSideCore(origContent, data, "original");
      cellA.appendChild(origContent);

      const modContent = el(
        "p",
        "change-side-text" + (isLong ? " detail-scroll-box" + (isExpanded ? " is-expanded" : "") : "")
      );
      appendTwoTierSideCore(modContent, data, "modified");
      cellB.appendChild(modContent);

      if (isLong) {
        bindSyncedDetailScroll(origContent, modContent);
      }
    }

    diffRow.appendChild(cellA);
    diffRow.appendChild(cellB);
    pairGrid.appendChild(diffRow);

    // Row 4: Aligned Context After (both sides show identical anchor)
    if (ctxAfter) {
      pairGrid.appendChild(buildCompareContextRow("Giống nhau · Ngay sau chỗ đổi", ctxAfter + "…", "compare-row-after"));
    }

    section.appendChild(pairGrid);
    return section;
  }

  function findPageDiffForVisualSlot(slot) {
    if (!slot || !state.report) return null;
    return state.report.page_diffs?.[getIndexedVisualFindings(slot).position] ?? null;
  }

  /* ---------------- Tab 2: Visual Page Diff (ADR-03, Visual.dc.html) ---------------- */
  function getSvgNamespace() {
    // Standard W3C SVG XML namespace URI (read from existing inline <svg> in document)
    const existingSvg = document.querySelector("svg");
    if (existingSvg && typeof existingSvg.namespaceURI === "string" && existingSvg.namespaceURI) {
      return existingSvg.namespaceURI;
    }
    return "http" + "://www.w3.org/2000/svg";
  }

  function normalizeDiffBox(rawBox) {
    if (!rawBox) {
      return null;
    }
    let x0;
    let y0;
    let x1;
    let y1;
    if (Array.isArray(rawBox) && rawBox.length >= 4) {
      x0 = Number(rawBox[0]);
      y0 = Number(rawBox[1]);
      x1 = Number(rawBox[2]);
      y1 = Number(rawBox[3]);
    } else if (typeof rawBox === "object") {
      x0 = Number(rawBox.x0);
      y0 = Number(rawBox.y0);
      x1 = Number(rawBox.x1);
      y1 = Number(rawBox.y1);
    } else {
      return null;
    }
    if (!Number.isFinite(x0) || !Number.isFinite(y0) || !Number.isFinite(x1) || !Number.isFinite(y1)) {
      return null;
    }
    const cx0 = Math.max(0, Math.min(1, Math.min(x0, x1)));
    const cy0 = Math.max(0, Math.min(1, Math.min(y0, y1)));
    const cx1 = Math.max(0, Math.min(1, Math.max(x0, x1)));
    const cy1 = Math.max(0, Math.min(1, Math.max(y0, y1)));
    const sx = Math.max(0, Math.min(1000, Math.round(cx0 * 1000)));
    const sy = Math.max(0, Math.min(1000, Math.round(cy0 * 1000)));
    const sw = Math.max(4, Math.min(1000 - sx, Math.round((cx1 - cx0) * 1000)));
    const sh = Math.max(4, Math.min(1000 - sy, Math.round((cy1 - cy0) * 1000)));
    return {
      x0: cx0,
      y0: cy0,
      x1: cx1,
      y1: cy1,
      x: sx,
      y: sy,
      width: sw,
      height: sh,
    };
  }

  function getNormalizedDiffBoxes(visual) {
    if (!visual || !Array.isArray(visual.diff_boxes)) {
      return [];
    }
    const out = [];
    for (let i = 0; i < visual.diff_boxes.length; i += 1) {
      const box = normalizeDiffBox(visual.diff_boxes[i]);
      if (box) {
        out.push(box);
      }
    }
    return out;
  }

  function describeBoxPosition(box) {
    const midY = (box.y0 + box.y1) / 2;
    const midX = (box.x0 + box.x1) / 2;
    const vertical = midY < 0.33 ? "Đầu trang" : midY <= 0.67 ? "Giữa trang" : "Cuối trang";
    const horizontal = midX < 0.35 ? "bên trái" : midX <= 0.65 ? "giữa" : "bên phải";
    return vertical + " · " + horizontal;
  }

  function syncVisualBoxSelectionUI() {
    const sel = state.visual.selectedBoxIdx;
    const stage = byId("visual-stage");
    stage.querySelectorAll(".visual-bbox-rect").forEach(function (rect) {
      const idx = Number(rect.getAttribute("data-box-index"));
      const isSelected = sel !== null && sel !== undefined && idx === sel;
      rect.classList.toggle("bx-sel", isSelected);
      if (rect.getAttribute("role") === "button") {
        rect.setAttribute("aria-pressed", isSelected ? "true" : "false");
      }
    });

    const regionsList = byId("visual-regions-list");
    regionsList.querySelectorAll("[data-visual-box-idx]").forEach(function (btn) {
      const idx = Number(btn.getAttribute("data-visual-box-idx"));
      const isSelected = sel !== null && sel !== undefined && idx === sel;
      btn.classList.toggle("reg-on", isSelected);
      btn.setAttribute("aria-pressed", isSelected ? "true" : "false");
    });
  }

  function toggleVisualBoxSelection(boxIdx) {
    state.visual.selectedBoxIdx = state.visual.selectedBoxIdx === boxIdx ? null : boxIdx;
    syncVisualBoxSelectionUI();
  }

  function buildVisualBboxSvg(boxes, kind, interactive) {
    if (!Array.isArray(boxes) || boxes.length === 0) {
      return null;
    }
    const svgNs = getSvgNamespace();
    const svg = document.createElementNS(svgNs, "svg");
    svg.setAttribute("class", "visual-bbox-svg" + (interactive ? " is-interactive" : ""));
    svg.setAttribute("viewBox", "0 0 1000 1000");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", interactive ? "false" : "true");

    const safeKind = kind === "del" || kind === "ins" ? kind : "mod";

    boxes.forEach(function (box, idx) {
      const rect = document.createElementNS(svgNs, "rect");
      const isSelected = state.visual.selectedBoxIdx === idx;
      rect.setAttribute("x", String(box.x));
      rect.setAttribute("y", String(box.y));
      rect.setAttribute("width", String(box.width));
      rect.setAttribute("height", String(box.height));
      rect.setAttribute("rx", "4");
      rect.setAttribute("data-box-index", String(idx));
      rect.setAttribute(
        "class",
        "visual-bbox-rect bx-" + safeKind + (isSelected ? " bx-sel" : "")
      );

      if (interactive) {
        rect.setAttribute("role", "button");
        rect.setAttribute("tabindex", "0");
        rect.setAttribute("aria-pressed", isSelected ? "true" : "false");
        rect.setAttribute(
          "aria-label",
          "Vùng khác biệt hình ảnh V" + (idx + 1) + " (" + describeBoxPosition(box) + ")"
        );
        rect.addEventListener("click", function (event) {
          event.stopPropagation();
          toggleVisualBoxSelection(idx);
        });
        rect.addEventListener("keydown", function (event) {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            event.stopPropagation();
            toggleVisualBoxSelection(idx);
          }
        });
      }

      svg.appendChild(rect);
    });

    return svg;
  }

  function indexVisualFindings(report, items) {
    const previewOnly = isDocxTextOnlyReport();
    const positions = indexPageSlots(report.page_diffs || []);
    const pages = new Map();
    const originalChanges = new Map();
    const modifiedChanges = new Map();
    const groupedChanges = new Map();
    const originalAnomalies = new Map();
    const modifiedAnomalies = new Map();
    const whitespaceSlots = new Set();
    items.whitespace.forEach(({ slots }) => slots.forEach((slot) => whitespaceSlots.add(slot)));
    function append(index, key, item) {
      if (!hasPageNumber(key)) return;
      if (!index.has(key)) index.set(key, []);
      index.get(key).push(item);
    }
    items.main.forEach(function (chg, idx) {
      const num = idx + 1;
      if (chg.entries) {
        const seen = new Set();
        chg.entries.forEach(function (entry) {
          entry.slots.forEach(function (position) {
            if (seen.has(position)) return;
            seen.add(position);
            append(groupedChanges, position, { chg, num, evidence: entry });
          });
        });
        return;
      }
      const item = { chg, num };
      append(modifiedChanges, chg.page_modified, item);
      if (!previewOnly && (chg.change_type === "moved" || !hasPageNumber(chg.page_modified))) {
        append(originalChanges, chg.page_original, item);
      }
    });
    const anomalies = Array.isArray(report.anomalies) ? report.anomalies : [];
    anomalies.forEach(function (anomaly, order) {
      if (!hasAnomalyPage(anomaly)) return;
      const item = { anomaly, order };
      if (anomaly.document_side !== "original") {
        append(modifiedAnomalies, anomaly.page_num, item);
      } else if (!previewOnly) {
        append(originalAnomalies, anomaly.page_num, item);
      }
    });
    return {
      positions, pages, originalChanges, modifiedChanges, groupedChanges, originalAnomalies, modifiedAnomalies,
      whitespaceSlots,
    };
  }

  function getIndexedVisualFindings(page) {
    const index = state.visualFindings;
    const { page_original: orig, page_modified: mod } = page;
    const key = visualKey(orig, mod);
    if (index.pages.has(key)) return index.pages.get(key);

    // Hybrid previews can introduce new page pairs as images load.
    const position = index.positions.pair.get(key) ?? index.positions.modified.get(mod);
    const changes = (index.originalChanges.get(orig) || []).concat(
      index.modifiedChanges.get(mod) || [], index.groupedChanges.get(position) || []
    );
    const anomalies = (index.originalAnomalies.get(orig) || []).concat(index.modifiedAnomalies.get(mod) || []);
    const findings = {
      position,
      pageChanges: Array.from(new Set(changes)).sort((a, b) => a.num - b.num),
      pageAnomalies: anomalies.sort((a, b) => a.order - b.order).map((item) => item.anomaly),
      hasWhitespace: index.whitespaceSlots.has(position),
    };
    index.pages.set(key, findings);
    return findings;
  }

  function getChangesForVisualPage(page) {
    return getIndexedVisualFindings(page).pageChanges;
  }

  function openChangeDetail(chg, evidence, parentId = chg?.id) {
    if (!chg) {
      return;
    }
    // Ensure selected change is visible even if Focus Mode / search / page filter would hide it
    const risk = state.changeFilters.risk;
    if (
      (risk === "important" && chg.risk_level !== "critical" && chg.risk_level !== "high") ||
      (risk !== "all" && risk !== "important" && chg.risk_level !== risk)
    ) {
      state.changeFilters.risk = "all";
    }
    state.changeFilters.page = "all";
    state.changeFilters.search = "";
    state.changeFilters.onlyUnreviewed = false;
    byId("filter-change-page").value = "all";
    byId("filter-change-search").value = "";
    state.changeDetail.selectedId = chg.id;
    state.changeDetail.evidence = evidence ? { parentId, entry: evidence } : null;
    if (parentId === null) state.changeDetail.whitespaceOpen = true;
    state.changeDetail.mobileView = "detail";
    syncRiskFilterChipUI();
    activateTab("tab-changes");
    renderChangesTab();
    byId("detail-title").focus();
  }

  function openAnomalyDetail(anom) {
    if (!anom) {
      return;
    }
    state.anomalyFilters.side = "all";
    state.anomalyFilters.type = "all";
    byId("filter-anomaly-side").value = "all";
    byId("filter-anomaly-type").value = "all";
    state.anomalyDetail.selectedId = anom.id;
    state.anomalyDetail.mobileView = "detail";
    activateTab("tab-anomalies");
    renderAnomaliesTab();
    byId("anomaly-detail-title").focus();
  }

  function getVisualPageFindings(page, visual, previewOnlyMode) {
    const visualBoxes = previewOnlyMode ? [] : getNormalizedDiffBoxes(visual);
    const { pageChanges, pageAnomalies, hasWhitespace } = getIndexedVisualFindings(page);
    const totalRegions = visualBoxes.length + pageChanges.length + pageAnomalies.length;
    const label = previewOnlyMode ? [
      pageChanges.length ? pageChanges.length + " thay đổi chữ" : "",
      pageAnomalies.length ? pageAnomalies.length + " bất thường" : "",
    ].filter(Boolean).join(", ") : totalRegions + " vùng khác biệt";
    return { visualBoxes, pageChanges, pageAnomalies, hasWhitespace, totalRegions, label };
  }

  function renderVisualRegionsSidebar(page, visual, findings, previewOnlyMode) {
    const titleEl = byId("visual-regions-title");
    const hintEl = byId("visual-regions-hint");
    const listEl = byId("visual-regions-list");
    listEl.replaceChildren();

    if (!page) {
      titleEl.textContent = "Vùng khác biệt";
      hintEl.textContent = "Không có trang đang chọn.";
      return;
    }

    const pageLabel = formatPagePair(page.page_original, page.page_modified);
    const { visualBoxes, pageChanges, pageAnomalies, hasWhitespace, totalRegions, label } = findings;
    titleEl.textContent = pageLabel + " · " + (label || "Không có thay đổi chữ");
    hintEl.textContent = previewOnlyMode
      ? "Bấm một mục để chuyển tới vị trí chi tiết tương ứng."
      : "Bấm một vùng để làm nổi trên ảnh.";

    if (totalRegions === 0) {
      let msg = "Trang này chưa ghi nhận vùng khác biệt nào.";
      if (previewOnlyMode) {
        const pageDiff = findPageDiffForVisualSlot(page);
        const hasWsOnly = hasWhitespace || Number(pageDiff?.change_count || 0) > 0;
        msg = hasWsOnly
          ? "Trang này không có thay đổi nội dung (chỉ có khác biệt khoảng trắng/định dạng)."
          : "Trang này không có thay đổi văn bản nào.";
      } else if (!visual) {
        msg = "Chưa tải ảnh trang này — bấm 'Tải ảnh trang này' để kiểm tra khác biệt hình ảnh.";
      }
      listEl.appendChild(el("p", "visual-regions-empty", msg));
      return;
    }

    const fragment = document.createDocumentFragment();

    // 1. Visual diff boxes (V1..Vk)
    if (visualBoxes.length > 0) {
      fragment.appendChild(el("div", "visual-regions-group-label", "Vùng hình ảnh (" + visualBoxes.length + ")"));
      visualBoxes.forEach(function (box, idx) {
        const isSelected = state.visual.selectedBoxIdx === idx;
        const btn = el("button", "reg" + (isSelected ? " reg-on" : ""));
        btn.type = "button";
        btn.setAttribute("data-visual-box-idx", String(idx));
        btn.setAttribute("aria-pressed", isSelected ? "true" : "false");

        btn.appendChild(el("span", "reg-n", "V" + (idx + 1)));
        const body = el("span", "reg-body");
        body.appendChild(el("span", "reg-title", "Vùng khác biệt hình ảnh V" + (idx + 1)));
        body.appendChild(
          el("span", "reg-note", describeBoxPosition(box) + " — chỉ khác biệt theo điểm ảnh trên trang.")
        );
        btn.appendChild(body);
        btn.addEventListener("click", function () {
          toggleVisualBoxSelection(idx);
        });
        fragment.appendChild(btn);
      });
    }

    // 2. Text changes on this page
    if (pageChanges.length > 0) {
      fragment.appendChild(el("div", "visual-regions-group-label", "Thay đổi văn bản (" + pageChanges.length + ")"));
      pageChanges.forEach(function (entry) {
        const chg = entry.chg;
        const riskLevel = RISK_LABELS[chg.risk_level] ? chg.risk_level : "low";
        const card = el("div", "reg-card");

        const openBtn = el("button", "reg");
        openBtn.type = "button";
        openBtn.setAttribute("data-action", "visual-open-change");
        openBtn.setAttribute("data-change-id", chg.id);

        openBtn.appendChild(el("span", "reg-n r-" + riskLevel, String(entry.num)));
        const body = el("span", "reg-body");
        if (chg.entries || chg.change_type === "moved" || chg.change_type === "signature_added") {
          body.appendChild(el("span", "reg-title", formatChangeTitle(chg)));
          body.appendChild(buildMasterPreviewRow(chg));
        } else {
          const contentTitle = buildMasterPreviewRow(chg);
          contentTitle.className = "reg-title chg";
          body.appendChild(contentTitle);
          const reasonSubtitle = getChangeReasonSubtitle(chg);
          if (reasonSubtitle) {
            body.appendChild(el("span", "reg-note", reasonSubtitle));
          }
        }
        openBtn.appendChild(body);
        openBtn.addEventListener("click", function () {
          openChangeDetail(chg, entry.evidence);
        });

        card.appendChild(openBtn);
        fragment.appendChild(card);
      });
    }

    // 3. Hidden text / invisible character anomalies on this page
    if (pageAnomalies.length > 0) {
      fragment.appendChild(el("div", "visual-regions-group-label", "Chữ ẩn & ký tự lạ (" + pageAnomalies.length + ")"));
      pageAnomalies.forEach(function (anom) {
        const btn = el("button", "reg reg-anomaly");
        btn.type = "button";
        btn.setAttribute("data-action", "visual-open-anomaly");
        btn.setAttribute("data-anomaly-id", anom.id);

        btn.appendChild(el("span", "reg-n reg-n-warn", "!"));
        const body = el("span", "reg-body");
        body.appendChild(el("span", "reg-title", ANOMALY_TYPE_LABELS[anom.anomaly_type] || anom.anomaly_type));
        body.appendChild(el("span", "reg-note", "Không nhìn thấy trên ảnh. Xem tab Chữ ẩn & ký tự lạ."));
        btn.appendChild(body);
        btn.addEventListener("click", function () {
          openAnomalyDetail(anom);
        });
        fragment.appendChild(btn);
      });
    }

    listEl.appendChild(fragment);
  }

  function syncVisualZoomUI() {
    const zoom = state.visual.zoomMode || "fit";
    const stage = byId("visual-stage");
    stage.setAttribute("data-visual-zoom", zoom);

    const resetBtn = byId("btn-visual-zoom-reset");
    const outBtn = byId("btn-visual-zoom-out");
    const inBtn = byId("btn-visual-zoom-in");
    const isFit = zoom === "fit";

    resetBtn.classList.toggle("is-active", isFit);
    resetBtn.setAttribute("aria-pressed", isFit ? "true" : "false");
    resetBtn.textContent = isFit ? "Vừa khung" : zoom + "%";
    resetBtn.setAttribute("aria-label", isFit ? "Đang hiển thị vừa khung" : "Đặt lại vừa khung");
    outBtn.disabled = zoom === VISUAL_ZOOM_LEVELS[0];
    inBtn.disabled = zoom === VISUAL_ZOOM_LEVELS[VISUAL_ZOOM_LEVELS.length - 1];
  }

  function stepVisualZoom(delta) {
    const current = state.visual.zoomMode || "fit";
    let baseIdx = VISUAL_ZOOM_LEVELS.indexOf(current);
    if (baseIdx < 0) {
      baseIdx = VISUAL_ZOOM_LEVELS.indexOf("100");
    }
    const nextIdx = Math.max(0, Math.min(VISUAL_ZOOM_LEVELS.length - 1, baseIdx + delta));
    state.visual.zoomMode = VISUAL_ZOOM_LEVELS[nextIdx];
    syncVisualZoomUI();
  }

  function buildCurtainCard(origPaneTitle, origSrc, modSrc, page, boxes) {
    const card = el("article", "curtain-card");
    const header = el("div", "curtain-header");
    header.appendChild(el("span", null, origPaneTitle + " ↔ B · Bản cần kiểm tra"));

    const rawCurtain = state.visual.curtainPos;
    const parsedCurtain =
      rawCurtain !== null && rawCurtain !== undefined && Number.isFinite(Number(rawCurtain))
        ? Number(rawCurtain)
        : 50;
    const pctInitial = Math.max(0, Math.min(100, Math.round(parsedCurtain)));
    const controls = el("div", "curtain-controls");
    const pctBadge = el("span", "code-pill tabular-nums", pctInitial + "% Gốc · " + (100 - pctInitial) + "% Trả về");
    pctBadge.id = "curtain-pct-badge";
    controls.appendChild(pctBadge);

    const snapSpecs = [
      { label: "0% Trả về", val: 0 },
      { label: "50% Chia đôi", val: 50 },
      { label: "100% Gốc", val: 100 },
    ];

    const viewport = el("div", "curtain-viewport");
    const stageEl = el("div", "curtain-stage");
    stageEl.setAttribute("data-curtain", String(pctInitial));

    const modImg = document.createElement("img");
    modImg.className = "visual-img curtain-img-mod";
    modImg.src = modSrc;
    modImg.alt = "Ảnh trang Bản PDF Trả về " + formatPagePair(page.page_original, page.page_modified);

    const origImg = document.createElement("img");
    origImg.className = "visual-img curtain-img-orig";
    origImg.src = origSrc;
    origImg.alt = "Ảnh trang " + origPaneTitle + " " + formatPagePair(page.page_original, page.page_modified);

    const divider = el("div", "curtain-divider");
    divider.setAttribute("aria-hidden", "true");
    const handle = el("span", "curtain-handle", "↔");
    handle.setAttribute("aria-hidden", "true");
    divider.appendChild(handle);

    const leftTag = el("span", "curtain-tag curtain-tag-left", origPaneTitle);
    const rightTag = el("span", "curtain-tag curtain-tag-right", "B · Bản kiểm tra");

    const slider = document.createElement("input");
    slider.id = "curtain-slider";
    slider.className = "curtain-range-overlay";
    slider.type = "range";
    slider.setAttribute("min", "0");
    slider.setAttribute("max", "100");
    slider.setAttribute("step", "1");
    slider.value = String(pctInitial);
    slider.setAttribute("aria-label", "Kéo màn so sánh Bản Gốc và Bản Trả về");

    function applyCurtainPosition(rawVal) {
      const pct = Math.max(0, Math.min(100, Math.round(Number(rawVal) || 0)));
      state.visual.curtainPos = pct;
      stageEl.setAttribute("data-curtain", String(pct));
      slider.value = String(pct);
      pctBadge.textContent = pct + "% Gốc · " + (100 - pct) + "% Trả về";
    }

    slider.addEventListener("input", function () {
      applyCurtainPosition(slider.value);
    });
    slider.addEventListener("change", function () {
      applyCurtainPosition(slider.value);
    });

    snapSpecs.forEach(function (spec) {
      const snapBtn = el("button", "btn btn-ghost btn-sm", spec.label);
      snapBtn.type = "button";
      snapBtn.setAttribute("data-curtain-snap", String(spec.val));
      snapBtn.addEventListener("click", function () {
        applyCurtainPosition(spec.val);
      });
      controls.appendChild(snapBtn);
    });

    header.appendChild(controls);
    stageEl.appendChild(modImg);
    stageEl.appendChild(origImg);
    const bboxSvg = buildVisualBboxSvg(boxes, "mod", false);
    if (bboxSvg) {
      stageEl.appendChild(bboxSvg);
    }
    stageEl.appendChild(divider);
    stageEl.appendChild(leftTag);
    stageEl.appendChild(rightTag);
    stageEl.appendChild(slider);
    viewport.appendChild(stageEl);

    const bar = el("div", "curtain-slider-bar");
    bar.appendChild(el("span", null, "← Kéo sang trái để xem B · Bản kiểm tra (0%)"));
    bar.appendChild(el("span", null, "Kéo sang phải để xem A · Bản gốc (100%) →"));

    card.appendChild(header);
    card.appendChild(viewport);
    card.appendChild(bar);
    return card;
  }

  function renderVisualTab() {
    if (!state.report) return;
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
    syncVisualZoomUI();

    byId("btn-visual-layout-tri").classList.toggle("is-active", state.visual.layout === "tri");
    byId("btn-visual-layout-tri").setAttribute("aria-pressed", state.visual.layout === "tri" ? "true" : "false");
    byId("btn-visual-layout-overlay").classList.toggle("is-active", state.visual.layout === "overlay");
    byId("btn-visual-layout-overlay").setAttribute("aria-pressed", state.visual.layout === "overlay" ? "true" : "false");
    byId("btn-visual-layout-curtain").classList.toggle("is-active", state.visual.layout === "curtain");
    byId("btn-visual-layout-curtain").setAttribute("aria-pressed", state.visual.layout === "curtain" ? "true" : "false");

    if (pageDiffs.length === 0) {
      loadBtn.disabled = true;
      stage.appendChild(el("div", "empty-box", "Không có trang PDF để hiển thị ảnh."));
      renderVisualRegionsSidebar(null, null, null, previewOnlyMode);
      return;
    }

    const safeSlot = Math.max(0, Math.min(state.visual.slotIndex, pageDiffs.length - 1));
    state.visual.slotIndex = safeSlot;
    byId("select-visual-page").value = String(safeSlot);

    let selectedFindings;
    pageDiffs.forEach(function (pd, idx) {
      const vp = state.visualMap.get(visualKey(pd.page_original, pd.page_modified));
      const baseLabel = formatVisualChipLabel(pd, idx, previewOnlyMode);
      const findings = getVisualPageFindings(pd, vp, previewOnlyMode);
      if (idx === safeSlot) selectedFindings = findings;
      const hasDiff = findings.totalRegions > 0 || (!previewOnlyMode &&
        (hasVisualDifference(vp) || vp?.size_mismatch || pd.status !== "matched"));
      const subLabel = findings.totalRegions > 0 ? findings.label : hasDiff ? "Có đổi" : "";
      const chip = el("button", "page-chip" + (hasDiff ? " has-diff" : "") + (idx === safeSlot ? " is-active" : ""));
      chip.type = "button";
      chip.setAttribute("aria-pressed", idx === safeSlot ? "true" : "false");
      chip.appendChild(el("span", null, baseLabel));
      if (subLabel) {
        chip.appendChild(el("span", "page-chip-sub", "· " + subLabel));
      }
      if (hasDiff) {
        chip.setAttribute("aria-label", baseLabel + (subLabel ? " · " + subLabel : " · Có thay đổi"));
      }
      chip.addEventListener("click", function () {
        state.visual.slotIndex = idx;
        state.visual.selectedBoxIdx = null;
        state.visual.errorMessage = null;
        renderVisualTab();
      });
      chipsContainer.appendChild(chip);
    });

    const page = pageDiffs[safeSlot];
    const key = visualKey(page.page_original, page.page_modified);
    const visual = state.visualMap.get(key) || null;
    const boxes = selectedFindings.visualBoxes;
    const isLoadingThis = state.visualRequests.has(key);

    if (state.visual.selectedBoxIdx !== null && state.visual.selectedBoxIdx >= boxes.length) {
      state.visual.selectedBoxIdx = null;
    }

    loadBtn.disabled = isLoadingThis;
    if (previewOnlyMode) {
      loadBtn.textContent = isLoadingThis
        ? "Đang tải ảnh xem trước..."
        : visual && visual.modified_png_b64
          ? "Tải lại ảnh xem trước"
          : "Tải ảnh xem trước trang này";
    } else {
      loadBtn.textContent = isLoadingThis
        ? "Đang dựng ảnh..."
        : visual && (visual.diff_png_b64 || visual.original_png_b64 || visual.modified_png_b64)
          ? "Tải lại ảnh"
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
      if (boxes.length > 0) {
        statusStrip.appendChild(el("span", "page-summary-metric tabular-nums", "Số vùng biến đổi: " + boxes.length));
      }
      if (visual.size_mismatch) {
        statusStrip.appendChild(el("span", "badge risk-high", "Khác kích thước trang"));
      }
    } else {
      statusStrip.appendChild(el("span", "page-summary-metric", "Chưa tải ảnh trực quan cho trang này."));
    }

    const pageDiff = findPageDiffForVisualSlot(page);
    if (pageDiff) {
      if (previewOnlyMode) {
        const pageTextChangesCount = selectedFindings.pageChanges.length;
        if (pageTextChangesCount > 0) {
          statusStrip.appendChild(
            el("span", "page-summary-metric tabular-nums", "Văn bản: " + pageTextChangesCount + " thay đổi chữ")
          );
        } else if (pageDiff.exact_match === true) {
          statusStrip.appendChild(el("span", "page-summary-metric", "Văn bản: Khớp 100%"));
        } else if (Number(pageDiff.change_count || 0) > 0) {
          statusStrip.appendChild(
            el("span", "page-summary-metric", "Văn bản: Không đổi nội dung (chỉ khác khoảng trắng)")
          );
        }
      } else if (pageDiff.exact_match === true) {
        statusStrip.appendChild(el("span", "page-summary-metric", "Văn bản: Khớp 100%"));
      } else if (
        Number(pageDiff.change_count || 0) > 0 ||
        Number(pageDiff.deleted_chars || 0) > 0 ||
        Number(pageDiff.inserted_chars || 0) > 0
      ) {
        statusStrip.appendChild(
          el(
            "span",
            "page-summary-metric tabular-nums",
            "Văn bản: " +
              Number(pageDiff.change_count || 0) +
              " đổi (−" +
              formatNumberVi(pageDiff.deleted_chars || 0) +
              " / +" +
              formatNumberVi(pageDiff.inserted_chars || 0) +
              " ký tự)"
          )
        );
      }
      if (pageDiff.extraction_method_original || pageDiff.extraction_method_modified) {
        const origExt = EXTRACTION_LABELS[pageDiff.extraction_method_original] || "—";
        const modExt = EXTRACTION_LABELS[pageDiff.extraction_method_modified] || "—";
        statusStrip.appendChild(
          el("span", "page-summary-metric", "Trích xuất: Gốc " + origExt + " · Trả về " + modExt)
        );
      }
    }

    renderVisualRegionsSidebar(page, visual, selectedFindings, previewOnlyMode);

    if (state.visual.errorMessage) {
      const errBox = el("div", "warning-banner", state.visual.errorMessage);
      stage.appendChild(errBox);
    }

    if (isLoadingThis) {
      const loadingBox = el("div", "visual-placeholder");
      loadingBox.appendChild(el("div", "spinner"));
      loadingBox.appendChild(
        el("h3", null, previewOnlyMode ? "Đang dựng ảnh xem trước PDF trả về..." : "Đang dựng ảnh trang để đối chiếu...")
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
      const previewTitle = "B · Xem trước Bản PDF Trả về — Trang " + (page.page_modified ?? "—");
      singleGrid.appendChild(
        buildVisualCard(previewTitle, modSrc, "Ảnh xem trước " + formatPagePair(page.page_original, page.page_modified), [], "ins", "b")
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
      const triggerBtn = el("button", "btn btn-primary", "Tải ảnh trang này");
      triggerBtn.type = "button";
      triggerBtn.addEventListener("click", function () {
        loadVisualPageOnDemand(page);
      });
      placeholder.appendChild(triggerBtn);
      stage.appendChild(placeholder);
      return;
    }

    const origPaneTitle = hybridMode ? "A · Word đã chuyển sang PDF" : "A · Bản gốc";

    if (state.visual.layout === "curtain") {
      if (!origSrc || !modSrc) {
        const notice = el("div", "empty-box");
        notice.appendChild(el("h3", null, "Chế độ kéo màn cần đủ cả 2 ảnh"));
        notice.appendChild(
          el(
            "p",
            null,
            "Chế độ kéo màn cần đồng thời cả ảnh Bản Gốc và Bản Trả về. Hãy chuyển sang chế độ Song song hoặc Chồng lớp."
          )
        );
        stage.appendChild(notice);
        return;
      }
      stage.appendChild(buildCurtainCard(origPaneTitle, origSrc, modSrc, page, boxes));
      return;
    }

    if (state.visual.layout === "overlay") {
      const singleGrid = el("div", "visual-grid visual-grid-single");
      if (diffSrc) {
        singleGrid.appendChild(
          buildVisualCard(
            "A và B chồng lên nhau",
            diffSrc,
            "Ảnh chồng lớp khác biệt " + formatPagePair(page.page_original, page.page_modified),
            boxes,
            "mod",
            "mod"
          )
        );
      } else if (modSrc) {
        singleGrid.appendChild(
          buildVisualCard(
            "B · Bản cần kiểm tra",
            modSrc,
            "Ảnh trang Bản PDF Trả về " + formatPagePair(page.page_original, page.page_modified),
            boxes,
            "ins",
            "b"
          )
        );
      } else if (origSrc) {
        singleGrid.appendChild(
          buildVisualCard(
            origPaneTitle,
            origSrc,
            "Ảnh trang " + origPaneTitle + " " + formatPagePair(page.page_original, page.page_modified),
            boxes,
            "del",
            "a"
          )
        );
      }
      stage.appendChild(singleGrid);
      return;
    }

    // Side-by-side layout ("tri" -> Song song A & B cỡ lớn, fallback if only 1 side or diff_png_b64)
    const cards = [];
    if (origSrc) {
      cards.push(
        buildVisualCard(
          origPaneTitle,
          origSrc,
          "Ảnh trang " + origPaneTitle + " " + formatPagePair(page.page_original, page.page_modified),
          boxes,
          "del",
          "a"
        )
      );
    }
    if (modSrc) {
      cards.push(
        buildVisualCard(
          "B · Bản cần kiểm tra",
          modSrc,
          "Ảnh trang Bản PDF Trả về " + formatPagePair(page.page_original, page.page_modified),
          boxes,
          "ins",
          "b"
        )
      );
    }
    if (cards.length === 0 && diffSrc) {
      cards.push(
        buildVisualCard(
          "A và B chồng lên nhau",
          diffSrc,
          "Ảnh chồng lớp khác biệt " + formatPagePair(page.page_original, page.page_modified),
          boxes,
          "mod",
          "mod"
        )
      );
    }

    const grid = el("div", cards.length <= 1 ? "visual-grid visual-grid-single" : "visual-grid");
    cards.forEach(function (card) {
      grid.appendChild(card);
    });
    stage.appendChild(grid);
  }

  function buildVisualCard(title, dataUrl, altText, boxes, boxKind, titleTone) {
    const card = el("figure", "visual-card");
    const header = el("figcaption", "visual-card-header");
    const titleClass =
      titleTone === "a"
        ? "visual-card-title-a"
        : titleTone === "b"
          ? "visual-card-title-b"
          : "visual-card-title-mod";
    header.appendChild(el("span", titleClass, title));

    const zoomBtn = el("button", "btn btn-ghost btn-sm", "Phóng to");
    zoomBtn.type = "button";
    zoomBtn.setAttribute("aria-label", "Phóng to " + title);
    zoomBtn.addEventListener("click", function () {
      openImageModal(title, dataUrl, altText, boxes, boxKind);
    });
    header.appendChild(zoomBtn);

    const viewport = el("div", "visual-img-viewport");
    const wrap = el("div", "visual-img-wrap");

    const btn = el("button", "visual-img-btn");
    btn.type = "button";
    btn.setAttribute("aria-label", "Mở ảnh phóng to " + title);

    const img = document.createElement("img");
    img.className = "visual-img";
    img.src = dataUrl;
    img.alt = altText;
    btn.appendChild(img);

    btn.addEventListener("click", function () {
      openImageModal(title, dataUrl, altText, boxes, boxKind);
    });

    wrap.appendChild(btn);

    const bboxSvg = buildVisualBboxSvg(boxes, boxKind, true);
    if (bboxSvg) {
      wrap.appendChild(bboxSvg);
    }

    viewport.appendChild(wrap);
    card.appendChild(header);
    card.appendChild(viewport);
    return card;
  }

  /* ---------------- Lightbox Modal ---------------- */
  function setModalBoxes(img, boxes, boxKind) {
    const old = state.modalBboxSvg;
    if (old && typeof old.remove === "function") {
      old.remove();
    }
    state.modalBboxSvg = null;
    const frame = img && img.parentNode;
    const svg = frame ? buildVisualBboxSvg(boxes, boxKind, false) : null;
    if (svg) {
      frame.appendChild(svg);
      state.modalBboxSvg = svg;
    }
  }

  function openImageModal(title, dataUrl, altText, boxes, boxKind) {
    state.lastFocusedBeforeModal = document.activeElement;
    const modal = byId("image-modal");
    byId("image-modal-title").textContent = title;
    const img = byId("image-modal-img");
    img.src = dataUrl;
    img.alt = altText;
    setModalBoxes(img, boxes, boxKind);
    modal.classList.remove("hidden");
    byId("btn-close-modal").focus();
  }

  function closeImageModal() {
    const modal = byId("image-modal");
    if (modal.classList.contains("hidden")) {
      return;
    }
    modal.classList.add("hidden");
    const img = byId("image-modal-img");
    img.removeAttribute("src");
    setModalBoxes(img, null);
    if (state.lastFocusedBeforeModal && typeof state.lastFocusedBeforeModal.focus === "function") {
      state.lastFocusedBeforeModal.focus();
    }
  }

  /* ---------------- Tab 4: Hidden Text & Unicode Anomalies (Master/Detail) ---------------- */
  function hasAnomalyPage(anom) {
    // Older reports used logical page 1 for Word-only types and unlocated amounts.
    return anom && hasPageNumber(anom.page_num) && !/^docx_/.test(anom.anomaly_type) &&
      anom.amount_words?.location_kind !== "word_text";
  }

  function formatAnomalyLocationShort(anom, meta) {
    if (!anom) {
      return "—";
    }
    const sideTag = anom.document_side === "original" ? "A" : "B";
    return sideTag + " · " + formatAnomalyPage(anom, meta);
  }

  function formatAnomalyPage(anom, meta) {
    const kind = anom.amount_words?.location_kind;
    if (kind === "word_text" || anom.anomaly_type === "docx_track_changes") return "Văn bản Word";
    if (kind === "converted_pdf") return "Trang " + anom.page_num + " của bản dựng Word";
    if (!hasAnomalyPage(anom) || (anom.document_side === "original" && meta?.comparison_mode === "docx_vs_pdf")) {
      return "XML Word";
    }
    return "Trang " + anom.page_num;
  }

  function formatAnomalyLocationFull(anom, meta) {
    if (!anom) {
      return "";
    }
    const sideLabel = anom.amount_words ? (anom.document_side === "original" ? "Bản A" : "Bản B") :
      getSideDisplayLabel(anom.document_side, meta);
    return sideLabel + " · " + formatAnomalyPage(anom, meta);
  }

  function findVisualSlotIndexForAnomaly(anom) {
    if (!hasAnomalyPage(anom)) {
      return -1;
    }
    if (anom.document_side === "original" && isDocxTextOnlyReport()) {
      return -1;
    }
    const slots = getVisualSlots();
    if (!Array.isArray(slots) || slots.length === 0) {
      return -1;
    }
    const pageNum = Number(anom.page_num);
    if (!Number.isFinite(pageNum) || pageNum <= 0) {
      return -1;
    }
    if (anom.document_side === "original") {
      const byOrig = slots.findIndex(function (s) {
        return s && hasPageNumber(s.page_original) && Number(s.page_original) === pageNum;
      });
      if (byOrig >= 0) {
        return byOrig;
      }
      if (anom.amount_words) return -1;
    }
    return slots.findIndex(function (s) {
      return s && hasPageNumber(s.page_modified) && Number(s.page_modified) === pageNum;
    });
  }

  function jumpToVisualForAnomaly(anom) {
    openVisualSlot(findVisualSlotIndexForAnomaly(anom));
  }

  function getSelectedFilteredAnomaly() {
    const list = Array.isArray(state.anomalyDetail.currentFiltered)
      ? state.anomalyDetail.currentFiltered
      : [];
    if (list.length === 0) {
      return null;
    }
    const match = list.find(function (a) {
      return a && a.id === state.anomalyDetail.selectedId;
    });
    return match || list[0];
  }

  function updateAnomalyMasterActiveUI(shouldScroll) {
    const listEl = byId("anomalies-list");
    const items = listEl.querySelectorAll(".anomaly-item-btn");
    let activeBtn = null;
    items.forEach(function (btn) {
      const isSelected = btn.getAttribute("data-anomaly-id") === state.anomalyDetail.selectedId;
      btn.classList.toggle("is-active", isSelected);
      btn.setAttribute("aria-current", isSelected ? "true" : "false");
      if (isSelected) {
        activeBtn = btn;
      }
    });
    if (shouldScroll && activeBtn && typeof activeBtn.scrollIntoView === "function") {
      activeBtn.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  function stepAnomalyDetail(delta) {
    const filtered = Array.isArray(state.anomalyDetail.currentFiltered)
      ? state.anomalyDetail.currentFiltered
      : [];
    if (filtered.length === 0) {
      return;
    }
    const currentIdx = filtered.findIndex(function (a) {
      return a && a.id === state.anomalyDetail.selectedId;
    });
    const safeCurrent = currentIdx >= 0 ? currentIdx : 0;
    const nextIdx = Math.max(0, Math.min(filtered.length - 1, safeCurrent + delta));
    if (nextIdx === safeCurrent && currentIdx >= 0) {
      return;
    }
    state.anomalyDetail.selectedId = filtered[nextIdx].id;
    updateAnomalyMasterActiveUI(true);
    renderAnomalyDetailPane(filtered);
  }

  function buildAnomalyMasterItem(anom, meta, isSelected) {
    const riskLevel = RISK_LABELS[anom.risk_level] ? anom.risk_level : "medium";
    const btn = el("button", "anomaly-item-btn" + (isSelected ? " is-active" : ""));
    btn.type = "button";
    btn.setAttribute("data-anomaly-id", anom.id);
    btn.setAttribute("aria-current", isSelected ? "true" : "false");

    const topRow = el("span", "anomaly-item-top");
    topRow.appendChild(el("span", "badge risk-" + riskLevel, RISK_LABELS[riskLevel]));
    topRow.appendChild(el("span", "anomaly-item-loc", formatAnomalyLocationShort(anom, meta)));

    const typeLabel = ANOMALY_TYPE_LABELS[anom.anomaly_type] || anom.anomaly_type;
    const typeEl = el("span", "anomaly-item-type", typeLabel);

    btn.appendChild(topRow);
    btn.appendChild(typeEl);

    if (anom.snippet) {
      const compact = compactSnippet(visualizeInvisibleInSnippet(anom.snippet), 56) || visualizeInvisibleWhitespace(anom.snippet);
      btn.appendChild(el("span", "anomaly-item-snippet", compact));
    }

    btn.addEventListener("click", function () {
      state.anomalyDetail.selectedId = anom.id;
      state.anomalyDetail.mobileView = "detail";
      updateAnomalyMasterActiveUI(false);
      renderAnomalyDetailPane(state.anomalyDetail.currentFiltered);
    });

    return btn;
  }

  function renderAnomalyDetailPane(filteredAnomalies) {
    const workspace = byId("anomalies-workspace");
    const riskBadge = byId("anomaly-detail-risk");
    const counterEl = byId("anomaly-nav-counter");
    const locEl = byId("anomaly-detail-location");
    const titleEl = byId("anomaly-detail-title");
    const prevBtn = byId("btn-anomaly-prev");
    const nextBtn = byId("btn-anomaly-next");
    const body = byId("anomaly-detail-body");
    const footer = byId("anomaly-detail-footer");
    const jumpVisualBtn = byId("btn-anomaly-jump-visual");
    body.replaceChildren();

    const list = Array.isArray(filteredAnomalies) ? filteredAnomalies : [];
    const meta = (state.report && state.report.metadata) || {};
    workspace.classList.toggle("is-mobile-detail", state.anomalyDetail.mobileView === "detail" && list.length > 0);

    if (list.length === 0) {
      riskBadge.className = "badge risk-medium hidden";
      riskBadge.textContent = "";
      counterEl.textContent = "0 / 0";
      locEl.textContent = "";
      titleEl.textContent = "Không có cảnh báo khớp bộ lọc";
      prevBtn.disabled = true;
      nextBtn.disabled = true;
      footer.classList.add("hidden");

      const emptyBox = el("div", "empty-box");
      emptyBox.appendChild(el("h3", null, "Không có cảnh báo phù hợp"));
      emptyBox.appendChild(el("p", null, "Hãy đổi bộ lọc tài liệu hoặc loại bất thường ở cột bên trái."));
      body.appendChild(emptyBox);
      return;
    }

    let activeIdx = list.findIndex(function (a) {
      return a && a.id === state.anomalyDetail.selectedId;
    });
    if (activeIdx < 0) {
      activeIdx = 0;
      state.anomalyDetail.selectedId = list[0].id;
    }
    const anom = list[activeIdx];
    const riskLevel = RISK_LABELS[anom.risk_level] ? anom.risk_level : "medium";

    riskBadge.className = "badge risk-" + riskLevel;
    riskBadge.textContent = RISK_LABELS[riskLevel];
    counterEl.textContent = (activeIdx + 1) + " / " + list.length;
    locEl.textContent = " · " + formatAnomalyLocationFull(anom, meta);
    titleEl.textContent = ANOMALY_TYPE_LABELS[anom.anomaly_type] || anom.anomaly_type;

    prevBtn.disabled = activeIdx <= 0;
    nextBtn.disabled = activeIdx >= list.length - 1;

    // Description box (#F8F9FB)
    const descBox = el("div", "anomaly-desc-box");
    descBox.appendChild(el("span", "anomaly-section-label", "MÔ TẢ CHI TIẾT"));
    descBox.appendChild(el("p", "anomaly-desc-text", anom.description || "Phát hiện ký tự hoặc văn bản ẩn bất thường."));
    body.appendChild(descBox);

    if (anom.amount_words) {
      const amount = anom.amount_words;
      const details = el("dl", "anomaly-amount-details");
      [
        ["Số tiền ghi bằng số", amount.digits_text],
        ["Cụm từ bằng chữ", amount.words_text],
        ["Số tiền đọc được từ chữ", formatNumberVi(amount.words_amount) + " đồng"],
      ].forEach(function ([label, value]) {
        const row = el("div", "anomaly-desc-box");
        row.appendChild(el("dt", "anomaly-section-label", label));
        row.appendChild(el("dd", "anomaly-desc-text", value));
        details.appendChild(row);
      });
      body.appendChild(details);
    }

    // Snippet box (16px with visible hidden-char markers)
    if (anom.snippet) {
      const snippetSec = el("div", "anomaly-section");
      snippetSec.appendChild(el("span", "anomaly-section-label", "TRÍCH ĐOẠN PHÁT HIỆN"));
      const snippetBox = el("div", "anomaly-snippet-code");
      appendVisualizedSnippet(snippetBox, anom.snippet);
      snippetSec.appendChild(snippetBox);
      body.appendChild(snippetSec);
    }

    // Codepoints & BBox metadata
    const hasCodepoints = Array.isArray(anom.codepoints) && anom.codepoints.length > 0;
    const hasBbox = Array.isArray(anom.bbox) && anom.bbox.length === 4;
    if (hasCodepoints || hasBbox) {
      const metaGrid = el("div", "anomaly-meta-grid");
      if (hasCodepoints) {
        const cpSec = el("div", "anomaly-section");
        cpSec.appendChild(el("span", "anomaly-section-label", "MÃ UNICODE"));
        const cpRow = el("div", "risk-codes-row");
        anom.codepoints.forEach(function (cp) {
          cpRow.appendChild(el("span", "code-pill", cp));
        });
        cpSec.appendChild(cpRow);
        metaGrid.appendChild(cpSec);
      }
      if (hasBbox) {
        const bboxSec = el("div", "anomaly-section");
        bboxSec.appendChild(el("span", "anomaly-section-label", "TỌA ĐỘ TRÊN TRANG (PT)"));
        const bboxText =
          "[" +
          anom.bbox
            .map(function (v) {
              return Number(v).toFixed(1);
            })
            .join(", ") +
          "]";
        bboxSec.appendChild(el("span", "code-pill tabular-nums", bboxText));
        metaGrid.appendChild(bboxSec);
      }
      body.appendChild(metaGrid);
    }

    // Jump to visual page button (when PDF page exists)
    const visualSlotIdx = findVisualSlotIndexForAnomaly(anom);
    if (visualSlotIdx >= 0) {
      footer.classList.remove("hidden");
      jumpVisualBtn.disabled = false;
      jumpVisualBtn.textContent = isDocxTextOnlyReport() ? "Xem ảnh PDF trả về" : "Xem trên ảnh trang";
    } else {
      footer.classList.add("hidden");
      jumpVisualBtn.disabled = true;
    }
  }

  function renderAnomaliesTab() {
    if (!state.report) {
      return;
    }
    const emptyStateEl = byId("anomalies-empty-state");
    const workspaceEl = byId("anomalies-workspace");
    const listEl = byId("anomalies-list");
    const summaryEl = byId("anomalies-filter-summary");
    emptyStateEl.replaceChildren();
    listEl.replaceChildren();

    const allAnomalies = Array.isArray(state.report.anomalies) ? state.report.anomalies : [];
    const meta = (state.report && state.report.metadata) || {};

    if (allAnomalies.length === 0) {
      state.anomalyDetail.currentFiltered = [];
      state.anomalyDetail.selectedId = null;
      state.anomalyDetail.mobileView = "list";
      summaryEl.textContent = "0 bất thường được phát hiện.";
      workspaceEl.classList.add("hidden");
      emptyStateEl.classList.remove("hidden");

      const box = el("div", "empty-box empty-box-safe");
      box.appendChild(el("h3", null, "Không phát hiện chữ ẩn hay bất thường Unicode"));
      box.appendChild(
        el(
          "p",
          null,
          "Cả 2 bản hợp đồng đều không có chữ trắng ngụy trang, cỡ chữ siêu nhỏ, văn bản ngoài lề, chữ ẩn Word, Track Changes, Comment ẩn, ký tự vô hình Zero-Width, Bidi hay ký tự đồng hình giả mạo."
        )
      );
      emptyStateEl.appendChild(box);
      return;
    }

    emptyStateEl.classList.add("hidden");
    workspaceEl.classList.remove("hidden");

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
    }).sort(function (a, b) {
      return (RISK_ORDER[a.risk_level] ?? RISK_ORDER.medium) - (RISK_ORDER[b.risk_level] ?? RISK_ORDER.medium);
    });

    state.anomalyDetail.currentFiltered = filtered;
    summaryEl.textContent = "Đang hiển thị " + filtered.length + " / " + allAnomalies.length + " cảnh báo.";

    if (filtered.length === 0) {
      state.anomalyDetail.selectedId = null;
      state.anomalyDetail.mobileView = "list";
      const box = el("div", "empty-box");
      box.appendChild(el("h3", null, "Không có cảnh báo khớp bộ lọc"));
      box.appendChild(el("p", null, "Hãy chọn lại bộ lọc tài liệu hoặc loại bất thường."));
      listEl.appendChild(box);
      renderAnomalyDetailPane([]);
      return;
    }

    const activeMatch = filtered.some(function (a) {
      return a && a.id === state.anomalyDetail.selectedId;
    });
    if (!activeMatch) {
      state.anomalyDetail.selectedId = filtered[0].id;
    }

    const fragment = document.createDocumentFragment();
    filtered.forEach(function (anom) {
      const isSelected = anom.id === state.anomalyDetail.selectedId;
      fragment.appendChild(buildAnomalyMasterItem(anom, meta, isSelected));
    });
    listEl.appendChild(fragment);
    renderAnomalyDetailPane(filtered);
  }

  /* ---------------- Event Wiring ---------------- */
  function bindEvents() {
    setupDropzone("original");
    setupDropzone("modified");
    setupTabs();

    byId("btn-swap").addEventListener("click", swapFiles);
    byId("btn-reset").addEventListener("click", resetAll);
    byId("btn-toggle-advanced").addEventListener("click", function () {
      setAdvancedOptionsOpen(!state.advancedOptionsOpen);
    });
    byId("btn-expand-upload").addEventListener("click", function () {
      setUploadCollapsed(false);
      byId("btn-collapse-upload").focus();
    });
    byId("btn-collapse-upload").addEventListener("click", function () {
      setUploadCollapsed(true);
      byId("btn-expand-upload").focus();
    });
    byId("btn-toggle-checks-drawer").addEventListener("click", function () {
      setTechDetailsExpanded(!state.techDetailsExpanded);
    });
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
        state.changeFilters.onlyUnreviewed = false;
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

    byId("btn-filter-unreviewed").addEventListener("click", function () {
      state.changeFilters.onlyUnreviewed = !state.changeFilters.onlyUnreviewed;
      syncRiskFilterChipUI();
      renderChangesTab();
    });

    byId("btn-show-all-from-focus").addEventListener("click", function () {
      state.changeFilters.risk = "all";
      syncRiskFilterChipUI();
      renderChangesTab();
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
      state.changeFilters = { risk: "all", page: "all", search: "", onlyUnreviewed: false };
      byId("filter-change-page").value = "all";
      byId("filter-change-search").value = "";
      syncRiskFilterChipUI();
      renderChangesTab();
    });

    byId("btn-detail-back").addEventListener("click", function () {
      const wasWhitespace = state.changeDetail.evidence?.parentId === null;
      state.changeDetail.evidence = null;
      state.changeDetail.mobileView = "list";
      renderChangeDetailPane(state.changeDetail.currentFiltered, false);
      const list = byId("changes-list");
      const target = wasWhitespace ? list.querySelector(".whitespace-disclosure")?.querySelector("summary") :
        list.querySelector(".is-active")?.querySelector(".change-item-select");
      target?.focus();
    });

    byId("btn-detail-prev").addEventListener("click", function () {
      stepDetailChange(-1);
    });

    byId("btn-detail-next").addEventListener("click", function () {
      stepDetailChange(1);
    });

    byId("btn-detail-review").addEventListener("click", function () {
      const selected = getSelectedFilteredChange();
      if (selected) {
        toggleChangeReviewed(selected.id);
      }
    });

    byId("btn-detail-jump-visual").addEventListener("click", function () {
      const selected = getSelectedFilteredChange();
      const entry = state.changeDetail.evidence?.entry;
      const side = entry?.member && hasPageNumber(entry.member.page_num) ? selected.document_side : undefined;
      jumpToVisualForChange(entry?.change || selected, side);
    });

    byId("select-visual-page").addEventListener("change", function (event) {
      state.visual.slotIndex = Number(event.target.value) || 0;
      state.visual.selectedBoxIdx = null;
      state.visual.errorMessage = null;
      renderVisualTab();
    });

    const pageChipsStrip = byId("visual-page-chips");
    if (pageChipsStrip) {
      pageChipsStrip.addEventListener(
        "wheel",
        function (event) {
          if (!event || !event.deltaY) {
            return;
          }
          if (Math.abs(event.deltaX || 0) > Math.abs(event.deltaY)) {
            return;
          }
          if (pageChipsStrip.scrollWidth <= pageChipsStrip.clientWidth) {
            return;
          }
          event.preventDefault();
          pageChipsStrip.scrollLeft += event.deltaY;
        },
        { passive: false }
      );
    }

    byId("btn-visual-layout-tri").addEventListener("click", function () {
      state.visual.layout = "tri";
      renderVisualTab();
    });

    byId("btn-visual-layout-overlay").addEventListener("click", function () {
      state.visual.layout = "overlay";
      renderVisualTab();
    });

    byId("btn-visual-layout-curtain").addEventListener("click", function () {
      state.visual.layout = "curtain";
      renderVisualTab();
    });

    byId("btn-visual-zoom-out").addEventListener("click", function () {
      stepVisualZoom(-1);
    });

    byId("btn-visual-zoom-in").addEventListener("click", function () {
      stepVisualZoom(1);
    });

    byId("btn-visual-zoom-reset").addEventListener("click", function () {
      state.visual.zoomMode = "fit";
      syncVisualZoomUI();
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

    byId("btn-anomaly-back").addEventListener("click", function () {
      state.anomalyDetail.mobileView = "list";
      byId("anomalies-workspace").classList.remove("is-mobile-detail");
    });

    byId("btn-anomaly-prev").addEventListener("click", function () {
      stepAnomalyDetail(-1);
    });

    byId("btn-anomaly-next").addEventListener("click", function () {
      stepAnomalyDetail(1);
    });

    byId("btn-anomaly-jump-visual").addEventListener("click", function () {
      jumpToVisualForAnomaly(getSelectedFilteredAnomaly());
    });

    byId("btn-close-modal").addEventListener("click", closeImageModal);
    byId("image-modal-backdrop").addEventListener("click", closeImageModal);

    const scrollTopBtn = byId("btn-scroll-top");
    if (scrollTopBtn) {
      scrollTopBtn.addEventListener("click", function () {
        if (typeof window.scrollTo === "function") {
          window.scrollTo({ top: 0, behavior: "smooth" });
        } else {
          const ws = byId("report-workspace");
          if (ws && typeof ws.scrollIntoView === "function") {
            ws.scrollIntoView({ behavior: "smooth", block: "start" });
          }
        }
      });
    }
    if (typeof window.addEventListener === "function") {
      window.addEventListener("scroll", updateScrollTopButton, { passive: true });
    }
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") {
        closeImageModal();
        return;
      }
      if (!state.report || state.activeTab !== "tab-changes") {
        return;
      }
      const modal = byId("image-modal");
      if (modal && !modal.classList.contains("hidden")) {
        return;
      }
      if (event.ctrlKey || event.metaKey || event.altKey) {
        return;
      }
      const active = document.activeElement;
      const activeTag = active && active.tagName ? String(active.tagName).toUpperCase() : "";
      if (activeTag === "INPUT" || activeTag === "TEXTAREA" || activeTag === "SELECT" || (active && active.isContentEditable)) {
        return;
      }
      if (event.key === "ArrowDown" || event.key === "j" || event.key === "J") {
        event.preventDefault();
        stepDetailChange(1);
      } else if (event.key === "ArrowUp" || event.key === "k" || event.key === "K") {
        event.preventDefault();
        stepDetailChange(-1);
      }
    });
  }

  function init() {
    bindEvents();
    updateDocxModeUI();
    updateSubmitState();
    setAdvancedOptionsOpen(false);
    setTechDetailsExpanded(false);
    setViewState("empty");
    setUploadCollapsed(false);
    checkServerHealth();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
