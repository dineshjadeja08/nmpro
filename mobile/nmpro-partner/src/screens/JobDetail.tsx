import React, { useCallback, useEffect, useState } from "react";
import { Linking, Text, TextInput, View } from "react-native";
import { api, type Job } from "../api";
import { useI18n } from "../i18n";
import { Button, Card, color, H1, Label, LangToggle, Muted, Notice, s, Screen, TopBar } from "../ui";
import { when } from "./Home";

const money = (n: number) => `₹${(n / 100).toLocaleString("en-IN")}`;

export function JobDetail({ id, onBack }: { id: string; onBack: () => void }) {
  const { t, lang } = useI18n();
  const [job, setJob] = useState<Job | null>(null);
  const [due, setDue] = useState<Awaited<ReturnType<typeof api.collection>> | null>(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [otp, setOtp] = useState("");
  const [issue, setIssue] = useState("");
  const [diagnosis, setDiagnosis] = useState("");
  const [work, setWork] = useState("");
  const [quote, setQuote] = useState("");
  const [notes, setNotes] = useState("");
  const [method, setMethod] = useState<"CASH" | "UPI">("CASH");
  const [upiRef, setUpiRef] = useState("");

  const refresh = useCallback(async () => {
    const next = await api.job(id);
    setJob(next);
    setDue(next.status === "IN_PROGRESS" || next.status === "SERVICE_COMPLETED"
      ? await api.collection(id).catch(() => null) : null);
  }, [id]);
  useEffect(() => { void refresh().catch((e) => setError(e instanceof Error ? e.message : t("retry"))); }, [refresh, t]);
  const run = async (action: () => Promise<unknown>, message: string) => {
    setBusy(true); setError(""); setNotice("");
    try { await action(); await refresh(); setNotice(message); }
    catch (e) { setError(e instanceof Error ? e.message : t("retry")); }
    finally { setBusy(false); }
  };
  const field = (label: string, value: string, setValue: (v: string) => void, multiline = false) => <View style={{ gap: 5 }}>
    <Label>{label}</Label><TextInput accessibilityLabel={label} value={value} onChangeText={setValue} multiline={multiline}
      style={[s.input, multiline && { minHeight: 76, textAlignVertical: "top", paddingTop: 12 }]} /></View>;
  const mapsUrl = (j: Job) => {
    const { latitude, longitude } = j.address;
    const q = latitude != null && longitude != null ? `${latitude},${longitude}`
      : encodeURIComponent([j.address.line_1, j.address.locality, j.address.city, j.address.postal_code].filter(Boolean).join(", "));
    return `https://www.google.com/maps/dir/?api=1&destination=${q}`;
  };

  return <Screen header={<TopBar title={t("appName")} right={<LangToggle />} />}>
    <Button title={`← ${t("back")}`} kind="ghost" onPress={onBack} />
    {error ? <Notice tone="error" text={error} /> : null}{notice ? <Notice text={notice} /> : null}
    {!job ? <Muted>{t("loading")}</Muted> : <>
      <Card><Text style={{ fontWeight: "800", color: color.wine }}>{when(job.start_at, lang, t("today"))}</Text>
        <H1>{job.service}</H1><Muted>{job.package} · {job.booking_reference}</Muted>
        <Label>Status: {job.status.replaceAll("_", " ")}</Label></Card>
      <Card><Label>{t("customer")}</Label><Text style={{ color: color.ink }}>{job.customer.name}</Text>
        <Label>{t("address")}</Label><Text style={{ color: color.ink }}>{[job.address.line_1, job.address.locality, job.address.city, job.address.postal_code].filter(Boolean).join(", ")}</Text>
        {job.problem_description ? <Muted>{job.problem_description}</Muted> : null}
        <View style={{ flexDirection: "row", gap: 8 }}>
          <Button title={`📞 ${t("call")}`} kind="secondary" style={{ flex: 1 }} onPress={() => void Linking.openURL(`tel:${job.customer.phone}`)} />
          <Button title={`🧭 ${t("navigate")}`} kind="secondary" style={{ flex: 1 }} onPress={() => void Linking.openURL(mapsUrl(job))} />
        </View></Card>
      {job.status === "ASSIGNED" && <Card><Button title="On my way" busy={busy} onPress={() => void run(() => api.jobAction(id, "en-route"), "Customer notified.")} /></Card>}
      {job.status === "EN_ROUTE" && <Card><Button title="I have arrived" busy={busy} onPress={() => void run(() => api.jobAction(id, "arrived"), "Arrival recorded.")} /></Card>}
      {job.status === "ARRIVED" && <Card><Label>Customer start OTP</Label><Muted>Ask the customer for the 4-digit code shown in their booking.</Muted>
        <TextInput accessibilityLabel="Customer start OTP" value={otp} onChangeText={setOtp} maxLength={4} keyboardType="number-pad" style={s.input} />
        <Button title="Verify OTP and start inspection" busy={busy} disabled={otp.length !== 4}
          onPress={() => void run(() => api.jobAction(id, "start-inspection", { otp }), "OTP verified.")} /></Card>}
      {job.status === "INSPECTING" && <Card><Label>Inspection</Label>
        {job.inspection ? <><Muted>Issue: {job.inspection.reported_issue}</Muted><Muted>Diagnosis: {job.inspection.diagnosis}</Muted></> : <>
          {field("Reported issue", issue, setIssue, true)}{field("Diagnosis", diagnosis, setDiagnosis, true)}
          {field("Recommended work", work, setWork, true)}
          <Button title="Save inspection" busy={busy} disabled={!issue.trim() || !diagnosis.trim() || !work.trim()}
            onPress={() => void run(() => api.inspect(id, { reported_issue: issue.trim(), diagnosis: diagnosis.trim(), work_recommended: work.trim() }), "Inspection saved.")} />
        </>}
        {job.inspection && job.pricing_model === "FIXED_PRICE" && <Button title="Start work" busy={busy} onPress={() => void run(() => api.jobAction(id, "start-work"), "Work started.")} />}
        {job.inspection && job.pricing_model !== "FIXED_PRICE" && <>
          <Muted>Send a quotation for customer approval before work.</Muted>
          <TextInput accessibilityLabel="Quotation amount in rupees" placeholder="Labour amount in ₹" value={quote} onChangeText={setQuote} keyboardType="decimal-pad" style={s.input} />
          <Button title="Send quotation" busy={busy} disabled={!Number.isFinite(Number(quote)) || Number(quote) <= 0}
            onPress={() => void run(() => api.quote(id, Math.round(Number(quote) * 100)), "Quotation sent.")} />
        </>}
      </Card>}
      {job.status === "AWAITING_QUOTATION_APPROVAL" && <Card><Muted>Waiting for customer approval.</Muted>
        {job.quotations?.some((q) => q.status === "APPROVED") && <Button title="Start approved work" busy={busy}
          onPress={() => void run(() => api.jobAction(id, "start-work"), "Work started.")} />}
        <Button title="Check approval" kind="secondary" busy={busy} onPress={() => void run(refresh, "Status refreshed.")} /></Card>}
      {job.status === "IN_PROGRESS" && <Card><Label>Collect payment directly from customer</Label>
        <Muted>{due ? `Amount due: ${money(due.total_due_paise)}` : "Checking amount due…"}</Muted>
        {due && due.total_due_paise > 0 && <><View style={{ flexDirection: "row", gap: 8 }}>
          <Button title="Cash" kind={method === "CASH" ? "primary" : "ghost"} style={{ flex: 1 }} onPress={() => setMethod("CASH")} />
          <Button title="My UPI" kind={method === "UPI" ? "primary" : "ghost"} style={{ flex: 1 }} onPress={() => setMethod("UPI")} />
        </View>{method === "UPI" && field("UPI reference (optional)", upiRef, setUpiRef)}
          <Muted>Take payment yourself, then record it here. The app does not charge the customer.</Muted>
          <Button title={`Record ${money(due.total_due_paise)} collected`} busy={busy}
            onPress={() => void run(() => api.recordCollection(id, due.total_due_paise, method, upiRef), "Payment recorded.")} /></>}
        {due && due.total_due_paise === 0 && <>{field("Work completion notes", notes, setNotes, true)}
          <Button title="Mark job complete" busy={busy} disabled={!notes.trim()}
            onPress={() => void run(() => api.completeJob(id, ["Service completed"], notes.trim()), "Job completed. You can receive new offers.")} /></>}
      </Card>}
      {job.status === "SERVICE_COMPLETED" && <Card><H1>Job completed</H1><Muted>Payment and work status are recorded.</Muted>
        {job.invoice_available && <Button title="Open customer invoice" kind="secondary" onPress={() => void run(() => api.openInvoice(id), "Invoice opened.")} />}
      </Card>}
    </>}
  </Screen>;
}
