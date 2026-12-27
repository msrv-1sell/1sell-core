"""Synthetic installed carrier. Never opens a network connection."""

from datetime import datetime, timedelta, timezone

written = {}
calls = []


class Shipping:
    def manifest(self):
        return {
            "contract": "checkout-adapter/v1",
            "kind": "shipping",
            "adapter_id": "fixture-ship",
            "adapter_version": "1.0.0",
            "mode": "test",
            "title": "Fixture Ship",
            "capabilities": ["shipping.quote", "shipping.create", "shipping.lookup"],
            "countries": ["DE"],
            "currencies": ["EUR", "JPY"],
            "methods": [
                {
                    "id": "collect",
                    "title": "Pickup point",
                    "delivery_mode": "pickup_point",
                },
                {"id": "courier", "title": "Door", "delivery_mode": "door"},
            ],
            "fields": [
                {"id": "account", "title": "Account", "type": "text", "required": True},
                {
                    "id": "credential",
                    "title": "Credential",
                    "type": "secret",
                    "required": True,
                },
            ],
        }

    def check(self, profile):
        return (
            "verified"
            if profile["secrets"]["credential"].startswith("synthetic-")
            else "rejected"
        )

    def quote_shipping(self, profile, request):
        calls.append(("quote", profile["profile_version"], request["destination"]))
        assert request["origin"] == "Berlin warehouse" and request[
            "destination"
        ].startswith("Berlin")
        parcels = request["parcels"]
        assert parcels and all(
            parcel["contents"] and parcel["gross_weight_g"] > 0 for parcel in parcels
        )
        courier = request["method_id"] == "courier"
        cargo = len(parcels) - 1 + (sum(p["gross_weight_g"] for p in parcels) > 200)
        remote = request["destination"].startswith("Berlin outer")
        minor = 750 + 50 * cargo + 125 * courier + 100 * remote
        amount = (
            f"{minor // 100}.{minor % 100:02d}"
            if profile["currency"] == "EUR"
            else str(minor)
        )
        min_days = 2 + cargo + courier + remote
        return {
            "quote_ref": "synthetic-quote",
            "amount": amount,
            "currency": profile["currency"],
            "min_days": min_days,
            "max_days": min_days + 2,
            "volumetric_g": {parcel["id"]: 50 for parcel in parcels},
            "expires_at": (
                datetime.now(timezone.utc) + timedelta(minutes=30)
            ).isoformat(),
            "points": (
                [{"id": "P1", "label": "Berlin P1", "address": "Test pickup in Berlin"}]
                if request["method_id"] == "collect"
                else []
            ),
        }

    def create_shipment(self, profile, request):
        key = request["operation_id"]
        calls.append(
            ("start", key, profile["profile_version"], request["pickup_point_id"])
        )
        assert key not in written and request["quote_ref"] == "synthetic-quote"
        assert request["pickup_point_id"] == (
            "P1" if request["method_id"] == "collect" else None
        )
        written[key] = {
            "status": "created",
            "external_id": "ship-" + key,
            "tracking_number": "tracking-fixture",
        }
        raise TimeoutError("synthetic response lost after commit")

    def lookup_shipment(self, profile, request):
        key = request["operation_id"]
        calls.append(
            ("lookup", key, profile["profile_version"], request["pickup_point_id"])
        )
        return written.get(key, {"status": "unknown"})
