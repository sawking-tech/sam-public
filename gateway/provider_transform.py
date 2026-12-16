"""Обратная совместимость: модуль перенесён в `cortex.core.provider_transform` (#27 P1)."""
import sys as _sys
from cortex.core import provider_transform as _target
_sys.modules[__name__] = _target
