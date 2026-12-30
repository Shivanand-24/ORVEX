from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Literal, Sequence
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import BadRequestError
from app.embeddings import EmbeddingGateway
from app.execution.context import ExecutionContext
from app.execution.interfaces import ToolRegistry
from app.execution.knowledge_provider import RAGKnowledgeProvider
from app.models.knowledge import KnowledgeSource

ToolRiskLevel = Literal["read_only", "side_effect"]
ToolHandler = Callable[..., Awaitable[dict[str, Any]]]


# ==========================================
# Strict Tool Input Schemas (extra="forbid")
# ==========================================


class KnowledgeSearchInput(BaseModel):
    """Arguments accepted by the read-only `knowledge_search` tool."""

    model_config = ConfigDict(extra="forbid")

    query: str = Field(..., min_length=1, max_length=2000, description="Search query text")
    top_k: int = Field(5, ge=1, le=20, description="Maximum number of chunks to retrieve")
    source_ids: list[UUID] | None = Field(
        None,
        description="Optional subset of the agent's authorized knowledge source IDs",
    )

    @field_validator("query")
    @classmethod
    def validate_query_not_blank(cls, v: str) -> str:
        trimmed = v.strip()
        if not trimmed:
            raise ValueError("Search query cannot be empty or whitespace.")
        return trimmed


class ListKnowledgeSourcesInput(BaseModel):
    """Arguments accepted by the read-only `list_knowledge_sources` tool (no arguments)."""

    model_config = ConfigDict(extra="forbid")


# ==========================================
# Tool Definition
# ==========================================


@dataclass(frozen=True)
class ToolDefinition:
    """Declarative metadata and handler for an explicitly registered Agent tool."""

    name: str
    description: str
    input_schema: type[BaseModel]
    risk_level: ToolRiskLevel
    requires_approval: bool
    handler: ToolHandler

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "risk_level": self.risk_level,
            "requires_approval": self.requires_approval,
            "input_schema": self.input_schema.model_json_schema(),
        }


# ==========================================
# Built-in Read-Only Tool Handlers
# ==========================================


async def _handle_knowledge_search(
    args: KnowledgeSearchInput,
    context: ExecutionContext,
    *,
    db: AsyncSession | None = None,
    embedding_gateway: EmbeddingGateway | None = None,
    knowledge_provider: RAGKnowledgeProvider | None = None,
) -> dict[str, Any]:
    if db is None and knowledge_provider is None:
        raise BadRequestError("Database session or knowledge provider is required to execute 'knowledge_search'.")

    authorized_ids = set(context.authorized_knowledge_sources or [])
    if not authorized_ids:
        return {"chunks": [], "total_chunks": 0, "query": args.query, "degraded": False}

    if args.source_ids is not None:
        effective_source_ids = [sid for sid in args.source_ids if sid in authorized_ids]
        if not effective_source_ids:
            return {"chunks": [], "total_chunks": 0, "query": args.query, "degraded": False}
    else:
        effective_source_ids = list(authorized_ids)

    provider = knowledge_provider or RAGKnowledgeProvider(
        session=db,  # type: ignore[arg-type]
        gateway=embedding_gateway,
    )
    result = await provider.retrieve_structured(
        organization_id=context.organization_id,
        source_ids=effective_source_ids,
        query=args.query,
        limit=args.top_k,
    )
    chunks = [
        {
            "chunk_id": str(item.chunk_id),
            "document_id": str(item.document_id),
            "document_name": item.document_name,
            "source_id": str(item.source_id),
            "source_name": item.source_name,
            "score": float(item.score),
            "content": item.snippet,
        }
        for item in result.items
    ]
    return {
        "query": args.query,
        "total_chunks": len(chunks),
        "chunks": chunks,
        "degraded": result.degraded,
    }


