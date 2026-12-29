# Agent Execution Rules

## Python Environment

This project must use the Python interpreter configured in the repository-root `.env` file:

```text
AUTO_TEST_PYTHON=<repository-root .env value>
```

The project uses a uv-managed virtual environment (default `.venv`) and does not require Conda. `.env` is machine-local and is the single source of truth for the absolute interpreter path; never assume a drive or Anaconda install location from another machine. Do not use base/system Python, a bare `python` command, or a different interpreter path for project commands. Agent/tool processes may not inherit an activated virtual environment, so read and verify `AUTO_TEST_PYTHON` from `.env` before running project commands.

The interpreter must be the Python 3.11.x series. Dependencies come from `requirements.lock.txt` (pinned, including transitive packages). Details: `docs/依赖与运行时契约.md`. To prepare or rebuild the environment use `uv venv --python 3.11 .venv` and `uv pip install --python .venv\Scripts\python.exe -r requirements.lock.txt`, then write the resulting `python.exe` absolute path into `.env`. Do not install dependencies at runtime and do not run bare `pip install <package>` into this environment. Never hand-edit or `pip freeze >` the lock file: change dependencies, then regenerate it with `tools/export_dependency_lock.py` and run the full test suite.

## Commands

Run tests through the repository runner:

```powershell
$python = ((Get-Content .env | Where-Object { $_ -match '^AUTO_TEST_PYTHON=' } | Select-Object -First 1) -replace '^AUTO_TEST_PYTHON=', '').Trim().Trim('"').Trim("'")
if (-not (Test-Path -LiteralPath $python)) { throw "Configured Python interpreter not found: $python" }
# 先按改动面选层（纯 UI 用 --layer ui，接线子集见下文）；全量默认使用 fast
& $python tools/run_tests.py
# --fast 与 --serial 是互斥备选：前者与默认等价，后者复现原串行；不要同时运行
```

Local verification evidence and raw logs belong in the Git-ignored `artifacts/` tree, never in the business `test_results/` or `runs/` trees. Use a fresh output location per run and per reviewer. For test logs, prefer:

```powershell
& $python tools/run_tests.py --evidence pg05/F6/execution
```

The runner prints the unique output path and records stdout, stderr, each step's exit code, runtime, and overall status there. For other commands, use `& $python tools/run_logged.py --group pg05/F6/review -- $python launcher.py --check`. Both tools record command arguments, so keep secrets out of the command line. Capture tools accept a fresh `--output` directory under `artifacts/` or outside the repository. When replaying old instructions, map `test_results/pg05/` to `artifacts/pg05/` and `test_results/parity/` to `artifacts/parity/` with a fresh run directory.

Keep process evidence while execution, acceptance, recovery, or planned result reuse depends on it. During `/收尾`, remove task-specific evidence once it has no remaining use, even for unfinished work if it can still be resumed and verified. Preserve evidence of unresolved failures, user materials, business data, and shared or unidentified content. Never clear shared directories wholesale.

The runner resolves the interpreter from `.env`, puts the environment runtime directories on `PATH` (Qt and matplotlib DLLs load lazily), runs the in-memory compile check and the dependency-lock check, then the selected scope. Full offline scope (no argument or explicit `--layer offline`) uses the fast scheduler: two pre-checks run first, then up to four unittest processes run concurrently. Explicit `--fast` is equivalent; `--serial` keeps the original serial full order; `--parallel` remains the separate pytest-xdist path (the non-integration portion runs under xdist, then serial follow-up modules and every integration module run in their own processes). Compile or dependency-lock failure stops before any test process starts. In fast mode the first failing test step stops new dispatch, waits for already-running children to exit, and keeps each step's stdout, stderr and real exit code; each dispatched test module runs exactly once, while steps not dispatched after a failure remain unrun and must not be reported as passed. Hardware is never collected. All other non-full options keep their existing meaning. A raw `-m unittest discover -s tests -v` skips the compile and dependency-lock checks, so prefer the runner unless you deliberately need a single module.

### Pick the test scope from the change surface

`tests/` is split so a pure UI change does not need the full suite. Choose by what you touched:

| Change surface | Command | What runs |
| --- | --- | --- |
| Only `presentation/qt` (widgets, layout, theme, page interaction) and no DTO/port signature change | `tools/run_tests.py --layer ui` | `tests/ui` (pure presentation) + all repository gates |
| `presentation` plus real wiring, 1–3 known affected modules in a staged refactor | `tools/run_tests.py --layer integration --integration-module tests.integration.test_config_save_roundtrip` (repeat flag per module in one command) | gates + UI + selected modules in separate processes |
| Broad wiring changes, wiring outside a staged refactor, or stage exit | `tools/run_tests.py --layer integration` | gates + UI + every integration module |
| `application`, `domain`, `infrastructure`, `instrument`, `app`, `launcher.py`, `tools/` | `tools/run_tests.py` (full offline) | compile/lock checks + root tests/gates + unit + simulation + UI + every integration module |
| Dependencies or release | full suite + `launcher.py --check` + `launcher.py --validate-config` | — |

