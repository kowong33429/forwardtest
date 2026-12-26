"use client";
import React, { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import LoadingSpinner from '../components/LoadingSpinner';
import NewsSources, { NewsStatus, todaysNews } from '../components/NewsSources';
import { useAuth } from '@/context/AuthContext';

export default function Home() {
  const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

  const [portfolios, setPortfolios] = useState<any[]>([]);
  const [loading, setLoading] = useState(true);
  const [prices, setPrices] = useState<any[]>([]);
  // Binance mark prices of held crypto futures; age = seconds since Binance last answered
  const [futures, setFutures] = useState<{ px: Record<string, number>; age: number | null } | null>(null);
  const [news, setNews] = useState<NewsStatus | null>(null);
  const [newsFailed, setNewsFailed] = useState(false);
  const { token, logout } = useAuth();
  const router = useRouter();

  
  const [expandedRows, setExpandedRows] = useState<Record<string, boolean>>({});
  const [showThaiTime, setShowThaiTime] = useState(false);
  const [showPnlUsdt, setShowPnlUsdt] = useState<Record<number, boolean>>({});

  const toggleRow = (id: string) => {
    setExpandedRows(prev => ({ ...prev, [id]: !prev[id] }));
  };

  const formatTime = (isoString: string) => {
    const d = new Date(isoString);
    if (showThaiTime) {
      return d.toLocaleString('en-US', { timeZone: 'Asia/Bangkok' }) + ' (ICT)';
    } else {
      return d.toLocaleString('en-US', { timeZone: 'America/New_York' }) + ' (EST)';
    }
  };

  const fetchPortfolios = async () => {
    try {
      const res = await fetch(`${API_URL}/portfolios`);
      const data = await res.json();
      
      setPortfolios(data);
    } catch (e) {
      console.error("Error fetching portfolios:", e);
    } finally {
      setLoading(false);
    }
  };

  const fetchPrices = async () => {
    try {
      const res = await fetch(`${API_URL}/market/prices`);
      const data = await res.json();
      if (data.status === "success") {
        setPrices(data.data);
        setFutures({ px: data.futures || {}, age: data.futures_age ?? null });
      }
    } catch (e) {
      console.error("Error fetching prices:", e);
    }
  };

  const fetchNews = async () => {
    try {
      const res = await fetch(`${API_URL}/api/news/status`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      setNews(await res.json());
      setNewsFailed(false);
    } catch (e) {
      console.warn("Error fetching news status:", e);
      setNewsFailed(true);
    }
  };

  useEffect(() => {
    fetchPortfolios();
    fetchPrices();
    fetchNews();
    // Increased interval for mobile performance
    const portInterval = setInterval(fetchPortfolios, 15000);
    const priceInterval = setInterval(fetchPrices, 10000);
    const newsInterval = setInterval(fetchNews, 600000);
    return () => {
      clearInterval(portInterval);
      clearInterval(priceInterval);
      clearInterval(newsInterval);
    };
  }, []);

  const handleForceTick = async () => {
    if (!token) {
      router.push("/login");
      return;
    }
    try {
      await fetch(`${API_URL}/engine/tick`, { 
        method: 'POST',
        headers: {
          'Authorization': `Bearer ${token}`
        }
      });
      alert("Engine Tick Triggered!");
      setTimeout(fetchPortfolios, 2000);
    } catch (e) {
      alert("Failed to trigger tick");
    }
  };

  const displayPortfolios = portfolios.filter((p: any) => !p.is_hidden).sort((a: any, b: any) => new Date(a.created_at).getTime() - new Date(b.created_at).getTime());

  // Forex lots: XAU = 100 oz/lot, FX = 100,000 units/lot (matches engine.forex_contract_size)
  const contractSize = (port: any, symbol: string) =>
    port.algo_type === 'forex' ? (symbol.toUpperCase().includes('XAU') ? 100 : 100000) : 1;

  const futuresPnl = (port: any, pos: any, livePrice: number) => {
    const diff = pos.direction === 'LONG' ? livePrice - pos.avg_entry_price : pos.avg_entry_price - livePrice;
    return pos.amount * diff * contractSize(port, pos.symbol);
  };

  // Crypto futures use the Binance futures mark price only. null = no price known (never pretend it equals the entry price).
  const livePriceOf = (port: any, pos: any): number | null => {
    if (pos.direction !== undefined && port.algo_type !== 'forex') return futures?.px[pos.symbol] ?? null;
    return prices.find(p => p.symbol === pos.symbol)?.price ?? null;
  };

  const priceWarning = (port: any) => {
    if (!futures) return null;
    const all = [...(port.positions || []), ...(port.futures_positions || [])];
    const missing = Array.from(new Set(all.filter((pos: any) => livePriceOf(port, pos) === null).map((pos: any) => pos.symbol)));
    if (missing.length) return `No live price for ${missing.join(', ')}: total value is not complete`;
    if (port.algo_type !== 'forex' && port.futures_positions?.length && (futures.age ?? 0) > 60) return `Binance prices are ${Math.round((futures.age ?? 0) / 60)} min old`;
    return null;
  };

  const calculateTotalValue = (port: any) => {
    let total = port.balance_usd;
    if (port.positions) {
      port.positions.forEach((pos: any) => {
        const livePrice = livePriceOf(port, pos) ?? pos.avg_entry_price;
        total += pos.amount * livePrice;
      });
    }
    if (port.futures_positions) {
      port.futures_positions.forEach((pos: any) => {
        const livePrice = livePriceOf(port, pos) ?? pos.avg_entry_price;
        total += futuresPnl(port, pos, livePrice);
      });
    }
    return total;
  };

  // Small coin prices / amounts keep 4 significant digits instead of rounding to 0.0000
  const fmtNum = (x: number) => (Math.abs(x) < 1 ? x.toPrecision(4) : x.toFixed(4));

  const groupPositions = (positions: any[]) => {
    if (!positions) return [];
    const grouped: Record<string, any> = {};
    positions.forEach(pos => {
      // One row per coin and side: a coin can be held short (listing short) and long (overlay) at the same time.
      // V15-family lots are never merged: each has its own SL / TP and type.
      const key = pos.lot_kind ? `lot-${pos.id}` : `${pos.symbol}|${pos.direction || 'SPOT'}`;
      if (!grouped[key]) {
        grouped[key] = { ...pos };
      } else {
        const totalAmount = grouped[key].amount + pos.amount;
        const avgPrice = ((grouped[key].amount * grouped[key].avg_entry_price) + (pos.amount * pos.avg_entry_price)) / totalAmount;
        grouped[key].amount = totalAmount;
        grouped[key].avg_entry_price = avgPrice;
      }
    });
    return Object.values(grouped);
  };

  if (loading) return <LoadingSpinner text="Loading Dashboard..." />;

  return (
    <>
      <div className="ticker-wrap">
        <div className="ticker" style={{ animationDuration: prices.length > 0 ? '60s' : '0s' }}>
          {prices.length > 0 ? (
            prices.map((p, i) => (
              <div className="ticker-item" key={i}>
                {p.symbol}: ${p.price.toFixed(4)} 
                <span style={{ color: p.change >= 0 ? 'var(--success)' : 'var(--danger)' }}>
                  {p.change >= 0 ? '+' : ''}{p.change.toFixed(2)}%
                </span>
              </div>
            ))
          ) : (
            <div className="ticker-item" style={{ color: 'var(--text-muted)' }}>
              ⚠️ Cannot connect to Backend API. Live market data unavailable. Please check backend server.
            </div>
          )}
        </div>
      </div>
      
      <div className="container">
        <div className="header" style={{ position: 'relative' }}>
          {token && (
            <button 
              onClick={logout} 
              className="absolute top-0 right-0 px-4 py-2 bg-transparent border border-red-500 text-red-500 rounded-lg hover:bg-red-500/10 transition-colors"
              style={{ position: 'absolute', top: 0, right: 0 }}
            >
              Logout
            </button>
          )}
          <h1>🚀 Quantitative Live Paper Trading</h1>
          <p>Advanced Forward Testing Platform</p>

          <div className="btn-group" style={{ display: 'flex', gap: '1rem', justifyContent: 'center', marginTop: '2rem' }}>
            <button className="btn" onClick={handleForceTick}>
              Force Engine Tick (Simulate 4H)
            </button>
            <button 
              className="btn" 
              style={{ background: 'var(--surface)', color: 'var(--text)', border: '1px solid var(--border)' }}
              onClick={() => {
                if (!token) {
                  router.push("/login");
                } else {
                  router.push("/algorithms");
                }
              }}
            >
              ⚙️ Algorithms & Portfolios
            </button>
          </div>
        </div>

        <section aria-label="แหล่งข่าว" style={{ background: 'var(--panel-bg)', border: '1px solid var(--border)', borderRadius: '16px', padding: '1.25rem 1.5rem', marginBottom: '2rem' }}>
          {(() => {
            const x = news ? todaysNews(news) : null;
            const names = (l: { base: string }[]) => l.map(n => n.base).join(', ');
            const [color, text] = !x ? ['var(--text-muted)', newsFailed ? 'เช็กข่าวไม่ได้ตอนนี้' : 'กำลังเช็กข่าว...']
              : x.matched.length ? ['var(--success)', `วันนี้มี ${x.matched.length} ข่าวเข้าเงื่อนไข: ${names(x.matched)}`]
              : x.lost.length ? ['var(--danger)', `วันนี้บอทพลาดข่าว: ${names(x.lost)}`]
              : ['var(--text-muted)', 'วันนี้ยังไม่พบข่าวเข้าเงื่อนไข'];
            return (
              <>
                <div style={{ display: 'flex', flexWrap: 'wrap', justifyContent: 'space-between', alignItems: 'center', gap: '0.75rem' }}>
                  <div>
                    <div style={{ color: 'var(--text-muted)', fontSize: '0.8rem' }}>ข่าว list เหรียญ</div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '0.6rem', fontSize: '1.1rem', fontWeight: 600 }}>
                      <span aria-hidden="true" style={{ width: '0.6rem', height: '0.6rem', borderRadius: '50%', background: color, flex: 'none' }} />
                      <span>{text}</span>
                    </div>
                  </div>
                  <Link href="/news" style={{ border: '1px solid var(--border)', borderRadius: '8px', padding: '0.5rem 1rem', fontSize: '0.9rem', fontWeight: 600, whiteSpace: 'nowrap' }}>ดูข่าววันนี้ ➔</Link>
                </div>
                {news && (
                  <div style={{ borderTop: '1px solid var(--border)', marginTop: '1rem', paddingTop: '1rem' }}>
                    <NewsSources sources={news.sources} />
                  </div>
                )}
                {x && x.broken.length > 0 && (
                  <div role="alert" style={{ color: '#fbbf24', fontSize: '0.85rem', marginTop: '1rem' }}>⚠️ {x.broken.map(s => s.ok ? `${s.name} ได้ข่าวไม่ครบ` : `${s.name} อ่านไม่ได้`).join(' · ')} จึงอาจมีข่าวที่บอทไม่เห็น</div>
                )}
              </>
            );
          })()}
        </section>

        <div className="dashboard-grid grid grid-cols-1 xl:grid-cols-2 gap-8">
          {displayPortfolios.length === 0 ? (
            <div style={{gridColumn: '1 / -1', textAlign: 'center', color: 'var(--text-muted)'}}>
              <h3>No portfolios found.</h3>
              <p>Trigger an Engine Tick to start trading.</p>
            </div>
          ) : (
            displayPortfolios.map(port => (
              <div className="card" key={port.id}>
                <h2>
                  {port.algorithm_name}{' '}
                  <span style={{ fontSize: '0.7rem', padding: '2px 8px', borderRadius: '999px', verticalAlign: 'middle', background: port.execution_type === 'real' ? 'rgba(239,68,68,0.2)' : 'rgba(59,130,246,0.2)', color: port.execution_type === 'real' ? 'var(--danger)' : 'var(--accent)' }}>
                    {port.execution_type === 'real' ? 'REAL' : 'PAPER'}
                  </span>
                  {port.is_paused ? <span style={{ fontSize: '0.7rem', marginLeft: '6px', color: 'var(--text-muted)', verticalAlign: 'middle' }}>⏸ PAUSED</span> : null}
                </h2>
                {port.algorithm && port.algorithm.name !== port.algorithm_name && (
                  <div style={{ color: 'var(--text-muted)', fontSize: '0.8rem', marginBottom: '0.5rem' }}>🧠 Algorithm: {port.algorithm.name}</div>
                )}
                {port.description && (
                  <p style={{ color: 'var(--text-muted)', fontSize: '0.85rem', marginBottom: '1rem', fontStyle: 'italic' }}>
                    {port.description}
                  </p>
                )}
                
                <div style={{ color: 'var(--text-muted)', fontSize: '0.9rem', marginBottom: '0.5rem' }}>
                  Total Value
                </div>
                <div style={{ display: 'flex', alignItems: 'baseline', gap: '1rem', marginBottom: '1rem' }}>
                  <div className="balance" style={{ fontSize: '2.5rem', margin: 0 }}>
                    ${calculateTotalValue(port).toFixed(2)}
                  </div>
                  {(() => {
                    const totalVal = calculateTotalValue(port);
                    const initial = port.initial_balance || 10000.0;
                    const pnlUsd = totalVal - initial;
                    const pnlPct = (pnlUsd / initial) * 100;
                    const isProfit = pnlUsd >= 0;
                    const color = isProfit ? 'var(--success)' : 'var(--danger)';
                    const sign = isProfit ? '+' : '';
                    const isUsdt = !!showPnlUsdt[port.id];
                    return (
                      <div 
                        onClick={() => setShowPnlUsdt(prev => ({ ...prev, [port.id]: !prev[port.id] }))} 
                        style={{ color, fontWeight: 'bold', fontSize: '1.2rem', cursor: 'pointer', userSelect: 'none', transition: 'all 0.2s' }}
                        title="Click to toggle USDT / %"
                        className="hover:opacity-80"
                      >
                        {isUsdt ? `(${sign}$${pnlUsd.toFixed(2)})` : `(${sign}${pnlPct.toFixed(2)}%)`}
                      </div>
                    );
                  })()}
                </div>
                {priceWarning(port) && (
                  <div role="alert" style={{ color: '#fbbf24', fontSize: '0.85rem', marginBottom: '0.75rem' }}>⚠️ {priceWarning(port)}</div>
                )}
                <div style={{ color: 'var(--success)', fontWeight: 'bold', fontSize: '1.1rem' }}>
                  Cash Balance: ${port.balance_usd.toFixed(2)}
                </div>
                
                <div className="flex flex-wrap items-center gap-3 mt-4 mb-2 text-xs text-slate-300 font-medium">
                  <div className="flex items-center gap-1.5 bg-white/5 px-2.5 py-1.5 rounded-md border border-white/10 shadow-sm">
                    <span title="Started Date">🗓️</span> <span>{new Date(port.created_at).toLocaleDateString()}</span>
                  </div>
                  <div className="flex items-center gap-1.5 bg-white/5 px-2.5 py-1.5 rounded-md border border-white/10 shadow-sm">
                    <span title="Duration">⏱️</span> <span>{Math.max(1, Math.floor((new Date().getTime() - new Date(port.created_at).getTime()) / (1000 * 60 * 60 * 24)))} Days</span>
                  </div>
                  <div className="flex items-center gap-1.5 bg-white/5 px-2.5 py-1.5 rounded-md border border-white/10 shadow-sm">
                    <span title="Initial Balance">💰</span> <span>${(port.initial_balance || 10000.0).toFixed(2)} Initial</span>
                  </div>
                </div>
                
                <h3 style={{color: 'var(--text-muted)', fontSize: '0.9rem', textTransform: 'uppercase', letterSpacing: '1px', marginTop: '2rem'}}>Current Positions</h3>
                {((port.positions && port.positions.length > 0) || (port.futures_positions && port.futures_positions.length > 0)) ? (
                  <div className="overflow-x-auto">
                    <table className="exchange-table min-w-full">
                      <thead>
                        <tr>
                          <th>Symbol</th>
                          <th>Lot Size</th>
                          <th>Avg Price</th>
                          <th>Initial Cost</th>
                          <th>Current Value</th>
                          <th>SL / TP</th>
                          <th>PnL</th>
                        </tr>
                      </thead>
                      <tbody>
                        {groupPositions([...(port.positions || []), ...(port.futures_positions || [])]).map((pos: any) => {
                          const known = livePriceOf(port, pos);
                          const livePrice = known ?? pos.avg_entry_price;
                          const isFutures = pos.direction !== undefined;
                          const initialCost = pos.amount * pos.avg_entry_price * (isFutures ? contractSize(port, pos.symbol) : 1);

                          let pnlUsd = 0;
                          let currentValue = 0;

                          if (isFutures) {
                              pnlUsd = futuresPnl(port, pos, livePrice);
                              currentValue = pnlUsd; // For futures, we show PnL as current value or Margin (just show PnL for simplicity)
                          } else {
                              currentValue = pos.amount * livePrice;
                              pnlUsd = currentValue - initialCost;
                          }
                          const pnlPct = (pnlUsd / initialCost) * 100;
                          const pnlColor = pnlUsd >= 0 ? 'var(--success)' : 'var(--danger)';
                          const pnlSign = pnlUsd >= 0 ? '+' : '';

                          return (
                            <tr key={pos.lot_kind ? `lot-${pos.id}` : `${pos.symbol}|${pos.direction || "SPOT"}`}>
                              <td style={{fontWeight: '600'}}>
                                {pos.symbol} {pos.direction ? <span style={{color: pos.direction === 'LONG' ? 'var(--success)' : 'var(--danger)', fontSize: '0.8rem'}}>({pos.direction})</span> : ''}
                                {pos.lot_kind && (
                                  <div style={{color: 'var(--text-muted)', fontSize: '0.7rem', fontWeight: 400}}>
                                    {pos.lot_kind}{pos.book ? ` · book ${pos.book}` : ''}{pos.entry_time ? ` · ${Math.max(0, (Date.now() - new Date(pos.entry_time + '+07:00').getTime()) / 86400000).toFixed(1)}d` : ''}
                                  </div>
                                )}
                              </td>
                              <td>{fmtNum(pos.amount)}</td>
                              <td>${fmtNum(pos.avg_entry_price)}</td>
                              <td>{isFutures ? (pos.lot_kind ? `$${initialCost.toFixed(2)}` : '-') : `$${initialCost.toFixed(2)} USDT`}</td>
                              <td>{isFutures ? (pos.lot_kind && known !== null ? `$${(pos.amount * livePrice).toFixed(2)}` : '-') : `$${currentValue.toFixed(2)} USDT`}</td>
                              <td style={{fontSize: '0.8rem', whiteSpace: 'nowrap'}}>
                                {pos.sl || pos.tp ? (
                                  <>
                                    {pos.sl ? <div style={{color: 'var(--danger)'}}>SL {fmtNum(pos.sl)}</div> : null}
                                    {pos.tp ? <div style={{color: 'var(--success)'}}>TP {fmtNum(pos.tp)}</div> : null}
                                  </>
                                ) : <span style={{color: 'var(--text-muted)'}}>-</span>}
                              </td>
                              <td style={{color: pnlColor, fontWeight: 'bold'}}>
                                {known === null ? <span style={{color: 'var(--text-muted)'}}>no price</span> : <>{pnlSign}{pnlUsd.toFixed(2)} USDT ({pnlSign}{pnlPct.toFixed(2)}%)</>}
                              </td>
                            </tr>
                          );
                        })}
                      </tbody>
                    </table>
                  </div>
                ) : (
                  <p style={{color: 'var(--text-muted)', fontStyle: 'italic'}}>Holding 100% USDT (No active positions)</p>
                )}
                <div style={{marginTop: '2rem', display: 'flex', flexDirection: 'column', gap: '1rem'}}>
                  <Link href={`/history/${port.id}`} passHref>
                    <button className="btn" style={{width: '100%', background: 'linear-gradient(135deg, #10b981 0%, #059669 100%)', padding: '1rem'}}>
                      View Full Trading History ➔
                    </button>
                  </Link>
                </div>
              </div>
            ))
          )}
        </div>
      </div>
    </>
  );
}
