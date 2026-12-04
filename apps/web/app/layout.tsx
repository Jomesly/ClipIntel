import type { Metadata } from 'next';
import './globals.css';
export const metadata: Metadata = {title:'ClipIntel · Creator workspace',description:'Local creator and source management'};
export default function RootLayout({children}:Readonly<{children:React.ReactNode}>) {
  return <html lang="en"><body>{children}</body></html>;
}
