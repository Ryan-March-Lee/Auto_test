# Auto_test

本文件是仓库工程入口索引；解释器、依赖、测试范围和启动参数以所链接的权威说明及工具输出为准。

- **运行时契约**：[docs/依赖与运行时契约.md](docs/依赖与运行时契约.md) 规定解释器、依赖锁定与统一命令口径；项目使用 uv 虚拟环境（默认 `.venv`），不依赖 Conda。
- **测试分层**：[AGENTS.md 的测试分层章节](AGENTS.md#pick-the-test-scope-from-the-change-surface) 说明按改动面选择测试范围、三级测试与证据边界；测试入口沿用现有 `tools/run_tests.py`。
- **启动帮助**：从仓库根 `.env` 读取 `AUTO_TEST_PYTHON` 指定的解释器，用该解释器执行 `launcher.py --help` 查看现有启动入口与帮助。
- **准备环境**：在仓库外也可运行 `powershell -NoProfile -ExecutionPolicy Bypass -File "<仓库路径>\tools\prepare_environment.ps1"`。脚本使用 uv 管理的 Python 3.11 和 `requirements.lock.txt`，更新本机 `.env` 并核对锁与启动器；重建前会保留旧环境备份。
- **网络受限**：`-IndexUrl` 覆盖 `UV_DEFAULT_INDEX`；`-CacheDir` 指定已存在的 uv 缓存；`-Offline` 禁用网络与 Python 下载；`-Wheelhouse` 从本地 wheelhouse 安装并隐含离线。离线准备仍需已有 uv 托管 Python 3.11。现场镜像与离线介质可用性以目标机器实测为准。

uv `0.12.x` 是当前记录的适用范围，开发机核查版本为 `0.12.6`；脚本不强制 uv 版本。
