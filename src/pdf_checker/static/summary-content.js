"use strict";

const SummaryContent = (() => {
  const risks = ["critical", "high", "medium", "unclassified", "low"];
  const riskCopy = {
    PARTY_ROLE_SWAP: ["critical", "Tên hoặc vai trò của bên trong đoạn này đã đổi."],
    NEGATION_FLIP: ["critical", "Đoạn này có thay đổi cách diễn đạt phủ định."],
    PARTY_OR_BANK_CHANGED: ["critical", "Thông tin định danh, ngân hàng hoặc mã số thuế có thay đổi."],
    FINANCIAL_OR_PERCENT_CHANGED: ["critical", "Có thay đổi số tiền hoặc tỷ lệ."],
    NUMBER_OR_DATE_CHANGED: ["high", "Có thay đổi chữ số, ngày tháng hoặc thời hạn."],
    LEGAL_CLAUSE_MODIFIED: ["high", "Thay đổi này liên quan đến từ ngữ pháp lý trong điều khoản."],
    SUBSTANTIAL_CLAUSE_CHANGE: ["high", "Thay đổi này liên quan đến một đoạn dài hoặc nguyên câu."],
    FORMATTING_OR_WHITESPACE: ["low", "Khác biệt liên quan đến định dạng, khoảng trắng hoặc dấu câu."],
  };
  const anomalyLabels = {
    white_or_camouflaged_text: "Chữ trắng hoặc lẫn màu nền", tiny_font_text: "Cỡ chữ rất nhỏ",
    off_page_text: "Văn bản ngoài lề trang", invisible_render_mode: "Văn bản ở chế độ hiển thị ẩn",
    invisible_unicode: "Ký tự Unicode vô hình", bidi_override: "Ký tự đổi hướng chữ",
    homoglyph_char: "Ký tự dễ nhầm hình dạng", docx_vanished_text: "Chữ ẩn trong Word",
    docx_track_changes: "Theo dõi chỉnh sửa trong Word", docx_hidden_comment: "Ghi chú ẩn trong Word",
    amount_words_mismatch: "Số tiền bằng số và bằng chữ không khớp",
  };
  const array = (value) => Array.isArray(value) ? value : [];
  const hasText = (value) => typeof value === "string" && Boolean(value.trim());
  const page = (value) => Number.isSafeInteger(value) && value > 0 ? value : null;
  const risk = (value) => {
    const level = typeof value === "string" ? value.toLowerCase() : "";
    return risks.includes(level) ? level : "unclassified";
  };
  const changeRisk = (change) => {
    const level = risk(change.risk_level);
    if (level === "critical" || level === "high") return level;
    const codes = array(change.risk_codes);
    return change.whitespace_only === true ||
      (codes.length && codes.every((code) => code === "FORMATTING_OR_WHITESPACE")) ? "low" : level;
  };
  const cellText = ({ segments }) => segments.map(({ text }) => text).join("");
  const file = (side) => side === "original" ? "File 1" : side === "modified" ? "File 2" : "Chưa rõ file";
  const visualApplies = (meta) => meta?.comparison_mode !== "docx_vs_pdf" &&
    meta?.checks?.visual_diff_applicable !== false && meta?.checks?.visual_status !== "skipped_docx_source";

  function brief(value) {
    if (!hasText(value)) return "";
    const points = Array.from(value.trim().slice(0, 320));
    return points.length > 160 ? points.slice(0, 159).join("").trimEnd() + "…" : points.join("");
  }

  const leadingPunct = /[\s,]/u;
  const trailingPunct = /[\s.,;:]/u;

  function phrase({ text }) {
    if (typeof text !== "string") return "";
    let start = 0;
    let end = text.length;
    while (start < end && leadingPunct.test(text[start])) start += 1;
    while (end > start && trailingPunct.test(text[end - 1])) end -= 1;
    if (end - start > 80) return "";
    const value = text.slice(start, end);
    return !/[\r\n]/u.test(value) ? value : "";
  }

  const shortPhrases = (runs, pattern) => runs.map(phrase).filter((value) => pattern.test(value)).slice(0, 2);
  const quote = (value) => '"' + value + '"';
  const phraseKey = (value) => value.replace(/\s+/gu, " ").normalize("NFC").toLowerCase();
  const editAction = { delete: "File 2 đã bỏ", insert: "File 2 đã thêm" };

  function editSentence(type, [removed, added]) {
    const actions = [removed.length && "bỏ cụm " + removed.map(quote).join(", "),
      added.length && "thêm cụm " + added.map(quote).join(", ")].filter(Boolean);
    return actions.length ? (type === "replace" ? "File 2 " : "File 2 đã ") + actions.join(" và ") + "." : "";
  }

  function describe(change, excerpts) {
    const type = change.change_type;
    if (type === "page_added") return "File 2 có thêm trang này.";
    if (type === "page_removed") return "Trang này chỉ có trong File 1.";
    if (type === "signature_added") return "Báo cáo ghi nhận dấu hiệu thêm chữ ký số.";
    if (change.whitespace_only === true) return "Hai bản chỉ khác khoảng trắng hoặc cách xuống dòng tại đây.";
    if (type === "moved") return "Đoạn văn bản đã chuyển vị trí.";
    if (excerpts.original.empty && excerpts.modified.empty) {
      return "Báo cáo thiếu trích đoạn cho phát hiện này.";
    }
    const kpi = excerpts.kpi;
    const [a, b] = kpi ? [cellText({ segments: kpi.original }), cellText({ segments: kpi.modified })] : [];
    if (kpi) return 'File 2 đã đổi giá trị của ' + kpi.label + ' từ "' + a + '" thành "' + b + '".';
    if (type === "replace") {
      const phrases = excerpts.edits.map((runs) => shortPhrases(runs, /\p{L}/u));
      if (phrases.some((values) => values.length)) return { type, phrases };
    }
    if (excerpts.facts.length === 1) {
      const fact = excerpts.facts[0];
      return (fact.penalty ? "Mức trừ điểm" : "Giá trị") + " đổi từ " + fact.a + " thành " + fact.b + ".";
    }
    if (type === "delete" || type === "insert") {
      const side = type === "delete" ? 0 : 1;
      const phrases = excerpts.edits.map((runs, i) => i === side ? shortPhrases(runs, /[\p{L}\p{N}]/u) : []);
      if (phrases[side].length) return { type, phrases };
      return editAction[type] + " một phần văn bản.";
    }
    return type === "replace" ? "File 2 đã sửa đoạn văn bản này." : "Báo cáo ghi nhận khác biệt tại đây.";
  }

  function sectionNote(rows) {
    const [removed, added] = [0, 1].map((side) => new Map(rows.flatMap(({ edit }) =>
      (edit?.phrases[side] ?? []).map((value) => [phraseKey(value), value]))));
    const moved = new Map([...removed].filter(([key]) => added.has(key)));
    const sentences = new Set();
    for (const { edit, explanation } of rows) {
      if (!edit) {
        if (explanation) sentences.add(explanation);
        continue;
      }
      const remaining = edit.phrases.map((values) => values.filter((value) => {
        const match = moved.get(phraseKey(value));
        if (match) sentences.add("Cụm " + quote(match) + " được chuyển sang vị trí khác.");
        return !match;
      }));
      const sentence = editSentence(edit.type, remaining);
      if (sentence) sentences.add(sentence);
    }
    const lines = [...sentences].slice(0, 4);
    if (sentences.size > lines.length) lines.push("Còn " + (sentences.size - lines.length) + " thay đổi tương tự.");
    const reason = rows.find((row) => row.reason && !sentences.has(row.reason))?.reason;
    if (reason) lines.push("Vì sao cần chú ý: " + reason);
    return lines.join(" ");
  }

  function lazyRow(evidence, groupSection, build) {
    let row;
    return { evidence, groupSection, read: () => row ??= build() };
  }

  function textRow(change, excerpts, label) {
    const { kpi, original, modified } = excerpts;
    const description = describe(change, excerpts);
    const edit = typeof description === "string" ? null : description;
    const explanation = edit ? editSentence(edit.type, edit.phrases) : description;
    const level = changeRisk(change);
    const code = array(change.risk_codes).find((value) =>
      hasText(value) && Object.hasOwn(riskCopy, value) && riskCopy[value][0] === level);
    const reason = brief(array(change.risk_reasons).find(hasText)) || riskCopy[code]?.[1] || "";
    return {
      kind: kpi ? "kpi" : "text",
      label: label || excerpts.label,
      original: kpi ? { segments: kpi.original } : original,
      modified: kpi ? { segments: kpi.modified } : modified,
      explanation, edit, reason,
    };
  }

  function anomalyItem(anomaly, index, metadata) {
    const { anomaly_type: type, document_side: side, amount_words: amount } = anomaly;
    const label = Object.hasOwn(anomalyLabels, type) ? anomalyLabels[type] : "Bất thường";
    const word = amount?.location_kind === "word_text" ||
      (anomaly.page_num == null && metadata?.[side + "_format"] === "docx");
    const location = word ? "Văn bản Word" :
      page(anomaly.page_num) ? "trang " + anomaly.page_num : "Vị trí chưa xác định";
    const amountText = type === "amount_words_mismatch" && hasText(amount?.digits_text) && hasText(amount?.words_text)
      ? 'Bằng số "' + brief(amount.digits_text) + '", bằng chữ "' + brief(amount.words_text) + '".' : "";
    const evidence = { tab: "tab-anomalies", id: anomaly.id, anomaly };
    return {
      key: "anomaly:" + index, kind: "anomaly", label, location: file(side) + " · " + location,
      risk: risk(anomaly.risk_level), evidence,
      rows: [lazyRow(evidence, null, () => ({
        kind: "anomaly", label,
        ...SummaryExcerpts.build({
          original_text: side === "original" ? anomaly.snippet : "",
          modified_text: side === "modified" ? anomaly.snippet : "",
        }),
        explanation: amountText || brief(anomaly.description) || "Xem chi tiết bất thường trong báo cáo.",
      }))],
    };
  }

  function incompleteNotice(warnings = 0) {
    const reference = warnings ? " (xem " + warnings + " lưu ý ở thanh vàng phía trên)" : "";
    return "Một vài bước kiểm tra chưa chạy hết" + reference + ", nên hãy xem lại chi tiết trước khi ký.";
  }

  function verification(report, information, hasFindings) {
    const meta = report?.metadata;
    const c = meta?.checks;
    const visual = visualApplies(meta);
    const visualSkipped = visual && c?.visual_status === "disabled";
    const visualComplete = visual && c?.visual_status === "completed" &&
      typeof c.visual_exact_match === "boolean" && typeof c.page_sizes_match === "boolean" &&
      c.png_budget_exhausted === false;
    const incomplete = !Array.isArray(report?.changes) || !Array.isArray(report?.anomalies) || !Array.isArray(report?.page_diffs) ||
      (meta?.incomplete === true && !visualSkipped) || c?.ocr_complete !== true ||
      c.extraction_incomplete !== false || c.diff_incomplete !== false || c.hidden_text_incomplete !== false ||
      c.link_inspection_complete !== true || !Array.isArray(c.link_changes) ||
      !Array.isArray(c.unverified_interactive_content) || Boolean(c.unverified_interactive_content.length) ||
      (visual && !visualComplete && !visualSkipped) ||
      (visualSkipped && (typeof c.page_sizes_match !== "boolean" || c.png_budget_exhausted !== false));
    const ocrUsed = c?.ocr_required === true || array(meta?.ocr_used_pages).length > 0;
    const exactMatch = !incomplete && !ocrUsed && visualComplete && c.visual_exact_match && c.page_sizes_match &&
      !report.changes.length && !report.anomalies.length && !c.link_changes.length &&
      !information.length && report.verdict === "SAFE_EXACT_MATCH" &&
      report.similarity?.strict_exact_match === true && report.similarity?.normalized_exact_match === true;
    const notices = [
      exactMatch && "Hai tài liệu khớp hoàn toàn theo các kiểm tra trong báo cáo.",
      incomplete && incompleteNotice(),
      ocrUsed && "Báo cáo có sử dụng OCR. Đối chiếu các trang liên quan trong phần chi tiết.",
      visualSkipped && "Kiểm tra hình ảnh đang tắt. Xem chi tiết trong tab Hình ảnh trang.",
    ].filter(Boolean);
    if (!notices.length && !hasFindings && !information.length) {
      notices.push("Báo cáo chưa đủ căn cứ để kết luận hai tài liệu khớp hoàn toàn.");
    }
    const [notice = "", ...statusNotices] = notices;
    const warnings = array(meta?.warnings).filter(hasText).length;
    const warningNotice = !incomplete && warnings ?
      "Có " + warnings + " lưu ý kỹ thuật, xem ở thanh cảnh báo phía trên." : "";
    return { exactMatch, incomplete, notice, statusNotices, warningNotice };
  }

  function informationRows(report) {
    const c = report?.metadata?.checks;
    const visual = visualApplies(report?.metadata);
    const pixels = [], sizes = [];
    if (visual) {
      for (const result of array(report?.visual_pages)) {
        if (!result) continue;
        if (result.pixel_exact_match === false || result.has_visual_diff === true ||
            [result.diff_pixel_ratio, result.diff_pixel_count, result.pixel_diff_pct]
              .some((n) => Number.isFinite(n) && n > 0)) pixels.push(result);
        if (result.size_mismatch === true) sizes.push(result);
      }
    }
    const findings = [
      ["visual", "Có sai khác hình ảnh khi đối chiếu pixel.", pixels,
        visual && c?.visual_exact_match === false],
      ["size", "Có sai khác kích thước trang.", sizes,
        visual && c?.page_sizes_match === false],
    ].filter(([, , pages, confirmed]) => pages.length || confirmed).map(([kind, explanation, pages]) => ({
      kind, explanation, evidence: { tab: "tab-visual", page: pages[0], pages },
    }));
    const links = array(c?.link_changes).filter(hasText);
    if (links.length) findings.push({
      kind: "links", explanation: "Báo cáo ghi nhận khác biệt về liên kết.", evidence: { links },
    });
    return findings;
  }

  function projectPageGroup(group, byId) {
    const children = group.entries.flatMap((entry) => {
      const finding = byId.get(entry?.change?.id);
      return finding && !finding.change.whitespace_only ? [{ entry, finding }] : [];
    });
    const headings = new Map(children.filter(({ finding }) => finding.clause.kind === "heading")
      .map(({ finding }) => [finding.clause.key, finding.clause]));
    const inherited = headings.size === 1 ? headings.values().next().value : null;
    for (const { entry, finding } of children) {
      if (inherited && finding.clause.kind !== "heading") {
        finding.clause = { ...inherited, location: finding.clause.location };
      }
      finding.group = group;
      finding.entry = entry;
    }
  }

  function findingLabel(change, group, location, pageKind) {
    const whitespace = change.whitespace_only === true;
    if (whitespace) return "Khoảng trắng";
    const { change_type: type } = change;
    if (group || type === "page_added" || type === "page_removed") {
      const side = group ? file(group.document_side) : type === "page_added" ? "File 2" : "File 1";
      const category = pageKind === "appendix" ? "Phụ lục" : pageKind === "digital_signature" ? "Trang ký số" : "";
      return ["Trang chỉ có trong " + side, location, category].filter(Boolean).join(" · ");
    }
    if (type === "moved") {
      return "Đoạn chuyển vị trí · " + resolveSummaryClause({ ...change, clause_heading: null }).location;
    }
    return "";
  }

  // Evidence retains the report records and the entries accepted by openChangeDetail.
  function build(report, reportItems) {
    const excerptsFor = SummaryExcerpts.createResolver(report);
    const changes = array(report?.changes);
    const candidates = changes.flatMap((change, index) => {
      if (!change || typeof change !== "object") return [];
      return excerptsFor.isPageNumberOnly(change) ? [] : [{ change, index, clause: resolveSummaryClause(change) }];
    });
    const byId = new Map(candidates.map((finding) => [finding.change.id, finding]));
    const projected = new Map();
    for (const item of array(reportItems?.main)) {
      if (!item) continue;
      if (Array.isArray(item.entries) && item.entries.some((entry) => entry?.change)) {
        projectPageGroup(item, byId);
      } else projected.set(item.id, item);
    }
    for (const entry of array(reportItems?.whitespace)) if (entry?.change) projected.set(entry.change.id, entry);
    const modifiedSlots = new Map(), originalSlots = new Map();
    array(report?.page_diffs).forEach((pair, index) => {
      if (page(pair?.page_original) && !originalSlots.has(pair.page_original)) originalSlots.set(pair.page_original, index);
      if (page(pair?.page_modified) && !modifiedSlots.has(pair.page_modified)) modifiedSlots.set(pair.page_modified, index);
    });
    // A heading found only in File 2 (modified-side anchor) joins the File 1 section of the same title.
    const originalKeyByHeading = new Map();
    for (const { clause } of candidates) {
      if (clause.kind === "heading" && clause.side === "original" && !originalKeyByHeading.has(clause.headingKey)) {
        originalKeyByHeading.set(clause.headingKey, clause.key);
      }
    }
    const sections = new Map();
    for (const { change, index, clause, group, entry: groupedEntry } of candidates) {
      const whitespace = change.whitespace_only === true;
      const named = clause.kind === "heading";
      const projection = projected.get(change.id);
      const entry = groupedEntry ?? (projection?.change ? projection : { change, slots: projection?.slots ?? new Set() });
      const slot = entry.slots.values().next().value ??
        originalSlots.get(change.page_original) ?? modifiedSlots.get(change.page_modified);
      const level = changeRisk(change);
      const clauseKey = named && clause.side === "modified" ?
        originalKeyByHeading.get(clause.headingKey) ?? clause.key : clause.key;
      const baseKey = named ? clauseKey : whitespace ? "whitespace" : group ? "group:" + group.id : clauseKey;
      // One section per clause; only low-risk rows are split off into the collapsed low-risk list.
      const key = JSON.stringify([baseKey, level === "low" ? "low" : "priority"]);
      const evidence = { tab: "tab-changes", id: change.id, parentId: whitespace ? null : group?.id, entry, group };
      const position = slot ?? ((page(change.page_original) ?? page(change.page_modified) ?? Infinity) - 1);
      const offset = summaryOffset(change.char_offset_original) ?? summaryOffset(change.char_offset_modified) ?? Infinity;
      const location = whitespace && !named ? "" : clause.location;
      const label = named ? clause.label : whitespace ? "Khoảng trắng" : group ?
        "Nhóm nội dung chỉ có trong " + file(group.document_side) : clause.label;
      const item = sections.get(key) ?? { key, baseKey, risk: level, evidence, position, offset, index, rows: [],
        kind: named ? "clause" : whitespace ? "whitespace" : group ? "page_group" : "clause",
        label, location, named, pageGroups: new Map() };
      if (item.location !== location) item.location = "";
      if (risks.indexOf(level) < risks.indexOf(item.risk)) item.risk = level;
      const partLabel = findingLabel(change, group, clause.location, groupedEntry?.member?.page_kind);
      const appendix = /^(?:phụ lục|appendix|annex)\s/iu.test(clause.label);
      const read = () => textRow(change, group ? SummaryExcerpts.build(change) :
        excerptsFor(change, clause.kpi || appendix), partLabel);
      if (group) {
        if (!item.pageGroups.has(group.id)) {
          item.pageGroups.set(group.id, {
            label: "Nhóm trang chỉ có trong " + file(group.document_side),
            evidence: { ...evidence, id: group.id, entry: null }, rows: [],
          });
        }
        const subsection = item.pageGroups.get(group.id);
        subsection.rows.push(lazyRow(evidence, subsection, read));
      } else item.rows.push(lazyRow(evidence, null, read));
      if (position < item.position || (position === item.position && offset < item.offset)) {
        item.position = position;
        item.offset = offset;
      }
      sections.set(key, item);
    }
    array(report?.anomalies).forEach((anomaly, index) => {
      if (!anomaly || typeof anomaly !== "object") return;
      const item = anomalyItem(anomaly, index, report.metadata);
      const slots = anomaly.document_side === "modified" ? modifiedSlots : originalSlots;
      const position = slots.get(anomaly.page_num) ?? ((page(anomaly.page_num) ?? Infinity) - 1);
      sections.set(item.key, { ...item, position, index: changes.length + index });
    });
    const rowRisk = (row) => risks.indexOf(changeRisk(row.evidence?.entry?.change ?? {}));
    const items = [], lowRisk = [];
    for (const { position, offset, index, pageGroups, ...item } of [...sections.values()].sort((a, b) =>
      risks.indexOf(a.risk) - risks.indexOf(b.risk) || a.position - b.position || (a.offset ?? Infinity) - (b.offset ?? Infinity) || a.index - b.index)) {
      for (const group of pageGroups?.values() ?? []) {
        for (const row of group.rows) item.rows.push(row);
        delete group.rows;
      }
      // Worst rows first inside a section, so the initial rows show what matters (sort is stable).
      item.rows?.sort((a, b) => rowRisk(a) - rowRisk(b));
      (item.risk === "low" ? lowRisk : items).push(item);
    }
    const information = informationRows(report);
    const textSections = [...items, ...lowRisk].filter(({ kind }) => kind === "clause" || kind === "page_group");
    const named = new Set(textSections.filter((item) => item.named).map((item) => item.baseKey)).size;
    const other = new Set(textSections.filter((item) => !item.named).map((item) => item.baseKey)).size;
    const counts = [named && named + " điều khoản", other && other + (named ? " vị trí khác" : " vị trí")]
      .filter(Boolean).join(" và ");
    const featured = textSections[0];
    const overview = counts ? "Hai file khác nhau ở " + counts + ". Thay đổi đáng chú ý nhất nằm ở “" + featured.label + "”."
      : items.length ? "Báo cáo ghi nhận " + items.length + " bất thường. Phát hiện ưu tiên là " + items[0].label + "."
        : information.length ? information.map(({ explanation }) => explanation).slice(0, 2).join(" ")
          : lowRisk.length ? "Báo cáo ghi nhận thay đổi ít rủi ro." : "";
    return { items, lowRisk, information, overview, lowRiskCount: lowRisk.reduce((n, item) => n + item.rows.length, 0),
      ...verification(report, information, items.length > 0 || lowRisk.length > 0) };
  }

  return { build, incompleteNotice, sectionNote };
})();
