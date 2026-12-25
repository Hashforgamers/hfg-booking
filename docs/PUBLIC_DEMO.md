# Public demo (demo.hashforgamers.com)

`utils/demo_mode.py` (same module in every backend) is installed in `create_app`:

- **Read-only demo tokens.** Any POST/PUT/PATCH/DELETE with a demo token (`demo: true`,
  `scope: "demo_read"`, issued by hfg-login-service) answers
  `403 {"demo": true, "message": "Demo mode: changes are not saved"}`, except read-only
  POSTs (`getSlotsBatch`, `flex-booking/quote`, `bookings/pricing-preview`). Demo tokens
  can only name the demo cafes (`DEMO_VENDOR_IDS`, default `41,98`) and only from
  `DEMO_ALLOWED_ORIGINS` (default `https://demo.hashforgamers.com`).
- **Hidden from the Hash app.** `getSlots`, `getSlotsBatch`, `games/vendor`,
  `vendor/<id>/passes/available`, `bookings/pricing-estimate`, `POST bookings`,
  `bookings/confirm`, `create_order` and `redeem-voucher` answer 404 for a demo cafe
  unless the caller is a cafe session (owner, staff or demo dashboard token).
- **No WhatsApp.** `whatsapp_automation.enqueue` skips demo cafes and the outbox worker
  suppresses any message queued for one. To test WhatsApp from a demo cafe, list Hash's own
  numbers in `DEMO_WHATSAPP_TEST_NUMBERS` (comma separated); every other number stays blocked.
