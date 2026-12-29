# 环境配置优化（uv） · Spec

## 背景与目标

项目已经完成从 Conda 到 uv 的运行时迁移：`.venv` 使用 uv 管理的 Python 3.11.x，`.env` 的 `AUTO_TEST_PYTHON` 指向 `.venv\Scripts\python.exe`，依赖仍按 `requirements.lock.txt` 安装，启动、测试和锁核对门禁保持通过。当前要讨论并确定后续环境配置优化，使新工作站、现场机器和重建场景在**不安装 Conda** 的前提下，能够稳定创建、重建、核验同一套 uv 环境，并减少人工改路径、手工补依赖和网络差异带来的问题。

## 需求定义

### 已确认的环境基线

- 项目不使用 Conda；运行时环境为 uv 管理的独立虚拟环境，默认位于仓库根目录 `.venv`。
- 解释器固定为 Python 3.11.x；项目根目录 `.env` 的 `AUTO_TEST_PYTHON` 是唯一解释器来源，必须指向该虚拟环境的 `python.exe`。
- 依赖的唯一安装依据是 `requirements.lock.txt`；`requirements.txt` 只声明直接依赖，版本必须与锁文件一致；锁文件仍由 `tools/export_dependency_lock.py` 生成和核对。
- `launcher.py --check`、`tools/export_dependency_lock.py --check`、`tools/run_tests.py` 及仓库既有门禁保持现有语义，不因 uv 引入第二套命令或放宽门禁。
- uv 虚拟环境默认不带 pip；依赖安装使用 `uv pip install`，不要求也不应依赖 `python -m pip`。

### 已确认的优化方案

- 优化范围：**文档 + 一键环境准备脚本**，不引入 `pyproject.toml` + `uv.lock` 原生工作流。
- 一键脚本采用 **PowerShell**，放在 `tools/` 下（具体文件名在计划阶段确定）。
- 脚本支持镜像/离线参数：通过参数或环境变量传入 `UV_DEFAULT_INDEX` 等配置；文档说明常用镜像和离线 cache / wheelhouse 用法，不把单一镜像硬编码为唯一可用源。
- 测试依赖统一从 `requirements.lock.txt` 安装；`requirements-test.txt` 保留为历史/可选说明，不再作为独立安装入口。
- uv 版本策略：文档记录当前验证版本 `0.12.x` 及适用说明，不在脚本中强制校验。
- 清理冻结文件中残留的 Conda 文案（`tools/run_tests.py`、`tests/test_static_quality_gate.py` 等）；同步调整 `tests/integration/test_resume_flow.py` 的基线门禁并重验。

## 典型场景

- **新工作站首次安装**：执行环境准备命令后，自动创建 `.venv`、按 `requirements.lock.txt` 安装依赖、写入正确的 `.env` 解释器路径，并通过启动检查和锁核对。
- **现场机器重建环境**：删除或替换 `.venv` 后，能按文档或脚本重建同一套 Python 3.11 环境；锁文件内容不因重建发生变化。
- **无 Conda 的现场环境**：PATH 中不存在 Anaconda / Conda 条目时，Qt、matplotlib、pandas、PyVISA 相关能力仍能通过启动检查和 UI 层测试。
- **离线或受限网络**：有本地 uv cache 或 wheelhouse 时，能够不依赖公网完成安装；镜像策略不会硬编码为只适用于某一台机器。

## 范围与非目标

### 范围

- uv 虚拟环境创建、重建和验证的操作口径与辅助工具。
- `.env` 解释器路径的生成/写回方式。
- `requirements.lock.txt` 作为唯一安装依据的相关说明和防漂移措施。
- uv 版本、镜像、离线缓存等与环境准备有关的配置说明。
- 不依赖 Conda 的 PATH 清理和文档一致性。

### 非目标

- 不修改应用业务行为、依赖版本或测试断言。
- 不放宽现有运行时契约、依赖锁门禁和发布清单门禁。
- 本阶段不引入 `pyproject.toml` + `uv.lock` 的原生 uv 项目流程；如需要另立专项并重新评估。
- 不执行 Conda 卸载本身；卸载由用户决定和操作。
- 不实现、不提交，本轮只形成讨论结论和 Spec。

## 约束与保持项

