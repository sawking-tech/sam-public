"""Обратная совместимость: модуль перенесён в `workflow_engine.push_queue` (#60)."""
import sys as _sys
import workflow_engine.push_queue as _target

_sys.modules[__name__] = _target
