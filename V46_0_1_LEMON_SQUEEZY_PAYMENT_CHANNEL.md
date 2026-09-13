# V46.0.1 Lemon Squeezy Payment Channel Hotfix

## Scope

This hotfix keeps the V46 application structure intact and completes the production payment-provider layer for Lemon Squeezy. Stripe remains a compatibility fallback.

## Implemented

- Lemon Squeezy hosted checkout creation through `/v1/checkouts`.
- Per-plan and per-credit-pack Variant ID mapping.
- Signed `POST /api/payments/lemonsqueezy/webhook` with HMAC-SHA256 verification.
- Store and test/live-mode validation.
- Idempotent initial entitlement and renewal crediting.
- Subscription create/update/cancel/pause/resume/expire/payment-failure lifecycle handling.
- Cancellation grace-period handling: access remains active until `ends_at`; expiration removes subscription credits and expires the license.
- One-time credit-pack fulfillment and refund audit state.
- Lemon Squeezy-first provider selection with Stripe fallback.
- Checkout is blocked when the Lemon webhook secret or selected Variant ID is missing, preventing an accepted charge without entitlement delivery.
- Payment Center and public/admin payment configuration report Lemon Squeezy readiness and missing variants.
- Frontend payment copy and checkout UI updated for Lemon Squeezy.
- Environment templates and Chinese deployment/payment setup documentation updated.

## Required production configuration

Set the real Lemon Squeezy API key, Store ID, Webhook Secret, and all required Variant IDs in the deployment environment. Do not commit live secrets to the project archive.

After deployment, configure the Lemon Squeezy webhook URL as:

`https://<your-api-domain>/api/payments/lemonsqueezy/webhook`

Then complete one small live payment and verify the order, wallet credits, subscription/License state, renewal and cancellation events.

## Automated validation

- Lemon checkout/webhook/wallet/subscription lifecycle test.
- Duplicate webhook idempotency.
- Stripe compatibility checkout/webhook test.
- V45 delivery acceptance suite.
- V41 security P0 suite.
- Frontend production build.