Fixed durations in old notes are outdated; use the actual evidence logs.

`--layer unit` is narrow: it explicitly runs only the two root static pre-check gates (`tests/test_static_quality_gate.py` and `tests/test_exception_taxonomy.py`), then unittest discovery of `tests/unit` only. It does not discover the root `tests/` directory, the remaining root gates, UI, integration modules, or full offline coverage. `--layer simulation` is the same: the two explicit root pre-check gates plus discovery of `tests/simulation` only, and no root discovery. Do not treat either as a full-suite substitute unless the change and its coverage are demonstrably confined to that directory.

### Scope selection and acceptance workflow

The default full scheduler changes how the full suite runs, not which scope a change needs. Avoid both extremes: "every delivery runs the full suite" and treating `--focus` or a narrower run as the formal scope a change requires; a pure UI change still needs its own `--layer ui` formal run.

- **During work and in subagents:** use `--focus` on the affected modules for development feedback. Do not launch a full offline run per edit or per subagent. Independent review of a targeted change uses `--review ... --evidence ...`; neither is formal acceptance.
- **Formal closure:** the main agent organizes formal acceptance once on the delivered revision, may explicitly delegate the execution to one executor, and picks the smallest sufficient scope from the table above. Pure UI uses `--layer ui`. Staged real wiring uses the named subset (1–3 modules in one invocation) and then the declared full `--layer integration` exit. Production core (`application`, `domain`, `infrastructure`, `instrument`), shared contracts or DTO/port signatures, `app`, `launcher.py`, `tools/`, unclear boundaries, dependencies, and release use the full offline suite (default fast; `--serial` only when reproducing old serial evidence), plus `launcher.py --check` / `--validate-config` where the change requires it.
- **Reuse:** reuse an existing formal result only for the same reviewed input snapshot (not merely equal `HEAD`), the same environment and command, and complete logs/results. If source inputs, dependencies, versions, gates, or evidence differ or contradict, rerun the affected formal scope.
- **Pure documentation:** a change that only touches prose or comments and cannot affect gates or executable behavior needs a targeted consistency check (referenced commands, paths, gate names and scope names still match the current runner) instead of a suite run. A document change that alters commands, policy or executable examples is not "pure documentation" for acceptance purposes.
- **Wiring:** keep the existing staged rules. More than three affected modules, wiring outside a staged refactor, or a stage exit uses full `--layer integration`, or the full offline suite when the surface also includes non-UI code.

### Three test tiers and evidence boundaries

1. **Development feedback (not acceptance):** `tools/run_tests.py --focus <MODULE>` (repeat `--focus` to pass several modules in one command). After the compile check and dependency lock check, each listed module runs in its own process (`-m unittest <MODULE> -v`). It adds no repository gates, no full UI, no default discovery, and no hardware. Only existing offline `tests.test_*`, `tests.ui.*`, `tests.integration.*` (including nested), `tests.unit.*`, and `tests.simulation.*` `test_*.py` modules are accepted. This is development feedback only and **cannot replace formal acceptance**.
2. **Formal acceptance (existing scopes):** use the layered/full commands in the table above. Full offline defaults to fast scheduling; `--serial` reproduces the original serial full order, and `--parallel` remains an alternative full path. Stage exits still require the full named scope. Multiple modules are named in one invocation by repeating the relevant flag. Formal offline/parallel, UI, and integration scopes run repository gates; `unit`/`simulation` explicitly run only the two root static pre-check gates and do not discover the root directory, while hardware, passthrough, `--focus`, and `--review` do not add repository gates.
3. **Independent review:** `tools/run_tests.py --review <MODULE> --evidence <GROUP>` (repeat `--review` in one command). `--evidence` must be explicitly present and non-empty. It uses the same targeted plan as `--focus` and is also **not a substitute for formal acceptance**. Before reusing any result, manually check the same reviewed input snapshot (not merely equal `HEAD`), complete logs, command/environment, and actual results; evidence missing/contradictory, versions changed, or the gate itself changed requires rerunning the affected formal scope as required. Explicit double-runs and plan hard requirements still apply; never replace them with a targeted run.

Rules:

