"use client";
import React, { useEffect, useState } from 'react';
import Link from 'next/link';
import { useParams } from 'next/navigation';
import LoadingSpinner from '../../../components/LoadingSpinner';

export default function HistoryPage() {
  const params = useParams();
  const id = params.id;
  const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

  const [portfolio, setPortfolio] = useState<any>(null);
  const [loading, setLoading] = useState(true);
  const [expandedRows, setExpandedRows] = useState<Record<string, boolean>>({});
  const [showThaiTime, setShowThaiTime] = useState(false);
  const [searchTerm, setSearchTerm] = useState("");
  const [page, setPage] = useState(1);
  const [totalPages, setTotalPages] = useState(1);
  const limit = 10;

  useEffect(() => {
    if (!id) return;
    
    const fetchHistory = async () => {
      try {
        setLoading(true);
        const portRes = await fetch(`${API_URL}/portfolios`);
        const allPorts = await portRes.json();
        const currentPort = allPorts.find((p: any) => p.id === Number(id));
        
        if (currentPort) {
          const searchParam = searchTerm ? `&search=${searchTerm}` : '';
          const endpoint = currentPort.trading_type === 'future' ? 'futures_trades' : 'trades';
          const trRes = await fetch(`${API_URL}/${endpoint}/${id}?page=${page}&limit=${limit}${searchParam}`);
          const tradesData = await trRes.json();
          setPortfolio({ ...currentPort, trades: tradesData.data });
          setTotalPages(tradesData.total_pages || 1);
        }
      } catch (e) {
        console.error("Error fetching history:", e);
      } finally {
        setLoading(false);
      }
    };
    
    const timer = setTimeout(() => {
      fetchHistory();
    }, 300);
    return () => clearTimeout(timer);
  }, [id, API_URL, page, searchTerm]);

  // Reset page to 1 when search term changes
  useEffect(() => {
    setPage(1);
  }, [searchTerm]);

  const toggleRow = (tradeId: string) => {
    setExpandedRows(prev => ({ ...prev, [tradeId]: !prev[tradeId] }));
  };

  const formatTime = (isoString: string) => {
    const d = new Date(isoString);
    if (showThaiTime) {
      return d.toLocaleString('en-US', { timeZone: 'Asia/Bangkok' }) + ' (ICT)';
    } else {
      return d.toLocaleString('en-US', { timeZone: 'America/New_York' }) + ' (EST)';
    }
  };

  if (loading) return <LoadingSpinner text="Loading History..." />;
  if (!portfolio) return <div className="container" style={{textAlign: 'center', marginTop: '50px'}}>Portfolio not found.</div>;

  return (
    <div className="container">
      <div style={{marginBottom: '2rem'}}>
        <Link href="/" style={{color: 'var(--accent)', textDecoration: 'none', fontWeight: 'bold'}}>
          ← Back to Dashboard
        </Link>
      </div>

      <div className="card relative">
        <div className="flex flex-col md:flex-row justify-between items-start md:items-center mb-6 gap-4">
          <div>
            <h2 style={{borderBottom: 'none', paddingBottom: 0, marginBottom: '0.5rem'}}>
              {portfolio.algorithm_name} - Trading History
            </h2>
            <p style={{ color: 'var(--text-muted)', fontSize: '0.85rem', margin: 0 }}>
              Detailed record of all trades and logic analysis.
            </p>
          </div>
          <div className="relative w-full md:w-64">
            <span className="absolute inset-y-0 left-0 flex items-center pl-3 text-gray-400">🔍</span>
            <input 
              type="text" 
              placeholder="Search symbol or date..." 
              value={searchTerm}
              onChange={(e) => setSearchTerm(e.target.value)}
              className="w-full bg-black/40 border border-slate-600 rounded-full py-2 pl-10 pr-4 text-sm text-white focus:outline-none focus:border-[var(--accent)] focus:ring-1 focus:ring-[var(--accent)] transition-all"
            />
          </div>
        </div>

        {portfolio.trades && portfolio.trades.length > 0 ? (
          <div className="overflow-x-auto">
            <table className="exchange-table expandable-table">
              <thead>
              <tr>
                <th onClick={() => setShowThaiTime(!showThaiTime)} style={{cursor: 'pointer', textDecoration: 'underline dotted'}}>
                  Datetime ⏱️
                </th>
                <th>Symbol</th>
                <th>Action</th>
                <th>Exec. Price</th>
                <th>Amount</th>
                <th>Total (USDT)</th>
                <th>SL / TP</th>
                <th>Fee</th>
                <th>Realized PnL</th>
              </tr>
            </thead>
            <tbody>
              {(portfolio.trades || [])
                .map((trade: any) => {
                const isExpanded = !!expandedRows[`${trade.id}`];
                const parsed = trade.reason ? (() => { try { return JSON.parse(trade.reason); } catch(e) { return null; } })() : null;
                // Plain-text reasons (older trades) still get a details panel
                const reasonData = parsed && typeof parsed === 'object' ? parsed : (trade.reason ? { reason: trade.reason } : null);
                const fmtNum = (x: number) => (Math.abs(x) < 1 ? x.toPrecision(4) : x.toFixed(4));
                const totalUsdt = trade.amount * trade.price;
                const isFutures = !!trade.direction;
                const displayAction = isFutures ? `${trade.action} ${trade.direction}` : trade.action;
                const actionColor = (trade.action === 'BUY' || (isFutures && trade.direction === 'LONG' && trade.action === 'OPEN') || (isFutures && trade.direction === 'SHORT' && trade.action === 'CLOSE')) ? 'var(--success)' : 'var(--danger)';

                let pnlDisplay = <span style={{color: 'var(--text-muted)'}}>-</span>;
                if ((trade.action === 'SELL' || (isFutures && trade.action === 'CLOSE')) && trade.profit_pct !== null && trade.profit_pct !== undefined) {
                  // For futures, profit_usd is usually stored directly in the DB
                  let profit_usd = trade.profit_usd;
                  
                  if (profit_usd === undefined || profit_usd === null) {
                      const buy_price = trade.price / (1 + trade.profit_pct / 100);
                      const buy_total = trade.amount * buy_price;
                      profit_usd = totalUsdt - buy_total;
                  }
                  
                  const pnlColor = profit_usd >= 0 ? 'var(--success)' : 'var(--danger)';
                  const sign = profit_usd >= 0 ? '+' : '';
                  const net = trade.net_profit_usd;
                  pnlDisplay = (
                    <span style={{color: pnlColor, fontWeight: 'bold'}}>
                      {sign}${profit_usd.toFixed(2)} ({sign}{trade.profit_pct.toFixed(2)}%)
                      {net !== null && net !== undefined && (
                        <div style={{fontSize: '0.75rem', fontWeight: 400, color: net >= 0 ? 'var(--success)' : 'var(--danger)'}}>
                          net after fees {net >= 0 ? '+' : ''}${net.toFixed(2)}
                        </div>
                      )}
                    </span>
                  );
                }

                return (
                  <React.Fragment key={trade.id}>
                    <tr onClick={() => toggleRow(`${trade.id}`)} className="clickable-row">
                      <td>{formatTime(trade.timestamp)}</td>
                      <td style={{fontWeight: 'bold'}}>{trade.symbol}</td>
                      <td style={{color: actionColor, fontWeight: 'bold'}}>{displayAction}</td>
                      <td>${fmtNum(trade.price)}</td>
                      <td>{fmtNum(trade.amount)}</td>
                      <td>${totalUsdt.toFixed(2)}</td>
                      <td style={{fontSize: '0.85rem', whiteSpace: 'nowrap'}}>
                        {reasonData?.stop_loss_price ? (
                          <div style={{color: 'var(--danger)', fontWeight: 'bold'}}>SL {fmtNum(reasonData.stop_loss_price)} (-${(reasonData.est_loss_usd || 0).toFixed(2)})</div>
                        ) : null}
                        {reasonData?.take_profit_price ? (
                          <div style={{color: 'var(--success)', fontWeight: 'bold'}}>TP {fmtNum(reasonData.take_profit_price)}</div>
                        ) : null}
                        {!reasonData?.stop_loss_price && !reasonData?.take_profit_price ? <span style={{color: 'var(--text-muted)'}}>-</span> : null}
                      </td>
                      <td style={{fontSize: '0.85rem'}}>
                        {trade.commission ? `$${trade.commission.toFixed(2)}` : <span style={{color: 'var(--text-muted)'}}>-</span>}
                      </td>
                      <td>{pnlDisplay}</td>
                    </tr>
                    {isExpanded && (
                      <tr className="expanded-row">
                        <td colSpan={9} style={{padding: '1.5rem', background: 'rgba(0,0,0,0.2)'}}>
                          

                          {/* Deep Decision Logic */}
                          {reasonData ? (
                            <div className="bg-black/40 p-4 sm:p-6 rounded-xl border border-slate-700/50 shadow-lg mt-4">
                              <h4 className="m-0 mb-4 text-slate-300 text-lg font-bold flex items-center gap-2">
                                <span>🎯</span> Detailed Decision Logic
                              </h4>
                              
                              <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-4">
                                {Object.entries(reasonData).map(([key, value]: [string, any]) => {
                                  if (typeof value === 'object') return null; // skip nested arrays/objects
                                  return (
                                    <div key={key} className="bg-white/5 rounded-lg p-3 border border-white/5">
                                      <div className="text-slate-400 text-xs uppercase tracking-wider mb-1 font-semibold">{key.replace(/_/g, ' ')}</div> 
                                      <div className="text-white font-medium break-words">{String(value)}</div>
                                    </div>
                                  );
                                })}
                              </div>
                            </div>
                          ) : (
                            <div style={{color: 'var(--text-muted)'}}>No deep decision logic available.</div>
                          )}

                        </td>
                      </tr>
                    )}
                  </React.Fragment>
                );
              })}
              </tbody>
            </table>
          </div>
        ) : (
          <p style={{color: 'var(--text-muted)', fontStyle: 'italic', textAlign: 'center', padding: '2rem'}}>No trades yet for this algorithm.</p>
        )}

        {/* Pagination Controls */}
        {portfolio.trades && portfolio.trades.length > 0 && totalPages > 1 && (
          <div className="flex justify-center items-center gap-2 sm:gap-4 mt-6">
            <button 
              className="btn text-sm sm:text-base" 
              style={{ padding: '0.4rem 0.8rem', background: page === 1 ? 'var(--surface)' : 'var(--accent)', cursor: page === 1 ? 'not-allowed' : 'pointer', opacity: page === 1 ? 0.5 : 1 }}
              disabled={page === 1}
              onClick={() => setPage(1)}
            >
              First
            </button>
            <button 
              className="btn text-sm sm:text-base" 
              style={{ padding: '0.4rem 0.8rem', background: page === 1 ? 'var(--surface)' : 'var(--accent)', cursor: page === 1 ? 'not-allowed' : 'pointer', opacity: page === 1 ? 0.5 : 1 }}
              disabled={page === 1}
              onClick={() => setPage(p => Math.max(1, p - 1))}
            >
              Prev
            </button>
            <span className="text-slate-300 font-bold px-2 text-sm sm:text-base whitespace-nowrap">
              Page {page} of {totalPages}
            </span>
            <button 
              className="btn text-sm sm:text-base" 
              style={{ padding: '0.4rem 0.8rem', background: page === totalPages ? 'var(--surface)' : 'var(--accent)', cursor: page === totalPages ? 'not-allowed' : 'pointer', opacity: page === totalPages ? 0.5 : 1 }}
              disabled={page === totalPages}
              onClick={() => setPage(p => Math.min(totalPages, p + 1))}
            >
              Next
            </button>
            <button 
              className="btn text-sm sm:text-base" 
              style={{ padding: '0.4rem 0.8rem', background: page === totalPages ? 'var(--surface)' : 'var(--accent)', cursor: page === totalPages ? 'not-allowed' : 'pointer', opacity: page === totalPages ? 0.5 : 1 }}
              disabled={page === totalPages}
              onClick={() => setPage(totalPages)}
            >
              Last
            </button>
          </div>
        )}
      </div>
    </div>
  );
}
