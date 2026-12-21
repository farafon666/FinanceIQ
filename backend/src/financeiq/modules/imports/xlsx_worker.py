"""Restricted process entry point. Its stdout is reserved for the parser protocol."""

import sys
from datetime import date
from pathlib import Path

MEMORY_EXIT = 71
RESTRICTIONS_EXIT = 72


def _apply_limits() -> None:
    if sys.platform != "linux":
        raise OSError("Workbook isolation requires Linux.")
    import resource

    memory = 512 * 1024**2
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    resource.setrlimit(resource.RLIMIT_AS, (memory, memory))


def main(path: Path, today: date) -> int:
    try:
        _apply_limits()
    except ImportError, OSError, ValueError:
        return RESTRICTIONS_EXIT
    try:
        from financeiq.modules.imports.xlsx_parser import parse_workbook

        for event in parse_workbook(path, today=today):
            sys.stdout.buffer.write(event.model_dump_json().encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()
    except MemoryError:
        return MEMORY_EXIT
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path(sys.argv[1]), date.fromisoformat(sys.argv[2])))
