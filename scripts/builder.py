"""AI 工作经验与技能生成器命令行。"""
import argparse
import copy
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "resources"))

import model
import packages
from runtime import digest, read_json, sorted_json, write_bytes_new

QUESTIONS = {
    "interview": ["什么情况下启动这项工作？", "哪一步需要你的判断？说一个例外。"],
    "example": ["请给一组已授权的典型输入、合格成品和理由。", "另留一组新例，只用于验证。"],
    "process": ["已授权的过程记录中，起始条件、动作和产物分别是什么？",
                "哪一步发生重做，有什么证据？"],
    "correction": ["错在什么条件或判断？", "请给正确规则、对应来源和应保持通过的旧例。"],
    "reference": ["目前适用的版本和段落是什么？", "强制条款和可选说明分别有哪些？"],
    "chat": ["请指出已授权对话中的成功做法与随后更正。", "哪些经验可跨任务使用，哪些属于当次数据？"],
}


def intake(args):
    requested = args.method or ["interview"]
    prompts = {key: QUESTIONS[key] for key in dict.fromkeys(requested)}
    if args.experience == "minimal":
        prompts = {key: values[:1] for key, values in prompts.items()}
    elif args.experience == "advanced":
        prompts = {key: [*values, "请确认适用范围、授权依据和可观测的失败条件。"]
                   for key, values in prompts.items()}
    return {"experience": args.experience, "questions": prompts,
            "templates": ["templates/spec.json", "templates/proposal.json", "templates/cases.json"]}


def init(args):
    model.identifier(args.scope)
    skill = read_json(args.spec)
    model.config(skill)
    model.make_workspace(args.workspace, model.initial(args.scope, skill))
    return {"status": "initialized", "scope": args.scope}


def configure(state, args):
    model.require(args.experience or args.approval or args.grant or args.revoke
                  or args.assist_allow or args.assist_revoke or args.assist_policy,
                  "请至少指定一项设置")
    if args.experience:
        state["experience"] = args.experience
    if args.approval:
        state["approval"] = args.approval
        if args.approval != "auto":
            state["grant"] = None
    if args.grant:
        model.require(state["approval"] == "auto", "授权仅在全自动模式使用")
        grant = read_json(args.grant)
        model.grant_valid(grant)
        model.require(grant["until"] >= model.today(), "授权有效期已过")
        state["grant"] = grant
    if args.revoke:
        state["grant"] = None
    if args.assist_allow or args.assist_revoke or args.assist_policy:
        configure_assisted(state, args)
    return model.status(state)


def configure_assisted(state, args):
    add = {model.identifier(key) for key in args.assist_allow or []}
    remove = {model.identifier(key) for key in args.assist_revoke or []}
    policies = {}
    for path in args.assist_policy or []:
        value = read_json(path)
        model.assisted_policy(value)
        key = value["decision"]
        model.require(key not in policies, "同一次配置中同一判断键只能提交一份授权边界")
        policies[key] = value
    model.require(not add or add == policies.keys(), "请用 --assist-policy 同时提供每个判断键的授权边界")
    model.require(not policies or state["approval"] == "assisted", "请在半自动模式登记低风险判断")
    model.require(not policies.keys() & remove, "同一次配置不能同时授权和撤回同一判断键")
    saved = state["assisted_policies"]
    for key in remove:
        saved.pop(key, None)
    saved.update(policies)
    # 1.0.1 的仅判断键登记不能充当授权边界。
    state["assisted_decisions"] = sorted(set(state["assisted_decisions"]) - remove - policies.keys())


def review(state, args):
    record = state["proposals"].get(args.id)
    model.require(record is not None, "找不到该提案")
    if record["status"] != "pending":
        return record
    if args.decision == "reject":
        record.update(status="rejected", reason="用户拒绝")
    else:
        model.attempt(state, record)
    return record


def rollback_plan(state, revision):
    model.require(0 <= revision < state["head"], "请选择当前版本之前的有效版本")
    target = state["history"][revision]["rules"]
    existing = model.current(state)
    changed = sorted(key for key in target.keys() | existing.keys() if target.get(key) != existing.get(key))
    regression = model.verify(model.runnable(state, target), model.active_cases(state))
    return {"from": state["head"], "to": revision, "affected_rules": changed, "regression": regression,
            "retained_cases": len(state["cases"]), "retained_proposals": len(state["proposals"]),
            "confirm": digest({"state": digest(state), "target": revision})}


def backup(state, path):
    target = model.checked_path(path)
    clean = copy.deepcopy(state)
    clean["grant"] = None
    clean["assisted_decisions"] = []
    clean["assisted_policies"] = {}
    envelope = {"format": 1, "state_sha256": digest(clean), "state": clean}
    buffer = sorted_json(envelope)
    write_bytes_new(target, buffer)
    return {"status": "backed_up", "output": str(target), "scope": state["scope"],
            "revision": state["head"], "state_sha256": envelope["state_sha256"]}


