# SoulCode Freemium Billing

## Approved product decision
- Trial: 3 days, started on the user's first /start; it cannot be reset.
- Monetization: monthly/yearly subscriptions plus one-off analysis credits.
- No automatic recurring charge is implemented. A subscription purchase grants a fixed access period; renewal requires a new purchase.
- Telegram Stars (XTR) is the intended in-bot payment rail, reusing the existing Stars invoice integration.

## Entitlement model
Billing fields are stored in storage.users[user_id]:
- trial_started_at, trial_expires_at, trial_status
- subscription_status, subscription_product, subscription_expires_at
- analysis_credits: map of analysis key to remaining purchased runs.

billing.py is storage-agnostic and provides trial, subscription, access-check, and credit helpers.

## Price configuration
Prices must be set in Telegram Stars before invoices can be offered. No price is silently assumed:
- SOULCODE_PREMIUM_MONTHLY_STARS
- SOULCODE_PREMIUM_YEARLY_STARS
- SOULCODE_PALMISTRY_STARS
- SOULCODE_NUMEROLOGY_REPORT_STARS
- SOULCODE_NATAL_REPORT_STARS

Unset or zero prices mean the product is not purchasable yet.

## Rollout sequence
1. Deploy entitlement helpers and start-trial initialization.
2. Agree final prices and which existing analyses remain permanently free.
3. Add the subscription / one-off product catalogue and generic Stars invoice creation.
4. Route confirmed payments by product: subscription grants time; one-off purchase grants one analysis credit.
5. Enforce entitlement checks at each paid feature entry point; consume one-off credits only after successful report generation.
6. Add pre-expiry reminders and /paysupport /terms updates.
7. Test payment success, duplicate payment update, wrong user, wrong amount, expired invoice, refund/support handling.

## Important
The 3-day trial and billing state do not automatically paywall existing features. Each feature must explicitly call access_status. This prevents accidental lockout while the free-feature policy is being finalized.
