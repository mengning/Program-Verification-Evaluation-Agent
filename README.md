# Evaluate Agent

Evaluate Agent 是 DevStar Agent Team 的仓库级 Agent。它可以从候选源码自动准备 `submission.tar.gz`，运行 ProgramBench 官方测试，也可以从一个 Linux CLI 仓库生成行为测试，供同一个 Issue 后续复测。

## 初版支持范围

测试生成面向能离线构建、通过命令行参数、标准输入或本地文件完成有限操作的 Linux CLI 程序。支持文本与字节输入、退出码与输出比较，以及最多三步的文件操作和文件状态检查。模型根据文档和覆盖反馈补充输入，参考程序实测产生预期结果。

终端按键与屏幕交互、持续运行的网络服务、文件监听、专用压缩与格式策略属于后续扩展范围。例如 cmatrix 可通过 ProgramBench 官方评测入口评分，其交互式界面的自主测试生成需要终端扩展。历史实验套件若使用这些扩展字段，会在加载时报告不支持。

## 在 Issue 或 PR 中使用

将 Evaluate Agent 作为独立 Agent 导入 DevStar Agent Team，并在目标仓库启用。仓库成员可以在 Issue 中直接发请求。

代码交付后，在同仓开放的 PR 评论 **@evaluate-agent 帮我评测当前 PR**。Evaluate 通过 DevStar 确认 PR 和触发时的头提交，执行评测并在该 PR 回帖。普通 PR 可使用仓库的任务清单，或在评论中用 `/evaluate <任务 ID>` 选任务。后续提交可由具有 PR 读写能力的任意 coding Agent 更新，再在同一个 PR 触发复评。

| Issue 评论 | Agent 执行的操作 |
| --- | --- |
| `@evaluate-agent 帮我评测` | 识别任务与候选提交，准备提交包，调用官方评测器。通用仓库已有收录套件时，会复测候选。 |
| `@evaluate-agent 生成测试用例` | 锁定源码，构建参考程序，迭代生成并验证 CLI 行为测试。 |
| `@evaluate-agent 继续迭代` | 复核并扩充同一 Issue 已收录的套件。 |
| `@evaluate-agent 用生成的用例复测` | 用同一 Issue 的套件和固定构建规格重建、测试候选。 |

把目标仓库中候选源码的固定提交链接放在请求中，可以指定本次评测版本。也可以显式使用 `@evaluate-agent /evaluate --commit <完整提交 SHA>`。运行结束后，Bot 在 Issue 中发布一条结果，包含评测状态与候选 SHA。

评测有失败时，回帖按参数、输出、退出状态等归纳差异，列出代表性断言和复查方向。回帖的 `failure-analysis.zip` 包含每条失败用例的 Markdown 和 JSON 证据，`junit/` 保留有失败记录的分支原始 JUnit。ProgramBench 的结构化反馈绑定当前讨论、任务、候选提交及附件 SHA-256。评测不完整时，报告注明环境异常和未执行的用例，附件的 `logs/` 保留可取得的构建和运行日志，修复前可针对同一候选发起复评。

### 选择 ProgramBench 任务

只有原始源码的 Easy22 仓库可以直接在 Issue 调用 DSH。等 DSH 回帖后，在同一 Issue 评论 `@evaluate-agent 帮我评测这次交付的源码`。Evaluate 校验回帖中固定的候选提交与当前 PR 一致，使用交付清单的任务 ID 和镜像摘要。已有项目也可通过默认分支的 `task/manifest.json` 指定任务和候选源码路径。

```json
{
  "schema_version": 1,
  "task_id": "abishekvashok__cmatrix.5c082c6",
  "solution_dir": "solution"
}
```

省略 `solution_dir` 时，Agent 优先选 `solution/`，其次选仓库根目录。使用 `"."` 可以明确选择根目录。也可以用 `@evaluate-agent /evaluate <任务 ID>` 指定目录中的任务。

## 命令行

使用 Python 3.12 和 Docker Engine。在 Agent 仓库根目录运行以下示例。`catalog` 从已安装的固定版本 ProgramBench SDK 读取任务列表。`pack` 和 `evaluate` 会自动准备所需资源。`prepare` 是可选的缓存预热和检查命令。

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt

