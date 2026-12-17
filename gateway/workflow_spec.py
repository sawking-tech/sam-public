"""Обратная совместимость: модуль перенесён в `workflow_engine.spec` (#60)."""
import sys as _sys
import workflow_engine.spec as _target

_sys.modules[__name__] = _target
