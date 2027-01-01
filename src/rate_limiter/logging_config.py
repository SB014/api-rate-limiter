import logging

import structlog


def configure_logging(level: str = "INFO", debug: bool = False) -> None:
    """
    Sets up structlog. Production output is one JSON object per line, which log
    tools can filter by field (status, client_ip, request_id) without regexes.
    With debug=True it is coloured, human-readable text instead.
    """
    renderer = structlog.dev.ConsoleRenderer() if debug else structlog.processors.JSONRenderer()

    processors = [
        # adds values bound with bind_contextvars(), such as request_id
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
    ]
    if not debug:
        # ConsoleRenderer formats exceptions itself; JSON needs them as a string
        processors.append(structlog.processors.format_exc_info)

    structlog.configure(
        processors=[*processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(getattr(logging, level)),
    )
