'use client';

import Image from 'next/image';
import { useEffect, useRef } from 'react';

export function AcousticMark({ size = 28 }: { size?: number }) {
  return (
    <svg className="acoustic-mark" width={size} height={size} viewBox="0 0 40 40" fill="none" aria-hidden="true">
      <circle cx="20" cy="20" r="17" />
      <path d="M8 20h4l3-8 5 16 5-18 4 10h3" />
    </svg>
  );
}

export function AcousticRibbon() {
  return (
    <svg className="acoustic-ribbon" viewBox="0 0 420 48" fill="none" aria-hidden="true">
      <path d="M2 25h44l9-14 13 29 15-36 17 34 13-21 11 8h39l9-9 11 18 13-29 14 28 12-17 10 9h43l10-12 12 24 12-31 15 27 11-16 11 8h44" />
    </svg>
  );
}

export function JadeSculpture() {
  return (
    <div className="jade-sculpture" aria-hidden="true">
      <Image src="/jade-acoustic.webp" alt="" width={480} height={480} priority />
    </div>
  );
}

export function Wordmark() {
  return <span className="porcelain-wordmark"><AcousticMark size={29} /><span><strong>VoxAI</strong><small>Voice Intelligence OS</small></span></span>;
}

const providerAssets: Record<string, string> = {
  google: '/googlesheets.svg',
  googlesheets: '/googlesheets.svg',
  hubspot: '/hubspot.svg',
  salesforce: '/salesforce.svg',
  zoho: '/zoho.svg',
  pipedrive: '/pipedrive.svg',
  excel: '/microsoftexcel.svg',
  microsoft_excel: '/microsoftexcel.svg',
  plivo: '/plivo.svg',
};

export function ProviderLogo({ name }: { name: string }) {
  const key = name.toLowerCase().replace(/[\s-]+/g, '_');
  const src = providerAssets[key] ?? providerAssets[key.replaceAll('_', '')];
  return src
    ? <Image className="provider-logo" src={src} alt={`${name} logo`} width={24} height={24} />
    : <span className="provider-logo-fallback" aria-hidden="true">{name.slice(0, 1).toUpperCase()}</span>;
}

export function SummaryBars({
  items,
}: {
  items: Array<{ label: string; value: number; gold?: boolean }>;
}) {
  const maximum = Math.max(1, ...items.map(({ value }) => value));
  return (
    <div className="summary-bars">
      {items.map(({ label, value, gold }) => (
        <div className="summary-bar-row" key={label}>
          <span>{label}</span>
          <div className="summary-bar-track" aria-label={`${label}: ${value}`}>
            <i className={gold ? 'gold' : ''} style={{ width: `${Math.max(value > 0 ? 3 : 0, (value / maximum) * 100)}%` }} />
          </div>
          <strong>{value.toLocaleString()}</strong>
        </div>
      ))}
    </div>
  );
}

export function useDialogFocus(onClose: () => void) {
  const dialogRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const focusable = () => Array.from(dialog.querySelectorAll<HTMLElement>(
      'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])',
    ));
    (focusable()[0] ?? dialog).focus();

    function handleKeyDown(event: KeyboardEvent) {
      if (event.key === 'Escape') {
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      const elements = focusable();
      if (!elements.length) {
        event.preventDefault();
        dialog?.focus();
      } else if (event.shiftKey && document.activeElement === elements[0]) {
        event.preventDefault();
        elements[elements.length - 1].focus();
      } else if (!event.shiftKey && document.activeElement === elements[elements.length - 1]) {
        event.preventDefault();
        elements[0].focus();
      }
    }

    document.addEventListener('keydown', handleKeyDown);
    return () => document.removeEventListener('keydown', handleKeyDown);
  }, [onClose]);

  return dialogRef;
}
