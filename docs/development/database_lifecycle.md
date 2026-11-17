# 数据库连接生命周期与事务锁归属

数据库的 engine 和 session maker 由 [Infra 连接入口](../../internal/infra/database/connection.py) 管理。
[公共工厂](../../pkg/database/session.py) 只构造资源，生命周期由调用方负责。
本模块不额外创建 runtime、操作租约或驱动句柄追踪，也不装饰 SQLAlchemy dialect 方法。

## DAO 的 session 与事务所有权

[`BaseDao`](../../pkg/database/dao.py) 的查询、单实例写入、软删除／恢复和批量写入接受 keyword-only
`session` 参数。业务 DAO 的便捷查询也显式透传该参数。所有权由是否传入 session 决定：

| 调用方式 | session 与提交责任 |
| --- | --- |
| 不传 `session` 查询 | DAO 使用 `read_session_provider`，查询结束关闭，不提交 |
| 不传 `session` 写入 | DAO 使用主库 provider，成功提交后关闭；保留原有独立提交行为 |
| 传入 `session` | 使用指定 session；DAO 不自行 begin、commit、rollback、close 或切换连接 |
| `dao.transaction()` | 创建新的主库 session 与事务，正常退出提交，异常退出回滚并关闭 |

Service 决定业务事务边界。`transaction()` 不会把 session 隐式绑定到 DAO；参与事务的每一次操作，
包括其他 DAO 的调用，都必须传入同一个 session。不传参数的写入仍会另开 session 独立提交，外层回滚不能撤销它。
独立写入以零参数调用 session provider，沿用其默认选项；`transaction(autoflush=...)` 则要求 provider
接受该配置参数。

以下为跨 DAO 组合示意，`user` 和 `identity` 是业务已构造并关联的 transient 实例：

```python
async with user_dao.transaction() as session:
    await user_dao.insert(user, session=session)
    await identity_dao.insert(identity, session=session)
    stored = await user_dao.query_by_primary_id(user.id, session=session)
```

传入 session 的 `insert()`、`insert_instances()` 和 `update()` 使用 ORM 跟踪实例并执行 `flush()`，
因此同一事务内查询可见写入，且 `autoflush=False` 时也会执行 SQL；flush 会处理该 session 中所有待写入对象。
插入仍区分未赋值字段与显式 `None`，保留列默认值、SQL NULL 与 JSON null 的既有语义。
用于强制写入 SQL NULL 的临时表达式会在成功、失败或取消后恢复为 `None`，不妨碍调用方回滚后重试原实例。
新增实例回滚后恢复 transient 状态；更新实例回滚后按 SQLAlchemy 规则过期，需要 `await session.refresh(instance)`
后再读取。`update()` 可以附加 detached 实例，但不会隐式 merge 已属于其他 session 或存在身份冲突的对象。
未传 session 时保留独立提交路径：实例插入成功后标记为 detached，实例更新仅在提交成功后同步内存字段；
更新提交失败不会将新字段值写入原实例。传入 session 后，实例状态遵循该 session 的 ORM 事务生命周期，
更新目标行已不存在时，ORM flush 抛出 SQLAlchemy `StaleDataError`。

`insert_rows()` 与 `execute_update()` 在指定 session 中直接执行语句。后者保留
`synchronize_session=False`，已有 ORM 实例需要调用方按需刷新。批量空输入不执行 SQL 或 flush。
SQL 执行／flush 错误直接传播；SQLAlchemy 可能将事务置为失败状态，调用方负责回滚或退出事务上下文，
不能把异常捕获后当作成功继续提交。DAO 不通过自动 rollback 推断或释放所谓的只读事务。

同一个 `AsyncSession` 仅在一个任务中顺序使用；并行任务各自创建 session。读取与外部模型／工具调用之间
优先结束短 session，写回时再开启短事务并重新校验业务状态，避免跨网络等待持有数据库事务。

基础事务组合回归在 [`test_dao_transactions.py`](../../tests/orm/test_dao_transactions.py)，使用隔离 SQLite
验证提交、回滚、实例状态、默认值及 session 所有权；不据此推断 PostgreSQL 行锁或并发正确性。

