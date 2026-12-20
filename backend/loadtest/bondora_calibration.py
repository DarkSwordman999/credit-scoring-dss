"""Fit rating-based annual PD on 2022 Bondora loans and evaluate on 2024 loans."""
import argparse
import json
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from openpyxl import load_workbook

from calibration_check import summarize


def benchmark(path):
    seen = Counter()
    skipped = Counter()
    train = defaultdict(Counter)
    test = defaultdict(Counter)
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = book["Loan Dataset"].values
        columns = next(rows)
        issued = columns.index("loan_issued_at")
        rating = columns.index("customer_risk_rating")
        target = columns.index("has_default_within_12_months")
        for row in rows:
            issued_at = row[issued]
            year = issued_at.year if isinstance(issued_at, datetime) else int(str(issued_at)[:4])
            if year not in (2022, 2024):
                continue
            seen[year] += 1
            value = row[target]
            if value is None or value == "":
                skipped[year] += 1
                continue
            if value not in (0, 1):
                raise ValueError(f"Unexpected annual target type in {year}: {type(value).__name__}")
            grade = str(row[rating] or "").strip().upper() or "(missing)"
            cohort = train if year == 2022 else test
            cohort[grade][int(value)] += 1
    finally:
        book.close()
    train_total = seen[2022] - skipped[2022]
    if not train_total:
        raise ValueError("No matured training loans")
    base_pd = sum(group[1] for group in train.values()) / train_total
    predictions = []
    ratings = []
    for grade, group in sorted(test.items()):
        history = train.get(grade)
        pd = (history[1] + 1) / (history.total() + 2) if history else base_pd
        predictions.extend((pd, y) for y in (0, 1) for _ in range(group[y]))
        ratings.append({"rating": grade, "train": history.total() if history else 0,
                        "test": group.total(), "pd": pd, "observed": group[1] / group.total()})
    return {"source_rows": dict(seen), "missing_outcome": dict(skipped),
            "train_default_rate": base_pd, "rating_model": summarize(predictions),
            "constant_pd": summarize([(base_pd, y) for _, y in predictions]),
            "ratings": ratings}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("workbook", type=Path)
    print(json.dumps(benchmark(parser.parse_args().workbook), indent=2))
