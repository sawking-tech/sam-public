"""Обратная совместимость: модуль перенесён в `workflow_engine.gates` (#60)."""
import sys as _sys
import workflow_engine.gates as _target

_sys.modules[__name__] = _target
