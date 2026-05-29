"""APNs push notifications for the sibyl-ios companion app.

- ``apns_client``  — token-based APNs sender (JWT ES256 / HTTP-2).
- ``device_store`` — ``device_tokens`` table wrapper.
- ``apns_notifier``— LISTEN sibyl_kill_switch → push daemon.
- ``pnl_digest``   — timer-driven daily P&L summary push.
"""
