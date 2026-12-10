# Evaluate Agent 架构与提交范围

## 运行流程

```mermaid
flowchart TD
    A[目标仓库的 Issue 评论] --> B[DevStar 投递 Agent 事件]
    B --> C[解析请求并锁定源码提交]
    C --> D{运行方式}
    D -->|ProgramBench 评测| E[准备 submission.tar.gz]
    E --> F[在官方任务镜像调用官方评测器]
    D -->|生成测试| G[构建参考程序并收集输入线索]
    G --> H[迭代验证并收录稳定用例]
    D -->|复测| I[按收录规格构建候选和回放行为]
    F --> J[记录本地报告与结构化证据]
    H --> J
    I --> J
    J --> K[Bot 在原 Issue 回复一次]
    K --> L[回传结果评论 ID 和任务回执]
```

### 官方评测与源码打包

1. Agent 从请求参数、同仓库固定链接、Issue 交付记录或默认分支解析候选。优先级依次为 `/evaluate --commit`、当前评论中的固定提交链接、Issue 正文中的固定提交链接、最近一条带固定候选链接及 `candidate.json` 的较早评论、默认分支最新提交。请求带有多个不同的固定提交时，需要明确指定一个。
2. `task/manifest.json` 提供官方任务 ID 与可选的 `solution_dir`。执行 Agent 也可以在候选提交的 `candidate.json` 中记录 `task_commit`、`task` 和 `source_dir`。仓库可以配置源码目录，省略时按 `solution/` 或根目录解析。运行计划锁定候选和任务提交。
3. 从 Git 读取固定提交的源码，清理 tar 路径和文件模式，保留已有 `compile.sh`，或者从识别出的构建声明生成它。归档根目录为源码和 `compile.sh`，构建时生成 `./executable`。任务仓库已有合规提交包时，评测也能复用并校验它。独立 `pack` 命令会重新从源码打包，在官方镜像中验证构建。
4. 通过固定的 ProgramBench `1.2.5` SDK 执行官方测试，从 SDK 读取有效测试分支，并按固定官方快照的校验信息验证归档，并以官方有效测试记录统计通过数。使用本地 Docker 镜像 ID 运行并记录 registry digest。评测结果包含完整分数 `scored` 或不完整状态 `incomplete`。`summary.json` 保留失败项、缺失项和基础设施错误，原始结果留在 `evaluation.json.gz` 和各分支的 `junit/`。Issue 请求默认断网评测。

### 通用 CLI 用例生成与复测

- 从固定源码读取构建声明、README、帮助信息、man page、源文件中的选项和相关样例。Agent 从正常参数、错误参数、边界数据、文件输入与适用的多步交互中提出用例。配置模型时，会把必要的文档、帮助和用于补覆盖的源码片段发给配置的模型接口，模型只提出输入。
- 在独立的断网容器中运行参考程序，多次核对退出码、标准输出、标准错误、声明的文件状态。按照输入指纹、可观测差异、语义类别和可用的覆盖反馈去重及筛选，终检再次剔除不稳定用例。预期输出来自参考程序的实测行为。
- 初次请求最多运行 8 轮，续跑默认最多 24 轮。质量收录要求是至少 20 条稳定用例及 4 类行为。可测覆盖率时，Agent 尝试同时达到源码和可测分支的 75% 覆盖。初始发现的样例验证完毕后，连续两轮新增用例与覆盖收益很低时也可以停止。报告分别记录收录状态、覆盖率和停止原因。
- 收录后写入 `suite.json` 和 `evaluation-spec.json`，记录参考源码 SHA、构建配方、镜像 ID 和比较方式。后续复测复用这些约定，在同一工作目录规则下独立重建候选并逐项对比。续跑复核原套件，并记录被剔除与新收录的用例。初版收录范围为当前仓库的同一个 Issue。

## 官方任务按需缓存

官方入口首次使用时加载固定版本 SDK 的任务记录，读取镜像、有效分支与测试名称，并排除缺少完整源码提交的示例记录。通用 CLI 生成、复测及在线状态查询可独立于 SDK 任务加载。

首次评测或打包请求自动从固定 Hugging Face 快照查询所选任务的归档元数据。LFS 文件使用官方 SHA-256，普通 Git 文件使用包含 blob 头的 Git SHA-1。每个任务的元数据包含版本来源、SDK 任务信息、分支大小与校验值，原子写入 `metadata/<SDK版本>/<快照提交>/<任务ID>.json`。随后校验已有归档，按需补齐缺失或损坏的文件。下载与校验成功后再原子发布归档。

评测阶段仅读取缓存，并复核版本、任务、分支集合和文件校验值。结果记录测试快照及任务元数据文件的 SHA-256。CLI 的 `prepare` 可以主动预热缓存，`--cache-only` 检查完整资源是否就绪。常规 Issue 请求自动完成准备。将元数据、归档、锁定依赖缓存和所需镜像一起迁移即可离线使用。

升级官方任务范围时，同步更新 SDK 依赖版本和版本配置中的测试快照，并验证新任务资源。自建仓库继续使用自身收录的套件与评测规格。

## 初版边界

生成器处理有限时长的普通 CLI 调用，支持参数、标准输入、本地文件及最多三步的文件操作。输入来源包括仓库文档、帮助、源码选项、可提取的仓库样例、通用边界组合和模型建议。参考程序重复运行后产生预期输出，模型补充输入时也经过同一筛选流程。

