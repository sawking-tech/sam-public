"""Обратная совместимость: модуль перенесён в `common.speech_meta` (#27 P1)."""
import sys as _sys
from common import speech_meta as _target
_sys.modules[__name__] = _target
