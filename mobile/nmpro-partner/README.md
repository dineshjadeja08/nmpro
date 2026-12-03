# NMPRO Partner

The NammaPros technician app (React Native, Expo SDK 58, TypeScript). Backend: the NammaPros Django API in
`services/api`, signed in with bearer tokens.

This folder is kept outside the npm workspaces (`apps/*`) on purpose, so the websites' installs and the
Netlify build are not affected by React Native.

## What it does today

- **Sign in** with mobile OTP (approved partners with app access).
- **Join**: About you (OTP, services, city, areas) → Documents (Aadhaar front/back, PAN, photo) → Admin KYC review
  → ₹6,000 first payment (₹4,500 wallet credit + ₹1,500 nonrefundable deposit) → Admin partner ID activation.
- **Wallet**: Razorpay top-ups after activation; lead and job charges are shown before acceptance and recorded in history.
- **Jobs**: Nearby service-area offers with a ringing pop-up and native push; one unfinished assignment at a time.
  The partner marks travel and arrival, verifies the customer's start OTP, inspects, quotes when needed,
  records cash or payment to their own UPI, and completes the job.
- **Records**: Monthly direct collections and PDF statement, issued customer invoices, leave requests, and profile.
- English and Tamil.

## Run it

```bash
cd mobile/nmpro-partner
npm install
npx expo start            # scan the QR code with Expo Go, or press a / i for an emulator
npx expo start --web      # quick check in a browser
```

The app talks to `https://nmpro.onrender.com` by default (`app.json` → `expo.extra.apiBaseUrl`). To use a local
API, create `.env.local` (not committed) with:

```
EXPO_PUBLIC_API_BASE_URL=http://<your-computer-ip>:8000
```

A phone cannot reach `localhost` on your computer; use the computer's network IP.

For native job alerts, build with EAS and configure the Expo project ID and Android FCM / iOS APNs credentials.
The app reads `Constants.easConfig.projectId` from the build, or `EXPO_PUBLIC_EAS_PROJECT_ID` during development.
Set `PUSH_PROVIDER=EXPO` on the API. Native push delivery requires a real device and a development or store build.
When a partner goes online, the app asks for notification and foreground location permission, registers the push
token, and refreshes their position every five minutes while open. The server uses a recent position within
`PARTNER_OFFER_RADIUS_KM`; service-area matching remains the fallback if position is unavailable.

## Ringtone

`assets/sounds/job_alert.wav` rings in the app and is the sound of the Android "Job alerts" notification
channel. Replace that file (same name) to change it. Custom notification sounds need a development or
store build; Expo Go plays the default sound.

## Release setup still required

- Add the Expo project and push credentials, then verify delivery with the app closed on Android and iOS.
- Configure customer SMS/WhatsApp assignment templates, test direct collection and invoice issuance in staging.
- Produce and test signed store builds.
