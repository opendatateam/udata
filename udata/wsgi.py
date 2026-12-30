from udata.app import create_app, standalone

app = standalone(create_app())

# Only imported on the first message otherwise, which would make that user wait for it.
import udata.core.assistant.chat  # noqa: F401
