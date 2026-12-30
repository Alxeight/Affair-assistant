"""事务管家 M0 内核层（core）。

内核层不含任何业务语义，只提供五类横切能力：
数据访问真相一致性 / EventBus / ToolGateway / ULID 与时间规范 / 配置与日志。
"""
