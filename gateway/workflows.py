"""Обратная совместимость: модуль перенесён в `workflow_engine.engine` (#60)."""
import sys as _sys
import workflow_engine.engine as _target

_sys.modules[__name__] = _target
