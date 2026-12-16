"use client";
import React, { useEffect, useState } from 'react';
import Link from 'next/link';
import { useRouter } from 'next/navigation';
import LoadingSpinner from '../../components/LoadingSpinner';
import { useAuth } from '@/context/AuthContext';

type Algorithm = {
  id: number;
  name: string;
  description?: string;
  file_name: string;
  algo_type: string;
  trading_type: string;
  portfolio_count: number;
};

const panel: React.CSSProperties = {
  padding: '0.5rem 1rem', borderRadius: '6px', border: '1px solid var(--border)',
  background: 'var(--panel-bg)', color: 'var(--text-main)', cursor: 'pointer',
};
const input: React.CSSProperties = {
  width: '100%', padding: '0.7rem 0.9rem', borderRadius: '8px', border: '1px solid var(--border)',
  background: 'rgba(0,0,0,0.3)', color: 'var(--text-main)', fontSize: '1rem',
};
const label: React.CSSProperties = {
  display: 'block', color: 'var(--text-muted)', fontSize: '0.8rem', textTransform: 'uppercase',
  letterSpacing: '1px', marginBottom: '0.5rem', marginTop: '1.25rem',
};

export default function AlgorithmsDashboard() {
  const API_URL = process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000';

  const [portfolios, setPortfolios] = useState<any[]>([]);
  const [algorithms, setAlgorithms] = useState<Algorithm[]>([]);
  const [loading, setLoading] = useState(true);
  const { token, isReady, logout } = useAuth();
  const router = useRouter();

  // New portfolio form
  const [mode, setMode] = useState<'paper' | 'real'>('paper');
  const [algoId, setAlgoId] = useState<number | null>(null);
  const [money, setMoney] = useState('10000');
  const [portName, setPortName] = useState('');
  const [submitting, setSubmitting] = useState(false);

  // Register algorithm form
  const [showRegister, setShowRegister] = useState(false);
  const [files, setFiles] = useState<string[]>([]);
  const [reg, setReg] = useState({ name: '', file_name: '', description: '', algo_type: 'crypto', trading_type: 'spot' });

  useEffect(() => {
    if (isReady && !token) router.push('/login');
  }, [isReady, token, router]);

  const authHeaders = (json = false): Record<string, string> => ({
    'Authorization': `Bearer ${token}`,
    ...(json ? { 'Content-Type': 'application/json' } : {}),
  });

  const fetchAll = async () => {
    try {
      const [pRes, aRes] = await Promise.all([fetch(`${API_URL}/portfolios`), fetch(`${API_URL}/algorithms`)]);
      setPortfolios(await pRes.json());
      const algos: Algorithm[] = await aRes.json();
      setAlgorithms(algos);
      setAlgoId(prev => prev ?? (algos[0]?.id ?? null));
    } catch (e) {
      console.error("Error fetching data:", e);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => { fetchAll(); }, []);

  const post = async (path: string, method = 'POST') => {
    if (!token) return;
    try {
      const res = await fetch(`${API_URL}${path}`, { method, headers: authHeaders() });
      if (!res.ok) {
        const err = await res.json().catch(() => ({}));
        alert(err.detail || `Request failed (${res.status})`);
      }
      fetchAll();
    } catch (e) {
      alert("Request failed");
    }
  };

  const selectedAlgo = algorithms.find(a => a.id === algoId);

  const handleStart = async () => {
    if (!token || !selectedAlgo) return;
    const amount = parseFloat(money);
    if (!(amount > 0)) { alert("Enter a starting balance greater than 0"); return; }
    if (mode === 'real') {
      const venue = selectedAlgo.algo_type === 'forex' ? 'your MT5 account' : 'your Binance account';
      if (!confirm(`REAL MONEY: "${selectedAlgo.name}" will place live orders on ${venue} with a budget of ${amount}. Continue?`)) return;
    }
    setSubmitting(true);
    try {
      const res = await fetch(`${API_URL}/portfolios`, {
        method: 'POST',
        headers: authHeaders(true),
        body: JSON.stringify({
          name: portName.trim() || null,
          algorithm_id: selectedAlgo.id,
          execution_type: mode,
          initial_balance: amount,
        }),
      });
      const data = await res.json();
      if (!res.ok) { alert(data.detail || 'Failed to create portfolio'); return; }
      setPortName('');
      fetchAll();
    } catch (e) {
      alert("Failed to create portfolio");
    } finally {
      setSubmitting(false);
    }
  };

  const openRegister = async () => {
    setShowRegister(v => !v);
    if (!token) return;
    try {
      const res = await fetch(`${API_URL}/algorithms/files`, { headers: authHeaders() });
      const data = await res.json();
      setFiles(data.files || []);
    } catch (e) { /* ignore */ }
  };

  const handleRegister = async () => {
    if (!token) return;
    const res = await fetch(`${API_URL}/algorithms`, {
      method: 'POST', headers: authHeaders(true), body: JSON.stringify(reg),
    });
    const data = await res.json();
    if (!res.ok) { alert(data.detail || 'Failed to register algorithm'); return; }
    setReg({ name: '', file_name: '', description: '', algo_type: 'crypto', trading_type: 'spot' });
    setShowRegister(false);
    setAlgoId(data.id);
    fetchAll();
  };

  const handleDelete = (id: number) => {
    if (confirm("Delete this portfolio? It will stop trading completely.")) post(`/portfolios/${id}`, 'DELETE');
  };

  if (loading) return <LoadingSpinner text="Loading Algorithms..." />;

  const usedFiles = new Set(algorithms.map(a => a.file_name));

  return (
    <div className="container">
      <div className="header" style={{ marginBottom: '2rem', position: 'relative' }}>
        {token && (
          <button
            onClick={logout}
            className="px-4 py-2 bg-transparent border border-red-500 text-red-500 rounded-lg hover:bg-red-500/10 transition-colors"
            style={{ position: 'absolute', top: 0, right: 0 }}
          >
            Logout
          </button>
        )}
        <Link href="/" passHref>
          <button className="btn" style={{ ...panel, marginBottom: '1rem' }}>← Back to Dashboard</button>
        </Link>
        <h1>⚙️ Algorithms & Portfolios</h1>
        <p>Pick an algorithm from the library, choose paper or real, set your money, and go. One algorithm can run in many portfolios.</p>
      </div>

      {/* ---------- New portfolio ---------- */}
      <div className="card" style={{ marginBottom: '2rem' }}>
        <h2>🚀 Start a New Portfolio</h2>

        <span style={label}>1. Mode</span>
        <div style={{ display: 'flex', gap: '0.75rem' }}>
          {(['paper', 'real'] as const).map(m => (
            <button
              key={m}
              onClick={() => setMode(m)}
              style={{
                ...panel, flex: 1, padding: '0.9rem', fontWeight: 'bold',
                borderColor: mode === m ? (m === 'real' ? 'var(--danger)' : 'var(--accent)') : 'var(--border)',
                background: mode === m ? (m === 'real' ? 'rgba(239,68,68,0.15)' : 'rgba(59,130,246,0.15)') : 'var(--panel-bg)',
              }}
            >
              {m === 'paper' ? '📝 Paper (simulated)' : '💸 Real (live orders)'}
            </button>
          ))}
        </div>

        <span style={label}>2. Algorithm</span>
        <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
          {algorithms.map(a => (
            <button
              key={a.id}
              onClick={() => setAlgoId(a.id)}
              style={{
                ...panel, textAlign: 'left', padding: '0.9rem',
                borderColor: algoId === a.id ? 'var(--accent)' : 'var(--border)',
                background: algoId === a.id ? 'rgba(59,130,246,0.15)' : 'var(--panel-bg)',
              }}
            >
              <div style={{ fontWeight: 'bold' }}>{a.name}</div>
              <div style={{ fontSize: '0.75rem', color: 'var(--text-muted)', marginTop: '0.25rem' }}>
                {a.algo_type} · {a.trading_type} · {a.file_name} · {a.portfolio_count} running
              </div>
              {a.description && (
                <div style={{ fontSize: '0.8rem', color: 'var(--text-muted)', marginTop: '0.4rem', fontStyle: 'italic', display: '-webkit-box', WebkitLineClamp: 2, WebkitBoxOrient: 'vertical', overflow: 'hidden' }}>
                  {a.description}
                </div>
              )}
            </button>
          ))}
        </div>
        <button onClick={openRegister} style={{ ...panel, marginTop: '0.75rem', fontSize: '0.85rem' }}>
          {showRegister ? '✕ Cancel' : '＋ Add algorithm to library'}
        </button>

        {showRegister && (
          <div style={{ marginTop: '1rem', padding: '1rem', border: '1px dashed var(--border)', borderRadius: '8px' }}>
            <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
              <div>
                <span style={{ ...label, marginTop: 0 }}>Name</span>
                <input style={input} value={reg.name} onChange={e => setReg({ ...reg, name: e.target.value })} placeholder="e.g. V4 ver2" />
              </div>
              <div>
                <span style={{ ...label, marginTop: 0 }}>File (backend/algorithms)</span>
                <select style={input} value={reg.file_name} onChange={e => setReg({ ...reg, file_name: e.target.value })}>
                  <option value="">Select file…</option>
                  {files.map(f => <option key={f} value={f}>{f}{usedFiles.has(f) ? ' (already in library)' : ''}</option>)}
                </select>
              </div>
              <div>
                <span style={{ ...label, marginTop: 0 }}>Market</span>
                <select style={input} value={reg.algo_type} onChange={e => setReg({ ...reg, algo_type: e.target.value })}>
                  <option value="crypto">Crypto (Binance)</option>
                  <option value="forex">Forex / Gold (MT5)</option>
                  <option value="stock">Stock</option>
                </select>
              </div>
              <div>
                <span style={{ ...label, marginTop: 0 }}>Trading type</span>
                <select style={input} value={reg.trading_type} onChange={e => setReg({ ...reg, trading_type: e.target.value })}>
                  <option value="spot">Spot</option>
                  <option value="future">Future</option>
                </select>
              </div>
            </div>
            <span style={label}>Description</span>
            <input style={input} value={reg.description} onChange={e => setReg({ ...reg, description: e.target.value })} />
            <button className="btn" style={{ marginTop: '1rem' }} onClick={handleRegister} disabled={!reg.name || !reg.file_name}>
              Save to library
            </button>
          </div>
        )}

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <span style={label}>3. Starting money (USD{selectedAlgo?.algo_type === 'forex' ? ' / USC for cent accounts' : ''})</span>
            <input style={input} type="number" min="0" step="any" value={money} onChange={e => setMoney(e.target.value)} />
          </div>
          <div>
            <span style={label}>Portfolio name (optional)</span>
            <input
              style={input}
              value={portName}
              onChange={e => setPortName(e.target.value)}
              placeholder={selectedAlgo ? `${selectedAlgo.name} - ${mode.toUpperCase()} #${selectedAlgo.portfolio_count + 1}` : ''}
            />
          </div>
        </div>


        {mode === 'real' && (
          <p style={{ marginTop: '1rem', color: 'var(--danger)', fontSize: '0.9rem' }}>
            ⚠️ Real mode sends live orders to {selectedAlgo?.algo_type === 'forex' ? 'MT5' : 'Binance'}. The starting money is the budget this portfolio may use;
            several real portfolios can share one exchange account.
          </p>
        )}

        <button
          className="btn"
          onClick={handleStart}
          disabled={submitting || !selectedAlgo}
          style={{ width: '100%', marginTop: '1.5rem', padding: '1rem', fontSize: '1.1rem', background: mode === 'real' ? 'linear-gradient(135deg, #ef4444 0%, #b91c1c 100%)' : undefined }}
        >
          {submitting ? 'Starting…' : `▶ Go — start ${mode.toUpperCase()} portfolio`}
        </button>
      </div>

      {/* ---------- Running portfolios ---------- */}
      <div className="card overflow-x-auto">
        <h2>📂 Portfolios</h2>
        <table className="exchange-table min-w-full">
          <thead>
            <tr>
              <th>Portfolio</th>
              <th>Balance</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {portfolios.length === 0 ? (
              <tr>
                <td colSpan={3} style={{ textAlign: 'center', color: 'var(--text-muted)' }}>No portfolios yet. Start one above.</td>
              </tr>
            ) : (
              portfolios.map(port => {
                const investedValue = port.positions?.reduce((acc: number, pos: any) => acc + (pos.amount * pos.avg_entry_price), 0) || 0;
                const totalValue = port.balance_usd + investedValue;
                const initial = port.initial_balance || 10000.0;
                const pnl = totalValue - initial;
                const pnlSign = pnl >= 0 ? '+' : '';
                const pnlColor = pnl >= 0 ? 'var(--success)' : 'var(--danger)';
                const isReal = port.execution_type === 'real';

                return (
                  <tr key={port.id}>
                    <td style={{ fontWeight: 'bold' }}>
                      {port.algorithm_name}{' '}
                      <span style={{ fontSize: '0.7rem', padding: '2px 8px', borderRadius: '999px', marginLeft: '4px', background: isReal ? 'rgba(239,68,68,0.2)' : 'rgba(59,130,246,0.2)', color: isReal ? 'var(--danger)' : 'var(--accent)' }}>
                        {isReal ? 'REAL' : 'PAPER'}
                      </span>
                      {port.is_paused ? <span style={{ fontSize: '0.7rem', marginLeft: '6px', color: 'var(--text-muted)' }}>⏸ PAUSED</span> : null}
                      <br />
                      <span style={{ fontSize: '0.8rem', color: 'var(--text-muted)', fontWeight: 'normal' }}>
                        Algo: {port.algorithm?.name || port.file_name || 'Unknown'} | View: {port.is_hidden ? '🙈 Hidden' : '👁️ Visible'}
                      </span>
                    </td>
                    <td>
                      <div style={{ display: 'flex', flexDirection: 'column', gap: '4px' }}>
                        <span style={{ fontSize: '1.2rem', fontWeight: 'bold' }}>${totalValue.toFixed(2)}</span>
                        <span style={{ color: pnlColor, fontSize: '0.9rem', fontWeight: 'bold' }}>
                          ({pnlSign}${pnl.toFixed(2)} from ${initial.toFixed(0)})
                        </span>
                      </div>
                    </td>
                    <td>
                      <div style={{ display: 'flex', gap: '0.5rem', flexWrap: 'wrap' }}>
                        <button onClick={() => post(`/portfolios/${port.id}/toggle_pause`)} style={panel}>
                          {port.is_paused ? '▶ Resume' : '⏸ Pause'}
                        </button>
                        <button onClick={() => post(`/portfolios/${port.id}/toggle_hide`)} style={panel}>
                          {port.is_hidden ? 'Show' : 'Hide'}
                        </button>
                        <button onClick={() => handleDelete(port.id)} style={{ ...panel, border: 'none', background: 'var(--danger)', color: 'white' }}>
                          Delete
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
