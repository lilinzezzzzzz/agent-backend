from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from sqlalchemy import (
    ColumnElement,
    Insert,
    Select,
    Update,
    distinct,
    func,
    insert,
    inspect,
    null,
    select,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, make_transient_to_detached

from pkg.database.audit import AuditActor
from pkg.database.base import ModelMixin
from pkg.database.session import SessionProvider
from pkg.database.types import ColumnKey
from pkg.toolkit.timer import utc_now_naive


@dataclass(frozen=True, slots=True)
class PageResult[T]:
    """数据库分页查询结果。"""

    items: list[T]
    page: int
    limit: int
    total: int


class BaseDao[T: ModelMixin]:
    """提供策略感知的 statement factory 与可组合的持久化操作。

    传入 session 时，由调用方拥有事务和 session 生命周期；实例写入加入该
    session 并 flush，不提交。未传入时，查询使用只读 provider，写入使用主库
    provider 并独立提交。transaction() 总是创建新的主库 session，不是隐式上下文。
    """

    _model_cls: type[T]

    # ==========================================================================
    # 初始化与模型约束
    # ==========================================================================

    def __init__(
        self,
        *,
        session_provider: SessionProvider,
        read_session_provider: SessionProvider | None = None,
    ) -> None:
        self._session_provider = session_provider
        self._read_session_provider = read_session_provider or session_provider
        _ = self.model_cls

    @property
    def model_cls(self) -> type[T]:
        model_cls: type[T] | None = getattr(type(self), "_model_cls", None)
        if model_cls is None:
            raise ValueError(f"DAO {self.__class__.__name__} must define _model_cls")
        return model_cls

    @property
    def session_provider(self) -> SessionProvider:
        return self._session_provider

    @property
    def read_session_provider(self) -> SessionProvider:
        return self._read_session_provider

    def _assert_instance_model_match(self, instance: ModelMixin) -> None:
        if instance.__class__ is not self.model_cls:
            raise TypeError(
                f"{self.__class__.__name__} expects {self.model_cls.__name__}, "
                f"got {instance.__class__.__name__}"
            )

    def _assert_instances_model_match(self, items: list[T]) -> None:
        for item in items:
            self._assert_instance_model_match(item)

    # ==========================================================================
    # 实例构造
    # ==========================================================================

    def create(self, *, audit_actor: AuditActor | None = None, **kwargs: Any) -> T:
        return self.model_cls.create(audit_actor=audit_actor, **kwargs)

    # ==========================================================================
    # Statement 构造
    # ==========================================================================

    def _policy_conditions(
        self,
        *,
        include_deleted: bool,
    ) -> tuple[ColumnElement[bool], ...]:
        if include_deleted or not self.model_cls.has_deleted_at_column():
            return ()
        return (cast(ColumnElement[bool], self.model_cls.deleted_at.is_(None)),)

    def select_stmt(
        self,
        *columns: InstrumentedAttribute[Any],
        include_deleted: bool = False,
    ) -> Select[Any]:
        """构造应用软删除策略的 SELECT，排序和业务条件由调用方显式追加。"""
        statement = (
            select(*columns).select_from(self.model_cls)
            if columns
            else select(self.model_cls)
        )
        return statement.where(
            *self._policy_conditions(include_deleted=include_deleted)
        )

    def count_stmt(
        self,
        column: InstrumentedAttribute[Any] | None = None,
        *,
        is_distinct: bool = False,
        include_deleted: bool = False,
    ) -> Select[Any]:
        """构造与 SELECT 使用相同软删除策略的 COUNT。"""
        target: Any = column if column is not None else self.model_cls.id
        if is_distinct:
            target = distinct(target)
        return (
            select(func.count(target))
            .select_from(self.model_cls)
            .where(*self._policy_conditions(include_deleted=include_deleted))
        )

    def update_stmt(
        self,
        *conditions: ColumnElement[bool],
        values: Mapping[ColumnKey, Any],
        audit_actor: AuditActor | None = None,
        include_deleted: bool = False,
    ) -> Update:
        """构造受字段、审计和范围保护的批量 UPDATE。"""
        if not conditions:
            raise ValueError(
                f"{self.model_cls.__name__} update requires explicit conditions"
            )
        normalized_values = self.model_cls.prepare_update_values(
            values.items(),
            audit_actor=audit_actor,
        )

        return (
            update(self.model_cls)
            .where(
                *self._policy_conditions(include_deleted=include_deleted),
                *conditions,
            )
            .values(normalized_values)
            .execution_options(synchronize_session=False)
        )

    # ==========================================================================
    # 查询执行
    # ==========================================================================

    async def fetch_first(
        self,
        statement: Select[Any],
        *,
        session: AsyncSession | None = None,
    ) -> T | None:
        """使用 LIMIT 1 查询首个 ORM 实例；需要确定性时由调用方排序。"""
        statement = statement.limit(1)
        if session is not None:
            result = await session.execute(statement)
            return cast(T | None, result.scalars().first())

        async with self._read_session_provider() as owned_session:
            result = await owned_session.execute(statement)
            return cast(T | None, result.scalars().first())

    async def fetch_one(
        self,
        statement: Select[Any],
        *,
        session: AsyncSession | None = None,
    ) -> T | None:
        """查询零个或一个 ORM 实例；传入 session 时不管理其生命周期。"""
        if session is not None:
            result = await session.execute(statement)
            return cast(T | None, result.scalars().one_or_none())

        async with self._read_session_provider() as owned_session:
            result = await owned_session.execute(statement)
            return cast(T | None, result.scalars().one_or_none())

    async def fetch_all(
        self,
        statement: Select[Any],
        *,
        session: AsyncSession | None = None,
    ) -> list[T]:
        """查询 ORM 实例列表；传入 session 时不管理其生命周期。"""
        if session is not None:
            result = await session.execute(statement)
            return cast(list[T], result.scalars().all())

        async with self._read_session_provider() as owned_session:
            result = await owned_session.execute(statement)
            return cast(list[T], result.scalars().all())

    async def fetch_page(
        self,
        statement: Select[Any],
        *,
        page: int,
        limit: int,
        count_statement: Select[Any] | None = None,
        session: AsyncSession | None = None,
    ) -> PageResult[T]:
        """分页查询 ORM 实例；需要确定性时由调用方提供唯一排序。"""
        if page < 1:
            raise ValueError("page must be greater than or equal to 1")
        if limit < 1:
            raise ValueError("limit must be greater than or equal to 1")

        unpaged_statement = statement.order_by(None).limit(None).offset(None)
        counter = (
            count_statement
            if count_statement is not None
            else select(func.count()).select_from(unpaged_statement.subquery())
        )
        paged_statement = statement.offset((page - 1) * limit).limit(limit)

        session_context = (
            nullcontext(session)
            if session is not None
            else self._read_session_provider()
        )
        async with session_context as active_session:
            total = (await active_session.execute(counter)).scalar_one()
            result = await active_session.execute(paged_statement)
            return PageResult(
                items=cast(list[T], result.scalars().all()),
                page=page,
                limit=limit,
                total=cast(int, total),
            )

    async def query_by_primary_id(
        self,
        primary_id: UUID,
        *,
        creator_id: UUID | None = None,
        include_deleted: bool = False,
        session: AsyncSession | None = None,
    ) -> T | None:
        """按主键查询；传入 session 时在调用方的事务中读取。"""
        statement = self.select_stmt(include_deleted=include_deleted).where(
            self.model_cls.id == primary_id
        )
        if creator_id is not None:
            statement = statement.where(self.model_cls.creator_id == creator_id)

        return await self.fetch_one(statement, session=session)

    async def query_by_ids(
        self,
        ids: list[UUID],
        *,
        session: AsyncSession | None = None,
    ) -> list[T]:
        """批量查询主键；空输入不访问数据库，结果不保证与 ids 同序。"""
        if not ids:
            return []
        statement = self.select_stmt().where(self.model_cls.id.in_(ids))
        return await self.fetch_all(statement, session=session)

    # ==========================================================================
    # 事务管理
    # ==========================================================================

    @asynccontextmanager
    async def transaction(
        self,
        *,
        autoflush: bool = True,
    ) -> AsyncGenerator[AsyncSession, None]:
        """创建新的主库 session 和事务；组合操作须显式传递此 session。"""
        async with (
            self._session_provider(autoflush=autoflush) as session,
            session.begin(),
        ):
            yield session

    @asynccontextmanager
    async def _write_session(
        self,
        session: AsyncSession | None,
    ) -> AsyncGenerator[AsyncSession, None]:
        """借用调用方 session；未提供时创建并管理独立事务。"""
        if session is not None:
            yield session
            return
        # 独立写入沿用 provider 的默认选项，不要求其接受 autoflush 等额外参数。
        async with self._session_provider() as owned_session, owned_session.begin():
            yield owned_session

    # ==========================================================================
    # 单实例写入
    # ==========================================================================

    async def insert(
        self,
        instance: T,
        *,
        audit_actor: AuditActor | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """插入实例；传入 session 时附加实例并 flush，由调用方提交或回滚。"""
        self._assert_instance_model_match(instance)
        if session is not None:
            await self._insert_instances_in_session(
                [instance],
                session=session,
                audit_actor=audit_actor,
            )
            return
        values = instance.prepare_insert_values(audit_actor=audit_actor)
        async with self._write_session(None) as owned_session:
            await owned_session.execute(insert(self.model_cls).values(values))
        make_transient_to_detached(instance)

    async def update(
        self,
        instance: T,
        updates: Mapping[ColumnKey, Any] | None = None,
        *,
        audit_actor: AuditActor | None = None,
        session: AsyncSession | None = None,
        **kwargs: Any,
    ) -> T:
        """更新显式字段；传入 session 时由 ORM 跟踪实例并 flush。

        detached 实例会附加到调用方 session；属于其他 session 或身份冲突的
        实例由 SQLAlchemy 拒绝。flush 失败后，由调用方回滚事务。
        """
        self._assert_instance_model_match(instance)
        values = instance.prepare_instance_update_values(
            updates=updates,
            audit_actor=audit_actor,
            **kwargs,
        )
        if session is not None:
            session.add(instance)
            for column_name, value in values.items():
                setattr(instance, column_name, value)
            await session.flush()
            return instance
        statement = (
            update(self.model_cls)
            .where(self.model_cls.id == instance.id)
            .values(values)
            .execution_options(synchronize_session=False)
        )
        async with self._write_session(None) as owned_session:
            result = await owned_session.execute(statement)
            if getattr(result, "rowcount", None) == 0:
                raise RuntimeError(
                    f"{self.model_cls.__name__}(id={instance.id}) no longer exists"
                )
        instance.apply_persisted_values(values)
        return instance

    async def soft_delete(
        self,
        instance: T,
        *,
        audit_actor: AuditActor | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """软删除实例；session 所有权与 update() 一致。"""
        self._assert_instance_model_match(instance)
        if not self.model_cls.has_deleted_at_column():
            raise ValueError(
                f"{self.model_cls.__name__} does not support soft deletion"
            )
        await self.update(
            instance,
            updates={"deleted_at": utc_now_naive()},
            audit_actor=audit_actor,
            session=session,
        )

    async def restore(
        self,
        instance: T,
        *,
        audit_actor: AuditActor | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """恢复软删除实例；session 所有权与 update() 一致。"""
        self._assert_instance_model_match(instance)
        if not self.model_cls.has_deleted_at_column():
            raise ValueError(f"{self.model_cls.__name__} does not support restoration")
        await self.update(
            instance,
            updates={"deleted_at": None},
            audit_actor=audit_actor,
            session=session,
        )

    # ==========================================================================
    # 批量写入
    # ==========================================================================

    async def execute_update(
        self,
        statement: Update,
        *,
        session: AsyncSession | None = None,
    ) -> int:
        """执行 update_stmt() 生成的 UPDATE；传入 session 时不管理事务。"""
        async with self._write_session(session) as active_session:
            result = await active_session.execute(statement)
            return getattr(result, "rowcount", 0) or 0

    def build_insert_rows_stmt(
        self,
        *,
        rows: list[dict[str, Any]],
        audit_actor: AuditActor | None = None,
    ) -> Insert | None:
        if not rows:
            return None
        defaults = self.model_cls.get_write_defaults(audit_actor=audit_actor)
        values = [self.model_cls.fill_dict_insert_fields(row, defaults) for row in rows]
        return insert(self.model_cls).values(values)

    async def insert_rows(
        self,
        *,
        rows: list[dict[str, Any]],
        audit_actor: AuditActor | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """批量插入行；传入 session 时只执行 SQL，不管理其事务或生命周期。"""
        statement = self.build_insert_rows_stmt(rows=rows, audit_actor=audit_actor)
        if statement is not None:
            async with self._write_session(session) as active_session:
                await active_session.execute(statement)

    def build_insert_instances_stmt(
        self,
        *,
        items: list[T],
        audit_actor: AuditActor | None = None,
    ) -> Insert | None:
        if not items:
            return None
        self._assert_instances_model_match(items)
        values = [item.prepare_insert_values(audit_actor=audit_actor) for item in items]
        return insert(self.model_cls).values(values)

    async def insert_instances(
        self,
        *,
        items: list[T],
        audit_actor: AuditActor | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        """批量插入实例；传入 session 时由 ORM 跟踪并 flush，空输入不做 I/O。"""
        if not items:
            return
        self._assert_instances_model_match(items)
        if session is not None:
            await self._insert_instances_in_session(
                items,
                session=session,
                audit_actor=audit_actor,
            )
            return
        statement = self.build_insert_instances_stmt(
            items=items,
            audit_actor=audit_actor,
        )
        if statement is None:
            return
        async with self._write_session(None) as owned_session:
            await owned_session.execute(statement)
        for item in items:
            make_transient_to_detached(item)

    async def _insert_instances_in_session(
        self,
        items: list[T],
        *,
        session: AsyncSession,
        audit_actor: AuditActor | None,
    ) -> None:
        """用 ORM 管理插入状态，同时保留显式 None 不触发列默认值的语义。"""
        rows = [item.prepare_insert_values(audit_actor=audit_actor) for item in items]
        mapper = inspect(self.model_cls)
        explicit_nulls: list[dict[str, None]] = []
        for item, values in zip(items, rows, strict=True):
            null_values: dict[str, None] = {}
            for column_name, value in values.items():
                column = mapper.column_attrs[column_name].columns[0]
                if (
                    value is None
                    and not column.type.should_evaluate_none
                    and (
                        column.default is not None or column.server_default is not None
                    )
                ):
                    setattr(item, column_name, null())
                    null_values[column_name] = None
            explicit_nulls.append(null_values)
        try:
            session.add_all(items)
            await session.flush()
        finally:
            # 成功后避免 NULL 表达式引起隐式加载；失败或取消后恢复原值，供回滚后重试。
            for item, null_values in zip(items, explicit_nulls, strict=True):
                item.apply_persisted_values(null_values)
