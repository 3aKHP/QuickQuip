<!-- Generated from docs/dev/workflow.md; do not edit -->

# QuickQuip 受托推进与并发执行规范

本文档定义 QuickQuip 在任务边界清晰时的**受托连续推进（SLD 体系）**、**部署前 CR（Pre-Deploy CR）**、**SubAgent 并行开发**、**多 PR 连续推进**与 **CI 依赖审计飘红处置（Audit Drift）**规则，面向负责执行、编排或审查任务的人类贡献者与 AI 协作者。

分支模型、六级变更分级、两级代码评审与发布生命周期见 [`branching.md`](branching.md)；版本号与 `dev.N` 批次约定见 [`versioning.md`](versioning.md)。

## 正交模型

QuickQuip 将“**质量门禁**”与“**操作授权**”拆分为两条完全正交的轴：

- **质量门禁轴（[`branching.md`](branching.md) 六级变更分级）**：决定某次变更必须通过哪些验证、测试与独立评审（Develop direct、Quick PR、Standard PR、Huge PR、Hot-Fix、Release）。
- **操作授权轴（本文 SLD 体系）**：决定在质量门禁全部通过的前提下，协作者是否有权连续执行提交、推送、开 PR、合入、打 tag 与生产部署。

任意变更分级（含 Huge PR、Hot-Fix 与 Release）均可与 SLD 权限组合使用。授予 SLD 权限**仅放开操作推进权，绝不降低或跳过对应分级的任何质量门禁**。

## SLD 受托推进体系

未获得显式 SLD 授权时，维持默认交互模式：每次 `commit`、`push`、开 PR、合并、打 tag 或生产部署均须等待维护者明确指令。当任务目标、范围与验收标准已明确冻结时，维护者可一次性授予以下权限或其组合：

| 权限 | 含义 | 覆盖动作 | 依赖关系 |
|---|---|---|---|
| **`SHIP`** | 交付与开单 | 在目标分支完成实现或发布准备 → 运行本级本地验证与前置独立评审 → `commit`、`push` 并开 PR（`Develop direct` 直接推至 `dev`），停在 PR Ready。 | 基础权限 |
| **`LAND`** | 门禁收口与落地 | 在全部必需门禁（CI 与对应级独立 CR）通过后，自主执行合并、打 tag、回灌与分支清扫等落地动作。 | 隐含 `SHIP` |
| **`DEPLOY`** | 生产部署 | 执行**部署前 CR（Pre-Deploy CR）** → 按当前目标形态部署到生产环境 → 完成线上健康与运行时版本核验。 | **与 `LAND` 正交**，可单独授予或与 `SHIP`／`LAND` 叠加 |

### 六级变更 × SLD 落地对照

| 变更分级 | `SHIP` | `LAND`（隐含 `SHIP`） | `DEPLOY`（独立正交） |
|---|---|---|---|
| **Develop direct** | 本地最小验证 → `commit` 并 `push` 到 `dev` | 同 `SHIP`（确认 `dev` CI 通过） | Pre-Deploy CR → 按需更新 `dev.N` → 部署至生产并核验健康与版本 |
| **Quick PR** | 建分支 → 实现与验证 → `commit`、`push`、开 PR | CI 全绿后 `--merge` 合入 `dev` → 清理短分支、拉齐 `dev` | Pre-Deploy CR（含未审代码高风险快检）→ 部署试运行或上线并核验 |
| **Standard PR** | 建分支 → 实现、验证与本地 Tier 1 独立 CR → `commit`、`push`、开 PR | 本地 Tier 1 CR 清零（含实质修复增量复核）且 CI 全绿 → `--merge` 合入 `dev` → 清理短分支 | Pre-Deploy CR → 部署试运行或上线并核验 |
| **Huge PR** | 本地专题计划 → 建分支实现（或拆分多个 Standard PR）→ 全量 Tier 2 Deep-CR → 开 PR | Deep-CR 与各拆分 PR 门禁全部清零且 CI 全绿 → `--merge` 合入 `dev` → 清理短分支 | Pre-Deploy CR → 部署试运行或上线并核验 |
| **Hot-Fix** | 从 `main` 建分支 → 最小修复、验证与 Tier 1 CR → 开 PR 到 `main` | 门禁全绿 → 合并到 `main` → 核对 `main` CI → 打 patch tag → 核对发行流水线 → 回灌 `dev` 并清理分支 | Pre-Deploy CR → 线上升级部署并核验健康与版本 |
| **Release** | 冻结版本、`CHANGELOG.md` 与文档 → 发布专项 CR 与完整检查 → 开 `dev`/`release/* → main` PR | 门禁全绿 → 合并到 `main` → 核对 `main` CI → 打正式 `vX.Y.Z` tag → 核对发行产物 → 回灌 `dev`、推进下一 `-dev.0` 并清理草稿 | Pre-Deploy CR → 线上正式版部署并核验健康、加载修订与运行时版本 |

