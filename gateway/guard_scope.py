"""Обратная совместимость: модуль перенесён в `cortex.core.guard_scope` (#27 P1)."""
import sys as _sys
from cortex.core import guard_scope as _target
_sys.modules[__name__] = _target
