"""One log format on stderr, for the server's records and for every library's."""

import logging
import sys

import structlog


LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def quiet_http_client_logs() -> None:
    """Keep the HTTP client's own request log out of the server's output.

    httpx logs every request at INFO with the full URL: the credentials in `API_BASE_URL`, and
    every search text, barcode and question. The server's own lines name the route only.
    """
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)


def configure_logging() -> None:
    """Send every record, the SDK's and the libraries' included, through the server's own format.

    The MCP SDK installs a Rich handler on the root logger, which wraps its lines at 80 columns
    and writes a second format beside the server's `[info     ]` lines. It is replaced by a
    handler that renders stdlib records with the same console renderer the server's own
    records use, one line each, on stderr: stdout stays the protocol channel. Call it once,
    before anything logs.
    """
    root = logging.getLogger()
    for handler in list(root.handlers):
        if type(handler).__name__ == "RichHandler":
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=[structlog.stdlib.add_log_level, structlog.processors.TimeStamper(fmt=LOG_TIME_FORMAT, utc=False)],
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.dev.ConsoleRenderer(colors=False, exception_formatter=structlog.dev.plain_traceback),
            ],
        )
    )
    root.addHandler(handler)
    _render_tracebacks_without_locals()
    root.setLevel(logging.INFO)
    quiet_http_client_logs()


def _render_tracebacks_without_locals() -> None:
    """Make the server's own records print a traceback without the values of its local variables.

    structlog's default console renderer prints each frame's locals, which here would include the
    app token, the base URL with its userinfo, and the search text a tool was handed.
    """
    config = structlog.get_config()
    processors = [
        structlog.dev.ConsoleRenderer(colors=False, exception_formatter=structlog.dev.plain_traceback)
        if isinstance(processor, structlog.dev.ConsoleRenderer)
        else processor
        for processor in config["processors"]
    ]
    structlog.configure(processors=processors)
