# Hardware smoke

Hardware smoke is deliberately outside the default `tests/` discovery path.
The local configuration must be an untracked file such as
`hardware/smoke_config.local.json`; never put real addresses or credentials in
the example file.

The only recommended entry point is:

```powershell
$env:HARDWARE_SMOKE_ENABLED = "1"
& $env:AUTO_TEST_PYTHON tools/run_tests.py --layer hardware `
    --config hardware/smoke_config.local.json --confirm-hardware-smoke
```

The gate itself lives in `hardware/smoke_gate.py` and runs inside the tests, not
in the entry point, so starting `tests/hardware` any other way fails the same
checks: a non-example `hardware_smoke` configuration under `hardware/` without
placeholder addresses, explicit confirmation, `HARDWARE_SMOKE_ENABLED=1`, and a
non-CI process.
The preparation runner requires exactly one signal generator and spectrum
analyzer. The power-supply section may use `discover: true` without an
address: it enumerates VISA resources, queries `*IDN?` and both output states,
and includes every matching idle DP832A. The operator must ensure all supplies
are unloaded before starting. Each discovered supply is connected, included in
the action/cleanup boundary, and verified off; the number and addresses may
differ between tests.

The application hardware factory and the smoke runner share one rule: the
physical channel plan decides order. The factory opens only configured
power-supply addresses and follows `supply_id/channel`; the `drain_channel`
marker only selects the efficiency measurement route. The minimal-action
runner applies `power_supply.power_off_sequence` in exactly the configured
order, verifies every channel named there is off, and never infers a channel or
an order from a name or from a legacy `gate`/`drain` role.
Measurement assignments define the production topology; smoke discovery must
not be used as that topology.
Signal-generator and supply configurations must query output state before and
after cleanup. Cleanup failures fail the smoke and remain in the local report.

The report destination is configured by `result_path` in the local smoke
configuration (normally `hardware/smoke_config.local.json`). After a site run,
retain the local report and production measurement artifacts under
`runs/<run_id>/` so the maintainer can review actual results and update the
acceptance record. The operator does not need to transcribe results into
documentation. Keep real addresses, credentials, and other sensitive raw
evidence local and untracked.

Current site status: `safe_prepare`, the formal `read_only` entry, and one
`minimal_action` run have passed with the local configuration. The minimal
action used 2.3 GHz and -30 dBm, performed one bounded RF action and analyzer
measurement, then confirmed RF off, all discovered power-supply channels off,
and closed VISA resources. The local report remains untracked. Re-run the
same gate only when the hardware smoke implementation or application assembly
path changes, and record a fresh report before claiming the changed path is
validated. A front-panel remote-control indicator may remain after VISA
cleanup; use the instrument's documented Local operation and check for other
VISA clients before treating that indicator as a connection leak.

## RIGOL DP821A 生产供电

生产配置可以混用 DP821A 和 DP832A，绑定时保留设备的实际型号和完整设备码。
DP821A 的 CH1 额定 60 V / 1 A，CH2 额定 8 V / 10 A；即使只使用一个通道，
开始测试前也必须关闭两个通道的输出。复用其他电源的方案前，请重新核对接线、
限流和 OVP/OCP 阈值。范围及共用 SCPI 命令参见 [RIGOL DP800 编程指南和数据手册](https://www.rigolna.com/products/dc-power-loads/dp800/#manual-programming-guides)。
上文的硬件冒烟工具仍按本地配置显式指定的型号运行，不会自动采用生产绑定。

## Ceyear 4082F fixed-bandwidth acceptance

Copy `smoke_config.bandwidth_acceptance.example.json` to an untracked file such
as `smoke_config.bandwidth_acceptance.local.json` under `hardware/` and fill in
the analyzer address. Use the same empty-setup gate and command above, passing
`--config hardware/smoke_config.bandwidth_acceptance.local.json` instead. This
mode opens only the analyzer, checks `*IDN?` for the Ceyear 4082F before any
write, and does not operate the RF source or power supplies.

The test verifies two starting states by readback: both bandwidths in AUTO,
and both in manual with RBW 300 kHz / VBW 100 kHz. It applies the production
helper from each state and requires both AUTO flags off and RBW 10 kHz / VBW
3 kHz. It checks that a center-frequency/span change preserves this state,
then restores and verifies the original center/span. Success leaves the analyzer
at the fixed manual bandwidths. If a probe, readback or geometry restore fails,
the test also attempts to restore the original bandwidth modes and manual values.
Readback, restoration, and resource-close failures fail the test and are recorded
in the local report. The previous 1 MHz / 300 kHz bandwidth acceptance passed on
a Ceyear 4082F with firmware 1.12.04. The 300 kHz span with 10 kHz RBW and 3 kHz
VBW was verified separately at 1.6 GHz during driver mapping diagnostics.

PyVISA needs an available VISA backend to open the analyzer. The acceptance
run used PyVISA-py 0.8.1 with `PYVISA_LIBRARY=@py` loaded from a temporary directory.
