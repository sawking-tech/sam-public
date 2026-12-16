"""Обратная совместимость: репозиторий перенесён в `memory.repos.context_thread_repo` (#56)."""
import sys as _sys
from memory.repos import context_thread_repo as _target
_sys.modules[__name__] = _target
