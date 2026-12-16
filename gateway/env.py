"""Обратная совместимость: модуль перенесён в `common.env` (#27 P0)."""
import sys as _sys
from common import env as _target
_sys.modules[__name__] = _target
