"""规范化提案、授权策略、回归门槛和工作区事务。"""
import contextlib
import datetime as dt
import os
import re
import sqlite3
import stat
from pathlib import Path

from runtime import MAX_FILE, digest, parse, sorted_json, task_fields, task_view, validate_expr, verify

IDENTIFIER = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
RESERVED = {"con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com", "lpt") for i in range(10))}
METHODS = {"interview", "example", "process", "correction", "reference", "chat"}
MODES = {"minimal", "guided", "advanced"}
APPROVALS = {"manual", "assisted", "auto"}
RIGHTS = {"owned", "permitted", "unknown"}
CASE_KINDS = {"history", "holdout", "negative"}
STATUSES = {"ok", "not_applicable", "needs_input", "invalid", "no_action"}
COMMON_SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:sk|ghp|gho|xox[baprs])[-_][A-Za-z0-9_-]{12,}"
    r"|(?:bearer\s+|(?:password|api[_ -]?key|token|密码|密钥|凭据)\s*[:=]\s*)\S{4,}"
    r"|[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}|(?<!\d)1[3-9]\d{9}(?!\d)",
    re.IGNORECASE,
)


class Problem(ValueError):
    pass


def require(condition, explanation):
    if not condition:
        raise Problem(explanation)


def identifier(value):
    require(isinstance(value, str) and len(value) <= 48 and IDENTIFIER.fullmatch(value)
            and value not in RESERVED, "标识限 48 位小写拉丁字母、数字和短横线，请以字母开头")
    return value


def words(value, maximum=200):
    require(isinstance(value, str) and 0 < len(value.strip()) <= maximum
            and value == value.strip() and not any(ord(char) < 32 for char in value),
            f"说明字段应为 1 到 {maximum} 字的单行文本")
    require(not COMMON_SECRET.search(value), "资料疑似包含凭据或个人联系方式，请先脱敏")
    return value


def keys(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= value.keys()
            and value.keys() <= set(required) | set(optional), "数据字段与模板不符，请核对缺项或多余项")


