"""Pluggable fuzzing mutators (Strategy Pattern)."""

from specfuzz.mutators.ai_injection import AIInjectionMutator
from specfuzz.mutators.base import (
    BaseMutator,
    build_baseline_object,
    build_sample_value,
    render_path,
)
from specfuzz.mutators.boundary import BoundaryMutator
from specfuzz.mutators.semantic_llm import SemanticLLMMutator

__all__ = [
    "AIInjectionMutator",
    "BaseMutator",
    "BoundaryMutator",
    "SemanticLLMMutator",
    "build_baseline_object",
    "build_sample_value",
    "render_path",
]
