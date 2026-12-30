"""
Jarvis Desktop App - System Tray Application

A cross-platform system tray app for controlling the Jarvis voice assistant.
Supports Windows, Ubuntu (Linux), and macOS.

Importing the package loads nothing else: the windows take about half a second to import, and the
launcher starts the voice engine before that (``launcher.py``).
"""

from __future__ import annotations
import os

# Fix OpenBLAS threading crash in bundled apps
# Must be set before numpy is imported (via faster-whisper, etc.)
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
os.environ.setdefault('MKL_NUM_THREADS', '1')
os.environ.setdefault('OMP_NUM_THREADS', '1')


def main() -> int:
    """Start the desktop app."""
    from desktop_app.launcher import main as launch
    return launch()
