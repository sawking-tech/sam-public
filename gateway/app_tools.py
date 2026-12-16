"""Обратная совместимость: модуль перенесён в `shared.app_tools` (#27 P0)."""
import sys as _sys
from shared import app_tools as _target
_sys.modules[__name__] = _target
