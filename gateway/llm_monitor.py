"""Обратная совместимость: модуль перенесён в `cortex.core.llm_monitor` (#27 P1)."""
import sys as _sys
from cortex.core import llm_monitor as _target
_sys.modules[__name__] = _target
