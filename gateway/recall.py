"""Обратная совместимость: система ассоциаций перенесена в `memory.associations` (#56)."""
import sys as _sys
from memory import associations as _target
_sys.modules[__name__] = _target
