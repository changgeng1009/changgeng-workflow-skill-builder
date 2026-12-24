"""生成、校验、隔离安装与实际调用。"""
import hashlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import uuid
import zipfile
from pathlib import Path

from model import (
    active_cases, add_cases, case, case_coverage, checked_path, contract, current, distribution_ready,
    handoff, identifier, keys, require, rule, runnable, safe_data,
)
from runtime import (
    digest, parse, read_json, run_task, task_fields, task_view, validate_expr, verify, write_bytes_new, write_new,
)

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "resources" / "runtime.py"
RUNNER_LICENSE = ROOT / "resources" / "执行器分发许可.txt"
ARCHIVE_LIMIT = 3_000_000
NAMES = {"SKILL.md", "README.md", "LICENSE.txt", "MANIFEST.json", "scripts/run.py",
         "data/spec.json", "data/cases.json", "data/交付模板.md"}
LAB_MARKER = ".skill-builder-lab.json"
LEGACY_RUNTIME_SHA256 = {
    "30cf75eb614621b2ee2bde37c5b86d0a859c7e3e39d2c46a1d8afa2eb87188c4",
    "4a94cc051d079757c02f025547baba552e86c7eb99a78d627b1bbddf417db8f6",
}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")


def frontmatter(name, title, goal, version, generated=False):
    english = "Run the generated workflow against local task inputs." if generated else (
        "Learn reusable work rules and build a standalone, testable Agent Skill."
    )
    fields = {"name": name, "display_name": title, "display_name_en": (
        "Generated Workflow Skill" if generated else "Workflow Skill Builder"),
        "description": goal, "description_zh": goal, "description_en": english,
        "version": version, "author": "用户" if generated else "长庚"}
    return "---\n" + "\n".join(
        f"{key}: {json.dumps(value, ensure_ascii=False)}" for key, value in fields.items()
    ) + "\n---\n"


def pending_rights(state):
    blocked = []
    for item in current(state).values():
        if not item["shareable"] or any(
            not distribution_ready(state["sources"][ref]) for ref in item["source_ids"]
        ):
            blocked.append(item["id"])
    return blocked, [item["id"] for item in active_cases(state) if item.get("shareable") is not True]


