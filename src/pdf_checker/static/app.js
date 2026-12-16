"use strict";

(function () {
  const MAX_CLIENT_FILE_BYTES = 50 * 1024 * 1024;
  const OCR_LANG_RE = /^[a-z]{3}(?:\+[a-z]{3})*$/;
  const BASE64_RE = /^[A-Za-z0-9+/]+={0,2}$/;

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

  const ANOMALY_TYPE_LABELS = {
    white_or_camouflaged_text: "Chữ trắng / Ngụy trang nền",
    tiny_font_text: "Cỡ chữ siêu nhỏ",
    off_page_text: "Văn bản ngoài lề trang",
    invisible_render_mode: "Chế độ hiển thị ẩn (Tr 3)",
    invisible_unicode: "Ký tự Unicode vô hình",
    bidi_override: "Ký tự đảo hướng Bidi",
    homoglyph_char: "Ký tự đồng hình giả mạo",
  };

  const SIDE_LABELS = {
    original: "PDF Gốc",
    modified: "PDF Gửi lại",
  };

  const ERROR_CODE_MESSAGES = {
    EMPTY_FILE: "File PDF tải lên bị rỗng (0 byte). Vui lòng chọn lại file hợp lệ.",
    FILE_TOO_LARGE: "Dung lượng file vượt quá giới hạn cho phép của hệ thống.",
    INVALID_PDF_MAGIC: "File không phải định dạng PDF hợp lệ (thiếu chữ ký đầu file %PDF-).",
    CORRUPT_PDF: "File PDF bị lỗi cấu trúc hoặc không thể đọc được.",
    ENCRYPTED_PDF: "File PDF đang được mã hóa / khóa mật khẩu. Vui lòng mở khóa trước khi đối chiếu.",
    TOO_MANY_PAGES: "Số trang của tài liệu vượt quá giới hạn xử lý an toàn.",
    TEXT_LIMIT_EXCEEDED: "Dung lượng văn bản trích xuất vượt quá giới hạn bảo vệ bộ nhớ.",
    INVALID_OCR_LANG: "Mã ngôn ngữ OCR không hợp lệ. Chỉ dùng mã 3 chữ cái thường cách nhau bởi dấu '+' (ví dụ: vie+eng).",
    INVALID_PAGE_NUMBER: "Số trang yêu cầu đối chiếu trực quan không hợp lệ.",
  };

  const state = {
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

  function formatPagePair(pageOrig, pageMod) {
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

  function startLoadingTicker() {
    stopLoadingTicker();
    const stages = [
      { id: "step-1", text: "Đang kiểm tra định dạng an toàn và trích xuất nội dung PDF..." },
      { id: "step-2", text: "Đang quét văn bản ẩn, chữ trắng, cỡ chữ siêu nhỏ và ký tự Unicode..." },
      { id: "step-3", text: "Đang căn chỉnh trang, đối chiếu từng ký tự và phân tích rủi ro pháp lý..." },
      { id: "step-4", text: "Đang dựng ảnh đối chiếu trực quan pixel theo cấu hình..." },
    ];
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

      pill.classList.remove("status-pill-muted", "status-pill-error", "status-pill-warn", "status-pill-ok");
      dot.classList.remove("status-dot-pending", "status-dot-error", "status-dot-warn", "status-dot-safe");

      if (data && data.tesseract_available) {
        const langs = Array.isArray(data.tesseract_languages) ? data.tesseract_languages : [];
        const langSummary = langs.length > 0 ? langs.slice(0, 4).join(", ") : "sẵn sàng";
        pill.classList.add("status-pill-ok");
        dot.classList.add("status-dot-safe");
        text.textContent = "Máy chủ sẵn sàng · OCR (" + langSummary + ")";
      } else {
        pill.classList.add("status-pill-warn");
        dot.classList.add("status-dot-warn");
        text.textContent = "Máy chủ sẵn sàng · Không có Tesseract OCR";
      }
    } catch (_err) {
      pill.classList.remove("status-pill-muted", "status-pill-ok", "status-pill-warn");
      pill.classList.add("status-pill-error");
      dot.classList.remove("status-dot-pending", "status-dot-safe", "status-dot-warn");
      dot.classList.add("status-dot-error");
      text.textContent = "Không kết nối được API cục bộ (/api/health)";
    }
  }

  /* ---------------- Dual Upload & Form ---------------- */
  function updateDropzoneUI(side) {
    const file = state.files[side];
    const dropzone = byId("dropzone-" + side);
    const infoBox = byId("file-info-" + side);
    const nameEl = byId("file-name-" + side);
    const sizeEl = byId("file-size-" + side);

    if (file) {
      dropzone.classList.add("has-file");
      infoBox.classList.remove("hidden");
      nameEl.textContent = file.name;
      nameEl.title = file.name;
      sizeEl.textContent = formatBytes(file.size);
    } else {
      dropzone.classList.remove("has-file");
      infoBox.classList.add("hidden");
      nameEl.textContent = "";
      sizeEl.textContent = "";
      byId("input-" + side).value = "";
    }
    updateSubmitState();
  }

  function updateSubmitState() {
    const bothSelected = Boolean(state.files.original && state.files.modified);
    const isBusy = state.compareAbortController !== null;
    const btnCompare = byId("btn-compare");
    const hint = byId("form-hint");

    btnCompare.disabled = !bothSelected || isBusy;
    if (isBusy) {
      hint.textContent = "Hệ thống đang xử lý đối chiếu...";
    } else if (bothSelected) {
      hint.textContent = "Đã sẵn sàng đối chiếu 2 bản PDF. Nhấn nút để bắt đầu kiểm tra.";
    } else if (state.files.original) {
      hint.textContent = "Còn thiếu: Bản PDF Nhà cung cấp gửi lại.";
    } else if (state.files.modified) {
      hint.textContent = "Còn thiếu: Bản PDF Gốc trước khi gửi ký.";
    } else {
      hint.textContent = "Vui lòng chọn đủ cả 2 bản PDF (tối đa 50 MB / file) để bắt đầu.";
    }
  }

  function setFileForSide(side, file) {
    if (!file) {
      return;
    }
    invalidateSelectedPair();
    if (file.size === 0) {
      showError(
        "File PDF rỗng",
        "File '" + file.name + "' có dung lượng 0 byte. Vui lòng chọn một file PDF hợp lệ.",
        "EMPTY_FILE",
        null
      );
      return;
    }
    if (file.size > MAX_CLIENT_FILE_BYTES) {
      showError(
        "File PDF vượt quá dung lượng cho phép",
        "File '" + file.name + "' (" + formatBytes(file.size) + ") vượt quá giới hạn mặc định 50 MB.",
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
    state.anomalyFilters = { side: "all", type: "all" };
    state.charDiff = { slotIndex: 0, mode: "side", activeHunk: -1, hunkCount: 0 };
    state.visual = { slotIndex: 0, layout: "tri", errorMessage: null };

    byId("select-ocr-mode").value = "auto";
    byId("input-ocr-lang").value = "vie+eng";
    byId("select-visual-scope").value = "changed_only";
    byId("select-visual-dpi").value = "120";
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
        "Thiếu file PDF",
        "Vui lòng chọn đầy đủ cả Bản PDF Gốc và Bản PDF Nhà cung cấp gửi lại.",
        "MISSING_FILE",
        null
      );
      return;
    }

    const ocrMode = byId("select-ocr-mode").value;
    const ocrLang = byId("input-ocr-lang").value.trim();
    const visualScope = byId("select-visual-scope").value;
    const visualDpi = byId("select-visual-dpi").value;

    if (!OCR_LANG_RE.test(ocrLang)) {
      showError(
        "Ngôn ngữ OCR không hợp lệ",
        ERROR_CODE_MESSAGES.INVALID_OCR_LANG,
        "INVALID_OCR_LANG",
        "Giá trị đã nhập: " + ocrLang
      );
      return;
    }

    const wasLoadingVisuals = state.visualRequests.size > 0;
    const runId = beginComparisonRun();
    const controller = new AbortController();
    state.compareAbortController = controller;
    updateSubmitState();
    setViewState("loading");
    if (wasLoadingVisuals) {
      renderVisualTab();
    }
    startLoadingTicker();

    const origFile = state.files.original;
    const modFile = state.files.modified;

    const formData = new FormData();
    formData.append("original_file", origFile, origFile.name);
    formData.append("modified_file", modFile, modFile.name);
    formData.append("ocr_mode", ocrMode);
    formData.append("ocr_lang", ocrLang);
    formData.append("visual_scope", visualScope);
    formData.append("visual_dpi", visualDpi);

    try {
      const response = await fetch("/api/compare", {
        method: "POST",
        body: formData,
        signal: controller.signal,
      });

      if (!response.ok) {
        const parsedErr = await parseApiError(response);
        if (runId === state.comparisonRunId) {
          showError("Đối chiếu PDF thất bại", parsedErr.friendly, parsedErr.errorCode, parsedErr.detail);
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
    if (!state.comparedFiles.original || !state.comparedFiles.modified) {
      state.visual.errorMessage = "Không còn giữ file PDF trong phiên trình duyệt. Vui lòng đối chiếu lại.";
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
    formData.append("original_file", state.comparedFiles.original, state.comparedFiles.original.name);
    formData.append("modified_file", state.comparedFiles.modified, state.comparedFiles.modified.name);
    if (pageDiff.page_original !== null && pageDiff.page_original !== undefined) {
      formData.append("page_original", String(pageDiff.page_original));
    }
    if (pageDiff.page_modified !== null && pageDiff.page_modified !== undefined) {
      formData.append("page_modified", String(pageDiff.page_modified));
    }
    formData.append("dpi", String(requestedDpi));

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

    const firstVisualDiffSlot = pageDiffs.findIndex(function (p) {
      const vp = state.visualMap.get(visualKey(p.page_original, p.page_modified));
      return hasVisualDifference(vp) || Boolean(vp && (vp.size_mismatch || vp.diff_png_b64));
    });
    state.visual = {
      slotIndex: firstVisualDiffSlot >= 0 ? firstVisualDiffSlot : initialSlot,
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

    byId("verdict-label").textContent =
      report.verdict_label || VERDICT_FALLBACK_LABELS[report.verdict] || "CẦN RÀ SOÁT";
    byId("verdict-summary").textContent = report.verdict_summary || "";

    byId("meta-orig-file").textContent = meta.original_filename || "—";
    byId("meta-mod-file").textContent = meta.modified_filename || "—";

    const origPages = Number(meta.original_page_count || 0);
    const modPages = Number(meta.modified_page_count || 0);
    const diffPages = Number(meta.page_count_diff || 0);
    let pageSummary = origPages + " trang gốc ↔ " + modPages + " trang trả về";
    if (diffPages > 0) {
      pageSummary += " (+" + diffPages + " trang)";
    } else if (diffPages < 0) {
      pageSummary += " (" + diffPages + " trang)";
    }
    byId("meta-pages").textContent = pageSummary;

    const ocrLabel = OCR_MODE_LABELS[meta.ocr_mode] || String(meta.ocr_mode || "auto");
    byId("meta-ocr-time").textContent = ocrLabel + " · " + formatDateTime(meta.compared_at);
  }

  function renderComparisonChecks(meta) {
    const checks = meta.checks || {};
    const visualComplete =
      checks.visual_status === "completed" && typeof checks.visual_exact_match === "boolean";
    const ocrComplete = checks.ocr_complete === true;
    const textComplete = checks.extraction_incomplete === false && checks.diff_incomplete === false;
    const pageSizesChecked = typeof checks.page_sizes_match === "boolean";

    let visualLabel = "Chưa xác minh";
    if (checks.visual_exact_match === false) {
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
    const pageSizeLabel = pageSizesChecked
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
        ? "Không phát hiện chữ trắng, font siêu nhỏ hay ký tự đánh lừa."
        : "Phát hiện " + anomalyCount + " dấu hiệu chữ ẩn hoặc Unicode bất thường.";
  }

  function updateTabBadges() {
    if (!state.report) {
      return;
    }
    const changes = Array.isArray(state.report.changes) ? state.report.changes : [];
    const pages = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const anomalies = Array.isArray(state.report.anomalies) ? state.report.anomalies : [];

    let visualDiffCount = 0;
    state.visualMap.forEach(function (vp) {
      if (hasVisualDifference(vp) || (vp && vp.size_mismatch)) {
        visualDiffCount += 1;
      }
    });

    byId("tab-badge-changes").textContent = String(changes.length);
    byId("tab-badge-pages").textContent = String(pages.length);
    byId("tab-badge-visual").textContent = String(visualDiffCount);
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

  function findSlotIndexForChange(change) {
    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const idx = pageDiffs.findIndex(function (pd) {
      return pd.page_original === change.page_original && pd.page_modified === change.page_modified;
    });
    return idx >= 0 ? idx : 0;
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

    const filtered = allChanges
      .filter(function (chg) {
        if (selectedRisk !== "all" && chg.risk_level !== selectedRisk) {
          return false;
        }
        if (selectedPageSlot !== "all") {
          const pd = pageDiffs[Number(selectedPageSlot)];
          if (pd && (chg.page_original !== pd.page_original || chg.page_modified !== pd.page_modified)) {
            return false;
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
        return String(a.id).localeCompare(String(b.id));
      });

    summaryEl.textContent = "Đang hiển thị " + filtered.length + " / " + allChanges.length + " điểm thay đổi.";

    if (filtered.length === 0) {
      const box = el("div", "empty-box");
      box.appendChild(el("h3", null, "Không có thay đổi khớp bộ lọc hiện tại"));
      box.appendChild(el("p", null, "Hãy thử đổi mức độ rủi ro, trang hoặc xoá từ khóa tìm kiếm."));
      container.appendChild(box);
      return;
    }

    const fragment = document.createDocumentFragment();
    filtered.forEach(function (chg) {
      fragment.appendChild(buildChangeCard(chg));
    });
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
      state.charDiff.slotIndex = slotIdx;
      state.charDiff.activeHunk = 0;
      byId("select-diff-page").value = String(slotIdx);
      activateTab("tab-char-diff");
      renderCharDiffTab();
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

  function renderCharDiffTab() {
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
      leftHead.appendChild(
        el(
          "span",
          null,
          page.page_original !== null && page.page_original !== undefined
            ? "Bản PDF Gốc · Trang " + page.page_original
            : "Bản PDF Gốc (Không có trang này)"
        )
      );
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
      highlightActiveHunk(false);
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
    if (shouldScroll && targets.length > 0) {
      targets[0].scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }

  /* ---------------- Tab 3: Visual Page Diff ---------------- */
  function renderVisualTab() {
    const pageDiffs = Array.isArray(state.report.page_diffs) ? state.report.page_diffs : [];
    const chipsContainer = byId("visual-page-chips");
    const statusStrip = byId("visual-page-status");
    const stage = byId("visual-stage");
    const loadBtn = byId("btn-load-visual-page");

    chipsContainer.replaceChildren();
    statusStrip.replaceChildren();
    stage.replaceChildren();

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
      const hasDiff = hasVisualDifference(vp) || (vp && vp.size_mismatch) || pd.status !== "matched";
      const chipLabel =
        pd.page_original !== null && pd.page_modified !== null && pd.page_original === pd.page_modified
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
    loadBtn.textContent = isLoadingThis
      ? "Đang dựng ảnh..."
      : visual && visual.diff_png_b64
        ? "Tải lại ảnh ở DPI đã chọn"
        : "Tải ảnh trang này";

    statusStrip.appendChild(el("span", "badge status-" + (page.status || "matched"), formatPagePair(page.page_original, page.page_modified)));
    if (visual) {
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
      loadingBox.appendChild(el("h3", null, "Đang dựng ảnh đối chiếu trực quan..."));
      loadingBox.appendChild(el("p", null, "Hệ thống đang render pixel và tạo lớp phủ highlight cho trang đã chọn."));
      stage.appendChild(loadingBox);
      return;
    }

    const origSrc = visual ? buildPngDataUrl(visual.original_png_b64) : null;
    const modSrc = visual ? buildPngDataUrl(visual.modified_png_b64) : null;
    const diffSrc = visual ? buildPngDataUrl(visual.diff_png_b64) : null;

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

    if (isOverlayOnly) {
      if (diffSrc) {
        grid.appendChild(buildVisualCard("Ảnh Overlay khác biệt (Đỏ · Xanh · Vàng)", diffSrc, "Ảnh Overlay khác biệt " + formatPagePair(page.page_original, page.page_modified)));
      }
    } else {
      if (origSrc) {
        grid.appendChild(buildVisualCard("Bản PDF Gốc", origSrc, "Ảnh trang Bản PDF Gốc " + formatPagePair(page.page_original, page.page_modified)));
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
    if (allAnomalies.length === 0) {
      summaryEl.textContent = "0 bất thường được phát hiện.";
      const box = el("div", "empty-box empty-box-safe");
      box.appendChild(el("h3", null, "Không phát hiện chữ ẩn hay bất thường Unicode"));
      box.appendChild(
        el(
          "p",
          null,
          "Cả 2 bản hợp đồng đều không có chữ trắng ngụy trang, cỡ chữ siêu nhỏ, văn bản ngoài lề, ký tự vô hình Zero-Width, Bidi hay ký tự đồng hình giả mạo."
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
      tdLoc.appendChild(el("div", null, SIDE_LABELS[anom.document_side] || anom.document_side));
      tdLoc.appendChild(el("div", "change-id", "Trang " + anom.page_num + " · " + anom.id));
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
      const pageDiffs = (state.report && state.report.page_diffs) || [];
      const page = pageDiffs[state.visual.slotIndex];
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
