from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.core.errors import BadRequestError

ActionHandler = Callable[..., Awaitable[dict[str, Any]]]


class LogEventActionInput(BaseModel):
    """Arguments for the safe internal `log_event` workflow action."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field("Workflow event recorded.", min_length=1, max_length=500)
    level: str = Field("info", pattern="^(info|warning|error)$")


class NotifyActionInput(BaseModel):
    """Arguments for the internal `notify` workflow action (recorded intent only)."""

    model_config = ConfigDict(extra="forbid")

    message: str = Field("Workflow notification recorded.", min_length=1, max_length=500)
    channel: str = Field("in_app", pattern="^(in_app|audit)$")


class RecordResultActionInput(BaseModel):
    """Arguments for the safe internal `record_result` workflow action."""

    model_config = ConfigDict(extra="forbid")

    label: str = Field("result", min_length=1, max_length=100)
    summary: str = Field("", max_length=1000)


@dataclass(frozen=True)
class WorkflowActionDefinition:
    """Explicitly registered workflow action definition."""

    name: str
    description: str
    input_schema: type[BaseModel]
    requires_approval: bool
    handler: ActionHandler


async def _handle_log_event(
    args: LogEventActionInput,
    *,
    organization_id: UUID,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "action": "log_event",
        "status": "completed",
        "level": args.level,
        "message": args.message,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }


async def _handle_notify(
    args: NotifyActionInput,
    *,
    organization_id: UUID,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "action": "notify",
        "status": "completed",
        "delivery_mode": "recorded_only",
        "channel": args.channel,
        "message": args.message,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }


async def _handle_record_result(
    args: RecordResultActionInput,
    *,
    organization_id: UUID,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    last_step = (context or {}).get("last_step") or {}
    effective_summary = args.summary or str(last_step.get("summary") or last_step.get("output_result") or "")[:1000]
    return {
        "action": "record_result",
        "status": "completed",
        "label": args.label,
        "summary": effective_summary,
        "recorded_at": datetime.now(timezone.utc).isoformat(),
    }


# Canonical aliases mapping legacy display names to registered action IDs
_ACTION_ALIASES: dict[str, str] = {
    "send notification": "notify",
    "send_notification": "notify",
    "notify": "notify",
    "log event": "log_event",
    "log_event": "log_event",
    "record result": "record_result",
    "record_result": "record_result",
    "generate report": "record_result",
    "generate_report": "record_result",
}


class WorkflowActionRegistry:
    """Explicit allowlist registry for safe, auditable workflow actions.

    Unknown or unregistered actions are explicitly rejected (never silent no-ops).
    No shell, filesystem, external HTTP, or arbitrary database mutations are registered.
    """

    def __init__(self, *, register_defaults: bool = True) -> None:
        self._actions: dict[str, WorkflowActionDefinition] = {}
        if register_defaults:
            self.register(
                WorkflowActionDefinition(
                    name="log_event",
                    description="Record a sanitized structured internal workflow event.",
                    input_schema=LogEventActionInput,
                    requires_approval=False,
                    handler=_handle_log_event,
                )
            )
            self.register(
                WorkflowActionDefinition(
                    name="notify",
                    description="Record an internal notification intent (no external delivery).",
                    input_schema=NotifyActionInput,
                    requires_approval=False,
                    handler=_handle_notify,
                )
            )
            self.register(
                WorkflowActionDefinition(
                    name="record_result",
                    description="Record a bounded summary of the workflow result.",
                    input_schema=RecordResultActionInput,
                    requires_approval=False,
                    handler=_handle_record_result,
                )
            )

    def register(self, definition: WorkflowActionDefinition) -> None:
        key = definition.name.strip().lower()
        if not key:
            raise ValueError("Action name cannot be empty.")
        if key in self._actions:
            raise ValueError(f"Action '{key}' is already registered.")
        self._actions[key] = definition

    def resolve_name(self, action_name: str) -> str:
        raw = (action_name or "").strip().lower()
        if raw in self._actions:
            return raw
        return _ACTION_ALIASES.get(raw, raw)

    def is_registered(self, action_name: str) -> bool:
        return self.resolve_name(action_name) in self._actions

    def list_actions(self) -> list[str]:
        return sorted(self._actions.keys())

    async def execute(
        self,
        action_name: str,
        config: dict[str, Any] | None,
        *,
        organization_id: UUID,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        resolved = self.resolve_name(action_name)
        definition = self._actions.get(resolved)
        if definition is None:
            raise BadRequestError(
                f"Unknown or unregistered workflow action '{action_name}'. "
                f"Allowed actions: {self.list_actions()}."
            )

        # Extract only fields relevant to the action schema; ignore workflow metadata keys
        allowed_fields = set(definition.input_schema.model_fields.keys())
        filtered_input = {
            k: v for k, v in (config or {}).items() if k in allowed_fields
        }
        try:
            validated = definition.input_schema.model_validate(filtered_input)
        except ValidationError as exc:
            first_error = exc.errors(include_input=False)[0]
            error_type = str(first_error.get("type", "validation_error"))
            raw_loc = first_error.get("loc") or ()
            field_path = ".".join(str(part) for part in raw_loc) or "arguments"
            raise BadRequestError(
                f"Invalid arguments for workflow action '{resolved}' (field: {field_path}, error: {error_type})."
            ) from exc

        return await definition.handler(
            validated,
            organization_id=organization_id,
            context=context,
        )


default_action_registry = WorkflowActionRegistry()
