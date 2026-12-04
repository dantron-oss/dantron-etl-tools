"""Amazon S3 for the file tools: the same module as the storage layer's S3 backend, under its old name.

The backend moved to the storage layer, which saved runs use too. This name stays so that code which
reached S3 here, such as a test replacing how the client is made, reaches the very same module and
the very same functions, not a copy.

Why: docs/design/run-storage.md#one-storage-layer
"""

import importlib
import sys

sys.modules[__name__] = importlib.import_module("..storage.s3", __package__)
