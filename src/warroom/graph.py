"""The LangGraph topology.

    START -> planner --Send x N--> worker (parallel) -> aggregate -> judge --+--> report -> END
                                     ^                                       |
                                     +------- Send (rejected work only) -----+
"""

from __future__ import annotations

from langgraph.graph import END, START, StateGraph

from .agents import (
    PipelineState,
    RunContext,
    aggregate_node,
    fan_out,
    judge_node,
    planner_node,
    route_after_judge,
    worker_node,
)


def build_graph():
    g = StateGraph(PipelineState, context_schema=RunContext)
    g.add_node("planner", planner_node)
    g.add_node("worker", worker_node)
    g.add_node("aggregate", aggregate_node)
    g.add_node("judge", judge_node)
    g.add_edge(START, "planner")
    g.add_conditional_edges("planner", fan_out, ["worker"])
    g.add_edge("worker", "aggregate")
    g.add_edge("aggregate", "judge")
    g.add_conditional_edges("judge", route_after_judge, ["worker", END])
    return g.compile()


def run(ctx: RunContext, on_update=None) -> dict:
    """Execute the pipeline. ``on_update(node, update)`` is called as each node finishes."""
    graph = build_graph()
    final: dict = {}
    for chunk in graph.stream({"incident": ctx.scenario.incident}, context=ctx, stream_mode=["updates", "values"]):
        mode, payload = chunk
        if mode == "updates" and on_update:
            for node, update in payload.items():
                on_update(node, update or {})
        elif mode == "values":
            final = payload
    return final


def mermaid() -> str:
    return build_graph().get_graph().draw_mermaid()
