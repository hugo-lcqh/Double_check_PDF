"use strict";

const SummaryView = (() => {
  const ITEM_LIMIT = 30;
  const ROW_LIMIT = 60;

  function render(panel, content, { el, displayDiffText, riskLabels, detailAction }) {
    const display = (text) => displayDiffText(text.replace(/[↵␣⇥\s]/gu, " "));
    const article = el("article", "summary-document");
    const heading = el("h2", null, "Tóm tắt đối chiếu");
    article.appendChild(heading);
    if (content.overview) {
      article.appendChild(el("p", "summary-overview", display(content.overview)));
    }
    const warnings = document.getElementById("warnings-banner");
    const warningCount = warnings && !warnings.classList.contains("hidden")
      ? document.getElementById("warnings-list")?.children.length : 0;
    const notice = content.incomplete ? SummaryContent.incompleteNotice(warningCount) : content.notice;
    for (const message of [notice, ...content.statusNotices, content.warningNotice].filter(Boolean)) {
      article.appendChild(el("p", "summary-notice", message));
    }
    const priority = el("ol", "summary-sections");
    priority.setAttribute("role", "list");
    article.appendChild(priority);
    const information = el("ul", "summary-information");
    const informationSection = el("section");
    if (content.information.length) {
      informationSection.append(el("h3", null, "Phát hiện khác"), information);
      article.appendChild(informationSection);
    }
    const low = el("details", "summary-low");
    const disclosure = el("summary", null, "Thay đổi ít rủi ro (" + content.lowRiskCount + ")");
    const lowList = el("ol", "summary-sections");
    lowList.setAttribute("role", "list");
    lowList.start = content.items.length + 1;
    low.append(disclosure, lowList);
    if (content.lowRiskCount) article.appendChild(low);

    function detail(evidence, label, caption) {
      const action = detailAction(evidence);
      if (!action) return null;
      if (caption || evidence.tab === "tab-changes") {
        const link = el("a", "summary-detail summary-detail-link", caption || "Xem chi tiết");
        link.setAttribute("href", "#" + evidence.tab);
        link.setAttribute("aria-label", ["Xem chi tiết", caption, label].filter(Boolean).join(" · "));
        link.addEventListener("click", (event) => {
          event.preventDefault();
          action();
        });
        return link;
      }
      const button = el("button", "btn btn-secondary btn-sm summary-detail", "Xem chi tiết");
      button.type = "button";
      button.setAttribute("aria-label", "Xem chi tiết · " + display(label));
      button.addEventListener("click", action);
      return button;
    }

    function tableFor(section, kpi, title) {
      const wrap = el("div", "summary-table-scroll");
      wrap.tabIndex = 0;
      wrap.setAttribute("role", "region");
      wrap.setAttribute("aria-label", "Bảng đối chiếu · " + title);
      const table = el("table", kpi ? "summary-table summary-table-kpi" : "summary-table");
      const row = el("tr");
      // Keep table semantics when the mobile layout changes their CSS display.
      table.setAttribute("role", "table");
      row.setAttribute("role", "row");
      const headers = kpi ? ["Tiêu chí", "File 1", "File 2"] :
        ["Hạng mục", "File 1 (Bản mẫu)", "File 2 (Bản đối chiếu)"];
      for (const label of headers) {
        const th = el("th", null, label);
        th.scope = "col";
        th.setAttribute("role", "columnheader");
        row.appendChild(th);
      }
      const head = el("thead");
      head.setAttribute("role", "rowgroup");
      head.appendChild(row);
      const body = el("tbody");
      body.setAttribute("role", "rowgroup");
      table.append(head, body);
      wrap.appendChild(table);
      section.appendChild(wrap);
      return body;
    }

    function excerptCell(excerpt, fileLabel) {
      const cell = el("td");
      cell.setAttribute("role", "cell");
      const mobileLabel = el("span", "summary-file-label", fileLabel);
      mobileLabel.setAttribute("aria-hidden", "true");
      cell.appendChild(mobileLabel);
      const text = el("bdi", "summary-excerpt");
      for (const segment of excerpt.segments) {
        const value = segment.changed && /^\s+$/u.test(segment.text)
          ? displayDiffText(segment.text, true) : display(segment.text);
        text.appendChild(segment.changed ? el("strong", null, value) : document.createTextNode(value));
      }
      if (excerpt.empty) text.setAttribute("aria-label", excerpt.label);
      cell.appendChild(text);
      if (excerpt.excerptOnly && !excerpt.empty) cell.appendChild(el("p", "summary-explanation", "Trích đoạn"));
      return cell;
    }

    function startSection(item, list, number) {
      const section = el("li", "summary-section");
      const title = number + ". " + display(item.label);
      section.appendChild(el("h3", null, title));
      const level = Object.hasOwn(riskLabels, item.risk) ? item.risk : null;
      const meta = el("div", "summary-meta");
      meta.appendChild(el("span", "badge risk-" + (level ?? "low"), level ? riskLabels[level] : "Chưa phân loại"));
      if (item.location && item.location !== item.label) meta.appendChild(el("span", null, display(item.location)));
      section.appendChild(meta);
      list.appendChild(section);
      return { item, section, title, shown: 0 };
    }

    const dirtyNotes = new Set();
    function appendRow(current) {
      const { item, section, title, shown } = current;
      const { evidence, groupSection, read } = item.rows[shown];
      const row = read();
      if (groupSection !== current.group) {
        current.group = groupSection;
        current.container = section;
        current.body = null;
        if (groupSection) {
          current.container = el("section");
          current.container.appendChild(el("h4", null, groupSection.label));
          const link = detail(groupSection.evidence, display(groupSection.label) + " · " + title);
          if (link) current.container.appendChild(link);
          section.appendChild(current.container);
        }
      }
      if (!current.body || row.kind !== current.kind) {
        const tableTitle = groupSection ? title + " · " + groupSection.label : title;
        current.body = tableFor(current.container, row.kind === "kpi", tableTitle);
        current.kind = row.kind;
      }
      const tr = el("tr");
      tr.setAttribute("role", "row");
      tr.tabIndex = -1;
      const caption = display(row.label || "Đoạn " + (shown + 1));
      const label = el("th");
      label.scope = "row";
      label.setAttribute("role", "rowheader");
      const link = detail(evidence, title, caption);
      if (link) label.appendChild(link);
      else label.textContent = caption;
      tr.append(label, excerptCell(row.original, "File 1"), excerptCell(row.modified, "File 2"));
      current.body.appendChild(tr);
      const note = current.note ??= { rows: [], element: el("p", "summary-note") };
      note.rows.push(row);
      dirtyNotes.add(note);
      section.appendChild(note.element);
      current.shown += 1;
      rowsLeft -= 1;
      return tr;
    }

    function listState(items, list, start) {
      return { items, list, start, next: 0, pending: [], head: 0 };
    }

    const main = listState(content.items, priority, 1);
    const lowRisk = listState(content.lowRisk, lowList, lowList.start);
    let itemsLeft = ITEM_LIMIT;
    let rowsLeft = ROW_LIMIT - content.information.length;

    // The disclosure and the main list draw from the same budget.
    function showItems(state, reserved = 0) {
      let first;
      while (itemsLeft > reserved && rowsLeft > reserved * 2 && state.next < state.items.length) {
        const current = startSection(state.items[state.next], state.list, state.start + state.next);
        state.next += 1;
        itemsLeft -= 1;
        const row = appendRow(current);
        first ??= row;
        if (rowsLeft > reserved * 2 && current.shown < current.item.rows.length) appendRow(current);
        if (current.shown < current.item.rows.length) state.pending.push(current);
      }
      return first;
    }

    function showPending(state) {
      let first;
      while (rowsLeft && state.head < state.pending.length) {
        const current = state.pending[state.head];
        const row = appendRow(current);
        first ??= row;
        if (current.shown === current.item.rows.length) state.head += 1;
      }
      return first;
    }

    for (const finding of content.information) {
      const row = el("li");
      row.appendChild(el("span", null, display(finding.explanation)));
      const button = detail(finding.evidence, finding.explanation);
      if (button) row.appendChild(button);
      information.appendChild(row);
    }
    if (!content.items.length && !content.information.length && !content.lowRiskCount && !content.notice) {
      const empty = el("p", "summary-notice", "Báo cáo chưa có phát hiện để tóm tắt.");
      empty.setAttribute("role", "status");
      article.appendChild(empty);
    }
    const pagination = el("div", "summary-pagination");
    const status = el("p");
    status.setAttribute("role", "status");
    const more = el("button", "btn btn-secondary btn-sm", "Xem thêm mục");
    more.type = "button";
    pagination.append(more, status);
    article.appendChild(pagination);

    function update() {
      const states = low.open ? [main, lowRisk] : [main];
      const remaining = states.reduce((count, state) => count + state.items.length - state.next, 0);
      const pending = states.some((state) => state.head < state.pending.length);
      status.textContent = remaining ? "Còn " + remaining + " mục" : pending ? "Còn dòng chưa hiển thị" : "";
      pagination.classList.toggle("hidden", !remaining && !pending);
    }

    function load(append) {
      panel.setAttribute("aria-busy", "true");
      try {
        append();
        for (const { rows, element } of dirtyNotes) element.textContent = display(SummaryContent.sectionNote(rows));
        update();
      } catch (error) {
        console.error("Không thể dựng tóm tắt đối chiếu", error);
        const message = el("p", "summary-notice", "Không thể hiển thị tóm tắt. Vui lòng xem các tab chi tiết.");
        message.setAttribute("role", "alert");
        panel.replaceChildren(message);
        message.tabIndex = -1;
        message.focus();
      } finally {
        dirtyNotes.clear();
        panel.setAttribute("aria-busy", "false");
      }
    }

    more.addEventListener("click", () => load(() => {
      itemsLeft = ITEM_LIMIT;
      rowsLeft = ROW_LIMIT;
      const reserved = low.open ? Math.min(ITEM_LIMIT / 2, lowRisk.items.length - lowRisk.next) : 0;
      const first = showItems(main, reserved);
      const firstLow = low.open ? showItems(lowRisk) : null;
      const nextMain = showPending(main);
      const nextLow = low.open ? showPending(lowRisk) : null;
      (first ?? firstLow ?? nextMain ?? nextLow)?.focus();
    }));
    low.addEventListener("toggle", () => load(() => {
      if (low.open) showItems(lowRisk);
    }));
    panel.replaceChildren(article);
    load(() => showItems(main));
  }

  return { render };
})();
