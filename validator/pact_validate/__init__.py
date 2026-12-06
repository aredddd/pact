"""Pact v0 校验器。见仓库根目录的 SPEC.md 第 12 节。"""

from .checker import Checker, Verdict, load_schemas, load_trust

__all__ = ["Checker", "Verdict", "load_schemas", "load_trust"]
__version__ = "0.1.0"
