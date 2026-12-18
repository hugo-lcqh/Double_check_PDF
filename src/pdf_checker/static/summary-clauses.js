"use strict";

function summaryOffset(value) {
  return Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function summaryMovePosition(page, offset, word) {
  const position = offset === null ? "" : "vị trí " + (offset + 1);
  if (page !== null) return "trang " + page + (position ? " (" + position + ")" : "");
  if (word) return position ? position + " trong văn bản Word" : "văn bản Word";
  return position || "vị trí chưa xác định";
}

function resolveSummaryClause(change) {
  const original = summaryOffset(change?.page_original) || null;
  const modified = summaryOffset(change?.page_modified) || null;
  const word = change?.page_original === null && change?.change_type !== "page_added";
  let location = word ? "Văn bản Word" : "Vị trí chưa xác định";
  if (original !== null && original === modified) {
    location = "Trang " + original;
  } else if (original !== null || modified !== null) {
    location = "Trang " + [
      original !== null ? "File 1: " + original : "",
      modified !== null ? "File 2: " + modified : "",
    ].filter(Boolean).join(" · ");
  }

  const raw = typeof change?.clause_heading === "string" ? change.clause_heading.slice(0, 180) : "";
  const points = Array.from(raw.trim().replace(/\s+/gu, " ").normalize("NFC"));
  const heading = points.length > 90 ? points.slice(0, 89).join("").trimEnd() + "…" : points.join("");
  if (heading) {
    const clause = /^(?:(?:điều|article)\s+(\d+(?:\.\d+)*|[IVXLCDM]+)|(\d+(?:\.\d+)+))(?=$|[\s.:–—(-])\.?\s*(?:[:–—-]\s*)?(.*)$/iu.exec(heading);
    const label = clause ? "Điều " + (clause[1] ?? clause[2]).replace(/\.$/u, "") +
      (clause[3] ? " — " + clause[3] : "") : heading;
    const kpi = /^(?:bảng\s+(?:kpi|phạt vi phạm)|(?:phụ lục|appendix|annex|schedule)(?=$|[\s:–—-]).*(?:kpi|tiêu chí|phạt))/iu.test(heading);
    const anchor = change.clause_anchor;
    const hasAnchor = (typeof anchor === "string" && anchor.trim() !== "") || summaryOffset(anchor) !== null;
    const position = hasAnchor ? ["anchor", anchor] : ["page", original, modified];
    const key = JSON.stringify(["heading", heading.toLowerCase(), ...position]);
    const side = typeof anchor === "string" ? anchor.split(":", 1)[0] : "";
    return { kind: "heading", key, label, location, kpi, side, headingKey: heading.toLowerCase() };
  }

  if (change?.change_type === "moved") {
    const before = summaryMovePosition(original, summaryOffset(change.char_offset_original), word);
    const after = summaryMovePosition(modified, summaryOffset(change.char_offset_modified), false);
    location = "File 1: " + before + " → File 2: " + after;
  }
  return { kind: "location", key: JSON.stringify(["location", location]), label: location, location };
}
