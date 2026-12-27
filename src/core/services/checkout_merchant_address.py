"""Private saved-account address snapshot for shop-operated delivery quotes."""
from dataclasses import dataclass
from hashlib import sha256
import json
import re
from unicodedata import normalize

from ..repositories.user_addresses import UserAddressesRepository
from ..repositories.users import UsersRepository
from .checkout_adapters import AdapterError


_FIELDS = ("country", "postal_code", "region", "city", "street", "house", "block", "apartment")
_REQUIRED = {"country", "city", "street", "house"}
_COUNTRY = re.compile(r"[A-Z]{2}")


@dataclass(frozen=True)
class MerchantAddress:
    address_id: int
    buyer_id: int
    fingerprint: str
    country: str
    city: str
    display: str

    def binding(self):
        return {"address_id": self.address_id, "buyer_id": self.buyer_id, "fingerprint": self.fingerprint}

    def destination(self):
        return {"country": self.country, "locality": self.city}


def _structured(row):
    fields = {}
    for key in _FIELDS:
        value = row.get(key)
        if value is not None:
            if not isinstance(value, str) or not value.isprintable():
                raise AdapterError("shipping_merchant_address_incomplete")
            value = normalize("NFC", value.strip()) or None
        if key in _REQUIRED and value is None:
            raise AdapterError("shipping_merchant_address_incomplete")
        fields[key] = value
    if not _COUNTRY.fullmatch(fields["country"]) or len(fields["city"]) > 128:
        raise AdapterError("shipping_merchant_address_incomplete")
    return fields


def confirmed_buyer(session, buyer_id):
    if type(buyer_id) is not int or buyer_id <= 0:
        return False
    buyer = UsersRepository(session).get_by_id(buyer_id)
    return buyer is not None and buyer["is_confirmed"] is True


def read_for_quote(session, tenant_id, buyer_id, address_id, *, locked=False):
    if not confirmed_buyer(session, buyer_id):
        raise AdapterError("shipping_merchant_authentication_required")
    if type(address_id) is not int or address_id <= 0:
        raise AdapterError("shipping_merchant_address_invalid")
    row = UserAddressesRepository(session).get_for_user(address_id, buyer_id, tenant_id, locked=locked)
    if row is None:
        raise AdapterError("shipping_merchant_address_not_found")
    fields = _structured(row)
    data = json.dumps(
        ["merchant-delivery-address-v1", tenant_id, buyer_id, address_id, fields],
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    display = ", ".join(filter(None, (fields["postal_code"], fields["country"], fields["region"], fields["city"],
                                      f"{fields['street']} {fields['house']}", fields["block"], fields["apartment"])))
    if len(display) > 512:
        raise AdapterError("shipping_merchant_address_incomplete")
    return MerchantAddress(address_id, buyer_id, sha256(data).hexdigest(),
                           fields["country"], fields["city"], display)


def verify_quote_address(session, tenant_id, buyer_id, binding):
    if (not isinstance(binding, dict) or set(binding) != {"address_id", "buyer_id", "fingerprint"}
            or binding["buyer_id"] != buyer_id):
        raise AdapterError("shipping_quote_invalid")
    try:
        current = read_for_quote(session, tenant_id, buyer_id, binding["address_id"], locked=True)
    except AdapterError:
        raise AdapterError("shipping_quote_invalid") from None
    if current.binding() != binding:
        raise AdapterError("checkout_shipping_quote_address_changed")
    return current