## 实际操作锁的归属

本仓库的 [ScopedOperationLockService](../../internal/services/scoped_operation_lock.py) 使用
`scoped_operation_locks` 身份行上的 PostgreSQL `SELECT ... FOR UPDATE` 实现业务互斥。
锁属于调用方的 session 和事务，在 commit/rollback 时由 PostgreSQL 自动释放；未显式结束的事务会随
session 关闭而回滚。连接池的 `dispose()` 不承担业务锁释放职责，不能为等待池关闭而延长业务事务。
使用方式见 [锁选型指南](lock_selection_guide.md)。

API lifespan 和 Celery 执行器没有另一个持有数据库运行／维护锁的 runtime，因此不存在需要在这两个入口
退出后额外释放的数据库操作锁。本次只落实已有事务与连接生命周期的顺序，不增加新的锁。

## 关闭顺序与责任

1. 生命周期所有者先结束自己管理的业务工作。事务提交或回滚，释放业务行锁。
2. 等待 session 关闭、连接归还。`get_session()` / `get_read_session()` 保留调用方控制事务的行为，
   成功路径不自动提交；未配置只读副本时回退主库。
3. 所有者调用并等待 `close_async_db()`，分别尝试只读池与主库的 `await engine.dispose()`。
4. 数据库清理结束后，所有者才退出其应用／任务运行上下文和事件循环；清理失败以异常传播。

[API lifespan](../../internal/app.py) 已经先退出受管理的后台任务，再通过现有
[close_resources()](../../internal/infra/lifecycle.py) 等待连接等资源清理。
[Celery run_in_async()](../../internal/infra/celery/execution.py) 在业务协程结束后的 finally 中等待清理，
再结束 `anyio.run()` 创建的事件循环。启动链先登记清理，覆盖部分初始化失败。
这两处所有权和已有取消保护保持不变，不为数据库新增一套并发关闭协议。

session 和 revision 检查取得的连接也通过已有 `close_resources()` 等待其关闭，避免调用方取消后
清理在后台晚于池 dispose 完成。关闭由生命周期所有者顺序调用；调用方必须先等待所有持有 session 的工作结束。

## 失败与边界

- 只读池 dispose 抛错仍尝试主库。单个错误保留原异常，多个错误通过 `BaseExceptionGroup` 完整报告。
- 清理开始后清除 session maker，不再发放新 session；成功关闭的 engine 清除引用，失败 engine 保留供
  所有者顺序重试。初始化和同步 reset 不能绕过尚未关闭的 engine，reset 不代替异步 dispose。
- 取消保护复用现有 `close_resources()`：等待本轮清理结束后，再传播调用方的取消或清理错误。
- 使用标准 SQLAlchemy 生命周期，不接管驱动或池内部吞掉的异常、不承诺任意部分失败后的逐句柄恢复。
  `dispose()` 不会强制回收仍被借出的连接，因此不能代替上面的业务工作与 session 收尾。

## 验证

[数据库关闭测试](../../tests/lifecycle/test_database_lifecycle.py) 覆盖两个池的独立清理、错误传播、
取消期间等待 session 和连接池清理，以及 Celery 退出事件循环前的实际 dispose 调用。
已有 API/Celery 生命周期测试继续覆盖后台任务排空、部分启动失败和重复取消。

```bash
uv run --no-sync --group dev pytest tests/lifecycle tests/infra/test_sqlite_database.py tests/infra/test_database_safety.py -q
```

真实 PostgreSQL 验证复用现有迁移集成测试的一次性容器和参数，不另建 Docker 测试框架。
仅在获准的本机 Docker 环境中运行，提前准备 `postgres:17` 镜像；夹具不连接工作区已有数据库。

```bash
uv run --no-sync --group dev pytest tests/orm/test_migrations_integration.py::test_application_transaction_lock_releases_before_session_and_pool_close --run-postgresql-migrations -q
```

该测试验证 commit/rollback 后竞争事务能获取真实业务锁，然后确认 session 关闭、池 dispose 和对应
PostgreSQL 后端 PID 消失。它不将业务行锁描述成运行时锁，也不代表主从切换或任意驱动故障的恢复验收。
