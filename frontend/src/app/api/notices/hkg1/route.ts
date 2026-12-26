import { noticesFrom } from '@/lib/notices';

export const runtime = 'edge';
export const preferredRegion = 'hkg1';
export const dynamic = 'force-dynamic';

export const GET = () => noticesFrom('hkg1');
