'use client';
import type { ReactNode } from 'react';
import { AcousticRibbon, JadeSculpture, Wordmark } from './Porcelain';

export function AuthLayout({ children }: { children: ReactNode }) {
  return <div className="auth-shell"><aside className="auth-editorial"><Wordmark /><div className="auth-story"><p className="eyebrow">CONSIDERED CONNECTIONS</p><h2>Every conversation.<br /><em>A little more human.</em></h2><p>Your knowledge, your customers, and the conversations that bring them together.</p></div><div className="auth-art"><AcousticRibbon /><JadeSculpture /></div><small>Voice intelligence, refined.</small></aside>{children}</div>;
}
