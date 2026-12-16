"""Обратная совместимость: модуль перенесён в `cortex.core.agent_loop` (#27 P1)."""
import sys as _sys
from cortex.core import agent_loop as _target
_sys.modules[__name__] = _target
