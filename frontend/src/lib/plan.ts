// The literal token the Approve button sends, mirrored from
// agent_loop/app/loop/session_worker.py's PLAN_APPROVAL_MARKER.
//
// Approval has to be an explicit, machine-checkable signal rather than
// something inferred from the reply text. A worker that guessed at "yes
// ok go ahead" and guessed wrong in the permissive direction would hand
// an unapproved agent the editor tools -- so free-text replies
// deliberately do not approve a plan, and the agent asks again.
//
// Kept in its own module so both AppShell (which sends it) and the chat
// transcript (which hides it) read the same constant.
export const PLAN_APPROVAL_MARKER = "[plan-approved]";

// The marker is plumbing, not something the user typed -- strip it before
// rendering so the transcript reads "Approved -- go ahead." rather than
// leaking an internal token into the conversation.
export function stripPlanMarker(text: string): string {
  return text.replace(PLAN_APPROVAL_MARKER, "").trim();
}
