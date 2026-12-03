# Wealth

Keep track of what you own and owe: bank accounts, your securities account, pension fund,
pillar 3a, crypto, your house, and your mortgage. Wealth shows what your investments are worth,
what they cost, and your net worth, month by month. Nobody else sees your records,
administrators included, unless you share them.

## First steps

1. **My currency** (optional): totals and net worth are shown in it. It starts as the
   installation's main currency. Set it before your first account; it can't change afterwards.
2. **Accounts** → New: a name (like "Saxo"), the kind and its currency.
3. **Instruments**: what you buy. Make one per listing, in the currency you buy it in: VWRL on
   SIX in CHF is not the same as VWRL in London. Others may have made it already; instruments
   are shared. You can delete one you added once nobody holds or trades it; its prices go
   with it.
4. **Transactions** → New transaction: the account, the kind (buy, sell, dividend …), the date,
   the instrument, the quantity and the amount (or the price), and the fee.

## Sharing an account

Open the account and add a share in its **Shares** list: a person, or one of your sharing
groups (My work → **My sharing groups**, for example "Family" or "Tax adviser"). They see the
account with its transactions, positions and valuations, for reading. A debt shares its
valuations the same way. Only you change your records, and your figures and charts count only
your own accounts, not ones shared with you.

## Crypto on Kraken

Wealth can keep a Kraken account for you from Kraken's own ledger:

1. On Kraken, make an API key that may only **Query funds** and **Query ledger entries**
   (nothing that trades or withdraws).
2. Under **Connections**, add a connection of the type **Kraken account (read only)** with the
   key and its secret.
3. On your crypto account, choose that connection as **Kraken connection**.

Every hour, the new entries are entered: buys and sales with their fee, deposits and
withdrawals, coins sent in or out, and staking rewards at that day's price. The first time it
reads everything since the account was opened; a long history takes a few hours. The cash on
Kraken becomes the account's valuation. **Kraken says** on the account tells you what was
entered, and where the coins held differ from Kraken's balance.

## History from Parqet

To bring in an account's past transactions once:

1. In Parqet, export the account's activities as CSV.
2. **Imports from Parqet** → New: choose the account and paste the file's whole content.
3. **Check**: the result lists what would be added, what's skipped (imported before, or
   already entered by hand on that day with the same quantity and amount) and what's refused,
   with the reason. Nothing is entered yet.
4. **Import** enters what would be added. Each row comes in once, even if you import the same
   file again.

## Retirement plans

**Retirement plans** → New: the year it starts and the balance then, what you pay in a year
and the return you expect, a target and its year, and from when you're paid out how much.
Optionally an inflation rate: future years are then also shown in today's money.

The plan lists a row per year. Each year the contribution goes in at its start, then the
return is added. Open a year to give it its own contribution (negative: taken out) or return.

Name the plan's accounts (pension fund, pillar 3a, securities) and each year's actual balance
is what they were worth at its end; the next year starts from it. Without accounts, enter the
actual balance on the year by hand. The plan shows this year's balance, what's projected at the
target year, and what's short of the target. The dashboard's **Retirement plan** chart shows
your first plan, projected against actual.

## Monthly savings

Open last month's buy and press **Repeat**: give the date and, if they changed, the amount and
the quantity. The rest (account, instrument, fee) stays the same.

## Positions

What an account holds of an instrument. Wealth works it out from the transactions, at
**average cost**: each buy blends into the average price, a sale keeps it and shows the
**realised gain**. **Invested** is what you still hold cost; **Gain** is what it's worth now
less that. Dividends and interest are counted apart.

## Other currencies

Amounts stay in their own currency. Each is also shown in your currency, with the exchange
rate of its day (from the installation's exchange rates), or the rate you type in. An ETF you
buy in CHF needs no rate at all.

## Prices

Without prices, your holdings have no value. Enter prices by hand under **Prices**, or let an
administrator set up the price feeds once for the installation (Connections → New):

- **Yahoo prices**: for shares and ETFs. On the instrument choose **Yahoo** and the symbol,
  like `VWRL.SW` for VWRL on SIX in CHF.
- **Kraken prices**: for crypto. On the instrument choose **Kraken** and the pair, like
  `XBTCHF` for bitcoin in CHF.

Prices are read on weekday evenings; the first time, their history too. Only the symbol is sent.
A feed that prices a symbol in another currency than the instrument's is refused, and the
instrument says why: choose the listing in your currency.

## Values without prices

Your bank account, pension fund, house or car have no price. Give them a **Valuation**: a value
on a day, from a statement or your own estimate. The newest one counts. A securities account
can have one too, for the cash it holds.

To see what such an account gained, enter what you paid in as **Deposits** (and what you took
out as **Withdrawals**), for example your yearly pillar 3a contributions. The account then shows
**Paid in**, **Gain** and **Gain (%)**. You don't need to enter the funds it's invested in.

Every account shows what went in, **Invested** (its holdings at cost, and what you paid in),
and its **Gain** (its value less that). On the dashboard, **Holdings**, **Invested** and
**Gain** add up the open accounts something went into, a pillar 3a with deposits included;
**Show all** opens those accounts, and the list's totals are the figures. **Net worth**'s Show
all opens the accounts that count in it (less your debts, which are listed under Debts).

## Debts

**Debts** → New: a mortgage or a loan, with its rate and what you pay off a year. What you still
owe is its newest valuation.

## Net worth

What the accounts that count are worth (**Counts in net worth**), less what you owe. The
dashboard shows it now; **Net worth by month** keeps it for each month, brought up to date
every night.

The months before you started are worked out once, back to your first transaction or
valuation: what you held then at that month's price, and the newest valuations then. A holding
with no price or exchange rate for a month is left out of it. A month that's written stays as
it is. When you enter old transactions or valuations later, delete the months they change under
**Net worth by month**: the next night works them out again.
