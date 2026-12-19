'use client';

import Image from 'next/image';
import { useEffect, useRef, useId } from 'react';
import { FileSpreadsheet, Plug, FileCode2 } from 'lucide-react';
import { providerPresentation } from '@/lib/providers';

export function AcousticMark({ size = 28 }: { size?: number }) {
  return (
    <svg className="acoustic-mark" width={size} height={size} viewBox="0 0 40 40" fill="none" aria-hidden="true">
      <circle cx="20" cy="20" r="17" />
      <path d="M8 20h4l3-8 5 16 5-18 4 10h3" />
    </svg>
  );
}

export function AcousticRibbon() {
  const ref=useRef<SVGSVGElement>(null);
  useEffect(()=>{
    const element=ref.current;if(!element)return;
    const observer=new IntersectionObserver(([entry])=>element.classList.toggle('art-visible',entry.isIntersecting));
    observer.observe(element);
    const visibility=()=>element.classList.toggle('art-hidden',document.hidden);
    document.addEventListener('visibilitychange',visibility);
    return ()=>{observer.disconnect();document.removeEventListener('visibilitychange',visibility);};
  },[]);
  return <svg ref={ref} className="acoustic-ribbon" viewBox="0 0 640 160" fill="none" aria-hidden="true">
    {Array.from({length: 28}, (_, i) => <path key={i} d={`M-20 ${76+i*.65} C100 ${-25+i*4}, 180 ${176-i*3}, 296 ${85+i*.3} S450 ${20+i*3}, 660 ${70+i*.9}`} stroke={i%4===0?'#C3A16C':'#44836A'} strokeWidth={i%4===0?1.1:.7} opacity={.16+(i%5)*.09} />)}
  </svg>;
}

export function JadeSculpture() {
  const id=useId().replace(/:/g, '');
  const ref=useRef<HTMLDivElement>(null);
  useEffect(()=>{
    const element=ref.current; if(!element) return;
    const observer=new IntersectionObserver(([entry])=>element.classList.toggle('art-visible',entry.isIntersecting));
    observer.observe(element);
    const visibility=()=>element.classList.toggle('art-hidden',document.hidden);
    document.addEventListener('visibilitychange',visibility);
    return ()=>{observer.disconnect();document.removeEventListener('visibilitychange',visibility);};
  },[]);
  return <div ref={ref} className="jade-sculpture" role="img" aria-label="Translucent jade sphere with suspended acoustic strands" onPointerMove={event=>{if(matchMedia('(prefers-reduced-motion: reduce)').matches)return;const r=event.currentTarget.getBoundingClientRect();event.currentTarget.style.setProperty('--tilt-x',((event.clientY-r.top)/r.height*6-3)+'deg');event.currentTarget.style.setProperty('--tilt-y',((event.clientX-r.left)/r.width*8-4)+'deg');}} onPointerLeave={event=>{event.currentTarget.style.setProperty('--tilt-x','0deg');event.currentTarget.style.setProperty('--tilt-y','0deg');}}>
    <svg viewBox="0 0 240 250" fill="none" aria-hidden="true">
      <defs>
        <radialGradient id={id+'core'} cx="33%" cy="23%" r="80%"><stop stopColor="#EBF1D9" stopOpacity=".72"/><stop offset=".26" stopColor="#A8C8AE" stopOpacity=".68"/><stop offset=".52" stopColor="#36775F" stopOpacity=".9"/><stop offset=".82" stopColor="#0C4537"/><stop offset="1" stopColor="#062C25"/></radialGradient>
        <radialGradient id={id+'light'} cx="28%" cy="20%" r="75%"><stop stopColor="#FFFFEF" stopOpacity=".8"/><stop offset=".32" stopColor="#ECF4DB" stopOpacity=".05"/><stop offset=".72" stopColor="#377E63" stopOpacity="0"/><stop offset="1" stopColor="#B2D6AE" stopOpacity=".65"/></radialGradient>
        <linearGradient id={id+'wave'} x1="15" x2="225" gradientUnits="userSpaceOnUse"><stop stopColor="#80BDA0" stopOpacity=".1"/><stop offset=".35" stopColor="#D5F5D5"/><stop offset=".6" stopColor="#FFF0CB"/><stop offset="1" stopColor="#7BBF9B" stopOpacity=".1"/></linearGradient>
        <filter id={id+'blur'}><feGaussianBlur stdDeviation="5"/></filter>
        <clipPath id={id+'clip'}><circle cx="120" cy="116" r="96"/></clipPath>
      </defs>
      <ellipse cx="122" cy="230" rx="65" ry="9" fill="#123F2E" opacity=".19" filter={`url(#${id}blur)`}/>
      <circle cx="120" cy="116" r="96" fill={`url(#${id}core)`}/>
      <g clipPath={`url(#${id}clip)`}>
        <path d="M30 95 C40 8 128 20 186 56 C143 28 82 37 60 102" fill="#F4F4DA" opacity=".2" filter={`url(#${id}blur)`}/>
        {Array.from({length:23},(_,i)=><path key={i} d={`M12 ${123+i*.35} C47 ${108+i},56 ${136-i},76 119 S91 ${56+i*2.3},108 112 S125 ${172-i*2.2},141 118 S161 ${76+i*1.3},177 116 S204 132,228 116`} stroke={`url(#${id}wave)`} strokeWidth={i===11?1.5:.65} opacity={i===11?.95:.3}/>) }
        <path d="M43 170 C92 220 166 198 197 153" stroke="#A9D6B8" strokeWidth="12" opacity=".2" filter={`url(#${id}blur)`}/>
        <circle cx="120" cy="116" r="95" fill={`url(#${id}light)`}/>
        <path d="M45 71 C63 39 95 27 127 29" stroke="#FFFDE7" strokeWidth="2" opacity=".68" strokeLinecap="round"/>
        <path d="M189 162 Q173 197 129 207" stroke="#D7C59C" opacity=".45"/>
      </g>
    </svg>
  </div>;
}

export function Wordmark() {
  return <span className="porcelain-wordmark"><AcousticMark size={29} /><span><strong>VVnT SeQuor</strong><small>Voice Assistant</small></span></span>;
}

export function ProviderLogo({ name }: { name: string }) {
  const provider = providerPresentation(name);
  if (provider.src) return <Image className="provider-logo" src={provider.src} alt={provider.label + ' logo'} width={80} height={32} loading="eager" />;
  const Icon = provider.key === 'csv' ? FileSpreadsheet : provider.key === 'customapi' ? FileCode2 : Plug;
  return <span className="source-icon" role="img" aria-label={provider.label}><Icon size={22} /></span>;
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
