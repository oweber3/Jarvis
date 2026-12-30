"""
Jarvis Voice Assistant - Main Entry Point

A modular voice assistant with conversation memory, tool integration,
and natural language processing capabilities.
"""

import sys


def run() -> None:
    """Begin hearing first, then import the daemon, which takes about a second."""
    smoke_test = "--smoke-test" in set(sys.argv[1:])
    if not smoke_test:
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")  # a pipe or console may not take emoji
        from . import head_start
        head_start.begin()
    from .daemon import main
    main(smoke_test=smoke_test)


if __name__ == "__main__":
    run()