终端交互、HTTP/TCP 服务、文件监听、合成 Git 历史及按领域编写的压缩、结构化格式、项目和二进制生成策略属于后续扩展范围。普通 CLI 仍可使用文档或模型提出的 JSON 等内容，也可通过 Base64 提交字节输入。测试规格只接受初版字段，带扩展字段的旧套件需要使用原实验版本或重新生成普通 CLI 套件。

官方 ProgramBench 评分通过其 SDK 和任务镜像执行。上述范围约束针对自主生成和自建套件复测。

## 代码布局

| 路径 | 职责 |
| --- | --- |
| `.devstar/` | Agent Card、仓库级订阅、启动脚本、控制器和通用构建镜像，以及 DevStar CI。 |
| `verification/devstar.py`、`runtime.py`、`issue.py`、`repository.py` | DevStar 事件、凭据和作用域、请求解析、固定提交抓取以及一次最终回写。 |
| `verification/source.py`、`submission.py`、`cli.py` | 归档检查、构建入口发现与注入、提交包构建验证、命令行入口。 |
| `verification/catalog.py`、`resources.py`、`official.py`、`worker.py`、`docker_io.py` | 官方目录、数据校验、SDK 调用、镜像与运行证据。 |
| `verification/repository_*.py`、`sandbox.py`、`probe_worker.py`、`suites.py` | 构建探测、测试输入生成、行为观测、筛选、套件封存和复测。 |
| `manifests/` | SDK 版本、官方数据集、固定快照、镜像标签及 Easy22 官方镜像摘要。 |
| `tests/`、`.github/workflows/` | 独立的合成测试夹具、回归测试与 GitHub CI。 |

`.devstar/entrypoint.sh` 直接启动随仓库发布的 Python 适配器。它通过 `agent-events/v1` 注册、轮询和发送心跳，声明 `agent-task/v1`、`one-shot` 和 `native-results/v1`。平台 Planner 使用 Agent Card 的 Markdown 描述。

任务以平台下发的 `task.instruction` 为准。适配器读取绑定的仓库、Issue 和 Git 基线，通过事件发放的 Bot 凭据在原讨论回帖，并把评论 ID 和任务绑定字段回传给 DevStar。重试时根据事件 ID 复用已发布的评论。旧平台的普通事件保留 ACK 回执路径。

## 部署和数据

- 在 DevStar Agent Team 添加 Agent Repository，填写本实现的 Git 地址和分支。在目标仓库配置模型连接，启用仓库级 Agent 后即可在 Issue 发请求。平台从 Dockerfile 自动构建控制器，Docker 自动创建声明的两个持久化卷。
- 当前配置使用 Linux Docker 执行节点并挂载 Docker socket。官方 SDK 使用 Linux/amd64 任务镜像，通用构建和探测使用低权限的断网临时容器与卷。平台需要允许模板声明的挂载；Kubernetes 后端尚未验证。DevStar 实例凭据和模型密钥由控制器持有。
- 首次评测自动拉取缺失任务镜像，从固定快照下载并校验任务测试归档。官方编译和测试默认经每轮自动创建的内部网桥和临时网关联网，测试插件版本由 `requirements-eval.lock.txt` 约束。显式离线模式使用锁定依赖缓存。资源下载通过锁与原子发布避免半成品被使用。
- `VE_DATA_DIR` 指向可写资源卷。Easy22 使用模板锁定的镜像摘要，候选或管理员配置的摘要必须一致。其他任务可通过 `image-pins.json` 指定同名官方镜像的 `@sha256` 引用，缺省使用版本配置的官方标签。报告记录实际镜像标识。
- `VE_STATE_DIR` 指向可写状态卷。每个事件写入 `repositories/<仓库 ID>/issue-<编号>/run-<事件 ID>/`，保存计划、报告、归档或生成套件。重复投递复用结果，Agent 重启后可继续同一 Issue 的套件。
- 生成测试时根据构建配方按需构建 `.devstar/Dockerfile.native` 中的 C/C++、Python、Go 或 Rust 工具链镜像，并以 Dockerfile 哈希区分缓存。目标项目仍需具备离线构建所需的依赖。特殊系统库、vendored 依赖或模块缓存可以通过 `VE_NATIVE_BUILD_IMAGE` 指定自备镜像。
- `prepare` 是可选的缓存预热与排查入口。完全离线节点需要预先迁移完整资源缓存和镜像；普通联网部署无需用户手工初始化资源卷。

## 初版提交内容

初版提交包含 Agent 代码、DevStar 配置、官方版本配置、依赖锁、合成单测和使用文档。官方测试归档、实验生成的套件、参考二进制、候选提交包、运行报告、模型凭据以及本地站点地址保存在 Git 以外。默认配置自动创建资源卷与状态卷。

ProgramBench 任务、评测器和测试数据沿用上游发布的实现。通用 CLI 测试探索、稳定性筛选和套件复测由 Evaluate Agent 实现。[ProgramBench 项目](https://github.com/ProgramBench/ProgramBench) · [锁定的测试快照](https://huggingface.co/datasets/programbench/ProgramBench-Tests/tree/5954a1957b5e0d770ec2c5523506abd212806315)
