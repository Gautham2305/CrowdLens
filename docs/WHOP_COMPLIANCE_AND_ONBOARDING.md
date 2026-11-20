# Whop Commercial Billing, India Merchant Eligibility & AUP Checklist

## 1. Why Whop Is CrowdLens's Primary & Sole Initial Payment Provider
- **Stripe India** remains strictly invite-only for new cross-border Indian SaaS merchants without an overseas entity.
- **Lemon Squeezy** closed new sign-ups in Nov 2026 ahead of its March 2027 shutdown.
- **Whop** natively onboards Indian creators/developers, supports global cards + localized payment methods across 195 countries, offers a genuine Sandbox (`https://sandbox-api.whop.com/api/v1`), Standard Webhooks (`ws_...`), native subscriptions + one-time credit packs, and marketplace distribution.

## 2. Verified Fees & Pricing Calibration
- Standard domestic card processing: **2.7% + $0.30**
- International card surcharge: **+1.5%**
- Currency conversion fee: **~0.5%**
- Whop Marketplace / app commission (if using Whop automation/discovery): **+3%**
- Configurable plans in `BILLING_PLANS_JSON` (e.g., Builder `$49`, Pro Team `$149`, Agency & Scale `$349`, 100 Credit Pack `$29`) leave **~60–78% gross margin** even when factoring international + marketplace fees and ~`$0.104`/credit variable AI+compute COGS.

## 3. Merchant Eligibility, Tax & India Payout Requirements
1. **KYC/Identity Verification:** Complete individual or corporate KYC inside Whop Dashboard and connect an Indian bank account supporting cross-border payouts / wire / supported payout rails (or multi-currency settlement). Allow up to ~5 business days per payout cycle.
2. **Tax Responsibilities:** Note that Whop's automated tax remittance covers select regions (US/EU/UK toggles); outside automated jurisdictions and for Indian GST/FEMA export accounting (FIRC/FIRA), consult your Chartered Accountant.
3. **Acceptable Use Policy (AUP) — CRITICAL NOTE FOR LOAD & SECURITY TESTING:**
   - Whop's AUP strictly prohibits unauthorized penetration testing, exploit tools, malware, or DDoS tools.
   - **How CrowdLens remains compliant:** Position and market CrowdLens accurately as an **Automated QA, Usability, Accessibility & Authorized Load-Verification Platform**—never as a hacking/pentest/DDoS tool. All load testing is cryptographically gated behind Domain Ownership Verification + Sandbox Attestation + Signed Load Authorization + Traffic Caps + Emergency Kill Switch. When submitting Whop merchant/marketplace review, link directly to `/legal/terms`, `/legal/aup`, and the Domain Verification & Sandbox Guard documentation.

## 4. Sandbox vs Live Cutover Checklist
1. Create a Whop Sandbox account (`sandbox.whop.com`), create products & plans matching `builder`, `pro_team`, `agency_scale`, `credit_pack_100`, `credit_pack_500`.
2. Copy Sandbox API key (`WHOP_API_KEY`), Company ID (`WHOP_COMPANY_ID`), App ID (`WHOP_APP_ID`), OAuth client credentials, and Webhook Secret (`ws_...`) into `.env` with `WHOP_ENV=sandbox`.
3. Register webhook URL `https://<your-domain-or-tunnel>/api/webhooks/whop`.
4. **Before switching `WHOP_ENV=production`**: complete Whop live KYC, configure live webhook endpoint, verify `/legal/terms`, `/legal/privacy`, and `/legal/refunds` are publicly accessible, and obtain explicit founder authorization.
