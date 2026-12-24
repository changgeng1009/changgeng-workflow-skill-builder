# AI工作经验与技能生成器

**把重复工作教给 AI** · 个人版 1.0.3 · Python 3.11+ · 中文 Skill

从订单核对开始。给出一种正确结果、一个差错和一条例外，让助手提炼规则，再拿新订单验证。

## 从一个例子开始

1. 下载本仓库，完整解压到独立目录。请保留原有子目录和 [许可文件](LICENSE.txt)。
2. 让支持本地文件的 AI 助手读取 [SKILL.md](SKILL.md)，先只使用包内合成资料。运行脚本需要本机 Python 3.11 或以上。
3. 把下面这句话交给助手，按提示核对结果和产物。需要写入时，请单独指定练习目录。

> 请采访我，把一个常做的工作流程整理成 Skill，并用合成案例测试。

查看[工序交接示例](examples/工序交接.md)。具体操作取决于客户端支持的能力和你授予的权限。

## 使用与授权

本仓库限个人非商业自用，可私下改造，须完整保留所有原始代码注释、署名及许可。禁止转发、再分发或销售本体及改版，GitHub 条款明确允许的站内行为除外。详见[完整许可](LICENSE.txt)。

如需商用、团队部署或集成，请通过 [GitHub Issues](https://github.com/changgeng1009/changgeng-workflow-skill-builder/issues/new?title=商用授权咨询) 联系长庚，说明用途和使用范围即可。Issues 公开可见，请勿提交真实客户资料、账号或密钥。

## 详细说明

把一项重复工作整理成有出处的规则，生成可独立运行的 Skill。可以从一句话启动，也可以用文件和本地 Python 配置、测试及试装。使用 [技能入口](SKILL.md) 交给可读技能的 Agent。

## 从空目录运行商品演示

前提是已安装 Python 3.11 或更新版本。以下命令从生成器目录运行，PowerShell 7 中可把 `python` 换为本机 Python 的实际路径。将演示目录换成技能目录外实际获准使用的空目录。

~~~powershell
$workDir = 'D:/授权任务/经验生成演示'
New-Item -ItemType Directory -Path $workDir | Out-Null
$cli = '.\scripts\builder.py'
$scopeArgs = @('--workspace', (Join-Path $workDir '订单项目'), '--scope', 'demo-order')
python -B $cli init @scopeArgs --spec '.\examples\order-spec.json'
python -B $cli case-add @scopeArgs --input '.\examples\order-cases.json'
python -B $cli propose @scopeArgs --input '.\examples\order-proposal.json'
python -B $cli review @scopeArgs --id order-v1 --decision approve
$built = python -B $cli build @scopeArgs --output (Join-Path $workDir '订单技能.zip') | ConvertFrom-Json

$lab = Join-Path $workDir '临时宿主'
python -B $cli lab-init --lab $lab
$plan = python -B $cli install-plan --lab $lab --archive $built.output | ConvertFrom-Json
$plan | Format-List
~~~

核对上方目标和摘要，确认在该演示目录隔离安装后执行：

~~~powershell
python -B $cli install --lab $lab --archive $built.output --confirm $plan.plan
$run = python -B $cli run-installed --lab $lab --name $built.name --sha256 $built.sha256 --input '.\examples\order-new.json' | ConvertFrom-Json
Get-Content -LiteralPath $run.result -Encoding utf8
~~~

新订单数量 7、单价 8.25，申报 58，差额为 0.25。对同一份 ZIP，可在另一授权目录解压并直接运行生成件的 `scripts/run.py`。另有 [工序交接示例](examples/工序交接.md) 和 [MCP 接入说明](references/MCP接入.md)。

## 日常操作

- 查看工作区用 `status`，确认需要核对私用资料时再加 `--details`。用 `configure` 切换极简、引导和高级模式或学习审批方式。半自动新增须先由用户按 [授权模板](templates/assisted-policy.json) 核对规则边界并用 `configure --approval assisted --assist-policy 授权.json` 登记。用 `configure --assist-revoke 判断键` 撤回。
- 用 `propose` 提新规则，人工批准或拒绝用 `review`。旧规则更正需带当前版本摘要。重新提交同编号同内容会读回原状态。
- 用 `maintain` 进行回归、查重、检查冲突及来源复查期限，可以同次生成备份。
- 用 `backup` 私用导出，或用 `restore` 在空目录恢复。生成独立的个人副本使用 `build`，两者的数据范围不同。
- 用 `rollback --revision 旧版` 预览回退与新增用例影响。确认后加 `--confirm`。存在差异还需显式 `--allow-regression`，此时旧规则可查看或执行，发布前仍须通过当前用例。
- 用 `delete` 预览，核对作用域和摘要后加 `--confirm` 删除工作区记录。操作会一并移除活动规则、历史、案例和提案。已导出的私用备份与成果需按原位置单独管理。

完整格式与边界见 [学习与规则](references/学习与规则.md)、[运行与恢复](references/运行与恢复.md) 和 [个人使用许可](LICENSE.txt)。
