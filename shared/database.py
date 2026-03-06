"""
Shared async database setup using SQLAlchemy + asyncpg.
Used by all FastAPI microservices (Django uses its own ORM).
"""
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
import redis.asyncio as aioredis

from shared.config_loader import get_app_settings

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────
# PostgreSQL
# ─────────────────────────────────────────────
_engine = None
_async_session_factory = None


def _build_db_url() -> str:
    cfg = get_app_settings().get("database", {}).get("default", {})
    host = os.getenv("DB_HOST", "localhost")
    port = cfg.get("port", 5432)
    name = os.getenv("DB_NAME", "memory_engine")
    user = os.getenv("DB_USER", "postgres")
    password = os.getenv("DB_PASSWORD", "postgres")
    return f"postgresql+asyncpg://{user}:{password}@{host}:{port}/{name}"


def get_engine():
    global _engine
    if _engine is None:
        cfg = get_app_settings().get("database", {}).get("default", {})
        _engine = create_async_engine(
            _build_db_url(),
            pool_size=cfg.get("pool_size", 20),
            max_overflow=cfg.get("max_overflow", 40),
            pool_timeout=cfg.get("pool_timeout", 30),
            pool_recycle=cfg.get("pool_recycle", 3600),
            echo=False,
        )
    return _engine


def get_session_factory() -> async_sessionmaker:
    global _async_session_factory
    if _async_session_factory is None:
        _async_session_factory = async_sessionmaker(
            get_engine(), expire_on_commit=False, class_=AsyncSession
        )
    return _async_session_factory


@asynccontextmanager
async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    factory = get_session_factory()
    async with factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# FastAPI dependency
async def db_dependency() -> AsyncGenerator[AsyncSession, None]:
    async with get_db_session() as session:
        yield session


# ─────────────────────────────────────────────
# Redis
# ─────────────────────────────────────────────
_redis_pools: dict = {}


def get_redis(db: int = 0) -> aioredis.Redis:
    if db not in _redis_pools:
        url = os.getenv("REDIS_URL", "redis://localhost:6379")
        _redis_pools[db] = aioredis.from_url(
            url,
            db=db,
            encoding="utf-8",
            decode_responses=True,
            max_connections=50,
        )
    return _redis_pools[db]


def get_session_redis() -> aioredis.Redis:
    cfg = get_app_settings().get("redis", {})
    return get_redis(cfg.get("session_db", 0))


def get_cache_redis() -> aioredis.Redis:
    cfg = get_app_settings().get("redis", {})
    return get_redis(cfg.get("cache_db", 1))


def get_rate_limit_redis() -> aioredis.Redis:
    cfg = get_app_settings().get("redis", {})
    return get_redis(cfg.get("rate_limit_db", 3))


# ─────────────────────────────────────────────
# Conversation Session Store
# ─────────────────────────────────────────────
class ConversationSession:
    """
    Stores conversation state in Redis.
    Key: conv:{channel}:{sender_id}
    """

    SESSION_PREFIX = "conv"
    TTL_SECONDS = 86400  # 24 hours

    def __init__(self):
        self.redis = get_session_redis()

    def _key(self, channel: str, sender_id: str) -> str:
        return f"{self.SESSION_PREFIX}:{channel}:{sender_id}"

    async def get(self, channel: str, sender_id: str) -> Optional[dict]:
        key = self._key(channel, sender_id)
        data = await self.redis.get(key)
        return json.loads(data) if data else None

    async def set(self, channel: str, sender_id: str, session_data: dict) -> None:
        key = self._key(channel, sender_id)
        await self.redis.setex(key, self.TTL_SECONDS, json.dumps(session_data))

    async def update_turns(self, channel: str, sender_id: str, role: str, content: str) -> dict:
        session = await self.get(channel, sender_id) or {
            "channel": channel,
            "sender_id": sender_id,
            "language": "en",
            "turns": [],
            "context": {},
            "turn_count": 0,
        }
        session["turns"].append({"role": role, "content": content})
        session["turn_count"] += 1

        # Keep last N turns in session
        max_turns = 20
        if len(session["turns"]) > max_turns:
            session["turns"] = session["turns"][-max_turns:]

        await self.set(channel, sender_id, session)
        return session

    async def delete(self, channel: str, sender_id: str) -> None:
        key = self._key(channel, sender_id)
        await self.redis.delete(key)

    async def set_language(self, channel: str, sender_id: str, lang: str) -> None:
        session = await self.get(channel, sender_id) or {}
        session["language"] = lang
        await self.set(channel, sender_id, session)


_conversation_session: Optional[ConversationSession] = None


def get_conversation_session() -> ConversationSession:
    global _conversation_session
    if _conversation_session is None:
        _conversation_session = ConversationSession()
    return _conversation_session
