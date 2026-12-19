const fs = require('fs');
const edit = (p, fn) => fs.writeFileSync(p, fn(fs.readFileSync(p, 'utf8')));
const base='apps/web/';
// Retain structural styles, remove the second competing porcelain theme.
edit(base+'app/porcelain.css', s=>s.split('/* VoxAI warm editorial workspace */')[0]);
// Replace only the legacy decorative palette; semantic danger/warning and brands remain.
edit(base+'app/globals.css', s=>{
 const colors={'79, 70, 229':'25, 84, 65','99, 102, 241':'25, 84, 65','124, 58, 237':'165, 140, 104','168, 139, 250':'195, 161, 108','224, 231, 255':'220, 233, 223','79 70 229':'16 61 48','124 58 237':'165 140 104','99 102 241':'195 161 108','#1E1B4B':'#082B23','#312E81':'#103D30','#4338CA':'#195441','#A78BFA':'#C3A16C','#6366F1':'#195441','#4F46E5':'#195441','#7C3AED':'#A58C68','#8B5CF6':'#A58C68'};
 for(const [from,to] of Object.entries(colors)) s=s.replaceAll(from,to);
 return s;
});
edit(base+'app/layout.tsx',s=>s.replace("import { Inter } from 'next/font/google';", "import localFont from 'next/font/local';").replace("const inter = Inter({ subsets: ['latin'] });", "const inter = localFont({ src: '../public/fonts/Inter-Variable.ttf', display: 'swap', variable: '--font-sans' });").replace('className={inter.className}','className={`${inter.className} ${inter.variable}`}'));
for(const p of ['login/page.tsx','signup/page.tsx','forgot-password/page.tsx','reset-password/reset-password-form.tsx']) edit(base+'app/'+p,s=>{
 s=s.replace("import { AcousticMark, JadeSculpture, Wordmark } from '@/components/Porcelain';", "import { AcousticMark } from '@/components/Porcelain';\nimport { AuthLayout } from '@/components/AuthLayout';");
 s=s.replace(/<div className="auth-shell">\s*<aside className="auth-editorial">[\s\S]*?<\/aside>/,'<AuthLayout>');
 const index=s.lastIndexOf('</div>');
 return s.slice(0,index)+'</AuthLayout>'+s.slice(index+6);
});
edit(base+'components/Porcelain.tsx',s=>{
 s=s.replace("import { useEffect, useRef, useState } from 'react';", "import { useEffect, useRef, useId } from 'react';\nimport { FileSpreadsheet, Plug, FileCode2 } from 'lucide-react';\nimport { providerPresentation } from '@/lib/providers';");
 const start=s.indexOf('const providerAssets:'); const end=s.indexOf('export function SummaryBars',start);
 s=s.slice(0,start)+`export function ProviderLogo({ name }: { name: string }) {
  const provider = providerPresentation(name);
  if (provider.src) return <Image className="provider-logo" src={provider.src} alt={provider.label + ' logo'} width={80} height={32} />;
  const Icon = provider.key === 'csv' ? FileSpreadsheet : provider.key === 'customapi' ? FileCode2 : Plug;
  return <span className="source-icon" role="img" aria-label={provider.label}><Icon size={22} /></span>;
}

`+s.slice(end);
 // Multiple SVGs can coexist in auth and responsive views without ID collisions.
 const a=s.indexOf('export function AcousticRibbon'); const b=s.indexOf('export function Wordmark',a);
 s=s.slice(0,a)+`export function AcousticRibbon() {
  return <svg className="acoustic-ribbon" viewBox="0 0 640 160" fill="none" aria-hidden="true">
    {Array.from({length: 28}, (_, i) => <path key={i} d={\`M-20 \${76+i*.65} C100 \${-25+i*4}, 180 \${176-i*3}, 296 \${85+i*.3} S450 \${20+i*3}, 660 \${70+i*.9}\`} stroke={i%4===0?'#C3A16C':'#44836A'} strokeWidth={i%4===0?1.1:.7} opacity={.16+(i%5)*.09} />)}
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
      <ellipse cx="122" cy="230" rx="65" ry="9" fill="#123F2E" opacity=".19" filter={\`url(#\${id}blur)\`}/>
      <circle cx="120" cy="116" r="96" fill={\`url(#\${id}core)\`}/>
      <g clipPath={\`url(#\${id}clip)\`}>
        <path d="M30 95 C40 8 128 20 186 56 C143 28 82 37 60 102" fill="#F4F4DA" opacity=".2" filter={\`url(#\${id}blur)\`}/>
        {Array.from({length:23},(_,i)=><path key={i} d={\`M12 \${123+i*.35} C47 \${108+i},56 \${136-i},76 119 S91 \${56+i*2.3},108 112 S125 \${172-i*2.2},141 118 S161 \${76+i*1.3},177 116 S204 132,228 116\`} stroke={\`url(#\${id}wave)\`} strokeWidth={i===11?1.5:.65} opacity={i===11?.95:.3}/>) }
        <path d="M43 170 C92 220 166 198 197 153" stroke="#A9D6B8" strokeWidth="12" opacity=".2" filter={\`url(#\${id}blur)\`}/>
        <circle cx="120" cy="116" r="95" fill={\`url(#\${id}light)\`}/>
        <path d="M45 71 C63 39 95 27 127 29" stroke="#FFFDE7" strokeWidth="2" opacity=".68" strokeLinecap="round"/>
        <path d="M189 162 Q173 197 129 207" stroke="#D7C59C" opacity=".45"/>
      </g>
    </svg>
  </div>;
}

`+s.slice(b);
 return s;
});
edit(base+'app/WorkspaceModules.tsx',s=>{
 s="import { providerPresentation } from '@/lib/providers';\n"+s;
 // Keep 'use client' as the module directive.
 s=s.replace("import { providerPresentation } from '@/lib/providers';\n'use client';", "'use client';\nimport { providerPresentation } from '@/lib/providers';");
 s=s.replace('<ProviderLogo name={mode} />{name[0].toUpperCase() + name.slice(1)}','<ProviderLogo name={mode === \'mock\' ? name : mode === \'google\' && name === \'calendar\' ? \'google_calendar\' : mode} />{providerPresentation(name).label}');
 s=s.replace("{name.replaceAll('_', ' ')}",'{providerPresentation(name).label}');
 s=s.replaceAll("'indigo'", "'jade'").replaceAll('metric-icon indigo','metric-icon jade');
 return s;
});
edit(base+'app/page.tsx',s=>s.replaceAll('metric-icon indigo','metric-icon jade').replace("color: '#7C3AED'","color: '#195441'"));
const colors={hubspot:'FF7A59',salesforce:'00A1E0',zoho:'E42527',googlesheets:'34A853',microsoftexcel:'217346',whatsapp:'25D366',googlecalendar:'4285F4',google:'4285F4'};
for(const [name,color] of Object.entries(colors)) edit(base+'public/brands/'+name+'.svg',s=>s.replace('<svg ', '<svg fill="#'+color+'" '));
