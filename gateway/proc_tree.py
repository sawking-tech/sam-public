"""Обратная совместимость: модуль перенесён в `common.proc_tree` (#60)."""
import sys as _sys
import common.proc_tree as _target

_sys.modules[__name__] = _target
