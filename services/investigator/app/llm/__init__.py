"""The AI second opinion (Milestone 5.3).

After the rules (rules-v1) have decided, an LLM may read the same evidence and give its own
answer. The rules' conclusion stays the official one; the AI answer is shown next to it, with
whether the two agree. Nothing the AI says is trusted until app/llm/guard.py has checked it.

    prompt.py  - evidence -> the request (secrets hidden, evidence marked as untrusted data)
    client.py  - who answers: none (default), fake (scripted, free, offline) or anthropic
    schema.py  - the answer format the model must follow
    guard.py   - plain-code checks on the answer: cited evidence must exist, numbers must match...
    budget.py  - calls-per-hour limit and cost estimates
"""
