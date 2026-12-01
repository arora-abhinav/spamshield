#Seeds the semantic cache with known spam messages, classified by the current model (MODEL_VERSION, default v1).
#
#  REDIS_URL=redis://... python seed_semantic_cache.py --csv "../ml/Data Sets /final_balanced.csv" --limit 500
#
#Only messages the classifier ALSO labels spam are cached: caching a known-spam message under a wrong "ham"
#answer would make the cache repeat the model's mistake for every near-duplicate.
import argparse
import csv
import random

import classifier_model
import semantic_cache


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", default="../ml/Data Sets /final_balanced.csv")
    parser.add_argument("--label-column", default="Class")
    parser.add_argument("--text-column", default="Text")
    parser.add_argument("--limit", type=int, default=500, help="number of spam messages to sample")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    with open(args.csv, encoding="utf-8", errors="ignore", newline="") as f:
        spam = [row[args.text_column].strip() for row in csv.DictReader(f)
                if row.get(args.label_column, "").strip().lower() == "spam" and row.get(args.text_column, "").strip()]
    #Dedupe on the cache key so near-identical rows don't overwrite each other
    unique = list({semantic_cache.message_key(m): m for m in spam}.values())
    sample = random.Random(args.seed).sample(unique, min(args.limit, len(unique)))

    agreed, disagreed = [], 0
    for message in sample:
        result = classifier_model.predict_one(message)
        if result["Classification"] == "spam":
            agreed.append((message, result["Classification"], result["Confidence"]))
        else:
            disagreed += 1

    written = semantic_cache.add_entries([m for m, _, _ in agreed], [c for _, c, _ in agreed],
                                         [p for _, _, p in agreed], source="seed:known_spam")
    print(f"known spam in file: {len(spam)} ({len(unique)} unique), sampled: {len(sample)}")
    print(f"classifier agreed (cached): {written}, classifier said ham (skipped): {disagreed}")
    print(f"model version: {classifier_model.MODEL_VERSION}, index: {semantic_cache.INDEX_NAME}")


if __name__ == "__main__":
    main()
