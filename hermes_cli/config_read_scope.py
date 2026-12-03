"""Context for CLI diagnostics that may read configuration without bootstrapping it."""

from contextlib import contextmanager
from contextvars import ContextVar


config_read_only: ContextVar[bool] = ContextVar("config_read_only", default=False)


@contextmanager
def read_only_config():
    token = config_read_only.set(True)
    try:
        yield
    finally:
        config_read_only.reset(token)
