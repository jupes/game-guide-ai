# Private GM what-if branches

## Scope and boundary

An explicit **Continue in a copy** action lets a GM explore an alternate response, encounter outcome, or campaign direction from a selected point. It creates a private, unlinked conversation for the authenticated owner in the source's recorded chat mode (`started_mode`). The source conversation, campaign records, and live player table remain unchanged. The server derives the owner from the session and checks source ownership in the transaction that creates the destination. Foreign and absent sources have the same not-found result.

M2 carry-forward starts a chat with a committed summary and a source pointer. A what-if branch starts from a selected completed exchange and carries a bounded window of actual prompts and answers through that exchange.

## Minimum copy and provenance

- Offer the action on a `ChatEntry` with both a prompt and a completed answer in the recorded chat mode. Carry forward its prompt and answer text, then the most recent eligible exchanges before it that fit within the existing bounded thread turn and context limits. Present them in chronological order. If the selected exchange alone exceeds the limit, show that it is too long to copy.
- The allowlist contains prompt and answer text. Attachments, retrieved source objects, routing, tool results, pending turns, document edits and session dividers stay with the source. The copy gains no access to the source campaign or its resources.
- Validate the cutoff entry inside the owner-scoped source and recheck it in the creation transaction. A missing, deleted or ineligible entry yields no destination. If the legacy source still has no `started_mode`, use the existing conversation mode-binding flow before offering the action.
- Record the source conversation ID and selected entry ID as server-managed lineage. Each inherited exchange gets a fresh destination ID and keeps the specific source entry ID it came from, so deletion can reach copies of copies without removing unrelated exchanges. The destination's existing owner and creation time are sufficient.
- On mobile, expose the action from the selected entry's compact overflow menu. Explain that the copy is private and starts from this point. Confirm the selected entry and provide Cancel/Continue controls with keyboard and screen-reader labels. After success, navigate to the copy and announce its origin; failure leaves the source view intact and offers retry.

## Source deletion and retention

The proposed v1 policy removes the inherited exchanges and lineage when the source is deleted or expires. It keeps original exchanges written in the branch. Deleting a branch removes the branch's data. Account deletion removes both conversations and their copies. Apply source deletion and expiration to every derived copy, including a copy of a copy. The UI should explain this before creating a branch and show when inherited history has been removed.

Treat inherited messages as separate from branch-authored messages so they can be removed at the correct boundary. Keep inherited text out of persistent summaries and indexes in v1. Source deletion and branch creation must agree on ownership and source visibility under concurrent writes. Cleanup must be idempotent. Record the retention policy for stored conversations in `agent-forge-harness-7ak` before persisting inherited text. That decision supplies the inactivity schedule and must address any source text reproduced in later answers.

## Required examples and regression fixtures

1. **Same owner and channel.** A GM selects a completed entry in their GM conversation. The new private conversation retains GM mode, contains the bounded text through the cutoff and leaves the source, campaign and table unchanged.
2. **Cross-owner.** Another account submits a source or entry ID. The service returns the same result as a missing ID and creates no copy.
3. **Stale link.** The source or cutoff is deleted after load. The request creates no copy and shows that the selected turn is no longer available.
4. **Mobile interaction.** The entry menu exposes an accessible action on a narrow viewport. Cancel makes no request. Success opens the private copy. A request failure preserves the source view and allows a retry.
5. **Deletion.** Test explicit deletion, inactivity cleanup, account deletion, copy-of-copy and retries. A unique phrase in inherited text should disappear from every copy after the source is deleted, while unrelated original branch turns survive.
6. **Omitted entries.** Include a pending prompt, a tool result and attached content around the cutoff. Verify the copy contains the eligible text exchanges alone and emits no table events or tool invocations.
