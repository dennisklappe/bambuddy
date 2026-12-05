import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import type { Components } from 'react-markdown';
import { Code, Eye, FileText, Loader2, ZoomIn, ZoomOut } from 'lucide-react';
import { api, getAuthToken } from '../api/client';
import { formatFileSize } from '../utils/file';
import { MarkdownContent } from './MarkdownContent';
import { MarkdownFolderImage } from './MarkdownFolderImage';
import { PreviewModalShell, previewIconButtonClass } from './PreviewModalShell';
import { usePreviewFullscreen } from '../hooks/usePreviewFullscreen';

// Markdown is parsed and laid out in the page; a multi-megabyte text file
// would freeze the tab long before anyone reads it, so past this size the
// preview shows the same notice the other previews give.
export const MARKDOWN_PREVIEW_MAX_BYTES = 2 * 1024 * 1024;

const MIN_ZOOM = 0.6;
const MAX_ZOOM = 3;
// One button or key press.
const ZOOM_STEP = 1.15;

const clampZoom = (zoom: number) => Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, zoom));

interface MarkdownPreviewModalProps {
  libraryFileId: number;
  /** The folder the file sits in; relative image paths resolve against it. */
  folderId: number | null;
  filename: string;
  fileSize: number;
  onClose: () => void;
  /** Called once with a 256px PNG of the first lines, for the grid thumbnail. */
  onSnapshot?: (blob: Blob) => void;
}

// The text lines a thumbnail shows: headings keep their weight, list and quote
// markers are reduced to a bullet, link and emphasis syntax is dropped.
function snapshotLines(markdown: string): { text: string; heading: boolean }[] {
  const lines: { text: string; heading: boolean }[] = [];
  let inFence = false;
  for (const raw of markdown.split(/\r?\n/)) {
    if (/^\s*(```|~~~)/.test(raw)) {
      inFence = !inFence;
      continue;
    }
    const heading = !inFence && /^#{1,6}\s/.test(raw);
    const text = (inFence ? raw : raw
      .replace(/^#{1,6}\s+/, '')
      .replace(/^\s*([-*+]|\d+\.)\s+(\[[ xX]\]\s+)?/, '• ')
      .replace(/^\s*>\s?/, '')
      .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
      .replace(/[*_`~]/g, '')
      .replace(/^\s*\|?(\s*:?-{3,}:?\s*\|?)+\s*$/, '')
    ).trimEnd();
    if (!text.trim()) continue;
    lines.push({ text, heading });
  }
  return lines;
}

// First lines of the document drawn onto a canvas as the grid thumbnail. Dark
// background to match the STL and spreadsheet thumbnails the grid shows.
function drawMarkdownSnapshot(markdown: string): Promise<Blob | null> {
  const size = 256;
  const pad = 14;
  const canvas = document.createElement('canvas');
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext('2d');
  if (!ctx) return Promise.resolve(null);

  ctx.fillStyle = '#1a1a1a';
  ctx.fillRect(0, 0, size, size);
  ctx.textBaseline = 'top';
  const maxWidth = size - pad * 2;
  let y = pad;
  for (const line of snapshotLines(markdown)) {
    const fontSize = line.heading ? 20 : 13;
    const lineHeight = Math.round(fontSize * 1.45);
    ctx.font = line.heading ? `600 ${fontSize}px sans-serif` : `${fontSize}px sans-serif`;
    ctx.fillStyle = line.heading ? '#ffffff' : '#bdbdbd';
    if (line.heading && y > pad) y += 4;
    // Word wrap; a word longer than the line is squeezed by fillText's maxWidth.
    let current = '';
    const flush = () => {
      ctx.fillText(current, pad, y, maxWidth);
      y += lineHeight;
      current = '';
    };
    for (const word of line.text.split(/\s+/)) {
      const candidate = current ? `${current} ${word}` : word;
      if (current && ctx.measureText(candidate).width > maxWidth) {
        flush();
        if (y > size - pad) break;
        current = word;
      } else {
        current = candidate;
      }
    }
    if (current && y <= size - pad) flush();
    if (y > size - pad) break;
  }
  return new Promise((resolve) => canvas.toBlob(resolve, 'image/png'));
}