def build_members(state, private):
    active = active_cases(state)
    rules = current(state)
    require(rules, "没有可生成的已生效规则")
    require({item["kind"] for item in active} == {"history", "holdout", "negative"},
            "生成前须有历史、留出和反例三种合成用例")
    spec = runnable(state)
    require("handoff" not in state["skill"] or "handoff" in spec, "交付模板仍引用未生效的规则")
    regression = verify(spec, active)
    require(not regression["failed"], "当前规则回归失败：" + "、".join(regression["failed"]))
    for rule_id in rules:
        require(case_coverage(spec, active, rule_id) == {"history", "holdout"},
                "规则缺少命中业务值的历史或独立留出用例：" + rule_id)
    restricted, restricted_cases = pending_rights(state)
    require(private or not (restricted or restricted_cases),
            "分发权待核，可替换材料或以 --private 验证。规则：" + "、".join(restricted)
            + "。用例：" + "、".join(restricted_cases))
    used_refs = sorted({ref for item in rules.values() for ref in item["source_ids"]})
    public_refs = {ref: f"s-{index:03d}" for index, ref in enumerate(used_refs, 1)}
    spec["rules"] = [
        {**item, "source_ids": [public_refs[ref] for ref in item["source_ids"]]} for item in spec["rules"]
    ]
    fields = task_fields(spec)
    projected = [{**item, "id": f"case-{index:03d}", "input": task_view(item["input"], fields)}
                 for index, item in enumerate(active, 1)]
    add_cases({}, projected)
    require(not verify(spec, projected)["failed"], "用例最小化后未通过回归，请更换独立合成用例")
    name = spec["name"]
    version = f"1.0.{state['head']}"
    title = state["skill"]["title"]
    header = frontmatter(name, title, state["skill"]["goal"], version, generated=True)
    runner = f'D:/授权技能/{name}/scripts/run.py'
    task_path = 'D:/授权任务/任务.json'
    result_path = 'D:/授权任务/结果.json'
    run_guide = f"""选择一个独立、获准读写的任务目录。把下列路径换成本次实际的绝对路径。
任务输入和结果保存在任务目录，输出应是尚未存在的文件。

```powershell
python -I -B "{runner}" run --input "{task_path}" --output "{result_path}"
python -I -B "{runner}" verify
```
"""
    skill = header + """# 运行工作流程

收到本技能的适用任务时，检查 [触发条件和规则](data/spec.json)。在用户授权的目录整理任务 JSON，
保留缺失字段。只依据本次输入和当前生效规则运行。发现缺值时向用户询问，获得新值后另写输入并重跑。

""" + run_guide + """
读取结果中的规则状态、缺失字段和交付值，再向用户报告。
没有脚本能力时，可按规则解释已知部分并说明未执行。
回归命令使用 [合成用例](data/cases.json)。
"""
    skill += f"""
交付时使用 [交付模板](data/交付模板.md)。若规格声明现有工具合同，先运行工具预检。

```powershell
python -I -B "{runner}" tool-info --input "{task_path}"
```

仅在宿主重新发现服务器与工具，
核对输入模式摘要、调用参数、明确的只读授权及资料流向后实际调用。
核对工具真实返回、业务作用域、错误状态和字段类型，再把所需字段填入预览的 observation 对象，
写入授权任务目录并以 `--observation "D:/授权任务/观察.json"` 参数运行，使用本次观察文件的绝对路径。
预检缺字段、工具不存在、参数冲突、用户拒绝或工具失败时，
记录受阻并询问用户。业务观察来自宿主，脚本回读该文件只证明结构与任务绑定。
回归中的 tool_fixture 是合成数据，禁止当作实际授权或工具证据。
"""
    readme = """# 独立执行说明

使用 Python 3.11 或更新版本，标准库足以运行。无需原生成器、联网或安装第三方依赖。

在独立任务目录创建单笔 JSON 对象，字段参照 `data/spec.json`。普通多笔任务可以传入数组。
"""
    readme += run_guide + """
回归命令校验历史、留出和反例。核对 `ok`、`needs_input`、`invalid`、`not_applicable` 等结果。
批处理请逐笔检查，单笔触发条件错误会保留为 `invalid`，其余行仍继续。金额与精确小数采用
十进制字符串，自动小数舍入须在规则中显式指定。

兼容 Agent 可按 `SKILL.md` 导入本目录。宿主的安装和首次调用需要该宿主自己的能力和用户授权。
"""
    template = ["# 交付模板", ""]
    if "handoff" in spec:
        template.extend([spec["handoff"]["title"], ""])
        for item in spec["handoff"]["fields"]:
            template.append(f"- {item['label']} · 从结果 handoff.fields 对应字段回填")
    else:
        template.extend([f"- {item['summary']} · 从结果 results.{item['id']} 回填" for item in spec["rules"]])
    template.extend(["", "记录需要补充的字段、跳过步骤和异常状态。", ""])
    rights = ("这是私用候选。请先核对标为待核的权利或更换材料，再生成个人使用版本。\n\n"
              if private else
              "用户保留独立创作的权利。随附执行器仅限个人非商业自用，禁止转发和销售。\n"
              "如另行加入第三方资料，请按原有许可和客户约定处理。\n\n")
    notices = []
    for ref in used_refs:
        terms = state["sources"][ref].get("distribution")
        if terms and terms["confirmed"]:
            notices.append("\n".join((public_refs[ref], "出处 " + terms["reference"],
                                      "许可 " + terms["license"], "署名 " + terms["attribution"],
                                      terms["notice"], "")))
    license_data = rights.encode() + RUNNER_LICENSE.read_bytes()
    if notices:
        license_data += ("\n\n第三方许可与署名\n\n" + "\n".join(notices)).encode()
    members = {"SKILL.md": skill.encode(), "README.md": readme.encode(),
               "LICENSE.txt": license_data,
               "scripts/run.py": RUNTIME.read_bytes(), "data/spec.json": json_bytes(spec),
               "data/cases.json": json_bytes(projected), "data/交付模板.md": "\n".join(template).encode()}
    manifest = {
        "format": 1, "name": name, "version": version, "revision": state["head"],
        "distribution": "private" if private else "allowed",
        "sources": [{"id": public_refs[ref], "method": state["sources"][ref]["method"],
                     "rights": state["sources"][ref]["rights"]} for ref in used_refs],
        "origins": {"SKILL.md": "用户规则及成果运行指引", "README.md": "成果运行说明",
                    "LICENSE.txt": "用户成果权利说明及独立执行器分发许可",
                    "scripts/run.py": "随成果分发的独立执行器",
                    "data/spec.json": "用户规则", "data/cases.json": "用户声明的合成用例",
                    "data/交付模板.md": "用户字段与规则"},
        "rights_pending": restricted,
        "case_rights_pending": [f"case-{index:03d}" for index, item in enumerate(active, 1)
                                if item["id"] in restricted_cases],
        "files": {key: {"sha256": sha(data), "bytes": len(data)} for key, data in sorted(members.items())},
    }
    return name, {**members, "MANIFEST.json": json_bytes(manifest)}, regression


