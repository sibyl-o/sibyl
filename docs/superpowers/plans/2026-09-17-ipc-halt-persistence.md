# Halt persistence implementation plan

1. Reproduce corrupt-halt trading and loss of genuine risk state through real
   paper cycles and graceful shutdown/checkpoint/restore, using unique temp dirs.
2. Trip on existing halt read/decode errors, keep absent-file behavior, and retain
   an existing trip's cause. Preserve kill state in final shutdown checkpoints.
3. Remove unconditional simulation startup reset and global halt deletion;
   document recovery boundaries without changing #2199's narrow preflight clear.
4. Run targeted OCaml tests plus full pre-push on #2255 test-isolated base.
5. Save evidence, freeze commit, parent independent review and draft publication.

Completed local implementation and verification: corrupt/unreadable/dangling
halt failures now block actual cycles; graceful shutdown persists actual
drawdown state; unconditional simulation restart clearing removed. Final full
pre-push passed. Parent exact-head independent review/publication remains next.
