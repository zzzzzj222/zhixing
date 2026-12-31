(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const el = textElement;
  const dialog = $("personal-memory");
  const endpoint = "/business/preferences";
  const memory = window.workMemory = {};
  const pending = new Map();
  let catalog = {};

  function action(text, fn, style = "text-button") {
    const button = el("button", text, style);
    button.type = "button";
    button.addEventListener("click", fn);
    return button;
  }
  memory.refresh = async () => {
    catalog = await requestJSON(endpoint, {cache:"no-store"});
    return catalog;
  };
  memory.preference = key => catalog[key]?.enabled ? catalog[key].value : null;
  memory.describe = (key, value) => catalog[key]?.options?.[value] || "";
  function removeProposal(id) {
    const item = pending.get(id);
    if (!item) return;
    const list = item.row.parentElement;
    item.row.remove();
    pending.delete(id);
    if (!list.childElementCount) {
      const root = $(item.area + "-suggestions");
      root.querySelector("h3").textContent = "已处理本轮记忆";
      root.querySelector(".hint").hidden = true;
    }
  }
  function picker(spec, value) {
    const input = el("select", "");
    input.setAttribute("aria-label", spec.name);
    if (!value) input.add(new Option("未设置", ""));
    for (const [key, name] of Object.entries(spec.options)) input.add(new Option(name, key));
    input.value = value || "";
    return input;
  }
  // 偏好在本机单独确认。候选标识只存在于当前页面，选择不会改写历史记录。
  async function update(row, key, body, status) {
    const buttons = [...row.querySelectorAll("button,select")].filter(b => !b.disabled);
    buttons.forEach(b => b.disabled = true);
    try {
      catalog = await requestJSON(endpoint + "/" + key, {
        method:"PUT", headers:{"Content-Type":"application/json"},
        body:JSON.stringify({...body, confirmed:true})
      });
      for (const [id, item] of pending) if (item.key === key) removeProposal(id);
      const spec = catalog[key];
      const result = !body.value ? "已删除" : body.enabled === false ? "已停用" : "已保存";
      showStatus(status, result + "“" + (spec.options[body.value] || spec.name) + "”。下次相关对话生效。");
      if (dialog.open) renderPreferences(key);
      window.dispatchEvent(new CustomEvent("office:preferences"));
    } catch (error) {
      buttons.forEach(b => b.disabled = false);
      showStatus(status, error.message, true);
    }
  }

  function renderPreferences(focusKey) {
    const list = $("memory-list"), status = $("memory-status");
    list.replaceChildren();
    for (const [key, spec] of Object.entries(catalog)) {
      const row = el("div", "", "preference-line");
      const info = el("div", "", "preference-info");
      info.append(el("strong", spec.name), el("span", !spec.value ? "未保存" : (spec.enabled ? "启用中" : "已停用") + " · " + spec.source, "hint"));
      const controls = el("div", "", "row");
      const select = picker(spec, spec.value);
      const change = (value, enabled) => update(row, key, {value, enabled, version:spec.version}, status);
      const save = action("确认保存", () => change(select.value, true), "secondary");
      save.disabled = true;
      select.onchange = () => save.disabled = !select.value || select.value === spec.value;
      controls.append(select,save);
      if (spec.value) {
        controls.append(action(spec.enabled ? "停用" : "启用", () => change(spec.value, !spec.enabled)));
        controls.append(action("删除", () => {
          if (confirm("删除“" + spec.name + "”偏好？后续对话将不再使用这条设置。")) change(null, false);
        }, "text-button caution"));
      }
      row.append(info, controls);
      list.append(row);
      if (focusKey === key) select.focus();
    }
  }
  $("open-memory").onclick = async () => {
    memory.switchPane(false);
    dialog.showModal();
    $("memory-list").replaceChildren();
    showStatus($("memory-status"), "正在读取已确认的偏好…");
    try {
      await memory.refresh();
      if (!$("pref-pane").hidden) showStatus($("memory-status"), "");
      renderPreferences();
    } catch (error) { showStatus($("memory-status"), error.message, true); }
  };
  $("memory-close").onclick = () => dialog.close();

  memory.clear = area => {
    const root = $(area + "-suggestions");
    for (const [id,item] of pending) if (item.area === area) pending.delete(id);
    root.replaceChildren();
    root.hidden = true;
  };
  memory.propose = async (area, candidates) => {
    if (!candidates?.length) return;
    const root = $(area + "-suggestions");
    const rows = el("div","");
    const status = el("p", "", "status");
    status.setAttribute("role","status");
    memory.clear(area);
    root.hidden = false;
    root.append(el("h3","保存为个人记忆？"), el("p","确认后才会跨会话使用。未确认的候选 30 分钟后失效。","hint"),rows,status);
    try {
      await memory.refresh();
      if (!root.contains(rows)) return;
      for (const item of candidates) {
        if (item.kind) {
          const row = memory.candidate(item, status, () => removeProposal(item.id));
          rows.append(row);
          pending.set(item.id, {...item, row, area});
          continue;
        }
        const spec = catalog[item.key];
        if (!spec || spec.version !== item.version) continue;
        const row = el("div", "", "preference-line");
        const label = el("div", "", "preference-info");
        const controls = el("div","","row");
        const select = picker(spec, item.value);
        const before = spec.value ? " · 当前为“" + spec.options[spec.value] + "”" : "";
        label.append(el("strong",spec.name),el("span",item.source + before,"hint"));
        const save = action("确认保存", () => update(row, item.key, {
          value:select.value, candidate:item.id, version:item.version
        }, status), "primary");
        const skip = action("跳过", async () => {
          skip.disabled = save.disabled = true;
          try {
            await requestJSON(endpoint + "/candidates/" + item.id, {method:"DELETE"});
            removeProposal(item.id);
            showStatus(status, "已跳过“" + spec.name + "”。已保存的偏好保持不变。");
          } catch (error) {
            skip.disabled = save.disabled = false;
            showStatus(status,error.message,true);
          }
        });
        controls.append(select,save,skip);
        row.append(label,controls);
        rows.append(row);
        pending.set(item.id,{...item, row, area});
      }
      if (!rows.childElementCount) memory.clear(area);
    } catch (error) {
      showStatus(status, error.message, true);
    }
  };

  function field(list, name, value, source) {
    if (value == null || value === "") return;
    const row = el("div","","memory-field");
    row.append(el("dt",name),el("dd",String(value)),el("dd",source || "","hint"));
    list.append(row);
  }
  memory.fields = snapshot => {
    const list = el("dl","","memory-fields");
    for (const [key,label] of Object.entries(snapshot.labels || {})) {
      const value = snapshot.fields[key];
      const trial = snapshot.trial?.[key];
      const from = snapshot.origins[key];
      const suffix = {amount:" 元",days:" 天"}[key] || "";
      if (value) field(list, label, value + suffix, from ? "第 " + from + " 轮" : "");
      else if (snapshot.missing?.includes(label)) field(list, label, "待补充");
      if (trial && trial !== value) {
        field(list, value ? "试算值" : label + " · 试算", trial + suffix,
          "第 " + (snapshot.trial_origins?.[key] || snapshot.turn) + " 轮 · 未采用");
      }
    }
    if (snapshot.analysis) {
      const {region, department, period, group_by} = snapshot.analysis;
      const when = key => snapshot.analysis_origins?.[key] ? "第 " + snapshot.analysis_origins[key] + " 轮" : "";
      field(list,"订单来源",snapshot.custom ? "导入订单" : "模拟订单", "指纹 " + snapshot.dataset.slice(0,8));
      field(list,"对比指标",snapshot.metrics.join("、"),when("metrics"));
      field(list,"分组维度",group_by,when("group_by"));
      field(list,"区域",region,when("region"));
      field(list,"部门",department,when("department"));
      field(list,"时间",period,when("period"));
      if (!region && !department && !period) field(list,"筛选条件","全部订单");
    }
    if (!list.childElementCount) field(list,"任务内容",snapshot.goal);
    const point = snapshot.checkpoint;
    if (point?.id) {
      const count = point.verified?.length;
      field(list,"LangGraph", "线程 " + point.thread_id.slice(0,8) + " · 检查点 " + point.id.slice(-8),
        count ? "已核对上轮 " + count + " 个节点" : "已保存 " + point.completed.length + " 个节点");
    }
    for (const [key,value] of Object.entries({...snapshot.preferences,...snapshot.overrides})) {
      field(list,"展示偏好",memory.describe(key, value),snapshot.overrides?.[key] ? "本轮要求" : "已确认偏好");
    }
    return list;
  };
  memory.answer = (data, conversationId) => {
    const root = $("answer-memory");
    root.replaceChildren();
    if (!data) return;
    const block = el("details", "", "answer-trace");
    const list = el("dl", "", "memory-fields");
    block.append(el("summary", "本轮用了什么 · 第 " + data.turn + " 轮"), list);
    field(list, "询问事项", data.focus?.join("、"), data.source_turn ? "第 " + data.source_turn + " 轮" : "");
    field(list, "本轮问题", data.resolved_question);
    field(list, "文档范围", data.documents?.join("、") || "全库", data.selected ? "本轮勾选" : "按问题匹配");
    field(list, "适用条件", data.conditions?.filter(c => !data.negative?.includes(c)).join("、"));
    field(list, "排除条件", data.negative?.join("、"));
    field(list, "计量单位", data.unit);
    field(list, "答复详略", data.style, data.style_source);
    field(list, "待澄清", data.clarification);
    memory.trace(block, data.recall);
    if (data.version && conversationId) memory.fromQuestion(block, conversationId, data.version);
    block.append(el("p","以上用于理解问题，回答依据请查看引用原文。","hint"));
    root.append(block);
  };
  memory.restoreAnalysis = (context, file) => {
    const body = new FormData();
    body.append("context",JSON.stringify(context));
    if (file) body.append("file", file);
    return requestJSON("/business/analysis/restore", {method:"POST",body});
  };
  memory.refresh().catch(() => {});
})();
