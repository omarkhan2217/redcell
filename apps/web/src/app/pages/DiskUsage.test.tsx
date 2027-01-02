import { readFileSync } from 'node:fs';
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { createMockClient, type ApiClient } from '@redcell/api-client';

const h = vi.hoisted(() => ({ client: null as unknown as ApiClient, toast: vi.fn() }));

vi.mock('@/lib/api', () => ({ useApi: () => h.client }));
vi.mock('@/components/ui/toast', () => ({ toast: h.toast }));

import { DiskUsage } from './DiskUsage';
import { SettingsPage } from './SettingsPage';

const css = ['design.css', 'mobile.css']
  .map((f) => readFileSync(path.resolve(import.meta.dirname, '../../styles', f), 'utf8'))
  .join('\n');

function Where() {
  return <div data-testid="where">{useLocation().search}</div>;
}

function renderAt(search = '', page = <DiskUsage />) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[`/settings${search}`]}>
        {page}
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const where = () => screen.getByTestId('where').textContent;
const rows = () => within(screen.getByRole('table')).getAllByRole('row').slice(1);
const cleanUpButton = () => screen.findByRole('button', { name: 'Clean up' });

beforeEach(() => {
  h.client = createMockClient();
  h.toast.mockReset();
});

describe('Disk usage', () => {
  it('shows the free space and the images of this host with their state', async () => {
    renderAt();
    expect(await screen.findByText('38.2 GB')).toBeInTheDocument();
    expect(screen.getByRole('img', { name: '75% of the disk is used' })).toBeInTheDocument();
    expect(screen.getByText('3 images. Frees up to 9.6 GB.')).toBeInTheDocument();
    const old = rows()[0]!;
    expect(within(old).getByText('redcell-kali')).toBeInTheDocument();
    expect(within(old).getByText('untagged')).toBeInTheDocument();
    expect(within(old).getByText('1.2.0')).toBeInTheDocument();
    expect(within(old).getByText('7.1 GB')).toBeInTheDocument();
    expect(within(old).getByText('41 days')).toBeInTheDocument();
    expect(within(old).getByText('Old')).toBeInTheDocument();
    const redis = screen.getByText('redis:7-alpine').closest('tr') as HTMLElement;
    expect(within(redis).getByText('In use')).toBeInTheDocument();
  });

  it('keeps the picked machine in the URL', async () => {
    renderAt('?tab=disk');
    await screen.findByText('38.2 GB');
    fireEvent.click(screen.getByRole('button', { name: 'Machine: This host' }));
    fireEvent.click(await screen.findByRole('button', { name: 'redcell-ops-1 (ops1.redcell.sh)' }));
    expect(where()).toBe('?tab=disk&machine=srv-1');
    expect(await screen.findByText('21.7 GB')).toBeInTheDocument();
    expect(screen.queryByText('redis:7-alpine')).toBeNull();
  });

  it('opens the machine named in the URL and explains why a busy one cannot be cleaned', async () => {
    renderAt('?machine=srv-1');
    expect(await screen.findByText('A run is using this machine. Clean up after it ends.')).toBeInTheDocument();
    expect(await cleanUpButton()).toBeDisabled();
  });

  it('asks first, lists what goes, then reports and refreshes', async () => {
    const cleanUp = vi.spyOn(h.client.system, 'cleanUpDisk');
    const shown = (await h.client.system.diskUsage('host')).images.filter((i) => i.state === 'old').map((i) => i.id);
    renderAt();
    fireEvent.click(await cleanUpButton());
    const dialog = await screen.findByRole('dialog', { name: 'Clean up old images' });
    expect(within(dialog).getByText('These 3 images will be removed from this host:')).toBeInTheDocument();
    expect(within(dialog).getAllByRole('listitem').map((li) => li.textContent)).toEqual([
      'redcell-kali 1.2.0 untagged7.1 GB',
      'redcell-worker 0.3.1 untagged1.3 GB',
      'redcell-api 0.3.1 untagged1.2 GB',
    ]);
    expect(within(dialog).getByText(/Frees up to 9\.6 GB\. Images share layers/)).toBeInTheDocument();
    expect(cleanUp).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole('button', { name: 'Clean up' }));
    expect(await screen.findByText(/Removed redcell-kali 1\.2\.0, redcell-worker 0\.3\.1, redcell-api 0\.3\.1\. Freed 7\.9 GB\./, {}, { timeout: 4000 })).toBeInTheDocument();
    expect(cleanUp).toHaveBeenCalledWith('host', shown);
    expect(await screen.findByText('Nothing to clean up')).toBeInTheDocument();
    expect(screen.queryByText('untagged')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Clean up' })).toBeNull();
  });

  it('asks nothing when another machine is picked while the images are checked', async () => {
    const host = await h.client.system.diskUsage('host');
    let finish = () => {};
    const load = vi
      .spyOn(h.client.system, 'diskUsage')
      .mockImplementation(async (machine) => ({ ...host, machine, cleanupBlocked: null }));
    renderAt();
    const button = await cleanUpButton();
    load.mockImplementationOnce(() => new Promise((resolve) => (finish = () => resolve(host))));
    fireEvent.click(button);
    await waitFor(() => expect(button).toHaveAttribute('aria-busy', 'true'));
    fireEvent.click(screen.getByRole('button', { name: 'Machine: This host' }));
    fireEvent.click(await screen.findByRole('button', { name: 'redcell-ops-1 (ops1.redcell.sh)' }));
    await waitFor(() => expect(load).toHaveBeenLastCalledWith('srv-1'));
    await cleanUpButton();
    finish();
    await waitFor(async () => expect(await cleanUpButton()).toBeEnabled());
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(h.toast).not.toHaveBeenCalled();
  });

  it('removes nothing when the dialog is cancelled', async () => {
    const cleanUp = vi.spyOn(h.client.system, 'cleanUpDisk');
    renderAt();
    fireEvent.click(await cleanUpButton());
    const dialog = await screen.findByRole('dialog');
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(cleanUp).not.toHaveBeenCalled();
  });

  it('says what Docker refused to remove', async () => {
    const image = (await h.client.system.diskUsage('host')).images[0]!;
    vi.spyOn(h.client.system, 'cleanUpDisk').mockResolvedValue({
      removed: [],
      failed: [{ image, reason: 'image is being used' }],
      reclaimed: 0,
    });
    renderAt();
    fireEvent.click(await cleanUpButton());
    fireEvent.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Clean up' }));
    expect(await screen.findByText('Could not remove redcell-kali 1.2.0: image is being used')).toBeInTheDocument();
  });

  it('shows an unreachable server with a retry and no image list', async () => {
    const load = vi.spyOn(h.client.system, 'diskUsage');
    renderAt('?machine=srv-3');
    expect(await screen.findByText('Unreachable')).toBeInTheDocument();
    expect(screen.getByText('The SSH connection timed out.')).toBeInTheDocument();
    expect(screen.queryByRole('table')).toBeNull();
    const before = load.mock.calls.length;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(load.mock.calls.length).toBe(before + 1));
  });

  it('shows a load error with a retry', async () => {
    vi.spyOn(h.client.system, 'diskUsage').mockRejectedValue(new Error('500'));
    renderAt();
    expect(await screen.findByText('Could not load the disk usage.')).toBeInTheDocument();
  });

  it('asks the API for nothing when the user is not an admin', async () => {
    vi.spyOn(h.client.auth, 'me').mockResolvedValue({ id: 'u', username: 'ana', role: 'operator' });
    const load = vi.spyOn(h.client.system, 'diskUsage');
    renderAt('?tab=disk', <SettingsPage />);
    expect(await screen.findByText('Only an admin can see disk usage.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Disk usage' })).toBeNull();
    expect(load).not.toHaveBeenCalled();
  });

  it('is a tab of the settings page', async () => {
    renderAt('', <SettingsPage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Disk usage' }));
    expect(where()).toBe('?tab=disk');
    expect(await screen.findByText('38.2 GB')).toBeInTheDocument();
  });
});

