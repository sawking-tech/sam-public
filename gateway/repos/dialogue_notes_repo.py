"""Обратная совместимость: репозиторий перенесён в `memory.repos.dialogue_notes_repo` (#56)."""
import sys as _sys
from memory.repos import dialogue_notes_repo as _target
_sys.modules[__name__] = _target
