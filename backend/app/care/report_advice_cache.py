"""Shared cache for validated advice, separate from report source transactions."""

from hashlib import sha256
import logging

from sqlalchemy import Column, JSON, String, text
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from ..database import Base, SessionLocal
from ..deployment import role
from ..robot_records import now
from .report_advice import PROMPT_VERSION, advice_enabled, generate_advice


LOGGER = logging.getLogger(__name__)


class TemplateAdviceCache(Base):
    __tablename__ = 'robot_record_template_advice_cache'

    cache_key = Column(String(64), primary_key=True)
    suggestions_json = Column(JSON, nullable=False)
    provider = Column(String(32), nullable=False)
    model = Column(String(160), nullable=False)
    updated_at = Column(String(32), nullable=False)


def cache_key(source_snapshot_hash):
    return sha256((PROMPT_VERSION + source_snapshot_hash).encode()).hexdigest()


def cache_timeouts(db):
    if db.bind.dialect.name == 'postgresql':
        db.execute(text("SET LOCAL statement_timeout = '750ms'"))
        db.execute(text("SET LOCAL lock_timeout = '350ms'"))


def read_cached(key):
    with SessionLocal.begin() as db:
        cache_timeouts(db)
        row = db.get(TemplateAdviceCache, key)
        return row.suggestions_json if row else None


def store_cached(key, result):
    suggestions, provider, model = result
    # This derived row does not need the recording writer lock. Its primary
    # key arbitrates concurrent generations for the same immutable snapshot.
    with SessionLocal.begin() as db:
        cache_timeouts(db)
        insert = postgres_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
        statement = insert(TemplateAdviceCache).values(
            cache_key=key, suggestions_json=suggestions, provider=provider, model=model, updated_at=now(),
        ).on_conflict_do_nothing(index_elements=[TemplateAdviceCache.cache_key])
        db.execute(statement)
        return db.get(TemplateAdviceCache, key).suggestions_json


def resolve_advice(dto, *, allow_generate):
    """Replace the rule paragraph only after a successful shared cache read/write."""
    if not advice_enabled():
        return dto
    key = cache_key(dto['source_snapshot_hash'])
    try:
        suggestions = read_cached(key)
        if suggestions is None and allow_generate and role() != 'central':
            result = generate_advice(dto)
            if result is not None:
                suggestions = store_cached(key, result)
    except SQLAlchemyError as exc:
        LOGGER.warning('Template advice cache unavailable (%s)', type(exc).__name__)
        return dto
    if isinstance(suggestions, list) and len(suggestions) == 1 and isinstance(suggestions[0], str):
        return dict(dto, suggestions=suggestions)
    return dto
