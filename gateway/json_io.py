"""Обратная совместимость: модуль перенесён в `common.json_io` (#60)."""
import sys as _sys
import common.json_io as _target

_sys.modules[__name__] = _target
