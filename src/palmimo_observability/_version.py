import importlib.metadata

try:
    __version__ = importlib.metadata.version("palmimo-observability")
except importlib.metadata.PackageNotFoundError:  # running from a source tree
    __version__ = "0.0.0"
