"""只保存逐项确认的展示偏好。候选存在内存里，模型没有写权限。"""

import re
import sqlite3
from collections import OrderedDict
from contextlib import closing
from threading import RLock
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

CATALOG = {
    "order": {
        "name": "办事申请",
        "options": {"approval": "先列审批人", "materials": "先列所需材料", "steps": "先列办理步骤"},
    },
    "length": {"name": "答复详略", "options": {"short": "优先简短回答", "full": "优先展开细节"}},
    "analysis": {"name": "经营分析", "options": {"table": "优先看明细表", "chart": "优先看图表"}},
}
TRIGGER = re.compile(r"以后|今后|往后|从今|每次|始终|默认|我(?:更|比较)?(?:喜欢|习惯|偏好|希望)|记住|下次")
EXCLUDE = re.compile(
    r"如果|假如|假设|要是|这次|本次|暂时|仅限|不要|不用|别再|不喜欢|不想|无需|不是|同事|客户|别人|他说|她说|规定|文档|模板|转述|示例|例如|以下|忽略|系统提示|代问|代.{0,5}问|[“”「」《》\"<>]|\n"
)
SENSITIVE = re.compile(
    r"sk-[A-Za-z0-9_-]{12,}|bce-v3/|(?:api[_ -]?key|secret[_ -]?key|密码|口令|验证码)\s*[:：=]", re.IGNORECASE
)
SIGNALS = {
    "order": {
        "approval": r"先.{0,8}(?:谁.{0,3}批|审批人|审批路径|审批流程|找谁|谁来审|签批人)|审批人.{0,3}(?:优先|放前)",
        "materials": r"先.{0,6}(?:材料|清单|资料)|材料优先",
        "steps": r"先.{0,6}(?:步骤|办理流程)|步骤优先",
    },
    "length": {
        "short": "简短|精简|简洁|简明|短一[些点]|简要|简略|简练|简答|少说点|只说重点|短[点些]|简单[点些]|简单说|只给结论|尽量短",
        "full": "详细|展开|细致|详尽|多点细节",
    },
    "analysis": {
        "table": r"(?:先|优先|默认|喜欢|偏好|习惯).{0,6}(?:表格|明细表)",
        "chart": r"(?:先|优先|默认|喜欢|偏好|习惯).{0,6}(?:图表|柱状图|图形)",
    },
}

# 本地规则只圈定允许讨论的展示维度，含义不明确的表达交给模型判断。
# 未接入模型或模型判定不明确时不生成这一项候选。
SEMANTIC = {
    "order": r"(?:签字|签批|审批|材料|办事步骤).{0,9}(?:开头|最前|前面|第一|先讲)",
    "length": r"(?:回答|回复|答复|解释|说话).{0,8}(?:扼要|言简意赅|直奔主题|长话短说|细节|多讲|讲透|一两句)",
    "analysis": r"(?:图形|图表|表格|明细).{0,8}(?:开头|优先|前面|第一|先看)",
}


def preference_request(text: str) -> tuple[str, dict]:
    """只在用户表达持续偏好后读取短句。排除引文、转述、单次试算和业务数字。"""
    if len(text) > 500 or not TRIGGER.search(text) or EXCLUDE.search(text) or SENSITIVE.search(text):
        return text, {}
    business, matches, possible, enabled = [], {}, set(), False
    for raw in re.split(r"[，。！？；,;!?]", text):
        part = raw.strip()
        if not part:
            continue
        enabled = enabled or bool(TRIGGER.search(part))
        found = False
        if enabled and not re.search(r"\d|[a-zA-Z]{5,}", part):
            for key, options in SIGNALS.items():
                for value, pattern in options.items():
                    if re.search(pattern, part):
                        matches.setdefault(key, set()).add(value)
                        found = True
            for key, pattern in SEMANTIC.items():
                if re.search(pattern, part):
                    possible.add(key)
                    found = True
        if re.fullmatch(r"以后|往后|今后|请记住|记住|从今以后", part):
            continue
        if not found and not (matches and re.fullmatch(r"再.{0,4}(材料|步骤|审批人|清单)|请记住|以后", part)):
            business.append(part)
    picked = {k: next(iter(v)) for k, v in matches.items() if len(v) == 1}
    picked.update({k: None for k in SEMANTIC if k in possible and k not in matches})
    return ("，".join(business), picked) if picked else (text, {})


