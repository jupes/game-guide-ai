-- Reuse the existing keyed retirement marker for an explicit personal
-- conversation deletion. Campaign-linked rows already use their own trigger.
-- The API sets the flag only inside its owner-scoped deletion transaction.
CREATE TRIGGER conversations_retire_explicit_personal AFTER DELETE ON chat.conversations
  FOR EACH ROW WHEN (
    OLD.campaign_id IS NULL AND current_setting('chat.retire_owned_conversation', true) = 'on'
  ) EXECUTE FUNCTION chat.fence_retired_conversation();
