"""Обратная совместимость: модуль перенесён в `shared.privilege_key` (#27 P0)."""
import sys as _sys
from shared import privilege_key as _target
_sys.modules[__name__] = _target
