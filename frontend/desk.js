(() => {
  const el = name => document.getElementById("desk-" + name);
  const entries = el("list");
  const create = el("create");
  const question = el("question");
  const title = el("title");
  const department = el("department");
  const note = el("note");
  const status = el("status");
  const plans = {
    "待处理": ["处理中", "开始处理", "记录接单情况与下一步安排。"],
    "处理中": ["已解决", "标记为已解决", "记录解决方案与处理结果。"],
    "已解决": ["待处理", "重新打开", "说明问题仍未解决的原因。"]
  };
  let loaded = false;
  let tickets = [];
  let active = null;
  let revision = 0;
  let refreshNumber = 0;
  let origin = null;
  let submissionKey;
  const notes = new Map();
  const post = (url, body, headers = {}) => requestJSON(url, {
    method: "POST", headers: { "Content-Type": "application/json",...headers }, body: JSON.stringify(body)
  });

  function renderList() {
    const filter = el("filter").value;
    const matching = tickets.filter(t => !filter || t.status === filter);
    entries.replaceChildren();
    showStatus(el("list-status"), matching.length ? "" : (filter ? "这个状态下暂无工单。" : "创建第一张工单后，可在这里查看进度。"));
    for (const ticket of matching) {
      const item = textElement("li", "");
      const action = textElement("button", "");
      action.type = "button";
      action.setAttribute("aria-current", String(active?.id === ticket.id));
      const meta = textElement("span", "", "row desk-heading");
      const state = textElement("span", ticket.status);
      state.dataset.ticketStatus = ticket.status;
      meta.append(textElement("span", ticket.id + " · " + ticket.department, "hint"), state);
      action.append(textElement("strong", ticket.title), meta);
      action.addEventListener("click", () => showTicket(ticket));
      item.append(action);
      entries.append(item);
    }
  }

  async function refresh() {
    const number = ++refreshNumber;
    el("refresh").disabled = true;
    showStatus(el("list-status"), "正在读取工单…");
    try {
      const result = await requestJSON("/business/tickets");
      if (number !== refreshNumber) return;
      loaded = true;
      tickets = result;
      const updated = tickets.find(t => t.id === active?.id);
      if (updated && updated.version !== active.version) {
        showTicket(updated, false);
        showStatus(status, "工单已更新，请核对最新处理记录。");
      } else renderList();
    } catch (error) {
      if (number === refreshNumber) showStatus(el("list-status"), error.message, true);
    } finally {
      if (number === refreshNumber) el("refresh").disabled = false;
    }
  }

  function confirmStep(visible) {
    el("confirm").hidden = !visible;
    el("lookup").hidden = visible;
    el("examples").hidden = visible;
    title.disabled = department.disabled = !visible || !!origin?.locked;
    el("recommendation").hidden = true;
    showStatus(status, "");
  }

  function openEditor() {
    revision++;
    active = null;
    create.hidden = false;
    el("detail").hidden = true;
    showStatus(status, "");
    renderList();
    question.focus();
  }

  function prepare(draft) {
    confirmStep(true);
    title.value = draft.title || question.value.trim().split("\n")[0].slice(0, 60);
    department.value = draft.department || "综合服务台";
    if (!department.value) department.selectedIndex = 0;
  }

  function linkDraft(ref) {
    origin = ref;
    submissionKey = null;
    el("linked").hidden = !ref;
    el("back").hidden = !!ref;
    question.readOnly = !!ref?.locked;
    el("origin").textContent = ref?.taskId ? "来自协作任务 · 版本 " + ref.version :
      ref?.auditRun ? "来自智能审单 · 仅创建复核工单" : "";
  }
  el("source").onclick = () => window.office.viewSource(origin);
  window.office.fillDraft = (draft,ref = null) => {
    linkDraft(ref);
    question.value = draft.description || "";
    prepare(draft);
    openEditor();
    showStatus(status, "已填入草稿，请核对标题、描述和处理部门后再创建。");
  };
  window.office.findTicket = async id => {
    const previous = revision;
    await refresh();
    if (revision !== previous && active?.id !== id) return;
    const ticket = tickets.find(t => t.id === id);
    if (!ticket) return showStatus(el("list-status"),"未读到关联工单，请刷新列表。",true);
    el("filter").value = "";
    showTicket(ticket);
    el("editor").scrollIntoView({block:"nearest"});
  };

  function showTicket(ticket, focus = true) {
    revision++;
    active = ticket;
    create.hidden = true;
    el("detail").hidden = false;
    el("subject").textContent = ticket.title;
    el("current").textContent = ticket.status;
    el("current").dataset.ticketStatus = ticket.status;
    el("meta").textContent = ticket.id + " · " + ticket.department;
    el("description").textContent = ticket.description;
    el("events").replaceChildren();
    for (const [index, event] of ticket.events.entries()) {
      const step = textElement("li", "");
      const meta = textElement("div", "", "row");
      const time = textElement("time", new Date(event.created_at).toLocaleString("zh-CN"), "hint");
      time.dateTime = event.created_at;
      const label = index > 0 && event.status === "待处理" ? "重新打开" : event.status;
      meta.append(textElement("strong", label), time);
      step.append(meta, textElement("p", event.note));
      el("events").append(step);
    }
    const [, action, placeholder] = plans[ticket.status];
    el("change").textContent = action;
    note.placeholder = placeholder;
    note.value = notes.get(ticket.id) || "";
    renderList();
    showStatus(status, "");
    if (focus) el("subject").focus();
  }

  function saved(ticket, current) {
    // 不让较早发出的列表请求覆盖已提交的状态，也不覆盖新打开的草稿。
    refreshNumber++;
    el("refresh").disabled = false;
    tickets = [ticket, ...tickets.filter(t => t.id !== ticket.id)];
    if (current) {
      el("filter").value = "";
      showTicket(ticket);
      entries.scrollTop = 0;
    } else renderList();
    if (!loaded) refresh();
  }

  function valid(input) {
    if (input.value.trim()) return true;
    input.focus();
    showStatus(status, "请补充内容，不能只填写空格。", true);
    return false;
  }

  async function submit(form, message, operation) {
    if (form.getAttribute("aria-busy") === "true") return;
    const version = revision;
    const controls = [...form.querySelectorAll("button, textarea, input, select")].filter(node => !node.disabled);
    form.setAttribute("aria-busy", "true");
    controls.forEach(node => { node.disabled = true; });
    showStatus(status, message);
    try {
      await operation(() => version === revision);
    } catch (error) {
      if (version === revision) showStatus(status, error.message, true);
    } finally {
      form.setAttribute("aria-busy", "false");
      controls.forEach(node => { node.disabled = false; });
      title.disabled = department.disabled = el("confirm").hidden || !!origin?.locked;
    }
  }

  el("examples").addEventListener("click", event => {
    if (event.target.tagName !== "BUTTON") return;
    question.value = event.target.textContent;
    create.requestSubmit();
  });
  el("manual").addEventListener("click", () => {
    prepare({});
    (question.value.trim() ? title : question).focus();
  });
  el("back").addEventListener("click", () => {
    confirmStep(false);
    question.focus();
  });
  question.addEventListener("input", () => {
    if (!el("recommendation").hidden) {
      el("recommendation").hidden = true;
      showStatus(status, "描述已修改，请核对处理部门或返回分流重新匹配。");
    }
  });

  create.addEventListener("submit", event => {
    event.preventDefault();
    if (!valid(question)) return;
    const description = question.value.trim();
    if (el("confirm").hidden) {
      submit(create, "正在匹配模拟制度…", async current => {
        const result = await post("/business/triage", { question: description });
        if (!current()) return;
        prepare(result);
        el("recommendation").hidden = false;
        el("team").textContent = "建议交给" + result.department;
        el("answer").textContent = result.answer;
        el("evidence").hidden = !result.sources.length;
        window.office.evidence(el("evidence"), result.sources);
      });
      return;
    }
    if (!valid(title)) return;
    const draft = { title: title.value.trim(), department: department.value, description };
    const ref = origin;
    submit(create, "正在保存工单…", async current => {
      let ticket;
      if (ref?.taskId) {
        ticket = await post("/business/tasks/" + ref.taskId + "/ticket",
          {version:ref.version,draft},{"X-Task-Confirm":"ticket"});
      } else if (ref?.auditRun) {
        ticket = await post("/business/audit/reviews/" + ref.auditRun + "/ticket",draft,{"X-Audit-Confirm":"ticket"});
      } else {
        submissionKey ||= crypto.randomUUID();
        ticket = await post("/business/tickets",draft,{"Idempotency-Key":submissionKey});
      }
      if (current()) {
        create.reset();
        linkDraft(null);
        confirmStep(false);
      }
      saved(ticket, current());
      window.dispatchEvent(new CustomEvent("office:ticket", { detail: {...ticket, origin:ref} }));
    });
  });

  note.addEventListener("input", () => notes.set(active.id, note.value));
  el("update").addEventListener("submit", event => {
    event.preventDefault();
    if (!valid(note)) return;
    const { id, version, status: from } = active;
    const change = { version, status: plans[from][0], note: note.value.trim() };
    submit(el("update"), "正在保存处理记录…", async current => {
      const ticket = await post("/business/tickets/" + id + "/transition", change);
      notes.delete(id);
      saved(ticket, current() || active?.id === id);
      window.dispatchEvent(new CustomEvent("office:ticket", { detail:ticket }));
    });
  });

  el("filter").addEventListener("change", renderList);
  el("refresh").addEventListener("click", refresh);
  el("new").addEventListener("click", () => {
    if (create.getAttribute("aria-busy") === "true") return;
    if (question.value.trim() && !confirm("另建工单会清空尚未提交的草稿，继续吗？")) return;
    linkDraft(null);
    create.reset();
    confirmStep(false);
    openEditor();
  });
  el("return").addEventListener("click", openEditor);
  window.addEventListener("office:show", event => {
    if (event.detail === "desk" && !loaded && !el("refresh").disabled) refresh();
  });
})();
