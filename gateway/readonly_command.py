"""Обратная совместимость: модуль перенесён в `cortex.core.readonly_command` (#27 P1)."""
import sys as _sys
from cortex.core import readonly_command as _target
_sys.modules[__name__] = _target
