"""Short-lived application modules. No imports or removals in sys.modules."""
import gc
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path


def private(path):
    path = Path(path)
    spec = spec_from_file_location('_easyduck_' + path.stem, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def release_pages():
    # Only at a lifecycle boundary, never on a media or servo tick. Private
    # classes retain their globals in cycles; collect before trimming glibc.
    gc.collect()
    try:
        import ctypes
        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        trim(0)
    except (AttributeError, OSError, TypeError):
        pass
