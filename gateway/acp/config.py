"""Обратная совместимость: модуль перенесён в `cortex.core.acp_config` (#27 P1)."""
import sys as _sys
from cortex.core import acp_config as _target
_sys.modules[__name__] = _target
