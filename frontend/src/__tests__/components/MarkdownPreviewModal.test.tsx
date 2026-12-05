/**
 * Tests for MarkdownPreviewModal.
 *
 * Rendering uses the real react-markdown pipeline; only the network fetch and
 * the folder listing are stubbed.
 */

import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MarkdownPreviewModal } from '../../components/MarkdownPreviewModal';

const apiMocks = vi.hoisted(() => ({
  getLibraryFiles: vi.fn(async () => [
    { id: 11, filename: 'plate.png' },
    { id: 12, filename: 'README.md' },
  ]),
}));

vi.mock('../../api/client', () => ({
  api: {
    getLibraryFileDownloadUrl: vi.fn((id: number) => `http://test/library/files/${id}/download`),
    getLibraryFiles: apiMocks.getLibraryFiles,
  },
  getAuthToken: () => null,
}));

const mockOnClose = vi.fn();

// The document for file 7, a tiny PNG for any other id.
function stubFetchWith(markdown: string) {
  const fetchMock = vi.fn(async (url: string) =>
    url.endsWith('/7/download')
      ? new Response(new TextEncoder().encode(markdown), { status: 200 })
      : new Response(new Blob([new Uint8Array([137, 80, 78, 71])], { type: 'image/png' }), { status: 200 }),
  );
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

function renderModal(props: Partial<Parameters<typeof MarkdownPreviewModal>[0]> = {}) {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  return render(
    <QueryClientProvider client={queryClient}>
      <MarkdownPreviewModal
        libraryFileId={7}
        folderId={3}
        filename="README.md"
        fileSize={1024}
        onClose={mockOnClose}
        {...props}
      />
    </QueryClientProvider>,
  );
}

describe('MarkdownPreviewModal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: vi.fn(() => 'blob:plate'), revokeObjectURL: vi.fn() }));
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('renders headings, tables and code blocks', async () => {
    stubFetchWith('# Assembly\n\n| Part | Qty |\n| --- | --- |\n| M3 screw | 12 |\n\n```\nG28\n```\n');
    renderModal();

    expect(await screen.findByRole('heading', { name: 'Assembly' })).toBeInTheDocument();
    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.getByText('M3 screw')).toBeInTheDocument();
    expect(screen.getByText('G28')).toBeInTheDocument();
  });

  it('does not render raw HTML and opens links in a new tab', async () => {
    stubFetchWith('<script>alert(1)</script><b>bold</b>\n\n[Wiki](https://wiki.bambuddy.cool)\n');
    const { container } = renderModal();

    const link = await screen.findByRole('link', { name: 'Wiki' });
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });

  it('toggles between the formatted view and the source', async () => {
    stubFetchWith('# Title\n\nSome *text*\n');
    const user = userEvent.setup();
    renderModal();

    await screen.findByRole('heading', { name: 'Title' });
    await user.click(screen.getByRole('button', { name: 'Show source' }));
    expect(screen.queryByRole('heading', { name: 'Title' })).not.toBeInTheDocument();
    expect(screen.getByText(/# Title/)).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Show formatted' }));
    expect(screen.getByRole('heading', { name: 'Title' })).toBeInTheDocument();
  });

  it('zooms with the buttons and the keyboard', async () => {
    stubFetchWith('Text\n');
    const user = userEvent.setup();
    renderModal();

    const content = await screen.findByTestId('markdown-preview-content');
    expect(content.style.zoom).toBe('1');
    await user.click(screen.getByRole('button', { name: 'Zoom in' }));
    expect(Number(content.style.zoom)).toBeGreaterThan(1);
    fireEvent.keyDown(window, { key: '0' });
    expect(content.style.zoom).toBe('1');
    fireEvent.keyDown(window, { key: '-' });
    expect(Number(content.style.zoom)).toBeLessThan(1);
  });

  it('shows the size notice instead of downloading a huge file', async () => {
    const fetchMock = stubFetchWith('# never');
    renderModal({ fileSize: 10 * 1024 * 1024 });

    expect(await screen.findByText(/too large to preview/)).toBeInTheDocument();
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('shows an error when the download fails', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => new Response('nope', { status: 500 })));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderModal();

    expect(await screen.findByText('This file cannot be previewed.')).toBeInTheDocument();
  });

  it('loads a relative image from the same folder with the session', async () => {
    const fetchMock = stubFetchWith('![Plate](./plate.png)\n');
    renderModal();

    const img = await screen.findByRole('img', { name: 'Plate' });
    expect(img).toHaveAttribute('src', 'blob:plate');
    expect(apiMocks.getLibraryFiles).toHaveBeenCalledWith(3);
    expect(fetchMock).toHaveBeenCalledWith('http://test/library/files/11/download', expect.anything());
  });

  it('shows the alt text for an image it cannot find', async () => {
    stubFetchWith('![Missing photo](photos/missing.png)\n');
    renderModal();

    expect(await screen.findByText('[Missing photo]')).toBeInTheDocument();
    expect(screen.queryByRole('img')).not.toBeInTheDocument();
    expect(apiMocks.getLibraryFiles).not.toHaveBeenCalled();
  });

  it('closes on Escape', async () => {
    stubFetchWith('Text\n');
    renderModal();
    await screen.findByText('Text');

    fireEvent.keyDown(window, { key: 'Escape' });
    await waitFor(() => expect(mockOnClose).toHaveBeenCalled());
  });
});
