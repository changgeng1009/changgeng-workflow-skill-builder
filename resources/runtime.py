"""随生成件交付的独立 Python 执行器。参见成果许可。"""
import argparse
import hashlib
import json
import re
import sys
from decimal import Decimal, DecimalException, localcontext
from pathlib import Path

MAX_FILE = 2_000_000
NUMBER = re.compile(r"-?\d{1,24}(?:\.\d{1,12})?", re.ASCII)
FIELD = re.compile(r"[\w-]+(?:\.[\w-]+){0,11}")
ONE = {"not", "abs"}
TWO = {"eq", "ne", "gt", "ge", "lt", "le", "add", "sub", "mul", "div", "round"}
MANY = {"and", "or", "coalesce", "concat"}


class Missing(ValueError):
    pass


def sorted_json(obj):
    return json.dumps(obj, ensure_ascii=True, sort_keys=True, allow_nan=False,
                      separators=(",", ":")).encode("utf-8")


def digest(obj):
    return hashlib.sha256(sorted_json(obj)).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 包含重复字段")
        result[key] = value
    return result


def reject_constant(_):
    raise ValueError("JSON 只允许有限数值")


def parse(raw):
    if len(raw) > MAX_FILE:
        raise ValueError("JSON 文件超过 2 MB")
    return json.loads(raw.decode("utf-8-sig"), object_pairs_hook=unique_object,
                      parse_constant=reject_constant)


def read_json(path):
    with Path(path).open("rb") as stream:
        return parse(stream.read(MAX_FILE + 1))


