from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Generator

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker

DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./ndr_rescue.db")

connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}
engine = create_engine(DATABASE_URL, connect_args=connect_args, pool_pre_ping=True)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class BrandConfig(Base):
    __tablename__ = "brand_configs"

    id = Column(Integer, primary_key=True, index=True)
    brand_name = Column(String(120), unique=True, nullable=False, index=True)
    tone = Column(String(64), nullable=False, default="warm")
    allowed_actions_json = Column(Text, nullable=False, default='["reattempt","address_update","payment_mode","rto"]')
    languages_json = Column(Text, nullable=False, default='["en","hinglish","hi","ta"]')
    rto_baseline_inr = Column(Float, nullable=False, default=175.0)
    max_reminders = Column(Integer, nullable=False, default=1)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class Conversation(Base):
    __tablename__ = "conversations"

    id = Column(String(64), primary_key=True, index=True)
    awb = Column(String(64), nullable=False, index=True)
    brand = Column(String(120), nullable=False, default="Dellivery")
    customer_name = Column(String(120), nullable=True)
    phone_masked = Column(String(32), nullable=True)
    city = Column(String(120), nullable=True)
    state = Column(String(120), nullable=True)
    pincode = Column(String(16), nullable=True)
    cod_amount_inr = Column(Float, nullable=False, default=0.0)
    reason_code = Column(String(64), nullable=False, default="CUSTOMER_NOT_REACHABLE")
    language = Column(String(16), nullable=False, default="en")
    status = Column(String(32), nullable=False, default="OPEN", index=True)
    pending_action_json = Column(Text, nullable=True)
    human_takeover = Column(Boolean, nullable=False, default=False)
    reminder_sent = Column(Boolean, nullable=False, default=False)
    opted_out = Column(Boolean, nullable=False, default=False)
    llm_input_tokens = Column(Integer, nullable=False, default=0)
    llm_output_tokens = Column(Integer, nullable=False, default=0)
    llm_cost_inr = Column(Float, nullable=False, default=0.0)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)
    resolved_at = Column(DateTime(timezone=True), nullable=True)

    messages = relationship("Message", back_populates="conversation", cascade="all, delete-orphan")
    timeline_events = relationship("TimelineEvent", back_populates="conversation", cascade="all, delete-orphan")

class CallLog(Base):
    __tablename__ = "call_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(String, index=True, nullable=False)
    awb = Column(String, index=True, nullable=False)
    provider = Column(String, default="mock")
    provider_call_sid = Column(String, nullable=True)
    direction = Column(String, default="outbound")
    phone_masked = Column(String, nullable=True)
    status = Column(String, default="initiated")  # initiated, answered, completed, no_answer, failed
    dtmf_digit = Column(String, nullable=True)
    transcript_masked = Column(Text, nullable=True)
    duration_sec = Column(Integer, default=0)
    created_at = Column(DateTime, default=utcnow)

class Message(Base):
    __tablename__ = "messages"

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(String(64), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    sender = Column(String(32), nullable=False)
    language = Column(String(16), nullable=False, default="en")
    text = Column(Text, nullable=False)
    masked_text = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    conversation = relationship("Conversation", back_populates="messages")


class TimelineEvent(Base):
    __tablename__ = "timeline_events"

    id = Column(Integer, primary_key=True, autoincrement=True)
    conversation_id = Column(String(64), ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    awb = Column(String(64), nullable=False, index=True)
    event_type = Column(String(64), nullable=False)
    source = Column(String(32), nullable=False)
    summary_masked = Column(Text, nullable=False)
    metadata_masked_json = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)

    conversation = relationship("Conversation", back_populates="timeline_events")


class TMSOutbox(Base):
    __tablename__ = "tms_outbox"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_tms_outbox_idempotency_key"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    awb = Column(String(64), nullable=False, index=True)
    conversation_id = Column(String(64), nullable=True, index=True)
    action = Column(String(32), nullable=False)
    endpoint = Column(String(255), nullable=False)
    idempotency_key = Column(String(160), nullable=False)
    payload_json = Column(Text, nullable=False)
    status = Column(String(32), nullable=False, default="pending", index=True)
    http_status = Column(Integer, nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    response_summary = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow, nullable=False)


class OptOut(Base):
    __tablename__ = "opt_outs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    awb = Column(String(64), unique=True, nullable=False, index=True)
    phone_masked = Column(String(32), nullable=True)
    source = Column(String(32), nullable=False, default="customer_stop")
    created_at = Column(DateTime(timezone=True), default=utcnow, nullable=False)


Index("ix_timeline_awb_created", TimelineEvent.awb, TimelineEvent.created_at)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)


def get_db() -> Generator:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
