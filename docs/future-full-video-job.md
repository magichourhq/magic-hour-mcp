# Full-video jobs in MCP

A user asks for one video and gets one job to follow. Magic Hour saves the plan, carries out its steps, and returns the final downloadable video. The user gives another instruction only when a required input or an approval is missing.

Today `plan_film` returns an ordered plan and quote. The assistant submits each clip and soundtrack task separately, then calls `assemble_film` with their project IDs. An individual render can outlast the MCP connection. The full plan and its progress cannot be recovered from an individual clip ID. The hosted MCP is stateless.

## Customer workflow

1. The assistant turns the brief into a plan with named clips, any audio and titles, and the quote. Start generation only once the request is authorized at that price. Offer storyboard review when the user asks for it.
2. The chat gets one job card. While it runs, the card shows the known progress and the actual step, such as “Making the last clip: wiping the mirror clear.”
3. If a required asset is missing or the latest quote exceeds the agreed price, pause and name the user action. A finished source clip can be downloaded as a clip.
4. When assembly and save complete, the same job card plays the final video and shows **Download**. The finished project also appears through normal project history.

## Proposed API and ownership

Keep the job in the existing account-owned API and database. Reuse the planner, product pricing, existing generation tools and assembler. Pick the production worker and storage implementation in engineering review. The MCP request and app iframe must be able to end without stopping work.

| Operation | Request | Result |
| --- | --- | --- |
| Start a job | Validated plan, quote authorization, and a stable request identifier | Existing or newly created job ID and status |
| Read a job | Job ID | Overall state, completed and total clips, current named step, any specific blocker, and final project ID when ready |
| Resume a paused job | Job ID and the required answer or approval | The same job and its current status |

Every operation authenticates the connected account and checks ownership on the server. The card gets display data and references. Keep the private prompts, attachments and execution details in the saved plan.

## Execution and recovery

- Persist the exact approved plan, references, scope, quote, and stable step IDs before submitting work. Save the accepted project ID for a step before moving on.
- Use the existing upstream account-scoped idempotency mechanism where supported. Bind each submission to its job, its step, and the exact approved request. Reconcile a timed-out submission with the original key before attempting another request. If an accepted result cannot be ruled out, pause for recovery instead of resubmitting a paid step.
- Claim the next runnable step atomically. After a disconnect or restart, read the saved project IDs and check those projects. Give the final save its own stable identity so repeating delivery cannot create a second library result.
- Keep the agreed credit amount attached to the job. Pause before a new charge when the amount or eligibility changes. Existing paid clips remain available. Continue only the steps that still need to run.
- Give the card one stable job ID. It reads job status and, once complete, uses the existing project result path for playback and download. Until there is an owned job, the clip card offers **Download clip** and its ordinary edit actions.

## Clip quality review

- Carry forward `plan_film`'s checks. Fix blocking plan problems and address or disclose its warnings before starting paid work. Review each finished clip using `look_at_video` before assembly. When another clip depends on its frames, review the source first and update the dependent prompt to match what actually rendered, including details such as clothing or props.
- Save the review decision with the clip's project ID, along with any changes to pending prompts or trim ranges. After a restart, review completed clips with no saved decision and reuse decisions already recorded. Assembly starts after the required clips have been reviewed and the audio is ready.
- Trim a bad shot if the story still works and adjust the affected narration and on-screen text timing. If the story needs the shot, keep it and flag its timestamp and estimated redo cost with the final video. Any paid redo requires a separate user request.

## First implementation and release proof

Start with the existing planned text-to-video path and its current supported audio and assembly steps. Keep the existing single-clip workflow. Prove this through the regular MCP entry point:

- Start once and receive one progress card. Reconnect while a clip is rendering and recover the same job. Complete assembly and reopen or download the same final project.
- Disconnect after a clip renders but before review, then reconnect and verify the same clip is reviewed before dependent work or assembly. Reconnect again after the decision is saved and verify it is reused without submitting another render.
- Reuse the original inputs for a duplicate start, an ambiguous submit result, concurrent resume attempts and a restart after a completed clip. Verify a single accepted submission per step and the final charge against the quote.
- Check another account cannot read the job. Verify insufficient credits and a missing reference pause on the specific required action. Verify an abandoned or failed job keeps its completed clips available.
- Use existing QA projects or recorded responses to prove recovery without repeat generation. Record three matched normal-entry cases before requesting human review.

Track accepted full-video requests through to a saved final project and a working download. Compare stalled jobs and duplicate charged submissions with the current split workflow.
