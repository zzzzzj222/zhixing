(() => {
  const office = window.office = window.office || {};
  const field = name => document.getElementById(`analysis-${name}`);
  const question = field("question");
  const chooser = field("file");
  const useModel = field("model");
  const pageSize = 8;
  const defaultQuestion = "按月统计销售额";
  const format = new Intl.NumberFormat("zh-CN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  let file = null;
  let result = null;
  let page = 0;
  let initialized = false;
  let pending = null;
  let saved = [];
  let taskRef = null;
  const memory = window.workMemory;
  const views = "/business/views/analysis";

  function detailValues(row) {
    return [row.order_id, row.date, row.department, row.region, row.sales, row.cost, row.profit];
  }

  function renderOrders() {
    const start = page * pageSize;
    const rows = result.rows.slice(start, start + pageSize);
    field("orders").replaceChildren(...rows.map(row => {
      const tr = document.createElement("tr");
      tr.append(...detailValues(row).map(value =>
        textElement("td", typeof value === "number" ? format.format(value) : value)
      ));
      return tr;
    }));
    field("page").textContent = `第 ${start + 1}–${start + rows.length} 笔，共 ${result.count} 笔`;
    field("pagination").hidden = result.count <= pageSize;
    field("prev").disabled = page === 0;
    field("next").disabled = start + pageSize >= result.count;
  }

  function exportOrders() {
    // 以文本导出外部字段，避免电子表格将订单号或分类名解释为公式。
    function cell(value) {
      if (typeof value === "number") return String(value);
      const safe = /^[=+@-]/.test(value) ? "'" + value : value;
      return '"' + safe.replaceAll('"', '""') + '"';
    }
    const lines = ["订单号,日期,部门,区域,销售额,成本,毛利",
      ...result.rows.map(row => detailValues(row).map(cell).join(","))];
    const blob = new Blob(["\ufeff", lines.join("\r\n")], { type: "text/csv;charset=utf-8" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = `${result.sample ? "模拟" : ""}订单明细-${result.metric}.csv`;
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href), 1000);
  }

  function examples() {
    const prompts = [defaultQuestion, "按部门看毛利", "按区域统计订单数", "按月看毛利率"];
    if (result) {
      prompts[0] = result.filters.length ? "清除筛选" : `只看${result.rows[0].region}`;
      if (result.sample && !result.filters.length) prompts[0] = "只看华东";
    }
    field("examples").replaceChildren(...prompts.map(prompt => {
      const button = textElement("button", prompt, "text-button");
      button.type = "button";
      button.addEventListener("click", () => {
        question.value = prompt;
        question.focus();
      });
      return button;
    }));
  }

  function privacy() {
    field("privacy").textContent = useModel.checked
      ? "发送问题文字给 DeepSeek，可能产生费用。订单明细仅在本机计算。"
      : "本地解析和计算，订单不会上传到云端。";
  }

  function updateSource() {
    field("source").textContent = file ? `当前文件 · ${file.name}` : "使用模拟订单";
    field("sample").hidden = !file;
  }

  function showResult(data) {
    result = data;
    page = 0;
    const scope = data.filters.join(" · ") || "全部订单";
    const engine = data.engine === "deepseek" ? "DeepSeek 解析" : "本地解析";
    const source = data.sample ? "模拟数据" : file.name;
    field("title").textContent = data.group_by === "合计"
      ? `${data.metric}汇总` : `${data.metric} · 按${data.group_by}分组`;
    field("meta").textContent = `${source} · ${scope} · ${engine}`;
    field("summary").textContent = data.summary;
    field("result").dataset.order = data.order || memory.preference("analysis") || "chart";
    field("formula").textContent = `计算口径 · ${data.formula}`;
    const grouping = data.group_by === "合计" ? "合计" : `按${data.group_by}分组`;
    field("context").textContent = `当前为${data.metric}${grouping}，追问时保留未改动的条件。`;
    field("empty").hidden = true;
    field("result").hidden = false;
    field("chart").replaceChildren();
    office.chart(field("chart"), data);
    renderOrders();
    examples();
    question.value = "";
    question.placeholder = "继续提问，例如按部门看毛利";
    showStatus(field("status"), "");
  }

  function busy(active) {
    field("output").setAttribute("aria-busy", String(active));
    for (const node of field("form").querySelectorAll("button, input, textarea, select")) node.disabled = active;
    field("submit").textContent = active ? "分析中…" : result ? "继续分析" : "开始分析";
  }

  async function analyze() {
    if (pending) return;
    const body = new FormData();
    body.set("question", question.value.trim());
    if (file) body.set("file", file);
    if (result) body.set("context", JSON.stringify(result.context));
    body.set("use_model", String(useModel.checked));
    body.set("remember", String(field("remember").checked));
    const current = pending = new AbortController();
    busy(true);
    showStatus(field("status"), result ? "正在重新计算，下方保留上次结果。" : "正在读取订单…");
    try {
      const data = await requestJSON("/business/analyze", { method: "POST", body, signal: current.signal });
      if (current === pending) {
        taskRef = null;
        showResult(data);
        if (field("remember").checked) {
          showStatus(field("status"),"已在本机保存这份表的最新分析条件。");
          listViews();
        }
      }
    } catch (error) {
      if (current === pending) {
        showStatus(field("status"), error.message + (result ? " 当前仍显示上一次结果。" : ""), true);
      }
    } finally {
      if (current === pending) {
        pending = null;
        busy(false);
      }
    }
  }

  function start(source) {
    taskRef = null;
    file = source;
    field("remember").checked = false;
    result = null;
    field("result").hidden = true;
    field("empty").hidden = false;
    field("orders").replaceChildren();
    field("chart").replaceChildren();
    field("context").textContent = "可按月份、部门或区域分组。";
    chooser.value = "";
    useModel.checked = false;
    privacy();
    updateSource();
    examples();
    question.value = defaultQuestion;
    analyze();
  }

  // 工作台直接带入本轮口径。先取消初次进入时的示例请求，避免迟到的响应覆盖用户文件。
  office.showAnalysis = (data, source,ref = null) => {
    taskRef = ref;
    initialized = true;
    pending?.abort();
    pending = null;
    file = data.sample ? null : source;
    field("remember").checked = false;
    chooser.value = "";
    useModel.checked = false;
    privacy();
    updateSource();
    showResult(data);
    busy(false);
  };
  function selectedView() {
    return saved.find(view => view.id === field("history").value);
  }
  function restoreLabel() {
    field("restore").textContent = selectedView()?.sample ? "恢复条件" : "选原表恢复";
  }
  async function listViews() {
    try {
      saved = await requestJSON(views,{cache:"no-store"});
      field("resume").hidden = !saved.length;
      field("history").replaceChildren(...saved.map(item => {
        const c = item.context;
        const dataset = item.sample ? "模拟订单" : "原表 " + c.dataset.slice(0,8);
        return new Option([dataset,c.period,c.region,c.department,c.group_by,c.metric].filter(Boolean).join(" · "),item.id);
      }));
      restoreLabel();
    } catch (error) { showStatus(field("status"),error.message,true); }
  }
  async function restore(source) {
    const item = selectedView();
    if (pending || !item || !source && !item.sample) return;
    const current = pending = new AbortController();
    busy(true);
    try {
      const restored = await memory.restoreAnalysis(item.context,source);
      if (pending !== current) return;
      office.showAnalysis(restored,source);
      showStatus(field("status"),"已核对文件指纹并重新计算。新筛选需再次勾选保存。");
    } catch (error) {
      if (pending === current) showStatus(field("status"),error.message,true);
    } finally {
      if (pending === current) { pending = null; busy(false); }
    }
  }
  field("history").onchange = restoreLabel;
  field("restore").onclick = () => selectedView()?.sample ? restore(null) : field("reattach").click();
  field("reattach").onchange = event => {
    const source = event.target.files[0];
    event.target.value = "";
    if (source) restore(source);
  };
  field("forget").onclick = async () => {
    const item = selectedView();
    if (!item || !confirm("删除这份表的分析条件？当前计算结果仍会显示。")) return;
    try {
      await requestJSON(views + "/" + item.id,{method:"DELETE"});
      field("remember").checked = false;
      await listViews();
      showStatus(field("status"),"已删除分析条件。");
    } catch (error) { showStatus(field("status"),error.message,true); }
  };
  window.addEventListener("office:show", event => {
    if (event.detail !== "analytics") return;
    listViews();
    if (initialized) return;
    initialized = true;
    start(null);
  });
  field("form").addEventListener("submit", event => {
    event.preventDefault();
    analyze();
  });
  chooser.addEventListener("change", () => {
    if (chooser.files.length) start(chooser.files[0]);
  });
  useModel.addEventListener("change", privacy);
  field("reset").addEventListener("click", () => start(file));
  field("sample").addEventListener("click", () => start(null));
  field("prev").addEventListener("click", () => { page--; renderOrders(); });
  field("next").addEventListener("click", () => { page++; renderOrders(); });
  field("export").addEventListener("click", exportOrders);
  field("draft").addEventListener("click", () => {
    office.draft({
      title: `核对${result.metric}数据`,
      department: "财务",
      description: [
        result.sample ? "模拟订单核对" : `订单文件：${file.name}`,
        result.filters.join("、") || "全部订单",
        result.summary,
        `计算口径：${result.formula}`,
        "请协助确认以上汇总数据及其计算口径。"
      ].join("\n")
    },taskRef);
  });
})();
