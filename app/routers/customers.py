from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth import get_api_session, require_service_token
from app.models import Customer, Policy, Vehicle
from app.phone import normalize_phone
from app.schemas import CustomerIn, CustomerOut, CustomerPatch, PolicyOut, VehicleIn, VehicleOut
from app.services.consent import set_consent

router = APIRouter(prefix="/customers", tags=["customers"], dependencies=[Depends(require_service_token)])


def _get(session: Session, customer_id: int) -> Customer:
    customer = session.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(404, "customer not found")
    return customer


@router.post("", response_model=CustomerOut, status_code=201)
def create_customer(body: CustomerIn, session: Session = Depends(get_api_session)):
    customer = Customer(**body.model_dump(exclude={"consent"}))
    set_consent(customer, body.consent)
    session.add(customer)
    session.commit()
    session.refresh(customer)
    return customer


@router.get("", response_model=list[CustomerOut])
def list_customers(
    phone: str | None = None,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    session: Session = Depends(get_api_session),
):
    stmt = select(Customer).order_by(Customer.id).limit(limit).offset(offset)
    if phone is not None:
        normalized = normalize_phone(phone)
        if normalized is None:
            raise HTTPException(422, "not a valid phone number")
        stmt = stmt.where(Customer.phone == normalized)
    return list(session.scalars(stmt))


@router.get("/{customer_id}", response_model=CustomerOut)
def get_customer(customer_id: int, session: Session = Depends(get_api_session)):
    return _get(session, customer_id)


@router.patch("/{customer_id}", response_model=CustomerOut)
def update_customer(customer_id: int, body: CustomerPatch, session: Session = Depends(get_api_session)):
    customer = _get(session, customer_id)
    if body.do_not_call is False and customer.do_not_call:
        raise HTTPException(409, "do_not_call cannot be cleared through this API")
    if body.do_not_call:
        customer.do_not_call = True
    if body.consent is not None:
        set_consent(customer, body.consent)
    if body.preferred_language:
        customer.preferred_language = body.preferred_language
    session.commit()
    session.refresh(customer)
    return customer


@router.post("/{customer_id}/vehicles", response_model=VehicleOut, status_code=201)
def create_vehicle(customer_id: int, body: VehicleIn, session: Session = Depends(get_api_session)):
    _get(session, customer_id)
    vehicle = Vehicle(customer_id=customer_id, **body.model_dump())
    session.add(vehicle)
    session.commit()
    return vehicle


@router.get("/{customer_id}/policies", response_model=list[PolicyOut])
def customer_policies(customer_id: int, session: Session = Depends(get_api_session)):
    _get(session, customer_id)
    stmt = select(Policy).join(Policy.vehicle).where(Vehicle.customer_id == customer_id).order_by(Policy.expiry_date)
    return list(session.scalars(stmt))
