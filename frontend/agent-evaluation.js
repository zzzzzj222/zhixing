/* 固定样本的本机对照实验，与当前任务、协作引擎和回放游标相互独立。 */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const el = textElement;
  const filter = $("eval-filter"), refresh = $("eval-refresh"), save = $("eval-save");
  const status = $("eval-status"), comparison = $("eval-comparison");
  let report, pending = false;

  function lane(name, scores) {
    const row = el("div", "", "eval-lane");
    const count = scores.required, hits = scores.verified;
    const track = el("div", "", "eval-track");
    track.setAttribute("aria-hidden","true");
    for (let i = 0; i < count; i++) track.append(el("span", "", i < hits ? "verified" : ""));
    row.append(el("strong", name), track, el("span", hits + " / " + count + " 项"),
      el("span", "误追加 " + scores.false_positives + " 次"),
      el("span", "累计 " + scores.elapsed_ms + " ms"));
    return row;
  }

  function describe(item) {
    const row = el("details", "", "eval-case");
    const header = el("summary", "", "eval-row");
    const trial = item.dynamic;
    const count = el("span", item.fixed.nodes + " → " + trial.nodes);
    if (trial.expanded) count.className = "expanded";
    const result = el("span", item.passed ? "通过" : "未通过", item.passed ? "passed" : "failed");
    header.append(el("span", item.title), el("span", item.expected ? "追加" : "保持"), count, result);
    const content = el("div", "", "eval-detail");
    content.append(el("p", item.goal));
    if (trial.evidence) content.append(el("p", trial.evidence));
    const names = {cost_check:"成本核对",order_check:"订单核对"};
    const checks = trial.checks.map(k => names[k]).join("、");
    const outcome = trial.verified ? checks + "已验证 " + trial.verified_count + " 笔订单" :
      trial.outcome === "limited" ? "达到计划限制" : trial.expanded ? "核查证据与标注不符" : "未追加核查";
    content.append(el("p", [outcome, "固定计划 " + item.fixed.elapsed_ms + " ms",
      "动态计划 " + trial.elapsed_ms + " ms"].join(" · ")));
    if (!item.passed) content.append(el("p", item.failures.join("、"), "failed"));
    row.append(header, content);
    return row;
  }

  function renderCases() {
    if (!report) return;
    const visible = report.cases.filter(item => filter.value === "all" ||
      (filter.value === "failed" ? !item.passed : item.expected === (filter.value === "check")));
    const list = $("eval-cases");
    const headings = el("div", "", "eval-row eval-labels");
    for (const title of ["场景","预期","智能体数","结果"]) headings.append(el("span",title));
    list.replaceChildren(headings, ...visible.map(describe));
    if (!visible.length) list.append(el("p","当前筛选下没有场景，选择“全部场景”查看完整记录。","eval-empty"));
  }

  function draw() {
    const {limits, total, passed, fixed, dynamic} = report;
    status.textContent = total + " 个场景各用同一份模拟订单运行两遍。仅使用本机规则，不调用模型，也不写入任务记录。";
    comparison.replaceChildren(el("h4", "正确核查数（仅统计应追加的场景）"),
      lane("固定计划",fixed), lane("动态计划",dynamic));
    $("eval-score").textContent = "逐项对照 · " + passed + " / " + total + " 通过";
    $("eval-context").textContent = "智能体数按固定计划 → 动态计划列出。展开场景可核对依据和耗时。" +
      "标注按 5 个百分点设定，当前核查线为 " + limits.threshold + " 个百分点，每轮最多调整 " +
      limits.replans + " 次。结果仅适用于这组模拟订单。";
    renderCases();
    $("eval-results").hidden = save.hidden = false;
  }

  async function evaluate(force = false) {
    if (pending || (!force && report)) return;
    pending = refresh.disabled = true;
    $("eval-results").hidden = save.hidden = true;
    comparison.replaceChildren();
    status.textContent = "正在本机对比固定计划和动态计划…";
    try {
      const data = await requestJSON("/business/agent-evaluation",{method:"POST",cache:"no-store"});
      if (data?.mode !== "rules" || !data.cases?.length) throw new Error();
      report = data;
      draw();
    } catch {
      report = null;
      comparison.replaceChildren();
      status.textContent = "未能完成本机评测，请检查服务连接后点击“重新评测”。";
    } finally {
      pending = refresh.disabled = false;
    }
  }
  filter.onchange = renderCases;
  refresh.onclick = () => evaluate(true);
  save.onclick = () => {
    if (!report) return;
    const link = el("a","");
    link.href = URL.createObjectURL(new Blob([JSON.stringify(report,null,2)],{type:"application/json"}));
    link.download = "重规划对照评测.json";
    link.click();
    setTimeout(() => URL.revokeObjectURL(link.href),1000);
  };
  window.agentEvaluation = {open:() => evaluate()};
})();
