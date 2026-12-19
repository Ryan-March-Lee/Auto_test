"""配置文档版本常量。

归属：domain。配置文档（根 config.json、test_plan、run_mapping）的唯一版本来源。
不依赖其它配置模块、基础设施、VISA 或 Qt。
"""

from __future__ import annotations


# 配置文档（根 config.json、test_plan、run_mapping）的唯一版本来源。写入只写
# SUPPORTED_SCHEMA_VERSION；读取接受 READABLE_SCHEMA_VERSIONS（按旧→新排列）。
# 其它 ``schema_version`` 轴（运行快照包装、manifest、设备表、迁移摘要、结果文件）
# 各自定义，不引用这里的值。
SUPPORTED_SCHEMA_VERSION = "1.2"
READABLE_SCHEMA_VERSIONS = ("1.1", "1.2")
# 可以由 authoring 在用户明确保存时**重写**为当前版本的旧版本。这里必须显式列出，
# 不能从 READABLE_SCHEMA_VERSIONS 推导：将来新增的更高版本默认不可重写，否则
# ``authoring`` 会悄悄接受并降级比它更新的文档。1.0 是角色化电源段的只读历史形状，
# 不能重写，也不在这个集合里。
REWRITABLE_SCHEMA_VERSIONS = ("1.1",)
# 已停止支持的配置版本墓碑：只用于保存门禁与运行门禁的拒绝/提示，不参与读取、
# 升级或序列化；1.0 只能按当前模板重新创建。
RETIRED_SCHEMA_VERSIONS = ("1.0",)
