"""ContextVars текущего воркера, общие для `cortex.core.agent_loop` и `gateway.worker` (#27 P1)."""
from __future__ import annotations

import contextvars

worker_session_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("worker_session", default=None)
worker_last_answer_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar("worker_last_answer", default=None)
worker_task_var: contextvars.ContextVar[str] = contextvars.ContextVar("worker_task", default="")
worker_state_var: contextvars.ContextVar[dict | None] = contextvars.ContextVar("worker_state", default=None)
