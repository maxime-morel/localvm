# Copyright (c) 2026 Maxime Morel-Bailly
# SPDX-License-Identifier: MIT
"""What the operator reads and types at the end of a command: the next steps, and typed confirmations.
Confirmations only replace typing a flag; without a terminal, nothing is asked."""
from __future__ import annotations

import sys

from localvm.snapshot import Refusal


def interactive() -> bool:
    """Both ends are a terminal: someone is there to read the question and type the answer."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def next_lines(*steps: str) -> list[str]:
    """After an empty line, one command per line, copyable as is; an explanation is a # comment."""
    label = '\x1b[1mnext:\x1b[0m' if sys.stdout.isatty() else 'next:'
    if len(steps) == 1:
        return ['', f'{label} {steps[0]}']
    return ['', label, *(f'  {step}' for step in steps)]


def ask(question: str) -> str:
    """The typed answer, stripped. An empty line, end of input or Ctrl-C is an empty answer, never a yes."""
    if not interactive():
        raise Refusal('a confirmation needs a terminal')
    sys.stdout.write(question)
    sys.stdout.flush()
    try:
        return sys.stdin.readline().strip()
    except KeyboardInterrupt:
        print()
        return ''
