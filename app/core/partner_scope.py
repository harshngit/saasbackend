"""What a Delivery Partner may see when their role only sees its own records.

A Delivery Partner works from deliveries, so "own" means the records tied to them:

- customers: ones assigned to them (a customer an "own"-scope user creates is assigned to
  its creator, see customers.create_customer) and ones on any delivery assigned to them
  (any status) or on an order assigned to them;
- orders: the usual own columns (created by, salesperson, assigned delivery partner) plus
  every order of a delivery assigned to them;
- payments: ones they collected, or of an order they may see;
- vehicles: their default vehicle, and any vehicle of their deliveries or vehicle runs.

Applies only to a Delivery Partner whose role's data scope is not "all" (the default
Delivery Partner role is "own"). Admins, Accountants and every other role are unchanged.
Everything is a SQL condition (no Python filtering), so list totals and pages stay right.
"""
from __future__ import annotations

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from app.models import Customer, CustomerPayment, Delivery, SalesOrder, User, Vehicle, VehicleLoading


def applies(db: Session, user: User) -> bool:
    from app.services import delivery_service, role_service
    if user is None or role_service.is_full_access(user):
        return False
    return delivery_service.is_delivery_partner(db, user) and role_service.data_scope(db, user) != "all"


def _order_ids_delivered_by(user: User):
    return select(Delivery.sales_order_id).where(
        Delivery.organization_id == user.organization_id, Delivery.delivery_partner_id == user.id,
        Delivery.sales_order_id.isnot(None))


def customer_condition(user: User):
    org = user.organization_id
    return or_(
        Customer.assigned_sales_officer_id == user.id,
        Customer.id.in_(select(Delivery.customer_id).where(
            Delivery.organization_id == org, Delivery.delivery_partner_id == user.id,
            Delivery.customer_id.isnot(None))),
        Customer.id.in_(select(SalesOrder.customer_id).where(
            SalesOrder.organization_id == org, SalesOrder.id.in_(_order_ids_delivered_by(user)))),
        Customer.id.in_(select(SalesOrder.customer_id).where(
            SalesOrder.organization_id == org, SalesOrder.assigned_delivery_partner_id == user.id)),
    )


def order_condition(user: User):
    return or_(
        SalesOrder.created_by == user.id,
        SalesOrder.salesperson_id == user.id,
        SalesOrder.assigned_delivery_partner_id == user.id,
        SalesOrder.id.in_(_order_ids_delivered_by(user)),
    )


def payment_condition(user: User):
    return or_(
        CustomerPayment.collected_by_user_id == user.id,
        CustomerPayment.order_id.in_(select(SalesOrder.id).where(
            SalesOrder.organization_id == user.organization_id, order_condition(user))),
    )


def vehicle_condition(user: User):
    org = user.organization_id
    return or_(
        Vehicle.default_driver_id == user.id,
        Vehicle.id.in_(select(Delivery.vehicle_id).where(
            Delivery.organization_id == org, Delivery.delivery_partner_id == user.id,
            Delivery.vehicle_id.isnot(None))),
        Vehicle.id.in_(select(VehicleLoading.vehicle_id).where(
            VehicleLoading.organization_id == org, VehicleLoading.delivery_partner_id == user.id,
            VehicleLoading.vehicle_id.isnot(None))),
    )


def _visible(db: Session, model, condition, record_id: str) -> bool:  # noqa: ANN001
    return bool(db.query(exists().where(model.id == record_id, condition)).scalar())


def sees_customer(db: Session, user: User, customer: Customer) -> bool:
    return _visible(db, Customer, customer_condition(user), customer.id)


def sees_order(db: Session, user: User, order: SalesOrder) -> bool:
    return _visible(db, SalesOrder, order_condition(user), order.id)


def sees_payment(db: Session, user: User, payment: CustomerPayment) -> bool:
    return _visible(db, CustomerPayment, payment_condition(user), payment.id)


def sees_vehicle(db: Session, user: User, vehicle: Vehicle) -> bool:
    return _visible(db, Vehicle, vehicle_condition(user), vehicle.id)
