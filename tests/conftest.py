import pytest

from warroom import graph, scenarios
from warroom.agents import RunContext, Settings
from warroom.chaos import ChaosMonkey, parse_specs
from warroom.llm import OfflineReasoner


@pytest.fixture
def run():
    """run(scenario, *chaos_specs, naive=False) -> (final_state, ctx)"""

    def _run(scenario: str, *specs: str, naive: bool = False):
        settings = Settings.naive(timeout_s=0.2) if naive else Settings(timeout_s=0.2, backoff_base_s=0.0)
        ctx = RunContext(scenario=scenarios.load(scenario), reasoner=OfflineReasoner(), settings=settings,
                         chaos=ChaosMonkey(parse_specs(list(specs))))
        return graph.run(ctx), ctx

    return _run


def outcome(state, specialist):
    return next(o for o in state["outcomes"].values() if o.specialist == specialist)
