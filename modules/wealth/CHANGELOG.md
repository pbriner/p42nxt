# Changelog

## 0.1.7

- **Sharing an account shares what belongs to it**: whoever you share an account with (a person
  or one of your sharing groups) also sees its transactions, positions and valuations; a debt's
  valuations come with the debt. Needs core 0.58.
- Shared wealth records are for reading: only their owner changes them.
- Your figures, charts and their **Show all** lists count only your own records, never accounts
  shared with you.

## 0.1.6

- **Show all** on Net worth, Holdings, Invested and Gain opens the accounts the figure adds up,
  and the list's totals match it (it opened your holdings, without a pillar 3a or other
  accounts).
- **Accounts** show what went in (**Invested**: holdings at cost and what was paid in) and their
  gain, for every account, not only those kept by statements.

## 0.1.5

- **Dashboard**: an account kept by statements with deposits, like a pillar 3a, counts in
  Holdings, Invested, Gain and their charts over time, not only in net worth.
- **Clean-up**: a position goes when its last transaction is deleted (and comes back when the
  transaction is restored); positions already left empty are removed on the update. You can
  delete an instrument you added once nobody holds or trades it, with its prices.

## 0.1.4

- **Paid in and gain** for accounts kept by valuations, like a pillar 3a or a pension fund:
  enter your contributions as deposits, and the account shows what you paid in, its gain and
  its gain in percent. The account list shows paid in and gain (%).
- **Net worth by month**: you can delete a month; the next night works it out again from your
  records, for example after entering old valuations.

## 0.1.3

- **Fixed**: the earlier months worked out by 0.1.2 kept many decimals in their split by
  account kind. Snapshots now keep cents, and the months already recorded are rounded on the
  update.

## 0.1.2

- **Net worth by month** starts at your first transaction or valuation: the months before the
  first snapshot are worked out once from your records (holdings at that month's prices, the
  newest valuations then). A holding without a price or exchange rate that month is left out.

## 0.1.1

- **Fixed**: administrators couldn't make accounts, debts or transactions when their group
  also held Wealth bookkeeping; they were taken for the module's own jobs.
- **German**: the dashboard is called Übersicht in the menu, as in Budget and Finance.

## 0.1.0

- **Wealth**: accounts of every kind (bank, securities, pension fund, pillar 3a, crypto, real
  estate, vehicles), debts, instruments, transactions and positions at weighted average cost,
  with realised gains, dividends and interest. Amounts keep their currency and are also shown in
  yours, with the rate of their day.
- **Valuations** for what has no price (a bank balance, the pension fund, the house, what a debt
  still owes); the newest counts.
- **Prices** by hand, or read on weekday evenings from Yahoo (shares and ETFs) and Kraken
  (crypto) once an administrator sets up their connections; a price in another currency than
  the instrument's is refused, with the reason.
- **Net worth** now and month by month, and a dashboard: holdings, invested, gain, income,
  assets by kind, and how they went over time.
- **Repeat** on a transaction enters the monthly savings buy again.
- Everything is personal: only its owner sees it, administrators included.
