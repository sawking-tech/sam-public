"""Обратная совместимость: модуль перенесён в `cortex.core.llm_gate` (#27 P1)."""
import sys as _sys
from cortex.core import llm_gate as _target
_sys.modules[__name__] = _target
