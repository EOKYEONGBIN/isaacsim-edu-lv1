try:
    from .extension import PipeRouterExtension  # noqa: F401  (only importable inside Kit)
except ImportError:
    pass  # running outside Omniverse: core/ is still usable
