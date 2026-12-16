"""Обратная совместимость: модуль перенесён в `shared.access` (#27 P0)."""
import sys as _sys
from shared import access as _target
_sys.modules[__name__] = _target
