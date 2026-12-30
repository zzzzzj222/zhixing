(() => {
  const get = (name) => document.getElementById(`guide-${name}`);
  const form = get("form");
  const scenario = get("scenario");
  const status = get("status");
  const draft = get("draft");
  const materials = get("materials");
  const placeholder = get("summary").textContent;
  const handoff = get("handoff").textContent;
  let forms;
  let loading;
  let revision = 0;
  let taskRef = null;

  function refreshProgress() {
    const count = materials.querySelectorAll("input:checked").length;
    get("progress").textContent = `已准备 ${count} / ${materials.children.length}`;
  }

  function resetResult() {
    revision += 1;
    get("submit").disabled = false;
    get("output").setAttribute("aria-busy", "false");
    get("heading").textContent = "办理指引";
    get("summary").textContent = placeholder;
    get("result").hidden = true;
    showStatus(get("draft-status"), "");
    showStatus(status, "");
  }

  function setFields(item, values) {
    taskRef = null;
    get("handoff").textContent = handoff;
    resetResult();
    scenario.value = item.id;
    get("description").textContent = item.description;
    const fields = item.fields.map((field) => {
      const wrapper = document.createElement("div");
      const label = textElement("label", field.label);
      const control = document.createElement(field.type === "select" ? "select" : "input");
      control.id = `guide-field-${field.key}`;
      control.name = field.key;
      control.required = field.required;
      label.htmlFor = control.id;
      if (field.type === "select") {
        control.add(new Option("请选择", ""));
        for (const option of field.options) control.add(new Option(option, option));
      } else {
        control.type = field.type;
        control.placeholder = field.placeholder;
        if (field.type === "number") {
          control.step = control.min = field.key === "amount" ? "0.01" : "1";
          if (field.key === "days") control.max = "9999";
        } else control.maxLength = 200;
      }
      control.value = values[field.key] ?? "";
      wrapper.append(label, control);
      return wrapper;
    });
    get("fields").replaceChildren(...fields);
  }

  function render(result) {
    get("heading").textContent = `${result.title}指引`;
    get("summary").textContent = result.summary;
    const order = window.workMemory.preference("order");
    get("approval").hidden = order !== "approval";
    get("step-section").style.order = order === "steps" ? "-1" : "";
    const approvals = result.steps.filter(step => /审批|签批|审核|批准/.test(step));
    get("approvers").replaceChildren(...(approvals.length ? approvals : [result.summary]).map(line => textElement("li",line)));
    materials.replaceChildren(...result.materials.map((item) => {
      const label = document.createElement("label");
      const box = document.createElement("input");
      box.type = "checkbox";
      label.append(box, textElement("span", item));
      return label;
    }));
    refreshProgress();
    for (const key of ["steps", "notes"]) {
      get(key).replaceChildren(...result[key].map((item) => textElement("li", item)));
    }
    get("evidence").replaceChildren();
    window.office.evidence(get("evidence"), result.sources);
    draft.value = result.draft;
    get("result").hidden = false;
  }

  async function generate({ example = false, focus = false } = {}) {
    resetResult();
    const current = revision;
    const values = Object.fromEntries(new FormData(form));
    get("submit").disabled = true;
    get("output").setAttribute("aria-busy", "true");
    get("summary").textContent = "正在核对模拟制度…";
    showStatus(status, "正在生成指引…");
    try {
      const result = await requestJSON("/business/guide", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scenario: scenario.value, values }),
      });
      if (current !== revision) return;
      render(result);
      showStatus(status, example ? "当前使用示例条件，可修改后重新生成。" : "已生成指引和申请草稿。");
      if (focus && !document.getElementById("guides").hidden) get("heading").focus();
    } catch (error) {
      if (current !== revision) return;
      get("summary").textContent = "未生成指引，请核对办理条件后重试。";
      showStatus(status, error.message, true);
    } finally {
      if (current === revision) {
        get("output").setAttribute("aria-busy", "false");
        get("submit").disabled = false;
      }
    }
  }

  // 首次切换与协作入口复用同一次请求。只有最后一次选择可以更新表单和结果。
  async function showGuide(id, values = {},ref = null) {
    resetResult();
    const current = revision;
    get("retry").hidden = true;
    if (!forms) {
      showStatus(status, "正在读取办理事项…");
      try {
        loading ??= requestJSON("/business/guides").finally(() => { loading = null; });
        const items = await loading;
        if (current !== revision) return;
        if (!items.length) throw new Error("暂时没有可用的办理事项。");
        forms = items;
        scenario.replaceChildren(...items.map((item) => new Option(item.title, item.id)));
        form.hidden = false;
      } catch (error) {
        if (current !== revision) return;
        showStatus(status, error.message, true);
        get("retry").hidden = false;
        get("retry").onclick = () => showGuide(id, values);
        return;
      }
    }
    const item = id ? forms.find((entry) => entry.id === id) : forms[0];
    if (!item) {
      setFields(forms[0], {});
      showStatus(status, "未匹配到事项，请手动选择。", true);
      return;
    }
    setFields(item, id ? values : item.example);
    taskRef = ref;
    if (ref) get("handoff").textContent = "此草稿关联协作任务第 " + ref.version + " 版。修改办理条件后会另开独立表单。";
    if (form.checkValidity()) await generate({ example: !id });
    else showStatus(status, "请补充办理条件，确认后生成指引。");
  }

  const selected = () => forms.find((item) => item.id === scenario.value);
  window.office.showGuide = showGuide;
  window.addEventListener("office:show", (event) => {
    if (event.detail === "guides" && !forms && !loading) showGuide();
  });
  scenario.addEventListener("change", () => setFields(selected(), {}));
  get("fields").addEventListener("input", () => {
    if (taskRef) {
      taskRef = null;
      get("handoff").textContent = "办理条件已改变。这份表单可独立建单，原协作任务的条件保持不变。";
    }
    resetResult();
  });
  get("example").addEventListener("click", () => {
    setFields(selected(), selected().example);
    generate({ example: true, focus: true });
  });
  get("clear").addEventListener("click", () => {
    setFields(selected(), {});
    get("fields").querySelector("input, select").focus();
  });
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    generate({ focus: true });
  });
  materials.addEventListener("change", refreshProgress);
  const actionStatus = get("draft-status");
  draft.addEventListener("input", () => showStatus(actionStatus, ""));
  function draftReady() {
    if (draft.value.trim()) return true;
    showStatus(actionStatus, "请先填写草稿内容。", true);
    draft.focus();
    return false;
  }
  get("copy").addEventListener("click", async () => {
    if (!draftReady()) return;
    try {
      await navigator.clipboard.writeText(draft.value);
      showStatus(actionStatus, "已复制草稿。");
    } catch {
      draft.select();
      showStatus(actionStatus, "浏览器不允许自动复制。已选中草稿，请手动复制。", true);
    }
  });
  get("ticket").addEventListener("click", () => {
    if (!draftReady()) return;
    window.office.draft({
      title: selected().title,
      department: scenario.value === "equipment" ? "行政" : "财务",
      description: draft.value.trim(),
    },taskRef);
  });
})();
