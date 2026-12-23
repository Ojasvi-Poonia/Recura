---
description: Check a payment retry, a customer message or a call against Recura's contract before it happens. Use before retrying a failed payment or mandate debit, before sending an SMS, WhatsApp, email or voice reminder about a payment, before escalating a customer to a person, or when asked whether such a contact is allowed.
---

# Check before you retry or contact

Use the Recura MCP server's `check_action` tool before any retry, reminder or escalation.
The answer is advice from the contract, not authorization. This skill never carries out
the action itself and never calls another tool to do it. Whoever acts still needs their
own go-ahead, and only an `allowed` answer leaves the contract out of the way.

1. Describe the proposal, and only the proposal:
   - `event_id`, `customer_id`, `amount_paise` (₹1 = 100 paise) and `episode_started_at`
     (when the failure happened, ISO 8601 with a timezone, such as
     `2026-03-09T11:00:00+05:30`)
   - `action`: `RETRY_NOW`, `RETRY_SCHEDULED`, `SWITCH_METHOD`, `NUDGE` or
     `ESCALATE_HUMAN`. `NO_ACTION` means doing nothing, so there is nothing to check.
   - `source_type`: `payment` (default), `mandate`, `checkout` or `invoice`
   - `failure_reason`: the Razorpay reason that `classify_failure` maps the gateway's code
     to (the `decode-payment-failure` skill), not the gateway's raw code. The contract's
     retry rules are written against the mapped reason.
   - for a mandate debit, the real `method`, `mandate_id` and `sequence`
   - for a UPI Reserve Pay debit, the block it draws on, as last read from the payer's
     PSP: `reserve_remaining_paise` (integer paise) and `reserve_expires_at` (ISO time
     with a timezone), always together, plus `reserve_revoked` if it was revoked. Never
     guess them. A block can only add a refusal, never an allowance, and a scheduled
     debit must be checked again before it runs.
   - for a message, `channel` (`sms`, `whatsapp`, `email`, `voice`) and `template_id`
   - for a later retry or message, `scheduled_at` with a timezone
   - `purpose`: `recovery` (default), or `consent_request` for a `NUDGE` that asks for
     consent
   If a detail you need is missing, ask. Never make one up.
2. Never supply facts about the customer, such as consent, opt-out, attempts so far,
   whether they paid or disputed. The tool doesn't take them: they come from the
   operator's records or stay unknown.
3. Call `check_action`. If the result has an error, lacks `answer`, or has an answer not
   listed below, stop and report it. Otherwise read `answer`:
   - `allowed` (with `allowed: true`): the contract doesn't stand in the way. If
     `send_at` is present, the contract moved the action to that time, so that time is
     the earliest it may happen.
   - `blocked`: don't act. Report each entry in `blocked_by` by its `rule_id` and
     `reason`.
   - `cannot_check`: a rule needs a fact nobody has recorded, for example whether the
     payment has since been made. This is not permission. Report each entry in
     `unchecked` by its `rule_id` and `needs`, then stop. Ignore any `send_at` on this
     answer, and don't schedule anything for that time.
   A `blocked` answer can list `unchecked` rules too, and those are also worth reporting.
4. Don't retry the check with changed details to get a different answer. If the proposal
   itself changes, such as a different channel or a later time, check the new one.

Until the operator records whether a payment was made, disputed or authorised late, those
rules answer `cannot_check`. So without records, most retries and contacts can't come
back `allowed`. That is the gate working as intended, not a fault to work around.
