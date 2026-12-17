"""Обратная совместимость: модуль перенесён в `common.features` (#60)."""
import sys as _sys
import common.features as _target

if __name__ == "__main__":
    raise SystemExit(_target._cli_main())

_sys.modules[__name__] = _target
