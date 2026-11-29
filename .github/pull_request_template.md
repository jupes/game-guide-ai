## Change

Describe the behavior affected and link the Bead or design rule.

## Verification

List the checks run and any remaining release evidence.

## Review checklist

- [ ] New public code has a production caller or names the open Bead that will add one.
- [ ] Unreleased create-then-drop migrations are consolidated before promoting integration.
- [ ] Review probes extend existing parametrized tests where the cases share setup.
- [ ] Production comments point to the relevant design rule. Review dispositions live in the PR or linked Bead.
- [ ] Integration is promoted at least once per epic. Use the `release-train` label for a planned larger promotion.
