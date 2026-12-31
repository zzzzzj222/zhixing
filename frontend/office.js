(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const el = textElement;
  const office = window.office = {};
  const memory = window.workMemory;
  const tasksPath = "/business/tasks";
  const phases = {answered:"已答复", running:"协作中", ready:"待确认", needs_input:"待补充", preview:"仅试算", paused:"已暂停",
    interrupted:"执行中断", failed:"未完成", cancelled:"已取消", submitting:"建单待核对", done:"已建单", success:"已完成"};
  const reduce = matchMedia("(prefers-reduced-motion: reduce)");
  const motion = $("motion-toggle");
  function applyMotion(enabled) {
    const active = enabled && !reduce.matches;
    document.documentElement.classList.toggle("reduce-motion", !active);
    motion.setAttribute("aria-pressed", String(active));
    motion.querySelector("span").textContent = active ? "动效开" : "动效关";
    motion.disabled = reduce.matches;
    motion.title = reduce.matches ? "已跟随系统减少动态效果" : "切换协作动效";
  }
  function syncMotion() {
    let enabled = true;
    try { enabled = localStorage.getItem("office-motion") !== "off"; } catch {}
    applyMotion(enabled);
  }
  motion.onclick = () => {
    const active = motion.getAttribute("aria-pressed") !== "true";
    applyMotion(active);
    try {localStorage.setItem("office-motion", active ? "on":"off");} catch {}
  };
  reduce.addEventListener("change", syncMotion);
  syncMotion();
  const pages = [...document.querySelectorAll("#sections a")];
  const sections = pages.map(link => link.hash.slice(1));
  let currentPage, replayTimer, replaySource;
  function navigate(page) {
    if (!sections.includes(page)) page = "agents";
    currentPage = page;
    pages.forEach((link, i) => {
      const visible = sections[i] === page;
      $(sections[i]).hidden = !visible;
      if (visible) link.setAttribute("aria-current", "page");
      else link.removeAttribute("aria-current");
    });
    window.scrollTo(0, 0);
    window.dispatchEvent(new CustomEvent("office:show", {detail: page}));
    if (page === "agents") requestAnimationFrame(connect);
  }
  function go(page) {
    if (location.hash !== "#" + page) history.pushState(null, "", "#" + page);
    navigate(page);
  }
  pages.forEach(link => link.addEventListener("click", event => {
    event.preventDefault();
    go(link.hash.slice(1));
  }));
  const linkedTask = () => location.hash.match(/^#agents\/([0-9a-f]{32})(?:\/(?:trace|rounds))?$/)?.[1];
  function linkedDetails() {
    if (!linkedTask()) return;
    $("task-trace").hidden = !/\/(trace|rounds)$/.test(location.hash);
    $("task-rounds").open = location.hash.endsWith("/rounds");
    $("task-details").setAttribute("aria-expanded",String(!$("task-trace").hidden));
  }
  function readLocation() {
    const linked = linkedTask();
    const running = initialized;
    navigate(linked ? "agents" : location.hash.slice(1));
    if (linked && running && linked !== task?.id) openTask(linked);
    else if (linked && linked === task?.id) linkedDetails();
  }
  window.addEventListener("hashchange", readLocation);

  function button(name, handler, style = "secondary") {
    const node = el("button", name, style);
    node.type = "button";
    node.addEventListener("click", handler);
    return node;
  }
  function pair(label, text) {
    const line = el("div", "", "info-row");
    line.append(el("span", label), el("span", text));
    return line;
  }
  office.evidence = (container, sources) => {
    container.replaceChildren();
    if (!sources?.length) return;
    const section = el("details", "", "evidence");
    section.append(el("summary", "查看制度原文（" + sources.length + "）"));
    for (const source of sources) {
      section.append(el("h3", source.filename), el("p", source.location, "hint"), el("blockquote", source.text));
    }
    container.append(section);
  };
  const readable = text => text.replace(/(\d) %/g, "$1%")
    .replace(/(?<![\d,.])\d{4,12}(?:\.\d{1,2})?(?=\s*元)/g, n => format(Number(n)));
  const format = n => n.toLocaleString("zh-CN", {maximumFractionDigits: 2});
  office.chart = (container, result) => {
    container.replaceChildren();
    const max = Math.max(0, ...result.groups.map(g => g.value));
    const min = Math.min(0, ...result.groups.map(g => g.value));
    const span = max - min || 1;
    const chart = el("div", "", "bars");
    chart.setAttribute("aria-label", result.metric + " · 按" + result.group_by);
    for (const group of result.groups) {
      const row = el("div", "", "bar-row");
      const track = el("span", "", "track");
      const bar = el("span", "", group.value < 0 ? "bar negative" : "bar");
      bar.style.left = ((Math.min(0, group.value) - min) / span * 100) + "%";
      bar.style.width = (Math.abs(group.value) / span * 100) + "%";
      track.append(bar);
      row.title = group.label + " · " + group.count + " 笔";
      row.append(el("span", group.label), track, el("span", format(group.value) + (result.unit === "%" ? "%" : " " + result.unit)));
      chart.append(row);
    }
    container.append(chart);
  };

  const prompts = [
    "分析一下2026年5月各区域的毛利率。",
    "分析一下各区域的毛利率。",
    "按区域对比销售额和毛利率，排查异常并生成报告。",
    "帮研发技术类的新员工申领一台电脑。",
    "D级员工去一类地区出差 3 天，核对住宿上限并准备差旅申请。",
    "公司电脑坏了怎么报修？请查一下办理时限，准备报修工单。",
    "差旅报销期限是多少天？",
    "按部门对比销售额、毛利和订单数，生成一份简报。"
  ];
  const labels = {plan:"任务调度", left:"指标分析", right:"对照分析", review:"交叉复核", human:"人工确认",
    replan:"调整计划", answer:"查询结果", run:"执行中断"};
  const states = {idle:"未开始", running:"执行中", done:"已完成", waiting:"待确认", stopped:"已停止", error:"未完成"};
  const explanations = {
    plan:"根据目标选择智能体，检查权限、依赖和本轮预算。",
    review:"核对各项依据和计算口径，整理建议或申请草稿。",
    replan:"根据已验证的差异，判断是否需要追加核查。",
    human:"核对草稿后可在服务台确认建单。系统不会自动提交。"
  };
  const symbols = {
    plan:"M8 12h8m-4 0V6m-8 9v-3h16v3M9 2h6v5H9zM1 16h6v5H1zm16 0h6v5h-6z",
    left:"M3 3v18h18M8 16v-5m5 5V5m5 11V8",
    right:"M3 17l6-7 5 4 7-9m-6 0h6v6M3 21h18",
    review:"M12 2 3 6v6q0 6 9 10 9-4 9-10V6zM8 12l3 3 5-6",
    human:"M15 20v-2a6 6 0 0 0-12 0v2M13 7a4 4 0 1 1-8 0 4 4 0 1 1 8 0m2 6 2 2 5-6",
    policy:"M4 3h16v18H4zM8 7h8M8 11h8M8 15h5",
    guide:"M4 5h16v16H4zM9 3h6v4H9zm0 11 2 2 5-5",
    service:"M3 13v-2a9 9 0 0 1 18 0v6a4 4 0 0 1-4 4h-5M3 11h4v6H3zm14 0h4v6h-4z",
    risk:"M2 12h5l3-8 4 16 3-8h5",
    cost_check:"M5 3h14v18H5zM8 7h8M9 11h1m4 0h1m-6 4h1m4 0h1",
    order_check:"M3 4h12v6M3 4v16h8M6 8h5M6 12h3M19 15a4 4 0 1 1-8 0 4 4 0 1 1 8 0m-1 3 4 4",
    report:"M5 2h10l5 5v15H5zM14 2v6h6M8 17v-3m4 3v-6m4 6v-4"
  };
  const svg = tag => document.createElementNS("http://www.w3.org/2000/svg",tag);
  function icon(key) {
    const image = svg("svg"), stroke = svg("path");
    image.setAttribute("viewBox", "0 0 24 24");
    image.setAttribute("aria-hidden", "true");
    stroke.setAttribute("d", symbols[key] || symbols.left);
    image.append(stroke);
    return image;
  }
  let pickedEvent = null;
  let run, selected = "plan", pinned = false, controller, file = null, initialized = false;
  let task = null, historical = null, loading = false, recent = [];
  const closed = () => historical || ["cancelled","done","submitting"].includes(task?.state);
  const stateText = event => {
    if (event.reused) return "复用第 " + event.from_version + " 版";
    if (!historical && event.state === "waiting" && task?.state === "needs_input") return "待补充";
    if (!historical && event.state === "waiting" && task?.state === "preview") return "待选择";
    return event.recomputed ? "已重算" : states[event.state];
  };
  const time = ms => ms === 0 ? "<1 ms" : ms < 1000 ? ms + " ms" : (ms / 1000).toFixed(2) + " s";
  const title = key => run?.labels[key] || labels[key] || key;
  const stage = key => run?.nodes[key] || {state:"idle"};
  const graphRun = () => run?.frame || run;
  const nodeState = key => graphRun()?.nodes[key] || {state:"idle"};
  function toggleInspector(expanded) {
    const toggle = $("inspect-toggle");
    toggle.setAttribute("aria-expanded",String(expanded));
    toggle.textContent = expanded ? "收起节点详情" : "查看节点详情";
  }
  $("inspect-toggle").onclick = () => toggleInspector($("inspect-toggle").getAttribute("aria-expanded") !== "true");
  function pick(key, exact = null) {
    toggleInspector(true);
    pickedEvent = exact;
    selected = key;
    pinned = true;
    // 选择节点不重建网络，保留边的传输进度、键盘焦点和时间线滚动位置。
    for (const [name,node] of Object.entries(nodes)) {
      node.setAttribute("aria-pressed", String(name === selected));
    }
    for (const item of $("timeline").querySelectorAll(".timeline-step")) {
      item.setAttribute("aria-pressed",String(item.dataset.node === selected &&
        (!pickedEvent || graphRun().events[item.dataset.index] === pickedEvent)));
    }
    $("map").dataset.focus = selected;
    updatePlanStrip();
    // 查看历史时只高亮被选分支，按传入、传出顺序显示一次。
    if (!controller && !replaySource) {
      for (const path of $("edges").querySelectorAll(".packet")) {
        path.classList.toggle("inbound", path.dataset.to === selected);
        path.classList.toggle("outbound", path.dataset.from === selected);
      }
    }
    inspect();
    if (window.innerWidth < 760) $("inspector").scrollIntoView({block:"nearest"});
  }
  const diagram = window.agentGraph.mount($("map"), $("edges"), key => {
    const node = button("", () => pick(key), "flow-node");
    node.id = "node-" + key;
    node.setAttribute("aria-controls", "inspector");
    return node;
  }, nodeState);
  const {connect, nodes} = diagram;
  const metricKeys = () => run?.graph?.nodes.filter(n => n.agent === "metric").map(n => n.id) ||
    ["left", "right"].filter(key => stage(key).data?.metric);
  const finalSelection = () => run?.nodes.review ? "review" : run?.nodes.answer && run.nodes.replan ? "replan" : run?.nodes.answer ? "left" :
    run?.events.findLast(e => e.state === "running" && e.node !== "run")?.node || "plan";
  function updatePlanStrip() {
    const current = graphRun();
    const graph = current?.graph, usage = current?.usage;
    $("plan-strip").hidden = !graph;
    if (!graph) {
      $("plan-usage").textContent = "";
      return;
    }
    const overview = $("plan-overview"), change = $("plan-change");
    const revisions = window.agentGraph.frames(run.events);
    const versions = $("plan-version");
    versions.hidden = revisions.length < 2 || !!controller || !!replaySource || loading;
    const versionKey = revisions.map(g => g.version + "-" + g.count).join(",");
    if (versions.dataset.versions !== versionKey) {
      versions.dataset.versions = versionKey;
      versions.replaceChildren(...revisions.map((g,i) =>
        new Option((i ? "调整后 " : "调整前 ") + "V" + g.version + " · " + g.count + " 个",g.version)));
    }
    versions.value = graph.version;
    overview.textContent = (graph.source === "DeepSeek" ? "DeepSeek 规划" : graph.source) + (versions.hidden ? " · V" + graph.version : "");
    overview.setAttribute("aria-pressed", String(selected === "plan"));
    const observed = window.agentGraph.observation(current);
    const showDecision = current.nodes.replan || graph.changes.length;
    change.hidden = !showDecision && !observed && !run.frame;
    change.textContent = run.frame ? "仅查看调整前的记录，返回最新计划" : window.agentGraph.decisionText(current);
    change.setAttribute("aria-pressed",String(selected === (showDecision ? "replan" : observed?.node)));
    $("plan-usage").textContent = [graph.count + " 个智能体", usage?.peak ? "峰值并行 " + usage.peak : "",
      usage ? usage.calls + " 次模型调用" : "", usage?.blocked ? "熔断拦截 " + usage.blocked + " 次" : "",
      usage?.limited ? "已限制调用" : ""].filter(Boolean).join(" · ");
  }
  $("plan-overview").onclick = () => pick("plan");
  function showPlan(version) {
    run.frame = window.agentGraph.snapshot(run, version);
    selected = run.frame ? (run.frame.nodes.replan ? "replan" : window.agentGraph.observation(run.frame)?.node || "plan") : "replan";
    pickedEvent = null;
    pinned = false;
    if (task) { renderProgress(); busy(false); }
    renderPath();
    report();
  }
  $("plan-version").onchange = event => showPlan(Number(event.target.value));
  $("plan-change").onclick = () => run.frame ? showPlan(run.graph.version) :
    pick(run.nodes.replan ? "replan" : window.agentGraph.observation(run)?.node || "plan");
  function inspectPlan(panel, event) {
    const graph = selected === "plan" ? graphRun()?.graph : event.graph;
    if (!graph) return;
    const {limits} = graph;
    panel.append(pair("当前计划", graph.source + " · V" + graph.version),
      pair("智能体", graph.count + " / " + limits.nodes + " 个，含调度"),
      pair("依赖深度", graph.depth + " / " + limits.depth + " 层"));
    if (selected === "plan") {
      const usage = graphRun().usage;
      if (usage) panel.append(pair("模型用量", (usage.estimated ? "含估算 " : "") + format(usage.tokens) +
        " / " + format(limits.tokens) + " tokens"));
      panel.append(pair("并发上限", limits.parallel + " 个"),
        pair("超时保护", "单步 " + limits.node_timeout + " 秒，整轮 " + limits.timeout + " 秒"),
        pair("调整次数", graph.changes.length + " / " + limits.replans + " 次"));
    }
    for (const change of selected === "plan" ? graph.changes : []) {
      panel.append(el("p", "V" + change.version + " · " + change.reason, "node-answer"));
    }
  }
  function inspectSignal(panel, signal) {
    const {focus, kind, threshold, flag_count:matched} = signal;
    if (kind === "negative_profit") {
      panel.append(pair(focus.label + "毛利", format(focus.value) + " 元"), pair("核查条件","分组毛利小于零"));
      return;
    }
    const chart = el("div", "", "signal-bars");
    if (nodeState("left").data?.sample) chart.dataset.sample = "模拟订单";
    const low = Math.min(0, focus.value, focus.baseline), high = Math.max(0, focus.value, focus.baseline);
    const range = high - low || 1;
    for (const [label, value] of [[focus.label,focus.value],["其余订单",focus.baseline]]) {
      const line = el("div", "", "signal-line");
      const bar = el("span","", "signal-track"), measure = el("span","", "signal-value");
      measure.style.left = ((Math.min(0,value) - low) / range * 100) + "%";
      measure.style.width = (Math.abs(value) / range * 100) + "%";
      bar.append(measure);
      const amount = el("strong",format(value) + "%");
      if (chart.dataset.sample) amount.setAttribute("aria-label", "模拟数据 " + format(value) + "%");
      line.append(el("span", label),bar,amount);
      chart.append(line);
    }
    const caption = el("p","","signal-delta");
    caption.append(el("strong","相差 " + format(focus.gap) + " 个百分点"), el("span","核查线 " + format(threshold) + " 个百分点"));
    chart.append(caption);
    panel.append(chart);
    if (!matched) panel.append(el("p","与其余订单的加权毛利率相比，差距未达核查线。","node-finding"));
  }
  function inspectMetric(panel, event, spec) {
    inspectSignal(panel,event.observation);
    const data = event.data;
    panel.append(pair("统计口径", data.count + " 笔订单 · 按" + data.group_by + "分组"),
      pair("执行引擎",event.engine),
      pair("耗时",time(event.duration) + (event.tokens ? " · " + format(event.tokens) + " tokens" : "")));
    if (event.notice) panel.append(el("p",event.notice,"notice"));
    if (event.reused || event.recomputed) panel.append(pair(event.reused ? "复用依据" : "变化来源",event.reason));
    const info = el("details","","node-input");
    info.append(el("summary","查看输入、工具和计算口径"),
      el("p",event.input || run.goal),el("p","依赖" + spec.depends_on.map(title).join("、")),
      el("p",event.tool),el("p",data.formula),el("p",event.summary));
    if (event.choice && Object.keys(event.choice).length) info.append(el("p","模型选择 " + Object.values(event.choice).join(" · ")));
    panel.append(info);
    if (!run.frame && !historical && !replaySource && !controller && !loading && task?.state !== "cancelled" &&
        (stage("review").state === "done" || stage("answer").state === "done")) {
      panel.append(button("核对订单明细", () => continueAnalysis(selected), "text-button"));
    }
  }
  function inspectDecision(panel,event) {
    const change = event.outcome === "expanded" ? event.graph.changes.at(-1) : null;
    inspectSignal(panel,event.signal);
    if (change) {
      panel.append(pair("计划变化",change.before + " 个角色 → " + change.after + " 个角色"),
        pair("新增角色",change.added.map(title).join("、")));
    } else {
      panel.append(el("p",event.summary,"node-finding"));
    }
    panel.append(pair("触发节点",title(event.trigger)),
      pair("调度决策",[event.engine,event.choice?.["追加"]].filter(Boolean).join(" · ")),
      pair("耗时",time(event.duration) + (event.tokens ? " · " + format(event.tokens) + " tokens" : "")));
    if (event.notice) panel.append(el("p",event.notice,"notice"));
    const details = el("details","","node-input");
    details.append(el("summary",change ? "核查依据与新增依赖" : "查看核查依据"),el("p",event.signal.summary));
    for (const [from,to] of change?.links || []) details.append(el("p",title(from) + " → " + title(to)));
    panel.append(details);
  }
  function inspect() {
    const event = pickedEvent && graphRun()?.events.includes(pickedEvent) && selected === pickedEvent.node ?
      pickedEvent : nodeState(selected);
    const spec = diagram.lookup(selected);
    const panel = $("inspector");
    panel.dataset.initial = String(!!run?.demo && !pinned && !replaySource);
    const heading = el("div", "", "row spread");
    heading.append(el("h3", title(selected)), el("span", stateText(event), "state-text " + event.state));
    if (panel.dataset.agent !== selected) {
      panel.scrollTop = 0;
      panel.dataset.agent = selected;
    }
    if ((event.signal?.focus || event.observation) && nodeState("left").data?.sample) {
      heading.firstChild.append(el("span","模拟订单","signal-origin"));
    }
    panel.replaceChildren(heading);
    memory.trace?.(panel, event.recall);
    if (!event.recall && event.state === "done" && (historical || task)?.snapshot?.recall) {
      panel.append(pair("事实与经验", "此节点未使用"));
    }
    if (event.checkpoint_verified) panel.append(pair("LangGraph", "已核对上轮检查点"));
    if (selected === "replan" && event.signal?.focus) return inspectDecision(panel,event);
    if (event.observation) return inspectMetric(panel,event,spec);
    if (event.engine) panel.append(pair("执行引擎", event.engine));
    if (spec?.depends_on?.length) panel.append(pair("依赖", spec.depends_on.map(title).join("、")));
    if (event.trigger) panel.append(pair("触发节点", title(event.trigger)));
    if (["plan","replan"].includes(selected)) inspectPlan(panel,event);
    if (event.reused) panel.append(pair("复用依据", event.reason || "已核对上次完成的步骤"));
    else if (event.recomputed && event.reason) panel.append(pair("变化来源",readable(event.reason)));
    if (event.choice && Object.keys(event.choice).length) {
      panel.append(pair("模型选择", Object.values(event.choice).join(" · ")));
    }
    if (event.tool || spec?.tool) panel.append(pair("工具", event.tool || spec.tool));
    if (event.duration != null) panel.append(pair("耗时", time(event.duration) + (event.tokens ? " · " + event.tokens + " tokens" : "")));
    if (event.input) {
      const info = el("details", "", "node-input");
      info.append(el("summary", "查看输入"), el("p", event.input));
      panel.append(info);
    }
    const text = readable((selected === "plan" && graphRun()?.graph ? graphRun().graph.reason : null) ||
      event.summary || explanations[selected] || spec?.tool || "等待前置步骤完成。");
    const simulated = stage("left").data?.sample && !["plan","human","replan"].includes(selected);
    panel.append(el("p", (simulated ? "模拟数据 · " : "") + text, "node-answer"));
    if (event.notice) panel.append(el("p", event.notice, "notice"));
    if (event.data?.lines) for (const line of event.data.lines) panel.append(el("p",line,"node-finding"));
    if (event.data?.candidates) {
      const source = metricKeys().map(key => nodeState(key).data).find(data => data?.metric === event.data.metric_name);
      for (const item of event.data.candidates) {
        panel.append(pair(item.label,format(item.value) + (source?.unit || "") + " · " + item.count + " 笔"));
      }
    }
    if (event.data?.formula) panel.append(el("p", event.data.formula, "hint"));
    if (event.data?.sources?.length) {
      const block = el("div", "");
      office.evidence(block, event.data.sources);
      panel.append(block);
    }
    if (run?.frame || historical || replaySource || controller || loading || task?.state === "cancelled") return;
    if (event.data?.metric && (stage("review").state === "done" || stage("answer").state === "done")) panel.append(button("核对订单明细", () => continueAnalysis(selected), "text-button"));
    if (event.data?.scenario && !event.data.readonly && !task?.snapshot.trial) panel.append(button("打开办理表单", continueGuide, "text-button"));
    if (selected === "human" && event.summary && stage("review").data) panel.append(handoffButton());
  }
  function renderPath() {
    const current = graphRun();
    const tasks = diagram.sync(current);
    const additions = new Set(current?.graph?.changes.flatMap(c => c.added) || []);
    for (const spec of tasks) {
      const key = spec.id, node = nodes[key], event = nodeState(key);
      const glyph = spec.agent === "metric" ? key === "right" ? "right" : "left" : spec.agent;
      node.dataset.role = spec.agent;
      if (event.data?.sample) node.dataset.sample = "模拟订单";
      else delete node.dataset.sample;
      node.dataset.added = String(additions.has(key));
      node.dataset.state = event.state;
      node.dataset.work = event.reused ? "reused" : event.recomputed ? "changed" : "";
      node.setAttribute("aria-pressed", String(key === selected));
      const line = el("div", "", "node-label");
      line.append(icon(glyph), el("strong", title(key)));
      const detail = el("div", "", "node-meta");
      detail.append(el("span", stateText(event)));
      if (event.duration != null && !event.reused) detail.append(el("span", time(event.duration)));
      const info = event.data;
      const metricInfo = info?.metric === "毛利率" ? "按总额计算" :
        info?.metric === "客单价" ? "按订单均摊" : info?.metric === "订单数" ? "按订单号去重" :
        info?.metric ? info.group_by === "合计" ? info.count + " 笔订单" : "按" + info.group_by + "汇总" : "";
      const content = event.observation?.flag_count ? "发现 " + event.observation.flag_count + " 组差异" :
        event.observation ? "未达核查线" :
        info?.metric ? metricInfo :
        event.reused && info?.sources?.length ? "已核对制度版本" :
        key === "plan" ? (run?.route || (run ? "分析目标" : "等待任务")) :
        key === "risk" && info?.verified_count ? "已核对 " + info.verified_count + " 笔" :
        key === "risk" && info ? info.flag_count + " 组差异" :
        key === "cost_check" && info ? "复算 " + info.count + " 笔" :
        key === "order_check" && info ? "亏损 " + info.losses + " 笔" :
        additions.has(key) ? "追加核查" :
        key === "report" ? metricKeys().length + " 项指标" :
        key === "review" ? "核对分支结果" :
        key === "human" ? event.ticket || (historical ? "只读记录" : task?.state === "needs_input" ?
          "请补充条件" : task?.snapshot.trial ? "确认是否采用" : "确认后建单") :
        info?.title || info?.department || "";
      node.title = [title(key), content, stateText(event), event.duration != null ? time(event.duration) : ""].filter(Boolean).join(" · ");
      node.replaceChildren(line);
      if (content && event.state !== "idle") {
        const value = el("span",content,"node-content");
        if (info?.sample) value.setAttribute("aria-label","模拟数据 " + format(info.total) + info.unit);
        node.append(value);
      }
      node.append(detail);
    }
    updatePlanStrip();
    $("map").setAttribute("aria-label",(stage("left").data?.sample ? "模拟数据 · " : "") + "执行路径，选择节点查看详情");
    const tokens = current?.usage?.tokens ?? current?.events.reduce((n,e) => n + (e.tokens || 0), 0);
    $("run-meta").textContent = run ? [run.demo ? "示例回放" : run.route, run.file ? "导入订单" : run.source,
      time(current.elapsed), tokens ? (current.usage?.estimated ? "约 " : "") + format(tokens)+" tokens" : ""].filter(Boolean).join(" · ") : "选择节点查看职责";
    $("replay").hidden = !replaySource && (!(current?.nodes.human || current?.nodes.answer) || controller || loading);
    $("replay").textContent = replaySource ? "结束回放" : "回放过程";
    $("map").dataset.active = String(Boolean(controller || replaySource));
    $("map").dataset.focus = selected;
    $("timeline").replaceChildren();
    if (current?.elapsed) {
      const waterfall = el("div", "", "waterfall");
      for (const e of current.events.filter(step => step.duration != null)) {
        const bar = el("span", "", "bar");
        bar.style.left = (e.elapsed - e.duration) / current.elapsed * 100 + "%";
        bar.style.width = Math.max(.4, e.duration / current.elapsed * 100) + "%";
        const row = button("", () => pick(e.node, e.node === "replan" ? e : null), "span-row");
        const track = el("span", "", "track");
        track.append(bar);
        row.append(el("span",title(e.node)),track,el("span",time(e.duration)));
        waterfall.append(row);
      }
      $("timeline").append(waterfall);
    }
    for (const [index, step] of (current?.events || []).entries()) {
      const b = button("", () => pick(step.node, step.node === "replan" ? step : null), "timeline-step");
      b.dataset.node = step.node;
      b.dataset.index = index;
      b.setAttribute("aria-pressed", String(selected === step.node && (!pickedEvent || pickedEvent === step)));
      b.append(el("time", step.node === "human" && step.ticket ? "人工提交" : time(step.elapsed)),
        el("strong",title(step.node)), el("span",stateText(step)), el("span", step.node === "replan" ? step.summary || "检查追加条件" : step.tool || step.summary || "接收任务"));
      $("timeline").append(b);
    }
    if (!current?.events.length) $("timeline").append(el("p","开始协作后，时间线会显示实际工具调用。","hint"));
    inspect();
    connect();
  }
  function view(mode) {
    $("flow-panel").dataset.view = mode;
    $("map").hidden = mode !== "map";
    $("timeline").hidden = mode !== "log";
    $("agent-evaluation").hidden = mode !== "eval";
    for (const key of ["map","log","eval"]) $(key + "-tab").setAttribute("aria-pressed",String(key === mode));
    if (mode === "eval") window.agentEvaluation.open();
    else connect();
  }
  $("map-tab").onclick = () => view("map");
  $("log-tab").onclick = () => view("log");
  $("eval-tab").onclick = () => view("eval");
  function showExecution() {
    if ($("flow-panel").dataset.view === "eval") view("map");
  }

  async function continueAnalysis(key) {
    const data = stage(key).data;
    const source = file;
    if (!data.sample && !source) {
      showStatus($("run-status"), "请在任务输入区重新选择原 CSV，再核对明细。",true);
      $("attach").focus();
      return;
    }
    try {
      const rows = data.rows || stage("left").data.rows;
      const restored = rows ? {...data,rows} : await memory.restoreAnalysis(data.context,source);
      if (stage(key).data !== data) return;
      go("analytics");
      office.showAnalysis({...restored,order:task?.snapshot.overrides?.analysis || task?.snapshot.preferences?.analysis},source,
        task?.state === "ready" ? {taskId:task.id,version:task.version} : null);
    } catch (error) {
      showStatus($("run-status"),error.message,true);
      $("run-status").scrollIntoView({block:"nearest"});
    }
  }
  function continueGuide() {
    const data = stage("right").data;
    go("guides");
    office.showGuide(data.scenario, data.values, task?.state === "ready" ? {taskId:task.id,version:task.version} : null);
  }
  office.draft = (draft, origin = null) => {
    go("desk");
    office.fillDraft(draft, origin);
    $("desk-editor").scrollIntoView({block:"nearest"});
  };
  office.openTicket = id => { go("desk"); office.findTicket(id); };
  office.viewSource = ref => {
    go(ref?.taskId ? "agents" : "audit");
    if (ref?.taskId) openTask(ref.taskId);
  };
  window.addEventListener("office:ticket", ({detail}) => {
    if (!historical && task && (detail.origin?.taskId === task.id || detail.id === task.ticket)) openTask(task.id, true);
  });
  function handoffButton() {
    const result = stage("review").data;
    if (task?.ticket) return button("查看工单 " + task.ticket, () => office.openTicket(task.ticket));
    if (result.missing?.length) return button("补充办理条件", () => $("goal").focus(), "secondary");
    if (result.trial) return button("查看试算对比", () => $("task-next").scrollIntoView({block:"center"}));
    return button(task?.submission ? "核对原稿并重试" : "核对工单草稿", () => office.draft(
      task?.submission || result.draft, task ? {taskId:task.id,version:task.version,locked:!!task.submission} : null), "primary");
  }
  function report() {
    const section = $("deliverable");
    const result = stage("review").data || stage("answer").data;
    section.hidden = !!run?.frame || !result || (!stage("human").summary && !result.readonly) || !!replaySource || !!controller || loading || task?.state === "cancelled";
    section.replaceChildren();
    if (section.hidden) return;
    const a = stage("left").data || {}, b = stage("right").data || {};
    const heading = el("div", "", "row spread");
    const risk = stage("risk");
    const point = risk.data?.focus;
    const brief = point && risk.data.kind === "margin_gap" ?
      point.label + "毛利率为 " + format(point.value) + "%，比其余订单低 " + format(point.gap) + " 个百分点。" :
      point && risk.data.kind === "negative_profit" ?
      point.label + "毛利为 " + format(point.value) + " 元，已核对差异组订单。" :
      risk.data?.flag_count && result.summary.includes(risk.summary) ?
      "已核对 " + a.count + " 笔订单，" + risk.data.flag_count + " 个分组的" + risk.data.metric_name +
        (risk.data.high ? "高于" : "低于") + "基准。优先核对" + risk.data.candidates[0].label + "。" : readable(result.summary);
    const reportTitle = el("h2", b.steps && task && !result.readonly ? (result.trial ? "试算结果与制度依据" : b.title + "办理指引") : brief);
    if (a.sample) {
      section.dataset.sample = "模拟数据";
      reportTitle.prepend(el("span", "模拟数据", "sample-origin"));
      reportTitle.setAttribute("aria-label","模拟数据 " + brief);
    } else delete section.dataset.sample;
    heading.append(reportTitle);
    if (historical) heading.append(el("span","历史版本，仅供查阅","hint"));
    else if (!result.readonly) heading.append(handoffButton());
    else heading.append(el("span", "只读查询", "hint"));
    section.append(heading);
    if (result.action) section.append(el("p", result.trial ? "仅供对比。请先选择采用或保留原方案，才可核对正式草稿。" :
      [result.action,stage("human").summary].join(" · "), "hint"));
    if (a.metric) {
      const charts = el("div","","comparisons");
      if (a.sample) charts.setAttribute("aria-label", "模拟数据");
      for (const key of metricKeys()) {
        const data = stage(key).data;
        if (!data) continue;
        const box = el("div","","stack"), header = el("div","","row spread");
        const chartTitle = el("h3", (a.sample ? "模拟订单 · " : "") + data.metric + " · " + format(data.total) + data.unit);
        if (a.sample) chartTitle.dataset.sample = "模拟订单";
        header.append(chartTitle);
        if (!historical) header.append(button("查看明细", () => continueAnalysis(key), "text-button"));
        const chart = el("div","");
        office.chart(chart,data);
        box.append(header,chart,el("span", [data.formula,...data.filters].join(" · "),"hint"));
        charts.append(box);
      }
      section.append(charts);
      const lines = stage("report").data?.lines;
      const checks = run?.graph?.nodes.filter(n => ["risk","cost_check","order_check"].includes(n.agent)) || [];
      if (lines || checks.length) {
        const findings = el("div","","analysis-report");
        const header = el("div","","row spread");
        header.append(el("h3",lines ? "经营分析报告" : "核查结果"));
        const text = lines || checks.map(n => stage(n.id).summary);
        if (lines) header.append(button("下载报告", () => {
          const url = URL.createObjectURL(new Blob([(a.sample ? "模拟订单 · " : "") + run.goal + "\n\n" + text.join("\n") + "\n"], {type:"text/plain;charset=utf-8"}));
          const link = el("a","");
          link.href = url;
          link.download = "经营分析报告.txt";
          link.click();
          setTimeout(() => URL.revokeObjectURL(url),1000);
        }, "text-button"));
        findings.append(header);
        for (const line of text) findings.append(el("p",line));
        section.append(findings);
      }
    } else {
      if (b.steps && !result.readonly) {
        const blocks = {"所需材料":b.materials,"办理步骤":b.steps};
        if (b.approval) blocks["审批路径"] = b.approval;
        if (b.draft && !result.trial) blocks["申请草稿"] = [b.draft];
        const details = el("div","","guide-blocks");
        const focus = blocks[b.focus] ? b.focus : "办理步骤";
        for (const name of [focus, ...Object.keys(blocks).filter(k=>k !== focus)]) {
          const block = el("details","");
          block.open = name === focus && (task?.snapshot.overrides?.length || task?.snapshot.preferences?.length) !== "short";
          block.append(el("summary",name));
          for (const text of blocks[name]) block.append(el("p", text));
          details.append(block);
        }
        section.append(details);
        if (!historical && !result.trial && !closed()) section.append(button("在办事助手中查看",continueGuide));
      }
      const evidence = el("div","");
      office.evidence(evidence,b.sources || a.sources);
      if (evidence.childElementCount) section.append(evidence);
    }
  }

  function setFile(value) {
    file = value;
    $("task-file").value = "";
    $("attach").querySelector("span").textContent = file?.name || "导入订单 CSV";
    $("detach").hidden = !file;
  }
  function rememberTask(id) {
    if (currentPage === "agents") {
      const detail = $("task-trace").hidden ? "" : $("task-rounds").open ? "/rounds" : "/trace";
      history.replaceState(null,"",id ? "#agents/" + id + detail : "#agents");
    }
    try {
      sessionStorage.setItem("office-active-task",id || "");
      if (id) localStorage.setItem("office-active-task",id);
      else localStorage.removeItem("office-active-task");
    } catch {}
  }
  function savedTask() {
    if (linkedTask()) return linkedTask();
    try { return sessionStorage.getItem("office-active-task") ?? localStorage.getItem("office-active-task"); }
    catch { return ""; }
  }
  function refreshHistory() {
    const select = $("run-history");
    select.replaceChildren(new Option("任务记录", ""));
    for (const t of recent) {
      const summary = (t.id === task?.id ? "当前 · " : "") + (t.route || "任务") + " · " + phases[t.state] + " · " + t.title;
      select.add(new Option(summary, t.id));
    }
    select.value = "";
    select.disabled = !recent.length || loading || !!replaySource;
  }
  async function listTasks() {
    try {
      recent = await requestJSON(tasksPath,{cache:"no-store"});
      refreshHistory();
    } catch { showStatus($("run-status"),"无法读取任务记录，请检查连接后刷新。",true); }
  }
  function busy(flag) {
    const preview = !!task && !!(run?.frame || replaySource);
    const readOnly = !!closed() || preview;
    $("eval-tab").disabled = flag;
    for (const node of document.querySelectorAll("#goal, #presets button, #engine, #attach, #detach, #task-actions button, #task-turns button")) node.disabled = flag;
    $("new-task").disabled = loading || !!replaySource;
    $("goal").hidden = readOnly;
    $("goal").required = !readOnly;
    $("start-task").hidden = readOnly || flag;
    $("start-task").querySelector("span").textContent = task ? "继续协作" : "开始协作";
    $("engine").hidden = readOnly;
    $("task-toolbar").hidden = preview || (readOnly && !task?.snapshot.custom);
    $("stop-task").hidden = !controller || task?.state !== "running";
    $("refresh-task").disabled = flag;
    $("delete-task").disabled = flag || ["running","submitting"].includes(task?.state);
    $("cancel-task").disabled = loading || !!replaySource;
    $("presets").hidden = !!task;
    $("api-note").hidden = readOnly;
    $("agents").classList.toggle("active-task",!!task);
    $("agents").classList.toggle("trial-task",task?.state === "preview");
    const filesAllowed = !task || (!historical && (task.snapshot.custom || !task.route));
    $("attach").hidden = !filesAllowed;
    $("detach").hidden = !file || !filesAllowed;
    refreshHistory();
  }
  function detachStream() {
    controller?.abort();
    controller = null;
  }
  function hideTrace() {
    $("task-trace").hidden = true;
    $("task-details").setAttribute("aria-expanded","false");
    $("task-rounds").open = false;
  }
  $("task-details").onclick = () => {
    $("task-trace").hidden = !$("task-trace").hidden;
    $("task-details").setAttribute("aria-expanded",String(!$("task-trace").hidden));
    if (task) rememberTask(task.id);
  };
  $("task-rounds").ontoggle = () => { if (task && !$("task-trace").hidden) rememberTask(task.id); };
  function choosePrompt(value, keepFile = false, remember = true) {
    showExecution();
    clearQuestion();
    detachStream();
    run = task = historical = null;
    toggleInspector(false);
    if (remember) rememberTask(null);
    $("task-current").hidden = true;
    $("intent-detail").open = false;
    memory.clear("task");
    hideTrace();
    pinned = false;
    pickedEvent = null;
    selected = "plan";
    $("goal").value = value;
    presets.forEach((node,i) => node.classList.toggle("current-example", prompts[i] === value));
    $("goal").placeholder = "描述要解决的问题，例如，比较各区域销售额和毛利率";
    if (!keepFile) setFile(null);
    showStatus($("run-status"),"");
    busy(false);
    renderPath();
    report();
  }
  function receive(event, draw = true) {
    run.elapsed = Math.max(run.elapsed,event.elapsed || 0);
    if (event.usage) run.usage = event.usage;
    if (event.node === "run") {
      run.error = event.summary;
      for (const key of event.stopped || []) {
        if (run.nodes[key]) Object.assign(run.nodes[key], {state:"error",summary:event.summary});
      }
    }
    if (event.graph) {
      run.graph = event.graph;
      for (const spec of event.graph.nodes) run.labels[spec.id] = spec.name;
    }
    if (!Object.hasOwn(run.labels,event.node)) return;
    if (event.roles) {
      if (!event.graph) [run.labels.left,run.labels.right] = event.roles;
      run.route = event.route;
      run.source = event.route === "经营分析" ? (task?.snapshot.custom ? "导入订单" : "模拟订单") : "模拟制度";
    }
    if (event.state === "done" && !event.reused && event.version > 1 && (event.agent && event.node !== "plan" || ["left","right","review"].includes(event.node))) {
      event = {...event,recomputed:true};
    }
    run.events.push(event);
    run.nodes[event.node] = window.agentGraph.mergeEvent(run.nodes[event.node],event);
    if (!pinned && !["human","answer","run"].includes(event.node)) selected = event.node;
    if (draw) renderPath();
  }
  function describeChange(snap) {
    return Object.entries(snap.changes || {}).filter(([, change]) => change.before && change.after)
      .map(([key, {before,after}]) => {
        const unit = {amount:" 元",days:" 天"}[key] || "";
        const show = value => unit ? format(Number(value)) + unit : value;
        return (snap.labels[key] || key).replace(/（.+?）/,"") + "从 " + show(before) + " 改为 " + show(after);
      }).join("，");
  }
  function clearQuestion() {
    $("intent-question").hidden = true;
    $("intent-question").replaceChildren();
  }
  $("goal").addEventListener("input", clearQuestion);

  function askIntent(question) {
    const panel = $("intent-question");
    const actions = el("div", "", "row");
    panel.replaceChildren(el("strong", question.question));
    if (question.suggestion) panel.append(el("p", question.engine + " 建议优先核对「" + question.suggestion + "」。"));
    if (question.notice) panel.append(el("p", question.notice));
    if (question.options.length) panel.append(el("p", "选择后可继续编辑，确认发送才会执行。"));
    for (const option of question.options) {
      actions.append(button(option.label, () => {
        if (question.new_task) choosePrompt(option.text);
        else {
          $("goal").value = option.text;
          clearQuestion();
        }
        $("goal").focus();
      }));
    }
    const page = question.page;
    if (page === "audit" || page === "knowledge") {
      actions.append(button(page === "audit" ? "打开智能审单" : "打开知识问答", () => go(page)));
    } else if (page === "history" && !$("run-history").disabled) {
      actions.append(button("查看任务记录", () => $("run-history").focus()));
    } else if (page === "control" && task) {
      actions.append(button("查看任务操作", () => {
        if ($("task-trace").hidden) $("task-details").click();
        $("cancel-task").focus();
      }));
    }
    actions.append(button(question.new_task ? "继续原任务" : "重新描述", () => {
      clearQuestion();
      $("goal").focus();
      $("goal").select();
    }, "text-button"));
    panel.append(actions);
    panel.hidden = false;
    panel.focus();
  }

  function renderIntent(snap) {
    const detail = $("intent-detail");
    const info = snap.intent;
    detail.hidden = !info;
    if (!info) return;
    detail.querySelector("summary").textContent = ["意图解析", info.domain, info.action, ...info.secondary].join(" · ");
    const facts = $("intent-facts");
    facts.replaceChildren(pair(info.dialogue, info.basis + (info.excluded ? "，已排除被否定的操作" : "")));
    for (const slot of info.slots) {
      facts.append(pair(slot.label, slot.value + (slot.turn ? "（第 " + slot.turn + " 轮）" : "")));
    }
    if (info.missing.length) facts.append(pair("待补充", info.missing.join("、")));
    if (snap.plan) {
      facts.append(pair("执行计划", snap.plan.nodes.map(n => n.name).join("、")));
      facts.append(pair("计划来源", snap.plan.source + (snap.plan.reason ? " · " + snap.plan.reason : "")));
    }
  }

  function renderProgress() {
    if (!task) return;
    const current = historical || task;
    const snap = current.snapshot;
    const frame = run?.frame;
    const preview = !!(frame || replaySource);
    $("task-details").hidden = $("refresh-task").hidden = preview;
    renderIntent(preview ? {...snap, plan:frame?.graph} : snap);
    const state = historical ? historical.status : task.state;
    const result = stage("review").data;
    const changes = describeChange(snap);
    const next = $("task-next");
    $("task-current").hidden = false;
    $("task-phase").textContent = historical ? "历史只读" : phases[state];
    $("task-phase").dataset.state = state;
    $("task-name").textContent = snap.route || "正在分派";
    $("task-version").textContent = "第 " + snap.turn + " 轮 · 版本 " + current.version;
    const actions = $("task-actions");
    actions.replaceChildren();
    next.replaceChildren();
    const line = (text, style = "") => { if (text) next.append(el("p",text, style)); };
    if (preview) {
      hideTrace();
      $("task-phase").textContent = frame ? "计划 V" + frame.graph.version + " · 只读" : "过程回放";
      $("task-phase").dataset.state = "preview";
      const origin = frame?.nodes.left?.data?.sample ? "模拟订单 · " : "";
      line(frame ? origin + readable(window.agentGraph.frameSummary(frame)) : "正在回放本轮执行记录，不会调用模型。");
      if (frame) actions.append(button("返回最新计划", () => showPlan(run.graph.version), "secondary"));
      return;
    }
    if (historical) {
      line("第 " + historical.version + " 版 · " + historical.message);
      actions.append(button("返回最新版本", () => openTask(task.id), "secondary"));
    } else if (state === "running") {
      line("协作中，离开页面也会继续执行。");
    } else if (["paused","interrupted","failed"].includes(state)) {
      line(run.error || "已保存当前进度。继续时会重新核对文件与制度。");
      actions.append(button("从检查点继续", () => execute("resume"), "secondary"));
    } else if (state === "cancelled") {
      line("此任务已取消，仍可回看执行记录。");
    } else if (state === "done") {
      line([task.ticket,task.ticket_status].filter(Boolean).join(" · "));
      actions.append(handoffButton());
    } else if (state === "submitting") {
      line("提交结果待核对。请先刷新进度，必要时使用原稿重试。");
      actions.append(handoffButton());
    } else if (state === "needs_input") {
      const has = Object.values(snap.trial || snap.fields).join("、");
      line((has ? "已记下" + has + "。" : "") + (snap.conflicts?.length ? "有多个值，请明确" : "请补充") + snap.missing.join("、") + "。");
      if (snap.trial) actions.append(button("保留原方案", () => execute("discard")));
    } else if (state === "preview") {
      line("原方案 · " + readable(snap.base_summary || "尚未补齐条件"),"hint");
      line("试算 · " + readable(result.summary), "trial-result");
      actions.append(button("保留原方案", () => execute("discard")),button("采用试算", () => execute("apply"),"primary"));
    } else if (state === "answered") {
      const answered = stage("risk").data?.verified_count ?
        stage("left").summary + stage("risk").summary : stage("answer").summary;
      line((stage("left").data?.sample ? "模拟订单 · " : "") + readable(answered));
    } else if (state === "ready") {
      if (changes) line("已更新 · " + changes, "change-note");
      line(readable(result.summary));
      actions.append(button("核对草稿", () => office.draft(result.draft,{taskId:task.id,version:task.version})));
    }
    if (snap.custom && !file && !historical && !["running","cancelled"].includes(state)) {
      line("只保留了筛选条件与汇总。继续分析或核对明细，请重新导入原 CSV。","hint");
    }
    $("goal").placeholder = state === "needs_input" ? "直接回复" + snap.missing.join("、") + "，不用重复其他条件" :
      snap.trial ? "试算不会提交。输入“就按这个办”可采用，或继续试算" :
      Number(snap.fields.amount) > 10000 ? "补充或修改条件，例如“如果降到 10,000 元呢？”" : "继续补充条件，或告诉我你以后希望怎样收到答复";
    $("cancel-task").hidden = !!closed();
    $("delete-task").hidden = !!historical;
    $("task-inputs").replaceChildren(memory.fields(snap));
    memory.trace?.($("task-inputs"), snap.recall);
    if (["ready", "answered", "done", "success"].includes(state) && !snap.trial && !snap.missing?.length) {
      memory.fromTask?.($("task-inputs"), task.id, historical?.id || task.run_id);
    }
    $("task-turns").replaceChildren();
    for (const turn of task.runs || []) {
      const row = el("li","","task-turn");
      const title = el("span","第 " + turn.version + " 版","hint");
      const summary = el("div","");
      summary.append(el("p",turn.message));
      const prefix = turn.operation === "preview" ? "试算 · " : "";
      summary.append(el("p",prefix + readable(turn.summary || phases[turn.status] || "等待执行"),"hint"));
      const same = turn.id === (historical?.id || task.run_id);
      row.append(title,summary, same ? el("span","当前查看","hint") :
        button("查看此版", () => turn.id === task.run_id ? openTask(task.id) : showVersion(turn.id),"text-button"));
      $("task-turns").append(row);
    }
  }
  function showSnapshot(next, version = null) {
    showExecution();
    clearQuestion();
    historical = version;
    task = next;
    const data = version || next;
    const snap = data.snapshot;
    run = {goal:snap.goal, file, events:[], nodes:{}, labels:{...labels}, elapsed:0, route:snap.route};
    for (const e of data.events || []) receive(e,false);
    if (task.ticket && !version) receive({node:"human",state:"done",summary:"已创建 " + task.ticket + " · " + task.ticket_status,ticket:task.ticket},false);
    if ((version?.status || task.state) !== "running") {
      for (const event of Object.values(run.nodes)) if (event.state === "running") {
        event.state = run.error ? "error" : "stopped";
        event.summary = run.error || "已停止在此步骤。";
      }
    }
    if (!pinned || !Object.hasOwn(run.labels, selected)) selected = finalSelection();
    renderProgress();
    busy(loading || !!controller);
    renderPath();
    report();
  }
  async function showVersion(id) {
    if (controller || loading || replaySource || !task) return;
    loading = true;
    busy(true);
    try {
      const old = await requestJSON(tasksPath + "/" + task.id + "/runs/" + id);
      pinned = false;
      showSnapshot(task,old);
      $("task-current").scrollIntoView({block:"nearest"});
    } catch (error) { showStatus($("run-status"),error.message,true); }
    finally { loading = false; busy(false); renderPath(); report(); }
  }
  function setEngine(data) {
    $("engine").value = data.snapshot.use_model && !$("engine").options[0].disabled ? "model" : "rules";
    privacy();
  }
  async function openTask(id, keepText = false) {
    if (loading || replaySource) return;
    detachStream();
    loading = true;
    busy(true);
    showStatus($("run-status"),"");
    let loaded = null;
    try {
      loaded = await requestJSON(tasksPath + "/" + id,{cache:"no-store"});
      if (id !== task?.id) {
        hideTrace();
        setFile(null);
        memory.clear("task");
      }
      if (id === linkedTask()) linkedDetails();
      rememberTask(id);
      if (!keepText) $("goal").value = "";
      pinned = false;
      setEngine(loaded);
      showSnapshot(loaded);
    } catch (error) {
      if (error.status === 404) { choosePrompt(""); listTasks(); }
      showStatus($("run-status"),error.message,true);
    } finally {
      loading = false;
      busy(false);
      renderPath();
      report();
    }
    if (loaded) follow(loaded);
  }
  function finishTask(latest) {
    showSnapshot(latest);
    memory.propose("task",latest.candidates);
    listTasks();
    if (latest.events?.some(e => e.notice)) showStatus($("run-status"),"部分决策由规则校正或接管，选择对应节点可查看原因。");
  }
  // 恢复连接只读取已经提交的事件。网络异常不会自动重发任务或重试模型请求。
  async function follow(started) {
    if (started.state !== "running") return finishTask(started);
    const connection = controller = new AbortController();
    let seq = started.events?.at(-1)?.seq || 0;
    const path = tasksPath + "/" + started.id;
    busy(true);
    renderPath();
    report();
    for (let retry = 0; retry < 3 && controller === connection; retry++) {
      try {
        const url = path + "/runs/" + started.run_id + "/events?after=" + seq;
        const res = await fetch(url,{signal:connection.signal, cache:"no-store"});
        if (!res.ok) throw new Error("暂时无法读取执行进度。");
        await office.consume(res, event => {
          if (connection !== controller || event.run !== started.run_id || event.seq <= seq) return;
          if (event.seq !== seq + 1) throw new Error("等待补齐进度。");
          receive(event);
          seq = event.seq;
        });
        const latest = await requestJSON(path,{cache:"no-store"});
        if (connection !== controller) return;
        if (latest.state === "running" && latest.run_id === started.run_id) throw new Error("等待后续进度。");
        controller = null;
        showStatus($("run-status"),"");
        if (latest.state === "running") { showSnapshot(latest); return follow(latest); }
        return finishTask(latest);
      } catch {
        if (connection !== controller) return;
        if (retry < 2) {
          showStatus($("run-status"),"连接中断，正在从第 " + seq + " 个事件后继续读取…");
          await new Promise(resolve => setTimeout(resolve, 600 * (retry + 1)));
        }
      }
    }
    if (connection !== controller) return;
    controller = null;
    busy(false);
    renderPath();
    showStatus($("run-status"),"连接中断，任务可能仍在执行。请刷新进度，无需重新发送。",true);
  }
  office.consume = async (response, onEvent) => {
    const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
    let pending = "";
    while (true) {
      const {value,done} = await reader.read();
      if (done) break;
      const lines = (pending+value).split("\n");
      pending = lines.pop();
      for (const line of lines) if (line.trim()) onEvent(JSON.parse(line));
    }
    if (pending.trim()) onEvent(JSON.parse(pending));
  };
  async function execute(operation = "message") {
    if (loading || controller || replaySource || closed() || (task && run?.frame)) return;
    const goal = operation === "message" ? $("goal").value.trim() : "";
    if (!goal && operation === "message") return showStatus($("run-status"),"请先描述要协作完成的任务。",true);
    showExecution();
    clearQuestion();
    const body = new FormData();
    body.append("goal",goal);
    body.append("operation",operation);
    body.append("use_model",String($("engine").value === "model"));
    if (file) body.append("file",file);
    if (task) {
      body.append("task_id",task.id);
      body.append("version",String(task.version));
    }
    loading = true;
    busy(true);
    showStatus($("run-status"),"正在提交本轮内容…");
    report();
    let started;
    try {
      const response = await requestJSON(tasksPath,{method:"POST",body});
      showStatus($("run-status"),"");
      if (operation === "message") $("goal").value = "";
      if (response.only_preferences) {
        await memory.propose("task",response.candidates);
        showStatus($("run-status"),response.notice || (response.candidates.length ?
          "请逐条确认记忆，任务条件保持不变。" : "没有新的偏好。可在记忆管理中查看已保存的设置。"));
        return;
      }
      started = response;
      rememberTask(started.id);
      pinned = false;
      selected = "plan";
      memory.clear("task");
      showSnapshot(started);
      listTasks();
    } catch (error) {
      if (error.clarification) {
        showStatus($("run-status"), "");
        askIntent(error.clarification);
        return;
      }
      let message = error.message;
      if (task && error.status === 409) {
        const other = await requestJSON(tasksPath + "/" + task.id).catch(() => null);
        if (other && (other.version !== task.version || other.state !== task.state)) {
          const change = describeChange(other.snapshot) || phases[other.state];
          message = "另一个窗口已更新至版本 " + other.version + "（" + change + "）。输入已保留，请刷新进度再确认。";
        }
      }
      showStatus($("run-status"),message,true);
    } finally {
      loading = false;
      if (!started) { busy(false); renderPath(); report(); }
    }
    if (started) follow(started);
  }
  async function control(action) {
    if (loading || !task || historical || replaySource) return;
    if (action === "cancel" && !confirm("取消这项任务？已执行的步骤仍可查看，取消后无法续办。")) return;
    if (action === "remove" && !confirm("删除此任务和所有执行记录？已建工单和已确认的偏好仍保留。")) return;
    const {id,version} = task;
    const path = tasksPath + "/" + id;
    let failure = "";
    loading = true;
    detachStream();
    busy(true);
    try {
      if (action === "remove") {
        await requestJSON(path + "?version=" + version,{method:"DELETE"});
        choosePrompt("");
        listTasks();
      } else {
        await requestJSON(path + "/control",{
          method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({version,action})
        });
      }
    } catch (error) {
      failure = error.message;
    } finally { loading = false; busy(false); }
    if (task) await openTask(id,true);
    if (failure) showStatus($("run-status"),failure,true);
  }
  function finishReplay() {
    clearTimeout(replayTimer);
    run = replaySource;
    replaySource = null;
    selected = finalSelection();
    pinned = false;
    renderProgress();
    busy(false);
    renderPath();
    report();
  }
  $("replay").onclick = () => {
    if (replaySource) return finishReplay();
    replaySource = run;
    toggleInspector(false);
    run = {...replaySource, events:[], labels:{...labels}, graph:null, usage:null, nodes:{}, elapsed:0};
    pickedEvent = null;
    renderProgress();
    busy(true);
    report();
    pinned = false;
    let i = 0;
    function next() {
      const step = replaySource.events[i++];
      receive(step);
      const upcoming = replaySource.events[i];
      if (!upcoming) return finishReplay();
      replayTimer = setTimeout(next, Math.min(2500,Math.max(450, (upcoming.elapsed || 0) - step.elapsed)));
    }
    next();
  };
  $("task").onsubmit = e => { e.preventDefault(); execute(); };
  $("stop-task").onclick = () => control("pause");
  $("cancel-task").onclick = () => control("cancel");
  $("delete-task").onclick = () => control("remove");
  $("refresh-task").onclick = () => openTask(task.id,true);
  $("attach").onclick = () => $("task-file").click();
  $("detach").onclick = () => { setFile(null); if (task) renderProgress(); };
  $("task-file").onchange = e => {
    const source = e.target.files[0];
    if (!source) return;
    setFile(source);
    if (!task) choosePrompt($("goal").value || prompts[0],true);
    else renderProgress();
  };
  $("run-history").onchange = event => {
    if (event.target.value) openTask(event.target.value);
  };
  $("new-task").onclick = () => { choosePrompt(""); $("goal").focus(); };
  $("goal").oninput = () => { if (run?.demo) choosePrompt($("goal").value,true); };
  const presets = [...document.querySelectorAll("#presets button")];
  async function loadExample(node) {
    const name = node.dataset.replay;
    if (!name) return;
    const matches = () => !controller && !loading && !run && !task && !file && $("goal").value === prompts[presets.indexOf(node)];
    try {
      const events = await requestJSON("/static/" + name + ".json",{cache:"no-cache"});
      if (!matches() || events[0].input !== $("goal").value) return;
      run = {goal:events[0].input, file:null, events:[], nodes:{}, labels:{...labels}, elapsed:0, demo:true};
      for (const event of events) receive(event,false);
      selected = run.graph?.changes.length ? "replan" : finalSelection();
      renderPath();
      report();
    } catch {
      if (matches()) showStatus($("run-status"),"未能加载示例，可直接输入任务。",true);
    }
  }
  presets.forEach((node,i) => {
    node.onclick = () => {
      choosePrompt(prompts[i]);
      view("map");
      loadExample(node);
      if (!node.dataset.replay) $("goal").focus();
    };
  });
  $("goal").onkeydown = e => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {e.preventDefault();execute();}
  };
  const answerNode = $("answer");
  new MutationObserver(() => {
    $("query-handoff").hidden = $( "answer-state").dataset.state !== "success" && $("answer-state").dataset.state !== "refusal";
  }).observe(answerNode, {childList:true});
  $("query-handoff").onclick = () => office.draft({title:"知识问答后续咨询", department:"综合服务台",
    description: [answerNode.dataset.question,answerNode.textContent].filter(Boolean).join("\n").slice(0,3900)});
  function privacy() {
    $("api-note").textContent = $("engine").value === "model"
      ? "开始后，任务文本及相关制度摘要会发给 DeepSeek，订单明细留在本机。"
      : "规则模式使用本机工具，可按结果追加核查，不调用模型。";
  }
  $("engine").onchange = privacy;
  async function init() {
    if (initialized || currentPage !== "agents") return;
    initialized = true;
    const restore = savedTask();
    choosePrompt(prompts[0],false,false);
    const history = listTasks();
    try {
      const status = await requestJSON("/business/agent-model");
      $("engine").options[0].textContent = status.model;
      if (!status.available) {
        $("engine").options[0].disabled = true;
        $("engine").value = "rules";
        $("engine-note").textContent = "启动时未配置 DEEPSEEK_API_KEY，可使用示例回放和规则模式。";
      }
    } catch { $("engine").value = "rules"; }
    privacy();
    await history;
    if (restore && !loading && !task && savedTask() === restore && $("goal").value === prompts[0]) {
      await openTask(restore);
      return;
    }
    // 浏览内置轨迹、切换示例、查看对照实验都不调用云端模型。
    if (!run && $("goal").value === prompts[0]) await loadExample(presets[0]);
  }
  window.addEventListener("office:show",() => {
    if (!initialized) init();
    else if (currentPage === "agents") listTasks();
  });
  window.addEventListener("online",() => {
    if (task?.state === "running" && !controller && !loading) openTask(task.id,true);
  });
  window.addEventListener("DOMContentLoaded",readLocation);
})();
