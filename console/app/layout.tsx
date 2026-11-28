import type { Metadata, Viewport } from "next";
import localFont from "next/font/local";
import "./globals.css";

// Atkinson Hyperlegible, self-hosted (SIL Open Font License, app/fonts/OFL.txt): built for legibility,
// and no build-time call to a font service.
const atkinson = localFont({
  src: [
    { path: "./fonts/atkinson-hyperlegible-latin-400-normal.woff2", weight: "400", style: "normal" },
    { path: "./fonts/atkinson-hyperlegible-latin-700-normal.woff2", weight: "700", style: "normal" },
  ],
  variable: "--font-body",
  display: "swap",
});

export const metadata: Metadata = {
  title: "Kestrel Ridge IT helpdesk: copilot demo",
  description:
    "Sign in as a fictitious employee, describe a problem, and watch the copilot check the company's systems before it answers.",
};

export const viewport: Viewport = { themeColor: "#1F3A4D" };

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className={atkinson.variable}>
      <body>{children}</body>
    </html>
  );
}