async def _handle_list_knowledge_sources(
    _args: ListKnowledgeSourcesInput,
    context: ExecutionContext,
    *,
    db: AsyncSession | None = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    if db is None:
        raise BadRequestError("Database session is required to execute 'list_knowledge_sources'.")

    authorized_ids = list(context.authorized_knowledge_sources or [])
    if not authorized_ids:
        return {"sources": [], "total_sources": 0}

    stmt = (
        select(KnowledgeSource)
        .where(
            KnowledgeSource.organization_id == context.organization_id,
            KnowledgeSource.id.in_(authorized_ids),
        )
        .order_by(KnowledgeSource.name.asc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    sources = [
        {
            "id": str(src.id),
            "name": src.name,
            "description": src.description,
        }
        for src in rows
    ]
    return {
        "total_sources": len(sources),
        "sources": sources,
    }


# ==========================================
# Central Default Tool Registry
# ==========================================


class DefaultToolRegistry(ToolRegistry):
    """Explicit allowlist registry for safe, validated Agent tools.

    Phase 7.2b Step 1 registers ONLY read-only tools:
    - `knowledge_search`
    - `list_knowledge_sources`
    """

    def __init__(self, *, register_defaults: bool = True) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        if register_defaults:
            self._register_builtin_read_only_tools()

    def _register_builtin_read_only_tools(self) -> None:
        self.register(
            ToolDefinition(
                name="knowledge_search",
                description=(
                    "Search indexed document chunks within the agent's authorized "
                    "knowledge sources for the active organization."
                ),
                input_schema=KnowledgeSearchInput,
                risk_level="read_only",
                requires_approval=False,
                handler=_handle_knowledge_search,
            )
        )
        self.register(
            ToolDefinition(
                name="list_knowledge_sources",
                description=(
                    "List metadata for knowledge sources authorized for this agent "
                    "within the active organization."
                ),
                input_schema=ListKnowledgeSourcesInput,
                risk_level="read_only",
                requires_approval=False,
                handler=_handle_list_knowledge_sources,
            )
        )

    def register(self, definition: ToolDefinition) -> None:
        cleaned = (definition.name or "").strip()
        if not cleaned or len(cleaned) > 100:
            raise ValueError("Tool name must be non-empty and at most 100 characters.")
        if cleaned in self._tools:
            raise ValueError(f"Tool '{cleaned}' is already registered.")
        self._tools[cleaned] = definition

    def is_registered(self, tool_name: str) -> bool:
        return (tool_name or "").strip() in self._tools

    def get_definition(self, tool_name: str) -> ToolDefinition | None:
        return self._tools.get((tool_name or "").strip())

    def validate_tool_name(self, tool_name: str) -> str:
        """Validate that tool_name is non-empty and explicitly registered; raise HTTP 400 otherwise."""
        cleaned = (tool_name or "").strip()
        if not cleaned:
            raise BadRequestError("Tool name cannot be empty or whitespace.")
        if len(cleaned) > 100:
            raise BadRequestError(
                f"Tool name '{cleaned}' exceeds maximum length of 100 characters."
            )
        if cleaned not in self._tools:
            allowed = sorted(self._tools.keys())
            raise BadRequestError(
                f"Unknown or unregistered tool '{cleaned}'. Allowed tools: {allowed}."
            )
        return cleaned

    def list_registered_tools(
        self, authorized_tools: Sequence[str] | None = None
    ) -> list[ToolDefinition]:
        """Return registered ToolDefinitions, optionally filtered to an agent's authorized list."""
        if authorized_tools is None:
            return [self._tools[name] for name in sorted(self._tools.keys())]
        allowed = {t.strip() for t in authorized_tools if isinstance(t, str)}
        return [
            self._tools[name]
            for name in sorted(self._tools.keys())
            if name in allowed
        ]

    def is_tool_authorized(self, authorized_tools: Sequence[str], tool_name: str) -> bool:
        """Verify tool_name is BOTH explicitly registered AND present in agent's authorized tools."""
        cleaned = (tool_name or "").strip()
        if cleaned not in self._tools:
            return False
        return cleaned in {t.strip() for t in authorized_tools if isinstance(t, str)}

    def validate_arguments(
        self,
        tool_name: str,
        parameters: dict[str, Any] | None,
    ) -> BaseModel:
        definition = self.get_definition(tool_name)
        if definition is None:
            raise BadRequestError(f"Unknown or unregistered tool '{tool_name}'.")
        if parameters is not None and not isinstance(parameters, dict):
            raise BadRequestError(f"Tool arguments for '{tool_name}' must be an object.")
        try:
            return definition.input_schema.model_validate(parameters or {})
        except ValidationError as exc:
            first_error = exc.errors(include_input=False)[0]
            error_type = str(first_error.get("type", "validation_error"))
            raw_loc = first_error.get("loc") or ()
            field_path = ".".join(str(part) for part in raw_loc) or "arguments"
            raise BadRequestError(
                f"Invalid arguments for tool '{definition.name}' (field: {field_path}, error: {error_type})."
            ) from exc

    async def execute_tool(
        self,
        tool_name: str,
        parameters: dict[str, Any],
        context: ExecutionContext,
        *,
        db: AsyncSession | None = None,
        embedding_gateway: EmbeddingGateway | None = None,
        knowledge_provider: RAGKnowledgeProvider | None = None,
    ) -> dict[str, Any]:
        """Execute a registered, authorized read-only tool strictly scoped to context.organization_id."""
        cleaned = self.validate_tool_name(tool_name)
        if not self.is_tool_authorized(context.authorized_tools, cleaned):
            raise BadRequestError(
                f"Tool '{cleaned}' is not authorized for this agent."
            )
        definition = self._tools[cleaned]
        validated_args = self.validate_arguments(cleaned, parameters)
        return await definition.handler(
            validated_args,
            context,
            db=db,
            embedding_gateway=embedding_gateway,
            knowledge_provider=knowledge_provider,
        )


default_tool_registry = DefaultToolRegistry()
