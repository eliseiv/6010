"""FastAPI dependency providers wiring repositories, services and the LLM client."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.db.session import get_db_session, get_session_factory
from app.repositories.chat_messages import ChatMessageRepository
from app.repositories.transcriptions import TranscriptionRepository
from app.services.chat import ChatService
from app.services.ingest import IngestService
from app.services.llm import LLMClient
from app.services.provider_costs import UsageRecorder
from app.services.runtime_config import RuntimeConfig, load_runtime_config

SessionDep = Annotated[AsyncSession, Depends(get_db_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


def get_transcription_repo(session: SessionDep) -> TranscriptionRepository:
    """Provide a TranscriptionRepository bound to the request session."""
    return TranscriptionRepository(session)


def get_message_repo(session: SessionDep) -> ChatMessageRepository:
    """Provide a ChatMessageRepository bound to the request session."""
    return ChatMessageRepository(session)


def get_ingest_service(
    repo: Annotated[TranscriptionRepository, Depends(get_transcription_repo)],
) -> IngestService:
    """Provide the ingest service."""
    return IngestService(repo)


async def get_runtime_config(session: SessionDep, settings: SettingsDep) -> RuntimeConfig:
    """Provide the effective configuration: environment plus CRM overrides."""
    return await load_runtime_config(session, settings)


RuntimeDep = Annotated[RuntimeConfig, Depends(get_runtime_config)]


def get_usage_recorder(
    session_factory: Annotated[async_sessionmaker[AsyncSession], Depends(get_session_factory)],
) -> UsageRecorder:
    """Provide the per-request recorder of paid provider calls."""
    return UsageRecorder(session_factory)


UsageDep = Annotated[UsageRecorder, Depends(get_usage_recorder)]


def get_llm_client(settings: SettingsDep, runtime: RuntimeDep, recorder: UsageDep) -> LLMClient:
    """Provide the OpenAI LLM client."""
    return LLMClient(settings, runtime=runtime, recorder=recorder)


def get_chat_service(
    session: SessionDep,
    transcription_repo: Annotated[TranscriptionRepository, Depends(get_transcription_repo)],
    message_repo: Annotated[ChatMessageRepository, Depends(get_message_repo)],
    llm: Annotated[LLMClient, Depends(get_llm_client)],
    runtime: RuntimeDep,
    recorder: UsageDep,
) -> ChatService:
    """Provide the chat orchestration service."""
    return ChatService(
        session=session,
        transcription_repo=transcription_repo,
        message_repo=message_repo,
        llm=llm,
        model=runtime.model,
        token_budget=runtime.token_budget,
        history_limit=runtime.history_limit,
        usage=recorder,
    )
