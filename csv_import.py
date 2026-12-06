"""
Splitwise CSV -> YNAB import.

The Splitwise API now requires an active Splitwise Pro subscription, but the
web app still lets you export any group or friend as a spreadsheet (gear icon
-> "Export as spreadsheet"). This script reads one or more of those exported
CSVs and syncs the rows that affect your balance into YNAB, the same account
main.py used to sync to via the live API.

Splitwise has no single "export everything" button, so if your expenses are
spread across multiple groups and friends, export each one separately and
pass all the files in.

Usage:
    python csv_import.py group1.csv group2.csv friend.csv
"""

import csv
import sys
import hashlib
import argparse
import re
from decimal import Decimal, InvalidOperation
from typing import Dict, List

from config import Config
from api import YNABAPI, APIError

NON_PERSON_COLUMNS = {'Date', 'Description', 'Category', 'Cost', 'Currency'}


def _clean_decimal(raw: str) -> Decimal:
    cleaned = re.sub(r"[^\d\-.]", "", raw)
    return Decimal(cleaned)


def _import_id(date: str, description: str, category: str, amount: str) -> str:
    base = f"{date}_{description}_{category}_{amount}"
    return hashlib.md5(base.encode()).hexdigest()[:32]


def parse_csv(path: str, name_column: str, logger) -> List[Dict]:
    """Parse one Splitwise CSV export into YNAB-ready transaction dicts."""
    transactions = []
    skipped_zero = 0

    with open(path, newline='', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []

        if name_column not in fieldnames:
            people = [c for c in fieldnames if c not in NON_PERSON_COLUMNS]
            raise ValueError(
                f"Column '{name_column}' not found in {path}. "
                f"Available people columns: {', '.join(people) or '(none found)'}"
            )

        for row in reader:
            date = (row.get('Date') or '').strip()
            description = (row.get('Description') or '').strip()

            if not date or not description or description == 'Total balance':
                continue

            raw_amount = (row.get(name_column) or '').strip()
            if not raw_amount:
                continue

            try:
                amount = _clean_decimal(raw_amount)
            except InvalidOperation:
                logger.debug(f"Skipping unparseable amount '{raw_amount}' in {path}")
                continue

            if amount == 0:
                skipped_zero += 1
                continue

            category = (row.get('Category') or '').strip()
            currency = (row.get('Currency') or '').strip()
            memo = f"{description} ({category})" if category else description
            if currency:
                memo = f"{memo} [{currency}]"

            transactions.append({
                "import_id": _import_id(date, description, category, raw_amount),
                "date": date,
                "amount": int(amount * 1000),
                "memo": memo[:200],
                "cleared": "cleared",
            })

    if skipped_zero:
        logger.debug(f"{path}: {skipped_zero} row(s) with no effect on you, skipped")

    return transactions


def main():
    parser = argparse.ArgumentParser(description='Import Splitwise CSV exports into YNAB')
    parser.add_argument('csv_files', nargs='+', help='Paths to exported Splitwise CSV files (one per group/friend)')
    parser.add_argument('--name', help="Your exact column header in the CSV (overrides SW_CSV_NAME env var)")
    args = parser.parse_args()

    logger = Config.setup_logging()

    name_column = args.name or Config.SW_CSV_NAME
    if not name_column:
        logger.error(
            "Set SW_CSV_NAME in .env (or pass --name) to your exact column header "
            "in the Splitwise CSV, e.g. SW_CSV_NAME=\"Abhinav Dhakal\""
        )
        sys.exit(1)

    if not Config.YNAB_TOKEN:
        logger.error("Missing required environment variable: YNAB_TOKEN")
        sys.exit(1)

    all_transactions = []
    for path in args.csv_files:
        try:
            txs = parse_csv(path, name_column, logger)
        except ValueError as e:
            logger.error(str(e))
            sys.exit(1)
        logger.info(f"{path}: {len(txs)} expense row(s) affecting you")
        all_transactions.extend(txs)

    # De-dupe in case the same expense shows up in more than one export
    by_import_id = {tx['import_id']: tx for tx in all_transactions}
    all_transactions = list(by_import_id.values())

    ynab = YNABAPI(Config.YNAB_TOKEN)
    try:
        budget_id = ynab.get_budget_id(Config.YNAB_BUDGET)
        account_id = ynab.get_account_id(budget_id, Config.YNAB_SW_ACCOUNT)
        category_id = ynab.get_category_id(budget_id, Config.YNAB_SW_CATEGORY)
        existing = ynab.get_all_account_transactions(budget_id, account_id)
    except APIError as e:
        logger.error(f"Failed to connect to YNAB: {e}")
        sys.exit(1)

    existing_import_ids = {tx['import_id'] for tx in existing if tx.get('import_id')}

    new_transactions = []
    for tx in all_transactions:
        if not Config.ALLOW_DUPLICATES and tx['import_id'] in existing_import_ids:
            continue
        tx['account_id'] = account_id
        if tx['amount'] < 0:
            tx['category_id'] = category_id
        new_transactions.append(tx)

    total_dupes = len(all_transactions) - len(new_transactions)
    logger.info(
        f"{len(all_transactions)} unique row(s) across all files"
        + (f", {total_dupes} already in YNAB" if total_dupes else "")
    )

    if not new_transactions:
        logger.info("Nothing new to import")
        return

    result = ynab.create_transactions(budget_id, new_transactions)
    if result["created"]:
        logger.info(f"Created {result['created']} transaction(s) in YNAB")
    if result["duplicates"]:
        logger.info(f"YNAB rejected {len(result['duplicates'])} as duplicate (safety net catch)")


if __name__ == '__main__':
    main()