python -m verification.cli catalog cmatrix
task=abishekvashok__cmatrix.5c082c6
python -m verification.cli --data .data pack "$task" /path/to/candidate-repo --out .state/pack
python -m verification.cli --data .data evaluate "$task" .state/pack/submission.tar.gz .state/grade
```

`manifests/programbench.json` 保存 SDK 版本、测试数据集、快照提交和镜像标签。`manifests/task-images.json` 锁定与 DSH 共用的 Easy22 官方镜像摘要。每个任务的校验信息按需写入 `.data/metadata/<SDK版本>/<快照提交>/<任务ID>.json`，测试归档位于 `.data/blobs/<任务ID>/tests/`。

首次评测会联网获取所需任务的镜像、固定测试快照及锁定的评测依赖，后续校验并复用缓存。`prepare "$task" --cache-only` 可用于检查已有缓存。完全离线部署需要提前准备并迁移完整缓存。

`pack` 归档 Git 中已提交的文件。可选 `--commit <完整提交 SHA>` 和 `--source-dir <目录>`。已有 `compile.sh` 会保留。常见 Make、CMake、configure、Go 和锁定的 Cargo 项目可以从构建声明生成 `compile.sh`。独立打包时在隔离任务镜像构建并检查 `./executable`。

默认每轮官方打包、编译和测试会自动创建内部网桥、临时 HTTP(S) 网关及 DNS 与依赖约束文件。节点可用标准 `HTTPS_PROXY` 或 `VE_UPSTREAM_PROXY` 接入其出口，也可用 `VE_EGRESS_PROFILE` 指向管理员挂载的只读网关配置。`VE_NETWORK_MODE=offline` 启用隔离运行和已准备的依赖缓存。联网时保留 ProgramBench 1.2.5 的评测流程和断言，并停用其编译期间的 DNS 黑洞。结果记录被测提交、官方测试快照、Docker 网络和 HTTPS 探测。

固定快照的 `pingu` DNS 错误用例要求显示 `10.0.0.2:53`。Evaluate 在对应测试容器的回环接口提供该地址，并转发到本轮的公网 DNS 网关。容器内的地址和探测状态写入评测记录。

HTTP 任务的回环服务与保留的 `.invalid` 域名由容器直接处理，分别保留回环连接和 DNS 查询的实际结果。

联网评测在候选编译之后安装约束文件锁定的 `pytest`、`pytest-timeout` 和 `libtmux`，再启动各官方分支。这样分支可使用兼容的 pytest 插件版本，且保留原测试脚本和断言。

pytest 的长参数标识使用 `parametrize_long_str_id_strategy=legacy`，使 JUnit 中的标识与固定快照中的 `tests.json` 一致。报告记录使用的标识策略。

`profile.json` 的可选 `go_cache_tasks` 可指定需要预热 Go 标准库的任务 ID。SDK 编译容器使用实际测试工具链生成标准库缓存，并由同轮各测试容器继承。评测记录保留预热状态、工具链版本和官方超时设置对应的原始结果。

## DevStar 部署

在 DevStar Agent Team 中为目标仓库启动逻辑 Agent 实例。模板适配 #536 的 `agent-task/v1`，使用 `one-shot` 模式处理一次委托，并用事件下发的 Bot 凭据回帖。

接入步骤如下。

1. 在 Agent Team 添加本仓库的 Git 地址和包含实现的分支，导入 Evaluate Agent。
2. 在目标仓库保存可用的模型连接，然后启用该 Agent。
3. 在 Issue 评论 `@evaluate-agent 帮我评测` 或 `@evaluate-agent 生成测试用例`。

DevStar 根据 `.devstar/devcontainer.json` 自动构建控制器镜像并挂载持久化卷。Agent 在首次请求时自动准备资源，用户无需运行 `prepare`、手工构建镜像或复制测试数据。首次请求包含下载和构建时间；后续请求复用缓存。普通 CLI 生成会按识别出的构建方式准备 C/C++、Python、Go 或 Rust 构建镜像。

部署要求 Linux Docker 执行节点允许控制器访问 Docker socket，支持隔离桥接和多网络连接，并允许拉取镜像、依赖和官方测试数据。Kubernetes 等其他执行后端需要相应的 Docker 执行能力适配。通用仓库自建套件沿用离线隔离构建，可用 `VE_NATIVE_BUILD_IMAGE` 提供特殊依赖；ProgramBench 官方流程的构建默认联网。

`program-verification-data` 卷缓存官方资源，`program-verification-state` 卷保存运行结果和已收录套件。保留状态卷后，Agent 重启仍可复测同一 Issue 的套件。平台注入站点地址和凭据；特殊网络环境可用 `VE_PLATFORM_URL` 覆盖站点地址。

源码选择顺序、生成质量规则与文件说明见 [架构与提交范围](docs/architecture.md)。

## 本地校验

```bash
python3 -m unittest discover -s tests -v
```
