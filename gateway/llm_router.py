"""Обратная совместимость: модуль перенесён в `cortex.core.llm_router` (#27 P1)."""
import sys as _sys
from cortex.core import llm_router as _target
_sys.modules[__name__] = _target
