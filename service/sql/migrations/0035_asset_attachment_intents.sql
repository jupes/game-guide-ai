-- Only a newly reserved upload that explicitly opts in has a row. Existing
-- assets and failure diagnostics, including unreferenced ones, remain retained.
CREATE TABLE campaign.asset_attachment_intents (
  asset_id text PRIMARY KEY REFERENCES campaign.assets (id) ON DELETE CASCADE,
  settled_at timestamptz
);
CREATE INDEX asset_attachment_intents_due_idx
  ON campaign.asset_attachment_intents (settled_at, asset_id) WHERE settled_at IS NOT NULL;

-- The byte PUT may land on the previous service revision. Arm the grace
-- period from the committed ready or failed transition, including for that
-- writer. Failed uploads have already released their byte reservation.
CREATE FUNCTION campaign.update_attachment_intent_state() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
BEGIN
  IF NEW.state IN ('ready','failed') THEN
    UPDATE campaign.asset_attachment_intents SET settled_at = NEW.state_changed_at WHERE asset_id = NEW.id;
  ELSE
    DELETE FROM campaign.asset_attachment_intents WHERE asset_id = NEW.id;
  END IF;
  RETURN NULL;
END
$$;
CREATE TRIGGER assets_attachment_intent_state AFTER UPDATE OF state ON campaign.assets
  FOR EACH ROW WHEN (NEW.state IN ('ready','failed','deleted') AND OLD.state IS DISTINCT FROM NEW.state)
  EXECUTE FUNCTION campaign.update_attachment_intent_state();

-- Each source supplies an exact asset ID and an authoritative campaign. No
-- scan of a document, history, transcript, or other campaign is needed.
-- A second writer can claim the same asset. A cleanup taking its row first
-- must win against an overlapping claim, including on the previous revision.
CREATE FUNCTION campaign.claim_referenced_attachment() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
  target text;
  scope_id text;
  asset_kind text := 'image';
  cue_asset_scope text;
  cue_asset_kind text;
BEGIN
  CASE TG_TABLE_NAME
  WHEN 'documents' THEN
    target := NEW.data #>> '{portrait,asset_id}';
    scope_id := NEW.campaign_id;
  WHEN 'document_versions' THEN
    target := NEW.data #>> '{portrait,asset_id}';
    SELECT d.campaign_id INTO scope_id FROM campaign.documents d WHERE d.id = NEW.document_id;
  WHEN 'timeline_entries' THEN
    target := CASE WHEN NEW.entry_kind = 'attached_image' THEN NEW.payload ->> 'asset_id'
                   ELSE NEW.payload #>> '{invocation,result,asset,asset_id}' END;
    SELECT c.campaign_id INTO scope_id FROM chat.conversations c
      JOIN campaign.campaigns k ON k.id = c.campaign_id AND k.owner_id = c.user_id
      WHERE c.conversation_id = NEW.conversation_id;
  WHEN 'tool_invocations' THEN
    target := NEW.result #>> '{asset,asset_id}';
    SELECT c.campaign_id INTO scope_id FROM chat.conversations c
      JOIN campaign.campaigns k ON k.id = c.campaign_id AND k.owner_id = c.user_id
      WHERE c.conversation_id = NEW.conversation_id AND c.campaign_id = NEW.campaign_id AND c.user_id = NEW.owner_id;
  WHEN 'audio_cues' THEN
    target := NEW.asset_id;
    asset_kind := 'audio';
    -- The old FK allows a mismatched campaign. Its physical purge CASCADE
    -- would delete even that other campaign's cue. Serialize every new cue
    -- against a tombstone; the cleanup's global cue existence check sees a
    -- committed winning cue regardless of which campaign supplied it.
    SELECT a.campaign_id, a.kind INTO cue_asset_scope, cue_asset_kind
      FROM campaign.assets a WHERE a.id = target AND a.state <> 'deleted' FOR SHARE;
    IF NOT FOUND THEN
      RAISE EXCEPTION USING ERRCODE = 'GGA01', MESSAGE = 'attachment unavailable';
    END IF;
    SELECT id INTO scope_id FROM campaign.campaigns WHERE id = NEW.campaign_id AND owner_id = NEW.created_by;
    IF scope_id IS DISTINCT FROM cue_asset_scope OR cue_asset_kind <> 'audio' THEN
      -- A legacy cross-scope FK cannot claim the bytes. Preserve both the
      -- intent and its exact deadline, but give the marker a new MVCC version:
      -- a cleanup using an older repeatable snapshot must retry its locked
      -- marker check rather than missing this cue and scheduling a cascade.
      UPDATE campaign.asset_attachment_intents SET settled_at = settled_at WHERE asset_id = target;
      RETURN NULL;
    END IF;
  END CASE;

  -- Do not impose an existence constraint on unmarked legacy references.
  -- For example, a new document version may carry an unchanged portrait
  -- whose GM intentionally deleted its bytes. Only pending uploads compete.
  IF EXISTS (SELECT FROM campaign.asset_attachment_intents i JOIN campaign.assets a ON a.id = i.asset_id
             WHERE i.asset_id = target AND a.campaign_id = scope_id AND a.kind = asset_kind) THEN
    -- Asset before intent on every path, including the expiry/discard writer.
    -- At READ COMMITTED this rechecks ready after any winning tombstone.
    PERFORM 1 FROM campaign.assets WHERE id = target AND campaign_id = scope_id AND state = 'ready' FOR SHARE;
    IF NOT FOUND THEN
      RAISE EXCEPTION USING ERRCODE = 'GGA01', MESSAGE = 'attachment unavailable';
    END IF;
    DELETE FROM campaign.asset_attachment_intents WHERE asset_id = target;
  END IF;
  RETURN NULL;
