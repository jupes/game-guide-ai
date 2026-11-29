-- A nullable field leaves every existing snapshot and older writer compatible.
-- Enable citation writes only after bibliography-aware writers serve all traffic.
ALTER TABLE campaign.document_versions
  ADD COLUMN bibliography jsonb,
  ADD CONSTRAINT document_version_bibliography_shape CHECK (
    CASE jsonb_typeof(bibliography)
      WHEN 'array' THEN jsonb_array_length(bibliography) BETWEEN 1 AND 8
      ELSE bibliography IS NULL
    END
  );
