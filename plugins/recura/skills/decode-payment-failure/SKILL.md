---
description: Explain what a failed payment's gateway code means and whether the customer can recover it. Use when someone pastes a decline or failure code, a payment error from Razorpay, Stripe, Cashfree, PhonePe, Juspay, Adyen, Braintree or Checkout.com, or asks why a payment, mandate or checkout failed.
---

# Decode a payment failure

Use the Recura MCP server's `classify_failure` tool. Don't answer from memory: codes
differ between gateways, and the tool reads each gateway's transcribed code list.

1. Find the gateway and the code. The code is the gateway's own string, such as
   `insufficient_funds`, `BAD_REQUEST_ERROR`, or a Stripe `decline_code`. If the gateway
   isn't stated and the code doesn't settle it, ask. Pass a gateway's separate reason
   field as `reason` when there is one.
2. Set `source_type` when the failure isn't a one-off payment: `mandate` for a
   subscription or e-mandate debit, `checkout` for an abandoned checkout, `invoice` for an
   overdue receivable.
3. Call `classify_failure(code, gateway, reason, source_type)`.
4. Report, in plain words:
   - what went wrong (`failure_class`), and the Razorpay reason the code maps to
   - whether the customer can fix it at all (`recoverability`). A merchant-side failure,
     such as a bad request or a configuration error, is the merchant's bug, and messaging
     the customer won't help.
   - any retry delay the gateway states (`min_retry_delay_hours`)
   - the tool's `note`, if it gives one
5. If `mapped` is false, say the code isn't in the transcribed list. Don't guess a
   meaning.

If the user wants to know what to do next, the server's `preview_decision` tool prices
the options for that failure, with doing nothing as one of them. Its advice isn't
permission: any retry or contact still goes through the `check-before-contact` skill.

Recura never sends a message or moves money, and neither does this skill.
