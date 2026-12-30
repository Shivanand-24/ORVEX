import ast
import operator
from typing import Any

from app.core.errors import BadRequestError

MAX_CONDITION_LENGTH = 500
MAX_AST_NODES = 64

_SIMPLE_FALSE = frozenset({"false", "0", "reject", "no"})
_SIMPLE_TRUE = frozenset({"true", "1", "approve", "yes"})

_BIN_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
}


class ConditionEvaluationError(BadRequestError):
    """Raised when a workflow condition expression is malformed or uses disallowed constructs."""


def _lookup_path(context: dict[str, Any], parts: list[str]) -> Any:
    """Resolve a dotted dict-key lookup safely without getattr or private key access."""
    current: Any = context
    for part in parts:
        if part.startswith("_"):
            raise ConditionEvaluationError("Private attribute access is not allowed in conditions.")
        if isinstance(current, dict) and part in current:
            current = current[part]
        else:
            return None
    return current


def _extract_dotted_name(node: ast.AST) -> list[str] | None:
    parts: list[str] = []
    curr = node
    while isinstance(curr, ast.Attribute):
        parts.append(curr.attr)
        curr = curr.value
    if isinstance(curr, ast.Name):
        parts.append(curr.id)
        parts.reverse()
        return parts
    return None


def _eval_node(node: ast.AST, context: dict[str, Any]) -> Any:
    if isinstance(node, ast.Constant):
        if isinstance(node.value, (bool, int, float, str, type(None))):
            return node.value
        raise ConditionEvaluationError("Unsupported literal type in condition expression.")

    if isinstance(node, ast.Name):
        lower = node.id.lower()
        if lower == "true":
            return True
        if lower == "false":
            return False
        if lower in ("none", "null"):
            return None
        return _lookup_path(context, [node.id])

    if isinstance(node, ast.Attribute):
        parts = _extract_dotted_name(node)
        if not parts:
            raise ConditionEvaluationError("Invalid context path in condition expression.")
        return _lookup_path(context, parts)

    if isinstance(node, (ast.List, ast.Tuple)):
        return [_eval_node(elt, context) for elt in node.elts]

    if isinstance(node, ast.UnaryOp):
        if isinstance(node.op, ast.Not):
            return not bool(_eval_node(node.operand, context))
        if isinstance(node.op, ast.USub):
            val = _eval_node(node.operand, context)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return -val
        raise ConditionEvaluationError("Unsupported unary operator in condition expression.")

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            return all(bool(_eval_node(v, context)) for v in node.values)
        if isinstance(node.op, ast.Or):
            return any(bool(_eval_node(v, context)) for v in node.values)
        raise ConditionEvaluationError("Unsupported boolean operator in condition expression.")

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, context)
        for op, comparator in zip(node.ops, node.comparators):
            right = _eval_node(comparator, context)
            if isinstance(op, ast.In):
                try:
                    ok = left in right if right is not None else False
                except TypeError:
                    ok = False
            elif isinstance(op, ast.NotIn):
                try:
                    ok = left not in right if right is not None else True
                except TypeError:
                    ok = False
            elif type(op) in _BIN_OPS:
                try:
                    ok = bool(_BIN_OPS[type(op)](left, right))
                except TypeError:
                    ok = False
            else:
                raise ConditionEvaluationError("Unsupported comparison operator in condition expression.")
            if not ok:
                return False
            left = right
        return True

    raise ConditionEvaluationError("Disallowed construct in condition expression.")


def evaluate_condition_expression(expression: str, context: dict[str, Any] | None = None) -> bool:
    """Safely evaluate a workflow condition expression against read-only runtime context.

    Never uses `eval()`, `exec()`, `getattr()`, or arbitrary function calls.
    """
    raw = (expression or "").strip()
    if not raw:
        raise ConditionEvaluationError("Condition expression cannot be empty.")
    if len(raw) > MAX_CONDITION_LENGTH:
        raise ConditionEvaluationError(
            f"Condition expression exceeds maximum length ({MAX_CONDITION_LENGTH} characters)."
        )

    lowered = raw.lower()
    if lowered in _SIMPLE_FALSE:
        return False
    if lowered in _SIMPLE_TRUE:
        return True

    # Normalize lowercase JSON/English boolean literals safely only as standalone tokens?
    # Python AST handles True/False/None and we handle lowercase true/false/null in ast.Name above.
    try:
        tree = ast.parse(raw, mode="eval")
    except SyntaxError as exc:
        raise ConditionEvaluationError("Invalid condition expression syntax.") from exc

    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > MAX_AST_NODES:
        raise ConditionEvaluationError("Condition expression is too complex.")

    return bool(_eval_node(tree.body, context or {}))
