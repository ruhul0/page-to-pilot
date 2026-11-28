import type { Metadata, Viewport } from "next";
import Script from "next/script";
import "./globals.css";

const assetVersion = "20261128-bounded-builds";

export const metadata: Metadata = {
  title: "Studio · Beyond the Pages",
  description: "Manage books, production, AI reviews and publishing."
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  themeColor: "#0b0e14"
};

export default function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  return (
    <html lang="en" data-type="software" suppressHydrationWarning>
      <head>
        <link rel="stylesheet" href={`/studio.css?v=${assetVersion}`} />
        <Script src={`/platform.js?v=${assetVersion}`} strategy="beforeInteractive" />
      </head>
      <body>
        {children}
        <Script src={`/studio.js?v=${assetVersion}`} strategy="afterInteractive" />
      </body>
    </html>
  );
}
