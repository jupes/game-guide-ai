-- A Stop command belongs to the GM and campaign across Rotate, End and Start.
-- Document and session identifiers outlive their rows here. Campaign deletion
-- drops the receipt, while the existing append-only audit keeps its tombstone.
CREATE TABLE campaign.reveal_stop_receipts (
  campaign_id text NOT NULL,
  owner_id bigint NOT NULL,
  command_id text NOT NULL CHECK (command_id ~ '^[A-Za-z0-9_-]{16,64}$'),
  document_id text CHECK (document_id ~ '^doc_[A-Za-z0-9_-]{22,60}$'),
  session_id text CHECK (session_id ~ '^ses_[A-Za-z0-9_-]{22,60}$'),
  reveal_epoch bigint CHECK (reveal_epoch > 0),
  CHECK ((session_id IS NULL) = (reveal_epoch IS NULL)),
  PRIMARY KEY (campaign_id, owner_id, command_id),
  FOREIGN KEY (campaign_id, owner_id) REFERENCES campaign.campaigns (id, owner_id) ON DELETE CASCADE
);

CREATE TABLE campaign.reveal_stop_history_window (
  singleton boolean PRIMARY KEY CHECK (singleton),
  last_audit_id bigint
);

-- Previous revisions append one audit event per disclosure, or one when
-- nothing was showing. Only explicit GM Stop reasons carry a Stop command;
-- Confirm replacement, reconciliation, and malformed legacy rows do not.
CREATE FUNCTION campaign.explicit_stop_epoch(reason text, session_ref text, detail jsonb)
RETURNS bigint LANGUAGE sql STABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
  SELECT CASE WHEN reason IN ('stop_all', 'gm_stop')
    AND session_ref ~ '^ses_[A-Za-z0-9_-]{22,60}$' AND detail->>'session_id' = session_ref
    AND jsonb_typeof(detail->'command_id') = 'string' AND detail->>'command_id' ~ '^[A-Za-z0-9_-]{16,64}$'
    AND ((reason = 'stop_all' AND detail->'document_id' = 'null'::jsonb)
         OR detail->>'document_id' ~ '^doc_[A-Za-z0-9_-]{22,60}$')
    AND jsonb_typeof(detail->'reveal_epoch') = 'number' AND detail->>'reveal_epoch' ~ '^[1-9][0-9]*$'
    AND pg_input_is_valid(detail->>'reveal_epoch', 'bigint')
    THEN (detail->>'reveal_epoch')::bigint END
$$;

-- Shared filter for the online import and temporary point lookup. Tombstones
-- without their original campaign/owner have nothing to import.
CREATE VIEW campaign.historical_reveal_stops AS
SELECT e.id AS audit_id, c.id AS campaign_id, c.owner_id, e.detail->>'command_id' AS command_id,
       CASE WHEN e.reason_code = 'gm_stop' THEN e.detail->>'document_id' END AS document_id,
       e.object_ref AS session_id, campaign.explicit_stop_epoch(e.reason_code, e.object_ref, e.detail) AS reveal_epoch
FROM audit.events e JOIN campaign.campaigns c ON c.id = e.campaign_id_tombstone AND c.owner_id::text = e.actor_ref
WHERE e.action = 'reveal.stopped' AND e.actor_kind = 'gm' AND e.object_kind = 'table_session'
  AND e.decision = 'allowed' AND e.reason_code IN ('gm_stop', 'stop_all');

CREATE FUNCTION campaign.guard_reveal_stop_audit() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog AS $$
DECLARE
  gm bigint;
  command text := NEW.detail->>'command_id';
  document text := CASE WHEN NEW.reason_code = 'gm_stop' THEN NEW.detail->>'document_id' END;
  epoch bigint := campaign.explicit_stop_epoch(NEW.reason_code, NEW.object_ref, NEW.detail);
  cutoff bigint;
  saved campaign.reveal_stop_receipts%ROWTYPE;
BEGIN
  IF epoch IS NULL THEN RETURN NEW; END IF;
  SELECT c.owner_id INTO gm FROM campaign.campaigns c
    WHERE c.id = NEW.campaign_id_tombstone AND c.owner_id::text = NEW.actor_ref;
  IF NOT FOUND THEN RETURN NEW; END IF;

  SELECT * INTO saved FROM campaign.reveal_stop_receipts r
    WHERE (r.campaign_id, r.owner_id, r.command_id) = (NEW.campaign_id_tombstone, gm, command);
  IF NOT FOUND THEN
    SELECT w.last_audit_id INTO STRICT cutoff FROM campaign.reveal_stop_history_window w WHERE w.singleton;
    IF cutoff IS NOT NULL THEN
      -- The audit writer barrier below made this a closed prefix. Every row
      -- from the current legacy transaction is newer, including fan-out.
      IF EXISTS (SELECT 1 FROM campaign.historical_reveal_stops h
                 WHERE h.campaign_id = NEW.campaign_id_tombstone AND h.owner_id = gm
                   AND h.command_id = command AND h.audit_id <= cutoff AND h.reveal_epoch IS NOT NULL) THEN
        RAISE EXCEPTION USING ERRCODE = '55P03', MESSAGE = 'reveal stop already recorded';
      END IF;
    END IF;
    INSERT INTO campaign.reveal_stop_receipts VALUES (NEW.campaign_id_tombstone, gm, command, document,
                                                     NEW.object_ref, epoch) ON CONFLICT DO NOTHING;
    -- A duplicate insert may have waited for another transaction. Re-read
    -- under READ COMMITTED after its decision, including a no-session claim.
    SELECT * INTO STRICT saved FROM campaign.reveal_stop_receipts r
      WHERE (r.campaign_id, r.owner_id, r.command_id) = (NEW.campaign_id_tombstone, gm, command);
  END IF;
  IF (saved.document_id, saved.session_id, saved.reveal_epoch)
     IS DISTINCT FROM (document, NEW.object_ref, epoch) THEN
    -- Previous binaries map this to a content-free retryable refusal. Raising
    -- rolls back their earlier epoch/slot changes and transactional NOTIFY.
    RAISE EXCEPTION USING ERRCODE = '55P03', MESSAGE = 'reveal stop already recorded';
  END IF;
  RETURN NEW;
END
$$;

-- Wait out writers that have already allocated an audit id. Hold the barrier
-- only for the indexed maximum and trigger installation, never an audit scan.
LOCK TABLE audit.events IN SHARE ROW EXCLUSIVE MODE;
INSERT INTO campaign.reveal_stop_history_window SELECT true, coalesce(max(id), 0) FROM audit.events;
CREATE TRIGGER guard_reveal_stop BEFORE INSERT ON audit.events FOR EACH ROW
  WHEN (NEW.action = 'reveal.stopped' AND NEW.actor_kind = 'gm' AND NEW.object_kind = 'table_session'
        AND NEW.decision = 'allowed' AND NEW.reason_code IN ('gm_stop', 'stop_all'))
  EXECUTE FUNCTION campaign.guard_reveal_stop_audit();
