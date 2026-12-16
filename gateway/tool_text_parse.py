"""Обратная совместимость: модуль перенесён в `cortex.core.tool_text_parse` (#27 P1)."""
import sys as _sys
from cortex.core import tool_text_parse as _target
_sys.modules[__name__] = _target
