import React, { useCallback, useEffect, useState } from "react";
import { Text, TextInput, View } from "react-native";
import { api, type Profile } from "../api";
import { useI18n } from "../i18n";
import { Button, Card, color, H1, Label, LangToggle, Muted, Notice, s, Screen, TopBar } from "../ui";

const money = (n: number) => `₹${(n / 100).toLocaleString("en-IN")}`;

export function PartnerMore({ section, onBack, onSignOut }: { section: "earnings" | "leave" | "profile"; onBack: () => void; onSignOut: () => void }) {
  const { t } = useI18n();
  const [collections, setCollections] = useState<Awaited<ReturnType<typeof api.collections>> | null>(null);
  const [leaves, setLeaves] = useState<Awaited<ReturnType<typeof api.leaves>> | null>(null);
  const [profile, setProfile] = useState<Profile | null>(null);
  const [name, setName] = useState("");
  const [city, setCity] = useState("");
  const [bio, setBio] = useState("");
  const [from, setFrom] = useState("");
  const [until, setUntil] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    if (section === "earnings") setCollections(await api.collections());
    if (section === "leave") setLeaves(await api.leaves());
    if (section === "profile") {
      const p = await api.me(); setProfile(p); setName(p.display_name); setCity(p.city); setBio(p.bio || "");
    }
  }, [section]);
  useEffect(() => { void load().catch((e) => setError(e instanceof Error ? e.message : t("retry"))); }, [load, t]);
  const run = async (fn: () => Promise<unknown>, success: string) => {
    setBusy(true); setError(""); setNotice("");
    try { await fn(); await load(); setNotice(success); }
    catch (e) { setError(e instanceof Error ? e.message : t("retry")); }
    finally { setBusy(false); }
  };
  const input = (label: string, value: string, onChangeText: (v: string) => void, placeholder = "") =>
    <View style={{ gap: 5 }}><Label>{label}</Label><TextInput accessibilityLabel={label} value={value}
      onChangeText={onChangeText} placeholder={placeholder} style={s.input} /></View>;

  return <Screen header={<TopBar title={t("appName")} right={<LangToggle />} />}>
    <Button title={`← ${t("back")}`} kind="ghost" onPress={onBack} />
    {error ? <Notice tone="error" text={error} /> : null}{notice ? <Notice text={notice} /> : null}
    {section === "earnings" && <><H1>Collections and earnings</H1>
      <Card><Label>This month collected directly from customers</Label>
        <Text style={{ fontSize: 30, fontWeight: "900", color: color.wine }}>{money(collections?.totals.ALL || 0)}</Text>
        <Muted>Cash {money(collections?.totals.CASH || 0)} · UPI {money(collections?.totals.UPI || 0)} · {collections?.jobs || 0} jobs</Muted>
        <Button title="Download collections statement" kind="secondary" busy={busy}
          onPress={() => void run(api.openStatement, "Statement opened.")} /></Card>
      {(collections?.rows || []).map((row) => <Card key={row.id}><Label>{row.service}</Label>
        <Muted>{row.booking_reference} · {row.date} · {row.method}</Muted>
        <Text style={{ color: color.ink, fontWeight: "800" }}>{money(row.amount_paise)}</Text></Card>)}
    </>}
    {section === "leave" && <><H1>Leave requests</H1><Card>
      <Muted>Request future time off. Admin will review it.</Muted>
      {input("From date", from, setFrom, "YYYY-MM-DD")}{input("To date", until, setUntil, "YYYY-MM-DD")}
      {input("Reason", reason, setReason)}
      <Button title="Request leave" busy={busy} disabled={!from || !until}
        onPress={() => void run(() => api.requestLeave(new Date(`${from}T09:00:00`).toISOString(),
          new Date(`${until}T18:00:00`).toISOString(), reason), "Leave request sent.")} />
    </Card>{(leaves?.results || []).map((leave) => <Card key={leave.id}>
      <Label>{leave.status}</Label><Muted>{new Date(leave.start_at).toLocaleDateString("en-IN")} – {new Date(leave.end_at).toLocaleDateString("en-IN")}</Muted>
      <Muted>{leave.reason}</Muted></Card>)}</>}
    {section === "profile" && <><H1>Partner profile</H1><Card>
      <Muted>ID: {profile?.partner_id || "Pending"} · {profile?.phone_e164 || ""}</Muted>
      {input("Name", name, setName)}{input("City", city, setCity)}{input("About / skills", bio, setBio)}
      <Button title="Save profile" busy={busy} disabled={!name.trim() || !city.trim()}
        onPress={() => void run(() => api.updateProfile({ display_name: name.trim(), city: city.trim(), bio: bio.trim() }), "Profile saved.")} />
      <Label>Verification: {profile?.verification_status || ""}</Label>
      {(profile?.documents || []).map((doc) => <Muted key={doc.id}>{doc.kind.replaceAll("_", " ")}: {doc.status}</Muted>)}
      <Button title={t("signOut")} kind="ghost" onPress={onSignOut} />
    </Card></>}
  </Screen>;
}
