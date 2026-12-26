"use client";
import React, { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import LoadingSpinner from '@/components/LoadingSpinner';
import NewsSources, { NewsListing, NewsStatus, thaiTime, todaysNews } from '@/components/NewsSources';
import { useAuth } from '@/context/AuthContext';

const GREEN = 'var(--success)', RED = 'var(--danger)', AMBER = '#fbbf24', GREY = 'var(--text-muted)';

// one listing in plain words: icon, color, result, why
const explain = (l: NewsListing): { icon: string; color: string; result: string; why: string } => {
  const d = Math.max(0, l.days_on_binance ?? 0);
  switch (l.code) {
    case 'traded': return { icon: '✓', color: GREEN, result: 'เข้าเงื่อนไข เปิดไม้แล้ว', why: `short ใน ${l.portfolios.join(', ')}` };
    case 'waiting': return { icon: '…', color: AMBER, result: 'เข้าเงื่อนไข รอเปิดไม้', why: 'บอทจะเปิดหลังแท่ง 4 ชั่วโมงนี้ปิด' };
    case 'no_trade': return { icon: '!', color: RED, result: 'เข้าเงื่อนไข แต่ไม่พบไม้', why: 'อาจถือเหรียญนี้อยู่แล้ว ไม้เล็กเกินขั้นต่ำ หรือบอทพลาดรอบ ให้ดู log' };
    case 'missed': return { icon: '!', color: RED, result: 'บอทพลาดข่าวนี้', why: 'มีในหน้าข่าว แต่บอทไม่ได้บันทึก' };
    case 'no_perp': return { icon: '✕', color: GREY, result: 'ไม่เข้าเงื่อนไข', why: 'ไม่มีเหรียญนี้ใน Binance Futures' };
    case 'too_young': return { icon: '✕', color: GREY, result: 'ไม่เข้าเงื่อนไข', why: `เพิ่งเปิดบน Binance Futures ${d} วัน ใหม่เกินไป` };
    case 'before_start': return { icon: '–', color: GREY, result: 'ข่าวเก่า', why: 'ออกก่อนบอทเริ่มทำงาน' };
    default: return { icon: '–', color: GREY, result: 'ยังไม่ใช้เทรด', why: 'เข้าเงื่อนไขของ N2 ซึ่งยังไม่เปิดใช้' };
  }
};

const Row = ({ l }: { l: NewsListing }) => {
  const x = explain(l);
  return (
    <li data-code={l.code} style={{ display: 'flex', gap: '1rem', alignItems: 'center', padding: '0.9rem 0', borderBottom: '1px solid rgba(255,255,255,0.05)' }}>
      <span aria-hidden="true" style={{ flex: '0 0 2rem', height: '2rem', display: 'grid', placeItems: 'center', borderRadius: '50%', border: `2px solid ${x.color}`, color: x.color, fontWeight: 700 }}>{x.icon}</span>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div><strong style={{ fontSize: '1.05rem' }}>{l.base}</strong> <span style={{ color: x.color, fontWeight: 600 }}>{x.result}</span></div>
        <div style={{ color: GREY, fontSize: '0.85rem' }}>{x.why}</div>
      </div>
      <div style={{ color: GREY, fontSize: '0.8rem', textAlign: 'right' }}>{l.source_name}<br />{thaiTime(l.time)}</div>
    </li>
  );
};

const List = ({ items }: { items: NewsListing[] }) => <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>{items.map(l => <Row key={`${l.source}-${l.base}`} l={l} />)}</ul>;

const More = ({ title, items }: { title: string; items: NewsListing[] }) => items.length === 0 ? null : (
  <details className="card" style={{ marginBottom: '1rem' }}>
    <summary style={{ cursor: 'pointer', fontWeight: 600 }}>{title} ({items.length})</summary>
    <List items={items} />
  </details>
);

export default function News() {
  const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';
  const [data, setData] = useState<NewsStatus | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const { token } = useAuth();
  const router = useRouter();

  const load = useCallback(async (force: boolean) => {
    setBusy(true);
    try {
      const res = force
        ? await fetch(`${API_URL}/api/news/check`, { method: 'POST', headers: { 'Authorization': `Bearer ${token}` } })
        : await fetch(`${API_URL}/api/news/status`);
      if (res.status === 401 || res.status === 403) { router.push('/login'); return; }
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setData(await res.json());
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }, [API_URL, token, router]);

  useEffect(() => { load(false); }, []);   // eslint-disable-line react-hooks/exhaustive-deps

  if (!data && !error) return <LoadingSpinner text="กำลังอ่านข่าว..." />;

  const used = new Set((data?.sources ?? []).filter(s => s.used).map(s => s.id));
  const allUsed = !!data && data.sources.every(s => s.used);
  const bot = (data?.listings ?? []).filter(l => used.has(l.source));
  const { today, matched, lost, broken } = data ? todaysNews(data) : { today: [], matched: [], lost: [], broken: [] };

  const [icon, color, headline, hint] = matched.length
    ? ['✓', GREEN, `วันนี้มี ${matched.length} ข่าวเข้าเงื่อนไข`, matched.map(l => l.base).join(', ')]
    : lost.length
      ? ['!', RED, 'วันนี้บอทพลาดข่าว', lost.map(l => l.base).join(', ')]
      : broken.length
        ? ['!', RED, 'วันนี้ยังบอกไม่ได้แน่ชัด', `${broken.map(s => s.ok ? `${s.name} ได้ข่าวไม่ครบ` : `เชื่อมต่อ ${s.name} ไม่ได้`).join(' · ')} อาจมีข่าวที่ไม่เห็น`]
        : ['–', GREY, 'วันนี้ยังไม่มีข่าวเข้าเงื่อนไข', today.length ? `มีข่าวใหม่ ${today.length} ข่าว แต่ไม่เข้าเงื่อนไข` : 'ยังไม่มีข่าว list ใหม่จากแหล่งที่บอทใช้'];

  return (
    <div className="container" style={{ maxWidth: '800px', width: '100%' }}>
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '1rem', marginBottom: '1.5rem' }}>
        <Link href="/" style={{ color: 'var(--accent)' }}>← กลับหน้าหลัก</Link>
        <button className="btn" disabled={busy} onClick={() => (token ? load(true) : router.push('/login'))}>{busy ? 'กำลังเช็ก...' : 'เช็กใหม่'}</button>
      </div>
      <h1 style={{ fontSize: '1.6rem', fontWeight: 700, marginBottom: '1rem' }}>ข่าว list เหรียญวันนี้</h1>
      {error && <div role="alert" style={{ color: RED, marginBottom: '1rem' }}>โหลดข่าวไม่ได้: {error}</div>}

      {data && (
        <>
          <div role="status" className="card" style={{ marginBottom: '1rem', display: 'flex', gap: '1.25rem', alignItems: 'center', borderColor: color }}>
            <span aria-hidden="true" style={{ flex: '0 0 3.5rem', height: '3.5rem', display: 'grid', placeItems: 'center', borderRadius: '50%', border: `3px solid ${color}`, color, fontSize: '1.6rem', fontWeight: 700 }}>{icon}</span>
            <div>
              <div style={{ fontSize: '1.3rem', fontWeight: 700, color: color === GREY ? 'var(--text-main)' : color }}>{headline}</div>
              <div style={{ color: GREY }}>{hint}</div>
              <div style={{ color: GREY, fontSize: '0.8rem', marginTop: '0.25rem' }}>เช็กเมื่อ {thaiTime(data.checked)} น.</div>
            </div>
          </div>
          {data.binance_error && <div role="alert" style={{ color: RED, marginBottom: '1rem' }}>อ่านรายชื่อเหรียญ Binance ไม่ได้ ({data.binance_error}) จึงบอกไม่ได้ว่าข่าวไหนเข้าเงื่อนไข</div>}
          {today.length > 0 && <div className="card" style={{ marginBottom: '1rem' }}><List items={today} /></div>}

          <div className="card" style={{ marginBottom: '1rem' }}>
            <div style={{ fontWeight: 600, marginBottom: '0.75rem' }}>แหล่งข่าว</div>
            <NewsSources sources={data.sources} />
            {broken.map(s => <p key={s.id} style={{ color: s.ok ? AMBER : RED, fontSize: '0.85rem', margin: '0.75rem 0 0' }}>{s.name}: {s.ok ? `เชื่อมต่อได้ แต่ข่าวล่าสุดเก่า ${s.quiet_days} วัน อาจได้ข่าวไม่ครบ` : `เชื่อมต่อไม่ได้ (${s.error})`}</p>)}
            <p style={{ color: GREY, fontSize: '0.8rem', margin: '0.75rem 0 0' }}>✓ แปลว่าเชื่อมต่อได้เท่านั้น ไม่ได้แปลว่ามีข่าวเข้าเงื่อนไข</p>
          </div>
          <div className="card" style={{ marginBottom: '1rem' }}>
            <div style={{ fontWeight: 600, marginBottom: '0.5rem' }}>ข่าวจะเข้าเงื่อนไขเมื่อ</div>
            <ol style={{ color: GREY, fontSize: '0.9rem', paddingLeft: '1.25rem', listStyle: 'decimal' }}>
              <li>เว็บที่บอทใช้เพิ่ง list เหรียญนั้นเป็นครั้งแรก</li>
              <li>เหรียญนั้นมีใน Binance Futures อยู่แล้ว</li>
              <li>เหรียญอยู่บน Binance Futures นานพอ (ดูตาราง)</li>
            </ol>
            <table style={{ fontSize: '0.85rem', color: GREY }}>
              <thead><tr><th>กลยุทธ์</th><th>ใช้ข่าวจาก</th><th>เหรียญต้องอยู่บน Binance</th></tr></thead>
              <tbody>
                <tr><td>V10</td><td>Upbit, OKX, Coinbase</td><td>Upbit ไม่จำกัด · OKX, Coinbase 3 วัน</td></tr>
                {allUsed && <tr><td>N2 (ครึ่งหนึ่งของ 50 + 50)</td><td>ครบทั้ง 7 เว็บ</td><td>10 วัน</td></tr>}
              </tbody>
            </table>
          </div>
          {(data.backups ?? []).length > 0 && (
            <details className="card" style={{ marginBottom: '1rem' }}>
              <summary style={{ cursor: 'pointer', fontWeight: 600 }}>ที่อ่านข่าว Upbit และ OKX ทั้งหมด</summary>
              <ul style={{ listStyle: 'none', margin: '0.75rem 0 0', padding: 0 }}>
                {(data.backups ?? []).map(b => (
                  <li key={b.name} data-backup={b.name} style={{ padding: '0.4rem 0', fontSize: '0.9rem' }}>
                    <span style={{ color: b.ok ? GREEN : RED, fontWeight: 700 }}>{b.ok ? '✓' : '✕'}</span> {b.name} <span style={{ color: GREY }}>{b.detail}</span>
                  </li>
                ))}
              </ul>
            </details>
          )}
          <More title={`ข่าวก่อนหน้านี้ ${data.days} วัน`} items={bot.filter(l => !today.includes(l))} />
          <More title="ข่าวจากแหล่งที่บอทยังไม่ใช้" items={data.listings.filter(l => !used.has(l.source))} />
        </>
      )}
    </div>
  );
}
