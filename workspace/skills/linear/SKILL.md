---
name: linear
description: Publish a sample update, wait for a decision and resume the same issue.
---

# Local conversation

Read the event type and payload from `/events/trigger.json`. A direct
`linear.request` or `linear.reply` carries the body, mode and routing IDs
in `payload`. A resumed wait carries the matched event payload under
`payload.payload`. If `payload.messages` is present, read the matching
messages in order. Only use a decision from the original agent session.

Stage a public update with `/events/publish`. Use `response` for an answer
or handoff, `question` for a blocking decision, `progress` for a milestone
and `error` for a failure. Include only public text. The host owns delivery.
For example, on the initial delegated request, run these in the same turn.

```sh
thread=$(jq -c '.payload | {organization_id, issue_id, agent_session_id}' /events/trigger.json)
/events/publish --type liaison.update --payload '{"kind":"question","body":"Should an empty list in JSON mode print [] or nothing? I recommend [] so the output is valid JSON."}'
/events/wait --type linear.reply --where "$thread"
```

End the turn after staging the wait. No sleep loop or repeated reads.
When the reply resolves the question, finish the change and publish one
response. Use `jq -nc --arg body "$answer" '{kind:"response",body:$body}'`
to quote a dynamic answer. A staged update becomes visible on turn commit.