def zip_bytes(name, members):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
        for key, data in sorted(members.items()):
            entry = zipfile.ZipInfo(f"{name}/{key}", date_time=(2026, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, data, compresslevel=9)
    blob = output.getvalue()
    require(len(blob) < ARCHIVE_LIMIT, "ZIP 须小于 3 MB")
    return blob


def load_members(blob):
    require(len(blob) < ARCHIVE_LIMIT, "ZIP 须小于 3 MB")
    with zipfile.ZipFile(io.BytesIO(blob)) as bundle:
        items = bundle.infolist()
        require(len(items) == len(NAMES), "生成件文件数不符")
        first = items[0].filename.split("/", 1)
        require(len(first) == 2, "ZIP 缺少唯一的技能目录")
        name = identifier(first[0])
        expected = {f"{name}/{path}" for path in NAMES}
        require({item.filename for item in items} == expected, "ZIP 文件路径不符合固定清单")
        require(sum(item.file_size for item in items) < ARCHIVE_LIMIT, "解压总大小须小于 3 MB")
        for item in items:
            kind = (item.external_attr >> 16) & 0o170000
            require(kind in {0, 0o100000} and not item.is_dir(), "ZIP 含非普通文件")
        members = {item.filename.split("/", 1)[1]: bundle.read(item) for item in items}
    return members, check_members(members, name)


def check_members(members, name):
    require(set(members) == NAMES, "生成件清单不完整")
    manifest = parse(members["MANIFEST.json"])
    keys(manifest, ("format", "name", "version", "revision", "distribution", "sources",
                    "origins", "rights_pending", "case_rights_pending", "files"))
    require(manifest["format"] == 1 and manifest["name"] == name, "发行标识不一致")
    require(manifest["files"] == {key: {"sha256": sha(value), "bytes": len(value)}
                                   for key, value in members.items() if key != "MANIFEST.json"},
            "生成件文件摘要不一致")
    runner_sha = sha(members["scripts/run.py"])
    require(runner_sha == sha(RUNTIME.read_bytes()) or runner_sha in LEGACY_RUNTIME_SHA256,
            "安装仅接受本生成器认识的执行器版本")
    spec = parse(members["data/spec.json"])
    keys(spec, ("name", "revision", "trigger", "rules"), ("handoff", "contract"))
    require(type(spec["revision"]) is int and spec["revision"] > 0 and spec["name"] == name
            and spec["revision"] == manifest["revision"], "执行规格标识或版本不一致")
    validate_expr(spec["trigger"])
    safe_data(spec["trigger"])
    require(isinstance(spec["rules"], list) and spec["rules"], "生成件没有规则")
    for item in spec["rules"]:
        rule(item)
    rule_ids = {item["id"] for item in spec["rules"]}
    require(len(rule_ids) == len(spec["rules"]), "生成件规则编号重复")
    if "handoff" in spec:
        handoff(spec["handoff"])
        require(all(item["rule"] in rule_ids for item in spec["handoff"]["fields"]), "交付模板规则不存在")
    if "contract" in spec:
        contract(spec["contract"])
    cases = parse(members["data/cases.json"])
    require(isinstance(cases, list) and cases, "生成件没有回归用例")
    for item in cases:
        case(item)
    require(not verify(spec, cases)["failed"], "生成件回归失败")
    return manifest


def put_members(root, members):
    for name, contents in members.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as stream:
            stream.write(contents)


def child(root, *args):
    return subprocess.run([sys.executable, "-I", "-B", "-X", "utf8",
                           str(root / "scripts" / "run.py"), *map(str, args)],
                          cwd=root, capture_output=True, encoding="utf-8", errors="replace", timeout=30)


def build(state, output, private):
    output = checked_path(output)
    require(output.suffix.lower() == ".zip", "输出文件须以 .zip 结尾")
    require(not output.exists(), "ZIP 已存在，请选择新文件名")
    name, members, expected = build_members(state, private)
    blob = zip_bytes(name, members)
    checked, manifest = load_members(blob)
    with tempfile.TemporaryDirectory(prefix=".wfsb-build-", dir=output.parent) as folder:
        staging = Path(folder)
        put_members(staging, checked)
        verification = child(staging, "verify")
        require(verification.returncode == 0 and parse(verification.stdout.encode()) == expected,
                "生成件独立进程的回归结果缺失或不符")
    write_bytes_new(output, blob)
    return {"status": "built_and_tested", "name": name, "revision": manifest["revision"],
            "sha256": sha(blob), "bytes": len(blob), "regression": expected,
            "distribution": manifest["distribution"], "rights_pending": manifest["rights_pending"],
            "case_rights_pending": manifest["case_rights_pending"],
            "output": str(output)}


def archive(path):
    source = checked_path(path)
    with source.open("rb") as stream:
        blob = stream.read(ARCHIVE_LIMIT)
    members, manifest = load_members(blob)
    return blob, members, manifest


def create_lab(path):
    root = checked_path(path)
    root.mkdir(parents=True, exist_ok=True)
    require(not any(root.iterdir()), "隔离试跑目录须为空")
    write_new(root / LAB_MARKER, {"format": 1, "id": uuid.uuid4().hex})
    (root / "skills").mkdir()
    (root / "runs").mkdir()
    return {"status": "lab_ready", "root": str(root)}


def lab(path):
    root = checked_path(path)
    marker = read_json(checked_path(root / LAB_MARKER))
    require(isinstance(marker, dict) and marker.get("format") == 1, "该目录未初始化为隔离试跑目录")
    require(checked_path(root / "skills").is_dir() and checked_path(root / "runs").is_dir(),
            "隔离目录结构不完整")
    return root


def plan_install(archive_path, lab_path):
    root = lab(lab_path)
    blob, _, manifest = archive(archive_path)
    key = sha(blob)
    target = checked_path(root / "skills" / f"{manifest['name']}-{key[:16]}")
    return {"status": "permission_required", "sha256": key, "target": str(target),
            "plan": digest({"pkg": key, "target": str(target), "lab": read_json(root / LAB_MARKER)["id"]})}


def install(archive_path, lab_path, confirm):
    receipt = plan_install(archive_path, lab_path)
    return apply_install(archive_path, confirm, receipt)


def apply_install(archive_path, confirm, receipt):
    require(confirm == receipt["plan"], "安装确认不匹配，请重新查看目标目录和摘要")
    blob, members, manifest = archive(archive_path)
    require(sha(blob) == receipt["sha256"], "候选包在确认后发生变更")
    target = checked_path(receipt["target"])
    if not target.exists():
        stage = Path(tempfile.mkdtemp(prefix=".install-", dir=target.parent))
        try:
            put_members(stage, members)
            write_new(stage / "INSTALL.json", {"sha256": receipt["sha256"], "name": manifest["name"],
                                               "manifest_sha256": sha(members["MANIFEST.json"])})
            try:
                stage.rename(target)
            except OSError:
                if not target.exists():
                    raise
        finally:
            if stage.exists():
                shutil.rmtree(stage)
    installed(target, receipt["sha256"])
    return {**receipt, "status": "installed", "entry": str(target / "SKILL.md")}


def agent_plan(archive_path, skills_dir):
    root = checked_path(skills_dir)
    require(root.is_dir(), "请指定已获准的 Agent 技能目录")
    blob, _, manifest = archive(archive_path)
    sha256 = sha(blob)
    target = checked_path(root / manifest["name"])
    if target.exists():
        require((target / "INSTALL.json").is_file(), "同名 Agent 技能已存在，请另选目录或按宿主原流程处理")
        installed(target, sha256)
    return {"status": "permission_required", "sha256": sha256, "target": str(target),
            "plan": digest({"action": "agent-install", "target": str(target), "archive": sha256})}


def agent_install(archive_path, skills_dir, confirm):
    return apply_install(archive_path, confirm, agent_plan(archive_path, skills_dir))


def retire_plan(skills_dir, name, archive_sha, retired_dir):
    identifier(name)
    skills = checked_path(skills_dir)
    root = checked_path(retired_dir)
    require(skills.is_dir() and root.is_dir() and root != skills and not root.is_relative_to(skills),
            "退回目录应为技能路径之外的独立目录")
    source = checked_path(skills / name)
    _, manifest = installed(source, archive_sha)
    require(manifest["name"] == name, "退回目录与原技能名称不一致")
    require(source.stat().st_dev == root.stat().st_dev, "退回目录须与原技能目录位于同一磁盘卷")
    target = checked_path(root / f"{name}-{archive_sha[:16]}")
    require(not target.exists(), "退回位置已存在，不会覆盖")
    receipt = {"status": "permission_required", "sha256": archive_sha, "source": str(source),
               "target": str(target)}
    return {**receipt, "plan": digest({"action": "agent-retire", **receipt})}


def agent_retire(skills_dir, name, archive_sha, retired_dir, confirm):
    receipt = retire_plan(skills_dir, name, archive_sha, retired_dir)
    if confirm is None:
        return receipt
    require(confirm == receipt["plan"], "退回计划已经变化，请重新核对")
    source = checked_path(receipt["source"])
    target = checked_path(receipt["target"])
    require(source.parent == checked_path(skills_dir) and target.parent == checked_path(retired_dir),
            "退回目录越界")
    source.rename(target)
    return {**receipt, "status": "retired"}


def installed(target, archive_sha):
    evidence = read_json(checked_path(target / "INSTALL.json"))
    require(evidence["sha256"] == archive_sha, "安装摘要不一致")
    actual = {path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file()}
    require(actual == NAMES | {"INSTALL.json"}, "安装目录文件有变动")
    members = {}
    total = 0
    for name in sorted(NAMES):
        path = checked_path(target / name)
        with path.open("rb") as stream:
            members[name] = stream.read(ARCHIVE_LIMIT - total)
        total += len(members[name])
        require(total < ARCHIVE_LIMIT, "安装目录大小超限")
    manifest = check_members(members, identifier(evidence["name"]))
    require(sha(members["MANIFEST.json"]) == evidence["manifest_sha256"], "安装件清单在安装后变更")
    return members, manifest


def verify_child(root, run_dir, members, ref, input_path, observation_path):
    data = read_json(checked_path(input_path))
    path = run_dir / "input.json"
    result = run_dir / "result.json"
    spec = parse(members["data/spec.json"])
    observation = read_json(checked_path(observation_path)) if observation_path else None
    expected = run_task(spec, data, observation)
    if observation is not None:
        expected["observation_sha256"] = digest(observation)
    write_new(path, data)
    copied_obs = run_dir / "observation.json"
    try:
        arguments = ["--input", path, "--output", result]
        if observation is not None:
            write_new(copied_obs, observation)
            arguments += ["--observation", copied_obs]
        proc = child(root, "run", *arguments)
    finally:
        path.unlink()
        copied_obs.unlink(missing_ok=True)
    require(proc.returncode == 0, "安装件子进程执行失败")
    require(result.is_file(), "安装件进程结束，但缺少结果文件")
    expected.update(input_sha256=digest(data), skill=spec["name"], revision=spec["revision"])
    actual = read_json(checked_path(result))
    require(actual == expected, "安装件产物未通过输入和版本复核")
    latest, _ = installed(root, ref)
    require(latest == members, "安装件在调用期间发生变更")
    fields = task_fields(spec)
    known = {digest(item["input"]) for item in parse(members["data/cases.json"])}
    tasks = data if isinstance(data, list) else [data]
    prior = [isinstance(task, dict) and digest(task_view(task, fields)) in known for task in tasks]
    rows = actual["items"] if actual["status"] == "batch" else [actual]
    complete = all(row["status"] == "ok" and any(result["status"] == "ok"
                   for result in row["results"].values()) for row in rows)
    coverage = "historical" if all(prior) else ("mixed" if any(prior) else "unseen")
    outcome = ("executed_incomplete" if not complete else {
        "historical": "replayed", "mixed": "executed_mixed", "unseen": "verified_new_task",
    }[coverage])
    return {"status": outcome, "regression_input": all(prior), "input_coverage": coverage,
        "items": [{"status": row["status"], "regression_input": known_input}
                  for row, known_input in zip(rows, prior, strict=True)],
        "skill": spec["name"], "revision": spec["revision"],
        "input_sha256": expected["input_sha256"], "archive_sha256": ref, "process_exit": proc.returncode,
        "result": str(result), "result_sha256": sha(result.read_bytes()), "result_status": actual["status"],
        "observation_sha256": actual.get("observation_sha256")}


def run_installed(lab_path, name, archive_sha, input_path, observation_path=None):
    identifier(name)
    require(isinstance(archive_sha, str) and len(archive_sha) == 64
            and all(char in "0123456789abcdef" for char in archive_sha), "须指定安装时记录的完整 ZIP 摘要")
    lab_root = lab(lab_path)
    root = checked_path(lab_root / "skills" / f"{name}-{archive_sha[:16]}")
    members, manifest = installed(root, archive_sha)
    require(manifest["name"] == name, "安装件名称不一致")
    run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=lab_root / "runs"))
    try:
        receipt = verify_child(root, run_dir, members, archive_sha, input_path, observation_path)
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        write_new(run_dir / "receipt.json", {"status": "failed", "archive_sha256": archive_sha})
        raise
    write_new(run_dir / "receipt.json", receipt)
    return receipt
