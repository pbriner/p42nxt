# Wealth (`wealth`)

Version: 0.3.0 · Last updated: 2026-12-03

## Purpose

What a person owns and owes: accounts of every kind, debts, the investments in them (positions
at weighted average cost, from transactions), values for what has no price, prices read daily,
and net worth with a snapshot per month. Everything is personal; an account can be shared
for reading, with its transactions, positions and valuations.

## Depends on

| Module | Versions | What for |
|---|---|---|
| `sys` | `>=0.59,<1` | Always; personal tables, money and currencies, exchange rates, connections, jobs, widgets |

Core dependency: no

## Tables

| Table | What a record is | Main fields | Notes |
|---|---|---|---|
| `wealth.profile` | A person's wealth settings | currency | Personal; one per person; without one, the main currency (`sys.main_currency`) |
| `wealth.account` | Where wealth is kept | name, kind (bank, securities, pension fund, pillar 3a, crypto, real estate, vehicle, other), bank or provider, currency, opened, closed, counts in net worth; holdings (roll-up of its positions), other value (newest valuation), value; holdings at cost (roll-up of its positions), deposits, withdrawals (roll-ups of its transactions), paid in, invested (paid in where deposits are kept, else holdings at cost), gain, gain %; Kraken connection, read until, last read, Kraken says | Personal; gain stays empty when nothing went in |
| `wealth.liability` | A debt | name, kind (mortgage, loan, other), lender, currency, rate, fixed until, paid off a year, secured by (an account); owed (newest valuation) | Personal |
| `wealth.instrument` | A listing that's bought and sold | name, kind, ISIN, ticker, exchange, priced in, price source (none, Yahoo, Kraken), symbol; last price, price problem | Shared: everyone with the role reads and adds; whoever added it (or an administrator) changes and deletes it, once nobody holds or trades it; its prices go with it |
| `wealth.price` | A closing price | instrument, date, price, currency, origin (by hand, Yahoo, Kraken) | One per instrument and day; in the instrument's currency only |
| `wealth.transaction` | A movement on an account | account, kind (buy, sell, dividend, interest, reward, deposit, withdrawal, fee, tax, transfer in, transfer out), date, instrument, quantity, price, amount, fee, tax, currency, rate; in my currency; position | Personal; quantity times price gives the amount (or the price); the rate of the day unless given |
| `wealth.position` | What an account holds of an instrument | quantity, average cost, invested, realised gain, income, last price, value, gain, gain % | Personal; made by the first transaction, deleted with the last one (and restored with it); every save works it out from its transactions and the newest price |
| `wealth.valuation` | A value on a day | account or debt, date, value, currency, origin (by hand, statement) | Personal; the newest counts |
| `wealth.import` | A Parqet export for one account | account, CSV, state (new, checked, imported), added, skipped, refused, result | Personal; checked, then imported once; rows imported before or entered by hand are skipped |
| `wealth.retirement_plan` | A retirement plan | name, currency, from year, balance at the start, paid in a year, return a year, target and target year, paid out from and a year, years shown after the target, inflation, pension fund, pillar 3a and securities account; balance this year, projected at the target year, short of the target | Personal |
| `wealth.retirement_year` | A year of a plan | plan, year; its own paid in, return, actual balance by hand, note; worked out: start of year, paid in, return, projected, actual, in today's money, paying out | Personal; belongs to its plan; made and worked out from the plan |
| `wealth.snapshot` | Net worth at a month's end | month, currency, assets, debts, net worth, by account kind | Personal; written by the daily job; a month once written isn't changed, but its owner may delete it and the next run works it out again |

## Roles and access

| Role | Can | Record conditions / personal data |
|---|---|---|
| `wealth.user` (Wealth) | Keep their own accounts, debts, transactions and valuations; add instruments and prices, and delete the instruments they added; read their positions and snapshots, and delete their snapshots | Everything but instruments and prices is personal: only the owner sees it, administrators included. Shared accounts and debts bring their transactions, positions and valuations, for reading only; figures and charts count only one's own |
| `wealth.keeper` (Wealth bookkeeping) | Write prices, positions and snapshots; enter what Kraken's ledger says (instruments, transactions, valuations) | Only the module's service account (its jobs) |

## Views, navigation and dashboards

Finance → Wealth: Dashboard (`/dashboard/wealth`), Accounts, Transactions, Positions, Debts,
Valuations, Instruments, Prices, Net worth by month, My currency, Retirement plans, Imports from Parqet, New transaction. A plan's form lists its years. Account forms
list their positions, transactions and valuations; a position its transactions.

Dashboard widgets: net worth, holdings, invested, gain / loss, income (figures); assets by kind
(donut); holdings, invested and gain over time (each month's end); net worth by month; holdings
(list); retirement plan (projected and actual per year, the first plan).

**Repeat** on a transaction enters it again on another day, with that day's amount and quantity.
**Check** and **Import** on an import from Parqet: a dry run listing what would be added,
skipped and refused, then the import.

## Workflows, approvals and jobs

| Job | Schedule | What it does |
|---|---|---|
| `wealth.prices` (Read prices) | Weekday evenings, 21:30 | For each instrument with a price source: the closes since the last read (ten years of history the first time), the instrument's last price, and its positions saved again |
| `wealth.kraken` (Read Kraken ledgers) | Hourly, at :40 | For each open account with a Kraken connection: the ledger entries since the last one read (at most 1,000 a run), entered once each; the cash on Kraken as a valuation; the coins compared with Kraken's balances |
| `wealth.retirement` (Work out retirement plans) | Daily, 23:30 | Every plan's years again, with its accounts' values at each year's end |
| `wealth.snapshot` (Record net worth) | Daily, 23:15 | This month's snapshot for everyone with accounts or debts, made or brought up to date; months before with none are worked out once from the records (holdings at that month's prices, the newest valuations), back to the first transaction or valuation |

## API

Routes for the dashboard: `GET /api/v1/wealth/widget/<name>` (`net_worth`, `holdings_value`,
`invested`, `gain`, `income`, `by_kind`, `value_over_time`, `invested_over_time`,
`gain_over_time`, `retirement`), read as the caller.

## Outside systems

Two shared connection types, set up once by an administrator; without them nothing reaches
outside and prices are entered by hand. Only symbols are sent.

| Type | Host | Reads |
|---|---|---|
| `wealth.yahoo` (Yahoo prices) | `query1.finance.yahoo.com`, `query2.finance.yahoo.com` | Daily closes and their currency (`/v8/finance/chart/<symbol>`) |
| `wealth.kraken_prices` (Kraken prices) | `api.kraken.com` | Daily closes of a pair (`/0/public/OHLC`, the last 720 days) |

And one personal type, each person's own:

| Type | Host | Reads |
|---|---|---|
| `wealth.kraken` (Kraken account, read only) | `api.kraken.com` | The ledger, balances and asset names (`/0/private/Ledgers`, `/0/private/Balance`, `/0/public/Assets`); a key with only "Query funds" and "Query ledger entries" |