- For staged refactors record the changed call path, affected modules (or none), and the named full integration exit. If the same revision already passed the full offline suite, use its integrated coverage once. Keep required negative cases and independent review; verify complete matching gate logs per 公共规则 §六.
- Formal scopes include the repository gates (`tests/test_architecture_dependencies.py`, `test_presentation_boundaries.py`, `test_exception_taxonomy.py`, `test_static_quality_gate.py`, `test_runtime_dependency_contract.py`, `test_qml_release_gate.py`, `test_qt_widget_cleanup.py`) as described above; `--layer ui`/`--layer integration` run all of them before their tests, and `tests/test_test_runner_contract.py` keeps that order. `--focus`/`--review`, hardware, and passthrough runs intentionally do not add them.
- `tools/run_tests.py --focus`/`--review` reject mixing with explicit `--layer` (including `offline`), `--integration-module`, `--parallel`/`--workers`, hardware configuration/confirmation, or passthrough arguments (CLI exit code 2 before any test runs).
- `--fast` and `--serial` apply only to full offline scope. They are mutually exclusive and reject any other `--layer`, `--integration-module`, `--parallel`/`--workers`, hardware options, passthrough arguments, and `--focus`/`--review` (CLI exit code 2 before any test runs). No subset, hardware, or targeted run can opt into fast scheduling.
- `tests/ui` may import only `presentation`, `application` DTO/ports and Qt; importing `app`/`infrastructure`/hardware fails `test_presentation_boundaries`. Real-backend UI scenarios belong in `tests/integration`.
- Qt 离屏用例结束时用 `tests.support.qt_cleanup.destroy_widgets` 销毁顶层控件；持有线程的 fixture 要先安全停机，不得强制删除拒绝关闭的窗口。`tests/test_qt_widget_cleanup.py` 对常见控件变量检查 `addCleanup(widget.close)` 写法，UI 用例另验证实际销毁行为。
- **接线测试按模块隔离**：同进程运行多个接线模块曾触发 Windows 原生访问冲突。`tools/run_tests.py` 在默认全量（fast）、串行全量、接线层和并行模式中都让 `tests/integration` 每个模块使用独立进程；新增模块自动纳入。此隔离不能证明原生崩溃的所有原因已消除。
- If the boundary is unclear, or a DTO/port signature changed, run the full suite. `tools/run_tests.py --parallel` is the separate full-suite xdist path: the non-integration portion runs via pytest-xdist and the integration modules still run one process each. The default full run is fast; `--serial` reproduces the original serial full order.

Where a change belongs and which tests come first: visual changes stay in `presentation/qt`, business rules are added in `domain`/`application` with tests before Qt wiring, and hardware changes stay in `app`/`application`/`instrument`. `tests/test_presentation_boundaries.py` rejects new Qt imports of configuration business modules (`application.configuration_*`, `application.device_binding`, `domain.configuration.*`) against an exact registered baseline, page classes that are not listed in `REGISTERED_PAGE_MODULES` (any class ending in `Page`, whatever the file name), and page constructors that take another page or `*args`/`**kwargs`.

### Known Offscreen Test Flake

In `tests.integration.test_independent_configuration_wizard.RootConfigurationMigrationWizardTests`, these two tests can click the power-reference checkbox before the QML migration dialog finishes positioning:

- `test_root_1_1_preview_blocks_save_and_quick_controls_confirm_upgrade`: the save spy reports zero calls.
- `test_root_confirm_upgrade_then_run_creation_succeeds`: `migration_pending` remains true.

When the failure matches this known click race (the checkbox remains unchecked and migration is rejected before saving), treat it as a non-blocking baseline test issue. Keep the original failure and exit code in the evidence. Run any checks the runner did not reach and report the exception separately from passing results. Do not skip either test in the runner or apply this exception to other failures or to changes that affect the migration flow itself.

### Real-device smoke

`tests/hardware` drives real instruments; do not run it on a hunch and do not add it to ordinary discovery. Every module there calls `hardware/smoke_gate.py` before opening a VISA resource, and the gate refuses to start unless: the config is a local file under `hardware/` and not an example/template, it declares `environment: hardware_smoke` with `require_user_confirmation` and `require_empty_setup` both `true`, it contains no `REPLACE_WITH_` placeholder, `HARDWARE_SMOKE_ENABLED=1` is set, the process is not CI, and the operator confirmed the setup is unloaded:

```powershell
$env:HARDWARE_SMOKE_ENABLED = "1"
& $python tools/run_tests.py --layer hardware `
    --config hardware/smoke_config.local.json --confirm-hardware-smoke
```

Never set `HARDWARE_SMOKE_CONFIRM=1` yourself to make a run pass: that switch states the equipment is unloaded and the run is authorized.

Verify dependencies and the application with:

```powershell
& $python tools/export_dependency_lock.py --check
& $python launcher.py --check
& $python launcher.py --validate-config
```

Before running commands, read `AUTO_TEST_PYTHON` from `.env` and verify that exact path exists. If it does not exist, report the missing configured environment instead of trying `base` or installing dependencies into another environment.
