"use strict";

const SummaryExcerpts = (() => {
  const CELL_LIMIT = 160;
  const CONTEXT_LIMIT = 60;
  const ROW_LIMIT = 512;
  const SLOT_LIMIT = 128 * 1024;
  const REPORT_LIMIT = 1024 * 1024;
  const lineBreak = /[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]/u;
  const mark = /\p{M}/u;
  const number = /[+−-]?(?:\d{1,3}(?:\.\d{3})+(?:,\d+)?|\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d+)?)/u;
  const unit = /(?:[ \u00a0\u202f]*(?:%|‰|₫|đồng|VNĐ|VND|USD|EUR|ngày|tháng|năm|giờ|điểm|lần|kg|tấn)(?:\/(?:ngày|tháng|năm|giờ))?)?/u;
  const pageCounter = /^(?:Trang\s*\/\s*Page\s+\d+|Page\s+\d+(?:\s+of\s+\d+)?|Trang\s+\d+)$/iu;
  const rowValue = new RegExp("^" + number.source + unit.source + "$", "iu");
  const rowName = /^[\p{L}\p{N}][\p{L}\p{M}\p{N} .()_/-]*$/u;
  const implicitName = /^(?:(?:nhóm|group) [\p{L}\p{M}\p{N}-]+$|(?:[A-Z]|\d+(?:\.\d+)*)\.\s+\p{L})/iu;

  function valueInRow(line, start, end) {
    const left = line.length - line.trimStart().length;
    const opening = line[left] === "|" ? left + 1 : left;
    const body = line.slice(opening).trimEnd();
    const right = opening + (body.endsWith("|") ? body.slice(0, -1).trimEnd().length : body.length);
    const separator = /[:|\t]/u.exec(line.slice(opening, right));
    const candidate = (labelEnd, valueStart, explicit) => {
      if (valueStart > start || end > right || right - valueStart > CELL_LIMIT) return null;
      const label = line.slice(opening, labelEnd).trim();
      if (!rowName.test(label) || (!explicit && !implicitName.test(label.normalize("NFC"))) ||
          !rowValue.test(line.slice(valueStart, right))) return null;
      return { label, prefix: line.slice(valueStart, start), suffix: line.slice(end, right) };
    };
    if (separator) {
      const at = opening + separator.index;
      const value = line.slice(at + 1, right);
      return candidate(at, right - value.trimStart().length, true);
    }
    // Scan each gap once. Only gaps before a bounded, numeric suffix can delimit a value.
    for (const gap of line.slice(opening, right).matchAll(/[ \u00a0\u202f]+/gu)) {
      const at = opening + gap.index;
      const from = at + gap[0].length;
      if (from > start) break;
      if (!/[+−\d-]/u.test(line[from] ?? "")) continue;
      const value = candidate(at, from, gap[0].length > 1);
      if (value) return value;
    }
    return null;
  }

  function project(tokens, spend = () => true) {
    if (!Array.isArray(tokens) || !tokens.length) return null;
    const sides = ["insert", "delete"].map(() => ({ runs: [], length: 0, start: null, end: 0 }));
    for (const token of tokens) {
      if (typeof token?.text !== "string" || !spend(Math.max(1, token.text.length))) return null;
      const { op, text } = token;
      if (op !== "equal" && op !== "delete" && op !== "insert") return null;
      if (!text) continue;
      sides.forEach((side, index) => {
        if (op !== "equal") side.start ??= side.length;
        if (op !== (index === 0 ? "insert" : "delete")) {
          side.runs.push({ text, changed: op !== "equal" });
          side.length += text.length;
        }
        if (op !== "equal") side.end = side.length;
      });
    }
    for (const side of sides) side.text = side.runs.map((run) => run.text).join("");
    return sides;
  }

  function changeSides(change, spend) {
    const raw = [change?.original_text, change?.modified_text];
    const sides = project(change?.tokens, spend);
    if (sides && sides.every(({ text }, i) => typeof raw[i] !== "string" || raw[i] === text)) {
      return sides;
    }
    const type = change?.change_type;
    const oneSided = [
      type === "delete" || type === "page_removed",
      type === "insert" || type === "page_added" || type === "signature_added",
    ];
    const fallback = raw.map((value, index) => {
      const text = typeof value === "string" ? value : "";
      const changed = oneSided[index] && (raw[1 - index] == null || raw[1 - index] === "");
      return { text, runs: [{ text, changed }], start: changed ? 0 : null, end: text.length };
    });
    if (type === "replace" && raw.every((text) => typeof text === "string") && raw[0] !== raw[1] &&
        raw.every((text) => text.length <= ROW_LIMIT)) locateLegacyReplacement(fallback);
    return fallback;
  }

  function sliceRuns(runs, start, end) {
    const segments = [];
    let offset = 0;
    for (const run of runs) {
      const text = run.text.slice(Math.max(0, start - offset), Math.max(0, end - offset));
      if (text) segments.push({ text, changed: run.changed });
      offset += run.text.length;
      if (offset >= end) break;
    }
    return segments;
  }

  function excerpt({ text, runs, start, end }, before = "", after = "", cuts = {}, limit = CELL_LIMIT) {
    start = (start ?? 0) + before.length;
    end += before.length;
    text = before + text + after;
    runs = [{ text: before, changed: false }, ...runs, { text: after, changed: false }];
    if (!text) {
      return {
        segments: [{ text: "—", changed: false }], truncated: false, empty: true,
        label: "Không có văn bản trích dẫn",
      };
    }
    let left = Math.max(0, start - Math.min(CONTEXT_LIMIT, Math.floor(limit / 3)));
    if (left > 0 && /[\udc00-\udfff]/.test(text[left])) left -= 1;
    // Bound the temporary slice even when the complete edit covers a large page.
    const points = Array.from(text.slice(left, left + limit * 2 + 2));
    if (left > 0) {
      while (points.length && mark.test(points[0])) left += points.shift().length;
    }
    const firstSpace = points.findIndex((point) => /\s/u.test(point));
    const midWord = left ? !/\s/u.test(text[left - 1]) : cuts.before;
    if (midWord && firstSpace > 0 && points.slice(0, firstSpace).join("").length < start - left) {
      left += points.splice(0, firstSpace + 1).join("").length;
    }
    if (left || cuts.before) {
      while (left < start && points.length && /\s/u.test(points[0])) left += points.shift().length;
    }
    const available = limit - Number(Boolean(left || cuts.before));
    const rightCut = points.length > available || left + points.join("").length < text.length;
    let count = rightCut || cuts.after ? Math.min(available - 1, points.length) : points.length;
    if (rightCut || cuts.after) {
      while (count > 0 && mark.test(points[count] ?? "")) count -= 1;
      const lastSpace = points.slice(0, count).findLastIndex((point) => /\s/u.test(point));
      const boundary = left + points.slice(0, lastSpace).join("").length;
      if (lastSpace > 0 && (boundary >= end || (boundary > start && lastSpace >= count - 24))) count = lastSpace;
    }
    const right = left + points.slice(0, count).join("").length;
    const segments = sliceRuns(runs, left, right);
    if (left > 0 || cuts.before) segments.unshift({ text: "…", changed: false });
    if (rightCut || cuts.after) segments.push({ text: "…", changed: false });
    return { segments, truncated: Boolean(left || cuts.before || rightCut || cuts.after), empty: false };
  }

  function numberAt(text, start, end, edges) {
    const before = text.slice(Math.max(0, start - ROW_LIMIT), start);
    const lineStart = start - before.split(lineBreak).at(-1).length;
    const after = text.slice(end, end + ROW_LIMIT);
    const boundary = after.search(lineBreak);
    const lineEnd = boundary < 0 ? end + after.length : end + boundary;
    if ((lineStart === Math.max(0, start - ROW_LIMIT) && (lineStart || !edges.start)) ||
        lineEnd - lineStart > ROW_LIMIT) return null;
    const line = text.slice(lineStart, lineEnd);
    if (boundary < 0 && !(lineEnd === text.length && (edges.end || line.trimEnd().endsWith("|")))) {
      return null;
    }
    if (lineBreak.test(line)) return null;
    return valueInRow(line, start - lineStart, end - lineStart);
  }

  function verifiedValues(sides, sources, positions, edges) {
    if (sides.every(({ start }) => start === null)) return null;
    const values = sides.map((side, i) => {
      const start = side.start ?? 0;
      const end = side.start === null ? 0 : side.end;
      const position = positions[i];
      if (position === undefined || !sources[i].startsWith(side.text, position)) return null;
      return numberAt(sources[i], position + start, position + end, edges[i]);
    });
    const [a, b] = values;
    if (!a || !b || a.label.normalize("NFC") !== b.label.normalize("NFC") ||
        a.prefix !== b.prefix || a.suffix !== b.suffix) return null;
    const [original, modified] = sides.map(({ start, end, runs }, i) => [
      { text: values[i].prefix, changed: false },
      ...sliceRuns(runs, start ?? 0, start === null ? 0 : end),
      { text: values[i].suffix, changed: false },
    ].filter(({ text }) => text));
    if (original.map(({ text }) => text).join("") === modified.map(({ text }) => text).join("")) return null;
    return { label: a.label, original, modified };
  }

  function locateLegacyReplacement(sides) {
    const [a, b] = sides.map(({ text }) => Array.from(text));
    const limit = Math.min(a.length, b.length);
    let prefix = 0;
    let suffix = 0;
    while (prefix < limit && a[prefix] === b[prefix]) prefix += 1;
    while (suffix < limit - prefix && a.at(-1 - suffix) === b.at(-1 - suffix)) suffix += 1;
    sides.forEach((side, i) => {
      const points = i === 0 ? a : b;
      side.start = points.slice(0, prefix).join("").length;
      side.end = side.text.length - points.slice(points.length - suffix).join("").length;
      side.runs = [
        { text: side.text.slice(0, side.start), changed: false },
        { text: side.text.slice(side.start, side.end), changed: true },
        { text: side.text.slice(side.end), changed: false },
      ];
    });
  }

  const isPage = (value) => Number.isSafeInteger(value) && value > 0;
  const pairKey = (a, b) => a + ":" + b;

  function sourceExcerpt(source, side, limit) {
    const end = source.start + side.text.length;
    let left = Math.max(0, source.start - CONTEXT_LIMIT * 2);
    let right = end + CONTEXT_LIMIT * 2;
    if (/[\udc00-\udfff]/u.test(source.text[left] ?? "")) left -= 1;
    if (/[\udc00-\udfff]/u.test(source.text[right] ?? "")) right += 1;
    return excerpt(side, source.text.slice(left, source.start), source.text.slice(end, right),
      { before: left > 0, after: right < source.text.length }, limit);
  }

  function isPageCounterEdit(sides, sources) {
    if (sides.every(({ start }) => start === null)) return false;
    const lines = sides.map(({ text, start, end }, i) => {
      const source = sources?.[i];
      const whole = source?.text ?? text;
      const from = (source?.start ?? 0) + (start ?? 0);
      const to = (source?.start ?? 0) + end;
      if (to - from > CONTEXT_LIMIT || lineBreak.test(whole.slice(from, to)) ||
          (source && Math.min(from, whole.length - to) > ROW_LIMIT)) return "";
      const lead = whole.slice(Math.max(0, from - 120), from).split(lineBreak);
      const tail = whole.slice(to, to + 120).split(lineBreak);
      // Without the page stream, only explicit line breaks establish the line boundaries.
      if ((lead.length === 1 && !(source && from <= 120)) ||
          (tail.length === 1 && !(source && whole.length - to <= 120))) return "";
      return (lead.at(-1) + whole.slice(from, to) + tail[0]).trim();
    });
    return lines[0] !== lines[1] && lines.every((line) => pageCounter.test(line)) &&
      lines[0].replace(/\d+/gu, "#") === lines[1].replace(/\d+/gu, "#");
  }

  const isTextEdit = (change) => ["insert", "delete", "replace"].includes(change?.change_type);
  const protectedRisk = (change) => typeof change?.risk_level === "string" &&
    ["high", "critical"].includes(change.risk_level.toLowerCase());

  function rowLabel(text, start) {
    const before = text.slice(Math.max(0, start - ROW_LIMIT), start);
    const lines = before.split(lineBreak);
    const current = lines.pop().trim();
    const code = /^\|?\s*(\d+(?:\.\d+)*)(?:[.)]\s+\p{L}|\s*[|\t]|\s{2,}\p{L})/u.exec(current);
    if (code) return code[1];
    const groupLabel = (line) => {
      const label = line.trimStart().replace(/^\|/u, "").split(/[|:\t\d]/u, 1)[0].trim();
      return /^[A-Z]\.\s+\p{L}[\p{L}\p{M} /()_-]*$/u.test(label) ? label : "";
    };
    return groupLabel(current) ||
      ((current === "" || /^\|?\s*\d/u.test(current)) ? groupLabel(lines.at(-1) ?? "") : "");
  }

  function numericFacts(sides, sources) {
    if (sides.every(({ start }) => start === null) || !sources) return [];
    // The equal runs delimit corresponding edit clusters on both sides, including insertions.
    const groups = sides.map(({ runs }) => {
      const result = [];
      let start = 0, end = 0;
      for (const run of runs) {
        if (!run.changed) {
          result.push([start, end]);
          start = end + run.text.length;
          end = start;
        } else end += run.text.length;
      }
      result.push([start, end]);
      return result;
    });
    if (groups[0].length !== groups[1].length) return [];
    return groups[0].flatMap((range, i) => {
      const ranges = [range, groups[1][i]];
      if (ranges.every(([start, end]) => start === end)) return [];
      const pair = numericPair(ranges, sources);
      return pair ? [pair] : [];
    });
  }

  function numericPair(ranges, sources) {
    const values = sources.map((source, i) => {
      const [from, to] = ranges[i];
      if (to - from > 42) return null;
      const start = source.start + from;
      const end = source.start + to;
      const left = Math.max(0, start - 42);
      const right = end + 70;
      const window = source.text.slice(left, right);
      const pattern = new RegExp("(?<![\\p{L}\\p{N}])" + number.source + unit.source +
        "(?![\\p{L}\\p{N}]|[.,]\\d)", "giu");
      const match = [...window.matchAll(pattern)].find(({ index, 0: value }) =>
        index <= start - left && index + value.length >= end - left && (start < end || index + value.length > start - left));
      if (!match || (match.index === 0 && left > 0) ||
          (match.index + match[0].length === window.length && right < source.text.length)) return null;
      return { value: match[0],
        before: window.slice(0, match.index), after: window.slice(match.index + match[0].length) };
    });
    if (values.some((value) => !value) || values[0].value === values[1].value) return null;
    const [a, b] = values;
    const penalty = ({ value, before, after }) =>
      /(?:trừ\s+điểm|deduct(?:ed)?\s+points?)\s*[:=-]?\s*$/iu.test(before) ||
      (/(?:trừ|deduct(?:ed)?)\s*[:=-]?\s*$/iu.test(before) && /điểm|points?/iu.test(value + after.slice(0, 8)));
    return { a: a.value, b: b.value, penalty: values.every(penalty) };
  }

  function createResolver(report) {
    const meta = report?.metadata;
    const pdfPair = (meta?.comparison_mode ?? "pdf_vs_pdf") === "pdf_vs_pdf" &&
      (meta?.original_format ?? "pdf") === "pdf" && (meta?.modified_format ?? "pdf") === "pdf";
    const slots = new Map();
    const cache = new Map();
    let remaining = REPORT_LIMIT;
    if (pdfPair && Array.isArray(report?.page_diffs)) {
      for (const slot of report.page_diffs) {
        if (!isPage(slot?.page_original) || !isPage(slot.page_modified)) continue;
        const key = pairKey(slot.page_original, slot.page_modified);
        slots.set(key, slots.has(key) ? null : slot);
      }
    }
    function slotSources(change, sides) {
      const offsets = [change.char_offset_original, change.char_offset_modified];
      if (!pdfPair || !isPage(change.page_original) || !isPage(change.page_modified) ||
          !offsets.some((offset) => Number.isSafeInteger(offset) && offset >= 0)) return null;
      const key = pairKey(change.page_original, change.page_modified);
      if (!cache.has(key)) {
        let slotBudget = SLOT_LIMIT;
        const pair = project(slots.get(key)?.inline_tokens, (length) => {
          if (length > slotBudget || length > remaining) return false;
          slotBudget -= length;
          remaining -= length;
          return true;
        });
        cache.set(key, pair?.map(({ text }) => {
          // Backend offsets count Unicode code points, while JavaScript slices use UTF-16.
          const indices = [0];
          for (const char of text) indices.push(indices.at(-1) + char.length);
          return { text, indices };
        }));
      }
      return cache.get(key)?.map(({ text, indices }, i) => {
        const offset = offsets[i];
        const start = Number.isSafeInteger(offset) && offset >= 0 ? indices[offset] : undefined;
        return start !== undefined && text.startsWith(sides[i].text, start) ? { text, start } : null;
      });
    }

    function resolveKpi(change, sides, sources) {
      if (sides.some(({ text }) => text.length > ROW_LIMIT)) return null;
      const direct = verifiedValues(sides, sides.map(({ text }) => text), [0, 0],
        [change.char_offset_original, change.char_offset_modified].map((offset) => ({ start: offset === 0, end: false })));
      if (direct || !sources) return direct;
      const pageEdges = { start: true, end: true };
      return verifiedValues(sides, sources.map(({ text }) => text), sources.map(({ start }) => start),
        [pageEdges, pageEdges]);
    }

    function canOmitCounter(change, sides, sources) {
      return !protectedRisk(change) && isPageCounterEdit(sides, sources);
    }

    function resolve(change, numeric = false) {
      let budget = SLOT_LIMIT;
      const sides = changeSides(change, (length) => (budget -= length) >= 0);
      const contextual = isTextEdit(change);
      const contexts = contextual ? slotSources(change, sides) : null;
      const sources = contexts?.every(Boolean) ? contexts : null;
      const before = contextual && typeof change.context_before === "string" ? change.context_before.slice(-120) : "";
      const after = contextual && typeof change.context_after === "string" ? change.context_after.slice(0, 120) : "";
      const pageNumberOnly = contextual && canOmitCounter(change, sides, sources);
      const kpi = numeric && contextual && !pageNumberOnly ? resolveKpi(change, sides, sources) : null;
      const limit = numeric ? 108 : CELL_LIMIT;
      const [original, modified] = sides.map((side, index) => {
        if (!contextual || !sides.some(({ text }) => text)) return excerpt(side);
        const source = contexts?.[index];
        if (source) return sourceExcerpt(source, side, limit);
        if (index === 1) return { ...excerpt(side, "", "", {}, limit), excerptOnly: true };
        return excerpt(side, before, after, { before: Array.from(before).length >= CONTEXT_LIMIT,
          after: Array.from(after).length >= CONTEXT_LIMIT }, limit);
      });
      const edits = sides.map(({ runs }) => runs.filter(({ changed }) => changed));
      const facts = contextual && !pageNumberOnly ? numericFacts(sides, sources) : [];
      const labels = numeric && sources?.map(({ text, start }) => rowLabel(text, start));
      const label = kpi?.label || (labels && labels[0] === labels[1] ? labels[0] : "");
      return { original, modified, kpi, label, edits, facts, pageNumberOnly };
    }

    resolve.isPageNumberOnly = (change) => {
      if (!isTextEdit(change) || protectedRisk(change)) return false;
      const raw = [change.original_text ?? "", change.modified_text ?? ""];
      if (!raw.every((value) => typeof value === "string" && value.length <= ROW_LIMIT) ||
          !raw.some((value) => /\d/u.test(value))) return false;
      const before = typeof change.context_before === "string" ? change.context_before.slice(-120) : "";
      if (!/(?:trang|page)\s/iu.test(before + raw[0])) return false;
      // Counter checks do not need the excerpt, numeric facts or KPI reconstruction.
      const sides = changeSides({ change_type: change.change_type, original_text: raw[0], modified_text: raw[1] });
      const contexts = slotSources(change, sides);
      return canOmitCounter(change, sides, contexts?.every(Boolean) ? contexts : null);
    };
    return resolve;
  }

  return { build: createResolver(), createResolver };
})();
