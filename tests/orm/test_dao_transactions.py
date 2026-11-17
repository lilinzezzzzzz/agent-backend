from asyncio import CancelledError
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import Integer, String, inspect, select, text
from sqlalchemy.exc import IntegrityError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from pkg.database import AuditActor, BaseDao, JSONType, ModelMixin


class TransactionItem(ModelMixin):
    __tablename__ = "dao_transaction_items"

    name: Mapped[str] = mapped_column(String(64))
    client_value: Mapped[int | None] = mapped_column(Integer, default=7)
    server_value: Mapped[str | None] = mapped_column(
        String(32), server_default=text("'default'")
    )
    payload: Mapped[dict | None] = mapped_column(JSONType(), default=dict)


class TransactionLog(ModelMixin):
    __tablename__ = "dao_transaction_logs"

    message: Mapped[str] = mapped_column(String(64))


class ItemDao(BaseDao[TransactionItem]):
    _model_cls = TransactionItem


class LogDao(BaseDao[TransactionLog]):
    _model_cls = TransactionLog


@pytest.fixture
def daos(db_session):
    return (
        ItemDao(session_provider=db_session),
        LogDao(session_provider=db_session),
    )


def forbid_owned_sessions(dao, monkeypatch):
    def unexpected_provider(**_options):
        raise AssertionError("caller-owned operations must use the supplied session")

    monkeypatch.setattr(dao, "_session_provider", unexpected_provider)
    monkeypatch.setattr(dao, "_read_session_provider", unexpected_provider)


def watch_session_ownership(session, monkeypatch):
    spies = []
    for method in ("begin", "begin_nested", "commit", "rollback", "close"):
        mock_cls = MagicMock if method in {"begin", "begin_nested"} else AsyncMock
        spy = mock_cls(side_effect=AssertionError(f"DAO must not call {method}"))
        monkeypatch.setattr(session, method, spy)
        spies.append(spy)
    return spies


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [True, False])
async def test_cross_dao_writes_follow_caller_transaction(
    db_session,
    daos,
    monkeypatch,
    commit,
):
    item_dao, log_dao = daos
    existing = item_dao.create(name="before")
    await item_dao.insert(existing)
    existing_id = existing.id
    inserted = item_dao.create(name="single")
    batch = [item_dao.create(name="batch-1"), item_dao.create(name="batch-2")]
    actor = AuditActor.system()

    async with db_session() as session:
        transaction = await session.begin()
        with monkeypatch.context() as scoped:
            for dao in daos:
                forbid_owned_sessions(dao, scoped)
            spies = watch_session_ownership(session, scoped)
            await item_dao.insert(inserted, session=session, audit_actor=actor)
            await item_dao.insert_instances(items=batch, session=session)
            await item_dao.insert_rows(rows=[{"name": "row"}], session=session)
            await log_dao.insert_rows(rows=[{"message": "audit"}], session=session)
            # 独立提交路径返回 detached 实例；事务路径应将其纳入同一 session。
            await item_dao.update(existing, name="after", session=session)
            assert inspect(existing).session is session.sync_session
            assert inspect(inserted).persistent
            assert (
                await item_dao.query_by_primary_id(inserted.id, session=session)
                is inserted
            )
            fetched = await item_dao.query_by_ids(
                [inserted.id, *[item.id for item in batch]],
                session=session,
            )
            assert len(fetched) == 3
            assert session.in_transaction()
            for spy in spies:
                spy.assert_not_called()

        if commit:
            await transaction.commit()
            assert inspect(inserted).persistent
        else:
            await transaction.rollback()
            assert inspect(inserted).transient
            assert all(inspect(item).transient for item in batch)
            assert inspect(existing).expired
            await session.refresh(existing)
            assert existing.name == "before"

    persisted = await item_dao.query_by_primary_id(existing_id)
    assert persisted.name == ("after" if commit else "before")
    assert len(await item_dao.fetch_all(item_dao.select_stmt())) == (5 if commit else 1)
    assert len(await log_dao.fetch_all(log_dao.select_stmt())) == (1 if commit else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [True, False])