export function MarkdownPreviewModal({
  libraryFileId,
  folderId,
  filename,
  fileSize,
  onClose,
  onSnapshot,
}: MarkdownPreviewModalProps) {
  const { t } = useTranslation();
  const fullscreen = usePreviewFullscreen();
  const { isFullscreen } = fullscreen;
  const [content, setContent] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [showSource, setShowSource] = useState(false);
  const [zoom, setZoom] = useState(1);
  const snapshotSentRef = useRef(false);
  const onSnapshotRef = useRef(onSnapshot);
  useEffect(() => {
    onSnapshotRef.current = onSnapshot;
  });

  const zoomBy = useCallback((factor: number) => setZoom((current) => clampZoom(current * factor)), []);

  useEffect(() => {
    const handleKeyDown = (e: KeyboardEvent) => {
      // Ctrl/⌘ combinations are the browser's own zoom; leave them alone.
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.key === '+' || e.key === '=') {
        e.preventDefault();
        zoomBy(ZOOM_STEP);
      } else if (e.key === '-') {
        e.preventDefault();
        zoomBy(1 / ZOOM_STEP);
      } else if (e.key === '0') {
        e.preventDefault();
        setZoom(1);
      }
    };
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [zoomBy]);

  useEffect(() => {
    let cancelled = false;
    setContent(null);
    setError(null);

    if (fileSize > MARKDOWN_PREVIEW_MAX_BYTES) {
      setError(t('fileManager.preview.tooLarge', { size: formatFileSize(fileSize) }));
      return;
    }

    const headers: HeadersInit = {};
    const token = getAuthToken();
    if (token) headers['Authorization'] = `Bearer ${token}`;

    (async () => {
      const res = await fetch(api.getLibraryFileDownloadUrl(libraryFileId), { headers });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const text = new TextDecoder().decode(await res.arrayBuffer());
      if (cancelled) return;
      setContent(text);

      if (onSnapshotRef.current && !snapshotSentRef.current && text.trim()) {
        snapshotSentRef.current = true;
        const blob = await drawMarkdownSnapshot(text);
        if (blob && !cancelled) onSnapshotRef.current?.(blob);
      }
    })().catch((err: unknown) => {
      console.error('[markdown-preview] load failed', err);
      if (!cancelled) setError(t('fileManager.preview.error'));
    });

    return () => {
      cancelled = true;
    };
  }, [libraryFileId, fileSize, t]);

  const components = useMemo<Components>(
    () => ({ img: ({ src, alt }) => <MarkdownFolderImage src={typeof src === 'string' ? src : undefined} alt={alt} folderId={folderId} /> }),
    [folderId],
  );

  const sourceLabel = showSource ? t('fileManager.preview.showFormatted') : t('fileManager.preview.showSource');

  return (
    <PreviewModalShell
      title={filename}
      fullscreen={fullscreen}
      onClose={onClose}
      icon={<FileText className="w-5 h-5 text-bambu-green flex-shrink-0" />}
      actions={
        content !== null && (
          <>
            <button
              onClick={() => setShowSource((v) => !v)}
              className={`${previewIconButtonClass} mr-2`}
              aria-pressed={showSource}
              aria-label={sourceLabel}
              title={sourceLabel}
            >
              {showSource ? <Eye className="w-4 h-4" /> : <Code className="w-4 h-4" />}
            </button>
            <button onClick={() => zoomBy(1 / ZOOM_STEP)} className={previewIconButtonClass} aria-label={t('fileManager.preview.zoomOut')}>
              <ZoomOut className="w-4 h-4" />
            </button>
            <button onClick={() => zoomBy(ZOOM_STEP)} className={previewIconButtonClass} aria-label={t('fileManager.preview.zoomIn')}>
              <ZoomIn className="w-4 h-4" />
            </button>
          </>
        )
      }
    >
      {/* No double-click-to-fullscreen here, unlike the other previews: in a
          text document a double-click selects a word. */}
      <div
        data-testid="markdown-preview-page"
        className={`relative flex-1 min-h-0 overflow-auto p-4 sm:p-8 ${isFullscreen ? '' : 'rounded-b-lg'}`}
      >
        {error ? (
          <div className="h-full flex items-center justify-center">
            <p className="text-bambu-gray text-center">{error}</p>
          </div>
        ) : content === null ? (
          <div className="h-full flex items-center justify-center">
            <Loader2 className="w-8 h-8 text-bambu-green animate-spin" />
          </div>
        ) : (
          // CSS zoom rather than a transform: the text reflows at the new
          // size, so lines wrap to the panel instead of running off its side.
          <div
            data-testid="markdown-preview-content"
            className="max-w-3xl mx-auto text-sm text-bambu-gray-light leading-relaxed space-y-2 break-words"
            style={{ zoom }}
          >
            {showSource ? (
              <pre className="whitespace-pre-wrap font-mono text-xs">{content}</pre>
            ) : (
              <MarkdownContent components={components}>{content}</MarkdownContent>
            )}
          </div>
        )}
      </div>
    </PreviewModalShell>
  );
}
