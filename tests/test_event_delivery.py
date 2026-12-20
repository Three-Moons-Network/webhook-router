"""Events must be stored, or reported so that SQS retries them.

Uses a moto DynamoDB table: a mocked table would accept values that the real one rejects.
"""

from __future__ import annotations

import importlib
import json
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

from src import router

PROCESSORS = ["stripe", "shopify", "github", "generic"]


@pytest.fixture
def table():
    with mock_aws():
        yield boto3.resource("dynamodb", region_name="us-east-1").create_table(
            TableName="webhook-events",
            KeySchema=[
                {"AttributeName": "pk", "KeyType": "HASH"},
                {"AttributeName": "sk", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "pk", "AttributeType": "S"},
                {"AttributeName": "sk", "AttributeType": "S"},
            ],
            BillingMode="PAY_PER_REQUEST",
        )


def run(source: str, table: Any, *bodies: str) -> dict[str, Any]:
    """Send raw SQS bodies through a processor. Message ids are m0, m1, ..."""
    module = importlib.import_module(f"src.processors.{source}")
    records = [{"messageId": f"m{i}", "body": body} for i, body in enumerate(bodies)]
    with patch.object(module, "table", table):
        return module.lambda_handler({"Records": records}, None)


def message(source: str, event_type: str, payload: dict[str, Any]) -> str:
    return json.dumps(
        {
            "source": source,
            "event_type": event_type,
            "resource_id": "r1",
            "timestamp": 1234567890,
            "raw_payload": payload,
        }
    )


def stored(table: Any) -> dict[str, Any]:
    items = table.scan()["Items"]
    assert len(items) == 1
    return items[0]["processed_data"]


@pytest.mark.parametrize(
    ("event_type", "field"),
    [
        ("payment_intent.succeeded", "amount"),
        ("invoice.paid", "amount_paid"),
        ("charge.failed", "amount"),
    ],
)
def test_stripe_amounts_are_stored(table, event_type, field):
    """Stripe nests the resource under data.object and sends whole cents."""
    resource = {"id": "x1", field: 1999, "currency": "usd", "customer": "cus_1"}
    body = message("stripe", event_type, {"data": {"object": resource}})

    assert run("stripe", table, body) == {"batchItemFailures": []}

    data = stored(table)
    assert data["amount"] == Decimal("19.99")
    assert data["customer_id"] == "cus_1"


def test_shopify_order_total_is_stored(table):
    body = message("shopify", "orders/create", {"id": 1, "total_price": "99.99"})

    assert run("shopify", table, body) == {"batchItemFailures": []}
    assert stored(table)["total_price"] == Decimal("99.99")


def test_generic_payload_with_decimals_is_stored(table):
    body = message("generic", "reading", {"temperature": 21.5, "nested": [0.1]})

    assert run("generic", table, body) == {"batchItemFailures": []}
    assert stored(table)["data"] == {
        "temperature": Decimal("21.5"),
        "nested": [Decimal("0.1")],
    }


@pytest.mark.parametrize("source", PROCESSORS)
def test_only_the_failed_message_is_reported(table, source):
    """Lambda reads ``itemIdentifier``; any other key fails the whole batch."""
    events = {"stripe": "invoice.paid", "shopify": "orders/create", "github": "push"}
    good = message(source, events.get(source, "custom"), {})

    result = run(source, table, good, "not json", good)

    assert result == {"batchItemFailures": [{"itemIdentifier": "m1"}]}


@pytest.mark.parametrize("source", PROCESSORS)
def test_notification_sends_amounts_as_numbers(source):
    module = importlib.import_module(f"src.processors.{source}")
    with patch.object(module, "sns_client") as sns:
        module._send_sns_notification(source, "test", {"amount": Decimal("19.99")})

    assert json.loads(sns.publish.call_args.kwargs["Message"]) == {"amount": 19.99}


def test_shopify_orders_do_not_share_a_key():
    """Shopify sends no shop id header, so the order id identifies the event."""
    headers = {
        "x-shopify-topic": "orders/create",
        "x-shopify-shop-domain": "example.myshopify.com",
    }
    with (
        patch.object(router, "get_webhook_secret", return_value="secret"),
        patch.object(router, "validate_shopify_signature", return_value=True),
    ):
        events = [router.handle_shopify(json.dumps({"id": i}), headers) for i in (1, 2)]

    assert [event.resource_id for event in events] == ["1", "2"]


def test_generic_numeric_id_becomes_a_string():
    """SQS message attributes must be strings."""
    assert router.handle_generic(json.dumps({"id": 5}), {}).resource_id == "5"


def test_every_queue_enables_partial_batch_responses():
    """Without this setting Lambda ignores batchItemFailures and drops the messages."""
    terraform = Path(__file__).parents[1].joinpath("terraform/main.tf").read_text()
    mappings = terraform.split('resource "aws_lambda_event_source_mapping"')[1:]

    assert len(mappings) == len(PROCESSORS)
    for mapping in mappings:
        block = mapping.split("\n}")[0]
        assert 'function_response_types = ["ReportBatchItemFailures"]' in block
