import React, { useEffect } from "react";
import type { PaymentResult } from "./RazorpayCheckout.native";

declare global {
  interface Window {
    Razorpay?: new (options: Record<string, unknown>) => { open: () => void };
  }
}

export function RazorpayCheckout({ order, onSuccess, onDismiss }: {
  order: { order_id: string; key_id: string; amount_paise: number; currency: string };
  onSuccess: (result: PaymentResult) => void;
  onDismiss: () => void;
}) {
  useEffect(() => {
    let active = true;
    const script = document.createElement("script");
    script.src = "https://checkout.razorpay.com/v1/checkout.js";
    script.onload = () => {
      if (!active) return;
      if (!window.Razorpay) { onDismiss(); return; }
      new window.Razorpay({
        key: order.key_id, order_id: order.order_id,
        amount: order.amount_paise, currency: order.currency, name: "NammaPros",
        handler: onSuccess,
        modal: { ondismiss: onDismiss },
      }).open();
    };
    script.onerror = onDismiss;
    document.body.appendChild(script);
    return () => { active = false; script.remove(); };
  }, [order.order_id]);
  return null;
}
