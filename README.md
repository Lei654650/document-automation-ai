# Document Automation AI V46.0.1

V46.0.1 completes the production payment provider integration for Lemon Squeezy while preserving Stripe as a compatibility fallback. The payment flow now covers checkout creation, signed webhook verification, idempotent order settlement, AI Credits delivery, license activation, subscription renewals, cancellation grace periods, and expiration handling.

Before accepting live payments, configure the real Lemon Squeezy API key, Store ID, Webhook Secret, and Variant IDs described in `PAYMENT_SETUP_CN.md`.

Detailed payment deployment steps: `PAYMENT_SETUP_CN.md`  
Release notes: `V46_0_1_LEMON_SQUEEZY_PAYMENT_CHANNEL.md`  
V46 acceptance reference: `ACCEPTANCE_REPORT_V46.md`

Complete enterprise AI document automation project.

## Local startup

For a normal Windows start, double-click `Start_All.bat`.

- Website: http://localhost:5173
- API docs: http://localhost:8000/docs

Normal daily startup keeps the bundled runtime/dependencies and does not rebuild them each time. Use `Setup_Once.bat` only when initial setup or dependency repair is required.

## Project structure

- `frontend/` React + Vite frontend
- `backend/` FastAPI backend
- `Start_All.bat` Windows one-click startup
- `PAYMENT_SETUP_CN.md` Lemon Squeezy production configuration guide

## Version

Version 46.0.1

## OCR setup on Windows

Run `Install_OCR_Engine.bat` from the project root. The window remains open and reports a clear success or error message. After setup, close any running backend window and run `Start_All.bat` again.

## Windows startup notes

1. After first extraction, run `Setup_Once.bat` only if setup has not already been completed.
2. Use `Start_All.bat` for normal daily startup.
3. Use `Stop_All.bat` before replacing the project or when services must be stopped.
4. Dependency installation is not part of normal startup.
5. Logs are stored in `logs/setup.log`, `logs/backend.log`, `logs/frontend.log`, and `logs/startup.log`.
