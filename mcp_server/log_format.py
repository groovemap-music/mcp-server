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


def _stderr_logger(*_args: object) -> structlog.PrintLogger:
    """A logger that prints to the stderr in place when it logs, not the one at configuration time."""
    return structlog.PrintLogger(file=sys.stderr)


def _render_tracebacks_without_locals() -> None:
    """Send the server's own records to stderr, printing a traceback without its local variables' values.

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
    # structlog's default logger prints to stdout. Over stdio that stream is the protocol; over
    # Streamable HTTP it mixed the server's own lines into stdout beside uvicorn's.
    structlog.configure(processors=processors, logger_factory=_stderr_logger)
