"""Обратная совместимость: модуль перенесён в `workflow_engine.push_dispatch` (#60)."""
import sys as _sys
import workflow_engine.push_dispatch as _target

_sys.modules[__name__] = _target
