"""Обратная совместимость: модуль перенесён в `common.access` (#27 P0)."""
import sys as _sys
from common import access as _target
_sys.modules[__name__] = _target
