'use client';

import Image from 'next/image';
import { useEffect, useRef, useState } from 'react';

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
    <svg className="acoustic-ribbon" viewBox="0 0 640 120" fill="none" aria-hidden="true" focusable="false">
      <defs>
        <linearGradient id="ribbon-jade" x1="20" y1="35" x2="590" y2="82" gradientUnits="userSpaceOnUse">
          <stop stopColor="#A6C9B6" stopOpacity=".12" />
          <stop offset=".48" stopColor="#408B70" stopOpacity=".66" />
          <stop offset="1" stopColor="#A9C8B1" stopOpacity=".12" />
        </linearGradient>
        <linearGradient id="ribbon-gold" x1="40" y1="80" x2="610" y2="42" gradientUnits="userSpaceOnUse">
          <stop stopColor="#C7AA78" stopOpacity=".08" />
          <stop offset=".55" stopColor="#C7AA78" stopOpacity=".62" />
          <stop offset="1" stopColor="#D8C39C" stopOpacity=".12" />
        </linearGradient>
      </defs>
      <path className="ribbon-fill" fill="url(#ribbon-jade)" d="M0 62C75 58 91 26 159 33c72 7 72 68 153 59 69-8 78-74 150-67 69 6 100 45 178 26v34c-82 24-113-12-184-19-72-7-78 53-151 58C222 131 216 73 155 69 91 65 66 91 0 92V62Z" />
      <path className="ribbon-thread" stroke="url(#ribbon-jade)" d="M0 73C88 65 104 29 164 39s76 55 147 48 83-66 151-58 105 43 178 24" />
      <path className="ribbon-thread ribbon-thread-gold" stroke="url(#ribbon-gold)" d="M14 82c69 0 100-34 157-38 72-5 78 61 150 57 66-4 94-59 156-61 66-2 97 34 164 19" />
      <path className="ribbon-thread ribbon-thread-fine" d="M0 69c83-1 112-28 168-26 67 2 76 55 147 53 66-2 88-57 153-57 63 0 100 36 173 23" />
    </svg>
  );
}

export function JadeSculpture() {
  return (
    <div className="jade-sculpture" role="img" aria-label="Decorative jade glass sphere with an acoustic waveform">
      <span className="sphere-glint" />
      <svg viewBox="0 0 200 200" aria-hidden="true" focusable="false">
        <defs>
          <radialGradient id="sphere-core" cx="35%" cy="27%" r="75%">
            <stop offset="0" stopColor="#E9F4E5" stopOpacity=".93" />
            <stop offset=".18" stopColor="#A7C8AE" stopOpacity=".87" />
            <stop offset=".48" stopColor="#39775B" stopOpacity=".94" />
            <stop offset=".78" stopColor="#0B4838" stopOpacity=".98" />
            <stop offset="1" stopColor="#062D25" />
          </radialGradient>
          <radialGradient id="sphere-shine" cx="28%" cy="22%" r="66%">
            <stop stopColor="#FFFDF1" stopOpacity=".92" />
            <stop offset=".12" stopColor="#FFFDF1" stopOpacity=".32" />
            <stop offset=".5" stopColor="#FFFDF1" stopOpacity="0" />
          </radialGradient>
          <clipPath id="sphere-clip"><circle cx="100" cy="100" r="91" /></clipPath>
          <filter id="wave-glow" x="-30%" y="-100%" width="160%" height="300%"><feGaussianBlur stdDeviation="3" result="blur" /><feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge></filter>
        </defs>
        <circle cx="100" cy="100" r="91" fill="url(#sphere-core)" />
        <g clipPath="url(#sphere-clip)">
          <ellipse cx="78" cy="47" rx="62" ry="31" fill="url(#sphere-shine)" transform="rotate(-32 78 47)" />
          <path d="M1 106c28-2 25-13 46-11s20 17 36 10 14-34 27-34 11 58 23 58 12-43 23-43 14 28 28 24 13-13 25-13" stroke="#D4F0D5" strokeOpacity=".58" strokeWidth="15" filter="url(#wave-glow)" />
          <path d="M1 106c28-2 25-13 46-11s20 17 36 10 14-34 27-34 11 58 23 58 12-43 23-43 14 28 28 24 13-13 25-13" stroke="#ECF6DE" strokeWidth="2.3" strokeLinecap="round" />
          <path d="M4 108c34 0 35-7 58-4s30 6 48 4 26-7 43-5 29 7 44 4" stroke="#B3D9BE" strokeOpacity=".7" strokeWidth="1" />
          <circle cx="46" cy="95" r="2" fill="#F8F4DD" /><circle cx="155" cy="110" r="1.8" fill="#E5EBCB" />
        </g>
        <circle cx="100" cy="100" r="91" fill="none" stroke="#F5F1DC" strokeOpacity=".68" strokeWidth="1.2" />
        <ellipse cx="72" cy="42" rx="31" ry="12" fill="#FFFDF1" fillOpacity=".56" transform="rotate(-34 72 42)" />
        <ellipse cx="137" cy="156" rx="37" ry="8" fill="#B8D8BC" fillOpacity=".16" transform="rotate(-26 137 156)" />
      </svg>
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
  const [failedSrc, setFailedSrc] = useState<string | null>(null);
  const key = name.toLowerCase().replace(/[\s-]+/g, '_');
  const src = providerAssets[key] ?? providerAssets[key.replaceAll('_', '')];
  return src && src !== failedSrc
    ? <Image className="provider-logo" src={src} alt={`${name} logo`} width={24} height={24} onError={() => setFailedSrc(src)} />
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
