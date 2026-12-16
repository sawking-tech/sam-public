"""Обратная совместимость: модуль перенесён в `cortex.core.image_utils` (#27 P1)."""
import sys as _sys
from cortex.core import image_utils as _target
_sys.modules[__name__] = _target