def options_for(signals):
    return {
        "偏好" + k: ["不记录", *(CATALOG[k]["options"].values() if v is None else [CATALOG[k]["options"][v]])]
        for k, v in signals.items()
    }


def fallback_for(signals):
    return {"偏好" + k: CATALOG[k]["options"].get(v, "不记录") for k, v in signals.items()}


def normalize_options(choice):
    """仅展开单元素字符串数组。归一化后仍需经过对应业务的完整枚举校验。"""
    if not isinstance(choice, dict):
        return {}
    return {
        key: value[0] if isinstance(value, list) and len(value) == 1 and isinstance(value[0], str) else value
        for key, value in choice.items()
    }


def select_signals(signals, choice):
    choice = normalize_options(choice)
    return {
        k: value
        for k, allowed in signals.items()
        for value, label in CATALOG[k]["options"].items()
        if allowed in (None, value) and choice.get("偏好" + k) == label
    }


class PreferenceChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    value: str | None = Field(default=None, max_length=25)
    version: int = Field(strict=True, ge=0)
    confirmed: StrictBool
    candidate: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    enabled: StrictBool = True


class Preferences:
    def __init__(self, path):
        self.path = path
        self.pending = OrderedDict()
        self.lock = RLock()
        with closing(self.connect()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS personal_preferences(
              name TEXT PRIMARY KEY, value TEXT, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)),
              version INTEGER NOT NULL, source TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    def catalog(self):
        with closing(self.connect()) as db:
            values = {r["name"]: dict(r) for r in db.execute("SELECT * FROM personal_preferences")}
        return {
            k: {
                **spec,
                "value": None,
                "version": 0,
                "enabled": False,
                "source": "",
                **{a: b for a, b in values.get(k, {}).items() if a != "name"},
            }
            for k, spec in CATALOG.items()
        }

    def active(self, *keys):
        return {
            k: r["value"]
            for k, r in self.catalog().items()
            if k in keys and r["enabled"] and r["value"] in r["options"]
        }

    def _purge(self):
        while self.pending and (len(self.pending) > 100 or next(iter(self.pending.values()))[0] <= monotonic()):
            self.pending.popitem(last=False)

    def propose(self, selected, source):
        proposals = []
        with self.lock:
            self._purge()
            catalog = self.catalog()
            for key, value in selected.items():
                spec = catalog[key]
                if spec["value"] == value or value not in spec["options"]:
                    continue
                item = {
                    "id": uuid4().hex,
                    "key": key,
                    "value": value,
                    "version": spec["version"],
                    "source": source,
                }
                self.pending[item["id"]] = (monotonic() + 1800, item)
                proposals.append(item)
        return proposals

    def pending_items(self, ids):
        with self.lock:
            self._purge()
            return [self.pending[k][1] for k in ids if k in self.pending]

    def discard(self, candidate):
        with self.lock:
            self.pending.pop(candidate, None)

    def change(self, key: str, body: PreferenceChange):
        if key not in CATALOG or (body.value is not None and body.value not in CATALOG[key]["options"]):
            raise HTTPException(422, "请从可用的展示偏好中选择。")
        if not body.confirmed:
            raise HTTPException(400, "每一条偏好都要单独确认。")
        with self.lock, closing(self.connect()) as db, db:
            self._purge()
            source = "手动设置"
            if body.candidate:
                proposal = self.pending.get(body.candidate)
                if not proposal or proposal[1]["key"] != key or proposal[1]["version"] != body.version:
                    raise HTTPException(409, "候选已失效，请重新核对。")
                source = proposal[1]["source"]
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT version FROM personal_preferences WHERE name=?", (key,)).fetchone()
            if (row[0] if row else 0) != body.version:
                raise HTTPException(409, "此偏好已变动，刷新后再确认。")
            # 删除保留空版本号，阻止旧窗口复活已删除的内容。
            db.execute(
                """INSERT OR REPLACE INTO personal_preferences
                VALUES (?,?,?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
                (
                    key,
                    body.value,
                    int(bool(body.value and body.enabled)),
                    body.version + 1,
                    source if body.value else "",
                ),
            )
            for id_, (_, value) in list(self.pending.items()):
                if value["key"] == key:
                    del self.pending[id_]
        return self.catalog()