END
$$;

-- WHEN excludes ordinary updates before PostgreSQL queues an AFTER trigger.
-- Both the current document and every version can retain an image. A live
-- reveal pins precisely one of those versions (0018).
CREATE TRIGGER documents_claim_attachment AFTER INSERT OR UPDATE OF data ON campaign.documents
  FOR EACH ROW WHEN (NEW.data #>> '{portrait,asset_id}' IS NOT NULL)
  EXECUTE FUNCTION campaign.claim_referenced_attachment();
CREATE TRIGGER versions_claim_attachment AFTER INSERT OR UPDATE OF data ON campaign.document_versions
  FOR EACH ROW WHEN (NEW.data #>> '{portrait,asset_id}' IS NOT NULL)
  EXECUTE FUNCTION campaign.claim_referenced_attachment();
CREATE TRIGGER entries_claim_attachment AFTER INSERT OR UPDATE OF payload ON chat.timeline_entries
  FOR EACH ROW WHEN ((NEW.entry_kind = 'attached_image' AND NEW.payload ->> 'asset_id' IS NOT NULL)
    OR (NEW.entry_kind = 'tool' AND NEW.payload #>> '{invocation,status}' = 'done'
        AND NEW.payload #>> '{invocation,result,result_kind}' = 'media'))
  EXECUTE FUNCTION campaign.claim_referenced_attachment();
CREATE TRIGGER invocations_claim_attachment AFTER INSERT OR UPDATE OF result ON campaign.tool_invocations
  FOR EACH ROW WHEN (NEW.status = 'done' AND NEW.result ->> 'result_kind' = 'media')
  EXECUTE FUNCTION campaign.claim_referenced_attachment();
-- A saved cue, including an archived one, owns its source. Timeline cue
-- attachments and both live audio slots refer to the cue rather than the asset.
CREATE TRIGGER cues_claim_attachment AFTER INSERT OR UPDATE OF asset_id ON campaign.audio_cues
  FOR EACH ROW EXECUTE FUNCTION campaign.claim_referenced_attachment();
