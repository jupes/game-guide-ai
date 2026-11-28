-- A legacy caller may claim any unseen conversation ID, including IDs that
-- predate the server-minted namespace. Remember only a keyed digest when a
-- linked conversation is deleted, so old clients cannot recreate its history.
CREATE TABLE chat.retirement_secret (
  singleton boolean PRIMARY KEY CHECK (singleton),
  secret bytea NOT NULL CHECK (octet_length(secret) = 32)
);
INSERT INTO chat.retirement_secret VALUES (true, sha256(uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid())));
CREATE TABLE chat.retired_conversations (
  digest bytea PRIMARY KEY CHECK (octet_length(digest) = 32)
);
REVOKE ALL ON chat.retirement_secret, chat.retired_conversations FROM PUBLIC;

CREATE FUNCTION chat.fence_retired_conversation() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
  target text;
  identifier bytea;
BEGIN
  IF TG_OP = 'DELETE' THEN target := OLD.conversation_id;
  ELSE target := NEW.conversation_id;
  END IF;
  -- Fixed-width inner digest: neither title-like legacy IDs nor unsalted
  -- fingerprints appear in the retained data. No external secret is needed.
  SELECT sha256(k.secret || sha256(convert_to(target, 'UTF8'))) INTO STRICT identifier
    FROM chat.retirement_secret k WHERE k.singleton;
  IF TG_OP = 'DELETE' THEN
    INSERT INTO chat.retired_conversations VALUES (identifier) ON CONFLICT DO NOTHING;
  ELSIF current_setting('transaction_isolation') IN ('repeatable read', 'serializable') THEN
    -- The transaction snapshot can predate an already committed retirement.
    -- The unique index arbitrates against that row regardless of visibility:
    -- a conflict refuses the claim or raises the normal serialization failure.
    INSERT INTO chat.retired_conversations VALUES (identifier) ON CONFLICT DO NOTHING;
    IF NOT FOUND THEN
      RAISE EXCEPTION USING ERRCODE = 'GGC01', MESSAGE = 'conversation unavailable';
    END IF;
    -- A fresh conversation keeps no marker. This temporary row is invisible
    -- outside the transaction, including if a later statement rolls back.
    DELETE FROM chat.retired_conversations WHERE digest = identifier;
  ELSIF EXISTS (SELECT 1 FROM chat.retired_conversations WHERE digest = identifier) THEN
    RAISE EXCEPTION USING ERRCODE = 'GGC01', MESSAGE = 'conversation unavailable';
  END IF;
  RETURN NULL;
END
$$;
REVOKE ALL ON FUNCTION chat.fence_retired_conversation() FROM PUBLIC;
CREATE TRIGGER conversations_retire_linked AFTER DELETE ON chat.conversations
  FOR EACH ROW WHEN (OLD.campaign_id IS NOT NULL) EXECUTE FUNCTION chat.fence_retired_conversation();
-- AFTER the unique key's wait. A BEFORE INSERT check could miss the marker
-- of an uncommitted delete and then insert once that delete commits.
CREATE TRIGGER conversations_refuse_retired AFTER INSERT ON chat.conversations
  FOR EACH ROW EXECUTE FUNCTION chat.fence_retired_conversation();

-- The owner-qualified campaign scan can also reach a thread through a
-- legacy invocation's FK. Index that incoming edge for both checks and deletes.
CREATE INDEX tool_invocations_conversation_idx ON campaign.tool_invocations (conversation_id);
CREATE INDEX document_edits_conversation_idx ON campaign.document_edits (conversation_id);

-- Permanent deletion includes archived documents and removed seats. The
-- partial indexes used for the current library and active aliases omit those.
CREATE INDEX documents_campaign_idx ON campaign.documents (campaign_id);
CREATE INDEX participants_campaign_idx ON campaign.participants (campaign_id);
