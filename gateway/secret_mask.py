"""Обратная совместимость: модуль перенесён в `shared.secret_mask` (#27 P0)."""
import sys as _sys
from shared import secret_mask as _target
_sys.modules[__name__] = _target
