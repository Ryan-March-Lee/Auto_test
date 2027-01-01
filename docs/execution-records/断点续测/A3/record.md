# A3 · 交付线损停止或报错后的原地续测

## 判定
- 判定：通过
- 交付：线损初次测量及原页续测共用可取消 worker/controller 生命周期；按本次启动的模式、运行、阶段、任务和尝试身份汇合终态、线程退出与端口释放事实。安全门、租约和路径 2 确认保持有效；完成后退出待续测状态。扩展范围经用户明确授权，代码及测试与本记录同次本地提交。
- 独立审查：通过，无阻断。独立只读审查者 `ses_d30616c99ffegVl4CAliD6rqBE` 核对最终 26 文件候选、真实 QThread 终态、模式/端口所有权、再次中断和完成态；未参与实现或正式验证。
- 缺口：全量离线有 10 项既有环境/可选项跳过（Windows 符号链接权限及未启用慢速渲染），不涉及 A3 续测路径。真机续测未执行，按 Spec 不在授权内。A-exit 未触发。
- 责任编号：A3-01。
- 出口：未触发。

## 证据
- 基线：`7f0829a26ad76c0ad87d4ba5236ec4d69fdfe388`。
- 受审版本：基线上的 26 个已跟踪文件修改，覆盖 A3 原清单及用户授权扩展的 app 装配、resume 安全门、Qt/QML worker/controller/session 接线与回归测试。未跟踪业务材料 `simulation_resume/` 未纳入候选、未读取或修改。最终独立复审后仅作两处纯格式清理（移除注释尾空格和文件末尾多余空行），`git diff --check` 通过；业务行为与正式验收输入等效。
- 提示词版本：`04c1ac7295c6466fae417d863b9bded2482d0aad`（干净）。
- 判据与反证：Python 3.11.16，项目 runner 全量离线 fast 退出码 0，38 步全部通过；证据为[正式全量](../../../../artifacts/a3fix2/formal2/20270101T044930Z-916192b212b6/metadata.json)。`launcher.py --check` 与 `--validate-config` 均退出码 0，分别见[check](../../../../artifacts/a3fix2/launcher/check/20270101T045808Z-9373a909ead7/metadata.json)和[validate-config](../../../../artifacts/a3fix2/launcher/validate-config/20270101T045808Z-39574aa22199/metadata.json)。
- 判据与反证：真实 QML Mock 页面覆盖路径 1 停止后原页确认并续测路径 2、读数故障后的重复中断与不中断基准对照、未确认路径 2 零读数、收尾失败时启动阻断、端口清理重试、唯一发布及完成后退出续测列表。真实 QThread 覆盖 completed/waiting/stopped/failed/rejected 状态、单次结算和 controller 重启；非线损页面保持自身安全门路径，借入端口不由清理重试关闭。定向输入包含于最终全量证据。独立复审通过，确认旧尝试、缺失终态、清理失败和端口释放失败均 fail-closed。