describe('Disk usage on a phone', () => {
  const style = document.createElement('style');
  style.textContent = css;
  beforeEach(() => {
    document.head.appendChild(style);
    document.documentElement.classList.add('rc-phone');
  });
  afterEach(() => {
    document.documentElement.classList.remove('rc-phone');
    style.remove();
  });

  it('turns the images into labelled cards and keeps the button tall enough to tap', async () => {
    renderAt();
    const button = await cleanUpButton();
    expect(getComputedStyle(button).minHeight).toBe('44px');
    const row = rows()[0]!;
    expect(getComputedStyle(row).display).toBe('grid');
    expect(getComputedStyle(screen.getByRole('table').querySelector('thead')!).display).toBe('none');
    expect([...row.querySelectorAll('td')].map((td) => td.dataset.label)).toEqual([
      undefined,
      'Version',
      'Size',
      'Age',
      'State',
    ]);
  });
});

describe('Disk usage in the mock client', () => {
  it('refuses a cleanup while a run uses the server and allows it after the run stops', async () => {
    const old = (await h.client.system.diskUsage('srv-1')).images.filter((i) => i.state === 'old').map((i) => i.id);
    await expect(h.client.system.cleanUpDisk('srv-1', old)).rejects.toMatchObject({ status: 409 });
    for (const run of await h.client.runs.list('ses-acme')) {
      if (run.status === 'running') await h.client.runs.stop(run.id);
    }
    const result = await h.client.system.cleanUpDisk('srv-1', old);
    expect(result.removed.map((i) => i.version)).toEqual(['1.2.0', '1.1.0']);
    const after = await h.client.system.diskUsage('srv-1');
    expect(after.images.every((i) => i.state === 'in_use')).toBe(true);
  });

  it('removes only the confirmed images that are old', async () => {
    const before = (await h.client.system.diskUsage('host')).images;
    const [first, second] = before.filter((i) => i.state === 'old');
    const used = before.find((i) => i.state === 'in_use')!;
    const result = await h.client.system.cleanUpDisk('host', [first!.id, used.id]);
    expect(result.removed.map((i) => i.id)).toEqual([first!.id]);
    const after = (await h.client.system.diskUsage('host')).images.map((i) => i.id);
    expect(after).toHaveLength(before.length - 1);
    expect(after).toContain(second!.id);
  });

  it('answers 404 for a server that does not exist', async () => {
    await expect(h.client.system.diskUsage('srv-none')).rejects.toMatchObject({ status: 404 });
  });
});
