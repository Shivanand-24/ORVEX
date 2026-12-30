from typing import List
from uuid import UUID
from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user
from app.core.authorization import require_org_member, verify_org_membership
from app.core.errors import ForbiddenError, NotFoundError
from app.db.session import get_db_session
from app.embeddings import EmbeddingGateway, get_embedding_gateway
from app.llm import LLMGateway, get_llm_gateway
from app.models.membership import OrganizationMembership
from app.models.user import User
from app.repositories.conversation_repository import conversation_repository
from app.repositories.message_repository import message_repository
from app.schemas.assistant import (
    ChatPromptRequest,
    ChatResponse,
    ConversationCreate,
    ConversationResponse,
    ConversationUpdate,
    MessageCreate,
    MessageResponse,
)
from app.services.assistant_conversation_service import assistant_conversation_service
from app.services.assistant_message_service import assistant_message_service

router = APIRouter()


async def _assert_conversation_access(
    db: AsyncSession,
    conversation_id: UUID,
    membership: OrganizationMembership,
) -> None:
    """Verify conversation belongs to caller's org and is owned by caller (or caller is admin)."""
    conversation = await conversation_repository.get_by_id(db, conversation_id)
    if not conversation or conversation.organization_id != membership.organization_id:
        raise NotFoundError(f"Conversation with ID '{conversation_id}' not found.")

    if membership.role != "admin" and conversation.user_id != membership.user_id:
        raise ForbiddenError("Access to this conversation is denied.")


# ==========================================
# Conversation Endpoints
# ==========================================

@router.post(
    "/conversations",
    response_model=ConversationResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Conversation",
    description="Create a new assistant conversation session for an organization.",
)
async def create_conversation(
    payload: ConversationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db_session),
) -> ConversationResponse:
    await verify_org_membership(
        db,
        organization_id=payload.organization_id,
        current_user=current_user,
    )
    return await assistant_conversation_service.create_conversation(
        db,
        payload,
        actor_user_id=current_user.id,
    )


@router.get(
    "/conversations",
    response_model=List[ConversationResponse],
    status_code=status.HTTP_200_OK,
    summary="List Conversations",
    description="List assistant conversations within the specified organization (scoped to caller unless admin).",
)
async def list_conversations(
    response: Response,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination limit"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[ConversationResponse]:
    owner_user_id = None if membership.role == "admin" else membership.user_id
    conversations = await assistant_conversation_service.list_conversations(
        db,
        organization_id=membership.organization_id,
        user_id=owner_user_id,
        skip=skip,
        limit=limit,
    )
    total = await assistant_conversation_service.count_conversations(
        db,
        organization_id=membership.organization_id,
        user_id=owner_user_id,
    )
    response.headers["X-Total-Count"] = str(total)
    return conversations


@router.get(
    "/conversations/{conversation_id}",
    response_model=ConversationResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Conversation",
    description="Retrieve a conversation session by UUID.",
)
async def get_conversation(
    conversation_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> ConversationResponse:
    await _assert_conversation_access(db, conversation_id, membership)
    return await assistant_conversation_service.get_conversation(
        db, conversation_id, organization_id=membership.organization_id
    )


@router.patch(
    "/conversations/{conversation_id}",
    response_model=ConversationResponse,
    status_code=status.HTTP_200_OK,
    summary="Update Conversation",
    description="Update a conversation's title.",
)
async def update_conversation(
    conversation_id: UUID,
    payload: ConversationUpdate,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> ConversationResponse:
    await _assert_conversation_access(db, conversation_id, membership)
    return await assistant_conversation_service.update_conversation(
        db, conversation_id, payload, organization_id=membership.organization_id
    )


@router.delete(
    "/conversations/{conversation_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete Conversation",
    description="Delete a conversation and cascade delete all its messages.",
)
async def delete_conversation(
    conversation_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> None:
    await _assert_conversation_access(db, conversation_id, membership)
    await assistant_conversation_service.delete_conversation(
        db, conversation_id, organization_id=membership.organization_id
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ==========================================
# Message Endpoints
# ==========================================

@router.post(
    "/conversations/{conversation_id}/messages",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create Message",
    description="Persist a new message inside a conversation (without AI response generation).",
)
async def create_message(
    conversation_id: UUID,
    payload: MessageCreate,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> MessageResponse:
    await _assert_conversation_access(db, conversation_id, membership)
    message = await assistant_message_service.create_message(
        db, conversation_id, payload, organization_id=membership.organization_id
    )
    return MessageResponse.model_validate(message)


@router.post(
    "/conversations/{conversation_id}/chat",
    response_model=ChatResponse,
    status_code=status.HTTP_200_OK,
    summary="Generate Assistant Chat Reply",
    description="Submit a user prompt, execute generation through the LLM Gateway, and persist the conversation turn.",
)
async def chat_conversation(
    conversation_id: UUID,
    payload: ChatPromptRequest,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
    gateway: LLMGateway = Depends(get_llm_gateway),
    embedding_gateway: EmbeddingGateway = Depends(get_embedding_gateway),
) -> ChatResponse:
    await _assert_conversation_access(db, conversation_id, membership)
    return await assistant_message_service.generate_chat_turn(
        db=db,
        conversation_id=conversation_id,
        schema=payload,
        organization_id=membership.organization_id,
        gateway=gateway,
        embedding_gateway=embedding_gateway,
    )


@router.get(
    "/conversations/{conversation_id}/messages",
    response_model=List[MessageResponse],
    status_code=status.HTTP_200_OK,
    summary="List Conversation Messages",
    description="Retrieve all messages belonging to a conversation ordered chronologically.",
)
async def list_messages(
    conversation_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    skip: int = Query(0, ge=0, description="Pagination skip offset"),
    limit: int = Query(100, ge=1, le=1000, description="Pagination limit"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> List[MessageResponse]:
    await _assert_conversation_access(db, conversation_id, membership)
    messages = await assistant_message_service.list_messages(
        db,
        conversation_id,
        organization_id=membership.organization_id,
        skip=skip,
        limit=limit,
    )
    return [MessageResponse.model_validate(m) for m in messages]


@router.get(
    "/messages/{message_id}",
    response_model=MessageResponse,
    status_code=status.HTTP_200_OK,
    summary="Get Message",
    description="Retrieve a single message by UUID.",
)
async def get_message(
    message_id: UUID,
    organization_id: UUID = Query(..., description="Tenant organization ID (required)"),
    membership: OrganizationMembership = Depends(require_org_member),
    db: AsyncSession = Depends(get_db_session),
) -> MessageResponse:
    message = await message_repository.get_by_id(db, message_id)
    if not message:
        raise NotFoundError(f"Message with ID '{message_id}' not found.")
    await _assert_conversation_access(db, message.conversation_id, membership)
    return MessageResponse.model_validate(message)
