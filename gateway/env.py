"""Обратная совместимость: модуль перенесён в `shared.env` (#27 P0)."""
import sys as _sys
from shared import env as _target
_sys.modules[__name__] = _target
