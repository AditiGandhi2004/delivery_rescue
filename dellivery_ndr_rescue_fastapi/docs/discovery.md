# Discovery Note — Dellivery NDR Rescue

- **Problem:** High COD RTO rates caused by delayed or uncoordinated NDR follow-ups.
- **Users:** D2C brand ops teams, Gurugram Ops Desk agents, and COD buyers.
- **Metrics:** Contacted, Resolved, Rescued %, Median/Avg Resolve Time, LLM Cost/Rescue (INR), Est. RTO Saved (₹175 baseline).
- **Scope:** Multilingual WhatsApp-style recovery (`en`, `hinglish`, `hi`, `ta`), confirm-before-write TMS sync, strict `STOP`, PII masking, `/ops` console.
- **Non-Scope:** Unauthorized refunds/discounts, live telephony billing, multi-tenant SSO.
- **Risks:** Rate limits (`429`), intermittent `500`s, lost write acks, Sunday scheduling, false-positive `STOP` matches.
