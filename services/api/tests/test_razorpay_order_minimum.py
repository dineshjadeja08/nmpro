from unittest.mock import patch

import pytest
from django.test import override_settings

from domains.payments.providers.razorpay import RazorpayProvider


@override_settings(RAZORPAY_ENABLED=True, RAZORPAY_KEY_ID="rzp_test_example", RAZORPAY_KEY_SECRET="example")
def test_razorpay_order_rejects_amounts_below_one_rupee():
    with patch("domains.payments.providers.razorpay.razorpay.Client") as client:
        provider = RazorpayProvider()

        with pytest.raises(ValueError, match="100 paise"):
            provider.create_order(99, "receipt-1")

        client.return_value.order.create.assert_not_called()
        provider.create_order(100, "receipt-2")
        client.return_value.order.create.assert_called_once_with(data={
            "amount": 100, "currency": "INR", "receipt": "receipt-2", "partial_payment": False,
        })