def restore(args):
    path = model.checked_path(args.backup)
    envelope = read_json(path)
    model.keys(envelope, ("format", "state_sha256", "state"))
    state = envelope["state"]
    model.require(envelope["format"] == 1 and digest(state) == envelope["state_sha256"], "备份完整性校验失败")
    model.validate_restore(state)
    model.require(model.identifier(args.scope) == state["scope"], "备份不属于指定作用域")
    state["grant"] = None
    state["assisted_decisions"] = []
    state["assisted_policies"] = {}
    model.make_workspace(args.workspace, state)
    return {"status": "restored", "scope": state["scope"], "revision": state["head"],
            "pending": sum(item["status"] == "pending" for item in state["proposals"].values())}


def probe(args):
    result = {"dialog": "由宿主确认", "files": "未探测", "python": sys.version.split()[0],
              "scripts": "已执行此探测命令", "mcp": "在宿主中发现并核对已授权合同",
              "network": "未探测", "schedule": "未探测", "multi_agent": "未探测",
              "git": "未探测", "format": "只处理 UTF-8 JSON 和 Markdown"}
    if args.root:
        try:
            root = model.checked_path(args.root)
            if root.is_file():
                with root.open("rb") as stream:
                    stream.read(1)
            else:
                with os.scandir(root) as stream:
                    next(stream, None)
            result["files"] = "已读"
            if args.allow_write:
                with tempfile.NamedTemporaryFile(prefix=".wfsb-probe-", dir=root) as test:
                    test.write(b"workflow-skill-builder")
                    test.flush()
                    test.seek(0)
                    model.require(test.read() == b"workflow-skill-builder", "探测写入后无法读回")
                result["files"] = "已读写且清理探测文件"
        except (OSError, ValueError):
            result["files"] = ("写入受阻" if result["files"] == "已读" else "读取受阻")
    return result


def operate(state, args):
    action = args.command
    if action == "configure":
        return configure(state, args)
    if action == "status":
        return model.status(state, args.details)
    if action == "case-add":
        state["cases"] = model.add_cases(state["cases"], read_json(args.input))
        return model.maintain(state)
    if action in {"case-permission", "case-replace"}:
        model.require(args.id in state["cases"] and args.id not in state["retired"], "用例当前无效")
        if action == "case-permission":
            state["cases"][args.id]["shareable"] = args.decision == "allow"
            return {"status": "case_permission_updated", "id": args.id, "shareable": args.decision == "allow"}
        replacement = read_json(args.input)
        model.case(replacement)
        model.require(replacement["id"] not in state["cases"], "替换用例须使用新编号")
        retired = state["retired"].keys() | {args.id}
        combined = model.add_cases(state["cases"], [replacement], retired)
        report = model.verify(model.runnable(state), [item for key, item in combined.items() if key not in retired])
        model.require(not report["failed"], "用例替换失败：" + "、".join(report["failed"]))
        state["cases"] = combined
        state["retired"][args.id] = replacement["id"]
        return {"status": "case_replaced", "id": args.id, "replacement": replacement["id"], "regression": report}
    if action == "propose":
        return model.submit(state, read_json(args.input))
    if action == "review":
        return review(state, args)
    if action == "build":
        return packages.build(state, args.output, args.private)
    if action == "maintain":
        report = model.maintain(state)
        if args.backup_output:
            report["backup"] = backup(state, args.backup_output)
        return report
    if action == "backup":
        return backup(state, args.output)
    if action == "delete":
        confirmation = f"{state['scope']}:{digest(state)}"
        if args.confirm is None:
            return {"status": "permission_required", "confirm": confirmation,
                    "rules": len(model.current(state)), "cases": len(state["cases"]),
                    "versions": len(state["history"])}
        model.require(args.confirm == confirmation, "删除确认已过期或作用域不匹配")
        state["deleted"] = True
        return {"status": "deleted", "scope": state["scope"]}
    if action == "rollback":
        plan = rollback_plan(state, args.revision)
        if not args.confirm:
            return {**plan, "status": "permission_required"}
        model.require(args.confirm == plan["confirm"], "版本或案例已变化，请重新预览")
        model.require(not plan["regression"]["failed"] or args.allow_regression,
                      "旧规则在新增用例下存在回归差异，需确认并指定 --allow-regression")
        model.add_version(state, state["history"][args.revision]["rules"],
                          f"rollback-{args.revision}", plan["regression"])
        return {**plan, "status": "rolled_back", "revision": state["head"]}
    raise model.Problem("未知命令")


