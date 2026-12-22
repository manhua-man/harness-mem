"""Load host execution only when a caller requests it."""

from importlib import import_module

__all__ = [
    "ProviderError",
    "autonomous_receipt_path",
    "read_autonomous_receipt",
    "run_autonomous_distill_batch",
]


def __getattr__(name: str):
    if name not in __all__:
        raise AttributeError(name)
    module = ".provider" if name == "ProviderError" else ".worker"
    return getattr(import_module(module, __name__), name)
