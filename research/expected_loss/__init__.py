"""Research-only conditional expected-loss calculations (no loan decisions)."""
from .core import (
    Scenario, LossResult, calculate, calculate_many, compare, sensitivity,
    LIMITS, DISCLAIMER,
)
from .runner import KeyConflict, QueueFull, ResearchRunner

__all__ = [
    "Scenario", "LossResult", "calculate", "calculate_many", "compare", "sensitivity",
    "LIMITS", "DISCLAIMER", "KeyConflict", "QueueFull", "ResearchRunner",
]
