"""Agentic layer for the Startup Kit generator.

Houses the LangGraph graph, nodes, and prompts for the new agent-assisted
pipeline (Resolver, Baseline, Schedule, Deck). This package imports and
calls into the existing deterministic generators and validation layer
(``src.generators``, ``src.llm.validation``) rather than modifying their
contracts in place.

See spec/AGENTIC_STARTUP_KIT_CONSOLIDATED_SPEC.md and
"spec/Agentic Startup Kit \u2014 Project Spec.md" for the architecture and
tracked requirements this package implements.
"""