def cli():
    parser = argparse.ArgumentParser(description="从授权的工作经验生成可独立执行的 Skill")
    parser.add_argument("--version", action="version", version="1.0.2")
    commands = parser.add_subparsers(dest="command", required=True)

    def local(name, help_text):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--workspace", required=True)
        command.add_argument("--scope", required=True)
        return command

    local("init", "在空目录创建单作用域工作区").add_argument("--spec", required=True)
    local("status", "查看模式、版本、规则摘要和审核队列").add_argument("--details", action="store_true")
    setup = local("configure", "切换使用模式、审核模式或设置本地自动授权")
    setup.add_argument("--experience", choices=sorted(model.MODES))
    setup.add_argument("--approval", choices=sorted(model.APPROVALS))
    setup.add_argument("--assist-policy", action="append", metavar="授权JSON", help="登记半自动规则编号及条件和输出边界")
    setup.add_argument("--assist-allow", action="append", metavar="判断键", help="与授权 JSON 核对判断键")
    setup.add_argument("--assist-revoke", action="append", metavar="判断键", help="撤回半自动判断键授权")
    permission = setup.add_mutually_exclusive_group()
    permission.add_argument("--grant")
    permission.add_argument("--revoke", action="store_true")
    local("case-add", "登记合成回归用例").add_argument("--input", required=True)
    case_permission = local("case-permission", "登记单个合成用例的分发确认")
    case_permission.add_argument("--id", required=True)
    case_permission.add_argument("--decision", choices=["allow", "withhold"], required=True)
    case_replace = local("case-replace", "以通过回归的新合成用例替换旧用例")
    case_replace.add_argument("--id", required=True)
    case_replace.add_argument("--input", required=True)
    local("propose", "提交一条规则及其来源").add_argument("--input", required=True)
    approval = local("review", "确认或拒绝待审提案")
    approval.add_argument("--id", required=True)
    approval.add_argument("--decision", choices=["approve", "reject"], required=True)
    build = local("build", "生成并真实复跑独立 Skill ZIP")
    build.add_argument("--output", required=True)
    build.add_argument("--private", action="store_true")
    rollback = local("rollback", "预览或确认回退规则")
    rollback.add_argument("--revision", type=int, required=True)
    rollback.add_argument("--confirm")
    rollback.add_argument("--allow-regression", action="store_true")
    local("maintain", "回归、检查冲突与过期来源，可顺带备份").add_argument("--backup-output")
    local("backup", "导出可读私用迁移备份").add_argument("--output", required=True)
    local("restore", "校验并向空目录恢复原作用域").add_argument("--backup", required=True)
    local("delete", "预览或确认删除本地工作区数据").add_argument("--confirm")
    detect = commands.add_parser("probe", help="逐项报告可核对的运行条件")
    detect.add_argument("--root")
    detect.add_argument("--allow-write", action="store_true")
    intake_command = commands.add_parser("intake", help="选择学习材料与提问深度")
    intake_command.add_argument("--experience", choices=sorted(model.MODES), default="minimal")
    intake_command.add_argument("--method", action="append", choices=sorted(model.METHODS))
    commands.add_parser("lab-init", help="创建隔离试跑目录").add_argument("--lab", required=True)
    for name, help_text in (("install-plan", "预览隔离安装"),
                            ("install", "按用户确认安装生成件")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--lab", required=True)
        command.add_argument("--archive", required=True)
        if name == "install":
            command.add_argument("--confirm", required=True)
    running = commands.add_parser("run-installed", help="实际运行隔离安装件并检查新任务产物")
    running.add_argument("--lab", required=True)
    running.add_argument("--name", required=True)
    running.add_argument("--sha256", required=True)
    running.add_argument("--input", required=True)
    running.add_argument("--observation")
    for name in ("agent-plan", "agent-install"):
        native = commands.add_parser(name, help="预览或安装到用户指定的 Agent 技能目录")
        native.add_argument("--skills-dir", required=True)
        native.add_argument("--archive", required=True)
        if name == "agent-install":
            native.add_argument("--confirm", required=True)
    retreat = commands.add_parser("agent-retire", help="预览或移出经过核对的 Agent 技能目录")
    retreat.add_argument("--skills-dir", required=True)
    retreat.add_argument("--retired-dir", required=True)
    retreat.add_argument("--name", required=True)
    retreat.add_argument("--sha256", required=True)
    retreat.add_argument("--confirm")
    return parser


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        args = cli().parse_args()
        if args.command == "init":
            result = init(args)
        elif args.command == "restore":
            result = restore(args)
        elif args.command == "probe":
            result = probe(args)
        elif args.command == "intake":
            result = intake(args)
        elif args.command == "lab-init":
            result = packages.create_lab(args.lab)
        elif args.command == "install-plan":
            result = packages.plan_install(args.archive, args.lab)
        elif args.command == "install":
            result = packages.install(args.archive, args.lab, args.confirm)
        elif args.command == "run-installed":
            result = packages.run_installed(args.lab, args.name, args.sha256, args.input, args.observation)
        elif args.command == "agent-plan":
            result = packages.agent_plan(args.archive, args.skills_dir)
        elif args.command == "agent-install":
            result = packages.agent_install(args.archive, args.skills_dir, args.confirm)
        elif args.command == "agent-retire":
            result = packages.agent_retire(args.skills_dir, args.name, args.sha256, args.retired_dir, args.confirm)
        else:
            writable = args.command in {"configure", "case-add", "case-permission", "case-replace",
                                        "propose", "review", "maintain"} or (
                args.command in {"delete", "rollback"} and args.confirm is not None
            )
            with model.workspace(args.workspace, args.scope, writable) as state:
                result = operate(state, args)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError,
            sqlite3.Error, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        message = str(error) if isinstance(error, (model.Problem, ValueError)) and not isinstance(
            error, (UnicodeError, json.JSONDecodeError)
        ) else type(error).__name__
        print(json.dumps({"status": "blocked", "reason": message}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
