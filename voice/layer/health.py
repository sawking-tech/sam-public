"""Обратная совместимость: модуль перенесён в `shared.bus_health` (#27 P0)."""
import sys as _sys
from shared import bus_health as _target
_sys.modules[__name__] = _target
