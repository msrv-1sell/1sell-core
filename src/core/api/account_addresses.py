from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status  # type: ignore[import]
from pydantic import BaseModel, Field, ConfigDict, constr  # type: ignore[import]

from ..db import session_scope
from ..mw.tenant import get_tenant_id
from ..repositories.access_tokens import AccessTokensRepository
from ..repositories.user_addresses import UserAddressesRepository
from ..repositories.users import UsersRepository


router = APIRouter(tags=["account"], prefix="/account/addresses")


class AddressBase(BaseModel):
    display: constr(min_length=1, max_length=512)
    country: constr(min_length=2, max_length=2)
    postal_code: str | None = Field(default=None, max_length=32)
    region: str | None = Field(default=None, max_length=512)
    city: str | None = Field(default=None, max_length=512)
    street: str | None = Field(default=None, max_length=512)
    house: str | None = Field(default=None, max_length=128)
    block: str | None = Field(default=None, max_length=128)
    apartment: str | None = Field(default=None, max_length=128)
    meta: dict[str, Any] | None = None

    def model_dump_db(self) -> dict[str, Any]:
        data = self.model_dump()
        data["country"] = data["country"].upper()
        data["meta"] = data.get("meta") or {}
        return data


class UserAddressCreate(AddressBase):
    is_default: bool = False


class UserAddressUpdate(BaseModel):
    display: str | None = Field(default=None, min_length=1, max_length=512)
    country: constr(min_length=2, max_length=2) | None = None
    postal_code: str | None = Field(default=None, max_length=32)
    region: str | None = Field(default=None, max_length=512)
    city: str | None = Field(default=None, max_length=512)
    street: str | None = Field(default=None, max_length=512)
    house: str | None = Field(default=None, max_length=128)
    block: str | None = Field(default=None, max_length=128)
    apartment: str | None = Field(default=None, max_length=128)
    meta: dict[str, Any] | None = None
    is_default: bool | None = None

    def model_dump_updates(self) -> dict[str, Any]:
        data: dict[str, Any] = {}
        for field, value in self.model_dump(exclude_unset=True).items():
            if value is None and field != "meta":
                data[field] = None
            elif field == "meta":
                data[field] = value or {}
            elif field == "country" and value is not None:
                data[field] = value.upper()
            else:
                data[field] = value
        return data


class UserAddress(BaseModel):
    id: int
    display: str
    country: str
    postal_code: str | None
    region: str | None
    city: str | None
    street: str | None
    house: str | None
    block: str | None
    apartment: str | None
    meta: dict[str, Any]
    is_default: bool
    last_used_at: datetime | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


def _require_confirmed_account(request: Request, response: Response) -> int:
    authorization = request.headers.getlist("authorization")
    if len(authorization) == 1:
        scheme, _, credential = authorization[0].partition(" ")
        if scheme.lower() == "bearer" and 0 < len(credential) <= 512:
            with session_scope() as session:
                token = AccessTokensRepository(session).get_valid(credential)
                if token is not None:
                    user = UsersRepository(session).get_by_id(token["user_id"])
                    if user and user["is_confirmed"]:
                        response.headers["Cache-Control"] = "private, no-store"
                        return user["id"]
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="authentication_required")


AddressUser = Annotated[int, Depends(_require_confirmed_account)]


@router.get("", response_model=list[UserAddress])
def list_user_addresses(user_id: AddressUser) -> list[UserAddress]:
    tenant_id = get_tenant_id()

    with session_scope() as session:
        repo = UserAddressesRepository(session)
        rows = repo.list_for_user(user_id, tenant_id)
    return [UserAddress.model_validate(row) for row in rows]


@router.post("", response_model=UserAddress, status_code=status.HTTP_201_CREATED)
def create_user_address(
    payload: UserAddressCreate,
    user_id: AddressUser,
) -> UserAddress:
    tenant_id = get_tenant_id()

    with session_scope() as session:
        repo = UserAddressesRepository(session)

        count = repo.count_for_user(user_id, tenant_id)
        if count >= UserAddressesRepository.MAX_ADDRESSES_PER_USER:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="address_limit_reached")

        values = payload.model_dump_db()
        values.update({
            "user_id": user_id,
            "tenant_id": tenant_id,
        })

        if values.get("is_default"):
            repo.unset_default(user_id, tenant_id)
        elif count == 0:
            values["is_default"] = True

        record = repo.create(values)

        return UserAddress.model_validate(record)


@router.patch("/{address_id}", response_model=UserAddress)
def update_user_address(
    address_id: int,
    payload: UserAddressUpdate,
    user_id: AddressUser,
) -> UserAddress:
    tenant_id = get_tenant_id()

    with session_scope() as session:
        repo = UserAddressesRepository(session)

        existing = repo.get_for_user(address_id, user_id, tenant_id)
        if not existing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="address_not_found")

        updates = payload.model_dump_updates()
        if not updates:
            return UserAddress.model_validate(existing)

        if updates.get("is_default"):
            repo.unset_default(user_id, tenant_id, exclude_ids=[address_id])

        updated = repo.update(address_id, user_id, tenant_id, updates)
        if not updated:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="address_not_found")

        return UserAddress.model_validate(updated)


@router.delete("/{address_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_user_address(
    address_id: int,
    user_id: AddressUser,
) -> None:
    tenant_id = get_tenant_id()

    with session_scope() as session:
        repo = UserAddressesRepository(session)

        existing = repo.get_for_user(address_id, user_id, tenant_id)
        if not existing:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="address_not_found")

        repo.delete(address_id, user_id, tenant_id)

        if existing.get("is_default"):
            remaining = repo.list_for_user(user_id, tenant_id)
            if remaining:
                first = remaining[0]
                if not first["is_default"]:
                    repo.unset_default(user_id, tenant_id)
                    repo.update(first["id"], user_id, tenant_id, {"is_default": True})


