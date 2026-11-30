"""The detector plugin contract and its registry.

Adding a method = one subclass of `Detector` with a `card`, decorated with `@register`.
The assessor, the store and the MCP tools never change.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, Dict, List, Type

from dqm_assistant.context import RunContext
from dqm_assistant.findings import Finding, MethodCard

REGISTRY: Dict[str, Type["Detector"]] = {}


class NotJudged(Exception):
    """Raised by a detector that ran but could not judge the run (for example no data for it).
    Unlike returning [] -- "judged, nothing flagged" -- the method counts as not checked, so the
    run cannot be called GOOD on the strength of it."""


def register(name: str) -> Callable[[Type["Detector"]], Type["Detector"]]:
    def deco(cls: Type["Detector"]) -> Type["Detector"]:
        cls.name = name
        REGISTRY[name] = cls
        return cls
    return deco


class Detector(ABC):
    name: str = "?"
    version: str = "0"
    card: MethodCard

    def __init__(self, exclude=(), **options):
        self.options = options
        self.exclude = frozenset(exclude)    # config `exclude: [item, ...]`: items this method skips

    @property
    def method_id(self) -> str:
        return self.name

    def items(self, ctx: RunContext) -> List[str]:
        """The run's items this method judges. An excluded item gets no finding at all (not
        UNSURE): the method is simply not used for it."""
        return [i for i in ctx.items if i not in self.exclude]

    @abstractmethod
    def assess(self, ctx: RunContext) -> List[Finding]:
        """Judge one run. Must not raise for a single bad item: return UNSURE for it."""


def build(spec: Dict) -> Detector:
    """`{"type": "ks", ...options}` from the config -> a detector instance."""
    spec = dict(spec)
    kind = spec.pop("type")
    if kind not in REGISTRY:
        raise KeyError(f"unknown detector {kind!r}; known: {sorted(REGISTRY)}")
    return REGISTRY[kind](**spec)