def safe_data(value, depth=0):
    require(depth <= 15, "资料嵌套过深")
    if isinstance(value, dict):
        for key, item in value.items():
            words(key, 80)
            safe_data(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            safe_data(item, depth + 1)
    elif isinstance(value, str):
        if value:
            words(value, 800)
    else:
        require(value is None or type(value) in (bool, int), "示例中的小数请用十进制字符串")


def date(value):
    require(isinstance(value, str), "复查日期须为 YYYY-MM-DD")
    try:
        require(dt.date.fromisoformat(value).isoformat() == value, "复查日期须为 YYYY-MM-DD")
    except ValueError:
        raise Problem("复查日期须为 YYYY-MM-DD") from None


def today():
    return dt.date.today().isoformat()


def source(value):
    keys(value, ("id", "method", "label", "locator", "rights"), ("review_by", "distribution"))
    identifier(value["id"])
    require(value["method"] in METHODS and value["rights"] in RIGHTS, "来源方式或授权状态无效")
    words(value["label"], 100)
    words(value["locator"], 160)
    if "review_by" in value:
        date(value["review_by"])
    if "distribution" in value:
        terms = value["distribution"]
        keys(terms, ("reference", "license", "attribution", "notice", "confirmed"))
        for field in ("reference", "license", "attribution"):
            words(terms[field], 250)
        notice = terms["notice"]
        require(isinstance(notice, str) and 1 <= len(notice.strip()) <= 24_000
                and not COMMON_SECRET.search(notice), "分发声明缺失、过长或包含敏感格式")
        require(type(terms["confirmed"]) is bool, "请明确确认第三方分发条件")


def distribution_ready(source_record):
    return source_record["rights"] == "owned" or (
        source_record["rights"] == "permitted" and source_record.get("distribution", {}).get("confirmed") is True
    )


def rule(value):
    keys(value, ("id", "summary", "risk", "source_ids", "when", "emit", "shareable"), ("decision",))
    identifier(value["id"])
    if "decision" in value:
        identifier(value["decision"])
    words(value["summary"], 200)
    require(value["risk"] in {"low", "core"}, "规则风险须为 low 或 core")
    require(type(value["shareable"]) is bool, "须显式标明规则能否分发")
    refs = value["source_ids"]
    require(isinstance(refs, list) and 1 <= len(refs) <= 12, "每条规则须列明最少一项来源")
    require(len({identifier(ref) for ref in refs}) == len(refs), "规则来源有重复")
    for field in ("when", "emit"):
        safe_data(value[field])
        validate_expr(value[field])


def assisted_policy(value):
    keys(value, ("decision", "rule_id", "when", "emit"))
    identifier(value["decision"])
    identifier(value["rule_id"])
    for field in ("when", "emit"):
        safe_data(value[field])
        validate_expr(value[field])


def decision_policy(candidate):
    return {"decision": candidate["decision"], "rule_id": candidate["id"],
            "when": candidate["when"], "emit": candidate["emit"]}


def case(value):
    keys(value, ("id", "kind", "synthetic", "input", "expected"), ("tool_fixture", "shareable"))
    identifier(value["id"])
    require(value["kind"] in CASE_KINDS and value["synthetic"] is True, "只接受带合成声明的回归用例")
    require(isinstance(value["input"], dict), "回归用例输入应为单笔任务对象")
    require("shareable" not in value or type(value["shareable"]) is bool, "用例分发标记须为布尔值")
    safe_data(value["input"])
    if "tool_fixture" in value:
        require(isinstance(value["tool_fixture"], dict), "工具测试数据须为合成对象")
        safe_data(value["tool_fixture"])
    expected = value["expected"]
    keys(expected, ("status", "results"), ("trigger_missing",))
    status = expected["status"]
    require(status in STATUSES and isinstance(expected["results"], dict), "回归预期结果格式无效")
    if value["kind"] == "negative":
        require(expected == {"status": "not_applicable", "results": {}}, "反例必须预期工作流不适用")
    else:
        if "trigger_missing" in expected:
            words(expected["trigger_missing"], 240)
            require(status == "needs_input" and not expected["results"], "触发缺值断言格式无效")
        else:
            require(status == "invalid" or (status != "not_applicable" and expected["results"]),
                    "历史和留出用例须断言具体规则结果，或预期触发条件无效")
    for key, outcome in expected["results"].items():
        identifier(key)
        require(isinstance(outcome, dict), "规则结果须为对象")
        outcome_status = outcome.get("status")
        require(outcome_status in {"ok", "needs_input", "invalid", "skipped"}, "规则预期状态无效")
        shape = {"ok": ("status", "value"), "needs_input": ("status", "field"),
                 "invalid": ("status", "message"), "skipped": ("status",)}
        keys(outcome, shape[outcome_status])
        safe_data(outcome)


def config(value):
    keys(value, ("name", "title", "goal", "trigger"), ("handoff", "contract"))
    identifier(value["name"])
    words(value["title"], 20)
    words(value["goal"], 180)
    safe_data(value["trigger"])
    validate_expr(value["trigger"])
    if "handoff" in value:
        handoff(value["handoff"])
    if "contract" in value:
        contract(value["contract"])


def handoff(value):
    keys(value, ("title", "fields"))
    words(value["title"], 40)
    require(isinstance(value["fields"], list) and 1 <= len(value["fields"]) <= 30, "请填写交付模板字段")
    labels = set()
    for entry in value["fields"]:
        keys(entry, ("label", "rule"))
        label = words(entry["label"], 40)
        require(label not in labels, "交付模板字段重复")
        labels.add(label)
        identifier(entry["rule"])


def contract(value):
    keys(value, ("server", "tool", "input_schema_sha256", "bindings", "fields"))
    words(value["server"], 80)
    words(value["tool"], 80)
    require(isinstance(value["input_schema_sha256"], str)
            and re.fullmatch("[0-9a-f]{64}", value["input_schema_sha256"]), "需记录已发现的工具输入模式摘要")
    require(isinstance(value["bindings"], dict) and len(value["bindings"]) <= 12, "工具参数映射无效")
    for parameter, field in value["bindings"].items():
        words(parameter, 80)
        validate_expr({"get": field})
    fields = value["fields"]
    require(isinstance(fields, list) and 1 <= len(fields) <= 15, "需声明最小结果字段")
    for field in fields:
        require(isinstance(field, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", field), "结果字段格式无效")
    require(len(fields) == len(set(fields)), "结果字段重复")


def proposal(value):
    keys(value, ("id", "rule", "sources"), ("replace", "cases", "retire_cases"))
    identifier(value["id"])
    rule(value["rule"])
    require(isinstance(value["sources"], list) and len(value["sources"]) <= 12, "来源清单有误")
    for entry in value["sources"]:
        source(entry)
    require(len({entry["id"] for entry in value["sources"]}) == len(value["sources"]), "提案来源重复")
    if "replace" in value:
        require(isinstance(value["replace"], str) and re.fullmatch("[0-9a-f]{64}", value["replace"]),
                "须用当前规则的完整摘要指定替换对象")
    for entry in value.get("cases", []):
        case(entry)
    for entry in value.get("retire_cases", []):
        identifier(entry)
    require(isinstance(value.get("cases", []), list) and isinstance(value.get("retire_cases", []), list),
            "回归新增和退役项应为列表")


def initial(scope, skill):
    return {"format": 1, "scope": scope, "skill": skill, "experience": "minimal",
            "approval": "manual", "grant": None, "assisted_decisions": [], "assisted_policies": {},
            "head": 0, "sources": {},
            "cases": {}, "retired": {}, "proposals": {},
            "history": [{"revision": 0, "reason": "init", "date": today(), "rules": {},
                         "regression": {"checked": 0, "failed": []}}]}


def checked_path(path):
    raw = Path(os.path.abspath(path))
    for item in (raw, *raw.parents):
        try:
            info = item.lstat()
        except FileNotFoundError:
            continue
        if item.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise Problem("工作路径含符号链接或重解析点")
    return raw


def make_workspace(path, state):
    root = checked_path(path)
    root.mkdir(parents=True, exist_ok=True)
    require(not any(root.iterdir()), "工作区必须为空，恢复不会覆盖原有文件")
    db = root / "workspace.sqlite3"
    with db.open("xb"):
        pass
    with contextlib.closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE workspace (id INTEGER PRIMARY KEY CHECK(id=1), payload BLOB NOT NULL)")
        conn.execute("INSERT INTO workspace VALUES(1,?)", (sorted_json(state),))
        conn.commit()


@contextlib.contextmanager
def workspace(path, scope, write=False):
    identifier(scope)
    root = checked_path(path)
    db = checked_path(root / "workspace.sqlite3")
    require(db.is_file(), "工作区不存在，请先初始化或恢复")
    mode = "rw" if write else "ro"
    with contextlib.closing(sqlite3.connect(db.as_uri() + f"?mode={mode}", uri=True)) as conn:
        if write:
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT payload FROM workspace WHERE id=1").fetchone()
        require(row is not None, "工作区已删除")
        original = row[0]
        state = parse(original)
        require(state["scope"] == scope, "指定作用域不匹配")
        state.setdefault("assisted_decisions", [])
        state.setdefault("assisted_policies", {})
        yield state
        if write:
            if state.get("deleted"):
                conn.execute("DELETE FROM workspace WHERE id=1")
            else:
                updated = sorted_json(state)
                require(len(updated) <= MAX_FILE - 4096, "工作区超过 2 MB，请先备份并新建作用域")
                if original != updated:
                    conn.execute("UPDATE workspace SET payload=? WHERE id=1", (updated,))
            conn.commit()


def current(state):
    return state["history"][state["head"]]["rules"]


def runnable(state, rules=None, revision=None):
    skill = state["skill"]
    selected = current(state) if rules is None else rules
    spec = {"name": skill["name"], "revision": state["head"] if revision is None else revision,
            "trigger": skill["trigger"], "rules": list(selected.values())}
    if "contract" in skill:
        spec["contract"] = skill["contract"]
    if "handoff" in skill:
        template = skill["handoff"]
        if all(item["rule"] in selected for item in template["fields"]):
            spec["handoff"] = template
    return spec


def active_cases(state):
    return [item for key, item in state["cases"].items() if key not in state["retired"]]


def case_coverage(spec, candidates, rule_id):
    """历史和留出按规则实际使用的字段分开计算。"""
    selected = {**spec, "rules": [item for item in spec["rules"] if item["id"] == rule_id]}
    fields = task_fields(selected)
    coverage = {"history": set(), "holdout": set()}
    for item in candidates:
        observed = item["expected"]["results"].get(rule_id, {})
        if (item["kind"] in coverage and observed.get("status") == "ok"
                and observed.get("value") not in (None, "")):
            coverage[item["kind"]].add(digest({
                "input": task_view(item["input"], fields),
                "fixture": item.get("tool_fixture"),
            }))
    return {kind for kind, values in coverage.items() if values - (
        coverage["history"] if kind == "holdout" else set()
    )}


def add_cases(existing, items, excluded=()):
    if not isinstance(items, list):
        raise Problem("用例文件须为 JSON 数组")
    combined = dict(existing)
    def fingerprint(item):
        return digest({"input": item["input"], "fixture": item.get("tool_fixture")})

    fingerprints = {fingerprint(item): key for key, item in existing.items() if key not in excluded}
    for item in items:
        case(item)
        key = item["id"]
        signature = fingerprint(item)
        require(key not in combined or combined[key] == item, "用例编号已被不同内容占用")
        require(signature not in fingerprints or fingerprints[signature] == key,
                "同一输入不能同时充当历史资料和留出用例")
        combined[key] = item
        fingerprints[signature] = key
    return combined


def add_version(state, rules, reason, regression):
    revision = len(state["history"])
    state["history"].append({"revision": revision, "date": today(), "reason": reason,
                             "rules": dict(rules), "regression": regression})
    state["head"] = revision


def grant_valid(grant):
    keys(grant, ("rules", "risk", "until"))
    require(grant["risk"] in {"low", "core"}, "全自动授权风险无效")
    require(isinstance(grant["rules"], list) and grant["rules"], "自动授权须列明规则编号")
    for value in grant["rules"]:
        identifier(value)
    require(len(set(grant["rules"])) == len(grant["rules"]), "授权规则编号有重复")
    date(grant["until"])


def grant_covers(state, proposal_rule):
    grant = state["grant"]
    return grant and grant["until"] >= today() and proposal_rule["id"] in grant["rules"] and (
        grant["risk"] == "core" or proposal_rule["risk"] == "low"
    )


def inspect_change(state, change):
    candidate = change["rule"]
    decision = candidate.get("decision", candidate["id"])
    if any(value["id"] != candidate["id"] and value.get("decision", value["id"]) == decision
           for value in current(state).values()):
        return "conflict"
    previous = current(state).get(candidate["id"])
    if previous == candidate:
        return "duplicate"
    if previous is None:
        return "conflict" if "replace" in change else "new"
    if change.get("replace") != digest(previous):
        return "conflict"
    return "revision"


def expire_grants(state):
    grant = state["grant"]
    if grant and grant["until"] < today():
        state["grant"] = None
        return True
    return False


def auto_allowed(state, change, kind):
    if change.get("retire_cases"):
        return False
    candidate = change["rule"]
    if "decision" not in candidate or any("decision" not in value for value in current(state).values()):
        return False
    if state["approval"] == "assisted":
        policy = state["assisted_policies"].get(candidate["decision"])
        return (kind == "new" and candidate["risk"] == "low"
                and policy is not None and digest(policy) == digest(decision_policy(candidate)) and all(
            state["sources"][item]["rights"] != "unknown" for item in candidate["source_ids"]
        ))
    if state["approval"] == "auto" and kind in {"new", "revision"}:
        old = current(state).get(candidate["id"])
        if old and old["risk"] == "core" and state["grant"] and state["grant"]["risk"] != "core":
            return False
        refs = [state["sources"][item] for item in candidate["source_ids"]]
        return grant_covers(state, candidate) and all(entry["rights"] != "unknown" for entry in refs) and (
            kind == "new" or any(entry["method"] == "correction" for entry in refs)
        )
    return False


def attempt(state, record, automatic=False):
    change = record["change"]
    kind = inspect_change(state, change)
    if kind == "duplicate":
        record.update(status="duplicate", reason="与当前规则一致")
        return
    if kind == "conflict":
        record.update(status="pending", reason="来源冲突或替换摘要过期，请比对后另提纠正")
        return
    rule = change["rule"]
    rival = any(
        item is not record and item["status"] == "pending"
        and (item["change"]["rule"]["id"] == rule["id"] or
             item["change"]["rule"].get("decision", item["change"]["rule"]["id"]) ==
             rule.get("decision", rule["id"]))
        and item["change"]["rule"] != rule
        for item in state["proposals"].values()
    )
    if rival:
        record.update(status="pending", reason="同一规则另有未解决提案，请先裁决")
        return
    retire = set(change.get("retire_cases", []))
    require(retire <= state["cases"].keys() - state["retired"].keys(),
            "退役用例须为当前有效的旧用例")
    combined = add_cases(state["cases"], change.get("cases", []), state["retired"].keys() | retire)
    candidates = [item for key, item in combined.items() if key not in state["retired"] and key not in retire]
    rule_id = rule["id"]
    rules = dict(current(state))
    rules[rule_id] = rule
    spec = runnable(state, rules)
    coverage = case_coverage(spec, candidates, rule_id)
    if not coverage & {"history", "holdout"} or retire and "holdout" not in coverage:
        record.update(status="pending", reason="缺少实际命中业务结果的回归用例")
        return
    if automatic and (coverage != {"history", "holdout"}
                      or not any(item["kind"] == "negative" for item in candidates)):
        record.update(status="pending", reason="自动生效需要有效历史、独立留出和不触发反例")
        return
    regression = verify(spec, candidates)
    record["regression"] = regression
    if regression["failed"]:
        record.update(status="pending", reason="回归失败，当前版本保留")
        return
    state["cases"] = combined
    state["retired"].update({key: change["id"] for key in retire})
    add_version(state, rules, change["id"], regression)
    record.update(status="accepted", reason="回归通过", revision=state["head"])


def submit(state, change):
    proposal(change)
    key = change["id"]
    if key in state["proposals"]:
        existing = state["proposals"][key]
        require(existing["change"] == change, "提案编号已被不同内容占用")
        return existing
    new_sources = {item["id"]: item for item in change["sources"]}
    for source_id, entry in new_sources.items():
        require(source_id not in state["sources"] or state["sources"][source_id] == entry,
                "来源编号已被不同内容占用")
    require(set(change["rule"]["source_ids"]) <= state["sources"].keys() | new_sources.keys(),
            "提案引用了未知来源")
    require(set(new_sources) <= set(change["rule"]["source_ids"]), "来源必须与规则直接相关")
    add_cases(state["cases"], change.get("cases", []),
              state["retired"].keys() | set(change.get("retire_cases", [])))
    state["sources"].update(new_sources)
    record = {"change": change, "status": "pending", "mode_at_submission": state["approval"],
              "reason": "等待审核"}
    state["proposals"][key] = record
    kind = inspect_change(state, change)
    if kind == "conflict":
        record["reason"] = "来源冲突或替换摘要过期，请先裁决"
    elif state["approval"] == "assisted" and kind == "new" and change["rule"]["risk"] == "low":
        rule_data = change["rule"]
        policy = state["assisted_policies"].get(rule_data.get("decision"))
        if policy is None or digest(policy) != digest(decision_policy(rule_data)):
            record["reason"] = "超出半自动授权中的判断键、规则编号、适用条件或输出，等待审核"
    if kind == "duplicate" or auto_allowed(state, change, kind):
        attempt(state, record, automatic=kind != "duplicate")
    return record


def status(state, details=False):
    rules = current(state)
    summary = {
        "scope": state["scope"], "skill": state["skill"], "experience": state["experience"],
        "approval": state["approval"], "grant": state["grant"], "revision": state["head"],
        "assisted_decisions": sorted(state["assisted_policies"]),
        "assisted_policy_sha256": {key: digest(value) for key, value in state["assisted_policies"].items()},
        "assisted_unbound_decisions": sorted(state["assisted_decisions"]),
        "state_sha256": digest(state), "rules": {key: digest(value) for key, value in rules.items()},
        "active_cases": len(active_cases(state)), "retired_cases": len(state["retired"]),
        "proposals": {key: {"status": value["status"], "reason": value["reason"]}
                      for key, value in state["proposals"].items()},
    }
    if details:
        summary["workspace"] = state
    return summary


def maintain(state):
    cases = active_cases(state)
    rules = current(state)
    missing_refs = [{"rule": key, "source": item} for key, value in rules.items()
                    for item in value["source_ids"] if item not in state["sources"]]
    overdue = [key for key, value in state["sources"].items() if value.get("review_by", today()) < today()]
    stale_grant = expire_grants(state)
    groups = {}
    for record in state["proposals"].values():
        change = record["change"]
        if record["status"] == "pending":
            groups.setdefault(change["rule"].get("decision", change["rule"]["id"]), []).append(change["id"])
    conflicts = {key: ids for key, ids in groups.items() if len(ids) > 1 or
                 any(inspect_change(state, state["proposals"][item]["change"]) == "conflict" for item in ids)}
    regression = verify(runnable(state), cases)
    return {"revision": state["head"], "regression": regression, "expired_grant_removed": stale_grant,
            "review_due_sources": overdue, "broken_source_refs": missing_refs, "conflicts": conflicts,
            "duplicates": [key for key, item in state["proposals"].items() if item["status"] == "duplicate"],
            "history_versions": len(state["history"]), "retired_cases": len(state["retired"])}


def validate_restore(state):
    keys(state, ("format", "scope", "skill", "experience", "approval", "grant", "head",
                 "sources", "cases", "retired", "proposals", "history"),
         ("assisted_decisions", "assisted_policies"))
    require(state["format"] == 1, "备份格式不受支持")
    identifier(state["scope"])
    config(state["skill"])
    require(state["experience"] in MODES and state["approval"] in APPROVALS, "备份中的模式无效")
    if state["grant"] is not None:
        grant_valid(state["grant"])
    for key, value in state["sources"].items():
        source(value)
        require(key == value["id"], "备份来源索引不一致")
    for item in state["cases"].values():
        case(item)
    add_cases({}, active_cases(state))
    require(all(key == item["id"] for key, item in state["cases"].items()), "备份用例索引不一致")
    require(set(state["retired"]) <= state["cases"].keys(), "备份退役用例有无效引用")
    require(type(state["head"]) is int and state["head"] == len(state["history"]) - 1,
            "备份版本指针无效")
    for index, version in enumerate(state["history"]):
        keys(version, ("revision", "reason", "date", "rules", "regression"))
        require(version["revision"] == index, "备份版本链无效")
        for key, value in version["rules"].items():
            rule(value)
            require(key == value["id"] and set(value["source_ids"]) <= state["sources"].keys(),
                    "备份版本中的规则索引或来源无效")
    for key, record in state["proposals"].items():
        proposal(record["change"])
        require(key == record["change"]["id"]
                and record["status"] in {"pending", "accepted", "rejected", "duplicate"},
                "备份提案状态无效")
    require(state["history"], "备份缺少版本历史")
