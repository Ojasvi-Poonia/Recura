---
description: Explain what a failed payment's gateway code means and whether the customer can recover it. Use when someone pastes a decline or failure code, a payment error from Razorpay, Stripe, Cashfree, PhonePe, Juspay, Adyen, Braintree or Checkout.com, or asks why a payment, mandate or checkout failed.
---

# Decode a payment failure

Use the Recura MCP server's `classify_failure` tool. Don't answer from memory: codes
differ between gateways, and the tool reads each gateway's transcribed code list.

1. Find the gateway and the code. `gateway` is one of `razorpay`, `stripe`, `cashfree`,
   `phonepe`, `juspay`, `adyen`, `braintree` or `checkout` (Checkout.com). The code is the
   gateway's own string, such as `insufficient_funds` or a Stripe `decline_code`. If the
   gateway isn't stated and the code doesn't settle it, ask. When the gateway gives a
   separate reason field, pass it as `reason`. Razorpay's `BAD_REQUEST_ERROR`, for
   example, means little without its reason.
2. Set `source_type` to `payment` (the default), `mandate` for a subscription or e-mandate
   debit, `checkout` for an abandoned checkout, or `invoice` for an overdue receivable.
3. Call `classify_failure(code, gateway, reason, source_type)`. If the result has an
   `error`, report it and stop. Don't interpret a result that failed.
4. Report, in plain words:
   - what went wrong (`failure_class`), and the Razorpay `reason` the code maps to
   - whether the customer can fix it at all (`recoverability`). A merchant-side failure,
     such as a bad request or a configuration error, is the merchant's bug, and messaging
     the customer won't help.
   - any retry delay the gateway states (`min_retry_delay_hours`)
   - the tool's `note`, if it gives one
5. If `mapped` is false, say the code isn't in the transcribed list. Don't guess a
   meaning.

If the user wants to know what to do next, use the `preview_decision` tool. It needs the
same `code` and `gateway` and the `amount_paise` (₹1 = 100 paise), and it prices the
options with doing nothing as one of them. Ask for the amount if you don't have it, and
never invent one. Its advice isn't permission. Any retry or contact still goes through
the `check-before-contact` skill, with the mapped `reason` from step 4 as its
`failure_reason`.

Recura never sends a message or moves money, and neither does this skill.
