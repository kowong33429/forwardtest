// Reads the public listing notices of OKX and Upbit from a Vercel region, because they show the bot's own server only part of them (OKX) or nothing (Upbit).
// Fixed addresses only: it takes no input, needs no key and never places orders.
const UA = { 'User-Agent': 'Mozilla/5.0', 'Accept-Language': 'en-US' };
const OKX = ['https://www.okx.com', 'https://www.okx.cab'];
const UPBIT = 'https://api-manager.upbit.com/api/v1/announcements?os=web&page=1&per_page=20&category=trade';

type Notice = { t: string; title: string };
type Answer = { ok: boolean; pages: number | null; newest: string | null; error: string | null; notices: Notice[] };

const failed = (error: string): Answer => ({ ok: false, pages: null, newest: null, error, notices: [] });

async function read(url: string, parse: (d: never) => { pages: number; notices: Notice[] }): Promise<Answer> {
  try {
    const r = await fetch(url, { headers: UA, cache: 'no-store', signal: AbortSignal.timeout(8000) });
    if (!r.ok) return failed(`HTTP ${r.status}`);
    const x = parse(await r.json() as never);
    return { ok: x.notices.length > 0, pages: x.pages, newest: x.notices.map(n => n.t).sort().at(-1) ?? null, error: x.notices.length ? null : 'no notices in the answer', notices: x.notices };
  } catch (e) {
    return failed(e instanceof Error ? e.name : 'error');
  }
}

const parseOkx = (d: { data: { totalPage: string; details: { pTime: string; title: string }[] }[] }) => ({
  pages: Number(d.data[0].totalPage), notices: d.data[0].details.map(a => ({ t: new Date(Number(a.pTime)).toISOString(), title: a.title })) });
const parseUpbit = (d: { data: { total_pages: number; notices: { first_listed_at: string; title: string }[] } }) => ({
  pages: d.data.total_pages, notices: d.data.notices.map(n => ({ t: new Date(n.first_listed_at).toISOString(), title: n.title })) });

export async function noticesFrom(region: string): Promise<Response> {
  const [main, spare, upbit] = await Promise.all([
    ...OKX.map(h => read(`${h}/api/v5/support/announcements?annType=announcements-new-listings&page=1`, parseOkx)), read(UPBIT, parseUpbit)]);
  const okx = (spare.pages ?? 0) > (main.pages ?? 0) ? spare : main;      // whichever address shows more
  return Response.json({ asked: region, ran: process.env.VERCEL_REGION ?? 'local', checked: new Date().toISOString(), okx, upbit },
    { headers: { 'Cache-Control': 'public, s-maxage=120, stale-while-revalidate=60' } });      // visitors cannot make it hammer the exchanges
}
