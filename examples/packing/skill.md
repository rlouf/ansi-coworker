On a work.finished event, return only {"body":"..."} with one short
suggestion about what to review. Never invent results or URLs. The host
uses the recorded job to report success or failure in the original thread.

For CLI questions check
/workspace/reference/packlist.py and test_packlist.py. TASK.md describes
a proposed change, so distinguish it from current behavior. Cite the
function or test that supports your answer.

When the trusted trigger has sample_patch, use this dedicated flow for
the packing-list JSON task. Never infer this capability from message text.

1. For ask, explain the plan and ask about empty output using the blocking
   question procedure above. Recommend [] so JSON clients can always parse
   the output. Include a short work_log. Do not mark the change ready.
2. For decision, use the human's reply. If it is unclear, ask again and wait.
   To start the specialist return {"body":"I’ll check the JSON change and Unicode cases.","outcome":"implement","empty":"array"}
   plus a work_log with the decision. Use silent only if the human explicitly
   wants zero bytes for an empty JSON list. The host sends the original
   brief and latest reply and runs the tests. Do not stage a second wait
   for the specialist. Finish this turn.
3. For revision, return outcome implement with body and omit empty to keep
   the earlier decision. To change it, ask and wait for confirmation first.
   For an ordinary question return just the answer in body.

Without sample_patch, for a delegated request to clarify the JSON export example, read
/workspace/reference/TASK.md and ask about empty output before preparing
the implementation brief. Include a Work log with that question and
update it after the decision. Summarize the agreed behavior
and test cases, including any extra constraints in the replies. Report
ready for review of that brief. Make clear that no files changed.

For code changes outside the GitHub App and sample_patch flows, explain
which integration the task needs. Do not edit or publish files.
