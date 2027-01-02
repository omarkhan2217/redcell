import type { ApiClient } from '../client';
import type { DiskImage, DiskUsage, Server } from '../types';

const GB = 1024 ** 3;
const MB = 1024 ** 2;
const REDCELL = 'ghcr.io/martian56/redcell-';
const HOST = 'host';
const SHARED_LAYERS = 0.82;

const delay = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));
const daysAgo = (n: number) => new Date(Date.now() - n * 86_400_000).toISOString();

export const mockLowDisk = () => globalThis.localStorage?.getItem('rc-mock-low-disk') === '1';

const ORDER: Record<DiskImage['state'], number> = { old: 0, unused: 1, in_use: 2 };
const USED = 'Used by 1 container';
const EXPECTED = 'Expected by this release';

interface Machine {
  total: number;
  free: number;
  images: DiskImage[];
}

let serial = 0;
function image(
  repository: string,
  tag: string | null,
  version: string | null,
  size: number,
  age: number,
  state: DiskImage['state'],
  reason: string,
): DiskImage {
  serial += 1;
  return {
    id: `sha256:${serial.toString(16).padStart(64, '0')}`,
    repository,
    tags: tag ? [tag] : [],
    version,
    size: Math.round(size),
    createdAt: daysAgo(age),
    state,
    reason,
  };
}

const oldImage = (app: string, version: string, size: number, age: number) =>
  image(REDCELL + app, null, version, size, age, 'old', 'Left over from an earlier version');

function machines(): Record<string, Machine> {
  return {
    [HOST]: {
      total: 149.9 * GB,
      free: (mockLowDisk() ? 3.4 : 38.2) * GB,
      images: [
        oldImage('kali', '1.2.0', 7.1 * GB, 41),
        oldImage('worker', '0.3.1', 1.3 * GB, 16),
        oldImage('api', '0.3.1', 1.2 * GB, 16),
        image(`${REDCELL}mobile`, 'latest', '1.1.0', 8.4 * GB, 23, 'in_use', EXPECTED),
        image(`${REDCELL}kali`, 'latest', '1.3.0', 7.3 * GB, 23, 'in_use', EXPECTED),
        image(`${REDCELL}worker`, 'latest', '0.3.2', 1.3 * GB, 13, 'in_use', USED),
        image(`${REDCELL}api`, 'latest', '0.3.2', 1.2 * GB, 13, 'in_use', USED),
        image('pgvector/pgvector', 'pg16', null, 438 * MB, 52, 'in_use', USED),
        image('chrislusf/seaweedfs', '3.97', null, 214 * MB, 120, 'in_use', USED),
        image(`${REDCELL}web`, 'latest', '0.3.2', 64 * MB, 13, 'in_use', USED),
        image('caddy', '2-alpine', null, 51 * MB, 38, 'in_use', USED),
        image('redis', '7-alpine', null, 41 * MB, 47, 'in_use', USED),
      ],
    },
    'srv-1': {
      total: 78.6 * GB,
      free: 21.7 * GB,
      images: [
        oldImage('kali', '1.2.0', 7.1 * GB, 41),
        oldImage('kali', '1.1.0', 6.8 * GB, 75),
        image(`${REDCELL}kali`, 'latest', '1.3.0', 7.3 * GB, 23, 'in_use', USED),
        image('redroid/redroid', '13.0.0_64only-latest', null, 2.1 * GB, 190, 'in_use', EXPECTED),
      ],
    },
    'srv-2': {
      total: 38.1 * GB,
      free: 24.9 * GB,
      images: [image(`${REDCELL}kali`, 'latest', '1.3.0', 7.3 * GB, 23, 'in_use', USED)],
    },
  };
}

export function createMockDisk({
  server,
  liveRuns,
}: {
  server: (id: string) => Server | undefined;
  liveRuns: (machine: string) => number;
}): Pick<ApiClient['system'], 'diskUsage' | 'cleanUpDisk'> {
  const known = machines();

  const require = (id: string) => {
    if (id === HOST) return undefined;
    const found = server(id);
    if (!found) throw Object.assign(new Error('404 Not Found'), { status: 404, detail: 'server not found' });
    return found;
  };
  const down = (found: Server | undefined) => found?.status === 'offline' || found?.status === 'error';

  const blocked = (machine: string) => {
    const live = liveRuns(machine);
    if (!live) return null;
    return live === 1
      ? 'A run is using this machine. Clean up after it ends.'
      : `${live} runs are using this machine. Clean up after they end.`;
  };

  return {
    async diskUsage(machine): Promise<DiskUsage> {
      await delay(machine === HOST ? 140 : 500);
      const base = { machine, error: null, note: null, disk: null, images: [], cleanupBlocked: blocked(machine) };
      if (down(require(machine)))
        return { ...base, reachable: false, error: 'The SSH connection timed out.' };
      const data = known[machine];
      if (!data)
        return {
          ...base,
          reachable: true,
          note: 'Docker is not installed here yet. It is installed the first time a session uses this server.',
          disk: { total: 40 * GB, used: 3 * GB, free: 37 * GB },
        };
      return {
        ...base,
        reachable: true,
        disk: { total: data.total, used: data.total - data.free, free: data.free },
        images: structuredClone(data.images).sort((a, b) => ORDER[a.state] - ORDER[b.state] || b.size - a.size),
      };
    },
    async cleanUpDisk(machine, images) {
      await delay(900);
      const reason = blocked(machine);
      const found = require(machine);
      if (reason) throw Object.assign(new Error('409 Conflict'), { status: 409, detail: reason });
      if (down(found))
        throw Object.assign(new Error('502 Bad Gateway'), {
          status: 502,
          detail: 'Could not reach this machine: The SSH connection timed out.',
        });
      const data = known[machine];
      const removed = data?.images.filter((i) => i.state === 'old' && images.includes(i.id)) ?? [];
      const reclaimed = Math.round(removed.reduce((sum, i) => sum + i.size, 0) * SHARED_LAYERS);
      if (data) {
        data.images = data.images.filter((i) => !removed.includes(i));
        data.free += reclaimed;
      }
      return { removed, failed: [], reclaimed };
    },
  };
}
