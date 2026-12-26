"use client";
import React from 'react';

export type NewsSource = { id: string; name: string; used: boolean; ok: boolean; error: string | null; note: string | null; fails: number; last_ok: string | null;
  checks_ok: number; checks: number; latest: string | null; bot_coins: number | null; missed: string[]; quiet_days?: number | null };
export type NewsListing = { source: string; source_name: string; base: string; time: string; code: string; symbol: string | null; days_on_binance: number | null; portfolios: string[] };
export type NewsStatus = { status: string; checked: string; days: number; sources: NewsSource[]; listings: NewsListing[]; binance_error: string | null };

export const thaiTime = (iso: string | null) => iso ? new Date(iso).toLocaleString('th-TH', { timeZone: 'Asia/Bangkok', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '-';

/** One icon per news source: can the bot's server connect to it? Sources the bot does not trade from yet are dimmed. */
export default function NewsSources({ sources }: { sources: NewsSource[] }) {
  return (
    <ul style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', listStyle: 'none', margin: 0, padding: 0 }}>
      {sources.map(s => {
        const color = !s.ok ? 'var(--danger)' : s.quiet_days ? '#fbbf24' : 'var(--success)';
        const text = s.quiet_days ? `เชื่อมต่อได้ แต่ข่าวล่าสุดเก่า ${s.quiet_days} วัน อาจได้ข่าวไม่ครบ` : s.ok ? 'เชื่อมต่อได้' : `เชื่อมต่อไม่ได้ (${s.error}) อ่านได้ล่าสุด ${thaiTime(s.last_ok)}`;
        return (
          <li key={s.id} data-source={s.id} data-ok={s.ok} title={`${s.name}: ${text}${s.used ? '' : ' · บอทยังไม่ใช้เทรด'}`}
            style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', padding: '0.35rem 0.75rem', borderRadius: '999px', fontSize: '0.85rem', border: `1px solid ${s.ok && !s.quiet_days ? 'var(--border)' : color}`, opacity: s.used ? 1 : 0.6 }}>
            <span role="img" aria-label={text} style={{ display: 'inline-grid', placeItems: 'center', width: '1.1rem', height: '1.1rem', borderRadius: '50%', background: color, color: '#050511', fontSize: '0.7rem', fontWeight: 700 }}>{!s.ok ? '✕' : s.quiet_days ? '!' : '✓'}</span>
            {s.name}
          </li>
        );
      })}
    </ul>
  );
}
