#!/usr/bin/env python3
"""Copy Products and Prices from legacy Stripe accounts into one destination account.

Stripe cannot move Products/Prices between accounts, so this recreates them.
Nothing is written unless you pass --apply (default is a dry run).

Secrets: keys are read from environment variables, never from arguments or files.
  Source keys:      restricted, READ-ONLY (Products: read, Prices: read).
  Destination key:  restricted, Products: write, Prices: write.
  Source and destination keys must be in the same mode (all live or all test).

Usage:
  export STRIPE_KEY_DONNA=rk_live_...  STRIPE_KEY_WINOTE=rk_live_...
  export STRIPE_KEY_MESSAGEKIT=rk_live_...  STRIPE_KEY_SPARROWSOFT=rk_live_...

  # 1. dry run (prints what would be created, writes nothing)
  python3 _tools/stripe_migrate.py \
      --source donna=STRIPE_KEY_DONNA \
      --source winote=STRIPE_KEY_WINOTE \
      --source messagekit=STRIPE_KEY_MESSAGEKIT

  # 2. do it
  python3 _tools/stripe_migrate.py --source donna=STRIPE_KEY_DONNA ... --apply

The NAME in NAME=ENV_VAR becomes the `app` and `product_id` metadata on every
migrated Product and Price. Each also gets `legacy_account`, `legacy_product_id`
/ `legacy_price_id`. Re-running is safe: migrated items are skipped, using the
mapping file first and a metadata search in the destination as a fallback.

Output: a mapping file (default stripe-migration-map.json) of old ID -> new ID,
for repointing app code and the central entitlements service.

Only ACTIVE products/prices are copied. Prices that cannot be copied faithfully
(metered prices that reference a Billing Meter) are skipped and reported.
Stdlib only; Python 3.8+.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API_BASE = os.environ.get("STRIPE_API_BASE", "https://api.stripe.com")
DEFAULT_API_VERSION = "2024-06-20"


class StripeError(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        err = body.get("error", {}) if isinstance(body, dict) else {}
        self.code = err.get("code")
        super().__init__(f"HTTP {status}: {err.get('message', body)}")


def encode(value, prefix=None):
    """Encode nested dict/list params the way Stripe expects (a[b][0]=c)."""
    pairs = []
    if isinstance(value, dict):
        for k, v in value.items():
            pairs += encode(v, f"{prefix}[{k}]" if prefix else str(k))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            pairs += encode(v, f"{prefix}[{i}]")
    elif value is None:
        pass
    elif isinstance(value, bool):
        pairs.append((prefix, "true" if value else "false"))
    else:
        pairs.append((prefix, str(value)))
    return pairs


class Stripe:
    def __init__(self, key, api_version):
        self.key = key
        self.api_version = api_version

    @property
    def mode(self):
        return "live" if self.key.startswith(("sk_live_", "rk_live_")) else "test"

    def request(self, method, path, params=None, idempotency_key=None):
        pairs = encode(params or {})
        url = API_BASE + path
        data = None
        if method == "GET":
            if pairs:
                url += "?" + urllib.parse.urlencode(pairs)
        else:
            data = urllib.parse.urlencode(pairs).encode()
        headers = {
            "Authorization": f"Bearer {self.key}",
            "Stripe-Version": self.api_version,
            "User-Agent": "stripe-migrate/1.0",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        for attempt in range(5):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read())
            except urllib.error.HTTPError as e:
                body = json.loads(e.read() or b"{}")
                if e.code in (429, 500, 502, 503, 504) and attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise StripeError(e.code, body) from None
            except urllib.error.URLError:
                if attempt < 4:
                    time.sleep(2 ** attempt)
                    continue
                raise

    def list_all(self, path, params=None):
        params = dict(params or {}, limit=100)
        out = []
        while True:
            page = self.request("GET", path, params)
            out += page["data"]
            if not page.get("has_more"):
                return out
            params["starting_after"] = page["data"][-1]["id"]


def clean(d):
    """Drop None values (shallow)."""
    return {k: v for k, v in d.items() if v is not None}


def amount_fields(obj):
    """unit_amount, or unit_amount_decimal if that is all there is."""
    if obj.get("unit_amount") is not None:
        return {"unit_amount": obj["unit_amount"]}
    if obj.get("unit_amount_decimal") is not None:
        return {"unit_amount_decimal": obj["unit_amount_decimal"]}
    return {}


def custom_amount(c):
    return clean({"enabled": True, "minimum": c.get("minimum"),
                  "maximum": c.get("maximum"), "preset": c.get("preset")})


def tiers_param(tiers):
    out = []
    for t in tiers:
        tier = {"up_to": "inf" if t.get("up_to") is None else t["up_to"]}
        if t.get("unit_amount") is not None:
            tier["unit_amount"] = t["unit_amount"]
        elif t.get("unit_amount_decimal") is not None:
            tier["unit_amount_decimal"] = t["unit_amount_decimal"]
        if t.get("flat_amount") is not None:
            tier["flat_amount"] = t["flat_amount"]
        elif t.get("flat_amount_decimal") is not None:
            tier["flat_amount_decimal"] = t["flat_amount_decimal"]
        out.append(tier)
    return out


def tax_behavior(obj):
    tb = obj.get("tax_behavior")
    return tb if tb and tb != "unspecified" else None


def product_params(p, label):
    meta = dict(p.get("metadata") or {})
    meta.update({"app": label, "product_id": label, "legacy_account": label,
                 "legacy_product_id": p["id"]})
    params = clean({
        "name": p["name"],
        "description": p.get("description"),
        "active": True,
        "images": p.get("images") or None,
        "statement_descriptor": p.get("statement_descriptor"),
        "unit_label": p.get("unit_label"),
        "url": p.get("url"),
        "tax_code": p.get("tax_code") if isinstance(p.get("tax_code"), str) else None,
        "marketing_features": [{"name": f["name"]} for f in p.get("marketing_features") or []] or None,
    })
    params["metadata"] = meta
    return params


def price_params(price, new_product_id, label):
    """Returns (params, skip_reason)."""
    rec = price.get("recurring") or {}
    if rec.get("meter"):
        return None, "metered price tied to a Billing Meter (recreate manually)"
    meta = dict(price.get("metadata") or {})
    meta.update({"app": label, "product_id": label, "legacy_account": label,
                 "legacy_price_id": price["id"]})
    params = clean({
        "product": new_product_id,
        "currency": price["currency"],
        "nickname": price.get("nickname"),
        "lookup_key": price.get("lookup_key"),
        "tax_behavior": tax_behavior(price),
        "billing_scheme": price.get("billing_scheme", "per_unit"),
        "transform_quantity": clean(dict(price["transform_quantity"])) if price.get("transform_quantity") else None,
    })
    params["metadata"] = meta
    if rec:
        params["recurring"] = clean({"interval": rec["interval"],
                                     "interval_count": rec.get("interval_count"),
                                     "usage_type": rec.get("usage_type")})
    if params["billing_scheme"] == "tiered":
        params["tiers_mode"] = price["tiers_mode"]
        params["tiers"] = tiers_param(price.get("tiers") or [])
    elif price.get("custom_unit_amount"):
        params["custom_unit_amount"] = custom_amount(price["custom_unit_amount"])
    else:
        params.update(amount_fields(price))
    options = {}
    for cur, opt in (price.get("currency_options") or {}).items():
        o = clean({"tax_behavior": tax_behavior(opt)})
        if opt.get("tiers"):
            o["tiers"] = tiers_param(opt["tiers"])
        elif opt.get("custom_unit_amount"):
            o["custom_unit_amount"] = custom_amount(opt["custom_unit_amount"])
        else:
            o.update(amount_fields(opt))
        options[cur] = o
    if options:
        params["currency_options"] = options
    return params, None


def find_existing(dest, kind, legacy_key, legacy_id, label):
    """Fallback idempotency: look the object up in the destination by metadata."""
    q = f"metadata['{legacy_key}']:'{legacy_id}' AND metadata['legacy_account']:'{label}'"
    try:
        res = dest.request("GET", f"/v1/{kind}/search", {"query": q, "limit": 1})
    except StripeError:
        return None
    return res["data"][0]["id"] if res.get("data") else None


class Migrator:
    def __init__(self, dest, mapping, mapping_path, apply):
        self.dest = dest
        self.mapping = mapping
        self.mapping_path = mapping_path
        self.apply = apply
        self.failures = []
        self.skipped = []
        self.created = {"products": 0, "prices": 0}

    def save(self):
        if self.apply:
            tmp = self.mapping_path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.mapping, f, indent=2, sort_keys=True)
            os.replace(tmp, self.mapping_path)

    def ensure(self, label, kind, legacy_key, src_id, params):
        """Create (or find) one object. Returns new id or None."""
        m = self.mapping.setdefault(label, {"products": {}, "prices": {}})[kind]
        if src_id in m:
            return m[src_id]
        existing = find_existing(self.dest, kind, legacy_key, src_id, label) if self.apply else None
        if existing:
            print(f"    = {kind[:-1]} {src_id} already in destination as {existing}")
            new_id = existing
        elif not self.apply:
            print(f"    + would create {kind[:-1]} {src_id}"
                  f"  {params.get('name') or params.get('nickname') or ''}")
            return f"(new:{src_id})"
        else:
            obj = self.dest.request("POST", f"/v1/{kind}", params,
                                    idempotency_key=f"migrate-{label}-{src_id}")
            new_id = obj["id"]
            self.created[kind] += 1
            print(f"    + created {kind[:-1]} {src_id} -> {new_id}")
        m[src_id] = new_id
        self.save()
        return new_id

    def run(self, label, src):
        print(f"\n== {label} ({src.mode}) ==")
        products = src.list_all("/v1/products", {"active": True})
        print(f"  {len(products)} active product(s)")
        for p in products:
            print(f"  - {p['name']} [{p['id']}]")
            try:
                new_pid = self.ensure(label, "products", "legacy_product_id", p["id"],
                                      product_params(p, label))
            except StripeError as e:
                self.failures.append((label, p["id"], str(e)))
                print(f"    ! product failed: {e}")
                continue
            prices = src.list_all("/v1/prices", {
                "product": p["id"], "active": True,
                "expand": ["data.tiers", "data.currency_options"]})
            new_default = None
            for price in prices:
                params, why = price_params(price, new_pid, label)
                if why:
                    self.skipped.append((label, price["id"], why))
                    print(f"    ~ skipped price {price['id']}: {why}")
                    continue
                try:
                    new_price = self.ensure(label, "prices", "legacy_price_id", price["id"], params)
                except StripeError as e:
                    self.failures.append((label, price["id"], str(e)))
                    print(f"    ! price {price['id']} failed: {e}")
                    continue
                if price["id"] == p.get("default_price"):
                    new_default = new_price
            if new_default and self.apply and not new_default.startswith("(new"):
                try:
                    self.dest.request("POST", f"/v1/products/{new_pid}",
                                      {"default_price": new_default})
                except StripeError as e:
                    self.failures.append((label, p["id"], f"default_price: {e}"))
                    print(f"    ! could not set default price: {e}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", action="append", required=True, metavar="NAME=ENV_VAR",
                    help="legacy account: app name and the env var holding its read-only key")
    ap.add_argument("--dest-key-env", default="STRIPE_KEY_SPARROWSOFT",
                    help="env var holding the destination key (default %(default)s)")
    ap.add_argument("--mapping", default="stripe-migration-map.json")
    ap.add_argument("--api-version", default=DEFAULT_API_VERSION)
    ap.add_argument("--apply", action="store_true", help="actually create objects (default: dry run)")
    ap.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    args = ap.parse_args()

    def key_from(env):
        v = os.environ.get(env)
        if not v:
            sys.exit(f"error: environment variable {env} is not set")
        return v

    sources = []
    for spec in args.source:
        name, sep, env = spec.partition("=")
        if not sep or not name or not env:
            sys.exit(f"error: bad --source {spec!r}, expected NAME=ENV_VAR")
        sources.append((name, Stripe(key_from(env), args.api_version)))
    dest = Stripe(key_from(args.dest_key_env), args.api_version)

    modes = {s.mode for _, s in sources} | {dest.mode}
    if len(modes) != 1:
        sys.exit("error: source and destination keys must all be live or all test")
    if any(s.key == dest.key for _, s in sources):
        sys.exit("error: a source key is the same as the destination key")

    try:
        acct = dest.request("GET", "/v1/account")
        who = f"{acct.get('id')} ({(acct.get('settings') or {}).get('dashboard', {}).get('display_name') or acct.get('business_profile', {}).get('name')})"
    except StripeError:
        who = "(destination key cannot read account details)"
    print(f"Mode: {dest.mode}\nDestination: {who}")
    print("Sources: " + ", ".join(n for n, _ in sources))
    print("APPLY: objects WILL be created" if args.apply else "DRY RUN: nothing will be written")

    if args.apply and not args.yes:
        if input("Proceed? [y/N] ").strip().lower() != "y":
            sys.exit("aborted")

    mapping = {}
    if os.path.exists(args.mapping):
        with open(args.mapping) as f:
            mapping = json.load(f)

    mig = Migrator(dest, mapping, args.mapping, args.apply)
    for name, src in sources:
        mig.run(name, src)

    print(f"\nDone. Created {mig.created['products']} product(s), {mig.created['prices']} price(s)."
          + (f" Mapping: {args.mapping}" if args.apply else " (dry run)"))
    for label, sid, why in mig.skipped:
        print(f"  skipped {label}/{sid}: {why}")
    for label, sid, why in mig.failures:
        print(f"  FAILED {label}/{sid}: {why}")
    sys.exit(1 if mig.failures else 0)


if __name__ == "__main__":
    main()
