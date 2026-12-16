"""Обратная совместимость: репозиторий перенесён в `memory.repos.meta_repo` (#56)."""
import sys as _sys
from memory.repos import meta_repo as _target
_sys.modules[__name__] = _target
