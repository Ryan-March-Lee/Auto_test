# Auto_test

本文件是仓库工程入口索引，只指向现有契约与入口；解释器、依赖、测试范围和启动参数以所链接的权威说明及工具输出为准。

- **运行时契约**：[docs/依赖与运行时契约.md](docs/依赖与运行时契约.md) 规定解释器、依赖锁定与统一命令口径；项目使用 uv 虚拟环境（默认 `.venv`），不依赖 Conda。
- **测试分层**：[AGENTS.md 的测试分层章节](AGENTS.md#pick-the-test-scope-from-the-change-surface) 说明按改动面选择测试范围、三级测试与证据边界；测试入口沿用现有 `tools/run_tests.py`。
- **启动帮助**：从仓库根 `.env` 读取 `AUTO_TEST_PYTHON` 指定的解释器，用该解释器执行 `launcher.py --help` 查看现有启动入口与帮助。
