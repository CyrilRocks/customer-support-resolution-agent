"""Seed synthetic customers, orders, itemized products, returns, shipments, and tickets."""

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.db.models import Customer, Order, OrderItem, ReturnRecord, Shipment, Ticket
from app.db.session import SessionLocal, init_db
from app.policies.rag import ingest_policy_catalog


def seed_all(db: Session) -> dict[str, int]:
    """Idempotently populate a realistic synthetic electronics retail dataset."""
    now = datetime.now(timezone.utc)

    customers = [
        Customer(
            id="cust_alice",
            external_auth_subject="auth|alice_chen",
            name="Alice Chen",
            email="alice.chen@example.com",
            tier="vip",
        ),
        Customer(
            id="cust_bob",
            external_auth_subject="auth|bob_patel",
            name="Bob Patel",
            email="bob.patel@example.com",
            tier="standard",
        ),
        Customer(
            id="cust_carol",
            external_auth_subject="auth|carol_diaz",
            name="Carol Diaz",
            email="carol.diaz@example.com",
            tier="standard",
        ),
        Customer(
            id="cust_dave",
            external_auth_subject="auth|dave_kim",
            name="Dave Kim",
            email="dave.kim@example.com",
            tier="vip",
        ),
    ]
    for c in customers:
        if db.get(Customer, c.id) is None:
            db.add(c)

    orders = [
        # 1. Eligible return passed inspection (Demo A)
        Order(
            id="ord_1001",
            customer_id="cust_alice",
            status="delivered",
            currency="USD",
            paid_amount_minor=24900,
            payment_reference="pay_tx_1001",
            payment_status="captured",
            shipping_address_summary="742 Evergreen Terrace, Austin, TX",
            delivered_at=now - timedelta(days=10),
        ),
        # 2. Return in transit, NOT yet received -> Ineligible right now (Demo B)
        Order(
            id="ord_1002",
            customer_id="cust_alice",
            status="delivered",
            currency="USD",
            paid_amount_minor=14900,
            payment_reference="pay_tx_1002",
            payment_status="captured",
            shipping_address_summary="742 Evergreen Terrace, Austin, TX",
            delivered_at=now - timedelta(days=8),
        ),
        # 3. Outside 30-day return window (delivered 45 days ago) -> Ineligible for cash refund
        Order(
            id="ord_1003",
            customer_id="cust_bob",
            status="delivered",
            currency="USD",
            paid_amount_minor=39900,
            payment_reference="pay_tx_1003",
            payment_status="captured",
            shipping_address_summary="118 Market St, San Francisco, CA",
            delivered_at=now - timedelta(days=45),
        ),
        # 4. In-transit shipment status query
        Order(
            id="ord_1004",
            customer_id="cust_bob",
            status="shipped",
            currency="USD",
            paid_amount_minor=18900,
            payment_reference="pay_tx_1004",
            payment_status="captured",
            shipping_address_summary="118 Market St, San Francisco, CA",
            delivered_at=None,
        ),
        # 5. Low-value damaged accessory ($19.99) -> returnless refund eligible
        Order(
            id="ord_1005",
            customer_id="cust_carol",
            status="delivered",
            currency="USD",
            paid_amount_minor=1999,
            payment_reference="pay_tx_1005",
            payment_status="captured",
            shipping_address_summary="450 Pine Ave, Seattle, WA",
            delivered_at=now - timedelta(days=3),
        ),
        # 6. Multi-item order for partial return ($299 monitor + $49 stand = $348)
        Order(
            id="ord_1006",
            customer_id="cust_carol",
            status="delivered",
            currency="USD",
            paid_amount_minor=34800,
            payment_reference="pay_tx_1006",
            payment_status="captured",
            shipping_address_summary="450 Pine Ave, Seattle, WA",
            delivered_at=now - timedelta(days=12),
        ),
        # 7. High-value damaged laptop ($1,299) -> requires senior escalation (> $500)
        Order(
            id="ord_1007",
            customer_id="cust_dave",
            status="delivered",
            currency="USD",
            paid_amount_minor=129900,
            payment_reference="pay_tx_1007",
            payment_status="captured",
            shipping_address_summary="900 Broadway, New York, NY",
            delivered_at=now - timedelta(days=2),
        ),
        # 8. Already refunded order -> duplicate refund prevention
        Order(
            id="ord_1008",
            customer_id="cust_dave",
            status="refunded",
            currency="USD",
            paid_amount_minor=8900,
            payment_reference="pay_tx_1008",
            payment_status="refunded",
            shipping_address_summary="900 Broadway, New York, NY",
            delivered_at=now - timedelta(days=15),
        ),
        # 9. Stalled shipment (> 5 days past ETA) -> Escalate carrier ops
        Order(
            id="ord_1009",
            customer_id="cust_alice",
            status="shipped",
            currency="USD",
            paid_amount_minor=21500,
            payment_reference="pay_tx_1009",
            payment_status="captured",
            shipping_address_summary="742 Evergreen Terrace, Austin, TX",
            delivered_at=None,
        ),
        # 10. Failed inspection return -> Escalate human reviewer
        Order(
            id="ord_1010",
            customer_id="cust_bob",
            status="delivered",
            currency="USD",
            paid_amount_minor=27900,
            payment_reference="pay_tx_1010",
            payment_status="captured",
            shipping_address_summary="118 Market St, San Francisco, CA",
            delivered_at=now - timedelta(days=14),
        ),
        # 11. Mid-value damaged headset ($129) -> replacement approval eligible
        Order(
            id="ord_1011",
            customer_id="cust_alice",
            status="delivered",
            currency="USD",
            paid_amount_minor=12900,
            payment_reference="pay_tx_1011",
            payment_status="captured",
            shipping_address_summary="742 Evergreen Terrace, Austin, TX",
            delivered_at=now - timedelta(days=4),
        ),
    ]
    for o in orders:
        if db.get(Order, o.id) is None:
            db.add(o)

    items = [
        OrderItem(
            id="item_1001_1",
            order_id="ord_1001",
            product_id="prod_anc_headphones",
            product_name="VoltSound Pro ANC Headphones",
            category="audio",
            quantity=1,
            paid_amount_minor=24900,
        ),
        OrderItem(
            id="item_1002_1",
            order_id="ord_1002",
            product_id="prod_mech_kbd",
            product_name="TactileKey 75 Wireless Keyboard",
            category="peripherals",
            quantity=1,
            paid_amount_minor=14900,
        ),
        OrderItem(
            id="item_1003_1",
            order_id="ord_1003",
            product_id="prod_smartwatch",
            product_name="PulseWatch OLED Series 4",
            category="wearables",
            quantity=1,
            paid_amount_minor=39900,
        ),
        OrderItem(
            id="item_1004_1",
            order_id="ord_1004",
            product_id="prod_webcam_4k",
            product_name="ClearCam 4K Studio Webcam",
            category="video",
            quantity=1,
            paid_amount_minor=18900,
        ),
        OrderItem(
            id="item_1005_1",
            order_id="ord_1005",
            product_id="prod_usbc_hub",
            product_name="VoltLink 7-in-1 USB-C Hub",
            category="accessories",
            quantity=1,
            paid_amount_minor=1999,
        ),
        OrderItem(
            id="item_1006_1",
            order_id="ord_1006",
            product_id="prod_monitor_27",
            product_name="ViewSharp 27\" 4K Monitor",
            category="displays",
            quantity=1,
            paid_amount_minor=29900,
        ),
        OrderItem(
            id="item_1006_2",
            order_id="ord_1006",
            product_id="prod_monitor_stand",
            product_name="ErgoArm Aluminum Monitor Stand",
            category="accessories",
            quantity=1,
            paid_amount_minor=4900,
        ),
        OrderItem(
            id="item_1007_1",
            order_id="ord_1007",
            product_id="prod_ultrabook_14",
            product_name="VoltBook Air 14 M3 Laptop",
            category="laptops",
            quantity=1,
            paid_amount_minor=129900,
        ),
        OrderItem(
            id="item_1008_1",
            order_id="ord_1008",
            product_id="prod_earbuds",
            product_name="VoltBuds Mini Wireless",
            category="audio",
            quantity=1,
            paid_amount_minor=8900,
            refunded_amount_minor=8900,
        ),
        OrderItem(
            id="item_1009_1",
            order_id="ord_1009",
            product_id="prod_ssd_2tb",
            product_name="FlashVault 2TB NVMe SSD",
            category="storage",
            quantity=1,
            paid_amount_minor=21500,
        ),
        OrderItem(
            id="item_1010_1",
            order_id="ord_1010",
            product_id="prod_speaker_bar",
            product_name="CinemaBar Compact Soundbar",
            category="audio",
            quantity=1,
            paid_amount_minor=27900,
        ),
        OrderItem(
            id="item_1011_1",
            order_id="ord_1011",
            product_id="prod_gaming_headset",
            product_name="VoltAudio Spatial Gaming Headset",
            category="audio",
            quantity=1,
            paid_amount_minor=12900,
        ),
    ]
    for item in items:
        if db.get(OrderItem, item.id) is None:
            db.add(item)

    returns = [
        ReturnRecord(
            id="ret_1001",
            order_id="ord_1001",
            order_item_id="item_1001_1",
            rma_code="RMA-1001",
            status="received",
            received_at=now - timedelta(days=3),
            inspection_status="passed",
            inspection_notes="Original box, cable, and earpads verified intact.",
            carrier="UPS",
        ),
        ReturnRecord(
            id="ret_1002",
            order_id="ord_1002",
            order_item_id="item_1002_1",
            rma_code="RMA-1002",
            status="in_transit",
            received_at=None,
            inspection_status="pending",
            inspection_notes="Carrier scan in Memphis hub.",
            carrier="FedEx",
        ),
        ReturnRecord(
            id="ret_1006",
            order_id="ord_1006",
            order_item_id="item_1006_2",
            rma_code="RMA-1006",
            status="received",
            received_at=now - timedelta(days=2),
            inspection_status="passed",
            inspection_notes="Monitor stand returned unopened; monitor kept by customer.",
            carrier="UPS",
        ),
        ReturnRecord(
            id="ret_1010",
            order_id="ord_1010",
            order_item_id="item_1010_1",
            rma_code="RMA-1010",
            status="received",
            received_at=now - timedelta(days=1),
            inspection_status="failed",
            inspection_notes="Cracked enclosure and missing power adapter.",
            carrier="UPS",
        ),
    ]
    for r in returns:
        if db.get(ReturnRecord, r.id) is None:
            db.add(r)

    shipments = [
        Shipment(
            id="ship_1001",
            order_id="ord_1001",
            carrier="UPS",
            tracking_number="1Z999AA10123456784",
            status="delivered",
            estimated_delivery_at=now - timedelta(days=10),
            delivered_at=now - timedelta(days=10),
            last_event="Delivered to front porch - Austin, TX",
        ),
        Shipment(
            id="ship_1004",
            order_id="ord_1004",
            carrier="FedEx",
            tracking_number="789456123012",
            status="in_transit",
            estimated_delivery_at=now + timedelta(days=2),
            delivered_at=None,
            last_event="Departed Oakland Sort Facility - En route to San Francisco, CA",
        ),
        Shipment(
            id="ship_1009",
            order_id="ord_1009",
            carrier="USPS",
            tracking_number="94001118992238471029",
            status="exception",
            estimated_delivery_at=now - timedelta(days=7),
            delivered_at=None,
            last_event="Weather / label scan exception - no movement for 7 days",
        ),
    ]
    for s in shipments:
        if db.get(Shipment, s.id) is None:
            db.add(s)

    tickets = [
        Ticket(
            id="tkt_demo_1001",
            customer_id="cust_alice",
            order_id="ord_1001",
            category="refund_request",
            priority="normal",
            status="open",
            summary="Returned VoltSound Pro ANC Headphones (ord_1001) last week, awaiting refund.",
        ),
        Ticket(
            id="tkt_demo_1004",
            customer_id="cust_bob",
            order_id="ord_1004",
            category="order_status",
            priority="normal",
            status="open",
            summary="Where is my ClearCam 4K Studio Webcam order ord_1004?",
        ),
    ]
    for t in tickets:
        if db.get(Ticket, t.id) is None:
            db.add(t)

    db.commit()
    policy_counts = ingest_policy_catalog(db)
    return {
        "customers": len(customers),
        "orders": len(orders),
        "returns": len(returns),
        "shipments": len(shipments),
        "policies": policy_counts["documents"],
        "policy_chunks": policy_counts["chunks"],
    }


if __name__ == "__main__":
    init_db()
    with SessionLocal() as session:
        counts = seed_all(session)
        print("Seeded ResolveGuard database:", counts)
