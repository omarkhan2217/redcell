import { useEffect, useRef, useState } from 'react';
import type { DiskCleanupResult, DiskImage, DiskUsage as Usage } from '@redcell/api-client';
import { useCleanUpDisk, useDiskUsage, useMe, useServers } from '@/features/hooks';
import { useConfirm } from '@/components/ui/ConfirmDialog';
import { Select } from '@/components/ui/Dropdown';
import { LoadError, loadFailed } from '@/components/ui/LoadError';
import { Spinner } from '@/components/ui/primitives';
import { toast } from '@/components/ui/toast';
import { errorDetail } from '@/lib/errors';
import { formatBytes, shortDate } from '@/lib/format';
import { useUrlState } from '@/lib/urlState';

const HOST = 'host';
const LOW_DISK = 5 * 1024 ** 3;
const OWNER = 'ghcr.io/martian56/';

const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`;
const sizeOf = (images: DiskImage[]) => images.reduce((sum, i) => sum + i.size, 0);
const shortName = (i: DiskImage) => i.repository.replace(OWNER, '');
const labelOf = (i: DiskImage) => `${shortName(i)} ${i.version ?? i.tags[0] ?? 'untagged'}`;

function ageOf(iso: string | null | undefined): string {
  if (!iso) return '-';
  const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86_400_000);
  return days < 1 ? 'Today' : plural(days, 'day');
}

function StateBadge({ state }: { state: DiskImage['state'] }) {
  if (state === 'old')
    return (
      <span className="badge warn">
        <span className="hd warn" />
        Old
      </span>
    );
  if (state === 'in_use')
    return (
      <span className="badge ok">
        <span className="hd ok" />
        In use
      </span>
    );
  return (
    <span className="badge off">
      <span className="hd un" />
      Not in use
    </span>
  );
}

function Space({ disk }: { disk: NonNullable<Usage['disk']> }) {
  const percent = Math.min(100, Math.round((disk.used / Math.max(1, disk.used + disk.free)) * 100));
  const low = disk.free < LOW_DISK;
  return (
    <>
      <div className="upd-stats disk-space">
        <div>
          <span className="k">Free</span>
          <span className="v mono" style={low ? { color: 'var(--med)' } : undefined}>
            {formatBytes(disk.free)}
          </span>
        </div>
        <div>
          <span className="k">Used</span>
          <span className="v mono">{formatBytes(disk.used)}</span>
        </div>
        <div>
          <span className="k">Total</span>
          <span className="v mono">{formatBytes(disk.total)}</span>
        </div>
      </div>
      <div className="track" role="img" aria-label={`${percent}% of the disk is used`} style={{ marginTop: 12 }}>
        <i style={{ width: `${percent}%`, background: low ? 'var(--med)' : 'var(--tx-4)' }} />
      </div>
    </>
  );
}

function ImageRow({ image }: { image: DiskImage }) {
  return (
    <tr>
      <td className="pb-main">
        <div className="name">
          <span className="nn">
            {shortName(image)}
            {image.tags.length ? `:${image.tags.join(', ')}` : ''}
          </span>
          {image.tags.length ? null : <span className="meta">untagged</span>}
        </div>
        <div className="meta" style={{ marginTop: 1 }}>
          {image.reason}
        </div>
      </td>
      <td className="mono meta" data-label="Version">
        {image.version ?? '-'}
      </td>
      <td className="mono meta" data-label="Size">
        {formatBytes(image.size)}
      </td>
      <td className="meta" data-label="Age">
        <span title={image.createdAt ? `Built ${shortDate(image.createdAt)}` : undefined}>{ageOf(image.createdAt)}</span>
      </td>
      <td data-label="State">
        <StateBadge state={image.state} />
      </td>
    </tr>
  );
}

function CleanupReport({ result }: { result: DiskCleanupResult }) {
  return (
    <div role="status">
      {result.removed.length ? (
        <p className="fd upd-note">
          Removed {result.removed.map(labelOf).join(', ')}.
          {result.reclaimed != null ? ` Freed ${formatBytes(result.reclaimed)}.` : ''}
        </p>
      ) : null}
      {result.failed.map((f) => (
        <p className="upd-warn" key={f.image.id}>
          Could not remove {labelOf(f.image)}: {f.reason}
        </p>
      ))}
    </div>
  );
}

export function DiskUsage() {
  const { data: me } = useMe();
  const admin = me?.role === 'admin';
  const serversQuery = useServers();
  const servers = serversQuery.data;
  const [picked, setPicked] = useUrlState<string>('machine', { default: HOST });
  const machine = servers && !servers.some((s) => s.id === picked) ? HOST : picked;
  const query = useDiskUsage(machine, admin);
  const cleanUp = useCleanUpDisk();
  const [confirm, confirmDialog] = useConfirm();
  const [checking, setChecking] = useState(false);
  const [report, setReport] = useState<{ machine: string; result: DiskCleanupResult } | null>(null);
  const selected = useRef(machine);
  useEffect(() => {
    selected.current = machine;
  }, [machine]);

  if (me && !admin) {
    return (
      <div className="card">
        <div className="card-b">
          <p className="fd upd-plain">Only an admin can see disk usage.</p>
        </div>
      </div>
    );
  }

  const usage = query.data;
  const images = usage?.images ?? [];
  const old = images.filter((i) => i.state === 'old');
  const cleaning = cleanUp.isPending && cleanUp.variables.machine === machine;
  const name = machine === HOST ? 'this host' : (servers?.find((s) => s.id === machine)?.name ?? 'this server');

  const run = async (confirmed: string[]) => {
    setReport(null);
    try {
      const result = await cleanUp.mutateAsync({ machine, images: confirmed });
      setReport({ machine, result });
      if (result.failed.length) toast(`Could not remove ${plural(result.failed.length, 'image')}`, 'error');
      else toast(result.removed.length ? `Removed ${plural(result.removed.length, 'image')}` : 'Nothing to clean up', 'success');
    } catch (err) {
      toast(errorDetail(err) ?? 'Could not clean up', 'error');
    }
  };

  const ask = async () => {
    setChecking(true);
    const fresh = await query.refetch();
    setChecking(false);
    if (selected.current !== machine) return;
    if (fresh.isError) {
      toast(errorDetail(fresh.error) ?? 'Could not check the images', 'error');
      return;
    }
    const going = (fresh.data?.images ?? []).filter((i) => i.state === 'old');
    if (!fresh.data?.reachable || fresh.data.cleanupBlocked || !going.length) return;
    confirm({
      title: 'Clean up old images',
      body: (
        <>
          <p style={{ margin: 0 }}>
            {going.length === 1 ? 'This image' : `These ${going.length} images`} will be removed from {name}:
          </p>
          <ul className="disk-going">
            {going.map((i) => (
              <li key={i.id}>
                <span>
                  {labelOf(i)}
                  {i.tags.length ? null : <span className="meta"> untagged</span>}
                </span>
                <span className="mono">{formatBytes(i.size)}</span>
              </li>
            ))}
          </ul>
          <p style={{ margin: 0 }}>
            Frees up to {formatBytes(sizeOf(going))}. Images share layers, so the real figure can be lower.
          </p>
        </>
      ),
      action: 'Clean up',
      run: () => void run(going.map((i) => i.id)),
    });
  };

  return (
    <>
      <div className="card">
        <div className="card-h">
          <h3>Disk space</h3>
          <span className="cs">· where Docker keeps its images</span>
        </div>
        <div className="card-b">
          <div className="field disk-machine">
            <span className="label">Machine</span>
            <Select
              label="Machine"
              value={machine}
              onChange={setPicked}
              options={[
                { value: HOST, label: <span className="phone:leading-8">This host</span> },
                ...(servers ?? []).map((s) => ({
                  value: s.id,
                  label: (
                    <span className="phone:leading-8">
                      {s.name} ({s.host})
                    </span>
                  ),
                })),
              ]}
            />
            {loadFailed(serversQuery) ? (
              <div className="upd-actions">
                <span className="fd">Could not load the attached servers.</span>
                <button type="button" className="btn sm" onClick={() => void serversQuery.refetch()}>
                  Try again
                </button>
              </div>
            ) : null}
          </div>
          {loadFailed(query) ? (
            <LoadError what="the disk usage" onRetry={query.refetch} />
          ) : !usage ? (
            <div className="grid h-16 place-items-center">
              <Spinner />
            </div>
          ) : usage.disk ? (
            <Space disk={usage.disk} />
          ) : usage.reachable ? (
            <p className="fd upd-plain">The free space on this machine could not be read.</p>
          ) : null}
          {usage && !usage.reachable ? (
            <div className="disk-down" role="alert">
              <div className="min-w-0 flex-1">
                <span className="badge bad">
                  <span className="hd bad" />
                  Unreachable
                </span>
                <p className="fd upd-note">{usage.error ?? 'This machine did not answer.'}</p>
              </div>
              <button
                type="button"
                className="btn sm"
                disabled={query.isFetching}
                aria-busy={query.isFetching}
                onClick={() => void query.refetch()}
              >
                Try again
              </button>
            </div>
          ) : null}
        </div>
      </div>

      {usage?.reachable ? (
        <div className="card" style={{ marginTop: 16 }}>
          <div className="card-h">
            <h3>Images</h3>
            <span className="cs">· REDCELL and the services it runs on</span>
          </div>
          <div className="card-b">
            {usage.note ? (
              <p className="fd upd-plain">{usage.note}</p>
            ) : (
              <>
                <div className="formrow" style={{ paddingTop: 0 }}>
                  <div>
                    <div className="ft">{old.length ? 'Old images from earlier versions' : 'Nothing to clean up'}</div>
                    <div className="fd">
                      {old.length
                        ? `${plural(old.length, 'image')}. Frees up to ${formatBytes(sizeOf(old))}.`
                        : 'There are no old images from earlier versions.'}
                    </div>
                    {old.length && usage.cleanupBlocked ? <div className="fd">{usage.cleanupBlocked}</div> : null}
                  </div>
                  {old.length ? (
                    <button
                      type="button"
                      className="btn sm"
                      disabled={!!usage.cleanupBlocked || checking || cleaning}
                      aria-busy={checking || cleaning}
                      onClick={() => void ask()}
                    >
                      Clean up
                    </button>
                  ) : null}
                </div>
                {report?.machine === machine ? <CleanupReport result={report.result} /> : null}
                <table className="tbl tbl-cards disk-images">
                  <thead>
                    <tr>
                      <th>Image</th>
                      <th>Version</th>
                      <th>Size</th>
                      <th>Age</th>
                      <th>State</th>
                    </tr>
                  </thead>
                  <tbody>
                    {images.length ? (
                      images.map((i) => <ImageRow key={i.id} image={i} />)
                    ) : (
                      <tr>
                        <td colSpan={5} className="meta" style={{ padding: '22px', textAlign: 'center' }}>
                          No REDCELL images on this machine yet.
                        </td>
                      </tr>
                    )}
                  </tbody>
                </table>
              </>
            )}
          </div>
        </div>
      ) : null}
      {confirmDialog}
    </>
  );
}
