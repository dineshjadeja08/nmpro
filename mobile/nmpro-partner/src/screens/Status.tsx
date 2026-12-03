import React, { useState } from "react";
import { Text } from "react-native";
import { api, type JoiningFee } from "../api";
import { RazorpayCheckout } from "../components/RazorpayCheckout";
import type { PaymentResult } from "../components/RazorpayCheckout.native";
import { useI18n } from "../i18n";
import { Button, Card, color, H1, LangToggle, Muted, Notice, Screen, Steps, TopBar } from "../ui";

const rupees = (paise: number) => `₹${(paise / 100).toLocaleString("en-IN")}`;

export function FeeScreen({ fee, firstJoin, onRefresh, onSignOut, busy }: {
  fee: JoiningFee; firstJoin: boolean; onRefresh: () => void; onSignOut: () => void; busy: boolean;
}) {
  const { t } = useI18n();
  const [order, setOrder] = useState<{ order_id: string; key_id: string; amount_paise: number; currency: string } | null>(null);
  const [paying, setPaying] = useState(false);
  const [error, setError] = useState("");
  const startPayment = async () => {
    setPaying(true); setError("");
    try { setOrder(await api.paymentOrder()); }
    catch (e) { setError(e instanceof Error ? e.message : t("retry")); }
    finally { setPaying(false); }
  };
  const finishPayment = async (result: PaymentResult) => {
    setOrder(null); setPaying(true);
    try { await api.verifyPayment(result); onRefresh(); }
    catch (e) { setError(e instanceof Error ? e.message : t("retry")); }
    finally { setPaying(false); }
  };
  return (
    <Screen header={<TopBar title={t("appName")} right={<LangToggle />} />}>
      {firstJoin && <Card><Steps step={4} /></Card>}
      <Card>
        <H1>{t("feeTitle")}</H1>
        <Muted>{t("feeHint")}</Muted>
        <Text style={{ fontSize: 40, fontWeight: "900", color: color.wine }}>{rupees(fee.amount_paise)}</Text>
        <Muted>{rupees(fee.wallet_credit_paise)} {t("walletCredit")} + {rupees(fee.nonrefundable_deposit_paise)} {t("depositLabel")}</Muted>
        <Muted>{t("walletChargeNotice")}</Muted>
        {error ? <Notice tone="error" text={error} /> : null}
        {fee.online_available ? <Button title={`${t("payNow")} ${rupees(fee.amount_paise)}`} busy={paying} onPress={() => void startPayment()} />
          : <Notice tone="warn" text={t("feeOffline")} />}
        <Button title={t("checkAgain")} kind="secondary" busy={busy} onPress={onRefresh} />
        <Button title={t("signOut")} kind="ghost" onPress={onSignOut} />
      </Card>
      {order && <RazorpayCheckout order={order} onSuccess={(result) => void finishPayment(result)} onDismiss={() => setOrder(null)} />}
    </Screen>
  );
}

/** Step 4, and any other "jobs are locked" state (with the server's own reason). */
export function ReviewScreen({ inReview, note, onRefresh, onSignOut, busy }: {
  inReview: boolean; note: string; onRefresh: () => void; onSignOut: () => void; busy: boolean;
}) {
  const { t } = useI18n();
  return (
    <Screen header={<TopBar title={t("appName")} right={<LangToggle />} />}>
      {inReview && <Card><Steps step={3} /></Card>}
      <Card>
        <Text style={{ fontSize: 44, textAlign: "center" }}>{inReview ? "⏳" : "🔒"}</Text>
        <H1>{inReview ? t("reviewTitle") : t("appName")}</H1>
        <Muted>{inReview ? t("reviewHint") : note}</Muted>
        {inReview && note ? <Muted>{note}</Muted> : null}
        <Button title={t("checkAgain")} kind="secondary" busy={busy} onPress={onRefresh} />
        <Button title={t("signOut")} kind="ghost" onPress={onSignOut} />
      </Card>
    </Screen>
  );
}
