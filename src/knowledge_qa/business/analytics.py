"""订单问数。解析问题仅负责选口径；筛选、分组与金额运算全部在本机执行。"""

import csv
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from hashlib import sha256
from io import StringIO
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from knowledge_qa.core.settings import ROOT
from knowledge_qa.qa.providers.deepseek import DeepSeekClient

SAMPLE = ROOT / "data" / "samples" / "经营数据.csv"
MAX_BYTES = 2 * 1024 * 1024
MAX_ROWS = 5000
COLUMNS = ("订单号", "日期", "部门", "区域", "销售额", "成本")
Metric = Literal["销售额", "成本", "毛利", "订单数", "毛利率", "客单价"]
Dimension = Literal["月份", "部门", "区域", "合计"]
FORMULAS = {
    "销售额": "销售额合计（元）",
    "成本": "成本合计（元）",
    "毛利": "销售额合计 − 成本合计（元）",
    "订单数": "订单号去重计数（一行一单，重复订单拒绝导入）",
    "毛利率": "（销售额合计 − 成本合计）÷ 销售额合计 × 100%",
    "客单价": "销售额合计 ÷ 订单数（元）",
}


class AnalysisError(ValueError):
    """可直接展示给用户的数据或问题校验错误。"""


class Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    supported: bool
    metric: Metric | None
    group_by: Dimension | None


