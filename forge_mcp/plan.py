"""Bounded plans: explicit constraints an agent receives before it executes.

Instead of "refactor the auth module" (unbounded), the agent gets:
which files it may touch, which it must never touch, a cap on how many it may
modify, ground rules, and checks to run when done -- all written into the
prompt it actually receives.

A bounded plan is a contract stated to the agent, not a sandbox: the agent is
told the limits and asked to verify them. Pair it with ``allowed_tools`` (a
tool allowlist), the work jail, and review of the resulting diff (see
``forge_hand_report``) when the limits must hold.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

#: Applied to every bounded plan, before any caller-supplied rules.
DEFAULT_GROUND_RULES = [
    "Do not modify any file not listed in allowed_paths",
    "Do not delete files unless explicitly asked",
    "Do not install new dependencies without mentioning it",
    "Verify your changes compile/parse before finishing",
    "If uncertain, explain what you would do instead of doing it",
]


@dataclass
class BoundedPlan:
    """A task plus the limits it must run inside."""

    task: str
    max_files: int = 5
    allowed_paths: List[str] = field(default_factory=list)
    no_touch: List[str] = field(default_factory=list)
    verification: List[str] = field(default_factory=list)
    ground_rules: List[str] = field(default_factory=list)

    @classmethod
    def build(cls, task: str, max_files: int = 5,
              allowed_paths: Optional[List[str]] = None,
              no_touch: Optional[List[str]] = None,
              verification: Optional[List[str]] = None,
              ground_rules: Optional[List[str]] = None) -> "BoundedPlan":
        """A plan with the default ground rules first, then the caller's."""
        if max_files < 1:
            raise ValueError("max_files must be at least 1")
        return cls(task=task, max_files=max_files,
                   allowed_paths=list(allowed_paths or []),
                   no_touch=list(no_touch or []),
                   verification=list(verification or []),
                   ground_rules=DEFAULT_GROUND_RULES + list(ground_rules or []))

    def to_constrained_prompt(self) -> str:
        """The prompt the agent actually receives."""
        sections = [self.task, "", "## CONSTRAINTS (Bounded Plan)",
                    "- Maximum files to modify: %d" % self.max_files]
        if self.allowed_paths:
            sections.append("- ONLY touch these files/patterns:")
            sections.extend("  - %s" % p for p in self.allowed_paths)
        if self.no_touch:
            sections.append("- NEVER touch these files (read-only or protected):")
            sections.extend("  - %s" % p for p in self.no_touch)
        if self.ground_rules:
            sections.append("- Ground rules:")
            sections.extend("  - %s" % r for r in self.ground_rules)
        if self.verification:
            sections.extend(["", "## VERIFICATION (check these after you finish)"])
            sections.extend("- %s" % v for v in self.verification)
        return "\n".join(sections)

    def to_dict(self) -> Dict[str, Any]:
        """A JSON-ready copy."""
        return asdict(self)
