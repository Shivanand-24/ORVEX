from dataclasses import dataclass

from app.core.config import Settings, settings as default_settings


@dataclass(frozen=True)
class ExecutionLimits:
    """Bounded runtime safety limits for AgentRunner execution."""

    max_steps: int = 8
    max_total_tokens: int = 20000
    timeout_seconds: float = 60.0
    max_knowledge_results: int = 10
    max_output_chars: int = 16000

    def __post_init__(self) -> None:
        if self.max_steps < 1:
            raise ValueError("max_steps must be >= 1.")
        if self.max_total_tokens < 1:
            raise ValueError("max_total_tokens must be >= 1.")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0.")
        if self.max_knowledge_results < 1:
            raise ValueError("max_knowledge_results must be >= 1.")
        if self.max_output_chars < 1:
            raise ValueError("max_output_chars must be >= 1.")

    @classmethod
    def from_settings(cls, cfg: Settings | None = None) -> "ExecutionLimits":
        s = cfg or default_settings
        return cls(
            max_steps=s.AGENT_MAX_STEPS,
            max_total_tokens=s.AGENT_MAX_TOTAL_TOKENS,
            timeout_seconds=s.AGENT_TIMEOUT_SECONDS,
            max_knowledge_results=s.AGENT_MAX_KNOWLEDGE_RESULTS,
            max_output_chars=s.AGENT_MAX_OUTPUT_CHARS,
        )
