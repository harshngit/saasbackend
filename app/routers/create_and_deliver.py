"""POST /orders/create-and-deliver: a delivery partner creates a sales order and completes
its delivery in ONE request, in ONE transaction.

It runs the same endpoint code the app calls one by one today, in the same order:
  POST /orders (delivery, partner = caller)          -> order, reservation, delivery
                                                        planned to the caller, invoice,
                                                        payment if paid_amount > 0
  POST /deliveries/{id}/accept
  POST /deliveries/{id}/pick      (all planned)
  POST /deliveries/{id}/ready
  POST /deliveries/{id}/load      warehouse stock -> vehicle stock
  PATCH /deliveries/by-id/{id}    status in_transit
  POST /deliveries/{id}/confirm   (all planned, payment_amount 0) vehicle stock down,
                                                        order delivered
PATCH /orders/{id}/assign-delivery-partner is not run: POST /orders already planned the
delivery to the caller, so it would change nothing (and a default Delivery Partner role
has no sales_orders:edit for it). The GETs in between only read.

Each of those endpoints commits; here their commits only flush, and one real commit at the
end saves everything. If any step fails nothing is saved, and nothing that waits for a
commit (WhatsApp receipt, push, realtime) goes out.

Idempotency-Key (header, recommended): the same key with the same body returns the stored
result (idempotent_replay true) and creates nothing; with a different body: 409
IDEMPOTENCY_KEY_REUSED. The stored result is saved in the same transaction as the order.
"""
import hashlib
import json
from contextlib import contextmanager

from fastapi import APIRouter, Depends, Header, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core import business_time
from app.core.database import get_db
from app.core.deps import get_current_user, require_entitlement, require_unlocked_org
from app.models import CustomerPayment, Delivery, IdempotencyKey, SalesOrder, User
from app.routers import deliveries as deliveries_router
from app.routers import sales_orders as sales_orders_router
from app.schemas.delivery import DeliveryConfirm, DeliveryConfirmItem, DeliveryPickBody, DeliveryPickItem, DeliveryPlanUpdate
from app.schemas.sales_order import OrderCreate
from app.services import delivery_service

router = APIRouter(
    prefix="/orders",
    tags=["sales_orders"],
    dependencies=[Depends(require_entitlement("sales.orders")), Depends(require_entitlement("sales.deliveries"))],
)

ENDPOINT = "POST /orders/create-and-deliver"
_PROOF_FIELDS = {"pod_photo_file_ids", "signature_file_id", "receiver_name"}


class CreateAndDeliverIn(OrderCreate):
    """The POST /orders body, plus the optional proof of delivery that /confirm takes
    (no photo is required, as for /confirm). delivery_partner_id: the caller, always."""

    pod_photo_file_ids: list[str] = Field(default_factory=list, description="file_ids from POST /files/upload")
    signature_file_id: str | None = None
    receiver_name: str | None = Field(default=None, max_length=150)


class CreateAndDeliverOut(BaseModel):
    order_id: str
    order_number: str
    delivery_id: str
    invoice_id: str | None = None
    payment_id: str | None = None
    amount_due: float
    idempotent_replay: bool = False


def _error(code: int, error_code: str, message: str) -> HTTPException:
    return HTTPException(status_code=code, detail={"code": error_code, "message": message})


@contextmanager
def _one_transaction(db: Session):  # noqa: ANN202
    """Inside: db.commit() only flushes, so the endpoint functions reused here do not save
    anything on their own. A rollback inside is remembered: the caller then saves nothing."""
    rolled_back = []

    def _rollback() -> None:
        rolled_back.append(True)
        Session.rollback(db)

    db.commit = db.flush        # instance attribute: shadows Session.commit for this session only
    db.rollback = _rollback
    try:
        yield rolled_back
    finally:
        del db.commit
        del db.rollback


def _request_hash(payload: CreateAndDeliverIn) -> str:
    body = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()


def _stored(db: Session, user_id: str, key: str) -> IdempotencyKey | None:
    return (db.query(IdempotencyKey)
            .filter(IdempotencyKey.user_id == user_id, IdempotencyKey.endpoint == ENDPOINT,
                    IdempotencyKey.idempotency_key == key)
            .first())


def _replay(row: IdempotencyKey, request_hash: str, response: Response) -> CreateAndDeliverOut:
    if row.request_hash != request_hash:
        raise _error(status.HTTP_409_CONFLICT, "IDEMPOTENCY_KEY_REUSED",
                     "This Idempotency-Key was already used with a different request. "
                     "Use a new key for a new order.")
    if row.state != "completed" or not row.response_body:
        raise _error(status.HTTP_409_CONFLICT, "IDEMPOTENCY_IN_PROGRESS",
                     "This request is still being processed. Retry with the same key shortly.")
    response.status_code = status.HTTP_200_OK
    return CreateAndDeliverOut(**{**json.loads(row.response_body), "idempotent_replay": True})


def _check_date(db: Session, org_id: str, payload: CreateAndDeliverIn) -> None:
    if payload.delivery_date is None:
        return
    tz = business_time.org_timezone(db, org_id)
    if business_time.local_date(payload.delivery_date, tz) > business_time.today(tz):
        raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "DELIVERY_DATE_IN_FUTURE",
                     "delivery_date cannot be after today (the firm's time zone): the delivery "
                     "is completed in this request.")


