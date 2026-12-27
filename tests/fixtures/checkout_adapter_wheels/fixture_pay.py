"""Synthetic installed payment adapter. Never opens a network connection."""

written = {}
calls = []
returned = {}
refund_calls = []


class Payment:
    def manifest(self):
        return {
            "contract": "checkout-adapter/v1",
            "kind": "payment",
            "adapter_id": "fixture-pay",
            "adapter_version": "1.0.0",
            "mode": "test",
            "title": "Fixture Pay",
            "capabilities": [
                "payment.start",
                "payment.lookup",
                "payment.refund",
                "payment.refund.partial",
                "payment.receipt",
            ],
            "countries": ["DE"],
            "currencies": ["EUR", "JPY"],
            "methods": [{"id": "card", "title": "Card"}],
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

    def start_payment(self, profile, request):
        key = request["operation_id"]
        calls.append(
            ("start", key, profile["profile_version"], profile["settings"]["account"])
        )
        assert key not in written
        written[key] = {
            "status": "succeeded",
            "external_id": "pay-" + key,
            "amount": request["amount"],
            "currency": request["currency"],
            "receipt_status": "succeeded",
        }
        raise TimeoutError("synthetic response lost after commit")

    def lookup_payment(self, profile, request):
        key = request["operation_id"]
        calls.append(
            ("lookup", key, profile["profile_version"], profile["settings"]["account"])
        )
        return written.get(
            key,
            {
                "status": "unknown",
                "amount": request["amount"],
                "currency": request["currency"],
            },
        )

    def start_refund(self, profile, request):
        key = request["operation_id"]
        refund_calls.append(("start", key, request["amount"], request["currency"]))
        assert key not in returned and request["payment_external_id"].startswith("pay-")
        returned[key] = {
            "status": "succeeded",
            "external_id": "refund-" + key,
            "amount": request["amount"],
            "currency": request["currency"],
            "receipt_status": "pending",
        }
        raise TimeoutError("synthetic refund response lost after commit")

    def lookup_refund(self, profile, request):
        key = request["operation_id"]
        refund_calls.append(("lookup", key, request["amount"], request["currency"]))
        if key not in returned:
            return {
                "status": "unknown",
                "amount": request["amount"],
                "currency": request["currency"],
            }
        known = dict(returned[key])
        if request["external_id"]:
            known["receipt_status"] = "succeeded"
        return known
