# SoulCode Freemium Billing

## Approved product decision
- Trial: 3 days, started on the user's first /start after this version is deployed; the trial cannot be reset.
- Monetization: monthly/yearly subscriptions plus one-off analysis credits.
- No automatic recurring charge is implemented. A purchase grants a fixed access period; renewal requires a new purchase.
- Telegram Stars (XTR) is the in-bot payment rail, reusing the existing Stars invoice integration.

## Implemented in this branch
- A storage-agnostic entitlement service in billing.py.
- A 3-day trial is initialized idempotently when the user opens /start or the Premium screen.
- The Premium screen displays trial/subscription status.
- Configurable Telegram Stars products and invoice creation for monthly/yearly Premium and individual palmistry, numerology, and natal report credits.
- Payment pre-checkout validates the user, product, currency, amount, and pending order.
- Successful generic purchases grant subscription time or one analysis credit. A processed payload marker prevents duplicate entitlement grants.
- Existing paid full natal-chart flow remains separate.
- Billing terms and payment support text are updated.

## Environment configuration
Set these values in the deployment environment. All default to zero, which hides the corresponding purchase button:
- SOULCODE_PREMIUM_MONTHLY_STARS
- SOULCODE_PREMIUM_YEARLY_STARS
- SOULCODE_PALMISTRY_STARS
- SOULCODE_NUMEROLOGY_REPORT_STARS
- SOULCODE_NATAL_REPORT_STARS

Prices are Telegram Stars (integer XTR amounts). Do not enable a product price until its report flow is available and tested.

## Entitlement model
Billing fields are stored inside storage.users[user_id]:
- trial_started_at, trial_expires_at, trial_status
- subscription_status, subscription_product, subscription_expires_at
- analysis_credits: map of analysis key to remaining purchased runs
- processed_billing_payloads: payment payloads already applied to prevent duplicate grants

billing.py provides ensure_trial, access_status, grant_subscription, grant_analysis_credit, and consume_analysis_credit.

## Remaining before public launch
1. Finalize the price of each product and configure the environment variables.
2. Decide exactly which existing features remain free after the trial.
3. Add access_status checks to every paid feature entry point.
4. Consume one-off analysis credits only after the corresponding report has been generated successfully.
5. Do not enable individual palmistry purchases until the palmistry photo-analysis flow exists end-to-end.
6. Add and test pre-expiry notifications, refund/support workflow, and payment recovery.
7. Test invoices and successful payments in a private Telegram test environment before production.

## Important
The trial and purchase records are implemented, but existing bot features are not globally paywalled by this branch. Access checks must be added explicitly to each feature so the release does not accidentally lock out users or charge for an unfinished feature.
