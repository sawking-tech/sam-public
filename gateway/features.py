"""Обратная совместимость: модуль перенесён в `common.features` (#60)."""
import sys as _sys
import common.features as _target

_sys.modules[__name__] = _target
