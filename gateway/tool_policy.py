"""Обратная совместимость: модуль перенесён в `cortex.core.tool_policy` (#27 P1)."""
import sys as _sys
from cortex.core import tool_policy as _target
_sys.modules[__name__] = _target
