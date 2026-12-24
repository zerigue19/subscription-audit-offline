# Subscription Audit Offline

**Find what your subscriptions really cost — on your own computer, with no
account, no bank login, and nothing uploaded.**

By **Zeraig Amine**. Python 3.9+ standard library only, zero dependencies.
Your data lives in one local SQLite file that you choose and can delete.

## Why

Budget apps want your bank credentials or a monthly fee of their own.
This tool does the one job most people actually need — an honest audit of
recurring charges — and keeps every number on your disk:

- **Normalized cost**: weekly, monthly, quarterly, semiannual, yearly and
  custom cycles converted to a true per-month and per-year figure
  (a "small" 12/week app is 52.00/month, 624/year).
- **Currencies are never mixed.** Totals are grouped per currency; no
  exchange rate is ever invented.
- **Renewals due** in the next N days, and **free trials** about to convert.
- **Possibly unused** subscriptions (no use recorded for 60+ days) with the
  exact yearly saving if you cancel them.
- **Cash-flow forecast** by calendar month using real renewal dates, so a
  yearly plan lands in its actual renewal month instead of being smoothed.
- Exact money math in integer cents; calendar-correct month arithmetic
  (Jan 31 → Feb 28 → Mar 31, no drift).

## Quick start

```bash
python subscription_audit.py --db mine.db import examples/subscriptions.csv
python subscription_audit.py --db mine.db report
```

Real output from the bundled example (reference date 2026-12-24):

```text
Imported 7 subscription(s).
Subscription audit - 2026-12-24
By Zeraig Amine - offline, nothing was uploaded.

Normalized cost (active only, currencies kept separate):
  EUR: 20.00 EUR/month, 240.00 EUR/year (1 active)
  USD: 97.45 USD/month, 1,169.40 USD/year (6 active)

Renewals due in the next 30 days:
  2026-12-28  News site                4.99 USD (monthly)
  2026-12-29  Gym app                  12.00 USD (weekly)
  2027-01-02  Video streaming          15.49 USD (monthly)
  2027-01-05  Design tool              20.00 EUR (monthly)
  2027-01-15  Music streaming          9.99 USD (monthly)

Free trials ending in the next 30 days:
  2026-12-30  News site converts to 4.99 USD/monthly

Possibly unused (no use recorded for 60+ days):
  Video streaming          185.88 USD/year  last used: 2026-08-14
  News site                59.88 USD/year  last used: never recorded
  Old VPN                  59.88 USD/year  last used: 2026-04-02
  Cancelling all of them saves 305.64 USD/year.
```

## Commands

```bash
# Add one subscription (anchor = a known renewal/start date)
python subscription_audit.py --db mine.db add "Music" 9.99 --cycle monthly \
    --anchor 2026-01-15 --category music --last-used 2026-12-20

python subscription_audit.py --db mine.db list
python subscription_audit.py --db mine.db report --due-days 45 --unused-days 90
python subscription_audit.py --db mine.db due --days 14
python subscription_audit.py --db mine.db forecast --months 12
python subscription_audit.py --db mine.db used "Music"
python subscription_audit.py --db mine.db set-status "Old VPN" cancelled
python subscription_audit.py --db mine.db remove "Old VPN"
python subscription_audit.py --db mine.db export html audit.html
python subscription_audit.py --db mine.db export csv backup.csv
python subscription_audit.py --db mine.db export json audit.json
```

Use `--today YYYY-MM-DD` before the command to audit as of another date.
Exports refuse to overwrite an existing file unless you pass `--force`.

## CSV format

Header row required; only `name`, `amount` and `anchor_date` are mandatory:

```csv
name,amount,currency,cycle,cycle_days,anchor_date,category,trial_end,last_used,status,auto_renew,notes
Music streaming,9.99,USD,monthly,,2026-01-15,music,,2026-12-20,active,yes,Used daily
Cloud storage,119.88,USD,yearly,,2026-03-10,storage,,2026-12-01,active,yes,Family photos
```

Cycles: `weekly`, `monthly`, `quarterly`, `semiannual`, `yearly`, or
`custom` with `cycle_days` (e.g. every 45 days). Import is all-or-nothing:
one bad row imports nothing and reports its line number.

## Privacy and safety

- No network code at all; no account, no telemetry, no bank connection.
- Amounts are stored as integer cents in your local SQLite file.
- HTML export escapes all user text.
- The tool never cancels anything for you and never contacts a provider;
  it only reports, so you decide.

## Limits

- One amount per subscription: price changes mean editing the entry
  (remove + add, or re-import into a fresh database).
- No currency conversion, by design — mixed-currency totals would need a
  rate source this offline tool refuses to invent.
- "Unused" is only as good as the `last_used` dates you record.

## Tests

```bash
python -m unittest discover -s tests
```

26 tests: money parsing, month-end clamping without drift, renewal rolling,
normalization, currency separation, due/trial/unused logic, real-date
forecast, all-or-nothing CSV import, escaped HTML export, no-overwrite.

## License

MIT — see [LICENSE](LICENSE). Developer: **Zeraig Amine**.
