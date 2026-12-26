import { noticesFrom } from '@/lib/notices';

export const runtime = 'edge';
export const preferredRegion = 'bom1';
export const dynamic = 'force-dynamic';

export const GET = () => noticesFrom('bom1');