async def test_transaction_insert_preserves_defaults_and_explicit_nulls(daos, batch):
    item_dao, _ = daos
    defaulted = item_dao.create(name="defaulted")
    explicit = item_dao.create(
        name="explicit",
        client_value=None,
        server_value=None,
        payload=None,
    )
    zero = item_dao.create(name="zero", client_value=0)
    async with item_dao.transaction(autoflush=False) as session:
        if batch:
            await item_dao.insert_instances(
                items=[defaulted, explicit, zero],
                session=session,
            )
        else:
            for item in (defaulted, explicit, zero):
                await item_dao.insert(item, session=session)
        assert defaulted.client_value == 7
        assert defaulted.server_value == "default"
        assert explicit.client_value is None
        assert explicit.server_value is None
        assert explicit.payload is None
        # Python 都返回 None，但 JSON null 不能被转换成 SQL NULL。
        assert (
            await session.scalar(
                select(TransactionItem.payload.is_(None)).where(
                    TransactionItem.id == explicit.id
                )
            )
            is False
        )

    reloaded = await item_dao.query_by_primary_id(explicit.id)
    assert reloaded.client_value is None
    assert reloaded.server_value is None
    assert reloaded.payload is None
    assert (await item_dao.query_by_primary_id(zero.id)).client_value == 0


@pytest.mark.asyncio
async def test_soft_delete_and_restore_share_session_and_rollback(daos, db_session):
    item_dao, _ = daos
    item = item_dao.create(name="active")
    await item_dao.insert(item)
    item_id = item.id
    async with db_session() as session:
        transaction = await session.begin()
        attached = await item_dao.query_by_primary_id(item_id, session=session)
        await item_dao.update(attached, name="changed", session=session)
        await item_dao.soft_delete(attached, session=session)
        assert await item_dao.query_by_primary_id(item_id, session=session) is None
        assert await item_dao.query_by_ids([item_id], session=session) == []
        assert (
            await item_dao.query_by_primary_id(
                item_id,
                include_deleted=True,
                session=session,
            )
            is attached
        )
        await item_dao.restore(attached, session=session)
        assert attached.deleted_at is None
        assert await item_dao.query_by_primary_id(item_id, session=session) is attached
        await transaction.rollback()
        await session.refresh(attached)
        assert attached.name == "active"
        assert attached.deleted_at is None


@pytest.mark.asyncio
async def test_failed_insert_leaves_transaction_recovery_to_caller(
    daos,
    db_session,
    monkeypatch,
):
    item_dao, _ = daos
    item = item_dao.create(name="pending")
    async with db_session() as session:
        transaction = await session.begin()
        with monkeypatch.context() as scoped:
            forbid_owned_sessions(item_dao, scoped)
            spies = watch_session_ownership(session, scoped)
            await item_dao.insert(item, session=session)
            with pytest.raises(IntegrityError):
                await item_dao.insert_rows(rows=[{"name": None}], session=session)
            assert session.in_transaction()
            for spy in spies:
                spy.assert_not_called()
        await transaction.rollback()
        assert inspect(item).transient
        # 原实例回滚后可以再次插入，DAO 没有将其提前标为 detached。
        async with session.begin():
            await item_dao.insert(item, session=session)

    assert (await item_dao.query_by_primary_id(item.id)).name == "pending"


@pytest.mark.asyncio
async def test_flush_error_requires_caller_rollback(daos, db_session, monkeypatch):
    item_dao, _ = daos
    item = item_dao.create(name=None)
    async with db_session() as session:
        with monkeypatch.context() as scoped:
            spies = watch_session_ownership(session, scoped)
            with pytest.raises(IntegrityError):
                await item_dao.insert(item, session=session)
            assert session.in_transaction()
            assert not session.is_active
            for spy in spies:
                spy.assert_not_called()
        await session.rollback()
        assert session.is_active
        assert inspect(item).transient
        item.name = "retry"
        await item_dao.insert(item, session=session)
        await session.commit()

    assert (await item_dao.query_by_primary_id(item.id)).name == "retry"


