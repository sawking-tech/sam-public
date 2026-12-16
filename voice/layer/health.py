"""Обратная совместимость: модуль перенесён в `common.bus_health` (#27 P0)."""
import sys as _sys
from common import bus_health as _target
_sys.modules[__name__] = _target
