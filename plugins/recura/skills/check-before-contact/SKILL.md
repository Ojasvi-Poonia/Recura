---
description: Check a payment retry, a customer message or a call against Recura's contract before it happens. Use before retrying a failed payment or mandate debit, before sending an SMS, WhatsApp, email or voice reminder about a payment, before escalating a customer to a person, or when asked whether such a contact is allowed.
---

# Check before you retry or contact

Use the Recura MCP server's `check_action` tool before any retry, reminder or escalation,
and act only when its answer is `allowed`.

1. Describe the proposal only: `event_id`, `customer_id`, `action` (`RETRY_NOW`,
   `RETRY_SCHEDULED`, `SWITCH_METHOD`, `NUDGE` or `ESCALATE_HUMAN`), `amount_paise`, and
   `episode_started_at` (when the failure happened, ISO 8601). Add what applies:
   `source_type`, `failure_reason`, `method`, `mandate_id` and `sequence` for a mandate
   debit, `channel` (`sms`, `whatsapp`, `email`, `voice`) and `template_id` for a message,
   `scheduled_at` for a later send, and `purpose: consent_request` when asking for consent.
2. Never supply facts about the customer, such as consent, opt-out, attempts so far,
   whether they paid or disputed. The tool doesn't take them: they come from the
   operator's records or stay unknown.
3. Call `check_action` and read `answer`:
   - `allowed`: the action may go ahead. If `send_at` is present, the contract moved it to
     that time, so use that time.
   - `blocked`: don't act. Report each rule in `blocked_by` with its reason.
   - `cannot_check`: a rule needs a fact nobody has recorded, for example whether the
     payment has since been made. This is not permission. Name the facts in `unchecked`
     and stop.
4. Don't retry the check with changed details to get a different answer. If the proposal
   itself changes, such as a different channel or a later time, check the new one.

Amounts are in paise (₹1 = 100 paise). The tool sends nothing and moves no money. It only
answers whether the action may go ahead, and the person or system acting stays
responsible for acting on that answer.
