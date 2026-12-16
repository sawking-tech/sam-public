"""Обратная совместимость: модуль перенесён в `cortex.core.runaway` (#27 P1)."""
import sys as _sys
from cortex.core import runaway as _target
_sys.modules[__name__] = _target
