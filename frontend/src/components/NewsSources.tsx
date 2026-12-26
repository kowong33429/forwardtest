"use client";
import React from 'react';

export type NewsSource = { id: string; name: string; used: boolean; ok: boolean; error: string | null; note: string | null; fails: number; last_ok: string | null;
  checks_ok: number; checks: number; latest: string | null; bot_coins: number | null; missed: string[]; quiet_days?: number | null };
export type NewsListing = { source: string; source_name: string; base: string; time: string; code: string; symbol: string | null; days_on_binance: number | null; portfolios: string[] };
export type NewsStatus = { status: string; checked: string; days: number; sources: NewsSource[]; backups?: { source: string; name: string; ok: boolean; detail: string }[]; listings: NewsListing[]; binance_error: string | null };

export const thaiTime = (iso: string | null) => iso ? new Date(iso).toLocaleString('th-TH', { timeZone: 'Asia/Bangkok', day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '-';

const thaiDay = (d: Date) => d.toLocaleDateString('en-CA', { timeZone: 'Asia/Bangkok' });

/** Today's (Thai date) listings of the sources the bot trades from, and those that meet its conditions. */
export function todaysNews(d: NewsStatus) {
  const used = new Set(d.sources.filter(s => s.used).map(s => s.id));
  const today = d.listings.filter(l => used.has(l.source) && thaiDay(new Date(l.time)) === thaiDay(new Date()));
  return { today, matched: today.filter(l => ['traded', 'waiting', 'no_trade'].includes(l.code)), lost: today.filter(l => l.code === 'missed'), broken: d.sources.filter(s => s.used && (!s.ok || s.quiet_days)) };
}

function Icons({ sources }: { sources: NewsSource[] }) {
  return (
    <ul style={{ display: 'flex', flexWrap: 'wrap', gap: '0.5rem', listStyle: 'none', margin: 0, padding: 0 }}>
      {sources.map(s => {
        const color = !s.ok ? 'var(--danger)' : s.quiet_days ? '#fbbf24' : 'var(--success)';
        const text = s.quiet_days ? `เชื่อมต่อได้ แต่ข่าวล่าสุดเก่า ${s.quiet_days} วัน อาจได้ข่าวไม่ครบ` : s.ok ? 'เชื่อมต่อได้' : `เชื่อมต่อไม่ได้ (${s.error}) อ่านได้ล่าสุด ${thaiTime(s.last_ok)}`;
        return (
          <li key={s.id} data-source={s.id} data-ok={s.ok} title={`${s.name}: ${text}${s.used ? '' : ' · บอทยังไม่ใช้เทรด'}`}
            style={{ display: 'flex', alignItems: 'center', gap: '0.4rem', padding: '0.35rem 0.75rem', borderRadius: '999px', fontSize: '0.85rem', border: `1px solid ${s.ok && !s.quiet_days ? 'var(--border)' : color}` }}>
            <span role="img" aria-label={text} style={{ display: 'inline-grid', placeItems: 'center', width: '1.1rem', height: '1.1rem', borderRadius: '50%', background: color, color: '#050511', fontSize: '0.7rem', fontWeight: 700 }}>{!s.ok ? '✕' : s.quiet_days ? '!' : '✓'}</span>
            {s.name}
          </li>
        );
      })}
    </ul>
  );
}

/** Can the bot's server connect to each news source? Sources the bot does not trade from (if any) stand apart. The icon says nothing about whether there is news. */
export default function NewsSources({ sources }: { sources: NewsSource[] }) {
  return (
    <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(min(100%, 340px), 1fr))', gap: '1.25rem 2rem' }}>
      {[true, false].map(used => {
        const group = sources.filter(s => s.used === used);
        if (!group.length) return null;
        const ok = group.filter(s => s.ok && !s.quiet_days).length;
        return (
          <div key={String(used)}>
            <div style={{ fontSize: '0.9rem', fontWeight: 600, marginBottom: '0.6rem' }}>
              {used ? 'บอทเปิดไม้จากข่าวของเว็บเหล่านี้' : 'แค่ดูไว้ ยังไม่เปิดไม้'}{' '}
              <span style={{ color: ok === group.length ? 'var(--success)' : '#fbbf24', fontWeight: 400, whiteSpace: 'nowrap' }}>· เชื่อมต่อได้ {ok} จาก {group.length}</span>
            </div>
            <Icons sources={group} />
          </div>
        );
      })}
    </div>
  );
}