常见授权组合示例：

- **仅 `SHIP`**：自动完成实现、本地 CR 与开 PR，停在 PR Ready 等待人工合入。
- **仅 `LAND`**：自动跑完整个 `dev` PR 队列并逐个合入 `dev`，不触碰生产环境。
- **`SHIP + DEPLOY`**：先将特性分支部署到生产试运行，验证真实线上表现后再由人工或后续 `LAND` 合入 `dev`。
- **`LAND + DEPLOY`（日常 `dev` 变更）**：先按序合入 `dev` 并确认 post-merge CI 通过，再统一执行部署前 CR 与生产升级（多 PR 队列在批尾聚合一次部署）。
- **`LAND + DEPLOY`（`Release`／`Hot-Fix`）**：采用合并前候选实机验证顺序（`Mergeable → DEPLOY → Merge → Tag & Back-merge`），先在生产环境验证候选分支，再合入 `main` 并签发不可变 tag，详见下方 [Release 与 Hot-Fix 的先部署后合并顺序](#release-与-hot-fix-的先部署后合并顺序)。
- **仅 `DEPLOY`**：对已合入或指定 SHA 的基线执行部署前 CR 与生产部署。

### Release 与 Hot-Fix 的先部署后合并顺序

当面向 `main` 的 `Release` 或 `Hot-Fix` 同时获得 `LAND` 与 `DEPLOY` 授权，且目标版本包含由服务端生产环境承载的改动时，按以下顺序执行，让可回滚的生产实机验证守卫不可变的公开 tag 与发行产物：

1. **Mergeable（合入就绪）**：候选分支（`dev`、`release/*` 或 `hotfix/*`）冻结目标版本 `X.Y.Z`、`CHANGELOG.md` 与文档，完成对应级独立 CR（发布专项 CR 或 Tier 1 CR）并清零 Blocking／Should-fix，且 PR CI 全绿。
2. **候选部署与实机验收（`DEPLOY`）**：完成独立 Pre-Deploy CR 后，直接从候选分支部署至生产环境，完成健康状态、运行时版本、受管配置修订与关键路径实机验收。
3. **合并至 `main`（`Merge`）**：实机验收全部通过后，保留 merge 历史合入 `main` 并确认 `main` CI 通过。
4. **签发与回灌（`Tag & Back-merge`）**：创建并推送 `vX.Y.Z` tag、核对 `release.yml` 公开产物（Windows 懒人包、Docker 镜像与 Release Notes）完整性，随后将 `main` 回灌 `dev`、按 [`versioning.md`](versioning.md) 推进开发版本并清理草稿与短分支。

配套约束：

- **树一致校验与免二次部署**：合入 `main` 后执行 `git diff --quiet <deployed_candidate_sha> main` 确认代码树逐字节一致；一致时无需对 `main` 重复部署，在交付汇总中同时记录候选部署 SHA、合并提交与 tag SHA。若合入前 `main` 新增提交导致树不再一致，须先同步 `main`、重过门禁并重新执行候选 `DEPLOY` 后再合并。
- **实机失败处置**：实机验证发现回归时，在候选分支直接修复、完成增量独立 CR 与 CI 检验后重新执行 `DEPLOY` 与实机验收，全部通过后再合入 `main`。若决定中止本次发布且生产已切至候选版本，须显式回滚生产环境至上一已发布版本，不让生产环境停留在未合入 `main` 的分支。
- **适用例外**：仅获 `LAND` 授权，或本次发布仅涉及不部署至服务端的纯客户端／Windows 改动时，按常规 `LAND` 顺序直接合并与签发。

### 作用域隔离与不可绕过红线

**作用域隔离**：每次 SLD 授权严格限定于当次明确指定的任务范围、目标分支与变更分级。

- 面向日常 `dev` 任务的 `LAND` 授权，**绝不自动外溢**到 `main` 分支、`Hot-Fix`、`Release` 或打 tag。
- 面向 `Hot-Fix` 或 `Release` 的 SLD 授权，须在维护者指令中**显式指定目标级别、目标版本与起始基线**（例如明确基于当前 `dev` 基线执行 `vX.Y.Z` 的 `Release` 并授予 `LAND + DEPLOY`）。授权生效后，协作者按完整对应门禁执行全链路，并在交付汇总中记录冻结 SHA、候选部署 SHA（如适用）、合并提交、tag SHA 与部署核验结果。

**硬红线（任何 SLD 授权均不可绕过）**：

- **质量门禁不可降级**：不得跳过或削弱本级必需的 CI、Tier 1 CR、Tier 2 Deep-CR、发布专项 CR 或 `DEPLOY` 必做的部署前 CR。
- **Git 历史与防线不可破坏**：禁止 `git push --force`、禁止 `--no-verify`、禁止 `--amend` 已推送提交、禁止 squash merge。
- **隐私与凭据边界不可越过**：禁止读取或提交 `.env`、`config/sensitive_words.toml`、私钥、真实群号／QQ 号或未脱敏私有诊断原文至公开路径、commit、PR 或 Issue。
- **未决高危风险必须停步**：遇到未预批准的不可逆数据库迁移缺少备份窗口、部署后健康／版本核验失败（严禁盲目强行覆盖回滚运行库）、评审出现未决架构或安全 Blocking 争议，或计划内非 Huge 任务意外触发 `deep-cr-trigger.sh` 的 Huge PR 门槛时，立即熔断停步、保留现场并汇报。

## 部署前 CR（Pre-Deploy CR）

执行 `DEPLOY` 前，必须由**未参与当次实现的独立只读审查者**完成一轮部署前 CR。部署前 CR 聚焦生产运行态与可回滚性，与代码 CR 互补；执行入口见 `.agents/skills/quickquip-cr/SKILL.md` 与 `.claude/agents/quickquip-cr-reviewer.md`。

### 必查四项

1. **构建与版本干净度**：目标分支与精确 SHA 符合预期；工作树及上传清单不含未预期脏改动与构建残留（如 `*.egg-info`）；明确版本号策略——合并前特性分支试运行默认不修改 `dev` 版本号，仅记录构建 SHA；`dev` 合入后部署按需递增 `dev.N`；`Release`／`Hot-Fix` 候选及正式部署使用已冻结的正式版本 `X.Y.Z`。
2. **存储、配置与可回退性**：核查是否引入数据库 Schema 迁移、新配置键或默认行为变化；确认若本次上线异常切回上一生产发行版时，是否可无损回退，以及回退前是否需要清理新增配置键或恢复数据库备份。存在不可逆迁移且尚未停服备份时，直接判为 Blocking。
3. **环境与依赖契约**：核查 Python 依赖、系统工具、Dockerfile、Compose 模板、卷挂载与环境变量变化，确认生产部署配置与当前代码契约一致。
4. **部署后可观测验收点**：列出部署完成后必须现场核验的指标（容器健康状态、进程实际加载的版本号、受管配置修订号及启动日志无异常）。

### 与代码 CR 的衔接

- 目标提交**已通过本轮 Tier 1／Tier 2 代码 CR 或发布专项 CR，且无新增未审提交**：Pre-Deploy CR 聚焦上述四项运维与回滚边界即可。
- 目标提交**未经代码 CR**（例如 Quick PR 直接上生产，或合并前特性分支试运行）：Pre-Deploy CR 同时覆盖高风险边界的代码快检（协议处理、持久化、敏感词出口、群隔离、Web 鉴权与部署脚本）。

评审输出统一包含 `Blocking`、`Should-fix`、`Nits`、`Verified claims` 和 `Not verified`，**0 未解 Blocking 方可执行部署**。若合并前试运行发现回归，立即记录日志证据并在可逆前提下切回上一发行版，严禁带着已知回归继续 `LAND`。

## SubAgent 并行开发规范

当单个任务或批次拆分为多个相对独立的编码子任务时，可并行派发多个编码 SubAgent，但必须遵守以下写集与集成纪律：

1. **写集互不相交**：开工前由主协调 Agent 明确每个 SubAgent 的目标文件集合与接口契约。共享热点文件（如 `prompting.py`、`service.py`、`config_document.py`）禁止多路并发修改，改走串行。
2. **独立工作区隔离**：每个编码 SubAgent 必须独占独立工作区（`git worktree` 或隔离分支工作区），禁止多个写 Agent 共用同一工作目录。
3. **权责收口**：编码 SubAgent 仅负责实现代码与编写／运行定向测试，**禁止擅自 `push`、开 PR、合并或修改目标写集外的文件**。Git 分支集成、冲突消解、跨模块验证、提交推送与 PR 操作由主协调 Agent 统一执行。
4. **派生与汇总产物单点生成**：`skills.example/self-docs/references/`、`docs/dev/llm-configuration.openapi.json` 及本地 changelog 草稿汇总等易冲突产物，由主协调 Agent 在集成阶段统一生成与校验，不交由多个编码 SubAgent 并发覆盖。
5. **独立评审铁律**：参与编码的 SubAgent 不得审查自身或同批次的集成结果；所有独立 CR 统一交由未参与编码的只读 SubAgent 执行。

## 多 PR 连续推进规范

当一次迭代包含多个边界清晰的 PR（如同一版本系列的一组小步修补与加固）时，按书面队列连续推进：

### 1. 书面队列前置

开工前在本地私有工作区建立本次队列计划，逐项写明：主要意图、目标分支名、依赖关系（无依赖或依赖的前置 PR）、预估变更分级与验收命令。

### 2. DAG 编排与合入秩序

- **依赖链严格串行**：共享热点文件或存在代码依赖的 PR 必须等前置 PR 合入 `dev` 后，再从最新 `origin/dev` 创建分支。
- **独立 PR 并行开发、顺序合入**：写集零交集的独立 PR 可并行编码、验证与开 PR；在 `LAND` 授权下合入 `dev` 时仍逐个按序 `--merge` 并拉齐 `dev`，防止并发合并触发派生文件冲突或跨 PR 回归。
- **授权与队列联动**：仅获 `SHIP` 时，可并行将无前置依赖的 PR 推进至 PR Ready 后停步；获 `LAND` 后，可跨过依赖节点连续推完整个队列。
- **`DEPLOY` 批尾聚合**：多 PR 连续推进叠加 `DEPLOY` 时，在整批（或指定阶段）全部合入 `dev` 且 post-merge CI 通过后，统一执行一次 Pre-Deploy CR、按需 bump `dev.N`、生产部署与健康核验（计划中明确要求单 PR 试运行的除外）。

### 3. 进度账本与故障隔离

- 每完成一个 PR，在本地队列计划中回写状态、PR 编号、合并 SHA、CR 结论与验证结果；整批收尾后汇总输出总账。
- **熔断条件**：任一 PR 出现以下情形即触发该 PR 熔断——计划外意外触发 Huge PR 门槛、独立 CR 出现需人类裁决的架构／安全分歧、CI 或测试连续两轮修复后仍失败、命中需要维护者决策的 CI 依赖审计飘红（见下方 [CI 依赖审计飘红处置](#ci-依赖审计飘红处置audit-drift)）、出现不可自动消解的 Git 冲突，或远端网络操作连续失败超过 3 次。
- **默认隔离策略（只冻结失败链）**：某 PR 触发熔断时，**立即冻结该 PR 及其全部下游依赖 PR**，完整保留工作分支、日志与阻塞摘要供人工接管；队列中与失败链**完全无依赖且文件写集无交集**的其余独立 PR，继续按既定 SLD 授权推进至完成（若维护者显式要求整批连坐停步，则按指令全队列暂停）。

## CI 依赖审计飘红处置（Audit Drift）

CI 中的依赖漏洞审计门禁（`.github/workflows/_tests.yml` 中的前端 `pnpm audit --prod --audit-level=high` 与 Python 生产锁 `pip-audit`）将本地锁文件与持续增长的在线漏洞公告库比对。新公告发布后，未改动任何依赖的 PR 也可能突然在审计步骤变红。

### 1. 三类飘红分流

遇到审计步骤失败时，先按以下三类判定成因，禁止盲目重跑 CI 或把依赖升级塞进无关业务 PR：

| 类型 | 判定条件 | 处理路径 |
|---|---|---|
| **扫描服务／网络异常** | 公告源、Registry 或扫描工具返回网络／服务端错误，无有效漏洞报告 | 仅此类允许重试；严禁将空报告或跳过结果视作审计通过 |
| **本 PR 引入的依赖漏洞** | PR 差异改动了依赖声明或锁文件（`frontend/package.json`、`frontend/pnpm-lock.yaml`、`requirements*.txt`、`pyproject.toml`） | 归属本 PR 自身责任，在当前 PR 内直接修复 |
| **审计库漂移（Audit Drift）** | PR 未改动任何依赖或锁文件、同一锁文件此前通过审计、命中的 GHSA／CVE 发布晚于锁文件最后更新时间 | 漏洞库单调递增，重跑 CI 不会恢复；按下方独立 Fix Forward 或例外豁免流程处理 |

### 2. 标准处置：独立 PR Fix Forward

审计门禁保持阻塞，采用独立的定向修复 PR 先合入 `dev` 以解阻整条流水线：

1. **分诊评估**：核实 GHSA／CVE 编号、严重度、直接或传递依赖链，以及受影响代码是否落入生产运行路径（运行时依赖 vs 仅构建／开发依赖），形成真实风险判断。
2. **独立修复分支与 PR**：新建 `chore/deps-patch-<package>` 分支，严禁将依赖修补混入在途业务 PR 或扩大业务 PR 范围。
   - **前端（pnpm）**：直接依赖按常规升级 `frontend/package.json`；传递依赖通过 `frontend/package.json` 的 `pnpm.overrides` 钉住已修复版本并重新生成 `frontend/pnpm-lock.yaml`。验证 `pnpm --dir frontend audit --prod --audit-level=high`、`type-check`、`test` 与 `build`。
   - **Python 生产锁（`requirements-prod.txt`）**：使用固定锁编译流程定向升级受影响包并更新生产锁文件，验证哈希安装、依赖一致性（`scripts/ci/check_prod_lock.py`）、`pip-audit` 审计与受影响测试集。
3. **提交信息与解阻**：Commit 正文写明 GHSA／CVE 编号、依赖链、可达性评估与验证清单。修复 PR 合入 `dev` 后，在途业务 PR rebase 或重跑 CI 即可恢复绿灯。

### 3. 例外豁免路径（Waiver）

仅当上游尚无补丁版本，或补丁包含破坏性大版本变化无法快速采纳时，才允许走临时豁免：

1. **禁止弱化整条门禁**：不得将 CI 审计步骤改为 `continue-on-error`，也不得跳过未改动锁文件的审计检查。
2. **按精确公告 ID 豁免**：仅对单条已分诊公告启用精确忽略（前端通过 `frontend/package.json` 的 `pnpm.auditConfig.ignoreCves` 忽略 CVE 或 `pnpm.auditConfig.ignoreGhsas` 忽略 GHSA，Python 通过 `pip-audit --ignore-vuln <ID>`）。
3. **强制留痕与到期复核**：在 commit、PR 说明与维护记录中明确登记公告 ID、适用性／不可达证据、适用平台或部署范围、负责人及**明确的复核到期日**。到期前必须重新分诊——补丁可用即采纳并移除豁免，禁止静默续期。

### 4. 与 SLD 及 Release 门禁的联动

- **SLD 无人值守边界**：在 SLD 模式下识别到 Audit Drift 时，严禁将依赖改动混入当前业务 PR。任何**例外豁免（Waiver）**或**破坏性大版本升级**属于安全边界决策，必须立即熔断停步交由维护者拍板；无破坏性的单包补丁 Fix Forward 默认同样先停步汇报分诊结论，仅当维护者显式授予依赖修补授权时，才可自主切出独立 `chore/deps-patch-*` PR 先合入 `dev` 并继续队列。
- **Release 硬红线**：任一依赖审计门禁为红，或存在已过复核到期日的豁免时，禁止创建 Release tag；发布准备期遇到 Audit Drift 须先走独立修复 PR 并合入候选范围。