- `.env` 仍是机器本地文件，不得提交；`.env.example` 只提供示例，不写死某一台机器的绝对路径。
- `.env` 的解释器路径保持绝对路径，符合现有运行时契约；相对路径会受工作目录影响，不作为默认方案。
- `requirements.lock.txt` 的严格格式保持不变：每行只能是 `包名==版本`；不手工编辑，不从 `pip freeze` 生成。
- `.venv` 保持在仓库根目录并继续被 `.gitignore` 忽略、被 `tools/compile_check.py` 排除；若改变位置必须同步调整验证方式。
- 不修改被现有集成门禁固定为 HEAD 的内容，除非同时按门禁要求完成基线调整与重验。
- 任何命令和文档不得重新引入对 Conda 环境名、`conda activate` 或 `python -m pip` 的必需依赖。

## 关键决策与理由

- **继续以 `requirements.lock.txt` 作为唯一依赖安装依据**：现有锁文件解析、环境核对、发布清单 SHA256 和运行时门禁都围绕该文件建立；改用 `uv.lock` 会引入两套锁和解析格式冲突，迁移收益不足以抵消风险。
- **Python 版本和解释器路径仍由 `.env` 统一约束**：这保证启动器、测试入口和发布清单使用同一解释器，不因 uv 的全局 Python 解析产生漂移。
- **`.venv` 使用仓库默认位置**：便于开发者识别和工具自动发现；已加入忽略和编译排除，不需要迁移到外部目录。
- **文档 + PowerShell 一键脚本**：覆盖新机安装和重建的主要手工步骤，同时保留可复制执行的文档命令；脚本比手工操作更能避免 `.env` 路径写错。
- **镜像/离线策略做成脚本参数并在文档说明**：不同现场网络条件不同，固定单一镜像会把项目绑死在某一个网络环境；参数化后既能统一流程，又能按现场替换源。
- **测试依赖统一只从锁文件安装**：避免 `requirements-test.txt` 与锁文件重复声明导致安装入口分叉或版本漂移；保留该文件仅作历史说明。
- **uv 版本只在文档记录 `0.12.x`**：记录当前验证版本和适用说明，不用脚本强制校验；避免脚本与 uv 版本过度耦合，同时让现场能判断兼容范围。
- **冻结 Conda 文案纳入本任务清理**：清理 `tools/run_tests.py` 等冻结文件中的 Conda 文案，必须同步调整 `tests/integration/test_resume_flow.py` 的基线门禁并重验，保留原有门禁强度，不减少测试方法数、不放宽基线。
- 以上决策的前提是现有运行时契约和门禁保持不变；若团队决定采用 uv 原生项目工作流或改变锁契约，需要重新讨论。

## 成功标准

- 新机器按确定的文档/脚本准备后，`tools/export_dependency_lock.py --check` 与 `launcher.py --check` 均返回 `0`。
- 在移除 Anaconda / Conda 相关 PATH 条目后，`launcher.py --check`、Qt offscreen 加载和 `tools/run_tests.py --layer ui` 仍通过。
- 环境重建不改变 `requirements.lock.txt` 内容（除非显式变更依赖），且不触发现有门禁基线。
- 文档中的环境准备命令可复制执行，不出现必须依赖 Conda 的步骤，也不需要手工猜测 `.env` 路径。
- 现场网络受限时，有明确的镜像或离线安装路径，不靠每次临时记忆操作。
- 文档/README 记录 uv `0.12.x` 的适用说明；环境准备命令按记录版本可执行。
- `tools/run_tests.py` 等冻结文件中的 Conda 文案已清理，`tests/integration/test_resume_flow.py` 的基线门禁已按新受验版本更新并通过，原有门禁强度不降低。

## 待决事项

无。一键脚本的具体文件名、参数命名和 `.env` 覆盖策略由计划阶段确定；冻结文案清理的基线调整按现有门禁要求执行并重验。

## 待调研问题

- 现场机器可用的 PyPI 镜像、代理或离线 wheelhouse 方案，以及 uv cache 的复用方式；结果会影响环境准备脚本的网络参数设计。
- 是否有除当前开发机之外的机器需要统一 `.venv` 位置或外部环境变量（如 `UV_PROJECT_ENVIRONMENT`）；结果会影响环境准备脚本的默认值。
