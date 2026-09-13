# Online deployment

Version: Document Automation AI V46.0.0

## 1. Backend first

1. Create the Railway or Render backend service from the included deployment files.
2. Fill variables from `backend/.env.cloud.example`.
3. Keep both development-code flags false in production.
4. Configure durable storage at `/data` when the platform supports it.
5. Deploy and verify `/api/health`, `/api/readiness`, `/api/capabilities`, and `/api/public-config`.
6. Confirm the backend reports version `46.0.0`.

## 2. Frontend second

1. Import the frontend using `vercel.json`, or serve the built frontend from the backend.
2. When deploying separately, set `VITE_API_BASE_URL` to the verified backend origin.
3. Verify browser calls from `https://docai365.com` and `https://www.docai365.com`.
4. Set backend `PUBLIC_BASE_URL` and `CORS_ORIGINS` to the final frontend origins, then redeploy.

## 3. Identity and email

1. Configure SMTP variables and verify registration and password-reset messages.
2. Disable production development-code output.
3. Add the final domain as an authorized JavaScript origin in Google Cloud when Google login is enabled.
4. Verify a brand-new customer can register, verify email, sign in, sign out and reset the password on another computer.

## 4. AI providers

Fill OpenAI and/or DeepSeek variables. Select the active provider with `TRANSLATION_PROVIDER`. Test each provider separately with a short request before accepting document workloads.

## 5. Lemon Squeezy payment

1. Complete the Lemon Squeezy store review and create the subscription/credit-pack variants listed in `PAYMENT_SETUP_CN.md`.
2. Configure `LEMON_SQUEEZY_API_KEY`, `LEMON_SQUEEZY_STORE_ID`, `LEMON_SQUEEZY_WEBHOOK_SECRET` and every required `LEMON_SQUEEZY_VARIANT_*` variable on the backend.
3. Create the webhook endpoint:

   ```text
   https://api.docai365.com/api/payments/lemonsqueezy/webhook
   ```

4. Subscribe to order and subscription lifecycle events from `PAYMENT_SETUP_CN.md`.
5. Run Test Mode first and confirm checkout, signature rejection, initial crediting, renewal idempotency, cancellation grace period and expiration.
6. Confirm `/api/payments/config` returns `provider=lemonsqueezy`, `webhook_configured=true`, `missing_variants=[]`.
7. Switch `LEMON_SQUEEZY_TEST_MODE=false` and complete a small live payment before public release.
8. Keep Stripe variables empty unless intentionally using the compatibility fallback.

## 6. Rollback

Keep the previous deployment available until health checks, authentication, document tasks and all enabled payment methods pass. Roll back the deployment image or commit; never copy a production database into the local project.