@router.post("/create-and-deliver", response_model=CreateAndDeliverOut, status_code=status.HTTP_201_CREATED)
def create_and_deliver(
    payload: CreateAndDeliverIn,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=255),
    user: User = Depends(get_current_user),
    _unlocked: User = Depends(require_unlocked_org),
    db: Session = Depends(get_db),
) -> CreateAndDeliverOut:
    """Create a delivery order and complete its delivery, atomically (see the module docstring).

    Errors (besides those of POST /orders and the delivery steps, e.g. 400
    {"error": "INSUFFICIENT_STOCK", "shortages": [...]}):
      403 NOT_A_DELIVERY_PARTNER  the caller is not a delivery partner
      403                         missing sales_orders:create or deliveries:edit
      409 IDEMPOTENCY_KEY_REUSED  same key, different body
      409 IDEMPOTENCY_IN_PROGRESS same key, first request not finished
      422 DELIVERY_DATE_IN_FUTURE delivery_date after today in the firm's time zone
      422 DELIVERY_PARTNER_MISMATCH  body delivery_partner_id is another user
      422 DELIVERY_ONLY           a pickup / takeaway order
    """
    org_id = sales_orders_router._org_id(user)
    if not delivery_service.is_delivery_partner(db, user):
        raise _error(status.HTTP_403_FORBIDDEN, "NOT_A_DELIVERY_PARTNER",
                     "Only a delivery partner can create and deliver an order in one step.")
    # The same permissions the separate calls need: POST /orders, then the delivery steps.
    sales_orders_router._create(user=user, db=db)
    deliveries_router._edit(user=user, db=db)

    key = (idempotency_key or "").strip() or None
    request_hash = _request_hash(payload)
    if key:
        earlier = _stored(db, user.id, key)
        if earlier is not None:
            return _replay(earlier, request_hash, response)

    if payload.delivery_partner_id and payload.delivery_partner_id != user.id:
        raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "DELIVERY_PARTNER_MISMATCH",
                     "delivery_partner_id must be you (or left out): the order is delivered by the caller.")
    method = (payload.delivery_method or payload.fulfilment_method or "delivery").lower()
    if method in ("takeaway", "pickup"):
        raise _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "DELIVERY_ONLY",
                     "create-and-deliver is for delivery orders, not pickup / takeaway.")
    _check_date(db, org_id, payload)

    order_body = OrderCreate(**{**payload.model_dump(exclude=_PROOF_FIELDS),
                                "fulfilment_method": "delivery", "delivery_partner_id": user.id})

    try:
        with _one_transaction(db) as rolled_back:
            order_out = sales_orders_router.create_order(order_body, user=user, _unlocked=user, db=db)
            delivery = db.get(Delivery, order_out.delivery_id) if order_out.delivery_id else None
            if delivery is None or delivery.delivery_partner_id != user.id:
                raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                                    detail="The order's delivery was not planned to you")
            did = delivery.id
            planned = [(i.id, float(i.planned_quantity or 0)) for i in delivery.items]
            deliveries_router.accept_delivery(did, user=user, _unlocked=user, db=db)
            deliveries_router.pick_items(did, DeliveryPickBody(items=[
                DeliveryPickItem(delivery_item_id=i, picked_quantity=q) for i, q in planned if q > 0
            ]), user=user, _unlocked=user, db=db)
            deliveries_router.mark_ready(did, user=user, _unlocked=user, db=db)
            deliveries_router.load_delivery(did, user=user, _unlocked=user, db=db)
            deliveries_router.update_delivery(did, DeliveryPlanUpdate(status="in_transit"),
                                              user=user, _unlocked=user, db=db)
            deliveries_router.confirm_delivery(did, DeliveryConfirm(
                items=[DeliveryConfirmItem(delivery_item_id=i, delivered_quantity=q) for i, q in planned],
                pod_photo_file_ids=list(payload.pod_photo_file_ids or []),
                signature_file_id=payload.signature_file_id,
                receiver_name=payload.receiver_name,
                payment_amount=0,
            ), user=user, _unlocked=user, db=db)

            order = db.get(SalesOrder, order_out.id)
            payment = (db.query(CustomerPayment)
                       .filter(CustomerPayment.order_id == order.id, CustomerPayment.organization_id == org_id)
                       .order_by(CustomerPayment.created_at).first())
            paid = db.query(func.coalesce(func.sum(CustomerPayment.amount), 0.0)).filter(
                CustomerPayment.order_id == order.id, CustomerPayment.organization_id == org_id).scalar()
            result = CreateAndDeliverOut(
                order_id=order.id, order_number=order.order_number, delivery_id=did,
                invoice_id=order_out.invoice_id, payment_id=payment.id if payment else None,
                amount_due=round(max(float(order.total or 0) - float(paid or 0), 0.0), 2),
            )
            if key:
                db.add(IdempotencyKey(
                    organization_id=org_id, user_id=user.id, endpoint=ENDPOINT, idempotency_key=key,
                    request_hash=request_hash, state="completed", response_status=201,
                    response_body=result.model_dump_json(exclude={"idempotent_replay"}),
                ))
    except BaseException:
        db.rollback()   # nothing is saved; queued WhatsApp / push / realtime jobs are dropped
        raise

    if rolled_back:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                            detail="The order could not be completed; nothing was saved")
    try:
        db.commit()
    except IntegrityError:
        # The same key committed by a concurrent request first: return its result.
        db.rollback()
        earlier = _stored(db, user.id, key) if key else None
        if earlier is None:
            raise
        return _replay(earlier, request_hash, response)
    return result