@pytest.mark.asyncio
@pytest.mark.parametrize("batch", [False, True])
async def test_explicit_nulls_survive_failed_insert_and_retry(
    daos,
    db_session,
    batch,
):
    item_dao, _ = daos
    items = [
        item_dao.create(
            name=None,
            client_value=None,
            server_value=None,
            payload=None,
        )
    ]
    if batch:
        items.append(
            item_dao.create(
                name="second",
                client_value=None,
                server_value=None,
                payload=None,
            )
        )

    async with db_session() as session:
        with pytest.raises(IntegrityError):
            if batch:
                await item_dao.insert_instances(items=items, session=session)
            else:
                await item_dao.insert(items[0], session=session)
        await session.rollback()
        for item in items:
            assert inspect(item).transient
            assert item.client_value is None
            assert item.server_value is None

        items[0].name = "retry"
        async with session.begin():
            if batch:
                await item_dao.insert_instances(items=items, session=session)
            else:
                await item_dao.insert(items[0], session=session)
            for item in items:
                assert item.client_value is None
                assert item.server_value is None
                assert item.payload is None

    for item in items:
        persisted = await item_dao.query_by_primary_id(item.id)
        assert persisted is not None
        assert persisted.client_value is None
        assert persisted.server_value is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "operation",
    ["insert", "insert_rows", "insert_instances", "update", "execute_update"],
)
async def test_owned_writes_accept_zero_argument_session_provider(
    db_session,
    operation,
):
    @asynccontextmanager
    async def provider() -> AsyncGenerator[AsyncSession, None]:
        async with db_session() as session:
            yield session

    dao = ItemDao(session_provider=provider)
    item = dao.create(name="before")
    if operation in {"update", "execute_update"}:
        async with db_session() as session, session.begin():
            session.add(item)

    if operation == "insert":
        await dao.insert(item)
    elif operation == "insert_rows":
        await dao.insert_rows(rows=[{"id": item.id, "name": item.name}])
    elif operation == "insert_instances":
        await dao.insert_instances(items=[item])
    elif operation == "update":
        await dao.update(item, name="after")
    else:
        statement = dao.update_stmt(
            TransactionItem.id == item.id,
            values={"name": "after"},
        )
        assert await dao.execute_update(statement) == 1

    persisted = await dao.query_by_primary_id(item.id)
    assert persisted is not None
    assert persisted.name == (
        "after" if operation in {"update", "execute_update"} else "before"
    )


@pytest.mark.asyncio
async def test_cancelled_insert_restores_explicit_nulls_without_ending_transaction(
    daos,
    db_session,
    monkeypatch,
):
    item_dao, _ = daos
    item = item_dao.create(name="cancelled", client_value=None, server_value=None)
    async with db_session() as session:
        with monkeypatch.context() as scoped:
            spies = watch_session_ownership(session, scoped)
            scoped.setattr(session, "flush", AsyncMock(side_effect=CancelledError))
            with pytest.raises(CancelledError):
                await item_dao.insert(item, session=session)
            assert item.client_value is None
            assert item.server_value is None
            assert session.in_transaction()
            for spy in spies:
                spy.assert_not_called()
        await session.rollback()
        async with session.begin():
            await item_dao.insert(item, session=session)
            assert item.client_value is None
            assert item.server_value is None
    persisted = await item_dao.query_by_primary_id(item.id)
    assert persisted is not None
    assert persisted.client_value is None
    assert persisted.server_value is None


@pytest.mark.asyncio
async def test_update_rejects_foreign_session_without_mutating_instance(
    daos,
    db_session,
):
    item_dao, _ = daos
    item = item_dao.create(name="original")
    await item_dao.insert(item)
    async with db_session() as first, db_session() as second:
        attached = await item_dao.query_by_primary_id(item.id, session=first)
        with pytest.raises(InvalidRequestError, match="already attached"):
            await item_dao.update(attached, name="unexpected", session=second)
        assert attached.name == "original"


@pytest.mark.asyncio
async def test_empty_batches_do_not_open_or_flush_session(
    daos,
    db_session,
    monkeypatch,
):
    item_dao, _ = daos
    forbid_owned_sessions(item_dao, monkeypatch)
    async with db_session() as session:
        monkeypatch.setattr(session, "flush", AsyncMock(side_effect=AssertionError))
        await item_dao.insert_instances(items=[], session=session)
        await item_dao.insert_rows(rows=[], session=session)
        assert await item_dao.query_by_ids([], session=session) == []
        assert not session.in_transaction()