def write_new(path, obj):
    data = (json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
    write_bytes_new(path, data)


def write_bytes_new(path, data):
    path = Path(path)
    stream = path.open("xb")
    try:
        with stream:
            stream.write(data)
    except OSError:
        path.unlink(missing_ok=True)
        raise


def scalar(value):
    return value is None or type(value) in (str, bool, int)


def validate_expr(expr, depth=0):
    if depth > 12 or not isinstance(expr, dict):
        raise ValueError("规则表达式应为对象，最多嵌套 12 层")
    if set(expr) == {"value"} and scalar(expr["value"]):
        return
    if set(expr) in ({"get"}, {"exists"}):
        path = next(iter(expr.values()))
        if isinstance(path, str) and len(path) <= 240 and FIELD.fullmatch(path):
            return
    if set(expr) == {"op", "args"} and isinstance(expr["op"], str):
        op, args = expr["op"], expr["args"]
        if isinstance(args, list) and (
            (op in ONE and len(args) == 1)
            or (op in TWO and len(args) == 2)
            or (op in MANY and 2 <= len(args) <= 12)
            or (op == "if" and len(args) == 3)
        ):
            for sub in args:
                validate_expr(sub, depth + 1)
            return
    raise ValueError("规则表达式字段、操作或参数数量不符合约定")


def lookup(data, path):
    for key in path.split("."):
        if not isinstance(data, dict) or key not in data or data[key] is None:
            raise Missing(path)
        data = data[key]
    if not scalar(data):
        raise ValueError("规则只读取单个标量字段")
    return data


def as_bool(value):
    if type(value) is not bool:
        raise ValueError("条件需要布尔值")
    return value


def as_number(value):
    if not (type(value) in (str, int) and NUMBER.fullmatch(str(value))):
        if not isinstance(value, Decimal):
            raise ValueError("计算需要十进制字符串或整数")
    return Decimal(value)


def comparable(value):
    return render(value), type(render(value))


def render(value):
    if isinstance(value, Decimal):
        if not value:
            return "0"
        plain = format(value, "f")
        return plain.rstrip("0").rstrip(".") if "." in plain else plain
    return value


def evaluate(expr, data):
    if "value" in expr:
        return expr["value"]
    if "get" in expr:
        return lookup(data, expr["get"])
    if "exists" in expr:
        try:
            lookup(data, expr["exists"])
            return True
        except Missing:
            return False
    op, args = expr["op"], expr["args"]
    if op == "if":
        branch = 1 if as_bool(evaluate(args[0], data)) else 2
        return evaluate(args[branch], data)
    if op == "and":
        return all(as_bool(evaluate(arg, data)) for arg in args)
    if op == "or":
        return any(as_bool(evaluate(arg, data)) for arg in args)
    if op == "coalesce":
        for arg in args:
            try:
                value = evaluate(arg, data)
                if value is not None:
                    return value
            except Missing:
                continue
        raise Missing("备选字段")
    values = [evaluate(arg, data) for arg in args]
    if op == "not":
        return not as_bool(values[0])
    if op == "concat":
        if not all(type(value) is str for value in values):
            raise ValueError("拼接需要文本")
        return "".join(values)
    if op in {"eq", "ne"}:
        equal = comparable(values[0]) == comparable(values[1])
        return equal if op == "eq" else not equal
    numbers = [as_number(value) for value in values]
    left = numbers[0]
    if op == "abs":
        return abs(left)
    right = numbers[1]
    if op == "round":
        if int(right) != right or not 0 <= right <= 12:
            raise ValueError("小数位数须在 0 到 12 之间")
        return left.quantize(Decimal(1).scaleb(-int(right)), rounding="ROUND_HALF_UP")
    arithmetic = {"add": Decimal.__add__, "sub": Decimal.__sub__,
                  "mul": Decimal.__mul__, "div": Decimal.__truediv__}
    if op in arithmetic:
        result = arithmetic[op](left, right)
        if abs(result.adjusted()) > 80:
            raise ValueError("计算结果超出支持范围")
        return result
    comparisons = {"gt": Decimal.__gt__, "ge": Decimal.__ge__,
                   "lt": Decimal.__lt__, "le": Decimal.__le__}
    return comparisons[op](left, right)


def matches(spec, data):
    return as_bool(evaluate(spec["trigger"], data))


def trigger_report(spec, data):
    if not isinstance(data, dict):
        return {"status": "invalid", "results": {}, "message": "每笔任务须是一个 JSON 对象"}
    try:
        if not matches(spec, data):
            return {"status": "not_applicable", "results": {}}
    except Missing as error:
        return {"status": "needs_input", "trigger_missing": str(error), "results": {}}
    except (ValueError, DecimalException):
        return {"status": "invalid", "results": {}, "message": "触发条件的字段类型或计算无效"}
    return None


def run_one(spec, data):
    stopped = trigger_report(spec, data)
    if stopped:
        return stopped
    report = {"status": "ok", "results": {}}
    with localcontext() as context:
        context.prec = 64
        for rule in spec["rules"]:
            try:
                if as_bool(evaluate(rule["when"], data)):
                    result = {"status": "ok", "value": render(evaluate(rule["emit"], data))}
                else:
                    result = {"status": "skipped"}
            except Missing as error:
                result = {"status": "needs_input", "field": str(error)}
                if report["status"] == "ok":
                    report["status"] = "needs_input"
            except (ValueError, DecimalException):
                result = {"status": "invalid", "message": "字段类型或计算条件不符合规则"}
                report["status"] = "invalid"
            report["results"][rule["id"]] = result
    if report["status"] == "ok" and not any(item["status"] == "ok" for item in report["results"].values()):
        report["status"] = "no_action"
    if spec.get("handoff"):
        report["handoff"] = {
            "title": spec["handoff"]["title"],
            "fields": {item["label"]: report["results"][item["rule"]]
                       for item in spec["handoff"]["fields"]},
        }
    return report


def run_task(spec, data, observation=None):
    contract = spec.get("contract")
    if contract:
        if not isinstance(data, dict) or "_tool" in data:
            raise ValueError("接入预检只接受单笔任务，_tool 是保留字段")
        stopped = trigger_report(spec, data)
        if stopped:
            return stopped
        if observation is None:
            return {"status": "tool_required", "results": {}}
        if not isinstance(observation, dict):
            raise ValueError("工具观察须为对象")
        if observation.get("status") in ("denied", "unavailable"):
            return {"status": "tool_blocked", "results": {}, "observation": observation["status"]}
        if (set(observation) != {"status", "contract_sha256", "input_sha256", "fields"}
                or observation["status"] != "observed"
                or observation["contract_sha256"] != digest(contract)
                or observation["input_sha256"] != digest(data)):
            raise ValueError("工具观察和本次任务或合同不匹配")
        fields = observation["fields"]
        if (not isinstance(fields, dict) or set(fields) != set(contract["fields"])
                or not all(scalar(value) and value is not None for value in fields.values())):
            raise ValueError("工具观察缺少合同声明的有效字段")
        result = run_one(spec, {**data, "_tool": fields})
        result["observation"] = "loaded"
        return result
    if observation is not None:
        raise ValueError("当前生成件没有声明工具合同")
    if isinstance(data, list):
        if not 1 <= len(data) <= 500:
            raise ValueError("批处理支持 1 到 500 笔")
        rows = [run_one(spec, row) for row in data]
        return {"status": "batch", "items": rows}
    return run_one(spec, data)


def tool_info(spec, data):
    contract = spec.get("contract")
    if not contract:
        return {"status": "not_configured"}
    if not isinstance(data, dict) or "_tool" in data:
        raise ValueError("工具预检需要单笔任务对象")
    stopped = trigger_report(spec, data)
    if stopped:
        return stopped
    try:
        arguments = {key: lookup(data, path) for key, path in contract["bindings"].items()}
    except Missing as error:
        return {"status": "needs_input", "binding_missing": str(error)}
    except ValueError:
        return {"status": "invalid", "message": "工具参数需要合同声明的标量字段"}
    return {"status": "host_authorization_required", "contract": contract,
            "arguments": arguments,
            "observation": {"status": "observed", "contract_sha256": digest(contract),
                            "input_sha256": digest(data), "fields": {}}}


def verify(spec, cases):
    failures = []
    for case in cases:
        fields = case.get("tool_fixture")
        simulated = None if fields is None else {
            "status": "observed", "contract_sha256": digest(spec.get("contract")),
            "input_sha256": digest(case["input"]), "fields": fields,
        }
        actual = run_task(spec, case["input"], simulated)
        expected = case["expected"]
        applicable = (actual["status"] == expected["status"]
                      and actual.get("trigger_missing") == expected.get("trigger_missing"))
        wanted = expected["results"]
        reported = actual["results"]
        result_match = all(reported.get(rule_id) == outcome for rule_id, outcome in wanted.items())
        if not applicable or not result_match or (not wanted and reported):
            failures.append(case["id"])
    return {"checked": len(cases), "failed": failures}


def expression_fields(expr):
    if "get" in expr:
        return {expr["get"]}
    if "exists" in expr:
        return {expr["exists"]}
    return set().union(*(expression_fields(arg) for arg in expr.get("args", [])))


def task_fields(spec):
    fields = expression_fields(spec["trigger"])
    for rule in spec["rules"]:
        fields |= expression_fields(rule["when"]) | expression_fields(rule["emit"])
    fields.update(spec.get("contract", {}).get("bindings", {}).values())
    return {field for field in fields if field.split(".", 1)[0] != "_tool"}


def task_view(data, fields):
    """投影执行器可见的字段，包括用于报告缺值的结构。"""
    children = {}
    for field in fields:
        head, _, tail = field.partition(".")
        children.setdefault(head, set()).add(tail)

    relevant = {}
    for head, paths in sorted(children.items()):
        if head not in data:
            continue
        value = data[head]
        if isinstance(value, dict):
            relevant[head] = task_view(value, paths - {""})
        elif "" in paths:
            relevant[head] = [] if isinstance(value, list) else value
        else:
            # 深层查找在此中断，只保留缺值形状。
            relevant[head] = {}
    return relevant


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="执行导出的工作流程规则")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="运行新任务")
    run.add_argument("--input", required=True)
    run.add_argument("--output", required=True)
    run.add_argument("--observation", help="由授权宿主写入的最小工具观察")
    commands.add_parser("tool-info", help="预览工具合同和本次输入").add_argument("--input", required=True)
    commands.add_parser("verify", help="复跑合成用例")
    args = parser.parse_args()
    try:
        root = Path(__file__).resolve().parent.parent
        spec = read_json(root / "data" / "spec.json")
        if args.command == "verify":
            report = verify(spec, read_json(root / "data" / "cases.json"))
            print(json.dumps(report, ensure_ascii=False))
            return int(bool(report["failed"]))
        task = read_json(args.input)
        if args.command == "tool-info":
            print(json.dumps(tool_info(spec, task), ensure_ascii=False))
            return 0
        observation = read_json(args.observation) if args.observation else None
        output = Path(args.output).resolve()
        if output.is_relative_to(root):
            raise ValueError("结果须写入技能目录之外的授权任务目录")
        report = run_task(spec, task, observation)
        if observation is not None:
            report["observation_sha256"] = digest(observation)
        report.update(skill=spec["name"], revision=spec["revision"], input_sha256=digest(task))
        write_new(output, report)
        print(json.dumps({"status": report["status"], "revision": spec["revision"]}, ensure_ascii=False))
        return 0
    except (OSError, ValueError, KeyError, TypeError, RecursionError, DecimalException) as error:
        print("执行未完成：" + (str(error) if isinstance(error, (Missing, ValueError))
                              and not isinstance(error, json.JSONDecodeError)
                              else type(error).__name__), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
