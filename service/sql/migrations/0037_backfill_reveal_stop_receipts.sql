-- New legacy commands above the fixed cutoff already acquired receipts in
-- their own transactions. For pre-existing repeats (including multi-row
-- fan-out), retain the first committed operation's scope and session stamp.
WITH first_stops AS (
  SELECT DISTINCT ON (h.campaign_id, h.owner_id, h.command_id)
         h.campaign_id, h.owner_id, h.command_id, h.document_id, h.session_id, h.reveal_epoch
  FROM campaign.historical_reveal_stops h
  WHERE h.audit_id <= (SELECT last_audit_id FROM campaign.reveal_stop_history_window WHERE singleton)
    AND h.reveal_epoch IS NOT NULL
  ORDER BY h.campaign_id, h.owner_id, h.command_id, h.audit_id
)
INSERT INTO campaign.reveal_stop_receipts (campaign_id, owner_id, command_id, document_id, session_id, reveal_epoch)
SELECT s.* FROM first_stops s
-- A campaign can disappear since the scan's snapshot. Take the same parent
-- key lock that the FK will need: if a delete wins, skip only its receipts.
WHERE EXISTS (SELECT 1 FROM campaign.campaigns c WHERE (c.id, c.owner_id) = (s.campaign_id, s.owner_id)
              FOR KEY SHARE)
ON CONFLICT DO NOTHING;

-- Retire the historical lookup in the same commit as the import. Keep the
-- empty window's schema for previous and in-flight writers: no audit DDL
-- here, and no dependency on timing a DROP against a running trigger.
UPDATE campaign.reveal_stop_history_window SET last_audit_id = NULL WHERE singleton;
