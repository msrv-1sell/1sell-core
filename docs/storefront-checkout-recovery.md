# Recover a previous SaaS checkout

The storefront backend must use the verified storefront `Host` on calls to Core.
The internal routes below are available to the storefront server. They are outside
public OpenAPI and must stay outside the public ingress routing rules. A response
from an older Core or a failed call cannot establish admission.

| Method and path | Request | Result |
| --- | --- | --- |
| `GET /internal/v1/storefront/checkout-admission` | Verified storefront host | `200 {"allowed": boolean}`. In strict SaaS, admission requires approved storefront policy, an unrestricted shop and configured sale terms. Treat any other result as an unknown admission. Use this check only in SaaS. |
| `GET /internal/v1/storefront/checkout-result` | Original `Idempotency-Key` and the owner's Core bearer or the original `X-Guest-Order-Session` | `200 {id,status,channel,total,currency,created_at,items}` for the previous web order. `404 checkout_result_not_found` covers absent orders, unknown shops, wrong owners and expired or invalid credentials. |
| `POST /internal/v1/storefront/login-code` | `{email}` in strict SaaS | `202 {"status":"accepted"}`, including when the account cannot use this route. |
| `POST /internal/v1/storefront/login` | `{email,otp_code}` in strict SaaS | The usual Core `TokenResponse`, or `401` for an invalid sign-in. |

Responses are private and non-cacheable. Result lookup reads the order, never
starts a payment, and returns `X-Sale-Terms-Version` only when the previous
acceptance is on file and access has been verified. A guest checkout that needs
recovery after a lost response must supply a server-generated 43-character
URL-safe guest session on the first attempt. Keep the session and idempotency key
for that attempt. Never start a new order as a fallback for an unknown result.
A repeat of an existing guest POST requires the same active guest session and
returns nulls for the contact fields. The original guest session cannot be replaced
by replaying an order ID, body, or idempotency key. Checkout errors retain their
normal semantics for a new attempt.

The recovery sign-in is available to confirmed shoppers with an existing web or
agent order at the selected shop. It uses a separate four-digit, one-time code
bound to the shopper and the shop. The existing ten-minute lifetime, resend
interval and three-attempt rule apply. It neither creates nor confirms accounts.
BFF must leave `/auth/signup` closed when admission is refused and must not call
it after a failed recovery sign-in. Once authenticated, every order read still
requires the usual ownership or agent grant checks.

Strict mode closes issuance, reading and verification of legacy guest access
links with `403 guest_order_link_unavailable` for requests reaching Core with
shop authorization. Existing link records are preserved. For an existing web
order, use its active guest session or the authorized buyer account. The agent
retains its existing grant-scoped reads. On-prem and pilot link behavior is
unchanged.
