"""Обратная совместимость: модуль перенесён в `workflow_engine.ask` (#60)."""
import sys as _sys
import workflow_engine.ask as _target

_sys.modules[__name__] = _target
