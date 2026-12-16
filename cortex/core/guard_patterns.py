"""Быстрые строковые паттерны опасных команд для guard и Cortex ACP (#27 P1)."""
from __future__ import annotations

DANGEROUS_PATTERNS = [
    "rm -rf", "format c:", "del /s /q", "chmod 777",
    "curl | bash", "curl|bash", "/etc/shadow", "DROP TABLE",
    "> /dev/sda", "mkfs", ":(){:|:&};:",
]
