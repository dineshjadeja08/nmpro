import React from "react";
import { Modal, View } from "react-native";
import { WebView } from "react-native-webview";

export type PaymentResult = {
  razorpay_order_id: string;
  razorpay_payment_id: string;
  razorpay_signature: string;
};

export function RazorpayCheckout({ order, onSuccess, onDismiss }: {
  order: { order_id: string; key_id: string; amount_paise: number; currency: string };
  onSuccess: (result: PaymentResult) => void;
  onDismiss: () => void;
}) {
  const options = JSON.stringify({
    key: order.key_id,
    order_id: order.order_id,
    amount: order.amount_paise,
    currency: order.currency,
    name: "NammaPros",
  }).replace(/</g, "\\u003c");
  const html = `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"></head><body>
    <script src="https://checkout.razorpay.com/v1/checkout.js"></script>
    <script>
      var options = ${options};
      options.handler = function (result) { window.ReactNativeWebView.postMessage(JSON.stringify({type:'success', result:result})); };
      options.modal = { ondismiss: function () { window.ReactNativeWebView.postMessage(JSON.stringify({type:'dismiss'})); } };
      try { new Razorpay(options).open(); }
      catch (error) { window.ReactNativeWebView.postMessage(JSON.stringify({type:'error'})); }
    </script></body></html>`;
  return <Modal visible animationType="slide" onRequestClose={onDismiss}>
    <View style={{ flex: 1 }}>
      <WebView
        originWhitelist={["*"]}
        source={{ html, baseUrl: "https://checkout.razorpay.com" }}
        javaScriptEnabled
        domStorageEnabled
        onMessage={(event) => {
          try {
            const message = JSON.parse(event.nativeEvent.data);
            if (message.type === "success") onSuccess(message.result);
            else onDismiss();
          } catch { onDismiss(); }
        }}
        onError={onDismiss}
      />
    </View>
  </Modal>;
}
