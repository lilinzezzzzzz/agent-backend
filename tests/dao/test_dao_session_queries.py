from datetime import datetime

import pytest

from internal.dao.agent_audit import AgentAuditDao
from internal.dao.agent_conversation import AgentMessageDao, AgentSessionDao
from internal.dao.external_identity import ExternalIdentityDao
from internal.dao.user import UserDao


@pytest.mark.asyncio
async def test_business_queries_share_uncommitted_session(db_session):
    def unexpected_provider(**_options):
        raise AssertionError("business queries must not open another session")

    user_dao = UserDao(session_provider=unexpected_provider)
    identity_dao = ExternalIdentityDao(session_provider=unexpected_provider)
    session_dao = AgentSessionDao(session_provider=unexpected_provider)
    message_dao = AgentMessageDao(session_provider=unexpected_provider)
    audit_dao = AgentAuditDao(session_provider=unexpected_provider)
    user = user_dao.create(username="transaction-user", account="test", phone="test")
    user_id = user.id
    identity = identity_dao.create(
        user_id=user_id,
        provider="test",
        connection_key="test",
        subject="test",
        last_authenticated_at=datetime(2026, 1, 1),
    )
    conversation = session_dao.create(
        session_id="transaction-session",
        user_id=user_id,
        entrypoint="test",
        status="active",
    )
    message = message_dao.create(
        message_id="transaction-message",
        session_id=conversation.session_id,
        run_id="transaction-run",
        user_id=user_id,
        role="user",
        content="hello",
        message_metadata={"source": "test"},
    )
    audit = audit_dao.create(
        run_id="transaction-run",
        agent_name="test",
        user_id=user_id,
        user_input="hello",
        max_steps=1,
        status="running",
        started_at=datetime(2026, 1, 1),
        audit_metadata={"source": "test"},
    )
    pairs = (
        (user_dao, user),
        (identity_dao, identity),
        (session_dao, conversation),
        (message_dao, message),
        (audit_dao, audit),
    )
    async with db_session() as session:
        transaction = await session.begin()
        for dao, row in pairs:
            await dao.insert(row, session=session)

        assert await user_dao.get_by_phone("test", session=session) is user
        assert (
            await user_dao.get_by_username("transaction-user", session=session) is user
        )
        assert await user_dao.is_phone_exist("test", session=session)
        assert await identity_dao.get_all_by_user_id(user_id, session=session) == [
            identity
        ]
        assert (
            await session_dao.get_by_session_id_for_user(
                session_id="transaction-session",
                user_id=user_id,
                session=session,
            )
            is conversation
        )
        assert await message_dao.list_recent_messages(
            user_id=user_id,
            session_id="transaction-session",
            limit=10,
            max_chars=100,
            session=session,
        ) == [message]
        assert (
            await audit_dao.get_by_run_id("transaction-run", session=session) is audit
        )
        assert message.message_metadata == {"source": "test"}
        assert audit.audit_metadata == {"source": "test"}

        await transaction.rollback()
        for dao, _ in pairs:
            assert await dao.fetch_all(dao.select_stmt(), session=session) == []
