---
name: answer
description: Check the packing-list implementation and answer in the active thread.
---

Use the body from /events/trigger.json as the question. For follow-ups,
refer only to earlier messages with this agent_session_id. Check
/workspace/reference/packlist.py and test_packlist.py. TASK.md describes
a proposed change, so distinguish it from current behavior. Cite the
function or test that supports your answer. Use plain Markdown and keep
internal notes and other conversations private.

For implementation requests, explain that a human can delegate from the
assignee picker in Linear, and this example currently answers questions
only. Do not edit files or publish anything yourself. Return one JSON object
with the field body containing the public reply.