class Context(BaseModel):
    """浏览器只需回传上次的查询条件和文件指纹，不保存行数据或模型回复。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    dataset: str = Field(pattern=r"^[0-9a-f]{64}$")
    metric: Metric
    group_by: Dimension
    region: str | None = Field(default=None, min_length=1, max_length=64)
    department: str | None = Field(default=None, min_length=1, max_length=64)
    period: str | None = Field(default=None, pattern=r"^[0-9]{4}(-(0[1-9]|1[0-2]))?$")


@dataclass(frozen=True)
class Order:
    order_id: str
    date: str
    department: str
    region: str
    sales: Decimal
    cost: Decimal


def _money(text: str, line: int, column: str) -> Decimal:
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", text):
        raise AnalysisError(f"第 {line} 行{column}须为非负金额，最多 9 位整数、2 位小数。")
    return Decimal(text)


def parse_csv(content: bytes) -> list[Order]:
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise AnalysisError("无法读取编码，请另存为 UTF-8 或 GB18030 的 CSV。") from exc
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    orders, ids = [], set()
    try:
        header = [v.strip() for v in next(reader, [])]
        if sorted(header) != sorted(COLUMNS):
            raise AnalysisError("CSV 表头须包含且仅包含以下六列：" + "、".join(COLUMNS) + "。")
        for fields in reader:
            if not fields:
                continue
            line = reader.line_num
            if len(orders) >= MAX_ROWS:
                raise AnalysisError(f"一次最多分析 {MAX_ROWS} 笔订单，请拆分文件。")
            if len(fields) != len(COLUMNS):
                raise AnalysisError(f"第 {line} 行列数不符，请对照模板检查分隔符。")
            row = dict(zip(header, (f.strip() for f in fields)))
            for name in ("订单号", "部门", "区域"):
                value = row[name]
                if not value or len(value) > 64 or not value.isprintable():
                    raise AnalysisError(f"第 {line} 行{name}须为 1–64 个可显示字符。")
            if row["订单号"] in ids:
                raise AnalysisError(f"第 {line} 行订单号重复，请确保一行一单。")
            ids.add(row["订单号"])
            try:
                day = date.fromisoformat(row["日期"])
                if day.isoformat() != row["日期"]:
                    raise ValueError()
            except ValueError as exc:
                raise AnalysisError(f"第 {line} 行日期无效，请使用 YYYY-MM-DD。") from exc
            orders.append(Order(row["订单号"], row["日期"], row["部门"], row["区域"],
                                _money(row["销售额"], line, "销售额"), _money(row["成本"], line, "成本")))
    except csv.Error as exc:
        raise AnalysisError(f"第 {reader.line_num} 行 CSV 格式不正确，请检查引号或字段长度。") from exc
    if not orders:
        raise AnalysisError("文件只有表头，请至少添加一笔订单。")
    return orders


METRICS = {
    "销售额": r"销售金额|销售收入|销售额|营业额|营收|收入|成交额|销售总额",
    "成本": r"总成本|成本",
    "毛利率": r"毛利率|毛利润率",
    "毛利": r"毛利润|毛利",
    "客单价": r"客单价|平均订单金额",
    "订单数": r"订单数量|订单总数|订单数|订单量|多少笔订单|多少单|订单",
}
DIMENSIONS = {
    "月份": r"按月(?:份)?|(?:每|各|哪)个?月(?:份)?|月度|分月|趋势|走势|月份",
    "部门": r"(?:按|各个?|每个?|分|哪个?|不同)?部门",
    "区域": r"(?:按|各个?|每个?|分|哪个?|不同)?(?:区域|地区|大区)",
    "合计": r"合计|不分组|总计|汇总为一项|整体|总体",
}
FILLER = re.compile(
    r"请问|请|我想知道|我想|帮我|给我|麻烦|查询|查看|展示|显示|统计|分析|计算|列出|找出|比较|对比|"
    r"分别|分组|各自|分布|排行(?:榜)?|排名|最高|最大|最多|最低|最小|最少|多少|总共|一共|总|全部|所有|"
    r"接着|换成|改成|只看|看看|看|一下|继续|筛选|按照|按|来|了|和|的|为|是|有|呢|吗|怎样|如何|情况|明细"
)
HELP = "请指定一个指标和至多一个分组，例如“按月统计销售额”或“华东各部门毛利”。"


def _extract(text: str, options: dict[str, str]) -> tuple[str, str | None]:
    found = []
    for label, pattern in options.items():
        text, count = re.subn(pattern, "", text)
        if count:
            found.append(label)
    if len(found) == 2 and "合计" in found:
        found.remove("合计")
    if len(found) > 1:
        raise AnalysisError(HELP)
    return text, next(iter(found), None)


def _intent(text: str, model: DeepSeekClient | None) -> Intent:
    if model is not None:
        # 上游仅能选择预先定义的指标和分组。CSV、历史条件和文件名均不发给模型。
        prompt = (
            "你是指标分类器。只返回 JSON 对象，字段为 supported 布尔值、metric、group_by。"
            "metric 与 group_by 必须从给出的枚举中选，未指定的字段填 null。"
            "已匹配的时间、区域、部门筛选已在本地移除。只处理单一指标、至多一个分组。"
            "出现未识别的条件、同比环比、预测、执行操作、原因分析、无关要求时 supported=false。"
        )
        payload = {"question": text, "metrics": get_args(Metric), "groups": get_args(Dimension)}
        return model.complete_json(prompt, payload, Intent.model_validate_json, max_tokens=160)
    text, metric = _extract(text, METRICS)
    text, group_by = _extract(text, DIMENSIONS)
    # 未解析的内容可能是不存在的条件，不能忽略它并偷偷改为全表统计。
    return Intent(supported=not FILLER.sub("", text), metric=metric, group_by=group_by)


def _filter_value(text: str, labels: set[str], suffix: str = "") -> tuple[str, str | None]:
    found = None
    for label in sorted(labels, key=len, reverse=True):
        if label in text:
            if found:
                raise AnalysisError("一次只能筛选一个区域、一个部门和一个时间段。")
            text = re.sub(re.escape(label) + suffix, "", text)
            found = label
    return text, found


def _period(text: str, orders: list[Order]) -> tuple[str, str | None]:
    periods = re.findall(r"[0-9]{4}年[0-9]{1,2}月|[0-9]{4}-[0-9]{1,2}|[0-9]{4}年|[0-9]{1,2}月", text)
    if not periods:
        return text, None
    if len(periods) != 1:
        raise AnalysisError("一次只支持一个月份或年份。")
    value = periods[0]
    numbers = re.findall("[0-9]+", value)
    if len(numbers[0]) == 4:
        year = numbers.pop(0)
    else:
        years = {row.date[:4] for row in orders}
        if len(years) > 1:
            raise AnalysisError("订单跨年，请写明年份和月份，如“2026年3月”。")
        year = years.pop()
    if numbers and not 1 <= int(numbers[0]) <= 12:
        raise AnalysisError("月份须在 1 至 12 月之间。")
    period = year + ("-" + numbers[0].zfill(2) if numbers else "")
    return text.replace(value, ""), period


def _plan(question: str, orders: list[Order], dataset: str, context: str | None,
          model: DeepSeekClient | None) -> Context:
    previous = None
    if context:
        try:
            previous = Context.model_validate_json(context)
        except ValidationError as exc:
            raise AnalysisError("上轮条件无效，请重置后重新提问。") from exc
        if previous.dataset != dataset:
            raise AnalysisError("数据源已更换，请清空上轮条件后重新提问。")
    text, reset = re.subn("清除筛选|重置筛选|取消筛选|全部数据", "", question)
    text, region = _filter_value(text, {row.region for row in orders}, r"(?:地区|区域|大区)?")
    text, department = _filter_value(text, {row.department for row in orders})
    text = re.sub(r"[\s，,。！？?!：:]", "", text)
    text, period = _period(text, orders)
    all_regions = re.search(r"(?:各|全部|所有|每个)(?:地区|区域|大区)", text)
    all_departments = re.search(r"(?:各|全部|所有|每个)部门", text)
    all_months = re.search(r"(?:各|全部|所有|每个?)月份?", text)
    intent = _intent(text, model)
    if re.search(r"最[高低多少大小]", text):
        if (intent.group_by or (previous.group_by if previous else "合计")) == "合计":
            raise AnalysisError("请说明要比较月份、区域还是部门，例如“哪个部门销售额最高”。")
        if re.search(r"最[高多大]", text) and re.search(r"最[低少小]", text):
            raise AnalysisError("一次请只比较最高值或最低值。")
    if not intent.supported or not (intent.metric or intent.group_by or region or department or period or reset):
        raise AnalysisError(HELP)
    if not intent.metric and not previous:
        raise AnalysisError("首次提问请指定指标，可选销售额、订单数、成本、毛利、毛利率或客单价。")
    inherited = previous if not reset else None
    return Context(
        dataset=dataset, metric=intent.metric or previous.metric,
        group_by=intent.group_by or (previous.group_by if previous else "合计"),
        region=region or (inherited.region if inherited and not all_regions else None),
        department=department or (inherited.department if inherited and not all_departments else None),
        period=period or (inherited.period if inherited and not all_months else None),
    )


def _value(rows: list[Order], metric: Metric) -> int | float:
    sales = sum(row.sales for row in rows)
    cost = sum(row.cost for row in rows)
    if metric == "订单数":
        return len(rows)
    if metric == "毛利率":
        if not sales:
            raise AnalysisError("所选范围或分组的销售额为 0，无法计算毛利率，请更换指标或筛选条件。")
        result = (sales - cost) * 100 / sales
    else:
        result = {"销售额": sales, "成本": cost, "毛利": sales - cost, "客单价": sales / len(rows)}[metric]
    return float(result.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def analyze(content: bytes, question: str, context: str | None, model: DeepSeekClient | None, *, sample: bool) -> dict:
    orders = parse_csv(content)
    plan = _plan(question, orders, sha256(content).hexdigest(), context, model)
    return _aggregate(orders, plan, question, sample, model)


def analyze_plan(content: bytes, plan: Context, *, sample: bool) -> dict:
    """使用已校验指纹的历史条件重算明细，不重发云端请求。"""
    return _aggregate(parse_csv(content), plan, "", sample, None)


def _aggregate(orders, plan, question, sample, model):
    rows = [o for o in orders if (not plan.period or o.date.startswith(plan.period))
            and (not plan.department or o.department == plan.department) and (not plan.region or o.region == plan.region)]
    if not rows:
        raise AnalysisError("没有匹配的订单，请更换条件或输入“清除筛选”。")
    metric = plan.metric
    unit = {"订单数": "单", "毛利率": "%"}.get(metric, "元")
    filters = [f"{k}：{v}" for k, v in (("时间", plan.period), ("部门", plan.department), ("区域", plan.region)) if v]
    buckets = defaultdict(list)
    for row in rows:
        label = {"月份": row.date[:7], "区域": row.region, "部门": row.department, "合计": "合计"}[plan.group_by]
        buckets[label].append(row)
    groups = [{"label": k, "value": _value(v, metric), "count": len(v)} for k, v in sorted(buckets.items())]
    if plan.group_by != "月份":
        groups.sort(key=lambda group: -group["value"])
    total = _value(rows, metric)

    def display(value: float) -> str:
        number = f"{value:,.2f}".removesuffix(".00")
        return number + ("%" if unit == "%" else f" {unit}")

    summary = f"共 {len(rows):,} 笔订单。" if metric == "订单数" else f"{len(rows):,} 笔订单的{metric}为 {display(total)}。"
    if len(groups) > 1:
        lowest = bool(re.search(r"最[低少小]", question))
        peak = (min if lowest else max)(group["value"] for group in groups)
        top = [group["label"] for group in groups if group["value"] == peak]
        if len(top) == len(groups):
            summary += f"各{plan.group_by}均为 {display(peak)}。"
        else:
            title = top[0] if len(top) == 1 else f"{top[0]}等 {len(top)} 组并列"
            rank = "最低" if lowest else "最高"
            summary += f"按{plan.group_by}比较，{title}{rank}，为 {display(peak)}。"
    return {
        "summary": summary, "metric": metric, "unit": unit, "total": total,
        "group_by": plan.group_by, "groups": groups, "formula": FORMULAS[metric],
        "filters": filters, "count": len(rows),
        "rows": [{"order_id": row.order_id, "date": row.date, "department": row.department, "region": row.region,
                  "sales": float(row.sales), "cost": float(row.cost), "profit": float(row.sales - row.cost)}
                 for row in rows],
        "context": plan.model_dump(), "engine": "deepseek" if model else "local", "sample": sample,
    }

@dataclass(frozen=True)
class SharedOrders:
    """协作使用同一份已解析的、只读的订单和筛选口径。原始行不进入模型和回放。"""

    orders: list[Order]
    scope: Context
    sample: bool
    metrics: tuple[Metric, ...]
    lowest: frozenset[str]

    @classmethod
    def read(cls, content: bytes | None, goal: str, metrics: list[Metric]):
        raw = content if content is not None else SAMPLE.read_bytes()
        orders = parse_csv(raw)
        if re.search("同比|环比|预测|季度|去年|本月|上月|最近|今年|上周|增长率|为什么|原因", goal):
            raise AnalysisError(
                "暂不支持相对时间、预测或归因。请输入具体年份或月份，按区域、部门或月份比较。"
            )
        # 先去掉筛选值，避免把“华东地区各部门”的地区误当成第二个分组。
        text, region = _filter_value(goal, {o.region for o in orders}, r"(?:地区|区域|大区)?")
        text, department = _filter_value(text, {o.department for o in orders})
        text, period = _period(text, orders)
        if re.search("华南|华东|华中|华北|西南|西北|东北", text):
            raise AnalysisError("指定区域不存在，请核对订单表。")
        if re.search(
            r"(?:只看|仅看|限于|筛选出|筛选为)(?!按|各|每|全部|所有|区域|地区|月份|部门|销售额|毛利|成本|客单价|订单数|合计)[\u4e00-\u9fff]{2,}",
            text,
        ) and not (region or department or period):
            raise AnalysisError("未识别筛选条件，请使用表中的区域、部门、年份或月份。")
        groups = [key for key, pattern in DIMENSIONS.items() if re.search(pattern, text)]
        if len(groups) > 1 and "合计" in groups:
            groups.remove("合计")
        if len(groups) > 1:
            raise AnalysisError("同一次对照请使用一个分组维度。")
        group = groups[0] if groups else "区域"
        if group == "合计" and re.search("最[高低多少大小]", goal):
            raise AnalysisError("排名需要分组，请指定区域、部门或月份。")
        scope = Context(
            dataset=sha256(raw).hexdigest(),
            metric=metrics[0],
            group_by=group,
            region=region,
            department=department,
            period=period,
        )
        low = set(re.findall(r"(销售额|毛利率|毛利|订单数|成本|客单价)最[低少小]", goal))
        if not low and len(metrics) == 1 and re.search("最[低少小]", goal):
            low.add(metrics[0])
        return cls(orders, scope, content is None, tuple(metrics), frozenset(low))

    def compute(self, metric: Metric):
        plan = self.scope.model_copy(update={"metric": metric})
        return _aggregate(self.orders, plan, "最低" if metric in self.lowest else "", self.sample, None)
