#!/usr/bin/env python3
"""
Kinesis event producer for load testing the real-time data pipeline.
Generates realistic e-commerce events at configurable rate.
"""
import argparse
import boto3
import json
import random
import time
import uuid
from datetime import datetime, timezone

kinesis = boto3.client("kinesis", region_name="us-east-1")

EVENT_TYPES = ["page_view", "product_view", "add_to_cart", "purchase", "search", "wishlist_add"]
CATEGORIES  = ["electronics", "clothing", "home", "sports", "beauty", "books"]
DEVICES     = ["mobile", "desktop", "tablet"]


def generate_event() -> dict:
    user_id = f"USR-{random.randint(100000, 999999)}"
    return {
        "event_id":       str(uuid.uuid4()),
        "event_type":     random.choice(EVENT_TYPES),
        "user_id":        user_id,
        "session_id":     f"SES-{random.randint(10000, 99999)}",
        "product_id":     f"PROD-{random.randint(1000, 9999)}",
        "category":       random.choice(CATEGORIES),
        "device":         random.choice(DEVICES),
        "price":          round(random.uniform(9.99, 499.99), 2),
        "quantity":       random.randint(1, 5),
        "event_timestamp": datetime.now(timezone.utc).isoformat(),
        "metadata": {
            "ip_country": random.choice(["US", "CA", "GB", "AU", "DE"]),
            "utm_source": random.choice(["google", "email", "direct", "facebook"]),
        }
    }


def send_batch(events: list[dict], stream_name: str) -> dict:
    records = [
        {
            "Data": json.dumps(event).encode(),
            "PartitionKey": event["user_id"]
        }
        for event in events
    ]
    return kinesis.put_records(Records=records, StreamName=stream_name)


def main():
    parser = argparse.ArgumentParser(description="Kinesis event producer")
    parser.add_argument("--stream", default="ecommerce-events")
    parser.add_argument("--count", type=int, default=10000)
    parser.add_argument("--rate", type=int, default=500, help="Events per second")
    parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()

    sent = 0
    failed = 0
    batch_interval = args.batch_size / args.rate

    print(f"Sending {args.count} events to {args.stream} at ~{args.rate} events/sec")
    start = time.time()

    while sent < args.count:
        batch_count = min(args.batch_size, args.count - sent)
        events = [generate_event() for _ in range(batch_count)]

        try:
            response = send_batch(events, args.stream)
            batch_failed = response.get("FailedRecordCount", 0)
            sent += batch_count - batch_failed
            failed += batch_failed

            elapsed = time.time() - start
            rate = sent / elapsed if elapsed > 0 else 0
            print(f"\rSent: {sent}/{args.count} | Failed: {failed} | Rate: {rate:.0f}/s", end="")
        except Exception as e:
            print(f"\nError: {e}")
            time.sleep(1)

        time.sleep(batch_interval)

    elapsed = time.time() - start
    print(f"\n\nDone! Sent {sent} events in {elapsed:.1f}s ({sent/elapsed:.0f}/s)")
    if failed:
        print(f"WARNING: {failed} events failed to send")


if __name__ == "__main__":
    main()
