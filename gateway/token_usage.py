"""Обратная совместимость: модуль перенесён в `cortex.core.token_usage` (#27 P1)."""
import sys as _sys
from cortex.core import token_usage as _target
_sys.modules[__name__] = _target
