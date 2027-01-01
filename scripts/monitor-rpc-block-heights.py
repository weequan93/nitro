#!/usr/bin/env python3
"""Poll EVM JSON-RPC endpoints and append their block-height differences to CSV."""

import argparse
import csv
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


FIELDS = (
    "sample",
    "timestamp_utc",
    "endpoint",
    "block_height",
    "reference_endpoint",
    "reference_height",
    "lag_blocks",
    "latency_ms",
    "error",
)


@dataclass(frozen=True)
class Endpoint:
    name: str
    url: str


@dataclass(frozen=True)
class Result:
    height: Optional[int]
    latency_ms: int
    error: str


def parse_endpoint(value: str) -> Endpoint:
    name, separator, url = value.partition("=")
    if not separator or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name):
        raise argparse.ArgumentTypeError("endpoint must be NAME=HTTP_URL")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise argparse.ArgumentTypeError(f"{name}: URL must start with http:// or https://")
    return Endpoint(name, url)


def positive_float(value: str) -> float:
    try:
        number = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive number") from exc
    if not 0 < number < float("inf"):
        raise argparse.ArgumentTypeError("must be a positive finite number")
    return number


def positive_int(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def poll(endpoint: Endpoint, timeout: float) -> Result:
    started = time.monotonic()
    payload = json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []
    }).encode("utf-8")
    request = Request(
        endpoint.url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    height = None
    error = ""
    try:
        with urlopen(request, timeout=timeout) as response:
            body = response.read(1_000_001)
        if len(body) > 1_000_000:
            raise ValueError("response too large")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("invalid JSON-RPC response")
        if "error" in data:
            rpc_error = data["error"]
            code = rpc_error.get("code") if isinstance(rpc_error, dict) else "unknown"
            raise ValueError(f"JSON-RPC error {code}")
        block_hex = data.get("result")
        if not isinstance(block_hex, str) or not re.fullmatch(r"0x[0-9a-fA-F]+", block_hex):
            raise ValueError("invalid eth_blockNumber result")
        height = int(block_hex, 16)
    except HTTPError as exc:
        error = f"HTTP {exc.code}"
    except (URLError, TimeoutError, OSError):
        error = "connection failed or timed out"
    except (ValueError, UnicodeError) as exc:
        error = str(exc)
    return Result(height, round((time.monotonic() - started) * 1000), error)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--endpoint", action="append", type=parse_endpoint, default=[],
        metavar="NAME=URL", help="repeat for each EVM JSON-RPC endpoint",
    )
    parser.add_argument(
        "--endpoints-file", type=Path,
        help="JSON object mapping any number of endpoint names to URLs",
    )
    parser.add_argument(
        "--reference", help="endpoint name to compare against (default: highest successful endpoint)",
    )
    parser.add_argument("--interval", type=positive_float, default=5.0, help="seconds between samples (default: 5)")
    parser.add_argument("--timeout", type=positive_float, default=3.0, help="request timeout in seconds (default: 3)")
    parser.add_argument("--count", type=positive_int, help="number of samples; otherwise run until Ctrl-C")
    parser.add_argument("--output", type=Path, default=Path("rpc-block-heights.csv"), help="CSV path")
    args = parser.parse_args()

    endpoints = []
    if args.endpoints_file:
        try:
            data = json.loads(args.endpoints_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            parser.error(f"cannot read --endpoints-file: {exc}")
        if not isinstance(data, dict):
            parser.error("--endpoints-file must contain a JSON object of name: URL pairs")
        for name, url in data.items():
            if not isinstance(name, str) or not isinstance(url, str):
                parser.error("--endpoints-file names and URLs must be strings")
            try:
                endpoints.append(parse_endpoint(f"{name}={url}"))
            except argparse.ArgumentTypeError as exc:
                parser.error(f"--endpoints-file: {exc}")
    endpoints.extend(args.endpoint)
    names = [endpoint.name for endpoint in endpoints]
    if len(endpoints) < 2 or len(names) != len(set(names)):
        parser.error("provide at least two endpoints with unique names")
    if args.reference and args.reference not in names:
        parser.error("--reference must match an endpoint name")

    try:
        has_header = args.output.exists() and args.output.stat().st_size > 0
        if has_header:
            with args.output.open(newline="", encoding="utf-8") as existing:
                if tuple(next(csv.reader(existing), ())) != FIELDS:
                    parser.error(f"{args.output} has a different CSV header")
        with args.output.open("a", newline="", encoding="utf-8") as output:
            writer = csv.DictWriter(output, fieldnames=FIELDS)
            if not has_header:
                writer.writeheader()
                output.flush()
            with ThreadPoolExecutor(max_workers=min(len(endpoints), 32)) as executor:
                next_sample = time.monotonic()
                sample = 0
                while args.count is None or sample < args.count:
                    sample += 1
                    timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
                    results = list(executor.map(lambda endpoint: poll(endpoint, args.timeout), endpoints))
                    successes = [(endpoint.name, result.height) for endpoint, result in zip(endpoints, results)
                                 if result.height is not None]
                    if args.reference:
                        reference = next(((name, height) for name, height in successes
                                          if name == args.reference), None)
                    else:
                        reference = max(successes, key=lambda item: item[1]) if successes else None

                    summary = []
                    for endpoint, result in zip(endpoints, results):
                        lag = reference[1] - result.height if reference and result.height is not None else None
                        writer.writerow({
                            "sample": sample,
                            "timestamp_utc": timestamp,
                            "endpoint": endpoint.name,
                            "block_height": result.height if result.height is not None else "",
                            "reference_endpoint": reference[0] if reference else "",
                            "reference_height": reference[1] if reference else "",
                            "lag_blocks": lag if lag is not None else "",
                            "latency_ms": result.latency_ms,
                            "error": result.error,
                        })
                        summary.append(f"{endpoint.name}={result.height} (lag {lag})" if result.height is not None
                                       else f"{endpoint.name}=ERROR ({result.error})")
                    output.flush()
                    print(f"{timestamp}  " + "  ".join(summary), flush=True)
                    next_sample += args.interval
                    if args.count is None or sample < args.count:
                        now = time.monotonic()
                        if next_sample < now:
                            next_sample = now
                        time.sleep(next_sample - now)
    except KeyboardInterrupt:
        print("Stopped.")
    except OSError as exc:
        parser.exit(1, f"CSV error: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
