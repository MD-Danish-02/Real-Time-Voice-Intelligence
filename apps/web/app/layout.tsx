import './globals.css';
import './porcelain.css';
import type { Metadata } from 'next';
import localFont from 'next/font/local';
import { AuthProvider } from '@/lib/auth-context';

const inter = localFont({ src: '../public/fonts/Inter-Variable.ttf', display: 'swap', variable: '--font-sans' });

export const metadata: Metadata = {
  title: 'VVnT SeQuor — Voice Assistant',
  description: 'Connect your CRM, add your knowledge, and let your AI voice agent handle the rest.',
};

export default function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return (
    <html lang="en">
      <body className={`${inter.className} ${inter.variable}`}>
        <AuthProvider>{children}</AuthProvider>
      </body>
    </html>
  );
}
