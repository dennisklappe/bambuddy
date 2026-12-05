import { useEffect, useMemo, useState } from 'react';
import { useQuery } from '@tanstack/react-query';
import { api, getAuthToken } from '../api/client';

// A src with a scheme (https:, data:) or protocol-relative is used as is;
// anything else is a path relative to the Markdown file.
function isRelativeSrc(src: string): boolean {
  return !/^([a-z][a-z0-9+.-]*:|\/\/)/i.test(src);
}

// "./plate.png?raw=1#top" -> "plate.png"; null for a path into another folder
// ("photos/plate.png", "../plate.png"), which is not resolved.
function sameFolderName(src: string): string | null {
  let path = src.split(/[?#]/)[0].replace(/^(\.\/)+/, '');
  try {
    path = decodeURIComponent(path);
  } catch {
    // Keep the raw path when it is not valid percent-encoding.
  }
  if (!path || path.includes('/') || path.includes('\\')) return null;
  return path;
}

/**
 * An image in a folder's Markdown: the file preview and the folder README.
 * Absolute URLs load directly; a relative path is looked up among the files
 * of the same folder and fetched with the user's session, because the download route takes no token in the URL. An
 * image that cannot be found shows its alt text instead of a broken icon.
 */
export function MarkdownFolderImage({ src, alt, folderId }: { src?: string; alt?: string; folderId: number | null }) {
  const relative = typeof src === 'string' && src !== '' && isRelativeSrc(src);
  const name = relative ? sameFolderName(src) : null;
  const { data: siblings, isLoading } = useQuery({
    queryKey: ['markdown-preview-siblings', folderId],
    queryFn: () => api.getLibraryFiles(folderId),
    enabled: name !== null,
    staleTime: 30_000,
  });
  const sibling = useMemo(() => {
    if (!name || !siblings) return null;
    const lower = name.toLowerCase();
    return siblings.find((f) => f.filename === name) ?? siblings.find((f) => f.filename.toLowerCase() === lower) ?? null;
  }, [name, siblings]);

  const [objectUrl, setObjectUrl] = useState<string | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!sibling) return;
    let cancelled = false;
    let url: string | null = null;
    const headers: HeadersInit = {};
    const token = getAuthToken();
    if (token) headers['Authorization'] = `Bearer ${token}`;
    fetch(api.getLibraryFileDownloadUrl(sibling.id), { headers })
      .then((res) => {
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        return res.blob();
      })
      .then((blob) => {
        if (cancelled) return;
        url = URL.createObjectURL(blob);
        setObjectUrl(url);
      })
      .catch(() => {
        if (!cancelled) setFailed(true);
      });
    return () => {
      cancelled = true;
      if (url) URL.revokeObjectURL(url);
    };
  }, [sibling]);

  const shown = relative ? objectUrl : src;
  const pending = relative && name !== null && !failed && (isLoading || (sibling !== null && objectUrl === null));
  if (!shown || failed) {
    if (pending) return <span className="inline-block w-4 h-4 align-middle" aria-busy="true" />;
    return alt ? <span className="italic text-bambu-gray">[{alt}]</span> : null;
  }
  return <img src={shown} alt={alt ?? ''} loading="lazy" className="inline-block max-w-full h-auto rounded" />;
}
