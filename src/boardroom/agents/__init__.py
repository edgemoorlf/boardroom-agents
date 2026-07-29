"""The three agents: orchestrator, research, governance.

Each has a bounded authority. Research owns the tools but cannot release an
answer. Governance reads the policy and the draft but has no tools and no
database. The orchestrator owns the budget and is the only one that returns
anything to the user.
"""
