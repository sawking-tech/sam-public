"""Обратная совместимость: модуль перенесён в `common.secret_mask` (#27 P0)."""
import sys as _sys
from common import secret_mask as _target
_sys.modules[__name__] = _target
