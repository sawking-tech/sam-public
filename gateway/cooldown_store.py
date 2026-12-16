"""Обратная совместимость: модуль перенесён в `cortex.core.cooldown_store` (#27 P1)."""
import sys as _sys
from cortex.core import cooldown_store as _target
_sys.modules[__name__] = _target
