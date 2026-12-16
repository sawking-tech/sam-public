"""Обратная совместимость: модуль перенесён в `cortex.core.text_utils` (#27 P1)."""
import sys as _sys
from cortex.core import text_utils as _target
_sys.modules[__name__] = _target
